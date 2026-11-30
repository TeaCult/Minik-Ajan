---
name: grounded-coding
description: Surgical, low-hallucination code navigation, interval reading, minimal diff editing, and mechanical verification workflow.
---

# Grounded Coding Workflow

Follow this exact loop for every code investigation or modification task:

1. **Locate before reading:** Use `find_files` or `grep_search` (with `context_lines: 1`) to pinpoint exact files and line numbers instead of guessing paths.
2. **Outline before slicing:** On any file over 150 lines, call `file_outline` first to get class/function line ranges, then call `read_range` in 100–200 line chunks around the target symbol.
3. **Minimal diff edits:** Prefer `edit` over full-file `write`. Always read the target range first, include 2–3 surrounding context lines in `old`, and inspect the returned unified diff.
4. **Never claim without running:** After modifying code, run syntax checks (`python3 -m py_compile ...`), relevant commands/tests, and `git_diff` to confirm zero regressions.
5. **Fail honestly:** If a requested symbol, file, or behavior does not exist—or a check fails—report the exact tool output rather than inventing code or faking success.
