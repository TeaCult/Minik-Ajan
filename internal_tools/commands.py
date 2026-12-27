"""Commands for Minik-Ajan."""

from __future__ import annotations

import re
import zipfile
from typing import Any, TYPE_CHECKING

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
            "Output ONLY valid Markdown starting with YAML frontmatter (`---\\nname: ...\\ndescription: ...\\n---`).\n"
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

# ---- Unified Slash Command Router ----
def handle_slash_command(session: AgentSession, raw: str) -> tuple[bool, dict[str, Any] | None]:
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
        session.runtime.skills.refresh()
        skills = sorted(session.runtime.skills.index)
        msg = (
            "Slash commands: `/plan` (read-only), `/edit` (full), `/docker` (default container), `/folder` (local folder), "
            "`/compact` (shrink context), `/new` (fresh thread), `/learn <name> [notes]` (save SKILL.md), "
            "`/permissions [auto|ask|strict], /access [workspace|ask|host]`, `/limit <tokens>`, `/steps <n>`, `/verify [on|off]`, "
            "`/gpu [on|off]`, `/meta-cog [on|off]`, `/fact-check [on|off]`, `/urgency [on|off]`, `/budget [off|auto|<sec>]`, "
            "`/swarm-research [on|off|auto]`, `/turn-control [on|off]`, `/pack`, `/stop`, `/remember <note>`, `/memory`, `/forget <kw>`, `/teamwork <goal>`, `/status`, or `/<skillname>`.\n"
            f"Available skills: {', '.join('/' + s for s in skills) or '(none)'}"
        )
        return True, session._slash(msg)

    if cmd == "status":
        res_snap = session._snapshot()
        vram_s = f"{res_snap['vram_pct']:.1f}% ({res_snap['vram_used_gb']}/{res_snap['vram_total_gb']} GB)" if res_snap.get("vram_pct") is not None else ("cloud" if not res_snap.get("local") else "n/a")
        if not session.gpu_monitoring:
            vram_s = "off"
        b_str = "OFF" if not session.budget_enabled else (f"{session.budget_override_s}s" if session.budget_override_s else f"{session.classic_budget_s}s/{session.swarm_budget_s}s")
        msg = (
            f"mode={session.runtime.execution_mode} (container={session.runtime.container_name or 'lazy'}) | "
            f"agent={session.runtime.agent_mode} | perm={session.runtime.permission_policy} | access={session.runtime.access_scope} | "
            f"provider={session.cfg['provider']}/{session.cfg['model']} | "
            f"meta-cog={'ON' if session.meta_cog_enabled else 'OFF'} | fact-check={'ON' if session.fact_check_enabled else 'OFF'} | "
            f"urgency={'ON' if session.urgency_enabled else 'OFF'} | budget={b_str} | "
            f"swarm={session.swarm_mode.upper()} | turn-ctrl={'ON' if session.turn_control_enabled else 'OFF'} | "
            f"vram={vram_s} | avg_tps={res_snap.get('avg_tps') or 'n/a'} | "
            f"pinned_skills={list(session.runtime.skills.pinned.keys())} | "
            f"msgs={len(session.messages)} | tok={session.usage_totals['total_tokens']} | cost=${session.usage_totals['estimated_cost_usd']:.5f}"
        )
        return True, session._slash(msg)

    if cmd in ("plan", "edit"):
        session.runtime.agent_mode = cmd
        session._refresh_system_message()
        session._save_state()
        msg = ("Switched to **PLAN mode** (read-only: edits & shell commands mechanically blocked)." if cmd == "plan"
               else f"Switched to **EDIT mode** (exec={session.runtime.execution_mode}, permissions={session.runtime.permission_policy}).")
        return True, session._slash(msg)

    if cmd in ("docker", "folder"):
        msg = session.runtime.set_execution_mode(cmd)
        session._refresh_system_message()
        session._save_state()
        return True, session._slash(msg, "error" if msg.startswith("ERROR:") or session.runtime.execution_mode != cmd else "completed")

    if cmd in ("permissions", "access"):
        attr = "permission_policy" if cmd == "permissions" else "access_scope"
        choices = session._RUNTIME_SETTINGS[attr]
        option = rest.lower()
        if option and option not in choices:
            msg = f"Use /{cmd} " + "|".join(choices)
            return True, session._slash(msg, "error")
        if option:
            setattr(session.runtime, attr, option)
            session._refresh_system_message()
            session._save_state()
        msg = f"{cmd.capitalize()}: **{getattr(session.runtime, attr)}** (inherited by sub-agents)."
        if cmd == "access":
            msg += " Workspace confines commands. Ask prompts for outside paths. Host allows outside files and unrestricted Folder commands. Docker commands stay in the container."
        return True, session._slash(msg)

    cmd = session._ALIASES.get(cmd, cmd)
    if cmd in session._SWITCHES:
        return True, session._set_switch(cmd, rest)

    if cmd == "budget":
        tok = rest.strip().lower()
        if not tok:
            b_desc = "OFF" if not session.budget_enabled else (f"{session.budget_override_s}s override" if session.budget_override_s else f"auto (classic={session.classic_budget_s}s, swarm={session.swarm_budget_s}s)")
            msg = f"Wall-clock time budget: **{b_desc}**. Use `/budget 30`, `/budget 120`, `/budget auto`, or `/budget off`."
        elif tok in ("off", "none", "0"):
            session.budget_enabled = False
            session.budget_override_s = None
            session._save_state()
            msg = "Wall-clock time budget turned **OFF** (unlimited wall time)."
        elif tok in ("auto", "default", "on"):
            session.budget_enabled = True
            session.budget_override_s = None
            session._save_state()
            msg = f"Wall-clock time budget set to **auto** (classic={session.classic_budget_s}s, swarm={session.swarm_budget_s}s)."
        else:
            try:
                sec = int(float(tok[:-1]) * 60) if tok.endswith("m") else int(tok.rstrip("s"))
                session.budget_enabled = True
                session.budget_override_s = max(5, min(3600, sec))
                session._save_state()
                msg = f"Wall-clock time budget set to **{session.budget_override_s}s**."
            except (ValueError, OverflowError):
                msg = "Usage: `/budget 30`, `/budget 120`, `/budget auto`, or `/budget off`."
        return True, session._slash(msg)

    if cmd == "pack":
        msg = pack_deliverables(session, zip_name=rest or "PAYLOAD.zip")
        return True, session._slash(msg)

    if cmd in ("steps", "limit"):
        steps = cmd == "steps"
        attr = "max_steps" if steps else "context_limit_tokens"
        low, high = session._LIMITS[attr]
        if rest:
            try:
                value = int(rest if steps else rest.replace(",", "").lower().replace("k", "000"))
            except ValueError:
                return True, session._slash(f"Usage: /{cmd} <{low}..{high}>")
            setattr(session, attr, max(low, min(high, value)))
            session._save_state()
        current = getattr(session, attr)
        msg = f"Max steps per turn: **{current}**" if steps else f"Auto-compact limit: **{current:,} tokens** (~{current*4:,} chars)"
        return True, session._slash(f"{msg}. Set with /{cmd} <{low}..{high}>.")

    if cmd == "remember":
        msg = session.append_user_memory(rest)
        return True, session._slash(msg)

    if cmd == "memory":
        mem = session.read_user_memory()
        msg = f"**Long-Term Memory ({session.user_id}):**\n{mem or '(empty — use `/remember <note>` to save)'}"
        return True, session._slash(msg)

    if cmd == "forget":
        msg = session.forget_user_memory(rest)
        return True, session._slash(msg)

    if cmd == "compact":
        before_n, before_c = len(session.messages), _messages_char_len(session.messages)
        session.messages = compact_messages(session.messages, session.runtime, keep_recent=6)
        after_n, after_c = len(session.messages), _messages_char_len(session.messages)
        session.usage_totals["compactions"] += 1
        session._save_state()
        msg = f"Compacted context: {before_n} -> {after_n} messages ({before_c:,} -> {after_c:,} chars). Pinned skills preserved: {list(session.runtime.skills.pinned.keys())}."
        return True, session._slash(msg)

    if cmd == "new":
        session.messages = []
        session.runtime.modified_files = []
        session._refresh_system_message()
        session._save_state()
        msg = f"Started fresh conversation thread (mode={session.runtime.execution_mode}/{session.runtime.agent_mode}, perm={session.runtime.permission_policy})."
        return True, session._slash(msg)

    if cmd == "learn":
        msg = run_learn(session, rest)
        return True, session._slash(msg)

    if cmd in ("stop", "cancel", "abort"):
        was_running = session.request_stop()
        msg = "Stop signal sent." if was_running else "No active run to stop."
        return True, session._slash(msg, "stopped" if was_running else "completed")

    if cmd == "teamwork":
        return True, session.run_teamwork(rest)

    # Dynamic /<skillname> lookup
    session.runtime.skills.refresh()
    avail = session.runtime.skills.index
    if cmd in avail:
        loaded = session.runtime.skills.load(cmd)
        session._refresh_system_message()
        session._save_state()
        msg = f"Loaded & pinned skill `/{cmd}` ({len(loaded)} chars)."
        session.emit("slash", msg)
        if rest:
            # Allow `/grounded-coding fix bug in app.py` in one shot!
            return True, session._send(rest)
        return True, {"status": "completed", "summary": msg}

    msg = f"Unknown command `/{cmd}`. Try `/help`, `/plan`, `/edit`, `/compact`, `/new`, `/learn`, `/permissions`, `/teamwork`, or a skill: {', '.join('/' + k for k in sorted(avail)) or '(none)'}."
    return True, session._slash(msg)
