# SPDX-License-Identifier: MIT
# Copyright (c) 2026 TeaCult / Minik-Ajan Contributors — see LICENSE

"""
Minik-Ajan v3 Harbor Adapter (Terminal-Bench 2.0)
-------------------------------------------------
Host-side BaseAgent driver for Harbor (`harbor run -a minik_harbor_agent:MinikAjanHarborAgent`).
Design highlights:
  - DeepInfra/OpenRouter API keys stay on the host (~/.netrc), NEVER copied into task containers.
  - Uses Minik-Ajan v3's `call_llm` (requests.Session(trust_env=False)) + `redact_secrets`.
  - Runs base64-safe container file tools + shell execution via `environment.exec(...)`.
  - Enforces hard per-task `max_steps` and `max_cost_usd` circuit breakers to prevent runaway spend.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shlex
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext

# Import Minik-Ajan v3 core modules directly from the workspace repo
_MINIK_REPO = Path(os.getenv("MINIK_AJAN_DIR", str(Path(__file__).resolve().parent.parent))).resolve()
if str(_MINIK_REPO) not in sys.path:
    sys.path.insert(0, str(_MINIK_REPO))

from simple_robust_tools import redact_secrets, resolve_llm_provider  # noqa: E402
from wrapper import (  # noqa: E402
    _extract_fallback_tool_calls,
    _messages_char_len,
    _parse_tool_args,
    call_llm,
)

CONTAINER_SYSTEM_PROMPT = """You are Minik-Ajan v3, a disciplined autonomous terminal engineering agent operating inside a Linux container.

Operating rules:
1. Inspect the environment first (`run_shell_command`, `find_files`, `grep_search`, `read_range`) before modifying anything.
2. Prefer minimal, exact edits (`edit_file`) or safe file writes (`write_file`) over fragile shell escaping.
3. Always verify your solution mechanically inside the container (run tests, check output files, check exit codes/services) before calling `finish(status="completed")`.
4. Never guess or fabricate results. If a command fails, inspect the error, fix the root cause, and re-verify.
5. Keep steps lean and decisive. Avoid redundant commands or dumping huge binary/log files into output.
"""

CONTAINER_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_shell_command",
            "description": "Execute a bash command inside the container and return exit_code, stdout, and stderr.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to run via bash -lc."},
                    "cwd": {"type": "string", "description": "Optional working directory inside container."},
                    "timeout_sec": {"type": "integer", "description": "Timeout in seconds (default 90, max 300)."},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_range",
            "description": "Read a numbered line interval [start_line..end_line] from a file inside the container.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer", "default": 1},
                    "end_line": {"type": "integer", "default": 150},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_search",
            "description": "Search for a regex/text pattern recursively under a directory inside the container.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {"type": "string", "default": "."},
                    "context_lines": {"type": "integer", "default": 1},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_files",
            "description": "Find files matching a glob pattern inside the container.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "default": "*"},
                    "path": {"type": "string", "default": "."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a UTF-8 file inside the container safely without shell escaping issues.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact unique substring `old_text` with `new_text` in a container file and return a unified diff.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Conclude the task once all requirements are mechanically verified inside the container.",
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {"type": "string", "enum": ["completed", "failed", "blocked"]},
                    "summary": {"type": "string"},
                },
                "required": ["status", "summary"],
            },
        },
    },
]


def _compact_container_messages(messages: list[dict[str, Any]], keep_recent: int = 10) -> list[dict[str, Any]]:
    if len(messages) <= keep_recent + 3:
        return messages
    cut = max(2, len(messages) - keep_recent)
    while cut < len(messages) and messages[cut].get("role") == "tool":
        cut += 1
    if cut >= len(messages) - 1:
        return messages
    notes: list[str] = []
    for m in messages[2:cut]:
        role = m.get("role", "")
        if role == "assistant" and m.get("tool_calls"):
            names = [tc.get("function", {}).get("name", "?") for tc in m["tool_calls"]]
            notes.append(f"- called: {', '.join(names)}")
        elif role == "tool":
            first = str(m.get("content", "")).splitlines()[:2]
            notes.append(f"  -> {m.get('name', '?')}: {' '.join(first)[:130]}")
    summary_msg = {"role": "system", "content": "[COMPACTED EARLIER STEPS]\n" + "\n".join(notes[-30:])}
    return [messages[0], messages[1], summary_msg] + messages[cut:]


class MinikAjanHarborAgent(BaseAgent):
    """Harbor adapter driving Minik-Ajan v3 against Terminal-Bench containers."""

    def __init__(
        self,
        logs_dir: Path,
        model_name: str | None = None,
        max_steps: int = 60,
        max_cost_usd: float = 0.25,
        workmem_chars: int = 120_000,
        max_tool_chars: int = 14_000,
        provider: str = "deepinfra",
        **kwargs: Any,
    ):
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        self.max_steps = int(max_steps)
        self.max_cost_usd = float(max_cost_usd)
        self.workmem_chars = int(workmem_chars)
        self.max_tool_chars = int(max_tool_chars)
        self.provider = str(provider)

    @staticmethod
    def name() -> str:
        return "minik-ajan-v3"

    def version(self) -> str | None:
        return "3.0.0"

    async def setup(self, environment: BaseEnvironment) -> None:
        # Host-side execution: nothing to install inside the container!
        return None

    async def _exec_tool(self, env: BaseEnvironment, name: str, args: dict[str, Any]) -> str:
        if name == "run_shell_command":
            cmd = str(args.get("command", "")).strip()
            if not cmd:
                return "ERROR: Empty command."
            cwd = args.get("cwd") or None
            timeout = min(max(int(args.get("timeout_sec") or 90), 5), 300)
            res = await env.exec(command=cmd, cwd=cwd, timeout_sec=timeout)
            out = (res.stdout or "") + (("\n[STDERR]\n" + res.stderr) if res.stderr else "")
            return f"exit_code={res.return_code}\n{out.strip() or '(no output)'}"

        if name == "read_range":
            path = str(args.get("path", ""))
            s = max(1, int(args.get("start_line") or 1))
            e = max(s, int(args.get("end_line") or (s + 149)))
            cmd = (
                f"if [ ! -f {shlex.quote(path)} ]; then echo 'ERROR: File not found'; exit 1; fi; "
                f"total=$(wc -l < {shlex.quote(path)}); "
                f"printf 'FILE: %s (lines {s}-{e} of %s)\\n' {shlex.quote(path)} \"$total\"; "
                f"nl -ba {shlex.quote(path)} | sed -n '{s},{e}p'"
            )
            res = await env.exec(command=cmd, timeout_sec=30)
            return (res.stdout or res.stderr or "ERROR: empty read").strip()

        if name == "grep_search":
            pat = str(args.get("pattern", ""))
            path = str(args.get("path") or ".")
            ctx = min(max(int(args.get("context_lines") or 1), 0), 5)
            cmd = (
                f"grep -rnI -E -C {ctx} --exclude-dir=.git --exclude-dir=node_modules --exclude-dir=__pycache__ "
                f"-- {shlex.quote(pat)} {shlex.quote(path)} | head -n 120"
            )
            res = await env.exec(command=cmd, timeout_sec=30)
            return (res.stdout or "(no matches)").strip()

        if name == "find_files":
            pat = str(args.get("pattern") or "*")
            path = str(args.get("path") or ".")
            cmd = (
                f"find {shlex.quote(path)} -maxdepth 5 "
                f"-not -path '*/.git/*' -not -path '*/node_modules/*' -not -path '*/__pycache__/*' "
                f"-name {shlex.quote(pat)} | head -n 150"
            )
            res = await env.exec(command=cmd, timeout_sec=30)
            return (res.stdout or "(no files found)").strip()

        if name == "write_file":
            path = str(args.get("path", "")).strip()
            if not path or "content" not in args:
                return "ERROR: write_file requires both 'path' and 'content' (tool call may have been truncated; write smaller files or use shell heredoc)."
            content = str(args["content"])
            b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
            cmd = (
                f"mkdir -p \"$(dirname {shlex.quote(path)})\" && "
                f"printf '%s' {shlex.quote(b64)} | base64 -d > {shlex.quote(path)} && "
                f"printf 'WROTE %s ({len(content)} bytes)\\n' {shlex.quote(path)}"
            )
            res = await env.exec(command=cmd, timeout_sec=30)
            return (res.stdout or res.stderr or "ERROR: write failed").strip()

        if name == "edit_file":
            import difflib as _difflib
            path = str(args.get("path", "")).strip()
            if not path or "old_text" not in args or "new_text" not in args:
                return "ERROR: edit_file requires 'path', 'old_text', and 'new_text'."
            old_t, new_t = str(args["old_text"]), str(args["new_text"])
            r_read = await env.exec(
                command=f"if [ ! -f {shlex.quote(path)} ]; then echo '__NOFILE__'; exit 1; fi; base64 -w 0 {shlex.quote(path)}",
                timeout_sec=30,
            )
            if r_read.return_code != 0 or "__NOFILE__" in (r_read.stdout or ""):
                return f"ERROR: Cannot read '{path}' for editing."
            try:
                orig = base64.b64decode((r_read.stdout or "").strip()).decode("utf-8", errors="replace")
            except Exception as exc:
                return f"ERROR: Failed decoding '{path}': {exc}"
            count = orig.count(old_t)
            if count != 1:
                return f"ERROR: old_text matched {count} times in {path} (must match exactly 1; include more surrounding context)."
            updated = orig.replace(old_t, new_t, 1)
            b64_out = base64.b64encode(updated.encode("utf-8")).decode("ascii")
            r_write = await env.exec(
                command=f"printf '%s' {shlex.quote(b64_out)} | base64 -d > {shlex.quote(path)}",
                timeout_sec=30,
            )
            if r_write.return_code != 0:
                return f"ERROR: Failed writing edited '{path}': {(r_write.stderr or '').strip()}"
            diff = "".join(_difflib.unified_diff(orig.splitlines(True), updated.splitlines(True), fromfile=path, tofile=path, n=2))
            return "EDITED OK\n" + diff[:4000]

        return f"ERROR: Unknown tool '{name}'."

    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        t0 = time.perf_counter()
        trial_tag = self.logs_dir.parent.name if self.logs_dir else "trial"
        global_log = Path(os.getenv("MINIK_LIVE_LOG", str(self.logs_dir.parent.parent / "live_minik.log")))
        trial_log = self.logs_dir / "live_steps.log"
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        global_log.parent.mkdir(parents=True, exist_ok=True)

        def _stream(msg_line: str) -> None:
            ts = time.strftime("%H:%M:%S")
            line = f"[{ts}] [{trial_tag}] {msg_line}\n"
            for lp in (trial_log, global_log):
                try:
                    with open(lp, "a", encoding="utf-8") as lf:
                        lf.write(line)
                except Exception:
                    pass

        _stream(f"START model={self.model_name} max_steps={self.max_steps} cap=${self.max_cost_usd:.2f}")
        # Normalize Harbor's provider/model format if prefixed with deepinfra/
        raw_model = (self.model_name or "deepseek-ai/DeepSeek-V4.1-Flash").strip()
        if raw_model.startswith("deepinfra/"):
            raw_model = raw_model[len("deepinfra/"):]
        cfg = resolve_llm_provider(provider_override=self.provider, model_override=raw_model)

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": CONTAINER_SYSTEM_PROMPT},
            {"role": "user", "content": instruction},
        ]

        prompt_tok = comp_tok = cache_tok = 0
        cost_usd = 0.0
        tool_calls_n = failed_tools_n = redactions_n = compactions_n = 0
        trace: list[dict[str, Any]] = []
        recent_sigs: list[str] = []
        final_status = "max_steps_reached"
        final_summary = ""

        for step in range(1, self.max_steps + 1):
            if cost_usd >= self.max_cost_usd:
                final_status = "cost_cap_reached"
                final_summary = f"Stopped at per-task cost cap ${self.max_cost_usd:.4f} (spent ${cost_usd:.4f})."
                break

            if _messages_char_len(messages) > self.workmem_chars:
                before = len(messages)
                messages = _compact_container_messages(messages)
                if len(messages) < before:
                    compactions_n += 1

            if step == self.max_steps - 1:
                messages.append(
                    {"role": "user", "content": "SYSTEM: Final step remaining. Verify your state and call `finish` now."}
                )

            try:
                resp, llm_ms = await asyncio.to_thread(call_llm, messages, CONTAINER_TOOLS, cfg, 16384, 180, 0.2)
            except Exception as exc:
                final_status = "llm_error"
                final_summary = str(exc)
                break

            u = resp.get("usage") or {}
            prompt_tok += int(u.get("prompt_tokens") or 0)
            comp_tok += int(u.get("completion_tokens") or 0)
            pdet = u.get("prompt_tokens_details") or {}
            cache_tok += int(pdet.get("cached_tokens") or 0)
            if u.get("estimated_cost") is not None:
                cost_usd += float(u["estimated_cost"])
            elif u.get("cost") is not None:
                cost_usd += float(u["cost"])

            choices = resp.get("choices") or []
            if not choices:
                final_status = "llm_error"
                final_summary = "Empty choices"
                break

            finish_reason = choices[0].get("finish_reason") or ""
            msg = choices[0].get("message") or {}
            _stream(f"Step {step:02d} LLM {llm_ms/1000:.1f}s fin={finish_reason} | in={prompt_tok} out={comp_tok} | cost=${cost_usd:.5f} | calls={len(msg.get('tool_calls') or [])}")
            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls") or []
            if not tool_calls and content:
                tool_calls = _extract_fallback_tool_calls(content)

            amsg: dict[str, Any] = {"role": "assistant", "content": content}
            if tool_calls:
                amsg["tool_calls"] = tool_calls
            messages.append(amsg)

            if not tool_calls:
                if finish_reason == "length":
                    messages.append(
                        {"role": "user", "content": "SYSTEM: Your previous output hit the token limit and was truncated. Keep reasoning concise and emit your next tool call."}
                    )
                else:
                    messages.append(
                        {"role": "user", "content": "SYSTEM: Call a container tool to continue or call `finish` to conclude."}
                    )
                continue

            done = False
            for tc in tool_calls:
                fn_obj = tc.get("function") or {}
                tname = str(fn_obj.get("name", "")).strip()
                call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
                args = _parse_tool_args(fn_obj.get("arguments", "{}"))

                if tname == "finish":
                    final_status = str(args.get("status", "completed") if isinstance(args, dict) else "completed")
                    final_summary = str(args.get("summary", "") if isinstance(args, dict) else "")
                    messages.append(
                        {"role": "tool", "tool_call_id": call_id, "name": "finish", "content": f"Accepted finish({final_status})."}
                    )
                    done = True
                    break

                sig = hashlib.sha1(f"{tname}:{json.dumps(args, sort_keys=True, default=str)}".encode()).hexdigest()[:12]
                recent_sigs.append(sig)
                t_tool = time.perf_counter()
                if len(recent_sigs) >= 3 and recent_sigs[-1] == recent_sigs[-2] == recent_sigs[-3]:
                    out = f"ERROR: Repeated identical call '{tname}' 3 times. Try a different approach."
                elif not isinstance(args, dict) or "_raw_parse_error" in args:
                    out = f"ERROR: Malformed tool arguments for '{tname}'."
                else:
                    try:
                        out = await self._exec_tool(environment, tname, args)
                    except Exception as exc:
                        out = f"ERROR: {type(exc).__name__}: {exc}"

                out, rh = redact_secrets(out)
                redactions_n += rh
                tool_ms = round((time.perf_counter() - t_tool) * 1000.0, 1)
                tool_calls_n += 1
                is_err = out.startswith("ERROR:")
                if is_err:
                    failed_tools_n += 1

                if len(out) > self.max_tool_chars:
                    out = out[: self.max_tool_chars] + f"\n... [TRUNCATED {len(out) - self.max_tool_chars} chars]"

                _stream(f"Step {step:02d} TOOL {tname}({json.dumps(args, ensure_ascii=False, default=str)[:95]}) -> {len(out)}c in {tool_ms:.0f}ms" + (" [ERR]" if is_err else ""))
                trace.append(
                    {
                        "step": step,
                        "tool": tname,
                        "args_preview": json.dumps(args, ensure_ascii=False, default=str)[:160],
                        "elapsed_ms": tool_ms,
                        "error": is_err,
                        "out_chars": len(out),
                    }
                )
                messages.append({"role": "tool", "tool_call_id": call_id, "name": tname, "content": out})

            if done:
                break

        wall_s = round(time.perf_counter() - t0, 2)
        context.n_input_tokens = prompt_tok
        context.n_cache_tokens = cache_tok
        context.n_output_tokens = comp_tok
        context.cost_usd = round(cost_usd, 6)
        context.metadata = {
            "provider": cfg["provider"],
            "model": cfg["model"],
            "status": final_status,
            "summary": final_summary[:500],
            "wall_time_s": wall_s,
            "tool_calls": tool_calls_n,
            "failed_tool_calls": failed_tools_n,
            "redactions": redactions_n,
            "compactions": compactions_n,
        }

        self.logs_dir.mkdir(parents=True, exist_ok=True)
        _stream(f"DONE status={final_status} wall={wall_s}s tools={tool_calls_n} (err={failed_tools_n}) cost=${cost_usd:.5f} | {final_summary[:140]}")
        (self.logs_dir / "minik_trajectory.json").write_text(
            json.dumps({"metadata": context.metadata, "trace": trace}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
