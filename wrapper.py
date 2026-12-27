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
    resolve_llm_provider,
)

load_dotenv_simple()

from internal_tools.llm import call_llm, call_ollama_fast_chat, is_local_endpoint  # noqa: E402
from internal_tools.turn import (  # noqa: E402
    _Turn, _ToolCall, _messages_char_len, _extract_fallback_tool_calls, parse_tool_calls,
    _parse_tool_args as _parse_tool_args,  # Harbor adapter compatibility
    compact_messages, verify_before_finish, is_tool_failure, _synthesize_intent_line, _ensure_reply_intent_header,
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

    def spawn_subagent(self, role: str, task: str, access: str = "read_only", max_steps: int = 12,
                       budget_s: int | None = None) -> str:
        from internal_tools.swarm import spawn_subagent

        return spawn_subagent(self, role, task, access, max_steps, budget_s)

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

    def _execute_tool_batch(self, turn: _Turn, step: int, assistant: dict) -> tuple[str, str] | None:
        """Keep the assistant request and its ordered tool results together, even on interruption."""
        calls = parse_tool_calls(assistant["tool_calls"])
        pending = {call.id: call for call in calls}

        def record(call: _ToolCall, output: str) -> None:
            self.messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": output})
            del pending[call.id]

        def read_only_worker(call: _ToolCall) -> bool:
            return (turn.can_spawn and call.name == "invoke_subagent" and isinstance(call.args, dict)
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
                if name == "invoke_subagent" and turn.can_spawn and isinstance(args, dict) and not malformed:
                    from internal_tools import swarm

                    if not turn.ran_subagents:
                        self._upgrade_swarm_budget(turn)
                        turn.ran_subagents = True
                    if call_id not in parallel_results and read_only_worker(call):
                        # Only independent, consecutive readers can run ahead of the current call.
                        group = []
                        for candidate in calls[index:]:
                            if not read_only_worker(candidate):
                                break
                            group.append(candidate)
                        if len(group) > 1:
                            parallel_results = swarm.parallel_workers(self, group)
                    if call_id in parallel_results:
                        out_str, elapsed_ms = parallel_results[call_id]
                    else:
                        out_str, elapsed_ms = swarm.run_worker(self, args)
                else:
                    grounding = None
                    if turn.known_urls is not None:
                        from internal_tools.review import check_tool_grounding

                        grounding = check_tool_grounding(name, args, turn.known_urls)
                    blocked = grounding or (turn.loop_guard.pre_check(name, sig) if self.turn_control_enabled else None)
                    was_loop_blocked = bool(blocked)
                    if blocked:
                        out_str, elapsed_ms = blocked, 0.0
                    elif malformed or name == "finish":
                        out_str, elapsed_ms = f"ERROR: Malformed arguments for '{name}'.", 0.0
                    else:
                        out_str, elapsed_ms = self.runtime.dispatch(name, args)

                if turn.known_urls is not None:
                    from internal_tools.review import _extract_urls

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
                if self.meta_cog_enabled:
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
            return completion
        if step_sigs and self.turn_control_enabled:
            reason = turn.loop_guard.check_step_abort(step_sigs, step_all_failed, step_names)
            if reason:
                summary = f"Hard loop guard halted execution at step {step}: {reason} Adjust your prompt or inspect tool outputs before continuing."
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

    def _prepare_step(self, turn: _Turn, step: int, workmem_chars: int | None) -> int:
        self.runtime.control.check()
        self._drain_inbox()
        if len(self.runtime.skills.pinned) != turn.pinned_count:
            turn.pinned_count = len(self.runtime.skills.pinned)
            self._refresh_system_message()

        # Independent /budget wall-clock ceiling + /urgency 3-gate compression controller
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
            digest = "\n".join(turn.recent_digest[-8:])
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
            self.messages, schemas, self.cfg, max_tokens=max_tokens, timeout=control.limit(180),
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
        content = (message.get("content") or "").strip()
        reasoning = (message.get("reasoning_content") or message.get("reasoning") or "").strip()
        calls = message.get("tool_calls") or _extract_fallback_tool_calls(content)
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
        for step in range(1, self.max_steps + 1):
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
