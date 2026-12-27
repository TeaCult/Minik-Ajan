"""Model transport, bounded retries and cancellable HTTP requests."""

from __future__ import annotations

import http.client
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.parse
from typing import Any

import requests

from simple_robust_tools import BudgetExceededError, RunCancelledError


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


def _post_json_cancelable(
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout: float,
    cancel_event: threading.Event | None = None,
    deadline_ts: float | None = None,
) -> tuple[int, dict[str, str], bytes]:
    """HTTP(S) JSON POST using http.client so cancel/deadline immediately closes the TCP socket and cancels Ollama GPU work."""
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
    body = json.dumps(payload).encode("utf-8")
    req_headers = dict(headers)
    req_headers.setdefault("Content-Type", "application/json")
    req_headers["Content-Length"] = str(len(body))
    req_headers["Connection"] = "close"

    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    if cancel_event is not None and cancel_event.is_set():
        raise RunCancelledError("Stopped by user.")
    if deadline_ts is not None:
        timeout = min(timeout, deadline_ts - time.perf_counter())
        if timeout <= 0:
            raise BudgetExceededError("Wall-clock budget exceeded.")
    conn_kwargs: dict[str, Any] = {"timeout": timeout}
    if parsed.scheme == "https":
        conn_kwargs["context"] = ssl.create_default_context()
    conn = conn_cls(host, port, **conn_kwargs)

    box: dict[str, Any] = {}
    done = threading.Event()
    aborted = threading.Event()

    response_socket = None

    def _hangup() -> None:
        aborted.set()
        try:
            sock = conn.sock or response_socket
            if sock is not None:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            conn.close()
        except Exception:
            pass

    def _do_req() -> None:
        try:
            nonlocal response_socket
            conn.connect()
            response_socket = conn.sock
            if aborted.is_set():
                return
            conn.request("POST", path, body=body, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            if not aborted.is_set():
                box["res"] = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw)
        except Exception as exc:
            if not aborted.is_set():
                box["err"] = exc
        finally:
            try:
                conn.close()
            except Exception:
                pass
            done.set()

    worker = threading.Thread(target=_do_req, daemon=True)
    worker.start()
    while not done.wait(0.05):
        if cancel_event is not None and cancel_event.is_set():
            _hangup()
            worker.join(timeout=0.1)
            raise RunCancelledError("Stopped by user.")
        if deadline_ts is not None and time.perf_counter() >= deadline_ts:
            _hangup()
            worker.join(timeout=0.1)
            raise BudgetExceededError("Wall-clock budget exceeded during LLM call.")
    if cancel_event is not None and cancel_event.is_set():
        _hangup()
        raise RunCancelledError("Stopped by user.")
    if deadline_ts is not None and time.perf_counter() >= deadline_ts:
        raise BudgetExceededError("Wall-clock budget exceeded during LLM call.")
    if "err" in box:
        raise box["err"]
    if "res" not in box:
        raise BudgetExceededError("HTTP request aborted.")
    return box["res"]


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
    api_key = cfg.get("api_key", "").strip()
    if not api_key:
        raise RuntimeError(
            f"Missing API key for provider '{cfg.get('provider')}'. "
            "Add it to ~/.netrc (api.deepseek.com, api.deepinfra.com, or openrouter.ai) or config.env."
        )

    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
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

    def _check_deadline() -> None:
        if deadline_ts is not None and time.perf_counter() >= deadline_ts:
            raise BudgetExceededError("Wall-clock budget exceeded during LLM call.")

    def _sleep_cancelable(sec: float) -> None:
        _check_deadline()
        wait_cap = sec
        if deadline_ts is not None:
            rem_d = deadline_ts - time.perf_counter()
            if rem_d <= 0:
                raise BudgetExceededError("Wall-clock budget exceeded before retry.")
            wait_cap = min(sec, rem_d)
        if cancel_event is not None:
            if cancel_event.wait(wait_cap):
                raise RunCancelledError("Stopped by user.")
        else:
            time.sleep(wait_cap)
        _check_deadline()

    last_err = ""
    backoffs = (2.0, 4.0, 8.0, 15.0, 25.0, 35.0, 45.0)
    if max_attempts is not None:
        backoffs = backoffs[: max(1, int(max_attempts))]
    for attempt_idx, wait_s in enumerate(backoffs):
        if cancel_event is not None and cancel_event.is_set():
            raise RunCancelledError("Stopped by user.")
        _check_deadline()
        eff_timeout = float(timeout)
        if deadline_ts is not None:
            rem_d = deadline_ts - time.perf_counter()
            if rem_d <= 0:
                raise BudgetExceededError("Wall-clock budget exceeded.")
            eff_timeout = min(float(timeout), rem_d)
        t0 = time.perf_counter()
        try:
            if cancel_event is None and deadline_ts is None:
                resp = _HTTP_SESSION.post(cfg["url"], headers=headers, json=payload, timeout=eff_timeout)
                status_code = resp.status_code
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                raw_text = resp.text
            else:
                status_code, resp_headers, raw_bytes = _post_json_cancelable(
                    cfg["url"], headers, payload, timeout=eff_timeout, cancel_event=cancel_event, deadline_ts=deadline_ts
                )
                raw_text = raw_bytes.decode("utf-8", errors="replace")

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if status_code == 200:
                return json.loads(raw_text), elapsed_ms
            if status_code in (401, 403):
                raise RuntimeError(f"Auth error HTTP {status_code} from {cfg['provider']}: {raw_text[:240]}")
            if status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {status_code}: {raw_text[:240]}"
                if attempt_idx + 1 >= len(backoffs):
                    break
                ra = resp_headers.get("retry-after", "")
                sleep_s = min(float(ra), 60.0) if (ra and ra.replace(".", "", 1).isdigit()) else wait_s
                _sleep_cancelable(sleep_s)
                continue
            raise RuntimeError(f"LLM API HTTP {status_code}: {raw_text[:300]}")
        except (RunCancelledError, BudgetExceededError):
            raise
        except (requests.RequestException, OSError, http.client.HTTPException) as exc:
            _check_deadline()
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt_idx + 1 >= len(backoffs):
                break
            _sleep_cancelable(wait_s)

    raise RuntimeError(f"LLM call failed after {len(backoffs)} attempts: {last_err}")
