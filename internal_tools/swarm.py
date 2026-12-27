"""Swarm for Minik-Ajan."""

from __future__ import annotations

import concurrent.futures
import os
import time
import uuid
from typing import Any, TYPE_CHECKING

from simple_robust_tools import BudgetExceededError, RunCancelledError
from .turn import _ToolCall, _Turn


if TYPE_CHECKING:
    from wrapper import AgentSession


def spawn_subagent(
    session: AgentSession,
    role: str,
    task: str,
    access: str = "read_only",
    max_steps: int = 12,
    budget_s: int | None = None,
    model: str = "",
) -> str:
    """Run an isolated team member inheriting parent's workspace, container, and permission policy (never escalating)."""
    # Security invariant: team member can NEVER escalate to edit if parent is in /plan mode!
    eff_mode = "edit" if (access == "edit" and session.runtime.agent_mode == "edit") else "plan"
    session.runtime.control.check()
    if session.runtime.execution_mode == "docker":
        ok, info = session.runtime.ensure_docker_container()
        if not ok:
            return info
    # Only the user can opt a session into a second provider or subscription.
    main = f"{session.cfg['provider']} {session.cfg['model']}"
    selected = session.worker_model or main
    if model:
        if model in ("main", main, session.cfg["model"]):
            selected = main
        elif model not in ("worker", selected, selected.split(" ", 1)[1]):
            return "ERROR: Choose the main or configured worker model."
    provider, model_id = selected.split(" ", 1)
    worker = {"worker_id": uuid.uuid4().hex, "role": role, "model": selected}
    session.emit(
        "team",
        f"Spawning team member [{role}] (access={eff_mode}, perm={session.runtime.permission_policy}, budget={budget_s or 'auto'}s): {task[:140]}",
        {**worker, "access": eff_mode, "permission_policy": session.runtime.permission_policy},
    )
    sub = type(session)(
        workspace_dir=session.workspace_dir,
        session_dir=None,  # isolated ephemeral context
        session_id=f"{session.session_id}_{role.lower()[:8]}_{worker['worker_id'][:4]}",
        execution_mode=session.runtime.execution_mode,
        agent_mode=eff_mode,
        permission_policy=session.runtime.permission_policy,
        access_scope=session.runtime.access_scope,
        permissions=session.runtime.control.permissions,
        provider=provider,
        model=model_id,
        max_steps=min(max(3, int(max_steps)), 20),
        allow_subagents=False,
        allow_folder_fallback=False,
        container_name=session.runtime.container_name,  # share live Docker container safely!
        user_id=session.user_id,
        memory_file=session.memory_file,
        context_limit_tokens=session.context_limit_tokens,
        double_check=False,
        meta_cog_enabled=False,  # parent runs Jev meta-cognition over returned worker briefs
        fact_check_enabled=session.fact_check_enabled,  # inherits Tier-1 0ms URL grounding guard
        urgency_enabled=session.urgency_enabled,
        budget_enabled=session.budget_enabled,
        budget_override_s=budget_s,
        swarm_mode="off",  # leaf workers never recursively spawn sub-agents
        turn_control_enabled=session.turn_control_enabled,
        gpu_monitoring=session.gpu_monitoring,
    )
    # Share parent's permission_dir so interactive approve/deny prompts route to the active user UI/CLI!
    sub._parent_deadline = session.runtime.control.deadline
    sub.language = session.language
    sub.runtime.permission_dir = session.runtime.permission_dir
    sub.runtime._container_owner = session.runtime
    sub.runtime.skills.pinned = dict(session.runtime.skills.pinned)
    sub._parent_emit = lambda t, txt, m: session.emit(t, f"[{role}] {txt}", {**m, **worker})
    with session._state_lock:
        session._active_subs.add(sub)
    try:
        session.runtime.control.check()
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        res = sub._send(f"[ROLE: {role} | ACCESS: {eff_mode} | CURRENT_TIME: {now_str}]\n{task}")
    finally:
        sub.close()
        with session._state_lock:
            session._active_subs.discard(sub)
    # Fold telemetry & modified files back into parent (thread-safe for parallel fan-out)
    with session._state_lock:
        for k in ("prompt_tokens", "completion_tokens", "total_tokens", "llm_calls", "tool_calls", "failed_tool_calls"):
            session.usage_totals[k] += sub.usage_totals.get(k, 0)
        session.usage_totals["estimated_cost_usd"] = round(
            session.usage_totals["estimated_cost_usd"] + sub.usage_totals.get("estimated_cost_usd", 0.0), 6
        )
        for mf in sub.runtime.modified_files:
            if mf not in session.runtime.modified_files:
                session.runtime.modified_files.append(mf)
    full_team = f"Team member [{role}] finished ({res['status']}, cost=${sub.usage_totals['estimated_cost_usd']:.5f}): {res['summary']}"
    session.emit(
        "team",
        full_team[:320],
        {
            **worker,
            "status": res["status"],
            "full_text": full_team,
            "trimmed": len(full_team) > 320,
            "total_chars": len(full_team),
        },
    )
    return f"[{role} | status={res['status']}]\n{res['summary']}"


def run_teamwork(session: AgentSession, goal: str) -> dict[str, Any]:
    """Coordinated 3-member team workflow with explicit role permissions (Researcher -> Builder -> Reviewer)."""
    if not goal.strip():
        msg = "Usage: /teamwork <goal>"
        session.emit("slash", msg)
        return {"status": "completed", "summary": msg}
    session.emit("user", f"/teamwork {goal}")
    session.status = "running"
    session._save_state()
    try:
        r_notes = session.spawn_subagent(
            "Researcher",
            f"Inspect the workspace read-only to map exact files, symbols, and constraints for this goal:\n{goal}",
            access="read_only",
            max_steps=10,
        )
        if session._stop_event.is_set():
            raise RunCancelledError("Stopped by user.")
        builder_access = "edit" if session.runtime.agent_mode == "edit" else "read_only"
        b_notes = session.spawn_subagent(
            "Builder",
            f"Goal:\n{goal}\n\nResearcher findings:\n{r_notes}\n\n"
            + ("Implement minimal surgical edits and verify mechanically." if builder_access == "edit" else "Parent is in /plan mode: produce an exact file-by-file change plan without editing."),
            access=builder_access,
            max_steps=16,
        )
        if session._stop_event.is_set():
            raise RunCancelledError("Stopped by user.")
        v_notes = session.spawn_subagent(
            "Reviewer",
            f"Review git_diff and verify whether the goal is satisfied cleanly without regressions.\nGoal: {goal}\nBuilder summary:\n{b_notes}",
            access="read_only",
            max_steps=8,
        )
        session.runtime.control.check()
        combined = f"### Teamwork Report ({session.runtime.agent_mode.upper()} | perm={session.runtime.permission_policy})\n\n**Researcher:**\n{r_notes}\n\n**Builder:**\n{b_notes}\n\n**Reviewer:**\n{v_notes}"
        session.messages.append({"role": "user", "content": f"/teamwork {goal}"})
        session.messages.append({"role": "assistant", "content": combined})
        session.emit("assistant", combined)
        return {"status": "completed", "summary": combined}
    except RunCancelledError:
        msg = "Stopped `/teamwork` by user request."
        session.emit("system", msg, {"status": "stopped"})
        return {"status": "stopped", "summary": msg}
    finally:
        session.status = "idle"
        session._save_state()

def _reader(call: _ToolCall) -> bool:
    return (call.name == "invoke_subagent" and call.valid_object
            and str(call.args.get("access", "read_only")).lower() == "read_only")


def worker_result(session: AgentSession, turn: _Turn, calls: list[_ToolCall], index: int,
                  results: dict[str, tuple[str, float]]) -> tuple[str, float]:
    """Only adjacent readers can run ahead. A write or finish ends the parallel group."""
    if not turn.ran_subagents:
        session._upgrade_swarm_budget(turn)
        turn.ran_subagents = True
    call = calls[index]
    if call.id in results:
        return results.pop(call.id)
    readers = []
    for candidate in calls[index:]:
        if not _reader(candidate):
            break
        readers.append(candidate)
    if len(readers) > 1:
        results.update(parallel_workers(session, readers))
        return results.pop(call.id)
    return run_worker(session, call.args)


def run_worker(session: AgentSession, args: dict[str, Any], *, parallel: bool = False) -> tuple[str, float]:
    started = time.perf_counter()
    if parallel and session.gpu_monitoring:
        from .resources import _RESOURCE_GOV

        _, _, critical = _RESOURCE_GOV.recommend_parallel_workers(session.cfg["url"], 1, session.runtime.control)
        if critical:
            session.runtime.control.wait(1.0)
    remaining = session._remaining_s()
    fraction = 0.65 if parallel else 0.70
    budget = max(12, min(int(remaining * fraction), 45)) if remaining is not None else None
    try:
        result = session.spawn_subagent(
            role=str(args.get("role", "Specialist")),
            task=str(args.get("task", "")),
            access=str(args.get("access", "read_only")),
            max_steps=int(args.get("max_steps", 8 if parallel else 12)),
            budget_s=budget,
            model=str(args.get("model") or ""),
        )
    except (BudgetExceededError, RunCancelledError):
        raise
    except Exception as exc:
        result = f"ERROR: Subagent failed: {exc}"
    return result, (time.perf_counter() - started) * 1000.0


def parallel_workers(session: AgentSession, calls: list[_ToolCall]) -> dict[str, tuple[str, float]]:
    if session.gpu_monitoring:
        from .resources import _RESOURCE_GOV

        workers, note, critical = _RESOURCE_GOV.recommend_parallel_workers(
            session.cfg["url"], len(calls), session.runtime.control
        )
    else:
        workers = min(len(calls), max(1, min(12, int(os.getenv("MINIK_MAX_PARALLEL_WORKERS", "6")))))
        note, critical = "GPU monitoring off", False
    session.emit(
        "team", f"Parallel fan-out: {len(calls)} sub-agents via max_workers={workers} ({note}).",
        {"parallel": workers, "vram_critical": critical},
    )
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {call.id: pool.submit(run_worker, session, call.args, parallel=True) for call in calls}
        return {key: future.result() for key, future in pending.items()}
