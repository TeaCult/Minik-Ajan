"""Model transport, bounded retries and cancellable HTTP requests."""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import threading
import time
import urllib.parse
from contextlib import suppress
from typing import Any

import requests

from simple_robust_tools import BudgetExceededError, RunCancelledError, TurnControl


# Dedicated HTTP session: never let requests auto-inject ~/.netrc Basic Auth over Bearer headers.
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.trust_env = False


def is_local_endpoint(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
        if not host:
            return False
        if host in ("localhost", "::1"):
            return True
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        return host.endswith(".local")


def ollama_base_url(api_url: str) -> str:
    if not is_local_endpoint(api_url):
        return ""
    p = urllib.parse.urlparse(api_url)
    return f"{p.scheme}://{p.netloc}" if (p.scheme and p.netloc) else ""


def _control(cancel_event: threading.Event | None, deadline_ts: float | None) -> TurnControl:
    control = TurnControl()
    if cancel_event is not None:
        control.stop = cancel_event
    control.deadline = deadline_ts
    return control


def _post_json_cancelable(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
    cancel_event: threading.Event | None = None,
    deadline_ts: float | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """HTTP(S) JSON POST using http.client so cancel/deadline immediately closes the TCP socket and cancels Ollama GPU work."""
    control = _control(cancel_event, deadline_ts)
    parsed = urllib.parse.urlparse(url)
    connection = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = connection(parsed.hostname, parsed.port, timeout=control.limit(timeout))
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    body = json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json", **headers, "Connection": "close"}
    done = threading.Event()
    aborted = threading.Event()
    result = {}
    response_socket = None

    def request() -> None:
        nonlocal response_socket
        try:
            conn.connect()
            # http.client may detach its socket while the response body is still being read.
            response_socket = conn.sock
            if aborted.is_set():
                return
            conn.request("POST", path, body=body, headers=req_headers)
            response = conn.getresponse()
            result["value"] = (response.status, {k.lower(): v for k, v in response.getheaders()}, response.read())
        except Exception as exc:
            result["error"] = exc
        finally:
            with suppress(OSError):
                conn.close()
            done.set()

    worker = threading.Thread(target=request, daemon=True)
    worker.start()
    try:
        while not done.wait(control.limit(0.05)):
            pass
        control.check()
    except (RunCancelledError, BudgetExceededError):
        aborted.set()
        sock = conn.sock or response_socket
        if sock is not None:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
        with suppress(OSError):
            conn.close()
        worker.join(timeout=0.1)
        raise
    if "error" in result:
        raise result["error"]
    return result["value"]


def call_ollama_fast_chat(
    messages: list[dict[str, Any]],
    cfg: dict[str, str],
    max_tokens: int = 256,
    timeout: int = 18,
    json_mode: bool = False,
    model_override: str = "",
    cancel_event: threading.Event | None = None,
    deadline_ts: float | None = None,
) -> tuple[str, dict[str, int], float] | None:
    """Fast local Ollama /api/chat helper with think=False and socket-closing cancel (returns None if not local Ollama)."""
    base = ollama_base_url(cfg.get("url", ""))
    if not base:
        return None
    if cancel_event is not None and cancel_event.is_set():
        raise RunCancelledError("Stopped by user.")
    payload: dict[str, Any] = {
        "model": model_override or cfg["model"],
        "messages": messages,
        "stream": False,
        "think": False,
        "options": {"num_predict": max_tokens, "temperature": 0.0},
    }
    if json_mode:
        payload["format"] = "json"
    t0 = time.perf_counter()
    try:
        status, _, raw_bytes = _post_json_cancelable(
            f"{base}/api/chat",
            {"Content-Type": "application/json"},
            payload,
            timeout=float(timeout),
            cancel_event=cancel_event,
            deadline_ts=min(deadline_ts, t0 + timeout) if deadline_ts is not None else t0 + timeout,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if status != 200:
            return None
        data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
        txt = ((data.get("message") or {}).get("content") or "").strip()
        p_tok = int(data.get("prompt_eval_count") or 0)
        c_tok = int(data.get("eval_count") or 0)
        return txt, {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok}, elapsed_ms
    except RunCancelledError:
        raise
    except Exception:
        return None


def _request_model(url: str, headers: dict, payload: dict, timeout: float,
                   cancel_event: threading.Event | None, deadline_ts: float | None) -> tuple[int, dict, str]:
    if cancel_event is None and deadline_ts is None:
        response = _HTTP_SESSION.post(url, headers=headers, json=payload, timeout=timeout)
        return response.status_code, {k.lower(): v for k, v in response.headers.items()}, response.text
    status, response_headers, body = _post_json_cancelable(url, headers, payload, timeout, cancel_event, deadline_ts)
    return status, response_headers, body.decode("utf-8", errors="replace")


def _retry_delay(headers: dict, default: float) -> float:
    value = headers.get("retry-after", "")
    return min(float(value), 60.0) if value.replace(".", "", 1).isdigit() else default


def _model_request(cfg: dict, messages: list[dict], tools: list[dict], max_tokens: int, temperature: float) -> tuple[dict, dict]:
    api_key = cfg.get("api_key", "").strip()
    if not api_key and cfg.get("provider") != "ollama":
        raise RuntimeError(
            f"Missing API key for provider '{cfg.get('provider')}'. "
            "Add it to ~/.netrc (api.deepseek.com, api.deepinfra.com, or openrouter.ai) or config.env."
        )

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if cfg.get("provider") == "openrouter":
        headers["HTTP-Referer"] = "https://github.com/TeaCult/Minik-Ajan"
        headers["X-Title"] = "Minik-Ajan v3"

    payload: dict[str, Any] = {
        "model": cfg["model"],
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = "auto"

    return headers, payload


def call_llm(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    cfg: dict[str, str],
    max_tokens: int = 16384,
    timeout: int = 180,
    temperature: float = 0.2,
    cancel_event: threading.Event | None = None,
    deadline_ts: float | None = None,
    max_attempts: int | None = None,
) -> tuple[dict[str, Any], float]:
    """Call OpenAI-compatible chat/completions with socket-closing cancel, hard deadline, and bounded retries; returns (json, elapsed_ms)."""
    control = _control(cancel_event, deadline_ts)
    if cfg.get("provider") in ("codex", "agy"):
        from .models import askai_call

        return askai_call(cfg, messages, tools, control, control.limit(timeout))
    headers, payload = _model_request(cfg, messages, tools, max_tokens, temperature)
    backoffs = (2.0, 4.0, 8.0, 15.0, 25.0, 35.0, 45.0)
    if max_attempts is not None:
        backoffs = backoffs[:max(1, int(max_attempts))]
    for attempt, delay in enumerate(backoffs, 1):
        started = time.perf_counter()
        try:
            status, response_headers, body = _request_model(
                cfg["url"], headers, payload, control.limit(timeout), cancel_event, deadline_ts
            )
        except (requests.RequestException, OSError, http.client.HTTPException) as exc:
            control.check()
            error = f"{type(exc).__name__}: {exc}"
        else:
            if status == 200:
                return json.loads(body), (time.perf_counter() - started) * 1000
            if status in (401, 403):
                raise RuntimeError(f"Auth error HTTP {status} from {cfg['provider']}: {body[:240]}")
            if status not in (429, 500, 502, 503, 504):
                raise RuntimeError(f"LLM API HTTP {status}: {body[:300]}")
            error = f"HTTP {status}: {body[:240]}"
            delay = _retry_delay(response_headers, delay)
        if attempt < len(backoffs):
            control.wait(delay)
    raise RuntimeError(f"LLM call failed after {len(backoffs)} attempts: {error}")
