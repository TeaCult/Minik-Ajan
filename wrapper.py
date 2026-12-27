"""
Minik-Ajan v3 Core Engine & Session Runtime (wrapper.py)
--------------------------------------------------------
Agent engine shared identically by CLI (orchestrator.py) and Web UI (server.py):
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
import json
from itertools import count
import os
import queue
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from simple_robust_tools import (  # noqa: E402
    ACCESS_MODES,
    PermissionQueue,
    read_regular_file,
    BudgetExceededError,
    RunCancelledError,
    TOOL_REGISTRY,
    ToolRuntime,
    load_dotenv_simple,
    MODEL_DEFAULTS, resolve_llm_provider,
)

load_dotenv_simple()

from internal_tools.llm import call_llm, call_ollama_fast_chat, is_local_endpoint  # noqa: E402
from internal_tools.turn import (  # noqa: E402
    _Turn, _ToolCall, _messages_char_len, response_parts, parse_tool_calls,
    _parse_tool_args as _parse_tool_args,  # Harbor adapter compatibility
    compact_messages, verify_before_finish, _synthesize_intent_line, _ensure_reply_intent_header,
)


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
        double_check: bool | None = None,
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
        gpu_monitoring: bool | None = None,
        worker_model: str = "",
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
        self.double_check = os.getenv("MINIK_VERIFY", "0") == "1" if double_check is None else double_check
        self.gpu_monitoring = os.getenv("MINIK_GPU_MONITOR", "0") == "1" if gpu_monitoring is None else gpu_monitoring
        # Independent controls are persisted per session.
        self.meta_cog_enabled: bool = (os.getenv("MINIK_META_COG", "0") != "0") if meta_cog_enabled is None else bool(meta_cog_enabled)
        self.fact_check_enabled: bool = (os.getenv("MINIK_FACT_CHECK", "0") != "0") if fact_check_enabled is None else bool(fact_check_enabled)
        self.urgency_enabled: bool = (os.getenv("MINIK_URGENCY", "1") != "0") if urgency_enabled is None else bool(urgency_enabled)
        self.budget_enabled: bool = (os.getenv("MINIK_DEFAULT_BUDGET", "1") != "0") if budget_enabled is None else bool(budget_enabled)
        self.classic_budget_s: int = max(5, min(3600, int(os.getenv("MINIK_CLASSIC_BUDGET_S", str(classic_budget_s)))))
        self.swarm_budget_s: int = max(15, min(3600, int(os.getenv("MINIK_SWARM_BUDGET_S", str(swarm_budget_s)))))
        self.budget_override_s: int | None = int(budget_override_s) if budget_override_s is not None else None
        raw_sw = (swarm_mode if swarm_mode is not None else os.getenv("MINIK_SWARM_MODE", "off")).strip().lower()
        self.swarm_mode: str = raw_sw if raw_sw in ("on", "off", "auto") else "off"
        self.turn_control_enabled: bool = (os.getenv("MINIK_TURN_CONTROL", "1") != "0") if turn_control_enabled is None else bool(turn_control_enabled)
        self.title = title
        self.max_steps = max_steps
        self.allow_subagents = allow_subagents
        self.cfg = resolve_llm_provider(provider_override=provider, model_override=model)
        self.worker_model = worker_model
        self._explicit_model = bool(provider or model)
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
        self._resource_snapshot = {}
        self._load_if_exists()
        if access_scope is not None:
            self.runtime.access_scope = access_scope if access_scope in ACCESS_MODES else "workspace"
        self._sync_mode_skills()
        if self.gpu_monitoring and self.session_dir:
            self._snapshot()
        self._save_state()

    # Slash command, attribute and human-readable purpose.
    _SWITCHES = {
        "verify": ("double_check", "Final goal double-check"),
        "gpu": ("gpu_monitoring", "GPU monitoring"),
        "meta-cog": ("meta_cog_enabled", "Meta-Cognition process health"),
        "fact-check": ("fact_check_enabled", "Fetch URL guard and fact-check skill"),
        "urgency": ("urgency_enabled", "Critical facts first and progressive compression"),
        "swarm-research": ("swarm_mode", "Parallel research"),
        "turn-control": ("turn_control_enabled", "Progress narration and loop guard"),
    }
    _ALIASES = {"critic": "meta-cog", "metacog": "meta-cog", "swarm": "swarm-research",
                "factcheck": "fact-check", "turncontrol": "turn-control"}

    def _snapshot(self) -> dict[str, Any]:
        if self.gpu_monitoring:
            from internal_tools.resources import _RESOURCE_GOV

            self._resource_snapshot = _RESOURCE_GOV.snapshot(self.cfg["url"], self.runtime.control)
        else:
            self._resource_snapshot = {}
        return self._resource_snapshot

    def _sync_mode_skills(self) -> None:
        skills = self.runtime.skills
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
            if cmd == "gpu":
                self._snapshot()
            # Meta-cognition runs outside the prompt. A live toggle must leave the
            # in-flight assistant message and its tool replies untouched.
            if cmd != "meta-cog":
                self._refresh_system_message()
            self._save_state(settings_only=cmd == "meta-cog")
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

    def _drain_inbox(self, before: dict | None = None) -> list[str]:
        """Drain any queued live user steering messages into self.messages right before the next step."""
        pulled: list[str] = []
        while True:
            try:
                pulled.append(self._inbox.get_nowait())
            except queue.Empty:
                break
        if pulled:
            if before is not None:
                self.messages.append(before)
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
        "context_limit_tokens": (2000, 250_000),
        "classic_budget_s": (5, 3600), "swarm_budget_s": (15, 3600),
    }

    @classmethod
    def _saved_flags(cls):
        return [attr for attr, _ in cls._SWITCHES.values() if attr != "swarm_mode"] + ["budget_enabled"]

    @staticmethod
    def parse_max_steps(value: str | int) -> int:
        """Zero disables the parent turn's step limit, independently of its timer."""
        if str(value).strip().lower() == "off":
            return 0
        steps = int(value)
        return max(3, steps) if steps else 0

    def _restore_limits(self, state: dict) -> None:
        if state.get("max_steps") is not None:
            self.max_steps = self.parse_max_steps(state["max_steps"])
        for name, (low, high) in self._LIMITS.items():
            if state.get(name):
                setattr(self, name, max(low, min(high, int(state[name]))))
        if "budget_override_s" in state:
            override = state["budget_override_s"]
            self.budget_override_s = None if override is None else int(override)

    def _restore_settings(self, state: dict) -> None:
        self.title = state.get("title", self.title)
        if not self._explicit_model and state.get("provider") in MODEL_DEFAULTS and state.get("model"):
            self.cfg = resolve_llm_provider(state["provider"], state["model"])
        self.worker_model = state.get("worker_model", self.worker_model)
        for name, options in self._RUNTIME_SETTINGS.items():
            if state.get(name) in options:
                setattr(self.runtime, name, state[name])
        self._restore_limits(state)
        # Earlier sessions saved the progress critic under its original name.
        state.setdefault("meta_cog_enabled", state.get("critic_enabled"))
        for name in self._saved_flags():
            if isinstance(state.get(name), bool):
                setattr(self, name, state[name])
        if state.get("language") in ("tr", "en"):
            self.language = state["language"]
        if state.get("swarm_mode") in ("on", "off", "auto"):
            self.swarm_mode = state["swarm_mode"]
        if isinstance(state.get("usage_totals"), dict):
            self.usage_totals.update(state["usage_totals"])
        for skill in state.get("pinned_skills") or []:
            self.runtime.skills.load(skill)

    def _load_if_exists(self) -> None:
        # A damaged history file should not prevent recovery of the session settings.
        for path, expected in ((self._state_path(), dict), (self._messages_path(), list)):
            if not path or not path.exists():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if not isinstance(data, expected):
                    raise ValueError(f"Expected {expected.__name__}")
                if expected is dict:
                    self._restore_settings(data)
                else:
                    self.messages = self._restore_messages(data)
            except (OSError, ValueError, TypeError) as exc:
                print(f"Unable to restore {path}: {exc}", file=sys.stderr)

    def _save_state(self, *, settings_only: bool = False) -> None:
        if not self.session_dir:
            return
        # Serialize a live settings change with normal turn checkpoints.
        with self._state_lock:
            self._write_state(settings_only)

    def _write_state(self, settings_only: bool) -> None:
        if not settings_only:
            self.runtime.skills.refresh()
        self.usage_totals["redactions_count"] = self.runtime.redactions_count
        cur_ctx_tokens = _messages_char_len(self.messages) // 4
        workspace = self.workspace_dir
        if workspace.is_relative_to(_HERE):
            workspace = workspace.relative_to(_HERE)
        state = {
            "id": self.session_id,
            "user_id": self.user_id,
            "title": self.title,
            "workspace_dir": str(workspace),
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
            "worker_model": self.worker_model,
            "status": self.status,
            "pinned_skills": list(self.runtime.skills.pinned.keys()),
            "available_skills": sorted(self.runtime.skills.index),
            "modified_files": self.runtime.modified_files,
            "usage_totals": self.usage_totals,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        files = [(self._state_path(), state)]
        if not settings_only:
            files.insert(0, (self._messages_path(), self.messages))
        for path, data in files:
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

    def spawn_subagent(self, role: str, task: str, access: str = "read_only", max_steps: int = 12,
                       budget_s: int | None = None, model: str = "") -> str:
        from internal_tools.swarm import spawn_subagent

        return spawn_subagent(self, role, task, access, max_steps, budget_s, model)

    def run_teamwork(self, goal: str) -> dict[str, Any]:
        if not self.allow_subagents:
            return self._slash("Sub-agents are disabled for this session.", "blocked")
        from internal_tools.swarm import run_teamwork

        return run_teamwork(self, goal)

    def pack_deliverables(self, summary: str = "", zip_name: str = "PAYLOAD.zip") -> str:
        from internal_tools.commands import pack_deliverables

        return pack_deliverables(self, summary, zip_name)

    def run_learn(self, arg_str: str) -> str:
        from internal_tools.commands import run_learn

        return run_learn(self, arg_str)

    def handle_slash_command(self, raw: str) -> tuple[bool, dict[str, Any] | None]:
        if not raw.lstrip().startswith("/"):
            return False, None
        from internal_tools.commands import handle_slash_command

        return handle_slash_command(self, raw)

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
            from internal_tools.review import audit_goal_achievement

            ok, note, usage = audit_goal_achievement(turn.user_text, summary, turn.tool_trace, self.runtime, self.cfg)
            self._record_usage(usage)
            if not ok:
                turn.verify_rejections += 1
                self.emit("progress", f"Goal double-check rejected finish: {note}")
                return f"DOUBLE-CHECK FAILED: {note}\nFix or verify the missing requirement before concluding."
            self.emit("system", f"Double-check OK: {note}")
        return None

    def _finish(self, turn: _Turn, args: dict, draft: str) -> tuple[str, tuple[str, str] | None]:
        """A rejected finish leaves the model free to repair its work in this batch."""
        status = str(args.get("status", "completed")).lower()
        # A model can send the entire answer in content and a receipt in finish.
        # A lone progress line, on the other hand, needs the tool's summary.
        first, _, rest = draft.partition("\n")
        intent_only = not rest.strip() and (first.startswith("🔵") or " in order to " in first.lower())
        answer = "" if intent_only else draft
        summary = answer or str(args.get("summary", "")).strip() or draft or "Completed."
        if status not in ("completed", "failed", "blocked"):
            return "ERROR: Invalid finish status.", None
        if status == "completed" and self.runtime.agent_mode == "edit":
            rejection = self._verify_completion(turn, summary, explicit=True)
            if rejection:
                self.usage_totals["failed_tool_calls"] += 1
                return rejection, None
        return f"Accepted ({status}).", (status, summary)

    def _dispatch_call(self, turn: _Turn, call: _ToolCall, signature: str) -> tuple[str, float, bool]:
        """Run ordinary tools only after URL provenance and repeat checks."""
        if turn.known_urls is not None:
            from internal_tools.review import check_tool_grounding

            blocked = check_tool_grounding(call.name, call.args, turn.known_urls)
            if blocked:
                return blocked, 0.0, True
        if self.turn_control_enabled:
            blocked = turn.loop_guard.pre_check(call.name, signature)
            if blocked:
                return blocked, 0.0, True
        if call.malformed or call.name == "finish":
            return f"ERROR: Malformed arguments for '{call.name}'.", 0.0, False
        output, elapsed = self.runtime.dispatch(call.name, call.args)
        return output, elapsed, False

    def _report_tool(self, turn: _Turn, step: int, call: _ToolCall, output: str, elapsed: float, failed: bool) -> str:
        """Keep a bounded model result and a separate preview for the browser."""
        if turn.known_urls is not None:
            from internal_tools.review import _extract_urls

            turn.known_urls.update(_extract_urls(output))
        self.usage_totals["tool_calls"] += 1
        self.usage_totals["failed_tool_calls"] += int(failed)
        turn.tool_trace.append({
            "step": step, "tool": call.name, "elapsed_ms": round(elapsed, 1),
            "error": failed, "out_chars": len(output),
        })
        # Keep the last eight results available if Meta-Cog is switched on mid-turn.
        preview = output.replace("\n", " ")[:220]
        turn.recent_digest.append(f"s{step} {call.name}({'ERR' if failed else 'OK'}): {preview}")
        del turn.recent_digest[:-8]

        args = json.dumps(call.args, ensure_ascii=False, default=str)
        summary = f"{call.name}({args[:110]}) -> {len(output)}c in {elapsed:.0f}ms"
        self.emit("tool", summary + (" [ERR]" if failed else ""), {
            "tool": call.name, "elapsed_ms": round(elapsed, 1), "error": failed,
            "preview": output[:600], "full_output": output,
            "full_args": args, "trimmed": len(output) > 600 or len(args) > 110,
            "total_chars": len(output),
        })
        if len(output) <= turn.max_tool_chars:
            return output
        return output[:turn.max_tool_chars] + f"\n... [TRUNCATED {len(output) - turn.max_tool_chars} chars]"

    def _execute_tool_batch(self, turn: _Turn, step: int, assistant: dict) -> tuple[str, str] | None:
        """Run calls in order and close every tool ID before accepting user steering."""
        calls = parse_tool_calls(assistant["tool_calls"])
        self.messages.append(assistant)
        signatures, names = [], []
        parallel_results = {}
        completion = None
        remaining = "Skipped after finish."
        recorded = 0
        try:
            for index, call in enumerate(calls):
                self.runtime.control.check()
                if call.name == "finish" and call.valid_object:
                    output, completion = self._finish(turn, call.args, assistant["content"])
                else:
                    signature = turn.loop_guard.make_sig(call.name, call.args)
                    if turn.can_spawn and call.name == "invoke_subagent" and call.valid_object:
                        from internal_tools.swarm import worker_result

                        output, elapsed = worker_result(self, turn, calls, index, parallel_results)
                        blocked = False
                    else:
                        output, elapsed, blocked = self._dispatch_call(turn, call, signature)
                    failed = turn.loop_guard.record_result(call.name, signature, output, blocked)
                    signatures.append(signature)
                    names.append(call.name)
                    output = self._report_tool(turn, step, call, output, elapsed, failed)
                self.messages.append(call.result(output))
                recorded += 1
                if completion:
                    break
        except RunCancelledError:
            remaining = "stopped"
            raise
        except BudgetExceededError:
            remaining = "budget_reached"
            raise
        except Exception:
            remaining = "ERROR: Tool batch interrupted."
            raise
        finally:
            # Providers require exactly one reply for every ID, even after stop or early finish.
            self.messages.extend(call.result(remaining) for call in calls[recorded:])
            self._save_state()

        if self._drain_inbox():
            return None
        if completion or not self.turn_control_enabled:
            return completion
        return self._check_loop(turn, step, signatures, names)

    @staticmethod
    def _check_loop(turn: _Turn, step: int, signatures: list, names: list[str]) -> tuple[str, str] | None:
        reason = turn.loop_guard.check_step_abort(signatures, names)
        if reason:
            return "loop_stopped", f"Hard loop guard halted execution at step {step}: {reason} Adjust your prompt or inspect tool outputs before continuing."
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

    def _synthesis_evidence(self, reasoning_draft: str) -> str:
        """Flatten tool responses into text for the tool-free final call."""
        chunks = []
        for message in self.messages[-16:]:
            role = message.get("role")
            text = str(message.get("content") or "").strip()
            if not text:
                continue
            if role == "tool":
                chunks.append(f"[TOOL {message.get('name', 'tool')}]: {text[:1600]}")
            elif role in ("user", "assistant"):
                chunks.append(f"[{role.upper()}]: {text[:600]}")
        if reasoning_draft:
            chunks.append(f"[PARTIAL REASONING DRAFT]: {reasoning_draft[:900]}")
        return "\n\n".join(chunks)[-4800:]

    def _force_budget_synthesis(self, user_text: str, reason: str, reasoning_draft: str = "") -> str:
        """Use the reserved time for a final answer, falling back to collected evidence."""
        self.emit("system", f"Fast synthesis triggered ({reason}); compiling verified findings now.", {"status": "budget_reached"})
        transcript = self._synthesis_evidence(reasoning_draft)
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
        try:
            fast = call_ollama_fast_chat(
                synth_msgs, self.cfg, max_tokens=512, timeout=self._synthesis_timeout(28),
                cancel_event=self._stop_event, deadline_ts=self._turn_deadline,
            )
            if fast:
                text, usage, _ = fast
                self._record_usage(usage)
                if text:
                    return text
            response, _ = call_llm(
                synth_msgs, [], self.cfg, max_tokens=2048, temperature=0.1, max_attempts=1,
                timeout=self._synthesis_timeout(18), cancel_event=self._stop_event, deadline_ts=self._turn_deadline,
            )
            self._record_usage(response.get("usage") or {})
            message = (response.get("choices") or [{}])[0].get("message") or {}
            text = (message.get("content") or "").strip()
            reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
            return text or reasoning.strip()[-1200:] or partial_summary
        except RunCancelledError:
            raise
        except BudgetExceededError:
            return partial_summary
        except Exception as exc:
            return f"Synthesis fallback failed ({exc}).\n\n{partial_summary}"

    def _synthesis_timeout(self, limit: float) -> float:
        remaining = self._remaining_s()
        if remaining is None:
            return limit
        if remaining <= 0:
            raise BudgetExceededError("No time left for synthesis.")
        return min(limit, remaining)

    def _set_deadline(self, turn: _Turn) -> None:
        deadline = turn.started + turn.budget if turn.budget is not None else None
        if self._parent_deadline is not None:
            deadline = min(deadline, self._parent_deadline) if deadline is not None else self._parent_deadline
        self._turn_deadline = deadline
        # Reserve 15% of the wall-clock budget for the final answer.
        self.runtime.control.deadline = None if deadline is None else turn.started + (deadline - turn.started) * 0.85

    def _new_turn(self, text: str, max_tool_chars: int) -> _Turn:
        can_spawn = self.allow_subagents and self.swarm_mode != "off"
        swarm = self.swarm_mode == "on" or text.strip().lower().startswith("/teamwork")
        if self.swarm_mode == "auto":
            swarm |= bool(re.search(r"\b(swarm|sub[- ]?agents?|workers?|fan[- ]?out|invoke_subagent|cross[_ -]?think)\b", text, re.I))
        default = self.swarm_budget_s if can_spawn and swarm else self.classic_budget_s
        budget = float(self.budget_override_s or default) if self.budget_enabled else None
        turn = _Turn(text, max_tool_chars, time.perf_counter(), budget, can_spawn)
        self._set_deadline(turn)
        return turn

    def _upgrade_swarm_budget(self, turn: _Turn) -> None:
        if self.budget_override_s is not None or turn.budget is None or turn.budget >= self.swarm_budget_s:
            return
        self.runtime.control.check()
        turn.budget = float(self.swarm_budget_s)
        self._set_deadline(turn)
        self.emit("system", f"Swarm sub-agents detected -> upgraded time budget to {self.swarm_budget_s}s.")

    def _step_token_limit(self, turn: _Turn) -> int:
        """Apply each urgency reminder once while keeping its token cap on later steps."""
        is_local = is_local_endpoint(self.cfg.get("url", ""))
        step_max_tokens = 4096 if is_local else 16384
        rem = self._remaining_s()
        if self.urgency_enabled:
            fraction = rem / max(turn.budget or 1.0, 1.0) if rem is not None else 1
            stage = 2 if fraction <= 0.20 else 1 if fraction <= 0.45 else 0
            if stage > turn.urgency_stage:
                turn.urgency_stage = stage
                seconds = int(max(rem, 1))
                advice = ("Stop spawning new searches or workers. Deliver the highest-priority verified facts NOW."
                          if stage == 2 else "Keep reasoning tight, prioritize critical findings first, skip tangents.")
                self.messages.append({"role": "user", "content": f"URGENCY GATE {stage} ({seconds}s left): {advice}"})
                if stage == 2:
                    self.emit("system", f"Urgency Gate 2 ({seconds}s left) — converging on critical verified facts.")
            if turn.urgency_stage or rem is None:
                step_max_tokens = min(step_max_tokens, 2048 if turn.urgency_stage == 2 else 2560)

        return step_max_tokens

    def _prepare_step(self, turn: _Turn, step: int, workmem_chars: int | None) -> int:
        self.runtime.control.check()
        self._drain_inbox()
        if len(self.runtime.skills.pinned) != turn.pinned_count:
            turn.pinned_count = len(self.runtime.skills.pinned)
            self._refresh_system_message()

        step_max_tokens = self._step_token_limit(turn)
        base_ctx_chars = workmem_chars if workmem_chars is not None else self.context_limit_tokens * 4
        eff_limit_chars, gov_note = base_ctx_chars, None
        if self.gpu_monitoring:
            from internal_tools.resources import _RESOURCE_GOV

            eff_limit_chars, step_max_tokens, gov_note = _RESOURCE_GOV.adjust_limits(
                self.cfg["url"], base_ctx_chars, step_max_tokens, self.runtime.control
            )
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

        return step_max_tokens

    def _review_progress(self, turn: _Turn, step: int) -> tuple[str, str] | None:
        # Jev-style Meta-Cognition (/meta-cog): independent process-health sensing after fan-out or every 2 steps.
        rem_c = self._remaining_s()
        if (
            self.allow_subagents
            and (turn.ran_subagents or (step >= 2 and step % 2 == 0))
            and (rem_c is None or rem_c > 8.0)
        ):
            from internal_tools.review import run_meta_critic

            snap = self._snapshot()
            digest = "\n".join(turn.recent_digest)
            verdict, c_usage, c_ms = run_meta_critic(
                turn.user_text, step, rem_c, snap.get("vram_pct"), digest, self.cfg, cancel_event=self._stop_event,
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
                raw_ab = (
                    f"Meta-Cognition aborted turn at step {step}: {iss or 'Fatal grounding or logic failure detected.'}"
                    + (f"\nRecommended fix: {st_msg}" if st_msg else "")
                )
                return "meta_cog_aborted", raw_ab
        return None

    def _model_step(self, turn: _Turn, step: int, max_tokens: int) -> tuple[str, str] | None:
        schemas = ALL_TOOL_SCHEMAS if turn.can_spawn else BASE_TOOL_SCHEMAS
        control = self.runtime.control
        response, elapsed = call_llm(
            self.messages, schemas, self.cfg, max_tokens=max_tokens, timeout=180,
            cancel_event=control.stop, deadline_ts=control.deadline,
        )
        self.usage_totals["llm_calls"] += 1
        usage = response.get("usage") or {}
        self._record_usage(usage)
        if self.gpu_monitoring:
            from internal_tools.resources import _RESOURCE_GOV

            _RESOURCE_GOV.record_tps(int(usage.get("completion_tokens") or 0), elapsed)
        choices = response.get("choices") or []
        if not choices:
            return "error", "Empty choices from LLM."
        message = choices[0].get("message") or {}
        content, calls = response_parts(message)
        reasoning = (message.get("reasoning_content") or message.get("reasoning") or "").strip()
        assistant = {"role": "assistant", "content": content}
        if calls:
            assistant["tool_calls"] = calls
            intent = _synthesize_intent_line(content, reasoning, calls, step) if self.turn_control_enabled else content
            if intent:
                self.emit("progress", intent, {"step": step, "llm_ms": round(elapsed, 1)})
            turn.ran_subagents = False
            completion = self._execute_tool_batch(turn, step, assistant)
            if completion or not self.meta_cog_enabled:
                return completion
            return self._review_progress(turn, step)

        if self._drain_inbox(before=assistant):
            return None
        if not content:
            content = self._force_budget_synthesis(turn.user_text, "thinking exhausted output budget before final text", reasoning)
        rejection = self._verify_completion(turn, content, explicit=False)
        if rejection:
            self.messages.append({"role": "assistant", "content": content})
            self.messages.append({"role": "user", "content": f"SYSTEM DOUBLE-CHECK FAILED: {rejection}"})
            return None
        return "completed", content or "Done."

    def _run_steps(self, turn: _Turn, workmem_chars: int | None) -> tuple[str, str]:
        steps = range(1, self.max_steps + 1) if self.max_steps else count(1)
        for step in steps:
            max_tokens = self._prepare_step(turn, step, workmem_chars)
            completion = self._model_step(turn, step, max_tokens)
            if completion:
                return completion
        return "max_steps_reached", (
            f"Paused at step limit ({self.max_steps} steps). Modified files so far: "
            f"{self.runtime.modified_files or '(none)'}. Reply 'continue' to keep going."
        )

    def _send(self, user_text: str, workmem_chars: int | None = None, max_tool_chars: int = 14_000) -> dict[str, Any]:
        turn = self._new_turn(user_text, max_tool_chars)
        try:
            self.runtime.control.check()
            handled, result = self.handle_slash_command(user_text)
            if handled:
                return result
        except (RunCancelledError, BudgetExceededError) as exc:
            return {"status": "stopped" if isinstance(exc, RunCancelledError) else "budget_reached", "summary": str(exc)}

        if self.title == "New Chat" and user_text.strip():
            self.title = user_text.strip().splitlines()[0][:48]
        self.status = "running"
        self._refresh_system_message(user_text)
        self.messages.append({"role": "user", "content": user_text})
        self.emit("user", user_text)
        self._save_state()
        turn.pinned_count = len(self.runtime.skills.pinned)
        if self.fact_check_enabled:
            from internal_tools.review import known_urls

            turn.known_urls = known_urls(self.messages[-12:])

        try:
            try:
                status, summary = self._run_steps(turn, workmem_chars)
            except BudgetExceededError:
                status = "budget_reached"
                summary = self._force_budget_synthesis(user_text, "turn budget reached")
        except RunCancelledError:
            status, summary = "stopped", "Stopped by user."
        except Exception as exc:
            status, summary = "error", str(exc)
        finally:
            self.status = "idle"

        if status in ("stopped", "error"):
            self.emit("system" if status == "stopped" else "error", summary, {"status": status})
        else:
            if self.turn_control_enabled and status not in ("loop_stopped", "max_steps_reached") and (self.allow_subagents or status == "budget_reached"):
                summary = _ensure_reply_intent_header(summary)
            self.messages.append({"role": "assistant", "content": summary})
            event = "error" if status in ("loop_stopped", "meta_cog_aborted") else "assistant"
            self.emit(event, summary, {"status": status, "verified_py": turn.verified_py})
        self._save_state()

        wall_s = round(time.perf_counter() - turn.started, 2)
        self.emit(
            "usage",
            f"status={status} | wall={wall_s}s | tok={self.usage_totals['total_tokens']} | cost=${self.usage_totals['estimated_cost_usd']:.6f}",
            {"wall_time_s": wall_s, **self.usage_totals},
        )
        return {
            "run_id": self.session_id,
            "provider": self.cfg["provider"],
            "model": self.cfg["model"],
            **{key: getattr(self.runtime, key) for key in self._RUNTIME_SETTINGS},
            "language": self.language,
            "status": status,
            "summary": summary,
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
    parser.add_argument("--provider", default="", help="Provider override: deepseek, deepinfra, openrouter, ollama, codex or agy.")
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
