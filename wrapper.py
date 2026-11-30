"""
Minik-Ajan v3 Core Loop (wrapper.py)
------------------------------------
Monolithic, lean agent engine combining:
  - Native OpenAI-compatible function calling (DeepInfra & OpenRouter via requests.Session(trust_env=False))
  - In-process ToolRuntime execution (read-before-edit SHA-256 locks, outbound secret redaction, SkillRegistry)
  - Pinned SKILL.md playbooks that survive context compaction
  - Mechanical verification gate (py_compile on modified Python files + honest failed/blocked exits)
  - Exact provider token + USD cost telemetry (run_metrics.json)

Why Session(trust_env=False):
  Python `requests` auto-reads ~/.netrc and silently overrides `Authorization: Bearer ...` with Basic Auth
  for matching hosts (causing HTTP 401). Disabling trust_env keeps ~/.netrc strictly for our explicit Bearer lookup.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import requests

# Ensure sibling imports work whether invoked from repo root or AGENT_RUNS/<id>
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
            "End the current task and return a concise factual report. "
            "Use status='completed' ONLY when all requested changes/checks are genuinely verified. "
            "Use status='failed' or 'blocked' honestly if a target does not exist or verification fails."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "enum": ["completed", "failed", "blocked"],
                    "description": "Honest outcome status of the task.",
                },
                "summary": {
                    "type": "string",
                    "description": "Concise factual summary citing exact file paths, edits, and verification results.",
                },
            },
            "required": ["status", "summary"],
        },
    },
}

ALL_TOOL_SCHEMAS: list[dict[str, Any]] = list(TOOL_SCHEMAS) + [FINISH_TOOL_SCHEMA]


# ==========================================
# LANGUAGE DETECTION & SYSTEM PROMPTS
# ==========================================
def detect_language(text: str) -> str:
    env_lang = os.getenv("AGENT_LANG", "auto").lower().strip()
    if env_lang in ("tr", "en"):
        return env_lang
    tr_chars = set("çğıöşüÇĞİÖŞÜ")
    if any(c in tr_chars for c in text):
        return "tr"
    tr_words = {
        "ve", "bir", "icin", "olarak", "dosya", "olustur", "yaz", "duzelt",
        "kontrol", "rapor", "arastir", "analiz", "kod", "hata", "nasil",
    }
    words = set(re.findall(r"[a-zA-Z]+", text.lower()))
    if len(words & tr_words) >= 2:
        return "tr"
    return "en"


SYSTEM_PROMPT_EN = """You are Minik-Ajan v3, a disciplined, grounded autonomous engineering and research agent.

Core operating principles:
1. Navigate before editing: use `find_files`, `file_outline`, `grep_search`, and `read_range` to locate exact targets without dumping whole large files.
2. Read before edit: always inspect the target file region before calling `edit`, and prefer minimal targeted diffs over rewriting entire files.
3. Follow Skills: if any skill in the Skill Index below matches the task, call `load_skill` immediately and follow its instructions strictly.
4. Verify mechanically: run real commands (`run_python_script`, `run_shell_command`, `git_diff`) to confirm behavior before calling `finish(status="completed")`.
5. Never hallucinate or fabricate success: if a requested file, function, symbol, or test cannot be satisfied or fails verification, call `finish(status="failed")` or `finish(status="blocked")` with the exact evidence.
6. Keep outputs concise, factual, and tool-driven. Never invent tool results or file contents.
"""

SYSTEM_PROMPT_TR = """Sen Minik-Ajan v3, disiplinli ve gerçeklere dayalı otonom bir mühendislik ve araştırma ajanısın.

Temel çalışma ilkelerin:
1. Düzenlemeden önce keşfet: büyük dosyaları tamamen okumak yerine `find_files`, `file_outline`, `grep_search` ve `read_range` ile tam hedefleri bul.
2. Okumadan düzenleme: `edit` çağırmadan önce ilgili bölgeyi oku; tüm dosyayı yeniden yazmak yerine küçük, nokta atışı diff'ler uygula.
3. Skill'lere uy: aşağıdaki Skill Index içinde görevle eşleşen bir skill varsa hemen `load_skill` çağır ve kurallarına kesin olarak uy.
4. Mekanik doğrulama yap: `finish(status="completed")` demeden önce gerçek komutlarla (`run_python_script`, `run_shell_command`, `git_diff`) sonucu doğrula.
5. Asla uydurma veya sahte başarı bildirme: istenen dosya, fonksiyon veya test mevcut değilse ya da doğrulama başarısız olursa exact kanıtlarla `finish(status="failed")` veya `finish(status="blocked")` çağır.
6. Kısa, kanıta dayalı ve araç odaklı çalış.
"""


# ==========================================
# LOGGING & CONTROL CHANNEL
# ==========================================
class SessionLogger:
    def __init__(self, log_file: Path | None):
        self.log_file = log_file
        if self.log_file:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)

    def log(self, level: str, message: str) -> None:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] [{level}] {message}"
        print(line, flush=True)
        if self.log_file:
            try:
                with open(self.log_file, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass


def check_incoming_message(control_dir: Path, logger: SessionLogger) -> dict[str, Any] | None:
    msg_path = control_dir / "INCOMING_MESSAGE.md"
    if not msg_path.exists():
        return None
    try:
        content = msg_path.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        return None
    if not content:
        return None
    if content == "//_SIGKILL":
        logger.log("SYSTEM", "SIGKILL signal received via INCOMING_MESSAGE.md. Exiting.")
        try:
            msg_path.unlink(missing_ok=True)
        except Exception:
            pass
        sys.exit(0)
    if content == "//_PAUSE":
        logger.log("SYSTEM", "PAUSE signal received. Waiting for INCOMING_MESSAGE.md to clear...")
        while msg_path.exists():
            try:
                cur = msg_path.read_text(encoding="utf-8", errors="replace").strip()
                if cur != "//_PAUSE":
                    break
            except Exception:
                break
            time.sleep(1.5)
        return None
    try:
        msg_path.unlink(missing_ok=True)
    except Exception:
        pass
    return {"content": content}


# ==========================================
# LLM CLIENT (DEEPINFRA & OPENROUTER)
# ==========================================
def call_llm(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    cfg: dict[str, str],
    max_tokens: int = 16384,
    timeout: int = 180,
    temperature: float = 0.2,
) -> tuple[dict[str, Any], float]:
    """Call OpenAI-compatible chat/completions endpoint with retry/backoff; returns (response_json, elapsed_ms)."""
    api_key = cfg.get("api_key", "").strip()
    if not api_key:
        raise RuntimeError(
            f"Missing API key for provider '{cfg.get('provider')}'. "
            "Add it to ~/.netrc (api.deepinfra.com or openrouter.ai) or config.env."
        )

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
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

    last_err = ""
    backoffs = (2.0, 4.0, 8.0, 15.0, 25.0, 35.0, 45.0)
    for attempt, wait_s in enumerate(backoffs, start=1):
        t0 = time.perf_counter()
        try:
            resp = _HTTP_SESSION.post(cfg["url"], headers=headers, json=payload, timeout=timeout)
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            if resp.status_code == 200:
                return resp.json(), elapsed_ms
            if resp.status_code in (401, 403):
                raise RuntimeError(f"Auth error HTTP {resp.status_code} from {cfg['provider']}: {resp.text[:240]}")
            if resp.status_code in (429, 500, 502, 503, 504):
                last_err = f"HTTP {resp.status_code}: {resp.text[:240]}"
                ra = resp.headers.get("Retry-After")
                sleep_s = min(float(ra), 60.0) if (ra and ra.replace(".", "", 1).isdigit()) else wait_s
                time.sleep(sleep_s)
                continue
            raise RuntimeError(f"LLM API HTTP {resp.status_code}: {resp.text[:300]}")
        except requests.RequestException as exc:
            last_err = f"{type(exc).__name__}: {exc}"
            time.sleep(wait_s)

    raise RuntimeError(f"LLM call failed after {len(backoffs)} attempts: {last_err}")


def _extract_fallback_tool_calls(content: str) -> list[dict[str, Any]]:
    """Fallback parser if a model emits raw JSON tool calls in text instead of native tool_calls."""
    if not content or "{" not in content:
        return []
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", content, flags=re.S)
    candidates = blocks if blocks else [content.strip()]
    parsed_calls: list[dict[str, Any]] = []
    for raw in candidates:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("tool"), str):
            args = obj.get("args", obj.get("arguments", {}))
            if not isinstance(args, (dict, list)):
                args = {}
            parsed_calls.append(
                {
                    "id": f"fallback_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {"name": obj["tool"], "arguments": json.dumps(args)},
                }
            )
    return parsed_calls


def _parse_tool_args(raw_args: Any) -> dict[str, Any] | list[Any]:
    if isinstance(raw_args, (dict, list)):
        return raw_args
    if not isinstance(raw_args, str) or not raw_args.strip():
        return {}
    try:
        val = json.loads(raw_args)
        return val if isinstance(val, (dict, list)) else {}
    except Exception:
        # Lightweight recovery for trailing commas or single stray wrapper
        cleaned = re.sub(r",\s*([}\]])", r"\1", raw_args.strip())
        try:
            val = json.loads(cleaned)
            return val if isinstance(val, (dict, list)) else {}
        except Exception:
            return {"_raw_parse_error": raw_args[:300]}


# ==========================================
# MECHANICAL VERIFICATION GATE
# ==========================================
def verify_before_finish(runtime: ToolRuntime, workspace_mode: bool) -> tuple[bool, str, list[str]]:
    """
    Mechanically verify modified Python files with `py_compile` before accepting finish(status='completed').
    Returns (passed, detail_message, compiled_files).
    """
    compiled: list[str] = []
    failures: list[str] = []
    for rel in list(runtime.modified_files):
        if not rel.endswith(".py"):
            continue
        full = (runtime.workspace_dir / rel).resolve()
        if not full.exists():
            continue
        res = subprocess.run(
            [sys.executable, "-m", "py_compile", str(full)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if res.returncode == 0:
            compiled.append(rel)
        else:
            err = (res.stderr or res.stdout or "syntax error").strip()
            failures.append(f"{rel}: {err}")

    if failures:
        return False, "Mechanical py_compile verification FAILED:\n" + "\n".join(failures), compiled
    note = f"py_compile OK ({len(compiled)} file(s))" if compiled else "no modified .py files to compile"
    return True, note, compiled


# ==========================================
# CONTEXT COMPACTION (SKILL-PINNING SAFE)
# ==========================================
def _messages_char_len(messages: list[dict[str, Any]]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False, default=str)) for m in messages)


def compact_messages(
    messages: list[dict[str, Any]],
    runtime: ToolRuntime,
    keep_recent: int = 8,
) -> list[dict[str, Any]]:
    """
    Compact older middle turns while preserving:
      - system prompt (index 0)
      - original user task (index 1)
      - pinned loaded SKILL.md playbooks
      - recent tail without splitting assistant(tool_calls) from its tool responses
    """
    if len(messages) <= keep_recent + 3:
        return messages

    # Find a safe cut index that does NOT land on a role=='tool' message
    cut = max(2, len(messages) - keep_recent)
    while cut < len(messages) and messages[cut].get("role") == "tool":
        cut += 1
    if cut >= len(messages) - 1:
        return messages

    dropped = messages[2:cut]
    brief_lines: list[str] = []
    for m in dropped:
        role = m.get("role", "")
        if role == "assistant" and m.get("tool_calls"):
            names = [tc.get("function", {}).get("name", "?") for tc in m["tool_calls"]]
            brief_lines.append(f"- assistant called: {', '.join(names)}")
        elif role == "tool":
            txt = str(m.get("content", "")).splitlines()[0:2]
            preview = " ".join(txt)[:140]
            brief_lines.append(f"  -> tool[{m.get('name', '?')}]: {preview}")
        elif role in ("user", "assistant") and m.get("content"):
            brief_lines.append(f"- {role}: {str(m['content'])[:140]}")

    compacted_note = (
        "[COMPACTED EARLIER STEPS]\n"
        + "\n".join(brief_lines[-24:])
        + (f"\nModified files so far: {runtime.modified_files}" if runtime.modified_files else "")
    )
    new_msgs = [messages[0], messages[1]]
    pinned_block = runtime.skills.format_pinned_for_prompt()
    if pinned_block:
        new_msgs.append({"role": "system", "content": pinned_block})
    new_msgs.append({"role": "system", "content": compacted_note})
    new_msgs.extend(messages[cut:])
    return new_msgs


# ==========================================
# CORE AGENT LOOP
# ==========================================
def run_agent_loop(
    task: str,
    work_dir: Path,
    cfg: dict[str, str],
    workspace_mode: bool = False,
    max_steps: int = 25,
    workmem_chars: int = 96_000,
    max_tool_chars: int = 14_000,
    log_dir: Path | None = None,
    extra_skill_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    t_start = time.perf_counter()
    loop_uuid = uuid.uuid4().hex[:8]
    effective_log_dir = log_dir or (None if workspace_mode else work_dir)
    logger = SessionLogger(effective_log_dir / "session_log.txt" if effective_log_dir else None)

    runtime = ToolRuntime(workspace_dir=work_dir, extra_skill_dirs=extra_skill_dirs)
    lang = detect_language(task)
    base_prompt = SYSTEM_PROMPT_TR if lang == "tr" else SYSTEM_PROMPT_EN

    skill_index = runtime.skills.format_index_for_prompt()
    mode_note = (
        f"Workspace directory: {runtime.workspace_dir}\n"
        + (
            "Mode: Direct workspace editing. Do NOT create extra REPORT.md or PAYLOAD.zip files unless asked."
            if workspace_mode
            else "Mode: Sandbox run. Produce all requested deliverables inside the workspace."
        )
    )
    system_content = f"{base_prompt}\n{mode_note}\n\n{skill_index}"

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_content},
        {"role": "user", "content": task},
    ]

    logger.log(
        "SYSTEM",
        f"Minik-Ajan v3 started | run={loop_uuid} | provider={cfg['provider']} | model={cfg['model']} "
        f"| lang={lang.upper()} | workspace={runtime.workspace_dir}",
    )

    usage_totals: dict[str, Any] = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "estimated_cost_usd": 0.0,
        "llm_calls": 0,
        "llm_time_ms": 0.0,
        "tool_calls": 0,
        "failed_tool_calls": 0,
        "tool_time_ms": 0.0,
        "compactions": 0,
    }
    tool_trace: list[dict[str, Any]] = []
    recent_sigs: list[str] = []
    verify_rejections = 0
    final_status = "max_steps_reached"
    final_summary = "Reached maximum step limit without calling finish."
    verified_py_files: list[str] = []
    pinned_injected_count = 0

    for step in range(1, max_steps + 1):
        if not workspace_mode:
            inc = check_incoming_message(work_dir, logger)
            if inc:
                logger.log("USER", f"Injected mid-run message: {inc['content'][:160]}")
                messages.append({"role": "user", "content": inc["content"]})

        # Keep newly loaded skills pinned as a dedicated system note even before compaction
        if len(runtime.skills.pinned) > pinned_injected_count:
            pinned_injected_count = len(runtime.skills.pinned)
            pinned_text = runtime.skills.format_pinned_for_prompt()
            if pinned_text:
                messages.append({"role": "system", "content": pinned_text})

        if _messages_char_len(messages) > workmem_chars:
            before = len(messages)
            messages = compact_messages(messages, runtime)
            if len(messages) < before:
                usage_totals["compactions"] += 1
                logger.log("SYSTEM", f"Compacted context: {before} -> {len(messages)} messages.")

        if step == max_steps - 1:
            messages.append(
                {
                    "role": "user",
                    "content": "SYSTEM: You are on your final step. Verify and call `finish` now.",
                }
            )

        try:
            resp, llm_ms = call_llm(messages, ALL_TOOL_SCHEMAS, cfg)
        except Exception as exc:
            logger.log("ERROR", f"Step {step} LLM failure: {exc}")
            final_status = "error"
            final_summary = str(exc)
            break

        usage_totals["llm_calls"] += 1
        usage_totals["llm_time_ms"] += llm_ms
        u = resp.get("usage") or {}
        usage_totals["prompt_tokens"] += int(u.get("prompt_tokens") or 0)
        usage_totals["completion_tokens"] += int(u.get("completion_tokens") or 0)
        usage_totals["total_tokens"] += int(u.get("total_tokens") or 0)
        if u.get("estimated_cost") is not None:
            usage_totals["estimated_cost_usd"] += float(u["estimated_cost"])
        elif u.get("cost") is not None:
            usage_totals["estimated_cost_usd"] += float(u["cost"])

        choices = resp.get("choices") or []
        if not choices:
            logger.log("ERROR", f"Step {step}: Empty choices in LLM response.")
            final_status = "error"
            final_summary = "Empty choices returned by LLM."
            break

        msg = choices[0].get("message") or {}
        content = msg.get("content") or ""
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls and content:
            tool_calls = _extract_fallback_tool_calls(content)

        if DEBUG_FLOW and msg.get("reasoning_content"):
            logger.log("REASONING", str(msg["reasoning_content"])[:220].replace("\n", " "))

        # Store clean OpenAI-compliant assistant message (omit reasoning_content)
        assistant_msg: dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls
        messages.append(assistant_msg)

        if not tool_calls:
            logger.log("ASSISTANT", f"Step {step} (no tool call, {llm_ms:.0f}ms): {content[:240]}")
            messages.append(
                {
                    "role": "user",
                    "content": "SYSTEM: Either call a tool to continue work or call `finish(status, summary)` to conclude.",
                }
            )
            continue

        finished = False
        for tc in tool_calls:
            fn_obj = tc.get("function") or {}
            name = str(fn_obj.get("name", "")).strip()
            call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}")
            args = _parse_tool_args(fn_obj.get("arguments", "{}"))

            if name == "finish":
                req_status = str(args.get("status", "completed") if isinstance(args, dict) else "completed").lower()
                req_summary = str(args.get("summary", "") if isinstance(args, dict) else "").strip()

                if req_status == "completed":
                    ok_v, v_note, verified_py_files = verify_before_finish(runtime, workspace_mode)
                    if not ok_v and verify_rejections < 2:
                        verify_rejections += 1
                        logger.log("VERIFY", f"Rejected finish (attempt {verify_rejections}): {v_note}")
                        messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "name": "finish",
                                "content": f"ERROR: Cannot complete yet. {v_note}\nFix the issue and re-verify before calling finish.",
                            }
                        )
                        usage_totals["failed_tool_calls"] += 1
                        continue
                    logger.log("VERIFY", f"Mechanical gate passed: {v_note}")

                final_status = req_status if req_status in ("completed", "failed", "blocked") else "completed"
                final_summary = req_summary or content or "Task concluded."
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call_id,
                        "name": "finish",
                        "content": f"Accepted finish(status={final_status}).",
                    }
                )
                logger.log("FINISH", f"status={final_status} | {final_summary[:300]}")
                finished = True
                break

            # Deterministic repetition guard (zero extra LLM cost)
            sig = hashlib.sha1(f"{name}:{json.dumps(args, sort_keys=True, default=str)}".encode()).hexdigest()[:12]
            recent_sigs.append(sig)
            if len(recent_sigs) >= 3 and recent_sigs[-1] == recent_sigs[-2] == recent_sigs[-3]:
                out_str = (
                    f"ERROR: Repeated identical call to '{name}' 3 times in a row. "
                    "Change your approach, inspect a different location, or call finish(status='blocked')."
                )
                elapsed_ms = 0.0
                usage_totals["failed_tool_calls"] += 1
            elif isinstance(args, dict) and "_raw_parse_error" in args:
                out_str = f"ERROR: Malformed JSON arguments for '{name}': {args['_raw_parse_error']}"
                elapsed_ms = 0.0
                usage_totals["failed_tool_calls"] += 1
            else:
                out_str, elapsed_ms = runtime.dispatch(name, args)
                if out_str.startswith("ERROR:"):
                    usage_totals["failed_tool_calls"] += 1

            usage_totals["tool_calls"] += 1
            usage_totals["tool_time_ms"] += elapsed_ms
            tool_trace.append(
                {
                    "step": step,
                    "tool": name,
                    "elapsed_ms": round(elapsed_ms, 1),
                    "error": out_str.startswith("ERROR:"),
                    "out_chars": len(out_str),
                }
            )
            logger.log(
                "TOOL",
                f"Step {step} | {name}({json.dumps(args, ensure_ascii=False, default=str)[:120]}) "
                f"-> {len(out_str)}c in {elapsed_ms:.1f}ms"
                + (" [ERR]" if out_str.startswith("ERROR:") else ""),
            )

            if len(out_str) > max_tool_chars:
                out_str = (
                    out_str[:max_tool_chars]
                    + f"\n... [TRUNCATED {len(out_str) - max_tool_chars} chars; use read_range or grep_search for precision]"
                )

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": name,
                    "content": out_str,
                }
            )

        if finished:
            break

    wall_s = round(time.perf_counter() - t_start, 2)
    usage_totals["wall_time_s"] = wall_s
    usage_totals["llm_time_ms"] = round(usage_totals["llm_time_ms"], 1)
    usage_totals["tool_time_ms"] = round(usage_totals["tool_time_ms"], 1)
    usage_totals["estimated_cost_usd"] = round(usage_totals["estimated_cost_usd"], 6)
    usage_totals["redactions_count"] = runtime.redactions_count

    if not workspace_mode and final_summary and not (work_dir / "REPORT.md").exists():
        try:
            (work_dir / "REPORT.md").write_text(f"# Report ({final_status})\n\n{final_summary}\n", encoding="utf-8")
        except Exception:
            pass

    result = {
        "run_id": loop_uuid,
        "provider": cfg["provider"],
        "model": cfg["model"],
        "status": final_status,
        "summary": final_summary,
        "modified_files": runtime.modified_files,
        "verified_py_files": verified_py_files,
        "loaded_skills": list(runtime.skills.pinned.keys()),
        "metrics": usage_totals,
        "tool_trace": tool_trace,
    }

    logger.log(
        "USAGE",
        f"status={final_status} | wall={wall_s}s | llm_calls={usage_totals['llm_calls']} "
        f"| tools={usage_totals['tool_calls']} (err={usage_totals['failed_tool_calls']}) "
        f"| tokens={usage_totals['total_tokens']} (in={usage_totals['prompt_tokens']}, out={usage_totals['completion_tokens']}) "
        f"| cost=${usage_totals['estimated_cost_usd']:.6f} | redactions={runtime.redactions_count}",
    )

    if effective_log_dir:
        try:
            (effective_log_dir / "run_metrics.json").write_text(
                json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            pass

    return result


# ==========================================
# CLI ENTRYPOINT (LEGACY + WORKSPACE MODE)
# ==========================================
def _archive_sandbox_outputs(work_dir: Path, loop_uuid: str) -> None:
    try:
        (work_dir / "INCOMING_MESSAGE.md").unlink(missing_ok=True)
        for filename in ("REPORT.md", "TASK_PLAN.md", "TASK_MEMORY.md", "PAYLOAD.zip", "task.md"):
            fp = work_dir / filename
            if fp.exists():
                shutil.move(str(fp), str(work_dir / f"{fp.stem}.{loop_uuid}{fp.suffix}"))
    except Exception as exc:
        print(f"Archive warning: {exc}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Minik-Ajan v3 Autonomous Agent Engine")
    parser.add_argument("--workspace", help="Edit an existing directory/repo directly without sandbox clutter.")
    parser.add_argument("--task", help="Task prompt string (overrides task.md).")
    parser.add_argument("--task-file", help="Path to task file (defaults to task.md in CWD).")
    parser.add_argument("--provider", default="", help="Override LLM provider: deepinfra or openrouter.")
    parser.add_argument("--model", default="", help="Override model slug.")
    parser.add_argument("--max-steps", type=int, default=int(os.getenv("MAX_STEPS", "25")))
    parser.add_argument("--log-dir", default="", help="Optional directory for session_log.txt and run_metrics.json.")
    parser.add_argument("--json-out", default="", help="Optional path to write full structured JSON result.")
    parser.add_argument("--skill-dir", action="append", default=[], help="Extra SKILL.md directory to scan.")
    parser.add_argument("--once", action="store_true", help="Exit after one task instead of watching INCOMING_MESSAGE.md.")
    args = parser.parse_args()

    cfg = resolve_llm_provider(provider_override=args.provider, model_override=args.model)
    extra_skills = [Path(d).expanduser().resolve() for d in args.skill_dir]

    workspace_mode = bool(args.workspace)
    work_dir = Path(args.workspace or os.getenv("AGENT_WORK_DIR", os.getcwd())).expanduser().resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    log_dir = Path(args.log_dir).expanduser().resolve() if args.log_dir else None

    if args.task:
        task = args.task
    else:
        tf = Path(args.task_file) if args.task_file else (work_dir / "task.md")
        if not tf.exists():
            print(f"ERROR: Task file '{tf}' not found and --task not supplied.", file=sys.stderr)
            sys.exit(1)
        task = tf.read_text(encoding="utf-8")

    result = run_agent_loop(
        task=task,
        work_dir=work_dir,
        cfg=cfg,
        workspace_mode=workspace_mode,
        max_steps=args.max_steps,
        log_dir=log_dir,
        extra_skill_dirs=extra_skills,
    )

    if args.json_out:
        out_p = Path(args.json_out).expanduser().resolve()
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")

    if workspace_mode or args.once or os.getenv("AGENT_RUN_ONCE", "1") == "1":
        sys.exit(0 if result["status"] in ("completed", "failed", "blocked") else 1)

    # Legacy daemon loop (used by orchestrator/server interactive sessions)
    _archive_sandbox_outputs(work_dir, result["run_id"])
    logger = SessionLogger(work_dir / "session_log.txt")
    while True:
        time.sleep(1.0)
        inc = check_incoming_message(work_dir, logger)
        if inc:
            result = run_agent_loop(
                task=inc["content"],
                work_dir=work_dir,
                cfg=cfg,
                workspace_mode=False,
                max_steps=args.max_steps,
                log_dir=log_dir,
                extra_skill_dirs=extra_skills,
            )
            _archive_sandbox_outputs(work_dir, result["run_id"])


if __name__ == "__main__":
    main()
