"""
Minik-Ajan v3 Interactive CLI (orchestrator.py)
-----------------------------------------------
Ultra-lean monolithic CLI front-end cleanly decoupled from wrapper.py & server.py:
  - Default Docker container mode (--mode docker) mounting only --workspace at /workspace
  - Secondary Folder-contained mode (--mode folder) with zero Docker dependency
  - Interactive multi-turn REPL supporting all /commands:
      /plan, /edit, /docker, /folder, /compact, /new, /learn, /<skill>, /permissions, /teamwork, /status, /help
  - Background permission prompt watcher for PERMISSION_REQUEST.json when in ask/strict mode
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from pathlib import Path

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from wrapper import AgentSession  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Minik-Ajan v3 — Lean Autonomous CLI (Default: Docker Mode)")
    parser.add_argument("--workspace", default="", help="Target folder/Git repo (defaults to isolated AGENT_RUNS/<id>).")
    parser.add_argument("--mode", choices=["docker", "folder"], default=os.getenv("AGENT_EXEC_MODE", "docker"), help="Execution mode (default: docker).")
    parser.add_argument("--agent-mode", choices=["edit", "plan"], default="edit", help="Start in edit or read-only plan mode.")
    parser.add_argument("--permission", choices=["auto", "ask", "strict"], default=os.getenv("AGENT_PERMISSION_POLICY", "auto"))
    parser.add_argument("--provider", default="", help="LLM provider: deepseek, deepinfra, or openrouter.")
    parser.add_argument("--model", default="", help="Model slug override.")
    parser.add_argument("--task", default="", help="Optional initial task/prompt.")
    parser.add_argument("--once", action="store_true", help="Exit after executing --task.")
    parser.add_argument("--max-steps", type=int, default=int(os.getenv("MAX_STEPS", "25")))
    parser.add_argument("--session-id", default="", help="Resume an existing session ID under SESSIONS/.")
    args = parser.parse_args()

    # Interactive CLI uses direct TTY permission prompts when ask/strict is enabled
    os.environ["INTERACTIVE_TTY"] = "1"
    session_id = args.session_id or f"chat_{uuid.uuid4().hex[:8]}"
    session_dir = (_HERE / "SESSIONS" / session_id).resolve()

    if args.workspace:
        work_dir = Path(args.workspace).expanduser().resolve()
    else:
        work_dir = (_HERE / "AGENT_RUNS" / session_id).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)

    sess = AgentSession(
        workspace_dir=work_dir,
        session_dir=session_dir,
        session_id=session_id,
        execution_mode=args.mode,
        agent_mode=args.agent_mode,
        permission_policy=args.permission,
        provider=args.provider,
        model=args.model,
        max_steps=args.max_steps,
    )

    print(
        f"\n🚀 Minik-Ajan v3 | session={sess.session_id} | mode={sess.runtime.execution_mode.upper()} "
        f"| agent={sess.runtime.agent_mode.upper()} | perm={sess.runtime.permission_policy} "
        f"| model={sess.cfg['provider']}/{sess.cfg['model']}\n"
        f"📁 workspace={sess.workspace_dir}\n"
        f"💡 Type `/help` for slash commands (`/plan`, `/edit`, `/docker`, `/folder`, `/compact`, `/new`, `/learn`, `/permissions`, `/teamwork`, `/<skill>`), or `exit`.\n",
        flush=True,
    )

    try:
        if args.task:
            sess.send(args.task)
            if args.once:
                return

        while True:
            badge = f"[{sess.runtime.execution_mode}:{sess.runtime.agent_mode}:{sess.runtime.permission_policy}]"
            try:
                line = input(f"\n{badge} > ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\nBye.")
                break
            if not line:
                continue
            if line.lower() in ("exit", "quit", "/exit", "/quit"):
                break
            sess.send(line)
    finally:
        sess.close()


if __name__ == "__main__":
    main()
