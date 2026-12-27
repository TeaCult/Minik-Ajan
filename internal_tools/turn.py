"""Tool-call parsing, context management, and guards shared by all turns."""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from simple_robust_tools import MUTATING_TOOLS, ToolRuntime, read_regular_file


_NONZERO_RC_RE = re.compile(r"Return Code:\s*(?!0(?:\s|$))-?\d+")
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


def is_tool_failure(out_str: str) -> bool:
    """Hard Python classifier for explicit errors, soft web/exec failures, and non-zero return codes."""
    s = (out_str or "").strip()
    if not s:
        return True
    if s.startswith(("ERROR:", "BLOCKED", "PERMISSION_DENIED", "Execution failed:", "HTTP request failed:", "Fetch failed for ", "Search failed:", "SECURITY_BLOCK:")):
        return True
    if s == "No results found" or s.startswith("No results found\n"):
        return True
    if _NONZERO_RC_RE.search(s):
        return True
    return False


# Tool-specific narration is data so adding a tool does not grow the turn loop.
_INTENTS = {
    "web_search": ("Searching the web", "gather live information"),
    "web_fetch_txt": ("Fetching web page", "read source details"),
    "invoke_subagent": ("Delegating to sub-agent", "run specialist analysis"),
    "timestamp": ("Checking current timestamp", "anchor time-sensitive lookup"),
    "finish": ("Finalizing task output", "deliver the verified summary"),
    "edit": ("Updating", "apply the requested changes"),
    "write": ("Updating", "apply the requested changes"),
}
for _name in ("read_range", "file_outline", "grep_search", "find_files", "git_diff"):
    _INTENTS[_name] = ("Inspecting", "understand current workspace state")
for _name in ("run_python_script", "run_shell_command", "run_shell_script"):
    _INTENTS[_name] = ("Running", "execute and verify behavior")


def _tool_intent(call: dict) -> tuple[str, str]:
    function = call.get("function") or {}
    name = str(function.get("name") or "").strip()
    if name not in _INTENTS:
        return f"Calling {name or 'tool'}", "advance the current step"
    args = _parse_tool_args(function.get("arguments", "{}"))
    if not isinstance(args, dict):
        args = {}
    action, reason = _INTENTS[name]
    if name == "web_search" and args.get("query"):
        return f"Searching web for '{str(args['query'])[:50]}'", reason
    if name == "web_fetch_txt" and args.get("url"):
        return f"Fetching {str(args['url'])[:60]}", reason
    if name == "invoke_subagent":
        return f"{action} {args.get('role', 'specialist')}", reason
    if action in ("Inspecting", "Updating", "Running"):
        target = next((args[k] for k in ("path", "pattern", "query", "cmd") if args.get(k)), name)
        return f"{action} {str(target)[:50]}", reason
    return action, reason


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

    intents = [_tool_intent(call) for call in tool_calls[:3]]
    actions = [action for action, _ in intents]
    reasons = [reason for _, reason in intents]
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
        self.step_batches: list[tuple[str, ...]] = []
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

    def record_result(self, name: str, sig: str, output: str, blocked: bool) -> bool:
        failed = blocked or is_tool_failure(output)
        transient = "timed out" in output.lower() or "timeout" in output.lower()
        self.recent_sigs.append(sig)
        if failed:
            self.failed_sigs[sig] += 1
            if transient and not blocked:
                self.transient_sigs[sig] += 1
            self.consecutive_failed_calls += 1
        else:
            self.consecutive_failed_calls = 0
            if name in MUTATING_TOOLS:
                self.workspace_epoch += 1
        return failed

    def check_step_abort(self, step_sigs: list[str], step_names: list[str]) -> str | None:
        """Return a hard-abort reason if the agent is trapped in a multi-tool cycle or failure streak."""
        if not step_sigs:
            return None
        batch = tuple(step_sigs)
        self.step_batches.append(batch)
        names_preview = ", ".join(step_names[:4]) + ("..." if len(step_names) > 4 else "")

        # Period-k batch repeat: 2 consecutive identical batches (unchanged workspace epoch) or 3 in last 6 steps.
        if len(self.step_batches) >= 2 and self.step_batches[-1] == self.step_batches[-2]:
            return f"Repeating identical tool batch detected ({names_preview} repeated 2 steps in a row with no workspace change)."

        recent_batches = self.step_batches[-6:]
        if recent_batches.count(batch) >= 3:
            return f"Repeating multi-tool cycle detected ({names_preview} repeated 3 times in 6 steps)."

        if self.total_loop_blocks >= 4:
            return f"Agent ignored {self.total_loop_blocks} LOOP_BLOCKED guards ({names_preview})."

        if self.consecutive_failed_calls >= 6:
            return f"{self.consecutive_failed_calls} consecutive failed/empty tool calls with zero progress ({names_preview})."

        return None


def response_parts(message: dict) -> tuple[str, list[dict[str, Any]]]:
    """Keep native assistant text separate from JSON used as a fallback tool call."""
    content = (message.get("content") or "").strip()
    calls = message.get("tool_calls")
    if calls:
        return content, calls
    calls = _extract_fallback_tool_calls(content)
    return ("" if calls else content), calls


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


@dataclass
class _Turn:
    user_text: str
    max_tool_chars: int
    started: float
    budget: float | None
    can_spawn: bool
    pinned_count: int = 0
    known_urls: set[str] | None = None
    urgency_stage: int = 0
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

    @property
    def malformed(self) -> bool:
        return isinstance(self.args, dict) and "_raw_parse_error" in self.args

    @property
    def valid_object(self) -> bool:
        return isinstance(self.args, dict) and not self.malformed

    def result(self, output: str) -> dict:
        return {"role": "tool", "tool_call_id": self.id, "name": self.name, "content": output}


def parse_tool_calls(raw_calls: list[dict]) -> list[_ToolCall]:
    """Normalize provider tool IDs and arguments before appending to history."""
    calls: list[_ToolCall] = []
    ids: set[str] = set()
    for raw in raw_calls:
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
    return calls
