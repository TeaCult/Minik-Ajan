"""
Minik-Ajan v3 Core Engine & Session Runtime (wrapper.py)
--------------------------------------------------------
Monolithic, lean agent engine shared identically by CLI (orchestrator.py) and Web UI (server.py):
  - Default Docker container execution mode + secondary Folder-contained mode (via ToolRuntime)
  - Persistent multi-turn AgentSession (session_state.json, messages.json, events.jsonl)
  - Unified Slash Command router:
      /plan, /edit, /docker, /folder, /compact, /new, /learn <name>, /<skillname>,
      /permissions [auto|ask|strict], /access [workspace|ask|host], /teamwork <goal>, /status, /help
  - Permission-inheriting sub-agents (`invoke_subagent` tool + `/teamwork` Researcher->Builder->Reviewer)
  - Native OpenAI-compatible function calling (DeepSeek, DeepInfra, OpenRouter via Session(trust_env=False))
  - Mechanical verification gate (compile modified Python files in memory)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import http.client
import ipaddress
import json
import os
import queue
import re
import socket
import ssl
import sys
import threading
import time
import urllib.parse
import uuid
import zipfile
from collections import Counter, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, NamedTuple

import requests

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from simple_robust_tools import (  # noqa: E402
    ACCESS_MODES,
    PermissionQueue,
    read_regular_file,
    BudgetExceededError,
    RunCancelledError,
    MUTATING_TOOLS,
    TOOL_REGISTRY,
    TurnControl,
    ToolRuntime,
    load_dotenv_simple,
    resolve_llm_provider,
)

load_dotenv_simple()

# Dedicated HTTP session: never let requests auto-inject ~/.netrc Basic Auth over Bearer headers.
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.trust_env = False


FINISH_TOOL_SCHEMA = TOOL_REGISTRY["finish"].schema
INVOKE_SUBAGENT_SCHEMA = TOOL_REGISTRY["invoke_subagent"].schema
BASE_TOOL_SCHEMAS = [tool.schema for name, tool in TOOL_REGISTRY.items() if name != "invoke_subagent"]
ALL_TOOL_SCHEMAS = [tool.schema for tool in TOOL_REGISTRY.values()]


# ==========================================
# LANGUAGE DETECTION & SYSTEM PROMPTS
# ==========================================
def detect_language(text: str) -> str:
    env_lang = os.getenv("AGENT_LANG", "auto").lower().strip()
    if env_lang in ("tr", "en"):
        return env_lang
    if any(c in "çğıöşüÇĞİÖŞÜ" for c in text):
        return "tr"
    tr_words = {"ve", "bir", "icin", "dosya", "olustur", "yaz", "duzelt", "kontrol", "rapor", "arastir", "analiz", "kod", "hata"}
    if len(set(re.findall(r"[a-zA-Z]+", text.lower())) & tr_words) >= 2:
        return "tr"
    return "en"


SYSTEM_PROMPT_EN = """You are Minik-Ajan v3, a disciplined, grounded autonomous engineering assistant.

Core principles:
1. Navigate before editing: use `find_files`, `file_outline`, `grep_search`, and `read_range` before modifying code.
2. Read before edit: inspect target regions before calling `edit`, and apply minimal surgical diffs.
3. Follow Skills: if a skill in the Skill Index matches, call `load_skill` and obey it strictly.
4. Verify mechanically: run real checks before claiming completion.
5. Never hallucinate: if a target does not exist or a check fails, report honestly via `finish(status="failed"|"blocked")`.
6. Communicate live: before calling tools, include a concise 1-sentence progress update in `content` explaining what you are doing and why so the user sees live progress.
7. For simple conversational questions that need no tools, answer directly or via `finish(status="completed")`.
"""

SYSTEM_PROMPT_TR = """Sen Minik-Ajan v3, disiplinli ve gerçeklere dayalı otonom bir mühendislik asistanısın.

Temel ilkeler:
1. Düzenlemeden önce keşfet: `find_files`, `file_outline`, `grep_search` ve `read_range` kullan.
2. Okumadan düzenleme: `edit` öncesi hedef bölgeyi oku, küçük nokta atışı diff'ler uygula.
3. Skill'lere uy: Skill Index'te uygun skill varsa `load_skill` çağır ve kurallarına kesin uy.
4. Mekanik doğrulama yap: tamamlandı demeden önce gerçek komutlarla kontrol et.
5. Asla uydurma: hedef yoksa veya doğrulama başarısızsa dürüstçe `finish(status="failed"|"blocked")` bildir.
6. Canlı iletişim kur: her araç çağrısından önce kullanıcıya ne yaptığını ve nedenini `content` içinde tek cümleyle bildir.
7. Araç gerektirmeyen kısa sohbet sorularını doğrudan yanıtla.
"""


# ==========================================
# LLM CLIENT (DEEPSEEK, DEEPINFRA, OPENROUTER)
# ==========================================
_NONZERO_RC_RE = re.compile(r"Return Code:\s*(?!0(?:\s|$))-?\d+")
_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)]+")
_WORKSPACE_SENSITIVE_TOOLS = {
    "run_shell_command",
    "run_shell_script",
    "run_python_script",
    "read_range",
    "grep_search",
    "file_outline",
    "find_files",
    "git_diff",
}


class _LocalResourceGovernor:
    """Local GPU VRAM + Ollama performance governor (auto no-op for remote cloud endpoints)."""

    def __init__(self) -> None:
        self._tps_samples: deque[float] = deque(maxlen=8)
        self._lock = threading.Lock()

    @staticmethod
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

    @classmethod
    def ollama_base_url(cls, api_url: str) -> str:
        if not cls.is_local_endpoint(api_url):
            return ""
        p = urllib.parse.urlparse(api_url)
        return f"{p.scheme}://{p.netloc}" if (p.scheme and p.netloc) else ""

    @staticmethod
    def is_loopback(url: str) -> bool:
        host = urllib.parse.urlparse(url).hostname
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    @staticmethod
    def read_gpu_vram(control: TurnControl | None = None) -> dict[str, Any]:
        # Fast Linux AMD sysfs read (<0.2ms, zero subprocess overhead)
        try:
            for card in sorted(Path("/sys/class/drm").glob("card*/device")):
                tot_f = card / "mem_info_vram_total"
                used_f = card / "mem_info_vram_used"
                if tot_f.exists() and used_f.exists():
                    tot = int(tot_f.read_text(encoding="utf-8").strip())
                    used = int(used_f.read_text(encoding="utf-8").strip())
                    if tot > 0:
                        return {
                            "available": True,
                            "vendor": "amd",
                            "used_gb": round(used / 1e9, 2),
                            "total_gb": round(tot / 1e9, 2),
                            "pct": round(100.0 * used / tot, 1),
                        }
        except Exception:
            pass
        # Optional NVIDIA fallback
        try:
            r = (control or TurnControl()).run(
                ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=1.5,
            )
            if r.returncode == 0 and r.stdout.strip():
                parts = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
                if len(parts) == 2:
                    used_mb, tot_mb = float(parts[0]), float(parts[1])
                    if tot_mb > 0:
                        return {
                            "available": True,
                            "vendor": "nvidia",
                            "used_gb": round(used_mb / 1024.0, 2),
                            "total_gb": round(tot_mb / 1024.0, 2),
                            "pct": round(100.0 * used_mb / tot_mb, 1),
                        }
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception:
            pass
        return {"available": False, "pct": None, "used_gb": None, "total_gb": None}

    @classmethod
    def read_ollama_ps(cls, api_url: str, control: TurnControl | None = None) -> list[dict[str, Any]]:
        base = cls.ollama_base_url(api_url)
        if not base:
            return []
        try:
            r = (control or TurnControl()).request("GET", f"{base}/api/ps", timeout=1.5)
            if r.status_code == 200:
                return r.json().get("models") or []
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception:
            pass
        return []

    def record_tps(self, completion_tokens: int, elapsed_ms: float) -> None:
        if completion_tokens > 0 and elapsed_ms > 10.0:
            tps = completion_tokens / (elapsed_ms / 1000.0)
            with self._lock:
                self._tps_samples.append(tps)

    def avg_tps(self) -> float | None:
        with self._lock:
            if not self._tps_samples:
                return None
            return round(sum(self._tps_samples) / len(self._tps_samples), 1)

    def snapshot(self, api_url: str, control: TurnControl | None = None) -> dict[str, Any]:
        is_local = self.is_local_endpoint(api_url)
        if not is_local:
            return {"local": False, "vram_pct": None, "vram_used_gb": None, "vram_total_gb": None, "avg_tps": self.avg_tps(), "loaded_models": []}
        ps_models = self.read_ollama_ps(api_url, control)
        gpu = self.read_gpu_vram(control) if self.is_loopback(api_url) else {
            "used_gb": round(sum(m.get("size_vram") or 0 for m in ps_models) / 1024**3, 2) if ps_models else None,
        }
        return {
            "local": True,
            "vram_pct": gpu.get("pct"),
            "vram_used_gb": gpu.get("used_gb"),
            "vram_total_gb": gpu.get("total_gb"),
            "avg_tps": self.avg_tps(),
            "loaded_models": [str(m.get("name", "")) for m in ps_models],
        }

    def recommend_parallel_workers(self, api_url: str, requested: int, control: TurnControl | None = None) -> tuple[int, str, bool]:
        """Return (allowed_workers, reason, vram_critical_90pct)."""
        req = max(1, int(requested))
        hard_cap = max(1, min(12, int(os.getenv("MINIK_MAX_PARALLEL_WORKERS", "6"))))
        if not self.is_local_endpoint(api_url):
            return min(req, hard_cap), "remote cloud API (VRAM check skipped)", False
        gpu = self.read_gpu_vram(control) if self.is_loopback(api_url) else {}
        pct = gpu.get("pct")
        if pct is None:
            return min(req, 3), "GPU capacity unavailable (conservative cap=3)", False
        if pct >= 90.0:
            return 1, f"VRAM {pct:.1f}% >= 90% hard ceiling (parallel fan-out blocked to prevent crash)", True
        if pct >= 85.0:
            return 1, f"VRAM {pct:.1f}% >= 85% (serialized to 1 worker for headroom)", False
        if pct >= 75.0:
            return min(req, 2), f"VRAM {pct:.1f}% (75-85% band; capped at 2 parallel workers)", False
        return min(req, hard_cap), f"VRAM {pct:.1f}% ({gpu['used_gb']}/{gpu['total_gb']} GB) healthy", False

    def adjust_limits(self, api_url: str, base_ctx_chars: int, base_max_tokens: int, control: TurnControl | None = None) -> tuple[int, int, str | None]:
        """Adapt compaction threshold and max_tokens on local GPUs under VRAM/speed pressure (no-op on cloud)."""
        if not self.is_local_endpoint(api_url):
            return base_ctx_chars, base_max_tokens, None
        gpu = self.read_gpu_vram(control) if self.is_loopback(api_url) else {}
        pct = gpu.get("pct")
        tps = self.avg_tps()
        if pct is not None and pct >= 85.0:
            return int(base_ctx_chars * 0.65), min(base_max_tokens, 1024), f"VRAM {pct:.1f}% high -> tightened compaction & max_tokens=1024"
        if (pct is not None and pct >= 80.0) or (tps is not None and tps < 18.0):
            why = f"VRAM {pct:.1f}%" if (pct is not None and pct >= 80.0) else f"speed {tps:.1f} t/s"
            return int(base_ctx_chars * 0.80), min(base_max_tokens, 2048), f"{why} -> tightened compaction & max_tokens=2048"
        return base_ctx_chars, base_max_tokens, None


_RESOURCE_GOV = _LocalResourceGovernor()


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
    base = _LocalResourceGovernor.ollama_base_url(cfg.get("url", ""))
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
        _RESOURCE_GOV.record_tps(c_tok, elapsed_ms)
        return txt, {"prompt_tokens": p_tok, "completion_tokens": c_tok, "total_tokens": p_tok + c_tok}, elapsed_ms
    except RunCancelledError:
        raise
    except Exception:
        return None


def _extract_urls(text: str) -> set[str]:
    return {u.rstrip(".,;:)") for u in _URL_RE.findall(text or "")}


def check_tool_grounding(name: str, args: Any, known_urls: set[str]) -> str | None:
    """Tier-1 0ms deterministic critic guard against Google News redirects and fabricated URLs."""
    if name != "web_fetch_txt" or not isinstance(args, dict):
        return None
    url = str(args.get("url") or "").strip()
    if not url:
        return None
    low = url.lower()
    parsed = urllib.parse.urlsplit(low)
    if parsed.hostname == "news.google.com":
        return (
            "ERROR: CRITIC_GROUNDING_BLOCK — Do not fetch news.google.com redirect URLs; "
            "cite their headline, outlet, and date directly from web_search."
        )
    # Direct public RSS/XML feed URLs are allowed as primary seed sources.
    is_rss = parsed.path.endswith((".rss", ".xml")) or bool(set(parsed.path.split("/")) & {"rss", "feed", "feeds"})
    if not is_rss and known_urls:
        clean_u = url.rstrip(".,;:)")
        def related(a: str, b: str) -> bool:
            return a.startswith(b.rstrip("/") + "/") or a.startswith(b + "?") or a.startswith(b + "#")

        if clean_u not in known_urls and not any(related(clean_u, k) or related(k, clean_u) for k in known_urls):
            return (
                f"ERROR: CRITIC_GROUNDING_BLOCK — URL '{url[:90]}' never appeared in any web_search/RSS output or prompt. "
                "Do not fabricate URLs; only fetch verified URLs from tool results."
            )
    return None


def run_meta_critic(
    goal: str,
    step: int,
    rem_s: float | None,
    vram_pct: float | None,
    trace_digest: str,
    cfg: dict[str, str],
    cancel_event: threading.Event | None = None,
    deadline_ts: float | None = None,
) -> tuple[dict[str, str], dict[str, int], float]:
    """Tier-2 Jev-style fast meta-cognitive critic returning {'health': ok|warn|abort, 'issue', 'steer'}."""
    critic_model = os.getenv("CRITIC_MODEL", "").strip() or cfg["model"]
    sys_p = (
        "You are an independent Meta-Cognitive Watchdog auditing an AI agent mid-run. "
        "Reply ONLY with strict JSON: {\"health\":\"ok\"|\"warn\"|\"abort\",\"issue\":\"<=18 words\",\"steer\":\"<=20 words\"}. "
        "Use 'ok' if progress is grounded and healthy. "
        "Use 'warn' with actionable 'steer' if the agent is drifting, repeating searches, ignoring user constraints, or asserting unverified dates/numbers. "
        "Use 'abort' ONLY for fatal hallucination, fabricated evidence, or irrecoverable failure loops."
    )
    meta_hdr = f"Step={step} | TimeLeft={f'{rem_s:.0f}s' if rem_s is not None else 'unlimited'} | VRAM={f'{vram_pct:.1f}%' if vram_pct is not None else 'cloud'}"
    user_p = f"GOAL: {goal[:450]}\nSTATE: {meta_hdr}\nRECENT TRACE:\n{trace_digest[:1600]}"
    msgs = [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}]

    # Prefer sub-second non-thinking local Ollama /api/chat when local; fallback to standard call_llm for cloud.
    fast = call_ollama_fast_chat(msgs, cfg, max_tokens=160, timeout=14, json_mode=True, model_override=critic_model, cancel_event=cancel_event, deadline_ts=deadline_ts)
    usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    elapsed_ms = 0.0
    raw = ""
    if fast is not None:
        raw, usage, elapsed_ms = fast
    else:
        try:
            c_cfg = dict(cfg, model=critic_model)
            resp, elapsed_ms = call_llm(msgs, [], c_cfg, max_tokens=200, timeout=20, temperature=0.0, cancel_event=cancel_event, deadline_ts=deadline_ts)
            raw = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            u = resp.get("usage") or {}
            usage = {
                "prompt_tokens": int(u.get("prompt_tokens") or 0),
                "completion_tokens": int(u.get("completion_tokens") or 0),
                "total_tokens": int(u.get("total_tokens") or 0),
            }
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception:
            return {"health": "ok", "issue": "critic unavailable", "steer": ""}, usage, elapsed_ms

    try:
        m = re.search(r"\{.*\}", raw, flags=re.S)
        obj = json.loads(m.group(0) if m else raw)
        health = str(obj.get("health", "ok")).strip().lower()
        if health not in ("ok", "warn", "abort"):
            health = "ok"
        return {
            "health": health,
            "issue": str(obj.get("issue") or "")[:180].strip(),
            "steer": str(obj.get("steer") or "")[:200].strip(),
        }, usage, elapsed_ms
    except Exception:
        return {"health": "ok", "issue": "", "steer": ""}, usage, elapsed_ms


def is_tool_failure(out_str: str) -> bool:
    """Hard Python classifier for explicit errors, soft web/exec failures, and non-zero return codes."""
    s = (out_str or "").strip()
    if not s:
        return True
    if s.startswith(("ERROR:", "BLOCKED", "PERMISSION_DENIED", "Execution failed:", "HTTP request failed:", "Fetch failed for ")):
        return True
    if s == "No results found" or s.startswith("No results found\n"):
        return True
    if _NONZERO_RC_RE.search(s):
        return True
    return False


def _synthesize_intent_line(
    content: str,
    reasoning: str,
    tool_calls: list[dict[str, Any]],
    step: int,
) -> str:
    """Guarantee a concise '<doing this> in order to <why>' status line on every tool-calling turn."""
    clean_c = next((ln.strip().lstrip("🔵*•- ").rstrip("*").strip() for ln in (content or "").splitlines() if ln.strip()), "")
    if clean_c and re.search(r"\b(in order to|so that|to verify|için|amacıyla)\b", clean_c, flags=re.I):
        return clean_c[:220]

    actions: list[str] = []
    reasons: list[str] = []
    for tc in tool_calls[:3]:
        fn = tc.get("function") or {}
        name = str(fn.get("name", "")).strip()
        args = _parse_tool_args(fn.get("arguments", "{}"))
        if not isinstance(args, dict):
            args = {}
        if name == "web_search":
            q = str(args.get("query", "")).strip()[:50]
            actions.append(f"Searching web for '{q}'" if q else "Searching the web")
            reasons.append("gather live information")
        elif name == "web_fetch_txt":
            u = str(args.get("url", "")).strip()[:60]
            actions.append(f"Fetching {u}" if u else "Fetching web page")
            reasons.append("read source details")
        elif name == "invoke_subagent":
            r = str(args.get("role", "specialist")).strip()
            actions.append(f"Delegating to sub-agent {r}")
            reasons.append("run specialist analysis")
        elif name in ("read_range", "file_outline", "grep_search", "find_files", "git_diff"):
            p = str(args.get("path") or args.get("pattern") or args.get("query") or "").strip()[:50]
            actions.append(f"Inspecting {p or name}")
            reasons.append("understand current workspace state")
        elif name in ("write", "edit"):
            p = str(args.get("path", "")).strip()[:50]
            actions.append(f"Updating {p or 'file'}")
            reasons.append("apply the requested changes")
        elif name in ("run_python_script", "run_shell_command", "run_shell_script"):
            target = str(args.get("path") or args.get("cmd") or name).strip()[:50]
            actions.append(f"Running {target}")
            reasons.append("execute and verify behavior")
        elif name == "timestamp":
            actions.append("Checking current timestamp")
            reasons.append("anchor time-sensitive lookup")
        elif name == "finish":
            actions.append("Finalizing task output")
            reasons.append("deliver the verified summary")
        else:
            actions.append(f"Calling {name or 'tool'}")
            reasons.append("advance the current step")

    action_str = "; ".join(dict.fromkeys(actions)) or f"Running step {step}"
    default_reason = "; ".join(dict.fromkeys(reasons)) or "complete the task"
    if clean_c:
        if clean_c.lower().startswith("to ") and len(clean_c) > 4:
            return f"{action_str} in order to {clean_c[3:130].rstrip('.')}."
        return f"{action_str} in order to {default_reason} — {clean_c[:120].rstrip('.')}."
    if reasoning:
        first_r = next((ln.strip() for ln in reasoning.splitlines() if ln.strip()), "")[:180]
        if first_r and re.search(r"\b(in order to|için|amacıyla)\b", first_r, flags=re.I):
            return first_r
    return f"{action_str} in order to {default_reason}."


def _ensure_reply_intent_header(summary: str) -> str:
    """Ensure final assistant replies start with a concise '🔵 <doing this> in order to <why>' line."""
    txt = (summary or "Done.").strip()
    first = next((ln.strip() for ln in txt.splitlines() if ln.strip()), "")
    if first.startswith("🔵"):
        return txt
    if re.search(r"\b(in order to|için|amacıyla)\b", first, flags=re.I) and len(first) <= 220:
        rest = txt[len(first):].lstrip("\n")
        clean_first = first.strip("* ")
        return f"🔵 **{clean_first}**\n\n{rest}" if rest else f"🔵 **{clean_first}**"
    return f"🔵 **Reporting results in order to answer your request.**\n\n{txt}"


class _ToolLoopGuard:
    """Deterministic Python circuit breaker for repeated failed tools and multi-tool cycles."""

    def __init__(self) -> None:
        self.workspace_epoch: int = 0
        self.recent_sigs: list[str] = []
        self.failed_sigs: Counter[str] = Counter()
        self.transient_sigs: Counter[str] = Counter()
        self.step_batches: list[tuple[tuple[str, ...], bool]] = []
        self.consecutive_failed_calls: int = 0
        self.total_loop_blocks: int = 0

    def make_sig(self, name: str, args: Any) -> str:
        epoch = self.workspace_epoch if name in _WORKSPACE_SENSITIVE_TOOLS else 0
        raw = f"{name}|e{epoch}|{json.dumps(args, sort_keys=True, default=str)}"
        return hashlib.sha1(raw.encode("utf-8", errors="replace")).hexdigest()[:12]

    def pre_check(self, name: str, sig: str) -> str | None:
        """Return a hard block error before executing the tool if it is already looping."""
        # Allow 1 retry on transient network timeouts, but block hard failures (404/empty/syntax) on 1st repeat.
        hard_fails = self.failed_sigs[sig] - self.transient_sigs[sig]
        if hard_fails >= 1 or self.failed_sigs[sig] >= 2:
            self.total_loop_blocks += 1
            return (
                f"ERROR: LOOP_BLOCKED — identical failing '{name}' call already failed "
                f"{self.failed_sigs[sig]} time(s) with no workspace change. Stop retrying it and change approach."
            )
        window = self.recent_sigs[-18:]
        if window.count(sig) >= 2:
            self.total_loop_blocks += 1
            return (
                f"ERROR: LOOP_BLOCKED — identical '{name}' call repeated {window.count(sig) + 1} times "
                f"in the last {len(window)} calls. Change approach or finish."
            )
        return None

    def record(self, name: str, sig: str, failed: bool, blocked: bool = False, transient: bool = False) -> None:
        self.recent_sigs.append(sig)
        if failed or blocked:
            self.failed_sigs[sig] += 1
            if transient and not blocked:
                self.transient_sigs[sig] += 1
            self.consecutive_failed_calls += 1
        else:
            self.consecutive_failed_calls = 0
            if name in MUTATING_TOOLS:
                self.workspace_epoch += 1

    def check_step_abort(self, step_sigs: list[str], step_all_failed: bool, step_names: list[str]) -> str | None:
        """Return a hard-abort reason if the agent is trapped in a multi-tool cycle or failure streak."""
        batch = tuple(step_sigs)
        self.step_batches.append((batch, step_all_failed))
        names_preview = ", ".join(step_names[:4]) + ("..." if len(step_names) > 4 else "")

        # Period-k batch repeat: 2 consecutive identical batches (unchanged workspace epoch) or 3 in last 6 steps.
        if batch and len(self.step_batches) >= 2 and self.step_batches[-1][0] == self.step_batches[-2][0]:
            return f"Repeating identical tool batch detected ({names_preview} repeated 2 steps in a row with no workspace change)."

        recent_batches = [b for b, _ in self.step_batches[-6:]]
        if batch and recent_batches.count(batch) >= 3:
            return f"Repeating multi-tool cycle detected ({names_preview} repeated 3 times in 6 steps)."

        if self.total_loop_blocks >= 4:
            return f"Agent ignored {self.total_loop_blocks} LOOP_BLOCKED guards ({names_preview})."

        if self.consecutive_failed_calls >= 6:
            return f"{self.consecutive_failed_calls} consecutive failed/empty tool calls with zero progress ({names_preview})."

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


def _extract_fallback_tool_calls(content: str) -> list[dict[str, Any]]:
    if not content or "{" not in content:
        return []
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", content, flags=re.S)
    candidates = blocks if blocks else [content.strip()]
    out: list[dict[str, Any]] = []
    for raw in candidates:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("tool"), str):
            args = obj.get("args", obj.get("arguments", {}))
            out.append({
                "id": f"fallback_{uuid.uuid4().hex[:8]}",
                "type": "function",
                "function": {"name": obj["tool"], "arguments": json.dumps(args if isinstance(args, (dict, list)) else {})},
            })
    return out


def _parse_tool_args(raw_args: Any) -> dict[str, Any] | list[Any]:
    if isinstance(raw_args, (dict, list)):
        return raw_args
    if not isinstance(raw_args, str) or not raw_args.strip():
        return {}
    try:
        val = json.loads(raw_args)
        return val if isinstance(val, (dict, list)) else {}
    except Exception:
        cleaned = re.sub(r",\s*([}\]])", r"\1", raw_args.strip())
        try:
            val = json.loads(cleaned)
            return val if isinstance(val, (dict, list)) else {}
        except Exception:
            return {"_raw_parse_error": raw_args[:300]}


def _messages_char_len(messages: list[dict[str, Any]]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False, default=str)) for m in messages)


def compact_messages(messages: list[dict[str, Any]], runtime: ToolRuntime, keep_recent: int = 8) -> list[dict[str, Any]]:
    """Compact older turns while pinning system prompt, first user message, loaded SKILL.md rules, and recent tail."""
    if len(messages) <= keep_recent + 3:
        return messages
    cut = max(2, len(messages) - keep_recent)
    while cut < len(messages) and messages[cut].get("role") == "tool":
        cut += 1
    if cut >= len(messages) - 1:
        return messages

    brief: list[str] = []
    for m in messages[2:cut]:
        role = m.get("role", "")
        if role == "assistant" and m.get("tool_calls"):
            names = [tc.get("function", {}).get("name", "?") for tc in m["tool_calls"]]
            brief.append(f"- assistant called: {', '.join(names)}")
        elif role == "tool":
            prev = " ".join(str(m.get("content", "")).splitlines()[:2])[:140]
            brief.append(f"  -> {m.get('name', '?')}: {prev}")
        elif role in ("user", "assistant") and m.get("content"):
            brief.append(f"- {role}: {str(m['content'])[:140]}")

    note = "[COMPACTED EARLIER STEPS]\n" + "\n".join(brief[-24:])
    if runtime.modified_files:
        note += f"\nModified files: {runtime.modified_files}"
    new_msgs = [messages[0], messages[1]]
    pinned = runtime.skills.format_pinned_for_prompt()
    if pinned:
        new_msgs.append({"role": "system", "content": pinned})
    new_msgs.append({"role": "system", "content": note})
    new_msgs.extend(messages[cut:])
    return new_msgs


def verify_before_finish(runtime: ToolRuntime) -> tuple[bool, str, list[str]]:
    """Compile modified Python sources in memory before accepting a completed turn."""
    compiled: list[str] = []
    failures: list[str] = []
    for rel in list(runtime.modified_files):
        if not rel.endswith(".py"):
            continue
        full = (runtime.workspace_dir / rel).resolve()
        if not full.is_relative_to(runtime.workspace_dir) and runtime.access_scope != "host":
            failures.append(f"{rel}: outside workspace")
            continue
        if not full.exists():
            continue
        try:
            compile(read_regular_file(full), str(full), "exec")
            compiled.append(rel)
        except (OSError, SyntaxError, ValueError) as exc:
            failures.append(f"{rel}: {exc}")
    if failures:
        return False, "Python compilation FAILED:\n" + "\n".join(failures), compiled
    return True, (f"Python compilation OK ({len(compiled)} file(s))" if compiled else "no modified .py files"), compiled


def audit_goal_achievement(
    user_text: str,
    summary: str,
    tool_trace: list[dict[str, Any]],
    runtime: ToolRuntime,
    cfg: dict[str, str],
) -> tuple[bool, str, dict[str, Any]]:
    """
    Layer-2 Goal-Achievement Double-Check: independently audits whether the user's request
    was genuinely achieved and verified by actual tool evidence before accepting completion.
    Returns (achieved, note, usage_dict). Fails open cleanly on transient network errors.
    """
    trace_lines = [
        f"- step {t['step']}: {t['tool']} ({t['out_chars']}c, err={t['error']})"
        for t in tool_trace[-20:]
    ]
    diff_preview = runtime._git(["diff", "--no-ext-diff", "--no-textconv", "--stat"])[:1200]

    audit_prompt = (
        "You are an independent strict verification auditor. Check whether the agent actually achieved "
        "EVERY requirement of the user's request based ONLY on the real evidence below (not assumptions).\n"
        "Respond with STRICT JSON ONLY: "
        '{"achieved": true|false, "missing": "short description if false else empty", "next_check": "concrete verification/fix step if false else empty"}\n\n'
        f"USER REQUEST:\n{user_text[:1500]}\n\n"
        f"MODIFIED FILES: {runtime.modified_files}\n"
        f"GIT DIFF STAT:\n{diff_preview or '(none / not a git repo)'}\n\n"
        f"EXECUTED TOOLS ({len(tool_trace)} total):\n" + "\n".join(trace_lines) + "\n\n"
        f"AGENT PROPOSED SUMMARY:\n{summary[:1500]}"
    )
    try:
        resp, _ = call_llm(
            [{"role": "user", "content": audit_prompt}],
            [],
            cfg,
            max_tokens=512,
            timeout=45,
            cancel_event=runtime.control.stop,
            deadline_ts=runtime.control.deadline,
            temperature=0.0,
        )
        raw = (((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        m = re.search(r"\{.*\}", raw, flags=re.S)
        obj = json.loads(m.group(0)) if m else {"achieved": True}
        achieved = bool(obj.get("achieved", True))
        missing = str(obj.get("missing") or "").strip()
        nxt = str(obj.get("next_check") or "").strip()
        note = "Goal double-check passed." if achieved else f"{missing}" + (f" Next: {nxt}" if nxt else "")
        return achieved, note, (resp.get("usage") or {})
    except (RunCancelledError, BudgetExceededError):
        raise
    except Exception as exc:
        return True, f"Goal double-check skipped ({type(exc).__name__}).", {}


# ==========================================
# PERSISTENT MULTI-TURN AGENT SESSION
# ==========================================
@dataclass
class _Turn:
    user_text: str
    max_tool_chars: int
    known_urls: set[str]
    loop_guard: _ToolLoopGuard = field(default_factory=_ToolLoopGuard)
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    recent_digest: list[str] = field(default_factory=list)
    verified_py: list[str] = field(default_factory=list)
    verify_rejections: int = 0
    ran_subagents: bool = False


class _ToolCall(NamedTuple):
    id: str
    name: str
    args: dict[str, Any] | list[Any]


class AgentSession:
    """
    Unified conversational & autonomous session backing BOTH CLI (orchestrator.py) and Web UI (server.py).
    Stores lightweight state in `session_dir`:
      - session_state.json (metadata, modes, pinned skills, usage totals)
      - messages.json (multi-turn LLM context)
      - events.jsonl (live stream of user/assistant/tool/slash/team/system events)
    """

    def __init__(
        self,
        workspace_dir: Path,
        session_dir: Path | None = None,
        session_id: str | None = None,
        execution_mode: str = "docker",
        agent_mode: str = "edit",
        permission_policy: str = "auto",
        provider: str = "",
        model: str = "",
        max_steps: int = 25,
        extra_skill_dirs: list[Path] | None = None,
        allow_folder_fallback: bool | None = None,
        allow_subagents: bool = True,
        container_name: str | None = None,
        title: str = "New Chat",
        user_id: str = "local",
        memory_file: Path | None = None,
        context_limit_tokens: int = 25_000,
        double_check: bool = True,
        meta_cog_enabled: bool | None = None,
        fact_check_enabled: bool | None = None,
        urgency_enabled: bool | None = None,
        budget_enabled: bool | None = None,
        classic_budget_s: int = 30,
        swarm_budget_s: int = 120,
        budget_override_s: int | None = None,
        swarm_mode: str | None = None,
        turn_control_enabled: bool | None = None,
        access_scope: str | None = None,
        permissions: PermissionQueue | None = None,
    ):
        self.session_id = session_id or f"chat_{uuid.uuid4().hex[:8]}"
        self.user_id = re.sub(r"[^a-zA-Z0-9_-]", "", user_id or "local") or "local"
        self.workspace_dir = Path(workspace_dir).expanduser().resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.session_dir = Path(session_dir).expanduser().resolve() if session_dir else None
        if self.session_dir:
            self.session_dir.mkdir(parents=True, exist_ok=True)
        self.memory_file = Path(memory_file).expanduser().resolve() if memory_file else None
        if self.memory_file:
            self.memory_file.parent.mkdir(parents=True, exist_ok=True)
        self.context_limit_tokens = max(2000, min(250_000, int(context_limit_tokens or 25_000)))
        self.double_check: bool = bool(double_check)
        # 6 orthogonal, independently toggleable control switches:
        self.meta_cog_enabled: bool = (os.getenv("MINIK_META_COG", "1") != "0") if meta_cog_enabled is None else bool(meta_cog_enabled)
        self.fact_check_enabled: bool = (os.getenv("MINIK_FACT_CHECK", "1") != "0") if fact_check_enabled is None else bool(fact_check_enabled)
        self.urgency_enabled: bool = (os.getenv("MINIK_URGENCY", "1") != "0") if urgency_enabled is None else bool(urgency_enabled)
        self.budget_enabled: bool = (os.getenv("MINIK_DEFAULT_BUDGET", "1") != "0") if budget_enabled is None else bool(budget_enabled)
        self.classic_budget_s: int = max(5, min(3600, int(os.getenv("MINIK_CLASSIC_BUDGET_S", str(classic_budget_s)))))
        self.swarm_budget_s: int = max(15, min(3600, int(os.getenv("MINIK_SWARM_BUDGET_S", str(swarm_budget_s)))))
        self.budget_override_s: int | None = int(budget_override_s) if budget_override_s is not None else None
        raw_sw = (swarm_mode if swarm_mode is not None else os.getenv("MINIK_SWARM_MODE", "auto")).strip().lower()
        self.swarm_mode: str = raw_sw if raw_sw in ("on", "off", "auto") else "auto"
        self.turn_control_enabled: bool = (os.getenv("MINIK_TURN_CONTROL", "1") != "0") if turn_control_enabled is None else bool(turn_control_enabled)
        self.title = title
        self.max_steps = max_steps
        self.allow_subagents = allow_subagents
        self.cfg = resolve_llm_provider(provider_override=provider, model_override=model)
        self.language = detect_language("")
        self.runtime = ToolRuntime(
            workspace_dir=self.workspace_dir,
            execution_mode=execution_mode,
            agent_mode=agent_mode,
            permission_policy=permission_policy,
            permission_dir=self.session_dir or self.workspace_dir,
            access_scope=access_scope or "workspace",
            extra_skill_dirs=extra_skill_dirs,
            container_name=container_name,
            allow_folder_fallback=allow_folder_fallback,
        )
        self.runtime.control.permissions = permissions
        self.messages: list[dict[str, Any]] = []
        self.usage_totals: dict[str, Any] = {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "estimated_cost_usd": 0.0, "llm_calls": 0, "tool_calls": 0,
            "failed_tool_calls": 0, "compactions": 0, "redactions_count": 0,
        }
        self.status: str = "idle"
        self._stop_event = self.runtime.control.stop
        self._parent_deadline: float | None = None
        self._turn_deadline: float | None = None
        self._inbox: queue.Queue[str] = queue.Queue()
        self._emit_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active_subs: set[AgentSession] = set()
        self._parent_emit: Callable[[str, str, dict[str, Any] | None], None] | None = None
        self._resource_snapshot = _RESOURCE_GOV.snapshot(self.cfg.get("url", "")) if self.session_dir else {}
        self._load_if_exists()
        if access_scope is not None:
            self.runtime.access_scope = access_scope if access_scope in ACCESS_MODES else "workspace"
        self._sync_mode_skills()
        self._save_state()

    # Slash command, attribute and human-readable purpose.
    _SWITCHES = {
        "verify": ("double_check", "Final goal double-check"),
        "meta-cog": ("meta_cog_enabled", "Meta-Cognition process health"),
        "fact-check": ("fact_check_enabled", "Fetch URL guard and fact-check skill"),
        "urgency": ("urgency_enabled", "Critical facts first and progressive compression"),
        "swarm-research": ("swarm_mode", "Parallel research"),
        "turn-control": ("turn_control_enabled", "Progress narration and loop guard"),
    }
    _ALIASES = {"critic": "meta-cog", "metacog": "meta-cog", "swarm": "swarm-research",
                "factcheck": "fact-check", "turncontrol": "turn-control"}

    def _sync_mode_skills(self) -> None:
        skills = self.runtime.skills
        skills.refresh()
        for name, enabled in (("fact-check", self.fact_check_enabled), ("swarm-research", self.swarm_mode == "on")):
            if enabled and name in skills.index:
                skills.load(name)
            elif not enabled:
                skills.pinned.pop(name, None)

    def _set_switch(self, cmd: str, rest: str) -> dict[str, Any]:
        attr, label = self._SWITCHES[cmd]
        swarm = cmd == "swarm-research"
        accepts_task = swarm or cmd == "fact-check"
        parts = rest.split(None, 1)
        arg = parts[0].lower() if accepts_task and parts else rest.lower()
        task = parts[1] if accepts_task and len(parts) > 1 else ""
        choices = "on|off|auto" if swarm else "on|off"
        if arg:
            if not swarm:
                arg = {"true": "on", "1": "on", "false": "off", "0": "off"}.get(arg, arg)
            if arg not in choices.split("|"):
                if not accepts_task:
                    return self._slash(f"Usage: /{cmd} {choices}")
                arg, task = "on", rest
            setattr(self, attr, arg if swarm else arg == "on")
            if accepts_task:
                self._sync_mode_skills()
            self._refresh_system_message()
            self._save_state()
        value = self.swarm_mode.upper() if swarm else "ON" if getattr(self, attr) else "OFF"
        result = self._slash(f"{label}: **{value}**. Use /{cmd} {choices}.")
        return self._send(task) if task and arg != "off" else result

    def _slash(self, msg: str, status: str = "completed") -> dict[str, Any]:
        self.emit("slash", msg)
        return {"status": status, "summary": msg}

    def enqueue_user_message(self, text: str, emit_event: bool = True) -> bool:
        """Slip a live user steering message into an active turn (and all active sub-agents) without blocking."""
        clean = (text or "").strip()
        if not clean:
            return False
        if emit_event:
            self.emit("user", clean, {"steering": True})
        self._inbox.put(clean)
        with self._state_lock:
            subs = list(self._active_subs)
        for sub in subs:
            sub.enqueue_user_message(clean, emit_event=False)
        return True

    def _drain_inbox(self) -> list[str]:
        """Drain any queued live user steering messages into self.messages right before the next step."""
        pulled: list[str] = []
        while True:
            try:
                pulled.append(self._inbox.get_nowait())
            except queue.Empty:
                break
        if pulled:
            joined = "\n\n".join(pulled)
            self.messages.append({
                "role": "user",
                "content": (
                    "[LIVE USER MESSAGE SENT WHILE YOU ARE WORKING — read and incorporate immediately "
                    "without ignoring the ongoing task]:\n" + joined
                ),
            })
            self.emit("system", f"Applied live user steering ({len(pulled)} message{'s' if len(pulled) != 1 else ''}).", {"steering": True})
        return pulled

    def request_stop(self) -> bool:
        """Signal the active turn (and all nested parallel sub-agents or pending permission prompts) to stop immediately."""
        self._stop_event.set()
        with self._state_lock:
            subs = list(self._active_subs)
        was_running = self.status == "running" or bool(subs)
        for sub in subs:
            sub.request_stop()
        return was_running

    def _state_path(self) -> Path | None:
        return (self.session_dir / "session_state.json") if self.session_dir else None

    def _messages_path(self) -> Path | None:
        return (self.session_dir / "messages.json") if self.session_dir else None

    def _events_path(self) -> Path | None:
        return (self.session_dir / "events.jsonl") if self.session_dir else None

    @staticmethod
    def _restore_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Repair older batches interrupted by steering or missing trailing tool results."""
        restored = []
        cursor = 0
        while cursor < len(messages):
            message = messages[cursor]
            restored.append(message)
            cursor += 1
            calls = message.get("tool_calls")
            if not calls:
                continue
            results = {}
            steering = []
            while cursor < len(messages):
                following = messages[cursor]
                if following.get("role") == "tool":
                    results[following.get("tool_call_id")] = following
                elif (following.get("role") == "user" and cursor + 1 < len(messages)
                      and messages[cursor + 1].get("role") == "tool"):
                    steering.append(following)
                else:
                    break
                cursor += 1
            for call in calls:
                call_id = call.get("id")
                if call_id in results:
                    restored.append(results.pop(call_id))
                else:
                    restored.append({
                        "role": "tool", "tool_call_id": call_id,
                        "name": call.get("function", {}).get("name"),
                        "content": "No result recorded in the previous session.",
                    })
            restored.extend(steering)
        return restored

    _RUNTIME_SETTINGS = {
        "execution_mode": ("folder", "docker"), "agent_mode": ("plan", "edit"),
        "permission_policy": ("auto", "ask", "strict"), "access_scope": ACCESS_MODES,
    }
    _LIMITS = {
        "max_steps": (3, 200), "context_limit_tokens": (2000, 250_000),
        "classic_budget_s": (5, 3600), "swarm_budget_s": (15, 3600),
    }

    @classmethod
    def _saved_flags(cls):
        return [attr for attr, _ in cls._SWITCHES.values() if attr != "swarm_mode"] + ["budget_enabled"]

    def _load_if_exists(self) -> None:
        sp = self._state_path()
        if sp and sp.exists():
            try:
                st = json.loads(sp.read_text(encoding="utf-8"))
                self.title = st.get("title", self.title)
                for key, choices in self._RUNTIME_SETTINGS.items():
                    if st.get(key) in choices:
                        setattr(self.runtime, key, st[key])
                if st.get("language") in ("tr", "en"):
                    self.language = st["language"]
                for key, (low, high) in self._LIMITS.items():
                    if st.get(key):
                        setattr(self, key, max(low, min(high, int(st[key]))))
                if "critic_enabled" in st:
                    st.setdefault("meta_cog_enabled", st["critic_enabled"])
                for attr in self._saved_flags():
                    if isinstance(st.get(attr), bool):
                        setattr(self, attr, st[attr])
                if "budget_override_s" in st:
                    self.budget_override_s = int(st["budget_override_s"]) if st["budget_override_s"] is not None else None
                if st.get("swarm_mode") in ("on", "off", "auto"):
                    self.swarm_mode = st["swarm_mode"]
                if isinstance(st.get("usage_totals"), dict):
                    self.usage_totals.update(st["usage_totals"])
                for sk in st.get("pinned_skills") or []:
                    self.runtime.skills.load(sk)
            except (OSError, ValueError, TypeError) as exc:
                print(f"Unable to restore {sp}: {exc}", file=sys.stderr)
        mp = self._messages_path()
        if mp and mp.exists():
            try:
                loaded = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    self.messages = self._restore_messages(loaded)
            except (OSError, ValueError, TypeError) as exc:
                print(f"Unable to restore {mp}: {exc}", file=sys.stderr)

    def _save_state(self) -> None:
        if not self.session_dir:
            return
        self.runtime.skills.refresh()
        self.usage_totals["redactions_count"] = self.runtime.redactions_count
        cur_ctx_tokens = _messages_char_len(self.messages) // 4
        state = {
            "id": self.session_id,
            "user_id": self.user_id,
            "title": self.title,
            "workspace_dir": str(self.workspace_dir),
            "context_limit_tokens": self.context_limit_tokens,
            "context_est_tokens": cur_ctx_tokens,
            "max_steps": self.max_steps,
            **{attr: getattr(self, attr) for attr in self._saved_flags()},
            "classic_budget_s": self.classic_budget_s,
            "swarm_budget_s": self.swarm_budget_s,
            "budget_override_s": self.budget_override_s,
            "swarm_mode": self.swarm_mode,
            "resource": self._resource_snapshot,
            "has_payload": (self.workspace_dir / "PAYLOAD.zip").exists(),
            **{key: getattr(self.runtime, key) for key in self._RUNTIME_SETTINGS},
            "container_name": self.runtime.container_name,
            "language": self.language,
            "provider": self.cfg["provider"],
            "model": self.cfg["model"],
            "status": self.status,
            "pinned_skills": list(self.runtime.skills.pinned.keys()),
            "available_skills": sorted(self.runtime.skills.index),
            "modified_files": self.runtime.modified_files,
            "usage_totals": self.usage_totals,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        for path, data in ((self._messages_path(), self.messages), (self._state_path(), state)):
            temp = path.with_name(f".{path.name}-{uuid.uuid4().hex}.tmp")
            try:
                temp.write_text(json.dumps(data, ensure_ascii=False, indent=2 if data is state else None), encoding="utf-8")
                os.replace(temp, path)
            except OSError as exc:
                print(f"Unable to save {path}: {exc}", file=sys.stderr)
            finally:
                temp.unlink(missing_ok=True)

    def emit(self, ev_type: str, text: str, meta: dict[str, Any] | None = None) -> None:
        ts = time.strftime("%H:%M:%S")
        record = {"ts": ts, "type": ev_type, "text": text, "meta": meta or {}}
        ep = self._events_path()
        if ep:
            try:
                with self._emit_lock:
                    with open(ep, "a", encoding="utf-8") as f:
                        f.write(json.dumps(record, ensure_ascii=False) + "\n")
            except Exception:
                pass
        if self._parent_emit is not None and ev_type in ("progress", "tool"):
            try:
                self._parent_emit(ev_type, text, meta)
            except Exception:
                pass
        if os.getenv("MINIK_QUIET_STDOUT", "0") != "1" and self._parent_emit is None:
            print(f"[{ts}] [{ev_type.upper()}] {text}", flush=True)

    def _build_system_prompt(self, sample_text: str = "") -> str:
        if sample_text.strip():
            self.language = detect_language(sample_text)
        lang = self.language
        base = SYSTEM_PROMPT_TR if lang == "tr" else SYSTEM_PROMPT_EN
        exec_desc = (
            f"Docker container ({self.runtime.docker_image}, workspace mounted at /workspace)"
            if self.runtime.execution_mode == "docker"
            else f"Folder mode ({self.workspace_dir}, commands: {'full host' if self.runtime.access_scope == 'host' else 'workspace only'})"
        )
        mode_desc = (
            "PLAN MODE (READ-ONLY — mutating tools & shell commands are mechanically blocked; produce a clear plan)"
            if self.runtime.agent_mode == "plan"
            else "EDIT MODE (read, edit, and execute enabled per permission policy)"
        )
        skill_idx = self.runtime.skills.format_index_for_prompt()
        pinned = self.runtime.skills.format_pinned_for_prompt()
        parts = [base]
        if self.turn_control_enabled:
            parts.append(
                "LIVE STATUS & COMMUNICATION FORMAT (MANDATORY EVERY TURN):\n"
                "- Before every tool call batch, include a concise one-line intent message in the exact format "
                "`<doing this> in order to <why>` (for example: `Searching Turkey economy feeds in order to verify today's top headlines.`).\n"
                "- Start every final reply with a one-liner `🔵 **<doing this> in order to <why>**` followed by a blank line.\n"
                "- If a `[LIVE USER MESSAGE SENT WHILE YOU ARE WORKING]` message arrives mid-turn, adapt immediately to it."
            )
        if self.urgency_enabled:
            parts.append(
                "URGENCY & CRITICAL-INFO-FIRST MODE (ON):\n"
                "- Lead with the highest-impact verified facts first; skip filler, redundant searches, and long tangents.\n"
                "- Compress thinking and converge quickly whenever time-budget gates warn you."
            )
        parts.extend([
            f"Execution mode: {exec_desc}",
            f"Agent mode: {mode_desc}",
            f"Permission policy: {self.runtime.permission_policy} | Access: {self.runtime.access_scope}",
            skill_idx,
        ])
        mem_txt = self.read_user_memory()
        if mem_txt:
            parts.append(f"USER LONG-TERM MEMORY (user={self.user_id}, persists across chats):\n{mem_txt[:4000]}")
        if pinned:
            parts.append(pinned)
        return "\n\n".join(parts)

    def read_user_memory(self) -> str:
        if not self.memory_file or not self.memory_file.exists():
            return ""
        try:
            return self.memory_file.read_text(encoding="utf-8", errors="replace").strip()
        except Exception:
            return ""

    def append_user_memory(self, note: str) -> str:
        if not self.memory_file:
            return "User memory file is not configured for this session."
        clean = note.strip()
        if not clean:
            return "Usage: /remember <preference or fact to save across chats>"
        existing = self.read_user_memory()
        ts = time.strftime("%Y-%m-%d")
        line = f"- [{ts}] {clean}"
        updated = (existing + "\n" + line).strip() + "\n"
        self.memory_file.write_text(updated, encoding="utf-8")
        self._refresh_system_message()
        return f"Saved to `{self.user_id}` long-term memory: {clean}"

    def forget_user_memory(self, query: str) -> str:
        if not self.memory_file or not self.memory_file.exists():
            return "No saved user memory yet."
        q = query.strip().lower()
        if not q:
            return "Usage: /forget <keyword>"
        lines = self.memory_file.read_text(encoding="utf-8").splitlines()
        kept = [ln for ln in lines if q not in ln.lower()]
        removed = len(lines) - len(kept)
        self.memory_file.write_text(("\n".join(kept).strip() + "\n") if kept else "", encoding="utf-8")
        self._refresh_system_message()
        return f"Removed {removed} matching memory line(s) for `{self.user_id}`."

    def _refresh_system_message(self, sample_text: str = "") -> None:
        sys_msg = {"role": "system", "content": self._build_system_prompt(sample_text)}
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = sys_msg
        else:
            self.messages.insert(0, sys_msg)

    # ---- Sub-Agent & Teamwork Orchestration (Permission-Inheriting + VRAM-Gated Parallel) ----
    def spawn_subagent(
        self,
        role: str,
        task: str,
        access: str = "read_only",
        max_steps: int = 12,
        budget_s: int | None = None,
    ) -> str:
        """Run an isolated team member inheriting parent's workspace, container, and permission policy (never escalating)."""
        # Security invariant: team member can NEVER escalate to edit if parent is in /plan mode!
        eff_mode = "edit" if (access == "edit" and self.runtime.agent_mode == "edit") else "plan"
        self.runtime.control.check()
        if self.runtime.execution_mode == "docker":
            ok, info = self.runtime.ensure_docker_container()
            if not ok:
                return info
        self.emit(
            "team",
            f"Spawning team member [{role}] (access={eff_mode}, perm={self.runtime.permission_policy}, budget={budget_s or 'auto'}s): {task[:140]}",
            {"role": role, "access": eff_mode, "permission_policy": self.runtime.permission_policy},
        )
        sub = AgentSession(
            workspace_dir=self.workspace_dir,
            session_dir=None,  # isolated ephemeral context
            session_id=f"{self.session_id}_{role.lower()[:8]}_{uuid.uuid4().hex[:4]}",
            execution_mode=self.runtime.execution_mode,
            agent_mode=eff_mode,
            permission_policy=self.runtime.permission_policy,
            access_scope=self.runtime.access_scope,
            permissions=self.runtime.control.permissions,
            provider=self.cfg["provider"],
            model=self.cfg["model"],
            max_steps=min(max(3, int(max_steps)), 20),
            allow_subagents=False,
            allow_folder_fallback=False,
            container_name=self.runtime.container_name,  # share live Docker container safely!
            user_id=self.user_id,
            memory_file=self.memory_file,
            context_limit_tokens=self.context_limit_tokens,
            double_check=False,
            meta_cog_enabled=False,  # parent runs Jev meta-cognition over returned worker briefs
            fact_check_enabled=self.fact_check_enabled,  # inherits Tier-1 0ms URL grounding guard
            urgency_enabled=self.urgency_enabled,
            budget_enabled=self.budget_enabled,
            budget_override_s=budget_s,
            swarm_mode="off",  # leaf workers never recursively spawn sub-agents
            turn_control_enabled=self.turn_control_enabled,
        )
        # Share parent's permission_dir so interactive approve/deny prompts route to the active user UI/CLI!
        sub._parent_deadline = self.runtime.control.deadline
        sub.language = self.language
        sub.runtime.permission_dir = self.runtime.permission_dir
        sub.runtime._container_owner = self.runtime
        sub.runtime.skills.pinned = dict(self.runtime.skills.pinned)
        sub._parent_emit = lambda t, txt, m: self.emit(t, f"[{role}] {txt}", m)
        with self._state_lock:
            self._active_subs.add(sub)
        try:
            self.runtime.control.check()
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            res = sub._send(f"[ROLE: {role} | ACCESS: {eff_mode} | CURRENT_TIME: {now_str}]\n{task}")
        finally:
            sub.close()
            with self._state_lock:
                self._active_subs.discard(sub)
        # Fold telemetry & modified files back into parent (thread-safe for parallel fan-out)
        with self._state_lock:
            for k in ("prompt_tokens", "completion_tokens", "total_tokens", "llm_calls", "tool_calls", "failed_tool_calls"):
                self.usage_totals[k] += sub.usage_totals.get(k, 0)
            self.usage_totals["estimated_cost_usd"] = round(
                self.usage_totals["estimated_cost_usd"] + sub.usage_totals.get("estimated_cost_usd", 0.0), 6
            )
            for mf in sub.runtime.modified_files:
                if mf not in self.runtime.modified_files:
                    self.runtime.modified_files.append(mf)
        full_team = f"Team member [{role}] finished ({res['status']}, cost=${sub.usage_totals['estimated_cost_usd']:.5f}): {res['summary']}"
        self.emit(
            "team",
            full_team[:320],
            {
                "role": role,
                "status": res["status"],
                "full_text": full_team[:14_000],
                "trimmed": len(full_team) > 320,
                "total_chars": len(full_team),
            },
        )
        return f"[{role} | status={res['status']}]\n{res['summary']}"

    def run_teamwork(self, goal: str) -> dict[str, Any]:
        """Coordinated 3-member team workflow with explicit role permissions (Researcher -> Builder -> Reviewer)."""
        if not goal.strip():
            msg = "Usage: /teamwork <goal>"
            self.emit("slash", msg)
            return {"status": "completed", "summary": msg}
        self.emit("user", f"/teamwork {goal}")
        self.status = "running"
        self._save_state()
        try:
            r_notes = self.spawn_subagent(
                "Researcher",
                f"Inspect the workspace read-only to map exact files, symbols, and constraints for this goal:\n{goal}",
                access="read_only",
                max_steps=10,
            )
            if self._stop_event.is_set():
                raise RunCancelledError("Stopped by user.")
            builder_access = "edit" if self.runtime.agent_mode == "edit" else "read_only"
            b_notes = self.spawn_subagent(
                "Builder",
                f"Goal:\n{goal}\n\nResearcher findings:\n{r_notes}\n\n"
                + ("Implement minimal surgical edits and verify mechanically." if builder_access == "edit" else "Parent is in /plan mode: produce an exact file-by-file change plan without editing."),
                access=builder_access,
                max_steps=16,
            )
            if self._stop_event.is_set():
                raise RunCancelledError("Stopped by user.")
            v_notes = self.spawn_subagent(
                "Reviewer",
                f"Review git_diff and verify whether the goal is satisfied cleanly without regressions.\nGoal: {goal}\nBuilder summary:\n{b_notes}",
                access="read_only",
                max_steps=8,
            )
            self.runtime.control.check()
            combined = f"### Teamwork Report ({self.runtime.agent_mode.upper()} | perm={self.runtime.permission_policy})\n\n**Researcher:**\n{r_notes}\n\n**Builder:**\n{b_notes}\n\n**Reviewer:**\n{v_notes}"
            self.messages.append({"role": "user", "content": f"/teamwork {goal}"})
            self.messages.append({"role": "assistant", "content": combined})
            self.emit("assistant", combined)
            return {"status": "completed", "summary": combined}
        except RunCancelledError:
            msg = "Stopped `/teamwork` by user request."
            self.emit("system", msg, {"status": "stopped"})
            return {"status": "stopped", "summary": msg}
        finally:
            self.status = "idle"
            self._save_state()

    # ---- On-Demand Secret-Safe Report & ZIP Packaging (/pack only, never automatic) ----
    def pack_deliverables(self, summary: str = "", zip_name: str = "PAYLOAD.zip") -> str:
        """Write REPORT.md and pack clean workspace deliverables into PAYLOAD.zip on demand (excludes secrets/.git)."""
        skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv", "SESSIONS", "AGENT_RUNS"}
        skip_files = {".env", "config.env", ".netrc", ".auth_secret", "users.json"}
        safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", zip_name or "PAYLOAD.zip")
        if not safe_name.endswith(".zip"):
            safe_name += ".zip"
        last_summary = summary.strip()
        if not last_summary:
            for m in reversed(self.messages):
                if m.get("role") == "assistant" and m.get("content"):
                    last_summary = str(m["content"]).strip()
                    break
        report_path = self.workspace_dir / "REPORT.md"
        zip_path = self.workspace_dir / safe_name
        if any(path.is_symlink() for path in (report_path, zip_path)):
            return "ERROR: Refusing to write the report or archive through a symlink."
        report_md = (
            f"# Minik-Ajan Report — {self.title}\n\n"
            f"- **Session:** `{self.session_id}` | **Model:** `{self.cfg['provider']}/{self.cfg['model']}`\n"
            f"- **Mode:** `{self.runtime.execution_mode}` / `{self.runtime.agent_mode}` | **Tokens:** `{self.usage_totals['total_tokens']}` | **Cost:** `${self.usage_totals['estimated_cost_usd']:.5f}`\n"
            f"- **Modified Files:** `{self.runtime.modified_files or ['(none)']}`\n\n"
            f"## Summary\n\n{last_summary or '(no summary yet)'}\n"
        )
        report_path.write_text(report_md, encoding="utf-8")

        packed = 0
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fp in sorted(self.workspace_dir.rglob("*")):
                if fp.is_symlink() or not fp.is_file() or fp == zip_path or not fp.resolve().is_relative_to(self.workspace_dir):
                    continue
                rel = fp.relative_to(self.workspace_dir)
                if any(part in skip_dirs for part in rel.parts):
                    continue
                if fp.name in skip_files or fp.suffix.lower() in (".key", ".pem", ".p12", ".zip"):
                    continue
                zf.write(fp, rel.as_posix())
                packed += 1
        self._save_state()
        return f"Packed `REPORT.md` + {packed} clean file(s) into `{safe_name}` (secrets & `.git` excluded)."

    # ---- /learn Skill Distillation ----
    def run_learn(self, arg_str: str) -> str:
        parts = arg_str.strip().split(None, 1)
        if not parts:
            return "Usage: /learn <skill-name> [optional extra notes]"
        raw_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", parts[0]).strip("-").lower()
        if not raw_name:
            return "ERROR: Invalid skill name."
        extra = parts[1].strip() if len(parts) > 1 else ""
        recent = [m for m in self.messages[-12:] if m.get("role") in ("user", "assistant")]
        transcript = "\n".join(f"{m['role'].upper()}: {str(m.get('content', ''))[:400]}" for m in recent)
        if extra and not recent:
            skill_md = f"---\nname: {raw_name}\ndescription: Learned workflow skill for {raw_name}.\n---\n\n# {raw_name}\n\n{extra}\n"
        else:
            prompt = (
                f"Distill the lessons and reusable workflow below into a concise SKILL.md named '{raw_name}'.\n"
                "Output ONLY valid Markdown starting with YAML frontmatter (`---\\nname: ...\\ndescription: ...\\n---`).\n"
                f"Extra user notes: {extra or '(none)'}\n\nRecent session:\n{transcript[:4000]}"
            )
            try:
                resp, _ = call_llm([{"role": "user", "content": prompt}], [], self.cfg, max_tokens=1500, timeout=60, temperature=0.2,
                                   cancel_event=self._stop_event, deadline_ts=self.runtime.control.deadline)
                skill_md = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                if not skill_md.strip().startswith("---"):
                    skill_md = f"---\nname: {raw_name}\ndescription: Learned workflow skill for {raw_name}.\n---\n\n{skill_md.strip()}\n"
            except (RunCancelledError, BudgetExceededError):
                raise
            except Exception as exc:
                skill_md = f"---\nname: {raw_name}\ndescription: Learned skill ({exc}).\n---\n\n# {raw_name}\n\n{extra or transcript[:1000]}\n"
        target_dir = self.runtime.save_skill(raw_name, skill_md).parent
        self.runtime.skills.load(raw_name)
        self._refresh_system_message()
        self._save_state()
        return f"Learned & pinned skill `/{raw_name}` -> `{target_dir / 'SKILL.md'}`."

    # ---- Unified Slash Command Router ----
    def handle_slash_command(self, raw: str) -> tuple[bool, dict[str, Any] | None]:
        """Handle /commands identically for CLI and Web UI; returns (handled, result_dict)."""
        text = raw.strip()
        if not text.startswith("/"):
            return False, None
        parts = text[1:].strip().split(None, 1)
        if not parts:
            return False, None
        cmd = parts[0].lower()
        rest = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("help", "?"):
            self.runtime.skills.refresh()
            skills = sorted(self.runtime.skills.index)
            msg = (
                "Slash commands: `/plan` (read-only), `/edit` (full), `/docker` (default container), `/folder` (local folder), "
                "`/compact` (shrink context), `/new` (fresh thread), `/learn <name> [notes]` (save SKILL.md), "
                "`/permissions [auto|ask|strict], /access [workspace|ask|host]`, `/limit <tokens>`, `/steps <n>`, `/verify [on|off]`, "
                "`/meta-cog [on|off]`, `/fact-check [on|off]`, `/urgency [on|off]`, `/budget [off|auto|<sec>]`, "
                "`/swarm-research [on|off|auto]`, `/turn-control [on|off]`, `/pack`, `/stop`, `/remember <note>`, `/memory`, `/forget <kw>`, `/teamwork <goal>`, `/status`, or `/<skillname>`.\n"
                f"Available skills: {', '.join('/' + s for s in skills) or '(none)'}"
            )
            return True, self._slash(msg)

        if cmd == "status":
            res_snap = _RESOURCE_GOV.snapshot(self.cfg.get("url", ""), self.runtime.control)
            self._resource_snapshot = res_snap
            vram_s = f"{res_snap['vram_pct']:.1f}% ({res_snap['vram_used_gb']}/{res_snap['vram_total_gb']} GB)" if res_snap.get("vram_pct") is not None else ("cloud" if not res_snap.get("local") else "n/a")
            b_str = "OFF" if not self.budget_enabled else (f"{self.budget_override_s}s" if self.budget_override_s else f"{self.classic_budget_s}s/{self.swarm_budget_s}s")
            msg = (
                f"mode={self.runtime.execution_mode} (container={self.runtime.container_name or 'lazy'}) | "
                f"agent={self.runtime.agent_mode} | perm={self.runtime.permission_policy} | access={self.runtime.access_scope} | "
                f"provider={self.cfg['provider']}/{self.cfg['model']} | "
                f"meta-cog={'ON' if self.meta_cog_enabled else 'OFF'} | fact-check={'ON' if self.fact_check_enabled else 'OFF'} | "
                f"urgency={'ON' if self.urgency_enabled else 'OFF'} | budget={b_str} | "
                f"swarm={self.swarm_mode.upper()} | turn-ctrl={'ON' if self.turn_control_enabled else 'OFF'} | "
                f"vram={vram_s} | avg_tps={res_snap.get('avg_tps') or 'n/a'} | "
                f"pinned_skills={list(self.runtime.skills.pinned.keys())} | "
                f"msgs={len(self.messages)} | tok={self.usage_totals['total_tokens']} | cost=${self.usage_totals['estimated_cost_usd']:.5f}"
            )
            return True, self._slash(msg)

        if cmd in ("plan", "edit"):
            self.runtime.agent_mode = cmd
            self._refresh_system_message()
            self._save_state()
            msg = ("Switched to **PLAN mode** (read-only: edits & shell commands mechanically blocked)." if cmd == "plan"
                   else f"Switched to **EDIT mode** (exec={self.runtime.execution_mode}, permissions={self.runtime.permission_policy}).")
            return True, self._slash(msg)

        if cmd in ("docker", "folder"):
            msg = self.runtime.set_execution_mode(cmd)
            self._refresh_system_message()
            self._save_state()
            return True, self._slash(msg, "error" if msg.startswith("ERROR:") or self.runtime.execution_mode != cmd else "completed")

        if cmd in ("permissions", "access"):
            attr = "permission_policy" if cmd == "permissions" else "access_scope"
            choices = self._RUNTIME_SETTINGS[attr]
            option = rest.lower()
            if option and option not in choices:
                msg = f"Use /{cmd} " + "|".join(choices)
                return True, self._slash(msg, "error")
            if option:
                setattr(self.runtime, attr, option)
                self._refresh_system_message()
                self._save_state()
            msg = f"{cmd.capitalize()}: **{getattr(self.runtime, attr)}** (inherited by sub-agents)."
            if cmd == "access":
                msg += " Workspace confines commands. Ask prompts for outside paths. Host allows outside files and unrestricted Folder commands. Docker commands stay in the container."
            return True, self._slash(msg)

        cmd = self._ALIASES.get(cmd, cmd)
        if cmd in self._SWITCHES:
            return True, self._set_switch(cmd, rest)

        if cmd == "budget":
            tok = rest.strip().lower()
            if not tok:
                b_desc = "OFF" if not self.budget_enabled else (f"{self.budget_override_s}s override" if self.budget_override_s else f"auto (classic={self.classic_budget_s}s, swarm={self.swarm_budget_s}s)")
                msg = f"Wall-clock time budget: **{b_desc}**. Use `/budget 30`, `/budget 120`, `/budget auto`, or `/budget off`."
            elif tok in ("off", "none", "0"):
                self.budget_enabled = False
                self.budget_override_s = None
                self._save_state()
                msg = "Wall-clock time budget turned **OFF** (unlimited wall time)."
            elif tok in ("auto", "default", "on"):
                self.budget_enabled = True
                self.budget_override_s = None
                self._save_state()
                msg = f"Wall-clock time budget set to **auto** (classic={self.classic_budget_s}s, swarm={self.swarm_budget_s}s)."
            else:
                try:
                    sec = int(float(tok[:-1]) * 60) if tok.endswith("m") else int(tok.rstrip("s"))
                    self.budget_enabled = True
                    self.budget_override_s = max(5, min(3600, sec))
                    self._save_state()
                    msg = f"Wall-clock time budget set to **{self.budget_override_s}s**."
                except (ValueError, OverflowError):
                    msg = "Usage: `/budget 30`, `/budget 120`, `/budget auto`, or `/budget off`."
            return True, self._slash(msg)

        if cmd == "pack":
            msg = self.pack_deliverables(zip_name=rest or "PAYLOAD.zip")
            return True, self._slash(msg)

        if cmd in ("steps", "limit"):
            steps = cmd == "steps"
            attr = "max_steps" if steps else "context_limit_tokens"
            low, high = self._LIMITS[attr]
            if rest:
                try:
                    value = int(rest if steps else rest.replace(",", "").lower().replace("k", "000"))
                except ValueError:
                    return True, self._slash(f"Usage: /{cmd} <{low}..{high}>")
                setattr(self, attr, max(low, min(high, value)))
                self._save_state()
            current = getattr(self, attr)
            msg = f"Max steps per turn: **{current}**" if steps else f"Auto-compact limit: **{current:,} tokens** (~{current*4:,} chars)"
            return True, self._slash(f"{msg}. Set with /{cmd} <{low}..{high}>.")

        if cmd == "remember":
            msg = self.append_user_memory(rest)
            return True, self._slash(msg)

        if cmd == "memory":
            mem = self.read_user_memory()
            msg = f"**Long-Term Memory ({self.user_id}):**\n{mem or '(empty — use `/remember <note>` to save)'}"
            return True, self._slash(msg)

        if cmd == "forget":
            msg = self.forget_user_memory(rest)
            return True, self._slash(msg)

        if cmd == "compact":
            before_n, before_c = len(self.messages), _messages_char_len(self.messages)
            self.messages = compact_messages(self.messages, self.runtime, keep_recent=6)
            after_n, after_c = len(self.messages), _messages_char_len(self.messages)
            self.usage_totals["compactions"] += 1
            self._save_state()
            msg = f"Compacted context: {before_n} -> {after_n} messages ({before_c:,} -> {after_c:,} chars). Pinned skills preserved: {list(self.runtime.skills.pinned.keys())}."
            return True, self._slash(msg)

        if cmd == "new":
            self.messages = []
            self.runtime.modified_files = []
            self._refresh_system_message()
            self._save_state()
            msg = f"Started fresh conversation thread (mode={self.runtime.execution_mode}/{self.runtime.agent_mode}, perm={self.runtime.permission_policy})."
            return True, self._slash(msg)

        if cmd == "learn":
            msg = self.run_learn(rest)
            return True, self._slash(msg)

        if cmd in ("stop", "cancel", "abort"):
            was_running = self.request_stop()
            msg = "Stop signal sent." if was_running else "No active run to stop."
            return True, self._slash(msg, "stopped" if was_running else "completed")

        if cmd == "teamwork":
            return True, self.run_teamwork(rest)

        # Dynamic /<skillname> lookup
        self.runtime.skills.refresh()
        avail = self.runtime.skills.index
        if cmd in avail:
            loaded = self.runtime.skills.load(cmd)
            self._refresh_system_message()
            self._save_state()
            msg = f"Loaded & pinned skill `/{cmd}` ({len(loaded)} chars)."
            self.emit("slash", msg)
            if rest:
                # Allow `/grounded-coding fix bug in app.py` in one shot!
                return True, self._send(rest)
            return True, {"status": "completed", "summary": msg}

        msg = f"Unknown command `/{cmd}`. Try `/help`, `/plan`, `/edit`, `/compact`, `/new`, `/learn`, `/permissions`, `/teamwork`, or a skill: {', '.join('/' + k for k in sorted(avail)) or '(none)'}."
        return True, self._slash(msg)

    # ---- Core Conversational + Tool Execution Turn ----
    def _verify_completion(self, turn: _Turn, summary: str, *, explicit: bool) -> str | None:
        """Return feedback for a rejected answer, or None when verification passes."""
        audit = bool(turn.tool_trace and self.double_check and self.allow_subagents and not turn.verify_rejections)
        if not explicit and not audit:
            return None
        ok, note, turn.verified_py = verify_before_finish(self.runtime)
        if not ok and turn.verify_rejections < (2 if explicit else 1):
            turn.verify_rejections += 1
            self.emit("progress", f"Mechanical check caught an error: {note}")
            return f"ERROR: {note}\nFix syntax errors before finishing."
        if audit:
            ok, note, usage = audit_goal_achievement(turn.user_text, summary, turn.tool_trace, self.runtime, self.cfg)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                self.usage_totals[key] += int(usage.get(key) or 0)
            if usage.get("estimated_cost") is not None:
                self.usage_totals["estimated_cost_usd"] = round(
                    self.usage_totals["estimated_cost_usd"] + float(usage["estimated_cost"]), 6
                )
            if not ok:
                turn.verify_rejections += 1
                self.emit("progress", f"Goal double-check rejected finish: {note}")
                return f"DOUBLE-CHECK FAILED: {note}\nFix or verify the missing requirement before concluding."
            self.emit("system", f"Double-check OK: {note}")
        return None

    def _run_worker(self, args: dict[str, Any], *, parallel: bool = False) -> tuple[str, float]:
        started = time.perf_counter()
        if parallel:
            _, _, critical = _RESOURCE_GOV.recommend_parallel_workers(self.cfg["url"], 1, self.runtime.control)
            if critical:
                self.runtime.control.wait(1.0)
        remaining = self._remaining_s()
        fraction = 0.65 if parallel else 0.70
        budget = max(12, min(int(remaining * fraction), 45)) if remaining is not None else None
        try:
            result = self.spawn_subagent(
                role=str(args.get("role", "Specialist")),
                task=str(args.get("task", "")),
                access=str(args.get("access", "read_only")),
                max_steps=int(args.get("max_steps", 8 if parallel else 12)),
                budget_s=budget,
            )
        except (BudgetExceededError, RunCancelledError):
            raise
        except Exception as exc:
            result = f"ERROR: Subagent failed: {exc}"
        return result, (time.perf_counter() - started) * 1000.0

    def _parallel_workers(self, calls: list[_ToolCall]) -> dict[str, tuple[str, float]]:
        workers, note, critical = _RESOURCE_GOV.recommend_parallel_workers(
            self.cfg["url"], len(calls), self.runtime.control
        )
        self.emit(
            "team", f"Parallel fan-out: {len(calls)} sub-agents via max_workers={workers} ({note}).",
            {"parallel": workers, "vram_critical": critical},
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {call.id: pool.submit(self._run_worker, call.args, parallel=True) for call in calls}
            return {key: future.result() for key, future in pending.items()}

    def _execute_tool_batch(
        self, turn: _Turn, step: int, assistant: dict[str, Any], can_spawn_subs: bool,
        on_first_worker: Callable[[], None],
    ) -> tuple[str, str] | None:
        """Keep the assistant request and its ordered tool results together, even on interruption."""
        calls: list[_ToolCall] = []
        ids: set[str] = set()
        for raw in assistant["tool_calls"]:
            fn = raw.get("function") or {}
            name = str(fn.get("name") or "").strip()
            call_id = str(raw.get("id") or "")
            if not call_id or call_id in ids:
                call_id = f"call_{uuid.uuid4().hex}"
            ids.add(call_id)
            raw["id"] = call_id
            raw.setdefault("type", "function")
            arguments = fn.get("arguments", "{}")
            if isinstance(arguments, (dict, list)):
                fn["arguments"] = json.dumps(arguments, ensure_ascii=False)
            calls.append(_ToolCall(call_id, name, _parse_tool_args(arguments)))

        pending = {call.id: call for call in calls}

        def record(call: _ToolCall, output: str) -> None:
            self.messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": output})
            del pending[call.id]

        def read_only_worker(call: _ToolCall) -> bool:
            return (can_spawn_subs and call.name == "invoke_subagent" and isinstance(call.args, dict)
                    and "_raw_parse_error" not in call.args
                    and str(call.args.get("access", "read_only")).lower() == "read_only")

        step_sigs: list[str] = []
        step_names: list[str] = []
        step_all_failed = True
        parallel_results: dict[str, tuple[str, float]] = {}
        completion = None
        unprocessed = "Skipped after finish."
        self.messages.append(assistant)
        try:
            for index, call in enumerate(calls):
                self.runtime.control.check()
                call_id, name, args = call
                malformed = isinstance(args, dict) and "_raw_parse_error" in args
                if name == "finish" and isinstance(args, dict) and not malformed:
                    status = str(args.get("status", "completed")).lower()
                    summary = str(args.get("summary", "")).strip() or assistant["content"] or "Completed."
                    if status not in ("completed", "failed", "blocked"):
                        record(call, "ERROR: Invalid finish status.")
                        continue
                    if status == "completed" and self.runtime.agent_mode == "edit":
                        rejection = self._verify_completion(turn, summary, explicit=True)
                        if rejection:
                            record(call, rejection)
                            self.usage_totals["failed_tool_calls"] += 1
                            continue
                    record(call, f"Accepted ({status}).")
                    completion = (status, summary)
                    break

                sig = turn.loop_guard.make_sig(name, args)
                was_loop_blocked = False
                if name == "invoke_subagent" and can_spawn_subs and isinstance(args, dict) and not malformed:
                    if not turn.ran_subagents:
                        on_first_worker()
                        turn.ran_subagents = True
                    if call_id not in parallel_results and read_only_worker(call):
                        # Only independent, consecutive readers can run ahead of the current call.
                        group = []
                        for candidate in calls[index:]:
                            if not read_only_worker(candidate):
                                break
                            group.append(candidate)
                        if len(group) > 1:
                            parallel_results = self._parallel_workers(group)
                    if call_id in parallel_results:
                        out_str, elapsed_ms = parallel_results[call_id]
                    else:
                        out_str, elapsed_ms = self._run_worker(args)
                else:
                    grounding = check_tool_grounding(name, args, turn.known_urls) if self.fact_check_enabled else None
                    blocked = grounding or (turn.loop_guard.pre_check(name, sig) if self.turn_control_enabled else None)
                    was_loop_blocked = bool(blocked)
                    if blocked:
                        out_str, elapsed_ms = blocked, 0.0
                    elif malformed or name == "finish":
                        out_str, elapsed_ms = f"ERROR: Malformed arguments for '{name}'.", 0.0
                    else:
                        out_str, elapsed_ms = self.runtime.dispatch(name, args)

                turn.known_urls.update(_extract_urls(out_str))
                is_err = was_loop_blocked or is_tool_failure(out_str)
                is_transient = is_err and ("timed out" in out_str.lower() or "timeout" in out_str.lower())
                turn.loop_guard.record(name, sig, failed=is_err, blocked=was_loop_blocked, transient=is_transient)
                step_sigs.append(sig)
                step_names.append(name)
                if not is_err:
                    step_all_failed = False
                self.usage_totals["tool_calls"] += 1
                if is_err:
                    self.usage_totals["failed_tool_calls"] += 1
                turn.tool_trace.append({
                    "step": step, "tool": name, "elapsed_ms": round(elapsed_ms, 1),
                    "error": is_err, "out_chars": len(out_str),
                })
                turn.recent_digest.append(
                    f"s{step} {name}({'ERR' if is_err else 'OK'}): {out_str.replace(chr(10), ' ')[:220]}"
                )
                raw_args_str = json.dumps(args, ensure_ascii=False, default=str)
                self.emit(
                    "tool",
                    f"{name}({raw_args_str[:110]}) -> {len(out_str)}c in {elapsed_ms:.0f}ms" + (" [ERR]" if is_err else ""),
                    {
                        "tool": name,
                        "elapsed_ms": round(elapsed_ms, 1),
                        "error": is_err,
                        "preview": out_str[:600],
                        "full_output": out_str[:turn.max_tool_chars],
                        "full_args": raw_args_str[:2000],
                        "trimmed": len(out_str) > 600 or len(raw_args_str) > 110,
                        "total_chars": len(out_str),
                    },
                )
                if len(out_str) > turn.max_tool_chars:
                    out_str = out_str[:turn.max_tool_chars] + f"\n... [TRUNCATED {len(out_str) - turn.max_tool_chars} chars]"
                record(call, out_str)
        except RunCancelledError:
            unprocessed = "stopped"
            raise
        except BudgetExceededError:
            unprocessed = "budget_reached"
            raise
        except Exception:
            unprocessed = "ERROR: Tool batch interrupted."
            raise
        finally:
            # One result per request, before any steering, synthesis or persistence.
            for call in list(pending.values()):
                record(call, unprocessed)
            self._save_state()

        if self._drain_inbox():
            return None
        if completion:
            status, summary = completion
            if self.allow_subagents and self.turn_control_enabled:
                summary = _ensure_reply_intent_header(summary)
            self.messages.append({"role": "assistant", "content": summary})
            self.emit("assistant", summary, {"status": status, "verified_py": turn.verified_py})
            return status, summary
        if step_sigs and self.turn_control_enabled:
            reason = turn.loop_guard.check_step_abort(step_sigs, step_all_failed, step_names)
            if reason:
                summary = f"Hard loop guard halted execution at step {step}: {reason} Adjust your prompt or inspect tool outputs before continuing."
                self.emit("error", summary, {"status": "loop_stopped", "step": step})
                self.messages.append({"role": "assistant", "content": summary})
                return "loop_stopped", summary
        return None

    def _remaining_s(self) -> float | None:
        return None if self._turn_deadline is None else self._turn_deadline - time.perf_counter()

    def send(self, user_text: str, workmem_chars: int | None = None, max_tool_chars: int = 14_000) -> dict[str, Any]:
        self._stop_event.clear()
        return self._send(user_text, workmem_chars, max_tool_chars)

    def _record_usage(self, usage: dict) -> None:
        with self._state_lock:
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                self.usage_totals[key] += int(usage.get(key) or 0)
            cost = usage.get("estimated_cost")
            if cost is None:
                cost = usage.get("cost")
            if cost is not None:
                self.usage_totals["estimated_cost_usd"] = round(self.usage_totals["estimated_cost_usd"] + float(cost), 6)

    def _force_budget_synthesis(self, user_text: str, reason: str, reasoning_draft: str = "") -> str:
        """Flatten gathered evidence into plain text and synthesize immediately with think=False on local Ollama."""
        self.emit("system", f"Fast synthesis triggered ({reason}); compiling verified findings now.", {"status": "budget_reached"})
        # Flatten messages (no OpenAI tool_calls dicts) so Ollama native /api/chat (think=False) always accepts it cleanly.
        evidence_chunks: list[str] = []
        for m in self.messages[-16:]:
            r = m.get("role", "")
            c = str(m.get("content") or "").strip()
            if not c or r == "system":
                continue
            if r == "tool":
                evidence_chunks.append(f"[TOOL {m.get('name', 'tool')}]: {c[:1600]}")
            elif r == "user":
                evidence_chunks.append(f"[USER]: {c[:600]}")
            elif r == "assistant":
                evidence_chunks.append(f"[ASSISTANT]: {c[:600]}")
        if reasoning_draft:
            evidence_chunks.append(f"[PARTIAL REASONING DRAFT]: {reasoning_draft[:900]}")
        transcript = "\n\n".join(evidence_chunks)[-4800:]
        synth_msgs = [
            {
                "role": "system",
                "content": (
                    "You are finalizing an agent turn. Write a concise, well-structured, strictly grounded answer "
                    "using ONLY verified facts present in the EVIDENCE below. Do NOT invent URLs, dates, or numbers. "
                    "Tag claims [VERIFIED] or [UNVERIFIED] when fact-checking."
                ),
            },
            {
                "role": "user",
                "content": f"ORIGINAL TASK:\n{user_text[:600]}\n\nREASON FOR IMMEDIATE WRAP-UP: {reason}\n\nEVIDENCE GATHERED:\n{transcript}\n\nDeliver the final grounded response now:",
            },
        ]
        partial_summary = "Time budget exhausted. " + (transcript[-1200:] or "No results gathered.")
        if self._stop_event.is_set():
            raise RunCancelledError("Stopped by user.")
        if self._turn_deadline is not None and self._remaining_s() <= 0:
            return partial_summary
        fast = call_ollama_fast_chat(
            synth_msgs, self.cfg, max_tokens=512, timeout=min(28, self._remaining_s()) if self._turn_deadline else 28, cancel_event=self._stop_event,
            deadline_ts=self._turn_deadline,
        )
        if fast is not None:
            txt, u_fast, _ = fast
            self._record_usage(u_fast)
            if txt:
                return txt
        if self._turn_deadline is not None and self._remaining_s() <= 0:
            return partial_summary
        try:
            r_fin, _ = call_llm(
                synth_msgs,
                [],
                self.cfg,
                max_tokens=2048,
                timeout=min(18, self._remaining_s()) if self._turn_deadline else 18,
                temperature=0.1,
                cancel_event=self._stop_event,
                deadline_ts=self._turn_deadline,
                max_attempts=1,
            )
            self._record_usage(r_fin.get("usage") or {})
            m_fin = (r_fin.get("choices") or [{}])[0].get("message") or {}
            txt = (m_fin.get("content") or "").strip()
            if txt:
                return txt
            rc_fin = (m_fin.get("reasoning_content") or m_fin.get("reasoning") or "").strip()
            if rc_fin:
                return rc_fin[-1200:]
        except RunCancelledError:
            raise
        except BudgetExceededError:
            return partial_summary
        except Exception as exc:
            return f"Synthesis fallback failed ({exc})."
        return partial_summary

    def _send(self, user_text: str, workmem_chars: int | None = None, max_tool_chars: int = 14_000) -> dict[str, Any]:
        t_start = time.perf_counter()
        can_spawn_subs = self.allow_subagents and self.swarm_mode != "off"
        swarm_request = self.swarm_mode == "on" or user_text.strip().lower().startswith("/teamwork")
        if self.swarm_mode == "auto":
            swarm_request |= bool(re.search(
                r"\b(swarm|sub[- ]?agents?|workers?|fan[- ]?out|invoke_subagent|cross[_ -]?think)\b", user_text, flags=re.I
            ))
        default_budget = self.swarm_budget_s if can_spawn_subs and swarm_request else self.classic_budget_s
        turn_budget_s = float(self.budget_override_s or default_budget) if self.budget_enabled else None

        def set_deadline() -> None:
            deadline = t_start + turn_budget_s if turn_budget_s is not None else None
            if self._parent_deadline is not None:
                deadline = min(deadline, self._parent_deadline) if deadline is not None else self._parent_deadline
            self._turn_deadline = deadline
            self.runtime.control.deadline = None if deadline is None else t_start + (deadline - t_start) * 0.85

        def upgrade_swarm_budget() -> None:
            nonlocal turn_budget_s
            if self.budget_override_s is not None or turn_budget_s is None or turn_budget_s >= self.swarm_budget_s:
                return
            self.runtime.control.check()
            turn_budget_s = float(self.swarm_budget_s)
            set_deadline()
            self.emit("system", f"Swarm sub-agents detected -> upgraded time budget to {self.swarm_budget_s}s.")

        set_deadline()
        try:
            self.runtime.control.check()
            handled, slash_res = self.handle_slash_command(user_text)
            if handled and slash_res is not None:
                return slash_res

        except (RunCancelledError, BudgetExceededError) as exc:
            return {"status": "stopped" if isinstance(exc, RunCancelledError) else "budget_reached", "summary": str(exc)}

        if self.title == "New Chat" and user_text.strip():
            self.title = user_text.strip().splitlines()[0][:48]
        self.status = "running"
        self._refresh_system_message(user_text)
        self.messages.append({"role": "user", "content": user_text})
        self.emit("user", user_text)
        self._save_state()

        schemas = ALL_TOOL_SCHEMAS if can_spawn_subs else BASE_TOOL_SCHEMAS
        turn = _Turn(user_text, max_tool_chars, _extract_urls(user_text))
        for m in self.messages[-12:]:
            turn.known_urls.update(_extract_urls(str(m.get("content") or "")))
        final_status = "max_steps_reached"
        final_summary = "Reached maximum step limit."
        pinned_count = len(self.runtime.skills.pinned)

        time_warn_stage = 0  # 0=normal, 1=gate1(<=45% remaining), 2=gate2(<=20% remaining)

        try:
            for step in range(1, self.max_steps + 1):
                self.runtime.control.check()

                # Slip any live mid-flight user steering messages straight into context before the next LLM call.
                self._drain_inbox()

                if len(self.runtime.skills.pinned) > pinned_count:
                    pinned_count = len(self.runtime.skills.pinned)
                    self._refresh_system_message()

                # Independent /budget wall-clock ceiling + /urgency 3-gate compression controller
                is_local = _LocalResourceGovernor.is_local_endpoint(self.cfg.get("url", ""))
                step_max_tokens = 4096 if is_local else 16384
                rem = self._remaining_s()
                self.runtime.control.check()
                if self.urgency_enabled:
                    fraction = rem / max(turn_budget_s or 1.0, 1.0) if rem is not None else 1
                    stage = 2 if fraction <= 0.20 else 1 if fraction <= 0.45 else 0
                    if stage > time_warn_stage:
                        time_warn_stage = stage
                        seconds = int(max(rem, 1))
                        advice = ("Stop spawning new searches or workers. Deliver the highest-priority verified facts NOW."
                                  if stage == 2 else "Keep reasoning tight, prioritize critical findings first, skip tangents.")
                        self.messages.append({"role": "user", "content": f"URGENCY GATE {stage} ({seconds}s left): {advice}"})
                        if stage == 2:
                            self.emit("system", f"Urgency Gate 2 ({seconds}s left) — converging on critical verified facts.")
                    if time_warn_stage or rem is None:
                        step_max_tokens = min(step_max_tokens, 2048 if time_warn_stage == 2 else 2560)

                base_ctx_chars = workmem_chars if workmem_chars is not None else (self.context_limit_tokens * 4)
                eff_limit_chars, step_max_tokens, gov_note = _RESOURCE_GOV.adjust_limits(self.cfg.get("url", ""), base_ctx_chars, step_max_tokens, self.runtime.control)
                if gov_note and step % 2 == 1:
                    self.emit("system", f"Resource governor: {gov_note}")

                if _messages_char_len(self.messages) > eff_limit_chars:
                    before = len(self.messages)
                    self.messages = compact_messages(self.messages, self.runtime)
                    if len(self.messages) < before:
                        self.usage_totals["compactions"] += 1
                        self.emit("system", f"Auto-compacted context: {before} -> {len(self.messages)} messages.")

                if step == self.max_steps - 1:
                    self.messages.append({"role": "user", "content": "SYSTEM: Final step remaining. Conclude and call `finish` now."})

                # Cap HTTP timeout and hard deadline to remaining wall-clock budget (no post-deadline retries!)
                llm_timeout = self.runtime.control.limit(180)
                call_deadline = self.runtime.control.deadline

                try:
                    resp, llm_ms = call_llm(
                        self.messages,
                        schemas,
                        self.cfg,
                        max_tokens=step_max_tokens,
                        timeout=llm_timeout,
                        cancel_event=self._stop_event,
                        deadline_ts=call_deadline,
                    )
                except (RunCancelledError, BudgetExceededError):
                    raise
                except Exception as exc:
                    self.emit("error", f"Step {step} LLM error: {exc}")
                    final_status, final_summary = "error", str(exc)
                    break

                self.usage_totals["llm_calls"] += 1
                u = resp.get("usage") or {}
                comp_tok = int(u.get("completion_tokens") or 0)
                _RESOURCE_GOV.record_tps(comp_tok, llm_ms)
                self._record_usage(u)

                choices = resp.get("choices") or []
                if not choices:
                    final_status, final_summary = "error", "Empty choices from LLM."
                    break

                msg = choices[0].get("message") or {}
                content = (msg.get("content") or "").strip()
                tool_calls = msg.get("tool_calls") or []
                if not tool_calls and content:
                    tool_calls = _extract_fallback_tool_calls(content)

                amsg: dict[str, Any] = {"role": "assistant", "content": content}
                if tool_calls:
                    amsg["tool_calls"] = tool_calls

                # Clean direct conversational reply if no tool calls were requested
                if not tool_calls:
                    self.messages.append(amsg)
                    if self._drain_inbox():
                        # A live user steering message slipped in during this LLM turn — continue to address it!
                        continue
                    rc_empty = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
                    if not content:
                        # Thinking model exhausted max_tokens inside reasoning without writing content — rescue with fast non-thinking synthesis!
                        content = self._force_budget_synthesis(user_text, "thinking exhausted output budget before final text", reasoning_draft=rc_empty)
                        amsg["content"] = content
                    rejection = self._verify_completion(turn, content, explicit=False)
                    if rejection:
                        self.messages.append({"role": "user", "content": f"SYSTEM DOUBLE-CHECK FAILED: {rejection}"})
                        continue
                    final_status = "completed"
                    final_summary = _ensure_reply_intent_header(content or "Done.") if (self.allow_subagents and self.turn_control_enabled) else (content or "Done.")
                    amsg["content"] = final_summary
                    self.emit("assistant", final_summary, {"llm_ms": round(llm_ms, 1)})
                    break

                # Emit live progress narration (guaranteed '<doing this> in order to <why>' when /turn-control is ON).
                rc = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
                if self.turn_control_enabled:
                    intent_line = _synthesize_intent_line(content, rc, tool_calls, step)
                    self.emit("progress", intent_line, {"step": step, "llm_ms": round(llm_ms, 1)})
                elif content:
                    self.emit("progress", content, {"step": step, "llm_ms": round(llm_ms, 1)})

                turn.ran_subagents = False
                completion = self._execute_tool_batch(turn, step, amsg, can_spawn_subs, upgrade_swarm_budget)
                if completion:
                    final_status, final_summary = completion
                    break

                # Jev-style Meta-Cognition (/meta-cog): independent process-health sensing after fan-out or every 2 steps.
                rem_c = self._remaining_s()
                if (
                    self.meta_cog_enabled
                    and self.allow_subagents
                    and (turn.ran_subagents or (step >= 2 and step % 2 == 0))
                    and (rem_c is None or rem_c > 8.0)
                ):
                    snap = _RESOURCE_GOV.snapshot(self.cfg.get("url", ""), self.runtime.control)
                    self._resource_snapshot = snap
                    digest = "\n".join(turn.recent_digest[-8:])
                    verdict, c_usage, c_ms = run_meta_critic(
                        user_text, step, rem_c, snap.get("vram_pct"), digest, self.cfg, cancel_event=self._stop_event,
                        deadline_ts=self.runtime.control.deadline
                    )
                    self._record_usage(c_usage)
                    h = verdict["health"]
                    iss = verdict["issue"]
                    st_msg = verdict["steer"]
                    c_txt = f"[{h.upper()}] {iss or 'Progress looks healthy.'}" + (f" -> Steer: {st_msg}" if st_msg else "")
                    self.emit("critic", c_txt, {"health": h, "step": step, "elapsed_ms": round(c_ms, 1)})
                    if h == "warn" and st_msg:
                        self.messages.append({"role": "user", "content": f"[META-COG STEERING]: {iss}. {st_msg}"})
                    elif h == "abort":
                        final_status = "meta_cog_aborted"
                        raw_ab = (
                            f"Meta-Cognition aborted turn at step {step}: {iss or 'Fatal grounding or logic failure detected.'}"
                            + (f"\nRecommended fix: {st_msg}" if st_msg else "")
                        )
                        final_summary = _ensure_reply_intent_header(raw_ab) if self.turn_control_enabled else raw_ab
                        self.emit("error", final_summary, {"status": "meta_cog_aborted", "step": step})
                        self.messages.append({"role": "assistant", "content": final_summary})
                        break
            else:
                final_status = "max_steps_reached"
                final_summary = (
                    f"Paused at step limit ({self.max_steps} steps). Modified files so far: "
                    f"{self.runtime.modified_files or '(none)'}. Reply `continue` to keep going."
                )
                self.messages.append({"role": "assistant", "content": final_summary})
                self.emit("assistant", final_summary, {"status": final_status})
        except BudgetExceededError:
            final_status = "budget_reached"
            try:
                raw_fin = self._force_budget_synthesis(user_text, "turn budget reached")
                final_summary = _ensure_reply_intent_header(raw_fin) if self.turn_control_enabled else raw_fin
                self.emit("assistant", final_summary, {"status": final_status})
            except RunCancelledError:
                final_status, final_summary = "stopped", "Stopped by user."
        except RunCancelledError:
            final_status = "stopped"
            final_summary = "Stopped by user."
            self.emit("system", final_summary, {"status": "stopped"})
        finally:
            if final_status == "budget_reached":
                self.messages.append({"role": "assistant", "content": final_summary})
            self.status = "idle"
            self._save_state()

        wall_s = round(time.perf_counter() - t_start, 2)
        self.emit(
            "usage",
            f"status={final_status} | wall={wall_s}s | tok={self.usage_totals['total_tokens']} | cost=${self.usage_totals['estimated_cost_usd']:.6f}",
            {"wall_time_s": wall_s, **self.usage_totals},
        )
        return {
            "run_id": self.session_id,
            "provider": self.cfg["provider"],
            "model": self.cfg["model"],
            **{key: getattr(self.runtime, key) for key in self._RUNTIME_SETTINGS},
            "language": self.language,
            "status": final_status,
            "summary": final_summary,
            "modified_files": self.runtime.modified_files,
            "verified_py_files": turn.verified_py,
            "loaded_skills": list(self.runtime.skills.pinned.keys()),
            "metrics": {**self.usage_totals, "wall_time_s": wall_s},
            "tool_trace": turn.tool_trace,
        }

    def close(self) -> None:
        self.runtime.close()


# Backward-compatible one-shot helper
def run_agent_loop(
    task: str,
    work_dir: Path,
    cfg: dict[str, str],
    workspace_mode: bool = False,
    max_steps: int = 25,
    log_dir: Path | None = None,
    extra_skill_dirs: list[Path] | None = None,
    execution_mode: str = "docker",
    agent_mode: str = "edit",
    permission_policy: str = "auto",
    access_scope: str | None = None,
) -> dict[str, Any]:
    sess = AgentSession(
        workspace_dir=work_dir,
        session_dir=log_dir,
        execution_mode=execution_mode,
        agent_mode=agent_mode,
        permission_policy=permission_policy,
        access_scope=access_scope,
        provider=cfg.get("provider", ""),
        model=cfg.get("model", ""),
        max_steps=max_steps,
        extra_skill_dirs=extra_skill_dirs,
    )
    try:
        return sess.send(task)
    finally:
        sess.close()


def add_session_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--mode", choices=["docker", "folder"], default=os.getenv("AGENT_EXEC_MODE", "docker"), help="Execution mode (default: docker).")
    parser.add_argument("--agent-mode", choices=["edit", "plan"], default="edit", help="Initial agent mode (edit or read-only plan).")
    parser.add_argument("--access", choices=ACCESS_MODES, help="Filesystem scope (default: workspace).")
    parser.add_argument("--permission", choices=["auto", "ask", "strict"], default=os.getenv("AGENT_PERMISSION_POLICY", "auto"))
    parser.add_argument("--provider", default="", help="Provider override: deepseek, deepinfra, or openrouter.")
    parser.add_argument("--model", default="", help="Model slug override.")
    parser.add_argument("--max-steps", type=int, default=int(os.getenv("MAX_STEPS", "25")))


def main() -> None:
    parser = argparse.ArgumentParser(description="Minik-Ajan v3 Autonomous Agent Engine")
    parser.add_argument("--workspace", default="", help="Workspace directory (mounted at /workspace in docker mode).")
    add_session_options(parser)
    parser.add_argument("--task", default="", help="Single prompt or /command to execute.")
    parser.add_argument("--task-file", default="", help="Optional task file path.")
    parser.add_argument("--session-dir", default="", help="Persistent session directory for multi-turn state & events.jsonl.")
    parser.add_argument("--session-id", default="", help="Optional session ID.")
    parser.add_argument("--json-out", default="", help="Write structured JSON result to path.")
    parser.add_argument("--keep-container", action="store_true", help="Keep Docker container warm after turn (used by Web UI).")
    args = parser.parse_args()

    work_dir = Path(args.workspace or os.getenv("AGENT_WORK_DIR", os.getcwd())).expanduser().resolve()
    sess_dir = Path(args.session_dir).expanduser().resolve() if args.session_dir else None
    sess = AgentSession(
        workspace_dir=work_dir,
        session_dir=sess_dir,
        session_id=args.session_id or None,
        execution_mode=args.mode,
        agent_mode=args.agent_mode,
        permission_policy=args.permission,
        access_scope=args.access,
        provider=args.provider,
        model=args.model,
        max_steps=args.max_steps,
    )

    task = args.task
    if not task and args.task_file:
        task = read_regular_file(Path(args.task_file).resolve()).decode("utf-8")
    elif not task and (work_dir / "task.md").exists():
        task = read_regular_file(work_dir / "task.md").decode("utf-8")

    try:
        if not task:
            print("ERROR: Supply --task or --task-file (or use orchestrator.py for interactive chat).", file=sys.stderr)
            sys.exit(1)
        result = sess.send(task)
        if args.json_out:
            out_p = Path(args.json_out).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
        sys.exit(0 if result["status"] in ("completed", "failed", "blocked") else 1)
    finally:
        if not args.keep_container:
            sess.close()


if __name__ == "__main__":
    main()
