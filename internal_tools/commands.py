"""Commands for Minik-Ajan."""

from __future__ import annotations

import re
import zipfile
from typing import TYPE_CHECKING, Any

from simple_robust_tools import BudgetExceededError, RunCancelledError
from .llm import call_llm
from .turn import _messages_char_len, compact_messages


if TYPE_CHECKING:
    from wrapper import AgentSession


def pack_deliverables(session: AgentSession, summary: str = "", zip_name: str = "PAYLOAD.zip") -> str:
    """Write REPORT.md and pack clean workspace deliverables into PAYLOAD.zip on demand (excludes secrets/.git)."""
    skip_dirs = {".git", "__pycache__", "node_modules", ".venv", "venv", "SESSIONS", "AGENT_RUNS"}
    skip_files = {".env", "config.env", ".netrc", ".auth_secret", "users.json"}
    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", zip_name or "PAYLOAD.zip")
    if not safe_name.endswith(".zip"):
        safe_name += ".zip"
    last_summary = summary.strip()
    if not last_summary:
        for m in reversed(session.messages):
            if m.get("role") == "assistant" and m.get("content"):
                last_summary = str(m["content"]).strip()
                break
    report_path = session.workspace_dir / "REPORT.md"
    zip_path = session.workspace_dir / safe_name
    if any(path.is_symlink() for path in (report_path, zip_path)):
        return "ERROR: Refusing to write the report or archive through a symlink."
    report_md = (
        f"# Minik-Ajan Report — {session.title}\n\n"
        f"- **Session:** `{session.session_id}` | **Model:** `{session.cfg['provider']}/{session.cfg['model']}`\n"
        f"- **Mode:** `{session.runtime.execution_mode}` / `{session.runtime.agent_mode}` | **Tokens:** `{session.usage_totals['total_tokens']}` | **Cost:** `${session.usage_totals['estimated_cost_usd']:.5f}`\n"
        f"- **Modified Files:** `{session.runtime.modified_files or ['(none)']}`\n\n"
        f"## Summary\n\n{last_summary or '(no summary yet)'}\n"
    )
    report_path.write_text(report_md, encoding="utf-8")

    packed = 0
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fp in sorted(session.workspace_dir.rglob("*")):
            if fp.is_symlink() or not fp.is_file() or fp == zip_path or not fp.resolve().is_relative_to(session.workspace_dir):
                continue
            rel = fp.relative_to(session.workspace_dir)
            if any(part in skip_dirs for part in rel.parts):
                continue
            if fp.name in skip_files or fp.suffix.lower() in (".key", ".pem", ".p12", ".zip"):
                continue
            zf.write(fp, rel.as_posix())
            packed += 1
    session._save_state()
    return f"Packed `REPORT.md` + {packed} clean file(s) into `{safe_name}` (secrets & `.git` excluded)."

# ---- /learn Skill Distillation ----
def run_learn(session: AgentSession, arg_str: str) -> str:
    parts = arg_str.strip().split(None, 1)
    if not parts:
        return "Usage: /learn <skill-name> [optional extra notes]"
    raw_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", parts[0]).strip("-").lower()
    if not raw_name:
        return "ERROR: Invalid skill name."
    extra = parts[1].strip() if len(parts) > 1 else ""
    recent = [m for m in session.messages[-12:] if m.get("role") in ("user", "assistant")]
    transcript = "\n".join(f"{m['role'].upper()}: {str(m.get('content', ''))[:400]}" for m in recent)
    if extra and not recent:
        skill_md = f"---\nname: {raw_name}\ndescription: Learned workflow skill for {raw_name}.\n---\n\n# {raw_name}\n\n{extra}\n"
    else:
        prompt = (
            f"Distill the lessons and reusable workflow below into a concise SKILL.md named '{raw_name}'.\n"
            "Output ONLY valid Markdown starting with YAML frontmatter (`---\nname: ...\ndescription: ...\n---`).\n"
            f"Extra user notes: {extra or '(none)'}\n\nRecent session:\n{transcript[:4000]}"
        )
        try:
            resp, _ = call_llm([{"role": "user", "content": prompt}], [], session.cfg, max_tokens=1500, timeout=60, temperature=0.2,
                               cancel_event=session._stop_event, deadline_ts=session.runtime.control.deadline)
            skill_md = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            if not skill_md.strip().startswith("---"):
                skill_md = f"---\nname: {raw_name}\ndescription: Learned workflow skill for {raw_name}.\n---\n\n{skill_md.strip()}\n"
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception as exc:
            skill_md = f"---\nname: {raw_name}\ndescription: Learned skill ({exc}).\n---\n\n# {raw_name}\n\n{extra or transcript[:1000]}\n"
    target_dir = session.runtime.save_skill(raw_name, skill_md).parent
    session.runtime.skills.load(raw_name)
    session._refresh_system_message()
    session._save_state()
    return f"Learned & pinned skill `/{raw_name}` -> `{target_dir / 'SKILL.md'}`."

def _help(session: AgentSession) -> dict:
    session.runtime.skills.refresh()
    skills = ", ".join("/" + name for name in sorted(session.runtime.skills.index))
    return session._slash(
        "Modes: /plan, /edit, /docker, /folder, /permissions [auto|ask|strict], /access [workspace|ask|host]\n"
        "Controls: /model [provider model], /model worker [provider model|inherit], /steps, /limit, /budget [off|auto|seconds], /verify, /gpu, /meta-cog, /fact-check, "
        "/urgency, /turn-control, /swarm-research [on|auto|off]\n"
        "Session: /status, /stop, /compact, /new, /pack, /teamwork <goal>\n"
        "Memory: /remember <note>, /memory, /forget <keyword>\n"
        f"Skills: /learn <name> [notes], /<skillname> [task]\nAvailable skills: {skills or '(none)'}"
    )


def _status(session: AgentSession) -> dict:
    resources = session._snapshot()
    vram = "off"
    if session.gpu_monitoring:
        vram = "n/a" if resources.get("local") else "cloud"
        if resources.get("vram_pct") is not None:
            vram = f"{resources['vram_pct']:.1f}% ({resources['vram_used_gb']}/{resources['vram_total_gb']} GB)"
    runtime = session.runtime
    totals = session.usage_totals
    return session._slash(
        f"mode={runtime.execution_mode} (container={runtime.container_name or 'lazy'}) | "
        f"agent={runtime.agent_mode} | perm={runtime.permission_policy} | access={runtime.access_scope} | "
        f"provider={session.cfg['provider']}/{session.cfg['model']} | workers={session.worker_model or 'inherit'} | "
        f"meta-cog={'ON' if session.meta_cog_enabled else 'OFF'} | fact-check={'ON' if session.fact_check_enabled else 'OFF'} | "
        f"urgency={'ON' if session.urgency_enabled else 'OFF'} | budget={_budget_label(session)} | "
        f"swarm={session.swarm_mode.upper()} | turn-ctrl={'ON' if session.turn_control_enabled else 'OFF'} | "
        f"vram={vram} | avg_tps={resources.get('avg_tps') or 'n/a'} | "
        f"pinned_skills={list(runtime.skills.pinned)} | "
        f"msgs={len(session.messages)} | tok={totals['total_tokens']} | cost=${totals['estimated_cost_usd']:.5f}"
    )


def _model(session: AgentSession, value: str) -> dict:
    from .models import model_catalog, model_choice

    current = f"{session.cfg['provider']} {session.cfg['model']}"
    if not value:
        choices = ["- " + provider + " " + ", ".join(names) for provider, names in model_catalog().items()]
        return session._slash(
            f"Main: {current} | Workers: {session.worker_model or 'inherit'}\n"
            "Use /model <provider> [model], /model default, or /model worker <provider> [model]. Reset workers with /model worker inherit.\n"
            + "\n".join(choices)
        )
    worker = value.lower().startswith("worker ")
    choice = value.split(None, 1)[1] if worker else value
    if worker and choice.lower() == "inherit":
        session.worker_model = ""
        label = "inherit"
    else:
        try:
            cfg = model_choice(choice)
        except ValueError as exc:
            return session._slash(str(exc), "error")
        label = f"{cfg['provider']} {cfg['model']}"
        if worker:
            session.worker_model = label
        else:
            session.cfg = cfg
            session._resource_snapshot = {}
    session._save_state()
    return session._slash(f"{'Workers' if worker else 'Main model'}: {label}")


def _budget_label(session: AgentSession) -> str:
    if not session.budget_enabled:
        return "OFF"
    if session.budget_override_s is not None:
        return f"{session.budget_override_s}s"
    return f"auto ({session.classic_budget_s}s classic / {session.swarm_budget_s}s swarm)"


def _budget(session: AgentSession, value: str) -> dict:
    value = value.lower()
    if not value:
        return session._slash(f"Wall-clock budget: **{_budget_label(session)}**. Use /budget <seconds|auto|off>.")
    seconds = None
    enabled = value not in ("off", "none", "0")
    if enabled and value not in ("auto", "default", "on"):
        try:
            seconds = int(float(value[:-1]) * 60) if value.endswith("m") else int(value.rstrip("s"))
        except (ValueError, OverflowError):
            return session._slash("Usage: /budget <seconds|auto|off>")
        seconds = max(5, min(3600, seconds))
    session.budget_enabled = enabled
    session.budget_override_s = seconds
    session._save_state()
    return session._slash(f"Wall-clock budget set to **{_budget_label(session)}**.")


def _steps(session: AgentSession, value: str) -> dict:
    if value:
        try:
            session.max_steps = session.parse_max_steps(value)
        except ValueError:
            return session._slash("Usage: /steps <number >= 3|off>")
        session._save_state()
    label = session.max_steps or "OFF"
    return session._slash(f"Max steps per turn: **{label}**. Set with /steps <number >= 3|off>.")


def _limit(session: AgentSession, value: str) -> dict:
    low, high = session._LIMITS["context_limit_tokens"]
    if value:
        try:
            number = int(value.replace(",", "").lower().replace("k", "000"))
        except ValueError:
            return session._slash(f"Usage: /limit <{low}..{high}>")
        session.context_limit_tokens = max(low, min(high, number))
        session._save_state()
    current = session.context_limit_tokens
    label = f"Auto-compact limit: **{current:,} tokens** (~{current*4:,} chars)"
    return session._slash(f"{label}. Set with /limit <{low}..{high}>.")


def _runtime_mode(session: AgentSession, cmd: str) -> dict:
    runtime = session.runtime
    status = "completed"
    if cmd in ("plan", "edit"):
        runtime.agent_mode = cmd
        msg = f"Switched to **{cmd.upper()} mode** (exec={runtime.execution_mode}, permissions={runtime.permission_policy})."
    else:
        msg = runtime.set_execution_mode(cmd)
        if msg.startswith("ERROR:") or runtime.execution_mode != cmd:
            status = "error"
    session._refresh_system_message()
    session._save_state()
    return session._slash(msg, status)


def _permission(session: AgentSession, cmd: str, value: str) -> dict:
    attr = "permission_policy" if cmd == "permissions" else "access_scope"
    choices = session._RUNTIME_SETTINGS[attr]
    if value:
        if value.lower() not in choices:
            return session._slash(f"Use /{cmd} " + "|".join(choices), "error")
        setattr(session.runtime, attr, value.lower())
        session._refresh_system_message()
        session._save_state()
    msg = f"{cmd.capitalize()}: **{getattr(session.runtime, attr)}** (inherited by sub-agents)."
    if cmd == "access":
        msg += " Workspace confines commands. Ask prompts for outside paths. Host permits outside paths and full Folder access. Docker commands stay in the container."
    return session._slash(msg)


def _compact(session: AgentSession) -> dict:
    before = len(session.messages)
    chars = _messages_char_len(session.messages)
    session.messages = compact_messages(session.messages, session.runtime, keep_recent=6)
    session.usage_totals["compactions"] += 1
    session._save_state()
    return session._slash(
        f"Compacted context: {before} -> {len(session.messages)} messages "
        f"({chars:,} -> {_messages_char_len(session.messages):,} chars). "
        f"Pinned skills preserved: {list(session.runtime.skills.pinned)}."
    )


def _new(session: AgentSession) -> dict:
    session.messages = []
    session.runtime.modified_files = []
    session._refresh_system_message()
    session._save_state()
    return session._slash(f"Started fresh conversation thread (mode={session.runtime.execution_mode}/{session.runtime.agent_mode}, perm={session.runtime.permission_policy}).")


def _stop(session: AgentSession) -> dict:
    if session.request_stop():
        return session._slash("Stop signal sent.", "stopped")
    return session._slash("No active run to stop.")


def _memory(session: AgentSession) -> dict:
    memory = session.read_user_memory() or "(empty — use /remember <note> to save)"
    return session._slash(f"**Long-Term Memory ({session.user_id}):**\n{memory}")


def _skill(session: AgentSession, name: str, task: str) -> dict:
    skills = session.runtime.skills
    skills.refresh()
    if name not in skills.index:
        available = ", ".join("/" + key for key in sorted(skills.index))
        return session._slash(f"Unknown command /{name}. Try /help or a skill: {available or '(none)'}")
    loaded = skills.load(name)
    session._refresh_system_message()
    session._save_state()
    result = session._slash(f"Loaded & pinned skill /{name} ({len(loaded)} chars).")
    return session._send(task) if task else result


# Built-ins take priority over project skills. Each handler returns one session result.
_COMMANDS = {
    "help": lambda session, _: _help(session),
    "status": lambda session, _: _status(session),
    "budget": _budget,
    "model": _model,
    "compact": lambda session, _: _compact(session),
    "new": lambda session, _: _new(session),
    "stop": lambda session, _: _stop(session),
    "memory": lambda session, _: _memory(session),
    "remember": lambda session, arg: session._slash(session.append_user_memory(arg)),
    "forget": lambda session, arg: session._slash(session.forget_user_memory(arg)),
    "pack": lambda session, arg: session._slash(pack_deliverables(session, zip_name=arg or "PAYLOAD.zip")),
    "learn": lambda session, arg: session._slash(run_learn(session, arg)),
    "teamwork": lambda session, arg: session.run_teamwork(arg),
    "steps": _steps,
    "limit": _limit,
}
_ALIASES = {"?": "help", "abort": "stop", "cancel": "stop"}


def command_names() -> list[str]:
    """The browser completes the same commands and aliases that the router accepts."""
    from wrapper import AgentSession

    return sorted(set(_COMMANDS) | set(_ALIASES) | set(AgentSession._SWITCHES) | set(AgentSession._ALIASES)
                  | {"plan", "edit", "docker", "folder", "permissions", "access"})


def handle_slash_command(session: AgentSession, raw: str) -> tuple[bool, dict[str, Any] | None]:
    """Route commands from both the CLI and the browser."""
    text = raw.strip()
    if not text.startswith("/") or not text[1:].strip():
        return False, None
    parts = text[1:].split(None, 1)
    name = parts[0].lower()
    rest = parts[1] if len(parts) > 1 else ""
    cmd = _ALIASES.get(name, session._ALIASES.get(name, name))
    if cmd in _COMMANDS:
        return True, _COMMANDS[cmd](session, rest)
    if cmd in session._SWITCHES:
        return True, session._set_switch(cmd, rest)
    if cmd in ("plan", "edit", "docker", "folder"):
        return True, _runtime_mode(session, cmd)
    if cmd in ("permissions", "access"):
        return True, _permission(session, cmd, rest)
    return True, _skill(session, cmd, rest)
