"""Review for Minik-Ajan."""

from __future__ import annotations

import json
import os
import re
import threading
import urllib.parse
from typing import Any

from simple_robust_tools import BudgetExceededError, RunCancelledError, ToolRuntime
from .llm import call_llm, call_ollama_fast_chat


_URL_RE = re.compile(r"https?://[^\s<>\"'\]\)]+")


def _extract_urls(text: str) -> set[str]:
    return {u.rstrip(".,;:)") for u in _URL_RE.findall(text or "")}


def known_urls(messages: list[dict]) -> set[str]:
    urls = set()
    for message in messages:
        urls.update(_extract_urls(str(message.get("content") or "")))
    return urls


def check_tool_grounding(name: str, args: Any, known_urls: set[str]) -> str | None:
    """Tier-1 0ms deterministic critic guard against Google News redirects and fabricated URLs."""
    if name != "web_fetch_txt" or not isinstance(args, dict):
        return None
    url = str(args.get("url") or "").strip()
    if not url:
        return None
    low = url.lower()
    parsed = urllib.parse.urlsplit(low)
    if parsed.hostname == "news.google.com":
        return (
            "ERROR: CRITIC_GROUNDING_BLOCK — Do not fetch news.google.com redirect URLs; "
            "cite their headline, outlet, and date directly from web_search."
        )
    # Direct public RSS/XML feed URLs are allowed as primary seed sources.
    is_rss = parsed.path.endswith((".rss", ".xml")) or bool(set(parsed.path.split("/")) & {"rss", "feed", "feeds"})
    if not is_rss and known_urls:
        clean_u = url.rstrip(".,;:)")
        def related(a: str, b: str) -> bool:
            return a.startswith(b.rstrip("/") + "/") or a.startswith(b + "?") or a.startswith(b + "#")

        if clean_u not in known_urls and not any(related(clean_u, k) or related(k, clean_u) for k in known_urls):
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
    deadline_ts: float | None = None,
) -> tuple[dict[str, str], dict[str, int], float]:
    """Tier-2 Jev-style fast meta-cognitive critic returning {'health': ok|warn|abort, 'issue', 'steer'}."""
    critic_model = os.getenv("CRITIC_MODEL", "").strip() or cfg["model"]
    sys_p = (
        "You are an independent Meta-Cognitive Watchdog auditing an AI agent mid-run. "
        "Reply ONLY with strict JSON: {\"health\":\"ok\"|\"warn\"|\"abort\",\"issue\":\"<=18 words\",\"steer\":\"<=20 words\"}. "
        "Use 'ok' if progress is grounded and healthy. "
        "Use 'warn' with actionable 'steer' if the agent is drifting, repeating searches, ignoring user constraints, or asserting unverified dates/numbers. "
        "Use 'abort' ONLY for fatal hallucination, fabricated evidence, or irrecoverable failure loops."
    )
    meta_hdr = f"Step={step} | TimeLeft={f'{rem_s:.0f}s' if rem_s is not None else 'unlimited'} | VRAM={f'{vram_pct:.1f}%' if vram_pct is not None else 'cloud'}"
    user_p = f"GOAL: {goal[:450]}\nSTATE: {meta_hdr}\nRECENT TRACE:\n{trace_digest[:1600]}"
    msgs = [{"role": "system", "content": sys_p}, {"role": "user", "content": user_p}]

    # Prefer sub-second non-thinking local Ollama /api/chat when local; fallback to standard call_llm for cloud.
    fast = call_ollama_fast_chat(msgs, cfg, max_tokens=160, timeout=14, json_mode=True, model_override=critic_model, cancel_event=cancel_event, deadline_ts=deadline_ts)
    usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    elapsed_ms = 0.0
    raw = ""
    if fast is not None:
        raw, usage, elapsed_ms = fast
    else:
        try:
            c_cfg = dict(cfg, model=critic_model)
            resp, elapsed_ms = call_llm(msgs, [], c_cfg, max_tokens=200, timeout=20, temperature=0.0, cancel_event=cancel_event, deadline_ts=deadline_ts)
            raw = ((resp.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            u = resp.get("usage") or {}
            usage = {
                "prompt_tokens": int(u.get("prompt_tokens") or 0),
                "completion_tokens": int(u.get("completion_tokens") or 0),
                "total_tokens": int(u.get("total_tokens") or 0),
            }
        except (RunCancelledError, BudgetExceededError):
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
    diff_preview = runtime._git(["diff", "--no-ext-diff", "--no-textconv", "--stat"])[:1200]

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
            cancel_event=runtime.control.stop,
            deadline_ts=runtime.control.deadline,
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
    except (RunCancelledError, BudgetExceededError):
        raise
    except Exception as exc:
        return True, f"Goal double-check skipped ({type(exc).__name__}).", {}
