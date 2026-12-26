"""
Minik-Ajan v3 Core Engine & Session Runtime (wrapper.py)
--------------------------------------------------------
Monolithic, lean agent engine shared identically by CLI (orchestrator.py) and Web UI (server.py):
  - Default Docker container execution mode + secondary Folder-contained mode (via ToolRuntime)
  - Persistent multi-turn AgentSession (session_state.json, messages.json, events.jsonl)
  - Unified Slash Command router:
      /plan, /edit, /docker, /folder, /compact, /new, /learn <name>, /<skillname>,
      /permissions [auto|ask|strict], /teamwork <goal>, /status, /help
  - Permission-inheriting sub-agents (`invoke_subagent` tool + `/teamwork` Researcher->Builder->Reviewer)
  - Native OpenAI-compatible function calling (DeepSeek, DeepInfra, OpenRouter via Session(trust_env=False))
  - Mechanical verification gate (py_compile on modified Python files + honest failed/blocked exits)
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
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import zipfile
from collections import Counter, deque
from pathlib import Path
from typing import Any, Callable

import requests

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from simple_robust_tools import (  # noqa: E402
    TOOL_SCHEMAS,
    ToolRuntime,
    load_dotenv_simple,
    resolve_llm_provider,
)

load_dotenv_simple()

# Dedicated HTTP session: never let requests auto-inject ~/.netrc Basic Auth over Bearer headers.
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.trust_env = False

DEBUG_FLOW = os.getenv("DEBUG_FLOW", "0") == "1"

FINISH_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "finish",
        "description": (
            "End the current turn and deliver a concise factual response. "
            "Use status='completed' when done/verified, or 'failed'/'blocked' honestly if impossible."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["completed", "failed", "blocked"]},
                "summary": {"type": "string", "description": "Concise factual response citing verified evidence."},
            },
            "required": ["status", "summary"],
        },
    },
}

INVOKE_SUBAGENT_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "invoke_subagent",
        "description": (
            "Spawn an isolated specialist team member sharing this workspace/container with explicit permissions. "
            "Use access='read_only' for exploration/review or access='edit' for scoped implementation "
            "(automatically clamped to read_only if parent is in /plan mode)."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "role": {"type": "string", "description": "Short specialist role, e.g. 'Researcher', 'Builder', 'Reviewer'."},
                "task": {"type": "string", "description": "Clear actionable subtask for the team member."},
                "access": {"type": "string", "enum": ["read_only", "edit"], "default": "read_only"},
                "max_steps": {"type": "integer", "default": 12},
            },
            "required": ["role", "task"],
        },
    },
}

BASE_TOOL_SCHEMAS: list[dict[str, Any]] = list(TOOL_SCHEMAS) + [FINISH_TOOL_SCHEMA]
ALL_TOOL_SCHEMAS: list[dict[str, Any]] = list(TOOL_SCHEMAS) + [INVOKE_SUBAGENT_SCHEMA, FINISH_TOOL_SCHEMA]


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
class RunCancelledError(Exception):
    """Raised when the user requests immediate stop of an active agent turn."""


class BudgetExceededError(Exception):
    """Raised immediately (<=200ms) when an in-flight LLM call crosses its wall-clock deadline."""


_NONZERO_RC_RE = re.compile(r"Return Code:\s*(?!0(?:\s|$))-?\d+")
_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)]+")
_MUTATING_TOOLS = {"write", "edit", "run_shell_command", "run_shell_script"}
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
    def read_gpu_vram() -> dict[str, Any]:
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
            r = subprocess.run(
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
        except Exception:
            pass
        return {"available": False, "pct": None, "used_gb": None, "total_gb": None}

    @classmethod
    def read_ollama_ps(cls, api_url: str) -> list[dict[str, Any]]:
        base = cls.ollama_base_url(api_url)
        if not base:
            return []
        try:
            r = _HTTP_SESSION.get(f"{base}/api/ps", timeout=1.5)
            if r.status_code == 200:
                return r.json().get("models") or []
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

    def snapshot(self, api_url: str) -> dict[str, Any]:
        is_local = self.is_local_endpoint(api_url)
        if not is_local:
            return {"local": False, "vram_pct": None, "vram_used_gb": None, "vram_total_gb": None, "avg_tps": self.avg_tps(), "loaded_models": []}
        gpu = self.read_gpu_vram()
        ps_models = self.read_ollama_ps(api_url)
        return {
            "local": True,
            "vram_pct": gpu.get("pct"),
            "vram_used_gb": gpu.get("used_gb"),
            "vram_total_gb": gpu.get("total_gb"),
            "avg_tps": self.avg_tps(),
            "loaded_models": [str(m.get("name", "")) for m in ps_models],
        }

    def recommend_parallel_workers(self, api_url: str, requested: int) -> tuple[int, str, bool]:
        """Return (allowed_workers, reason, vram_critical_90pct)."""
        req = max(1, int(requested))
        hard_cap = max(1, min(12, int(os.getenv("MINIK_MAX_PARALLEL_WORKERS", "6"))))
        if not self.is_local_endpoint(api_url):
            return min(req, hard_cap), "remote cloud API (VRAM check skipped)", False
        gpu = self.read_gpu_vram()
        pct = gpu.get("pct")
        if pct is None:
            return min(req, 3), "local endpoint (GPU sysfs unavailable; conservative cap=3)", False
        if pct >= 90.0:
            return 1, f"VRAM {pct:.1f}% >= 90% hard ceiling (parallel fan-out blocked to prevent crash)", True
        if pct >= 85.0:
            return 1, f"VRAM {pct:.1f}% >= 85% (serialized to 1 worker for headroom)", False
        if pct >= 75.0:
            return min(req, 2), f"VRAM {pct:.1f}% (75-85% band; capped at 2 parallel workers)", False
        return min(req, hard_cap), f"VRAM {pct:.1f}% ({gpu['used_gb']}/{gpu['total_gb']} GB) healthy", False

    def adjust_limits(self, api_url: str, base_ctx_chars: int, base_max_tokens: int) -> tuple[int, int, str | None]:
        """Adapt compaction threshold and max_tokens on local GPUs under VRAM/speed pressure (no-op on cloud)."""
        if not self.is_local_endpoint(api_url):
            return base_ctx_chars, base_max_tokens, None
        gpu = self.read_gpu_vram()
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
    conn_kwargs: dict[str, Any] = {"timeout": max(2.0, float(timeout))}
    if parsed.scheme == "https":
        conn_kwargs["context"] = ssl.create_default_context()
    conn = conn_cls(host, port, **conn_kwargs)

    box: dict[str, Any] = {}
    done = threading.Event()
    aborted = threading.Event()

    def _hangup() -> None:
        aborted.set()
        try:
            sock = conn.sock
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

    threading.Thread(target=_do_req, daemon=True).start()
    while not done.wait(0.15):
        if cancel_event is not None and cancel_event.is_set():
            _hangup()
            raise RunCancelledError("Stopped by user.")
        if deadline_ts is not None and time.perf_counter() >= deadline_ts:
            _hangup()
            raise BudgetExceededError("Wall-clock budget exceeded during LLM call.")
    if cancel_event is not None and cancel_event.is_set():
        _hangup()
        raise RunCancelledError("Stopped by user.")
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
            deadline_ts=t0 + float(timeout),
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
    if "news.google.com" in low:
        return (
            "ERROR: CRITIC_GROUNDING_BLOCK — Do not fetch news.google.com redirect URLs; "
            "cite their headline, outlet, and date directly from web_search."
        )
    # Direct public RSS/XML feed URLs are allowed as primary seed sources.
    is_rss = low.endswith((".rss", ".xml")) or "/rss" in low or "feed" in low
    if not is_rss and known_urls:
        clean_u = url.rstrip(".,;:)")
        if clean_u not in known_urls and not any(clean_u.startswith(k) or k.startswith(clean_u) for k in known_urls):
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
) -> tuple[dict[str, str], dict[str, int], float]:
    """Tier-2 Jev-style fast meta-cognitive critic returning {'health': ok|warn|abort, 'issue', 'steer'}."""
    critic_model = os.getenv("CRITIC_MODEL", "").strip() or cfg["model"]
    sys_p = (
        "You are an independent Meta-Cognitive Watchdog auditing an AI agent mid-run. "
        "Reply ONLY with strict JSON: {\"health\":\"ok\"|\"warn\"|\"abort\",\"issue\":\"<=18 words\",\"steer\":\"<=20 words\"}. "
        "Use 'ok' if progress is grounded and healthy. "
        "Use 'warn' with actionable 'steer' if the agent is drifting, repeating searches, ignoring user constraints, or asserting unverified dates/numbers. "
        "Use 'abort' ONLY for fatal hallucination, fabricated evidence, or irrerecoverable failure loops."
    )
    meta_hdr = f"Step={step} | TimeLeft={f'{rem_s:.0f}s' if rem_s is not None else 'unlimited'} | VRAM={f'{vram_pct:.1f}%' if vram_pct is not None else 'cloud'}"
    user_p = f"GOAL: {goal[:450]}\nSTATE: {meta_hdr}\nRECENT TRACE:\n{trace_digest[:1600]}"
    msgs = [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}]

    # Prefer sub-second non-thinking local Ollama /api/chat when local; fallback to standard call_llm for cloud.
    fast = call_ollama_fast_chat(msgs, cfg, max_tokens=160, timeout=14, json_mode=True, model_override=critic_model, cancel_event=cancel_event)
    usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    elapsed_ms = 0.0
    raw = ""
    if fast is not None:
        raw, usage, elapsed_ms = fast
    else:
        try:
            c_cfg = dict(cfg, model=critic_model)
            resp, elapsed_ms = call_llm(msgs, [], c_cfg, max_tokens=200, timeout=20, temperature=0.0, cancel_event=cancel_event)
            raw = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            u = resp.get("usage") or {}
            usage = {
                "prompt_tokens": int(u.get("prompt_tokens") or 0),
                "completion_tokens": int(u.get("completion_tokens") or 0),
                "total_tokens": int(u.get("total_tokens") or 0),
            }
        except RunCancelledError:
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
            if name in _MUTATING_TOOLS:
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
            if rem_d <= 0.5:
                raise BudgetExceededError("Wall-clock budget exceeded.")
            eff_timeout = max(2.0, min(float(timeout), rem_d + 1.0))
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
    """Mechanically run py_compile on every modified .py file before accepting finish(status='completed')."""
    compiled: list[str] = []
    failures: list[str] = []
    for rel in list(runtime.modified_files):
        if not rel.endswith(".py"):
            continue
        full = (runtime.workspace_dir / rel).resolve()
        if not full.exists():
            continue
        res = subprocess.run([sys.executable, "-m", "py_compile", str(full)], capture_output=True, text=True, timeout=15)
        if res.returncode == 0:
            compiled.append(rel)
        else:
            failures.append(f"{rel}: {(res.stderr or res.stdout or 'syntax error').strip()}")
    if failures:
        return False, "Mechanical py_compile verification FAILED:\n" + "\n".join(failures), compiled
    return True, (f"py_compile OK ({len(compiled)} file(s))" if compiled else "no modified .py files"), compiled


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
    diff_preview = ""
    try:
        r = subprocess.run(["git", "diff", "--stat"], cwd=str(runtime.workspace_dir), text=True, capture_output=True, timeout=5)
        if r.returncode == 0 and r.stdout.strip():
            diff_preview = r.stdout.strip()[:1200]
    except Exception:
        pass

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
    except Exception as exc:
        return True, f"Goal double-check skipped ({type(exc).__name__}).", {}


# ==========================================
# PERSISTENT MULTI-TURN AGENT SESSION
# ==========================================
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
        allow_folder_fallback: bool = True,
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
        self.runtime = ToolRuntime(
            workspace_dir=self.workspace_dir,
            execution_mode=execution_mode,
            agent_mode=agent_mode,
            permission_policy=permission_policy,
            permission_dir=self.session_dir or self.workspace_dir,
            extra_skill_dirs=extra_skill_dirs,
            container_name=container_name,
            allow_folder_fallback=allow_folder_fallback,
        )
        self.messages: list[dict[str, Any]] = []
        self.usage_totals: dict[str, Any] = {
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "estimated_cost_usd": 0.0, "llm_calls": 0, "tool_calls": 0,
            "failed_tool_calls": 0, "compactions": 0, "redactions_count": 0,
        }
        self.status: str = "idle"
        self._stop_event = threading.Event()
        self._inbox: queue.Queue[str] = queue.Queue()
        self._emit_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._active_subs: set[AgentSession] = set()
        self._parent_emit: Callable[[str, str, dict[str, Any] | None], None] | None = None
        self._load_if_exists()
        self._sync_mode_skills()
        self._save_state()

    def _sync_mode_skills(self) -> None:
        """Keep mode-backed skills (fact-check, swarm-research) cleanly synced with their toggles."""
        self.runtime.skills.refresh()
        if self.fact_check_enabled:
            if "fact-check" in self.runtime.skills.index:
                self.runtime.skills.load("fact-check")
        else:
            self.runtime.skills.pinned.pop("fact-check", None)
        if self.swarm_mode == "on":
            if "swarm-research" in self.runtime.skills.index:
                self.runtime.skills.load("swarm-research")
        else:
            self.runtime.skills.pinned.pop("swarm-research", None)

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
        with self._state_lock:
            subs = list(self._active_subs)
        was_running = self.status == "running" or bool(subs)
        self._stop_event.set()
        for sub in subs:
            sub.request_stop()
        # Unblock any pending UI permission prompt cleanly if waiting
        try:
            pdir = getattr(self.runtime, "permission_dir", None)
            if pdir and (Path(pdir) / "PERMISSION_REQUEST.json").exists():
                (Path(pdir) / "PERMISSION_RESPONSE.json").write_text(
                    json.dumps({"allow": False, "sudo_password": ""}), encoding="utf-8"
                )
        except Exception:
            pass
        return was_running

    def _state_path(self) -> Path | None:
        return (self.session_dir / "session_state.json") if self.session_dir else None

    def _messages_path(self) -> Path | None:
        return (self.session_dir / "messages.json") if self.session_dir else None

    def _events_path(self) -> Path | None:
        return (self.session_dir / "events.jsonl") if self.session_dir else None

    def _load_if_exists(self) -> None:
        sp = self._state_path()
        if sp and sp.exists():
            try:
                st = json.loads(sp.read_text(encoding="utf-8"))
                self.title = st.get("title", self.title)
                self.runtime.execution_mode = st.get("execution_mode", self.runtime.execution_mode)
                self.runtime.agent_mode = st.get("agent_mode", self.runtime.agent_mode)
                self.runtime.permission_policy = st.get("permission_policy", self.runtime.permission_policy)
                if st.get("context_limit_tokens"):
                    self.context_limit_tokens = max(2000, min(250_000, int(st["context_limit_tokens"])))
                if st.get("max_steps"):
                    self.max_steps = max(3, min(200, int(st["max_steps"])))
                if "double_check" in st:
                    self.double_check = bool(st["double_check"])
                if "meta_cog_enabled" in st:
                    self.meta_cog_enabled = bool(st["meta_cog_enabled"])
                elif "critic_enabled" in st:
                    self.meta_cog_enabled = bool(st["critic_enabled"])
                if "fact_check_enabled" in st:
                    self.fact_check_enabled = bool(st["fact_check_enabled"])
                if "urgency_enabled" in st:
                    self.urgency_enabled = bool(st["urgency_enabled"])
                if "budget_enabled" in st:
                    self.budget_enabled = bool(st["budget_enabled"])
                if st.get("classic_budget_s"):
                    self.classic_budget_s = max(5, min(3600, int(st["classic_budget_s"])))
                if st.get("swarm_budget_s"):
                    self.swarm_budget_s = max(15, min(3600, int(st["swarm_budget_s"])))
                if "budget_override_s" in st:
                    self.budget_override_s = int(st["budget_override_s"]) if st["budget_override_s"] is not None else None
                if st.get("swarm_mode") in ("on", "off", "auto"):
                    self.swarm_mode = st["swarm_mode"]
                if "turn_control_enabled" in st:
                    self.turn_control_enabled = bool(st["turn_control_enabled"])
                if isinstance(st.get("usage_totals"), dict):
                    self.usage_totals.update(st["usage_totals"])
                for sk in st.get("pinned_skills") or []:
                    self.runtime.skills.load(sk)
            except Exception:
                pass
        mp = self._messages_path()
        if mp and mp.exists():
            try:
                loaded = json.loads(mp.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    self.messages = loaded
            except Exception:
                pass

    def _save_state(self) -> None:
        if not self.session_dir:
            return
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
            "double_check": self.double_check,
            "meta_cog_enabled": self.meta_cog_enabled,
            "fact_check_enabled": self.fact_check_enabled,
            "urgency_enabled": self.urgency_enabled,
            "budget_enabled": self.budget_enabled,
            "classic_budget_s": self.classic_budget_s,
            "swarm_budget_s": self.swarm_budget_s,
            "budget_override_s": self.budget_override_s,
            "swarm_mode": self.swarm_mode,
            "turn_control_enabled": self.turn_control_enabled,
            "resource": _RESOURCE_GOV.snapshot(self.cfg.get("url", "")),
            "has_payload": (self.workspace_dir / "PAYLOAD.zip").exists(),
            "execution_mode": self.runtime.execution_mode,
            "container_name": self.runtime.container_name,
            "agent_mode": self.runtime.agent_mode,
            "permission_policy": self.runtime.permission_policy,
            "provider": self.cfg["provider"],
            "model": self.cfg["model"],
            "status": self.status,
            "pinned_skills": list(self.runtime.skills.pinned.keys()),
            "available_skills": (self.runtime.skills.refresh() or sorted(self.runtime.skills.index.keys())),
            "modified_files": self.runtime.modified_files,
            "usage_totals": self.usage_totals,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        try:
            self._state_path().write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")
            self._messages_path().write_text(json.dumps(self.messages, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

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
        lang = detect_language(sample_text) if sample_text else "en"
        base = SYSTEM_PROMPT_TR if lang == "tr" else SYSTEM_PROMPT_EN
        exec_desc = (
            f"Docker container ({self.runtime.docker_image}, workspace mounted at /workspace)"
            if self.runtime.execution_mode == "docker"
            else f"Folder-contained local workspace ({self.workspace_dir})"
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
            f"Permission policy: {self.runtime.permission_policy}",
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
        if not self.messages:
            self.messages = [sys_msg]
        elif self.messages[0].get("role") == "system":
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
        if self.runtime.execution_mode == "docker":
            self.runtime.ensure_docker_container()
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
            provider=self.cfg["provider"],
            model=self.cfg["model"],
            max_steps=min(max(3, int(max_steps)), 20),
            allow_subagents=False,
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
        sub.runtime.permission_dir = self.runtime.permission_dir
        sub.runtime.skills.pinned = dict(self.runtime.skills.pinned)
        sub._parent_emit = lambda t, txt, m: self.emit(t, f"[{role}] {txt}", m)
        with self._state_lock:
            self._active_subs.add(sub)
        try:
            if self._stop_event.is_set():
                raise RunCancelledError("Stopped by user.")
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            res = sub.send(f"[ROLE: {role} | ACCESS: {eff_mode} | CURRENT_TIME: {now_str}]\n{task}")
        finally:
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
        self._stop_event.clear()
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
        report_md = (
            f"# Minik-Ajan Report — {self.title}\n\n"
            f"- **Session:** `{self.session_id}` | **Model:** `{self.cfg['provider']}/{self.cfg['model']}`\n"
            f"- **Mode:** `{self.runtime.execution_mode}` / `{self.runtime.agent_mode}` | **Tokens:** `{self.usage_totals['total_tokens']}` | **Cost:** `${self.usage_totals['estimated_cost_usd']:.5f}`\n"
            f"- **Modified Files:** `{self.runtime.modified_files or ['(none)']}`\n\n"
            f"## Summary\n\n{last_summary or '(no summary yet)'}\n"
        )
        report_path.write_text(report_md, encoding="utf-8")

        zip_path = self.workspace_dir / safe_name
        packed = 0
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for fp in sorted(self.workspace_dir.rglob("*")):
                if not fp.is_file() or fp == zip_path:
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
                resp, _ = call_llm([{"role": "user", "content": prompt}], [], self.cfg, max_tokens=1500, timeout=60, temperature=0.2)
                skill_md = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                if not skill_md.strip().startswith("---"):
                    skill_md = f"---\nname: {raw_name}\ndescription: Learned workflow skill for {raw_name}.\n---\n\n{skill_md.strip()}\n"
            except Exception as exc:
                skill_md = f"---\nname: {raw_name}\ndescription: Learned skill ({exc}).\n---\n\n# {raw_name}\n\n{extra or transcript[:1000]}\n"
        target_dir = self.workspace_dir / "SKILLS" / raw_name
        target_dir.mkdir(parents=True, exist_ok=True)
        (target_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
        self.runtime.skills.refresh()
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
            self.runtime.skills.refresh(); skills = sorted(self.runtime.skills.index.keys())
            msg = (
                "Slash commands: `/plan` (read-only), `/edit` (full), `/docker` (default container), `/folder` (local folder), "
                "`/compact` (shrink context), `/new` (fresh thread), `/learn <name> [notes]` (save SKILL.md), "
                "`/permissions [auto|ask|strict]`, `/limit <tokens>`, `/steps <n>`, `/verify [on|off]`, "
                "`/meta-cog [on|off]`, `/fact-check [on|off]`, `/urgency [on|off]`, `/budget [off|auto|<sec>]`, "
                "`/swarm-research [on|off|auto]`, `/turn-control [on|off]`, `/pack`, `/stop`, `/remember <note>`, `/memory`, `/forget <kw>`, `/teamwork <goal>`, `/status`, or `/<skillname>`.\n"
                f"Available skills: {', '.join('/' + s for s in skills) or '(none)'}"
            )
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "status":
            res_snap = _RESOURCE_GOV.snapshot(self.cfg.get("url", ""))
            vram_s = f"{res_snap['vram_pct']:.1f}% ({res_snap['vram_used_gb']}/{res_snap['vram_total_gb']} GB)" if res_snap.get("vram_pct") is not None else ("cloud" if not res_snap.get("local") else "n/a")
            b_str = "OFF" if not self.budget_enabled else (f"{self.budget_override_s}s" if self.budget_override_s else f"{self.classic_budget_s}s/{self.swarm_budget_s}s")
            msg = (
                f"mode={self.runtime.execution_mode} (container={self.runtime.container_name or 'lazy'}) | "
                f"agent={self.runtime.agent_mode} | perm={self.runtime.permission_policy} | "
                f"provider={self.cfg['provider']}/{self.cfg['model']} | "
                f"meta-cog={'ON' if self.meta_cog_enabled else 'OFF'} | fact-check={'ON' if self.fact_check_enabled else 'OFF'} | "
                f"urgency={'ON' if self.urgency_enabled else 'OFF'} | budget={b_str} | "
                f"swarm={self.swarm_mode.upper()} | turn-ctrl={'ON' if self.turn_control_enabled else 'OFF'} | "
                f"vram={vram_s} | avg_tps={res_snap.get('avg_tps') or 'n/a'} | "
                f"pinned_skills={list(self.runtime.skills.pinned.keys())} | "
                f"msgs={len(self.messages)} | tok={self.usage_totals['total_tokens']} | cost=${self.usage_totals['estimated_cost_usd']:.5f}"
            )
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "plan":
            self.runtime.agent_mode = "plan"
            self._refresh_system_message()
            self._save_state()
            msg = "Switched to **PLAN mode** (read-only: edits & shell commands mechanically blocked)."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "edit":
            self.runtime.agent_mode = "edit"
            self._refresh_system_message()
            self._save_state()
            msg = f"Switched to **EDIT mode** (exec={self.runtime.execution_mode}, permissions={self.runtime.permission_policy})."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd in ("docker", "folder"):
            msg = self.runtime.set_execution_mode(cmd)
            self._refresh_system_message()
            self._save_state()
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "permissions":
            if not rest:
                msg = (
                    f"Current permission policy: **{self.runtime.permission_policy}** "
                    "(options: `/permissions auto`, `/permissions ask`, `/permissions strict`). "
                    "Spawned `/teamwork` sub-agents automatically inherit this policy."
                )
            elif rest.lower() in ("auto", "ask", "strict"):
                self.runtime.permission_policy = rest.lower()
                self._refresh_system_message()
                self._save_state()
                msg = f"Permission policy set to **{self.runtime.permission_policy}** (inherited by all `/teamwork` members)."
            else:
                msg = "Invalid policy. Use `/permissions auto`, `/permissions ask`, or `/permissions strict`."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "verify":
            if not rest:
                msg = f"Final goal double-check is **{'ON' if self.double_check else 'OFF'}**. Toggle with `/verify on` or `/verify off`."
            elif rest.lower() in ("on", "true", "1"):
                self.double_check = True; self._save_state()
                msg = "Final goal-achievement double-check turned **ON**."
            elif rest.lower() in ("off", "false", "0"):
                self.double_check = False; self._save_state()
                msg = "Final goal-achievement double-check turned **OFF**."
            else:
                msg = "Usage: `/verify on` or `/verify off`."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd in ("meta-cog", "metacog", "critic"):
            if not rest:
                msg = f"Meta-Cognition (Jev process-health sensing) is **{'ON' if self.meta_cog_enabled else 'OFF'}**. Toggle with `/meta-cog on` or `/meta-cog off`."
            elif rest.lower() in ("on", "true", "1"):
                self.meta_cog_enabled = True; self._save_state()
                msg = "Meta-Cognition (`/meta-cog`) turned **ON** (Jev process-health sensing active)."
            elif rest.lower() in ("off", "false", "0"):
                self.meta_cog_enabled = False; self._save_state()
                msg = "Meta-Cognition (`/meta-cog`) turned **OFF**."
            else:
                msg = "Usage: `/meta-cog on` or `/meta-cog off`."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd in ("fact-check", "factcheck"):
            toks = rest.split(None, 1)
            arg = toks[0].lower() if toks else ""
            if not arg:
                msg = f"Fact-Check mode (0ms URL provenance guard + triangulation skill) is **{'ON' if self.fact_check_enabled else 'OFF'}**. Toggle with `/fact-check on` or `/fact-check off`."
            elif arg in ("on", "true", "1"):
                self.fact_check_enabled = True; self._sync_mode_skills(); self._refresh_system_message(); self._save_state()
                msg = "Fact-Check mode (`/fact-check`) turned **ON** (URL provenance guard + `fact-check` skill pinned)."
                self.emit("slash", msg)
                if len(toks) > 1:
                    return True, self.send(toks[1])
                return True, {"status": "completed", "summary": msg}
            elif arg in ("off", "false", "0"):
                self.fact_check_enabled = False; self._sync_mode_skills(); self._refresh_system_message(); self._save_state()
                msg = "Fact-Check mode (`/fact-check`) turned **OFF** (URL guard & `fact-check` skill disabled)."
            else:
                # Allow `/fact-check <claim or task>` as a shortcut that enables mode and runs!
                self.fact_check_enabled = True; self._sync_mode_skills(); self._refresh_system_message(); self._save_state()
                self.emit("slash", "Fact-Check mode turned **ON** for this task.")
                return True, self.send(rest)
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "urgency":
            if not rest:
                msg = f"Urgency mode (critical-info-first + progressive compression gates) is **{'ON' if self.urgency_enabled else 'OFF'}**. Toggle with `/urgency on` or `/urgency off`."
            elif rest.lower() in ("on", "true", "1"):
                self.urgency_enabled = True; self._refresh_system_message(); self._save_state()
                msg = "Urgency mode (`/urgency`) turned **ON** (critical-facts-first + 45%/20%/0% compression gates active)."
            elif rest.lower() in ("off", "false", "0"):
                self.urgency_enabled = False; self._refresh_system_message(); self._save_state()
                msg = "Urgency mode (`/urgency`) turned **OFF** (no early compression gates; raw `/budget` clock only)."
            else:
                msg = "Usage: `/urgency on` or `/urgency off`."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "budget":
            tok = rest.strip().lower()
            if not tok:
                b_desc = "OFF" if not self.budget_enabled else (f"{self.budget_override_s}s override" if self.budget_override_s else f"auto (classic={self.classic_budget_s}s, swarm={self.swarm_budget_s}s)")
                msg = f"Wall-clock time budget: **{b_desc}**. Use `/budget 30`, `/budget 120`, `/budget auto`, or `/budget off`."
            elif tok in ("off", "none", "0"):
                self.budget_enabled = False; self.budget_override_s = None; self._save_state()
                msg = "Wall-clock time budget turned **OFF** (unlimited wall time)."
            elif tok in ("auto", "default", "on"):
                self.budget_enabled = True; self.budget_override_s = None; self._save_state()
                msg = f"Wall-clock time budget set to **auto** (classic={self.classic_budget_s}s, swarm={self.swarm_budget_s}s)."
            else:
                try:
                    sec = int(float(tok[:-1]) * 60) if tok.endswith("m") else int(tok.rstrip("s"))
                    self.budget_enabled = True
                    self.budget_override_s = max(5, min(3600, sec))
                    self._save_state()
                    msg = f"Wall-clock time budget set to **{self.budget_override_s}s**."
                except ValueError:
                    msg = "Usage: `/budget 30`, `/budget 120`, `/budget auto`, or `/budget off`."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd in ("swarm-research", "swarm"):
            toks = rest.split(None, 1)
            arg = toks[0].lower() if toks else ""
            if not arg:
                msg = f"Swarm Research mode is **{self.swarm_mode.upper()}** (`on` = pinned playbook + parallel fan-out + 120s budget, `auto` = triggers when 2+ sub-agents run, `off` = single-agent only). Use `/swarm-research on|auto|off`."
            elif arg in ("on", "off", "auto"):
                self.swarm_mode = arg; self._sync_mode_skills(); self._refresh_system_message(); self._save_state()
                msg = f"Swarm Research mode (`/swarm-research`) set to **{self.swarm_mode.upper()}**."
                self.emit("slash", msg)
                if len(toks) > 1 and arg != "off":
                    return True, self.send(toks[1])
                return True, {"status": "completed", "summary": msg}
            else:
                self.swarm_mode = "on"; self._sync_mode_skills(); self._refresh_system_message(); self._save_state()
                self.emit("slash", "Swarm Research mode set to **ON** for this task.")
                return True, self.send(rest)
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd in ("turn-control", "turncontrol"):
            if not rest:
                msg = f"Turn Control (hard loop-breaker + mandatory `<what> in order to <why>` narration) is **{'ON' if self.turn_control_enabled else 'OFF'}**. Toggle with `/turn-control on` or `/turn-control off`."
            elif rest.lower() in ("on", "true", "1"):
                self.turn_control_enabled = True; self._refresh_system_message(); self._save_state()
                msg = "Turn Control (`/turn-control`) turned **ON** (hard loop guard + `<what> in order to <why>` active)."
            elif rest.lower() in ("off", "false", "0"):
                self.turn_control_enabled = False; self._refresh_system_message(); self._save_state()
                msg = "Turn Control (`/turn-control`) turned **OFF** (raw turn behavior; Stop & <90% VRAM safety stay active)."
            else:
                msg = "Usage: `/turn-control on` or `/turn-control off`."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "pack":
            msg = self.pack_deliverables(zip_name=rest or "PAYLOAD.zip")
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "steps":
            if not rest:
                msg = f"Current max steps per turn: **{self.max_steps}**. Set with `/steps <3..200>`."
            else:
                try:
                    val = max(3, min(200, int(rest.strip())))
                    self.max_steps = val
                    self._save_state()
                    msg = f"Max steps per turn updated to **{val}**."
                except ValueError:
                    msg = "Usage: `/steps 50` (between 3 and 200)."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "limit":
            if not rest:
                msg = f"Auto-compact context window limit: **{self.context_limit_tokens:,} tokens** (~{self.context_limit_tokens*4:,} chars). Set with `/limit <tokens>`."
            else:
                try:
                    val = max(2000, min(250_000, int(rest.replace(",", "").replace("k", "000").replace("K", "000"))))
                    self.context_limit_tokens = val
                    self._save_state()
                    msg = f"Auto-compact context limit updated to **{val:,} tokens** (~{val*4:,} chars)."
                except ValueError:
                    msg = "Usage: `/limit 25000` (between 2,000 and 250,000 tokens)."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "remember":
            msg = self.append_user_memory(rest)
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "memory":
            mem = self.read_user_memory()
            msg = f"**Long-Term Memory ({self.user_id}):**\n{mem or '(empty — use `/remember <note>` to save)'}"
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "forget":
            msg = self.forget_user_memory(rest)
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "compact":
            before_n, before_c = len(self.messages), _messages_char_len(self.messages)
            self.messages = compact_messages(self.messages, self.runtime, keep_recent=6)
            after_n, after_c = len(self.messages), _messages_char_len(self.messages)
            self.usage_totals["compactions"] += 1
            self._save_state()
            msg = f"Compacted context: {before_n} -> {after_n} messages ({before_c:,} -> {after_c:,} chars). Pinned skills preserved: {list(self.runtime.skills.pinned.keys())}."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "new":
            self.messages = []
            self.runtime.modified_files = []
            self._refresh_system_message()
            self._save_state()
            msg = f"Started fresh conversation thread (mode={self.runtime.execution_mode}/{self.runtime.agent_mode}, perm={self.runtime.permission_policy})."
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd == "learn":
            msg = self.run_learn(rest)
            self.emit("slash", msg)
            return True, {"status": "completed", "summary": msg}

        if cmd in ("stop", "cancel", "abort"):
            was_running = self.request_stop()
            msg = "Stop signal sent." if was_running else "No active run to stop."
            self.emit("slash", msg)
            return True, {"status": "stopped" if was_running else "completed", "summary": msg}

        if cmd == "teamwork":
            return True, self.run_teamwork(rest)

        # Dynamic /<skillname> lookup
        self.runtime.skills.refresh(); avail = self.runtime.skills.index
        if cmd in avail:
            loaded = self.runtime.skills.load(cmd)
            self._refresh_system_message()
            self._save_state()
            msg = f"Loaded & pinned skill `/{cmd}` ({len(loaded)} chars)."
            self.emit("slash", msg)
            if rest:
                # Allow `/grounded-coding fix bug in app.py` in one shot!
                return True, self.send(rest)
            return True, {"status": "completed", "summary": msg}

        msg = f"Unknown command `/{cmd}`. Try `/help`, `/plan`, `/edit`, `/compact`, `/new`, `/learn`, `/permissions`, `/teamwork`, or a skill: {', '.join('/' + k for k in sorted(avail)) or '(none)'}."
        self.emit("slash", msg)
        return True, {"status": "completed", "summary": msg}

    # ---- Core Conversational + Tool Execution Turn ----
    def send(self, user_text: str, workmem_chars: int | None = None, max_tool_chars: int = 14_000) -> dict[str, Any]:
        handled, slash_res = self.handle_slash_command(user_text)
        if handled and slash_res is not None:
            return slash_res

        t_start = time.perf_counter()
        if self.title == "New Chat" and user_text.strip():
            self.title = user_text.strip().splitlines()[0][:48]
        self._stop_event.clear()
        self.status = "running"
        self._refresh_system_message(user_text)
        self.messages.append({"role": "user", "content": user_text})
        self.emit("user", user_text)
        self._save_state()

        can_spawn_subs = self.allow_subagents and self.swarm_mode != "off"
        schemas = ALL_TOOL_SCHEMAS if can_spawn_subs else BASE_TOOL_SCHEMAS
        loop_guard = _ToolLoopGuard()
        known_urls: set[str] = _extract_urls(user_text)
        for m in self.messages[-12:]:
            known_urls.update(_extract_urls(str(m.get("content") or "")))
        verify_rejections = 0
        final_status = "max_steps_reached"
        final_summary = "Reached maximum step limit."
        tool_trace: list[dict[str, Any]] = []
        recent_digest_lines: list[str] = []
        verified_py: list[str] = []
        pinned_count = len(self.runtime.skills.pinned)

        # Resolve pure wall-clock budget: 120s for swarm jobs, 30s for classical tasks (or explicit override / off).
        is_swarm_prompt = (
            can_spawn_subs
            and (
                self.swarm_mode == "on"
                or (
                    self.swarm_mode == "auto"
                    and bool(re.search(r"\b(swarm|sub[- ]?agents?|workers?|fan[- ]?out|invoke_subagent|cross[_ -]?think)\b", user_text, flags=re.I))
                )
            )
        )
        turn_budget_s: float | None = None
        if self.budget_enabled:
            if self.budget_override_s is not None:
                turn_budget_s = float(self.budget_override_s)
            else:
                turn_budget_s = float(self.swarm_budget_s if is_swarm_prompt else self.classic_budget_s)
        time_warn_stage = 0  # 0=normal, 1=gate1(<=45% remaining), 2=gate2(<=20% remaining)

        def _remaining_s() -> float | None:
            return None if turn_budget_s is None else (turn_budget_s - (time.perf_counter() - t_start))

        def _force_budget_synthesis(reason: str, reasoning_draft: str = "") -> str:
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
                evidence_chunks.append(f"[PARTIAL REASONING DRAFT]: {reasoning_draft[:1200]}")
            transcript = "\n\n".join(evidence_chunks)[-12000:]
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
                    "content": f"ORIGINAL TASK:\n{user_text[:800]}\n\nREASON FOR IMMEDIATE WRAP-UP: {reason}\n\nEVIDENCE GATHERED:\n{transcript}\n\nDeliver the final grounded response now:",
                },
            ]
            fast = call_ollama_fast_chat(synth_msgs, self.cfg, max_tokens=1024, timeout=22, cancel_event=self._stop_event)
            if fast is not None:
                txt, u_fast, _ = fast
                with self._state_lock:
                    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                        self.usage_totals[k] += u_fast.get(k, 0)
                if txt:
                    return txt
            try:
                r_fin, _ = call_llm(
                    synth_msgs,
                    [],
                    self.cfg,
                    max_tokens=2048,
                    timeout=18,
                    temperature=0.1,
                    cancel_event=self._stop_event,
                    deadline_ts=time.perf_counter() + 18.0,
                    max_attempts=1,
                )
                m_fin = (r_fin.get("choices") or [{}])[0].get("message") or {}
                txt = (m_fin.get("content") or "").strip()
                if txt:
                    return txt
                rc_fin = (m_fin.get("reasoning_content") or m_fin.get("reasoning") or "").strip()
                if rc_fin:
                    return rc_fin[-1200:]
            except Exception as exc:
                return f"Synthesis fallback failed ({exc})."
            return "Unable to produce synthesis before deadline."

        try:
            for step in range(1, self.max_steps + 1):
                if self._stop_event.is_set():
                    raise RunCancelledError("Stopped by user.")

                # Slip any live mid-flight user steering messages straight into context before the next LLM call.
                self._drain_inbox()

                if len(self.runtime.skills.pinned) > pinned_count:
                    pinned_count = len(self.runtime.skills.pinned)
                    self._refresh_system_message(user_text)

                # Independent /budget wall-clock ceiling + /urgency 3-gate compression controller
                is_local = _LocalResourceGovernor.is_local_endpoint(self.cfg.get("url", ""))
                step_max_tokens = 4096 if is_local else 16384
                rem = _remaining_s()
                if rem is not None and rem <= 0 and step > 1:
                    raw_fin = _force_budget_synthesis(f"{int(turn_budget_s)}s budget elapsed")
                    final_status = "budget_reached"
                    final_summary = _ensure_reply_intent_header(raw_fin) if (self.allow_subagents and self.turn_control_enabled) else raw_fin
                    self.emit("assistant", final_summary, {"status": "budget_reached"})
                    break
                if self.urgency_enabled:
                    if rem is not None:
                        frac = rem / max(turn_budget_s or 1.0, 1.0)
                        if frac <= 0.20 and time_warn_stage < 2:
                            time_warn_stage = 2
                            step_max_tokens = min(step_max_tokens, 2048)
                            self.messages.append({
                                "role": "user",
                                "content": f"URGENCY GATE 2 ({int(max(rem, 1))}s left): Stop spawning new searches or workers. Deliver the highest-priority verified facts NOW.",
                            })
                            self.emit("system", f"Urgency Gate 2 ({int(max(rem, 1))}s left) — converging on critical verified facts.")
                        elif frac <= 0.45 and time_warn_stage < 1:
                            time_warn_stage = 1
                            step_max_tokens = min(step_max_tokens, 2560)
                            self.messages.append({
                                "role": "user",
                                "content": f"URGENCY GATE 1 ({int(max(rem, 1))}s left): Keep reasoning tight, prioritize critical findings first, skip tangents.",
                            })
                        elif time_warn_stage == 2:
                            step_max_tokens = min(step_max_tokens, 2048)
                        elif time_warn_stage == 1:
                            step_max_tokens = min(step_max_tokens, 2560)
                    else:
                        # /urgency ON with /budget OFF: still keep outputs crisp & critical-info-first
                        step_max_tokens = min(step_max_tokens, 2560)

                base_ctx_chars = workmem_chars if workmem_chars is not None else (self.context_limit_tokens * 4)
                eff_limit_chars, step_max_tokens, gov_note = _RESOURCE_GOV.adjust_limits(self.cfg.get("url", ""), base_ctx_chars, step_max_tokens)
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
                llm_timeout = 180
                call_deadline = (t_start + turn_budget_s) if turn_budget_s is not None else None
                if rem is not None:
                    llm_timeout = max(8, min(180, int(rem) + 2))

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
                except RunCancelledError:
                    raise
                except BudgetExceededError:
                    raw_fin = _force_budget_synthesis(f"{int(turn_budget_s or 0)}s budget elapsed mid-call")
                    final_status = "budget_reached"
                    final_summary = _ensure_reply_intent_header(raw_fin) if (self.allow_subagents and self.turn_control_enabled) else raw_fin
                    self.emit("assistant", final_summary, {"status": "budget_reached"})
                    break
                except Exception as exc:
                    self.emit("error", f"Step {step} LLM error: {exc}")
                    final_status, final_summary = "error", str(exc)
                    break

                self.usage_totals["llm_calls"] += 1
                u = resp.get("usage") or {}
                comp_tok = int(u.get("completion_tokens") or 0)
                _RESOURCE_GOV.record_tps(comp_tok, llm_ms)
                self.usage_totals["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
                self.usage_totals["completion_tokens"] += comp_tok
                self.usage_totals["total_tokens"] += int(u.get("total_tokens") or 0)
                if u.get("estimated_cost") is not None:
                    self.usage_totals["estimated_cost_usd"] = round(
                        self.usage_totals["estimated_cost_usd"] + float(u["estimated_cost"]), 6
                    )
                elif u.get("cost") is not None:
                    self.usage_totals["estimated_cost_usd"] = round(
                        self.usage_totals["estimated_cost_usd"] + float(u["cost"]), 6
                    )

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
                self.messages.append(amsg)

                # Clean direct conversational reply if no tool calls were requested
                if not tool_calls:
                    if self._drain_inbox():
                        # A live user steering message slipped in during this LLM turn — continue to address it!
                        continue
                    rc_empty = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
                    if not content:
                        # Thinking model exhausted max_tokens inside reasoning without writing content — rescue with fast non-thinking synthesis!
                        content = _force_budget_synthesis("thinking exhausted output budget before final text", reasoning_draft=rc_empty)
                        amsg["content"] = content
                    if tool_trace and self.double_check and self.allow_subagents and verify_rejections < 1:
                        ok_v, v_note, verified_py = verify_before_finish(self.runtime)
                        if not ok_v:
                            verify_rejections += 1
                            self.emit("progress", f"Mechanical check caught an error: {v_note}")
                            self.messages.append({"role": "user", "content": f"SYSTEM DOUBLE-CHECK FAILED: {v_note}\nFix and verify before concluding."})
                            continue
                        ok_g, g_note, au = audit_goal_achievement(user_text, content, tool_trace, self.runtime, self.cfg)
                        self.usage_totals["prompt_tokens"] += int(au.get("prompt_tokens") or 0)
                        self.usage_totals["completion_tokens"] += int(au.get("completion_tokens") or 0)
                        self.usage_totals["total_tokens"] += int(au.get("total_tokens") or 0)
                        if au.get("estimated_cost") is not None:
                            self.usage_totals["estimated_cost_usd"] = round(self.usage_totals["estimated_cost_usd"] + float(au["estimated_cost"]), 6)
                        if not ok_g:
                            verify_rejections += 1
                            self.emit("progress", f"Double-check caught a gap before finishing: {g_note}")
                            self.messages.append({"role": "user", "content": f"SYSTEM GOAL DOUBLE-CHECK: Task appears incomplete — {g_note}\nResolve or verify this now before concluding."})
                            continue
                        self.emit("system", f"Double-check OK: {g_note}")
                    final_status = "completed"
                    final_summary = _ensure_reply_intent_header(content or "Done.") if (self.allow_subagents and self.turn_control_enabled) else (content or "Done.")
                    self.emit("assistant", final_summary, {"llm_ms": round(llm_ms, 1)})
                    break

                # Emit live progress narration (guaranteed '<doing this> in order to <why>' when /turn-control is ON).
                rc = (msg.get("reasoning_content") or msg.get("reasoning") or "").strip()
                if self.turn_control_enabled:
                    intent_line = _synthesize_intent_line(content, rc, tool_calls, step)
                    self.emit("progress", intent_line, {"step": step, "llm_ms": round(llm_ms, 1)})
                elif content:
                    self.emit("progress", content, {"step": step, "llm_ms": round(llm_ms, 1)})

                finished = False
                step_sigs: list[str] = []
                step_names: list[str] = []
                step_all_failed = True
                ran_subagents_this_step = False

                # Auto-upgrade from classical 30s budget to 120s swarm budget if coordinator invokes sub-agents.
                if (
                    self.budget_enabled
                    and self.budget_override_s is None
                    and turn_budget_s is not None
                    and turn_budget_s < self.swarm_budget_s
                    and any((tc.get("function") or {}).get("name") == "invoke_subagent" for tc in tool_calls)
                ):
                    turn_budget_s = float(self.swarm_budget_s)
                    self.emit("system", f"Swarm sub-agents detected -> upgraded time budget to {self.swarm_budget_s}s.")

                # Parallel VRAM-gated fan-out when the assistant emits 2+ read-only invoke_subagent calls in one turn!
                parsed_calls: list[tuple[int, dict[str, Any], str, str, Any]] = []
                parallel_sub_indices: list[int] = []
                for tc_idx, tc in enumerate(tool_calls):
                    fn_obj = tc.get("function") or {}
                    name = str(fn_obj.get("name", "")).strip()
                    call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                    args = _parse_tool_args(fn_obj.get("arguments", "{}"))
                    parsed_calls.append((tc_idx, tc, name, call_id, args))
                    if (
                        name == "invoke_subagent"
                        and can_spawn_subs
                        and isinstance(args, dict)
                        and str(args.get("access", "read_only")).lower() != "edit"
                    ):
                        parallel_sub_indices.append(tc_idx)

                parallel_results: dict[int, tuple[str, float]] = {}
                if len(parallel_sub_indices) >= 2:
                    ran_subagents_this_step = True
                    max_w, vram_note, vram_crit = _RESOURCE_GOV.recommend_parallel_workers(self.cfg.get("url", ""), len(parallel_sub_indices))
                    rem_now = _remaining_s()
                    sub_b = max(12, min(int(rem_now * 0.65), 45)) if rem_now is not None else None
                    self.emit(
                        "team",
                        f"Parallel fan-out: {len(parallel_sub_indices)} sub-agents via max_workers={max_w} ({vram_note}, worker_budget={sub_b or 'auto'}s).",
                        {"parallel": max_w, "vram_critical": vram_crit},
                    )
                    if vram_crit:
                        self.emit("error", f"VRAM safety ceiling (>=90%) hit — running workers sequentially (1 at a time) to prevent GPU crash.")

                    def _run_one_sub(idx: int) -> tuple[int, str, float]:
                        _, _, _, _, a = parsed_calls[idx]
                        t0_sub = time.perf_counter()
                        # Re-check VRAM right before each queued worker starts
                        _, _, crit_now = _RESOURCE_GOV.recommend_parallel_workers(self.cfg.get("url", ""), 1)
                        if crit_now:
                            time.sleep(1.0)
                        res_s = self.spawn_subagent(
                            role=str(a.get("role", "Specialist")),
                            task=str(a.get("task", "")),
                            access=str(a.get("access", "read_only")),
                            max_steps=int(a.get("max_steps", 8)),
                            budget_s=sub_b,
                        )
                        return idx, res_s, (time.perf_counter() - t0_sub) * 1000.0

                    with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
                        futs = [pool.submit(_run_one_sub, idx) for idx in parallel_sub_indices]
                        for f in concurrent.futures.as_completed(futs):
                            idx_done, out_s, ms_s = f.result()
                            parallel_results[idx_done] = (out_s, ms_s)

                for tc_idx, tc, name, call_id, args in parsed_calls:
                    if self._stop_event.is_set():
                        # Close any unexecuted tool_calls cleanly so messages.json stays OpenAI-valid on next turn.
                        for _, rem, rname, rcid, _ in parsed_calls[tc_idx:]:
                            self.messages.append({
                                "role": "tool",
                                "tool_call_id": rcid,
                                "name": rname or "unknown",
                                "content": "STOPPED: Aborted by user.",
                            })
                        raise RunCancelledError("Stopped by user.")

                    if name == "finish":
                        req_status = str(args.get("status", "completed") if isinstance(args, dict) else "completed").lower()
                        req_summary = str(args.get("summary", "") if isinstance(args, dict) else "").strip()
                        if req_status == "completed" and self.runtime.agent_mode == "edit":
                            ok_v, v_note, verified_py = verify_before_finish(self.runtime)
                            if not ok_v and verify_rejections < 2:
                                verify_rejections += 1
                                self.emit("progress", f"Mechanical verify rejected finish: {v_note}")
                                self.messages.append({
                                    "role": "tool", "tool_call_id": call_id, "name": "finish",
                                    "content": f"ERROR: {v_note}\nFix syntax errors before finishing.",
                                })
                                self.usage_totals["failed_tool_calls"] += 1
                                continue
                            if tool_trace and self.double_check and self.allow_subagents and verify_rejections < 1:
                                ok_g, g_note, au = audit_goal_achievement(user_text, req_summary, tool_trace, self.runtime, self.cfg)
                                self.usage_totals["prompt_tokens"] += int(au.get("prompt_tokens") or 0)
                                self.usage_totals["completion_tokens"] += int(au.get("completion_tokens") or 0)
                                self.usage_totals["total_tokens"] += int(au.get("total_tokens") or 0)
                                if au.get("estimated_cost") is not None:
                                    self.usage_totals["estimated_cost_usd"] = round(self.usage_totals["estimated_cost_usd"] + float(au["estimated_cost"]), 6)
                                if not ok_g:
                                    verify_rejections += 1
                                    self.emit("progress", f"Goal double-check rejected finish: {g_note}")
                                    self.messages.append({
                                        "role": "tool", "tool_call_id": call_id, "name": "finish",
                                        "content": f"DOUBLE-CHECK FAILED: {g_note}\nFix or verify the missing requirement before calling finish.",
                                    })
                                    continue
                                self.emit("system", f"Double-check OK: {g_note}")
                        final_status = req_status if req_status in ("completed", "failed", "blocked") else "completed"
                        raw_sum = req_summary or content or "Completed."
                        final_summary = _ensure_reply_intent_header(raw_sum) if (self.allow_subagents and self.turn_control_enabled) else raw_sum
                        self.messages.append({"role": "tool", "tool_call_id": call_id, "name": "finish", "content": f"Accepted ({final_status})."})
                        if self._drain_inbox():
                            # Live user message arrived right before finish — keep going to address it.
                            continue
                        self.emit("assistant", final_summary, {"status": final_status, "verified_py": verified_py})
                        finished = True
                        break

                    if tc_idx in parallel_results:
                        sig = loop_guard.make_sig(name, args)
                        out_str, elapsed_ms = parallel_results[tc_idx]
                        was_loop_blocked = False
                    elif name == "invoke_subagent" and can_spawn_subs and isinstance(args, dict):
                        ran_subagents_this_step = True
                        t0_s = time.perf_counter()
                        sig = loop_guard.make_sig(name, args)
                        rem_now = _remaining_s()
                        sub_b = max(12, min(int(rem_now * 0.70), 45)) if rem_now is not None else None
                        out_str = self.spawn_subagent(
                            role=str(args.get("role", "Specialist")),
                            task=str(args.get("task", "")),
                            access=str(args.get("access", "read_only")),
                            max_steps=int(args.get("max_steps", 12)),
                            budget_s=sub_b,
                        )
                        elapsed_ms = (time.perf_counter() - t0_s) * 1000.0
                        was_loop_blocked = False
                    else:
                        sig = loop_guard.make_sig(name, args)
                        grounding_blk = check_tool_grounding(name, args, known_urls) if self.fact_check_enabled else None
                        loop_blk = loop_guard.pre_check(name, sig) if self.turn_control_enabled else None
                        blocked_msg = grounding_blk or loop_blk
                        was_loop_blocked = blocked_msg is not None
                        if blocked_msg is not None:
                            out_str = blocked_msg
                            elapsed_ms = 0.0
                        elif isinstance(args, dict) and "_raw_parse_error" in args:
                            out_str = f"ERROR: Malformed JSON args for '{name}'."
                            elapsed_ms = 0.0
                        else:
                            out_str, elapsed_ms = self.runtime.dispatch(name, args)

                    known_urls.update(_extract_urls(out_str))
                    is_err = was_loop_blocked or is_tool_failure(out_str)
                    is_transient = is_err and ("timed out" in out_str.lower() or "timeout" in out_str.lower())
                    loop_guard.record(name, sig, failed=is_err, blocked=was_loop_blocked, transient=is_transient)
                    step_sigs.append(sig)
                    step_names.append(name)
                    if not is_err:
                        step_all_failed = False
                    self.usage_totals["tool_calls"] += 1
                    if is_err:
                        self.usage_totals["failed_tool_calls"] += 1
                    tool_trace.append({"step": step, "tool": name, "elapsed_ms": round(elapsed_ms, 1), "error": is_err, "out_chars": len(out_str)})
                    recent_digest_lines.append(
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
                            "full_output": out_str[:max_tool_chars],
                            "full_args": raw_args_str[:2000],
                            "trimmed": len(out_str) > 600 or len(raw_args_str) > 110,
                            "total_chars": len(out_str),
                        },
                    )
                    if len(out_str) > max_tool_chars:
                        out_str = out_str[:max_tool_chars] + f"\n... [TRUNCATED {len(out_str) - max_tool_chars} chars]"
                    self.messages.append({"role": "tool", "tool_call_id": call_id, "name": name, "content": out_str})
                    self._save_state()

                if finished:
                    break
                if step_sigs and self.turn_control_enabled:
                    abort_reason = loop_guard.check_step_abort(step_sigs, step_all_failed, step_names)
                    if abort_reason:
                        final_status = "loop_stopped"
                        final_summary = (
                            f"Hard loop guard halted execution at step {step}: {abort_reason} "
                            "Adjust your prompt or inspect tool outputs before continuing."
                        )
                        self.emit("error", final_summary, {"status": "loop_stopped", "step": step})
                        self.messages.append({"role": "assistant", "content": final_summary})
                        break

                # Jev-style Meta-Cognition (/meta-cog): independent process-health sensing after fan-out or every 2 steps.
                rem_c = _remaining_s()
                if (
                    self.meta_cog_enabled
                    and self.allow_subagents
                    and (ran_subagents_this_step or (step >= 2 and step % 2 == 0))
                    and (rem_c is None or rem_c > 8.0)
                ):
                    snap = _RESOURCE_GOV.snapshot(self.cfg.get("url", ""))
                    digest = "\n".join(recent_digest_lines[-8:])
                    verdict, c_usage, c_ms = run_meta_critic(
                        user_text, step, rem_c, snap.get("vram_pct"), digest, self.cfg, cancel_event=self._stop_event
                    )
                    with self._state_lock:
                        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
                            self.usage_totals[k] += c_usage.get(k, 0)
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
                # Reached max_steps without calling finish — always report clearly to the user!
                self.emit(
                    "assistant",
                    f"Paused at step limit ({self.max_steps} steps). Modified files so far: {self.runtime.modified_files or '(none)'}. Reply `continue` to keep going.",
                    {"status": "max_steps_reached"},
                )
        except RunCancelledError:
            final_status = "stopped"
            final_summary = "Stopped by user."
            self.emit("system", final_summary, {"status": "stopped"})
        finally:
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
            "execution_mode": self.runtime.execution_mode,
            "agent_mode": self.runtime.agent_mode,
            "permission_policy": self.runtime.permission_policy,
            "status": final_status,
            "summary": final_summary,
            "modified_files": self.runtime.modified_files,
            "verified_py_files": verified_py,
            "loaded_skills": list(self.runtime.skills.pinned.keys()),
            "metrics": {**self.usage_totals, "wall_time_s": wall_s},
            "tool_trace": tool_trace,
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
) -> dict[str, Any]:
    sess = AgentSession(
        workspace_dir=work_dir,
        session_dir=log_dir,
        execution_mode=execution_mode,
        agent_mode=agent_mode,
        permission_policy=permission_policy,
        provider=cfg.get("provider", ""),
        model=cfg.get("model", ""),
        max_steps=max_steps,
        extra_skill_dirs=extra_skill_dirs,
    )
    try:
        return sess.send(task)
    finally:
        sess.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Minik-Ajan v3 Autonomous Agent Engine")
    parser.add_argument("--workspace", default="", help="Workspace directory (mounted at /workspace in docker mode).")
    parser.add_argument("--mode", choices=["docker", "folder"], default=os.getenv("AGENT_EXEC_MODE", "docker"), help="Execution mode (default: docker).")
    parser.add_argument("--agent-mode", choices=["edit", "plan"], default="edit", help="Initial agent mode (edit or read-only plan).")
    parser.add_argument("--permission", choices=["auto", "ask", "strict"], default=os.getenv("AGENT_PERMISSION_POLICY", "auto"))
    parser.add_argument("--task", default="", help="Single prompt or /command to execute.")
    parser.add_argument("--task-file", default="", help="Optional task file path.")
    parser.add_argument("--session-dir", default="", help="Persistent session directory for multi-turn state & events.jsonl.")
    parser.add_argument("--session-id", default="", help="Optional session ID.")
    parser.add_argument("--provider", default="", help="Provider override: deepseek, deepinfra, or openrouter.")
    parser.add_argument("--model", default="", help="Model slug override.")
    parser.add_argument("--max-steps", type=int, default=int(os.getenv("MAX_STEPS", "25")))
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
        provider=args.provider,
        model=args.model,
        max_steps=args.max_steps,
    )

    task = args.task
    if not task and args.task_file:
        task = Path(args.task_file).read_text(encoding="utf-8")
    elif not task and (work_dir / "task.md").exists():
        task = (work_dir / "task.md").read_text(encoding="utf-8")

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
