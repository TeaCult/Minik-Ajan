import difflib
import fnmatch
import hashlib
import json
import netrc
import os
import re
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

try:
    from openpyxl import Workbook
except ImportError:
    Workbook = None


# ==========================================
# ENV & ~/.netrc CREDENTIAL RESOLUTION (v3.0)
# ==========================================
def load_dotenv_simple():
    """Lightweight .env loader (zero python-dotenv dependency) + ~/.netrc OpenRouter fallback."""
    for candidate in [
        Path.cwd() / "config.env",
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / "config.env",
        Path(__file__).resolve().parent / ".env",
        Path(__file__).resolve().parent.parent / "config.env",
        Path(__file__).resolve().parent.parent / ".env",
    ]:
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break

    # Fallback: resolve OpenRouter API key from ~/.netrc without duplicating secrets into repo files
    if not os.getenv("OPENROUTER_API_KEY", "").strip():
        key = get_openrouter_api_key_from_netrc()
        if key:
            os.environ["OPENROUTER_API_KEY"] = key


def get_openrouter_api_key_from_netrc() -> str:
    """Read OpenRouter API key from ~/.netrc (hosts: openrouter.ai, openrouter). Never prints secret."""
    netrc_path = Path.home() / ".netrc"
    if not netrc_path.exists():
        return ""
    try:
        parsed = netrc.netrc(str(netrc_path))
        for host in ("openrouter.ai", "openrouter", "api.openrouter.ai"):
            auth = parsed.authenticators(host)
            if auth and auth[2]:
                return auth[2].strip()
    except Exception:
        # Fail-closed: malformed ~/.netrc returns empty string; caller reports missing key cleanly
        return ""
    return ""


load_dotenv_simple()


# ==========================================
# SANDBOX & USER PERMISSION GATE (v2.0 -> v3.0)
# ==========================================
SANDBOX_DIR = Path(os.getenv("AGENT_WORK_DIR", os.getcwd())).resolve()
ASK_OUTSIDE_DIR = os.getenv("ASK_OUTSIDE_DIR", "1") == "1"
ASK_BINARY_EXEC = os.getenv("ASK_BINARY_EXEC", "1") == "1"
ASK_SUDO = os.getenv("ASK_SUDO", "1") == "1"
ASK_SKILL_DOWNLOAD = os.getenv("ASK_SKILL_DOWNLOAD", "1") == "1"
STRICT_READ_BEFORE_EDIT = os.getenv("STRICT_READ_BEFORE_EDIT", "1") == "1"

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "AGENT_RUNS", ".pytest_cache", ".mypy_cache"}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def request_user_permission(
    category: str,
    detail: str,
    requires_sudo: bool = False,
    sandbox_dir: Path | None = None,
) -> tuple[bool, str]:
    """
    Ask the user for explicit permission before sensitive actions.
    Works both in interactive terminal (/dev/tty) and via PERMISSION_REQUEST.json
    for the Orchestrator CLI and Web UI (server.py).
    """
    work_root = (sandbox_dir or SANDBOX_DIR).resolve()
    req_id = uuid.uuid4().hex[:8]
    req_file = work_root / "PERMISSION_REQUEST.json"
    resp_file = work_root / "PERMISSION_RESPONSE.json"

    badge = (
        "🛑 [SUDO PERMISSION REQUIRED / SUDO İZNİ GEREKLİ]"
        if requires_sudo
        else f"⚠️  [PERMISSION REQUEST / İZİN İSTEĞİ: {category}]"
    )
    prompt_msg = (
        f"\n{'='*65}\n"
        f"{badge}\n"
        f"Workspace   : {work_root}\n"
        f"Action      : {detail}\n"
        f"{'='*65}"
    )

    if os.getenv("PERMISSION_MODE", "interactive") == "auto_approve":
        return True, ""

    req_payload = {
        "id": req_id,
        "category": category,
        "detail": detail,
        "requires_sudo": requires_sudo,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        if resp_file.exists():
            resp_file.unlink()
        req_file.write_text(json.dumps(req_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    try:
        if os.getenv("INTERACTIVE_TTY", "1") == "1" and os.isatty(0):
            print(prompt_msg, file=sys.stderr, flush=True)
            ans = input("Approve / Onayla? [y/N]: ").strip().lower()
            sudo_pw = ""
            if ans in ("y", "yes", "e", "evet") and requires_sudo:
                import getpass

                sudo_pw = getpass.getpass("Enter sudo password (leave empty if passwordless/cached): ")
            if req_file.exists():
                req_file.unlink()
            return ans in ("y", "yes", "e", "evet"), sudo_pw
    except Exception:
        pass

    print(prompt_msg + "\nWaiting for user approval via Orchestrator / Web UI...", file=sys.stderr, flush=True)
    start_wait = time.time()
    while time.time() - start_wait < 300:
        if resp_file.exists():
            try:
                data = json.loads(resp_file.read_text(encoding="utf-8"))
                resp_file.unlink()
                if req_file.exists():
                    req_file.unlink()
                approved = str(data.get("approved", "false")).lower() in ("true", "1", "yes", "y", "evet", "e")
                sudo_pw = data.get("sudo_password", "")
                return approved, sudo_pw
            except Exception:
                pass
        time.sleep(0.5)

    if req_file.exists():
        req_file.unlink()
    return False, ""


def resolve_sandbox_path(
    raw_path: str,
    action_name: str = "file_access",
    sandbox_dir: Path | None = None,
) -> tuple[bool, Path | str]:
    """
    Resolves a path relative to workspace/sandbox root.
    If the target escapes root (e.g. '../' or '/etc/passwd'), prompts user for permission.
    """
    work_root = (sandbox_dir or SANDBOX_DIR).resolve()
    p = Path(raw_path)
    resolved = (p if p.is_absolute() else (work_root / p)).resolve()

    is_inside = (resolved == work_root) or (work_root in resolved.parents)
    if not is_inside and ASK_OUTSIDE_DIR:
        ok, _ = request_user_permission(
            "OUTSIDE_SANDBOX_DIRECTORY",
            f"Tool '{action_name}' wants to access path outside workspace: {resolved}",
            sandbox_dir=work_root,
        )
        if not ok:
            return False, f"PERMISSION_DENIED: Access outside workspace ({resolved}) was rejected by user."
    return True, resolved


# ==========================================
# IN-PROCESS TOOL RUNTIME (v3.0 CODEX CORE)
# Why in-process over subprocess-per-tool:
#   1. Shares read_hashes (read-before-edit & stale-file guard) and modified_files across turns.
#   2. Decouples user permission waits (up to 300s) from shell command timeouts.
#   3. Adds zero-overhead per-call clock telemetry (elapsed_ms) for profiling.
# ==========================================
class ToolRuntime:
    def __init__(self, workspace_dir: str | Path | None = None, strict_read_before_edit: bool | None = None):
        self.workspace_dir = Path(workspace_dir or SANDBOX_DIR).resolve()
        self.strict_read_before_edit = (
            STRICT_READ_BEFORE_EDIT if strict_read_before_edit is None else strict_read_before_edit
        )
        self.read_hashes: dict[str, str] = {}
        self.modified_files: list[str] = []
        self.tool_stats: list[dict[str, Any]] = []

    def _resolve(self, raw_path: str, action: str) -> tuple[bool, Path | str]:
        return resolve_sandbox_path(raw_path, action_name=action, sandbox_dir=self.workspace_dir)

    def _record_read(self, target: Path) -> None:
        try:
            self.read_hashes[str(target)] = _sha256_bytes(target.read_bytes())
        except Exception:
            pass

    def _record_modified(self, target: Path) -> None:
        self._record_read(target)
        rel = str(target.relative_to(self.workspace_dir)) if self.workspace_dir in target.parents else str(target)
        if rel not in self.modified_files:
            self.modified_files.append(rel)

    def dispatch(self, name: str, arguments: dict[str, Any] | list[Any]) -> tuple[str, float]:
        """Execute a tool by name with dict (native tool-calling) or list (legacy) args. Returns (output, elapsed_ms)."""
        t0 = time.perf_counter()
        fn = getattr(self, name, None) or getattr(Tools, name, None)
        if fn is None or name.startswith("_") or name == "dispatch":
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return f"ERROR: Unknown tool '{name}'.", elapsed_ms
        try:
            if isinstance(arguments, dict):
                out = fn(**arguments)
            elif isinstance(arguments, list):
                out = fn(*arguments)
            else:
                out = fn(arguments)
            out_str = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
        except TypeError as te:
            out_str = f"ERROR: Invalid arguments for '{name}': {te}"
        except Exception as exc:
            out_str = f"ERROR: Tool '{name}' raised {type(exc).__name__}: {exc}"
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.tool_stats.append({"tool": name, "elapsed_ms": round(elapsed_ms, 1)})
        return out_str, elapsed_ms

    # ---- File & Codebase Navigation ----
    def read(self, path: str) -> str:
        ok, target = self._resolve(path, "read")
        if not ok:
            return str(target)
        try:
            raw = target.read_bytes()
            self.read_hashes[str(target)] = _sha256_bytes(raw)
            return raw[:10_000_000].decode("utf-8", errors="replace")
        except Exception as e:
            return f"ERROR: {e}"

    def read_range(self, path: str, start_line: int | str = 1, end_line: int | str = 200) -> str:
        """Read a 1-based inclusive line slice with line numbers and record file hash for safe editing."""
        ok, target = self._resolve(path, "read_range")
        if not ok:
            return str(target)
        try:
            s = max(1, int(start_line))
            e = max(s, int(end_line))
        except ValueError:
            return f"ERROR: start_line ({start_line}) and end_line ({end_line}) must be integers."
        try:
            raw = target.read_bytes()
            self.read_hashes[str(target)] = _sha256_bytes(raw)
            lines = raw.decode("utf-8", errors="replace").splitlines()
            total = len(lines)
            if total == 0:
                return f"[{path}: empty file (0 lines)]"
            s = min(s, total)
            e = min(e, total)
            header = f"[{path}: showing lines {s}-{e} of {total}]"
            numbered = [f"{idx:5d} | {lines[idx - 1]}" for idx in range(s, e + 1)]
            return header + "\n" + "\n".join(numbered)
        except Exception as exc:
            return f"ERROR reading {path}: {exc}"

    def find_files(self, pattern: str = "*", path: str = ".", max_results: int | str = 100) -> str:
        """Recursively find files matching glob or substring pattern, skipping noisy directories."""
        ok, target = self._resolve(path, "find_files")
        if not ok:
            return str(target)
        try:
            limit = max(1, min(500, int(max_results)))
        except ValueError:
            limit = 100
        matches: list[str] = []
        has_wild = any(ch in pattern for ch in ("*", "?", "["))
        try:
            for root, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for fname in sorted(files):
                    full = Path(root) / fname
                    rel = str(full.relative_to(target))
                    matched = (
                        fnmatch.fnmatch(fname, pattern) or fnmatch.fnmatch(rel, pattern)
                        if has_wild
                        else (pattern.lower() in rel.lower())
                    )
                    if matched:
                        matches.append(rel)
                        if len(matches) >= limit:
                            return "\n".join(matches) + f"\n... (truncated at {limit} matches)"
            return "\n".join(matches) if matches else f"No files matched '{pattern}' under {path}."
        except Exception as exc:
            return f"ERROR in find_files: {exc}"

    def grep_search(
        self,
        pattern: str,
        path: str = ".",
        file_glob: str = "*",
        max_matches: int | str = 50,
    ) -> str:
        """Pure-Python regex/literal codebase search (works without ripgrep installed)."""
        ok, target = self._resolve(path, "grep_search")
        if not ok:
            return str(target)
        try:
            limit = max(1, min(200, int(max_matches)))
        except ValueError:
            limit = 50
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))

        hits: list[str] = []
        files_to_scan: list[Path] = []
        if target.is_file():
            files_to_scan.append(target)
        else:
            for root, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for fname in sorted(files):
                    if fnmatch.fnmatch(fname, file_glob):
                        files_to_scan.append(Path(root) / fname)

        for fpath in files_to_scan:
            try:
                if fpath.stat().st_size > 2_000_000:
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw[:4096]:
                    continue  # skip binary files
                text = raw.decode("utf-8", errors="replace")
            except Exception:
                continue
            rel = str(fpath.relative_to(self.workspace_dir)) if self.workspace_dir in fpath.parents else str(fpath)
            for lineno, line in enumerate(text.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{rel}:{lineno}: {line.strip()[:200]}")
                    if len(hits) >= limit:
                        return "\n".join(hits) + f"\n... (truncated at {limit} matches)"
        return "\n".join(hits) if hits else f"No matches for /{pattern}/ under {path}."

    def list(self, path: str = ".") -> str:
        ok, target = self._resolve(path, "list")
        if not ok:
            return str(target)
        try:
            entries = []
            for name in sorted(os.listdir(target)):
                full = target / name
                entries.append(f"{name}/" if full.is_dir() else name)
            return "\n".join(entries)
        except Exception as e:
            return f"ERROR listing {path}: {e}"

    def mkdir(self, path: str) -> str:
        ok, target = self._resolve(path, "mkdir")
        if not ok:
            return str(target)
        try:
            os.makedirs(target, exist_ok=True)
            return f"Created directory {path}"
        except Exception as e:
            return f"ERROR creating directory {path}: {e}"

    def write(self, path: str, content: str) -> str:
        ok, target = self._resolve(path, "write")
        if not ok:
            return str(target)
        try:
            existed = target.exists()
            old_lines = target.read_text(encoding="utf-8", errors="replace").splitlines() if existed else []
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self._record_modified(target)
            new_lines = content.splitlines()
            return f"Written {path} ({len(new_lines)} lines, {'overwritten' if existed else 'created'}; was {len(old_lines)} lines)"
        except Exception as e:
            return f"ERROR writing {path}: {e}"

    def append(self, path: str, content: str) -> str:
        ok, target = self._resolve(path, "append")
        if not ok:
            return str(target)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a", encoding="utf-8") as f:
                f.write(content)
            self._record_modified(target)
            return f"Appended {len(content)} chars to {path}"
        except Exception as e:
            return f"ERROR appending {path}: {e}"

    def edit(self, path: str, old: str, new: str, occurrence: int | str = "unique") -> str:
        """
        Strict anti-hallucination file editor:
        - Requires file to have been read in this session and unchanged on disk (when strict_read_before_edit=True).
        - Fails loudly if old text is absent (no silent no-op edits).
        - Refuses ambiguous multi-matches unless occurrence='all' or explicit count is passed.
        - Returns a unified diff of exact lines changed.
        """
        ok, target = self._resolve(path, "edit")
        if not ok:
            return str(target)
        if not target.exists():
            return f"ERROR: Cannot edit '{path}' because file does not exist. Use 'write' to create new files."
        if not old:
            return "ERROR: 'old' text cannot be empty."

        try:
            raw = target.read_bytes()
            current_hash = _sha256_bytes(raw)
            if self.strict_read_before_edit:
                seen_hash = self.read_hashes.get(str(target))
                if seen_hash is None:
                    return (
                        f"ERROR: Read-before-edit guard blocked edit on '{path}'. "
                        f"Call read_range('{path}', ...) first so you edit grounded line content."
                    )
                if seen_hash != current_hash:
                    return (
                        f"ERROR: Stale-file guard blocked edit on '{path}' because the file changed on disk since your last read. "
                        f"Re-read '{path}' before editing."
                    )

            content = raw.decode("utf-8", errors="replace")
            count = content.count(old)
            if count == 0:
                return (
                    f"ERROR: Target text not found in '{path}'. "
                    f"Use read_range('{path}', ...) to verify exact whitespace and characters."
                )

            occ_str = str(occurrence).strip().lower()
            if occ_str in ("unique", "1") and count > 1:
                if occ_str == "unique":
                    return (
                        f"ERROR: Target text matches {count} times in '{path}' (ambiguous). "
                        f"Include more surrounding context lines or pass occurrence='all'."
                    )
            if occ_str == "all":
                new_content = content.replace(old, new)
                replaced = count
            elif occ_str == "unique":
                new_content = content.replace(old, new, 1)
                replaced = 1
            else:
                try:
                    occ_int = int(occ_str)
                except ValueError:
                    return f"ERROR: occurrence '{occurrence}' must be 'unique', 'all', or an integer."
                new_content = content.replace(old, new, occ_int)
                replaced = min(count, occ_int) if occ_int >= 0 else count

            if new_content == content:
                return f"WARNING: No changes made to '{path}' (old and new text are identical)."

            target.write_text(new_content, encoding="utf-8")
            self._record_modified(target)

            diff_lines = list(
                difflib.unified_diff(
                    content.splitlines(),
                    new_content.splitlines(),
                    fromfile=f"a/{path}",
                    tofile=f"b/{path}",
                    lineterm="",
                    n=2,
                )
            )
            diff_preview = "\n".join(diff_lines[:60])
            if len(diff_lines) > 60:
                diff_preview += f"\n... ({len(diff_lines) - 60} more diff lines)"
            return f"Edited {path} ({replaced} occurrence(s) replaced):\n{diff_preview}"
        except Exception as e:
            return f"ERROR editing {path}: {e}"

    # ---- Git Workspace Inspection ----
    def git_status(self) -> str:
        """Return short git status for the active workspace."""
        try:
            res = subprocess.run(
                ["git", "status", "--short", "--branch"],
                cwd=str(self.workspace_dir),
                text=True,
                capture_output=True,
                timeout=10,
            )
            if res.returncode != 0:
                return f"Not a git repository (or git error): {res.stderr.strip()}"
            return res.stdout.strip() or "Working tree clean."
        except Exception as exc:
            return f"ERROR running git_status: {exc}"

    def git_diff(self, path: str = "") -> str:
        """Return unified git diff for the active workspace (or a specific file path)."""
        cmd = ["git", "diff"]
        if path:
            ok, target = self._resolve(path, "git_diff")
            if not ok:
                return str(target)
            cmd.extend(["--", str(target)])
        try:
            res = subprocess.run(
                cmd,
                cwd=str(self.workspace_dir),
                text=True,
                capture_output=True,
                timeout=15,
            )
            if res.returncode != 0:
                return f"Not a git repository (or git error): {res.stderr.strip()}"
            out = res.stdout.strip()
            return out[:16000] if out else "No unstaged git diff."
        except Exception as exc:
            return f"ERROR running git_diff: {exc}"

    # ---- Execution Tools (timeout applies AFTER user permission approval) ----
    def run_shell_command(self, cmd: str, timeout: int | str = 60) -> str:
        try:
            timeout_sec = max(5, min(300, int(timeout)))
        except ValueError:
            timeout_sec = 60
        try:
            needs_sudo = any(
                tok in f" {cmd} "
                for tok in (" sudo ", " su ", " pkexec ", " apt ", " apt-get ", " pacman ", " systemctl ")
            )
            if needs_sudo and ASK_SUDO:
                ok, sudo_pw = request_user_permission(
                    "SUDO_COMMAND", f"run_shell_command: {cmd}", requires_sudo=True, sandbox_dir=self.workspace_dir
                )
                if not ok:
                    return "PERMISSION_DENIED: User rejected sudo/privileged command execution."
                if sudo_pw and "sudo " in cmd and "sudo -S" not in cmd:
                    cmd = cmd.replace("sudo ", "sudo -S ", 1)
                    result = subprocess.run(
                        cmd,
                        shell=True,
                        input=sudo_pw + "\n",
                        text=True,
                        capture_output=True,
                        cwd=str(self.workspace_dir),
                        timeout=timeout_sec,
                    )
                    return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
            elif ASK_BINARY_EXEC:
                ok, _ = request_user_permission(
                    "BINARY_COMMAND", f"run_shell_command: {cmd}", requires_sudo=False, sandbox_dir=self.workspace_dir
                )
                if not ok:
                    return "PERMISSION_DENIED: User rejected binary/shell command execution."

            result = subprocess.run(
                cmd, shell=True, text=True, capture_output=True, cwd=str(self.workspace_dir), timeout=timeout_sec
            )
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except subprocess.TimeoutExpired:
            return f"TIMEOUT: Command exceeded {timeout_sec}s limit: {cmd}"
        except Exception as e:
            return f"Execution failed: {e}"

    def run_shell_script(self, path: str, timeout: int | str = 60) -> str:
        ok_path, target = self._resolve(path, "run_shell_script")
        if not ok_path:
            return str(target)
        try:
            timeout_sec = max(5, min(300, int(timeout)))
        except ValueError:
            timeout_sec = 60
        if ASK_BINARY_EXEC:
            ok, _ = request_user_permission("SHELL_SCRIPT", f"bash {target}", sandbox_dir=self.workspace_dir)
            if not ok:
                return "PERMISSION_DENIED: User rejected shell script execution."
        try:
            result = subprocess.run(
                ["bash", str(target)], text=True, capture_output=True, cwd=str(self.workspace_dir), timeout=timeout_sec
            )
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except subprocess.TimeoutExpired:
            return f"TIMEOUT: Script exceeded {timeout_sec}s limit: {path}"
        except Exception as e:
            return f"Execution failed: {e}"

    def run_python_script(self, path: str, timeout: int | str = 60) -> str:
        ok_path, target = self._resolve(path, "run_python_script")
        if not ok_path:
            return str(target)
        try:
            timeout_sec = max(5, min(300, int(timeout)))
        except ValueError:
            timeout_sec = 60
        try:
            result = subprocess.run(
                [sys.executable, str(target)],
                text=True,
                capture_output=True,
                cwd=str(self.workspace_dir),
                timeout=timeout_sec,
            )
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except subprocess.TimeoutExpired:
            return f"TIMEOUT: Python script exceeded {timeout_sec}s limit: {path}"
        except Exception as e:
            return f"Execution failed: {e}"

    def pip_install(self, pkgs: str) -> str:
        return Tools.pip_install(pkgs)

    def apt_install(self, pkgs: str) -> str:
        return Tools.apt_install(pkgs)

    def http(self, method: str, url: str, data: str | None = None, headers: str | None = None) -> str:
        return Tools.http(method, url, data, headers)

    def web_search(self, query: str, num_results: str | int = "5") -> str:
        return Tools.web_search(query, str(num_results))

    def web_fetch(self, url: str, output_format: str = "text", max_chars: str | int = "40000") -> str:
        return Tools.web_fetch(url, output_format=output_format, max_chars=str(max_chars))

    def web_fetch_txt(self, url: str, max_chars: str | int = "40000") -> str:
        return Tools.web_fetch_txt(url, max_chars=str(max_chars))

    def web_fetch_txt2file(self, url: str, out_path: str = "web_page.txt", raw: bool | str = False) -> str:
        ok, target = self._resolve(out_path, "web_fetch_txt2file")
        if not ok:
            return str(target)
        is_raw = raw is True or str(raw).strip().lower() in ("1", "true", "yes")
        return Tools.web_fetch_txt2file(url, str(target), raw=is_raw)

    def skill_search(self, query: str = "") -> str:
        return Tools.skill_search(query)

    def skill_download(self, url_or_name: str) -> str:
        return Tools.skill_download(url_or_name, sandbox_dir=self.workspace_dir)

    def timestamp(self) -> str:
        return Tools.timestamp()


# ==========================================
# LEGACY STATIC TOOLS CLASS (CLI & BACKWARD COMPATIBILITY)
# ==========================================
_DEFAULT_RUNTIME = ToolRuntime(SANDBOX_DIR, strict_read_before_edit=False)


class Tools:
    @staticmethod
    def read(path):
        return _DEFAULT_RUNTIME.read(path)

    @staticmethod
    def read_range(path, start_line=1, end_line=200):
        return _DEFAULT_RUNTIME.read_range(path, start_line, end_line)

    @staticmethod
    def find_files(pattern="*", path=".", max_results=100):
        return _DEFAULT_RUNTIME.find_files(pattern, path, max_results)

    @staticmethod
    def grep_search(pattern, path=".", file_glob="*", max_matches=50):
        return _DEFAULT_RUNTIME.grep_search(pattern, path, file_glob, max_matches)

    @staticmethod
    def git_status():
        return _DEFAULT_RUNTIME.git_status()

    @staticmethod
    def git_diff(path=""):
        return _DEFAULT_RUNTIME.git_diff(path)

    @staticmethod
    def write(path, content):
        return _DEFAULT_RUNTIME.write(path, content)

    @staticmethod
    def list(path="."):
        return _DEFAULT_RUNTIME.list(path)

    @staticmethod
    def append(path, content):
        return _DEFAULT_RUNTIME.append(path, content)

    @staticmethod
    def mkdir(path):
        return _DEFAULT_RUNTIME.mkdir(path)

    @staticmethod
    def edit(path, old, new, occ="unique"):
        return _DEFAULT_RUNTIME.edit(path, old, new, occ)

    @staticmethod
    def run_shell_command(cmd, timeout=60):
        return _DEFAULT_RUNTIME.run_shell_command(cmd, timeout)

    @staticmethod
    def run_shell_script(path, timeout=60):
        return _DEFAULT_RUNTIME.run_shell_script(path, timeout)

    @staticmethod
    def run_python_script(path, timeout=60):
        return _DEFAULT_RUNTIME.run_python_script(path, timeout)

    @staticmethod
    def pip_install(pkgs):
        if ASK_BINARY_EXEC:
            ok, _ = request_user_permission("PIP_INSTALL", f"pip install {pkgs}")
            if not ok:
                return "PERMISSION_DENIED: User rejected pip package installation."
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pip", "install"] + pkgs.split(" "),
                text=True,
                capture_output=True,
                cwd=str(SANDBOX_DIR),
                timeout=120,
            )
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        except Exception as e:
            return f"Install failed: {e}"

    @staticmethod
    def apt_install(pkgs):
        if ASK_SUDO:
            ok, sudo_pw = request_user_permission(
                "SUDO_APT_INSTALL", f"sudo apt-get install -y {pkgs}", requires_sudo=True
            )
            if not ok:
                return "PERMISSION_DENIED: User rejected sudo package installation (apt_install)."
        else:
            sudo_pw = ""
        try:
            if "apt-get" in os.popen("ps -ef").read():
                return "apt_install (apt-get install) cannot be used concurently !"

            prefix = ["sudo", "-S"] if sudo_pw else (["sudo"] if os.geteuid() != 0 else [])
            inp = (sudo_pw + "\n") if sudo_pw else None
            subprocess.run(prefix + ["apt-get", "update"], input=inp, text=True, capture_output=True, timeout=120)
            result = subprocess.run(
                prefix + ["apt-get", "install", "-y"] + pkgs.split(" "),
                input=inp,
                text=True,
                capture_output=True,
                timeout=180,
            )
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        except Exception as e:
            return f"Install failed: {e}"

    @staticmethod
    def http(method, url, data=None, headers=None):
        try:
            if headers:
                try:
                    headers = json.loads(headers) if isinstance(headers, str) else headers
                except json.JSONDecodeError:
                    return "Error: Malformed JSON headers"
            r = requests.request(method, url, data=data, headers=headers, timeout=8)
            return r.text[:200_000]
        except Exception as e:
            return f"HTTP request failed: {e}"

    @staticmethod
    def web_search(query, num_results="5"):
        """Fast web + news search (<1s) using DuckDuckGo Lite POST + Google News RSS fallback."""
        num = int(num_results)
        results = []
        headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}

        # 1. Fast DuckDuckGo Lite POST (~0.7s)
        try:
            from bs4 import BeautifulSoup

            r = requests.post("https://lite.duckduckgo.com/lite/", data={"q": query}, headers=headers, timeout=6)
            if r.status_code == 200:
                soup = BeautifulSoup(r.text, "html.parser")
                links = soup.select("a.result-link")
                snippets = soup.select("td.result-snippet")
                for idx, a in enumerate(links[:num]):
                    title = a.get_text(strip=True)
                    href = a.get("href", "")
                    snip = snippets[idx].get_text(" ", strip=True) if idx < len(snippets) else ""
                    results.append(f"Title: {title}\nSnippet: {snip}\nURL: {href}\n---")
        except Exception:
            pass

        # 2. Google News RSS fallback (zero-dependency regex parser)
        q_low = query.lower()
        if len(results) < 3 or any(
            k in q_low for k in ("news", "headline", "today", "world", "haber", "gündem", "son dakika")
        ):
            try:
                import urllib.parse

                rss_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&hl=en-US&gl=US&ceid=US:en"
                r2 = requests.get(rss_url, headers=headers, timeout=5)
                items = re.findall(
                    r"<item>.*?<title>(.*?)</title>.*?<link>(.*?)</link>.*?<pubDate>(.*?)</pubDate>.*?</item>",
                    r2.text,
                    re.DOTALL,
                )
                for title, link, pub in items[: max(3, num - len(results))]:
                    results.append(f"Title: {title}\nPublished: {pub}\nURL: {link}\n---")
            except Exception:
                pass

        return "\n".join(results[:num]) if results else "No results found"

    @staticmethod
    def web_fetch(url, output_format="text", max_chars="40000"):
        """Fast web/RSS fetch (6s timeout, graceful stdlib HTML strip fallback if bs4 missing)."""
        if ".pdf" in url[-5:].lower():
            return "Error: You should not fetch .pdf urls via web_fetch tool."

        max_chars_int = int(max_chars)
        headers = {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }

        def extract_text(html):
            try:
                from bs4 import BeautifulSoup

                soup = BeautifulSoup(html, "html.parser")
                for script in soup(["script", "style"]):
                    script.decompose()
                text = soup.get_text()
                lines = (line.strip() for line in text.splitlines())
                chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
                return "\n".join(chunk for chunk in chunks if chunk)[:max_chars_int]
            except ImportError:
                cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.I | re.S)
                cleaned = re.sub(r"<[^>]+>", " ", cleaned)
                cleaned = re.sub(r"\s+", " ", cleaned).strip()
                return cleaned[:max_chars_int]

        def extract_markdown(html):
            try:
                import html2text

                h = html2text.HTML2Text()
                h.ignore_links = False
                h.ignore_images = True
                return h.handle(html)[:max_chars_int]
            except ImportError:
                return extract_text(html)

        def process_html(html, fmt):
            if fmt == "html":
                return html[:max_chars_int]
            elif fmt == "markdown":
                return extract_markdown(html)
            return extract_text(html)

        try:
            import httpx

            with httpx.Client(timeout=6.0, follow_redirects=True, headers=headers) as client:
                response = client.get(url)
                response.raise_for_status()
                return process_html(response.text, output_format)
        except Exception as e1:
            try:
                response = requests.get(url, timeout=5.0, headers=headers)
                response.raise_for_status()
                return process_html(response.text, output_format)
            except Exception as e2:
                return f"Fetch failed quickly for {url}: {e1} / {e2}"

    @staticmethod
    def web_fetch_txt2file(url: str, out_path: str = "web_page.txt", raw: bool = False) -> str:
        """Fetch page to file (sandbox-checked)."""
        ok, target = resolve_sandbox_path(out_path, "web_fetch_txt2file")
        if not ok:
            return str(target)
        fmt = "html" if raw else "text"
        content = Tools.web_fetch(url, output_format=fmt)
        if content.startswith("Error") or content.startswith("Fetch failed"):
            return content

        out_str = str(target)
        base, ext = os.path.splitext(out_str)
        while os.path.exists(out_str):
            out_str = f"{base}.{uuid.uuid4().hex}{ext}"

        try:
            os.makedirs(os.path.dirname(out_str) or ".", exist_ok=True)
            with open(out_str, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as e:
            return f"Write failed for {out_str}: {e}"
        return out_str

    @staticmethod
    def web_fetch_txt(url, max_chars="40000"):
        return Tools.web_fetch(url, output_format="text", max_chars=max_chars)

    # ===== VERIFIED WEB SKILL SEARCH & DOWNLOAD =====
    VERIFIED_SKILL_HOSTS = (
        "https://github.com/anthropics/skills",
        "https://raw.githubusercontent.com/anthropics/skills",
        "https://github.com/google-gemini/",
        "https://raw.githubusercontent.com/google-gemini/",
        "https://github.com/google/",
        "https://raw.githubusercontent.com/google/",
        "https://github.com/openai/",
        "https://raw.githubusercontent.com/openai/",
        "https://www.skills.sh",
        "https://skills.sh",
        "https://clawhub.ai",
    )

    @staticmethod
    def skill_search(query: str = ""):
        results = []
        q_lower = query.strip().lower()
        try:
            api_url = "https://api.github.com/repos/anthropics/skills/contents/skills"
            r = requests.get(api_url, headers={"User-Agent": "Minik-Ajan-3.0"}, timeout=15)
            if r.status_code == 200:
                for item in r.json():
                    name = item.get("name", "")
                    if item.get("type") == "dir" and (not q_lower or q_lower in name.lower()):
                        raw_url = f"https://raw.githubusercontent.com/anthropics/skills/main/skills/{name}/SKILL.md"
                        results.append(f"[Claude/Anthropic Official Skill] {name} -> {raw_url}")
        except Exception:
            pass

        if q_lower:
            scoped_q = (
                f'"{query}" SKILL.md (site:github.com/anthropics/skills OR '
                f'site:github.com/google-gemini OR site:github.com/openai OR site:skills.sh)'
            )
            web_res = Tools.web_search(scoped_q, "5")
            if web_res and "No results found" not in web_res:
                results.append("--- Verified Web Search Matches ---\n" + web_res)

        if not results:
            return (
                "No verified skills matched directly. Try calling skill_search with a broader keyword "
                "or empty string '' to list official Claude/Anthropic skills."
            )
        return "\n".join(results[:25])

    @staticmethod
    def skill_download(url_or_name: str, sandbox_dir: Path | None = None):
        work_root = (sandbox_dir or SANDBOX_DIR).resolve()
        target = url_or_name.strip()
        if not target.startswith("http://") and not target.startswith("https://"):
            safe_slug = "".join(c for c in target if c.isalnum() or c in ("-", "_"))
            target_url = f"https://raw.githubusercontent.com/anthropics/skills/main/skills/{safe_slug}/SKILL.md"
            skill_name = safe_slug
        else:
            target_url = target
            if "github.com/" in target_url and "/blob/" in target_url:
                target_url = target_url.replace("https://github.com/", "https://raw.githubusercontent.com/").replace(
                    "/blob/", "/"
                )
            skill_name = Path(target_url).parent.name or "custom_skill"

        if not any(target_url.lower().startswith(prefix) for prefix in Tools.VERIFIED_SKILL_HOSTS):
            return (
                f"SECURITY_BLOCK: '{target_url}' is NOT from a verified skill provider.\n"
                f"Allowed verified sources: Anthropic/Claude (github.com/anthropics/skills), "
                f"Google (github.com/google-gemini), OpenAI (github.com/openai), skills.sh, clawhub.ai."
            )

        try:
            r = requests.get(target_url, headers={"User-Agent": "Minik-Ajan-3.0"}, timeout=20)
            r.raise_for_status()
            content = r.text
        except Exception as e:
            return f"Failed to fetch verified skill from {target_url}: {e}"

        preview = "\n".join(content.splitlines()[:10])
        if ASK_SKILL_DOWNLOAD:
            ok, _ = request_user_permission(
                "SKILL_DOWNLOAD_AND_USE",
                f"Download & use verified skill '{skill_name}' from {target_url}\nPreview:\n{preview}",
                sandbox_dir=work_root,
            )
            if not ok:
                return f"PERMISSION_DENIED: User declined downloading/using skill '{skill_name}'."

        skills_dir = work_root / "SKILLS" / skill_name
        skills_dir.mkdir(parents=True, exist_ok=True)
        out_file = skills_dir / "SKILL.md"
        out_file.write_text(content, encoding="utf-8")
        return f"SKILL_ACTIVATED ({skill_name} -> {out_file}):\n\n{content[:12000]}"

    @staticmethod
    def timestamp():
        return time.strftime("%Y-%m-%d %H:%M:%S")

    @staticmethod
    def pdf_read(path, pages=None):
        try:
            import pdfplumber

            text = []
            with pdfplumber.open(path) as pdf:
                if pages == "all" or pages is None:
                    for p in pdf.pages:
                        t = p.extract_text()
                        if t:
                            text.append(t)
                else:
                    selected = set()
                    for part in str(pages).split(","):
                        part = part.strip()
                        if "-" in part:
                            s, e = part.split("-", 1)
                            selected.update(range(int(s) - 1, int(e)))
                        elif part.isdigit():
                            selected.add(int(part) - 1)
                    for idx, p in enumerate(pdf.pages):
                        if idx in selected:
                            text.append(p.extract_text() or "")
            return "\n".join(text)
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def pdf_write(path, text, title="Document"):
        try:
            from fpdf import FPDF

            pdf = FPDF()
            pdf.add_page()
            pdf.set_font("Arial", size=12)
            for line in text.split("\n"):
                pdf.multi_cell(0, 10, line)
            pdf.output(path)
            return f"Created PDF: {path}"
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def excel_read(path, sheet=None):
        try:
            from openpyxl import load_workbook

            wb = load_workbook(path, data_only=True)
            ws = wb[sheet] if sheet else wb.active
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                return []
            headers = rows[0]
            return [dict(zip(headers, row)) for row in rows[1:]]
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def excel_write(path, data, sheet="Sheet1"):
        try:
            from openpyxl import Workbook

            if isinstance(data, str):
                data = json.loads(data)
            wb = Workbook()
            ws = wb.active
            ws.title = sheet
            if not data:
                return "No data"
            headers = list(data[0].keys())
            ws.append(headers)
            for row in data:
                ws.append([row.get(h) for h in headers])
            wb.save(path)
            return f"Written: {path}"
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def xml_read(path):
        try:
            tree = ET.parse(path)
            root = tree.getroot()

            def elem_to_dict(elem):
                d = {elem.tag: {} if list(elem) else elem.text}
                for child in elem:
                    d[elem.tag].update(elem_to_dict(child))
                return d

            return elem_to_dict(root)
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def xml_write(path, root_tag, data):
        try:
            if isinstance(data, str):
                data = json.loads(data)
            root = ET.Element(root_tag)
            for k, v in data.items():
                child = ET.SubElement(root, k)
                child.text = str(v) if v else ""
            ET.ElementTree(root).write(path)
            return f"Written: {path}"
        except Exception as e:
            return f"Error: {e}"


# ==========================================
# NATIVE OPENROUTER / OPENAI TOOL SCHEMAS (Single Source of Truth)
# ==========================================
def _fn_schema(name: str, description: str, props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": props,
                "required": required or [],
            },
        },
    }


TOOL_SCHEMAS: list[dict[str, Any]] = [
    _fn_schema(
        "read_range",
        "Read a 1-based inclusive line range of a file with line numbers. Always read before editing.",
        {
            "path": {"type": "string", "description": "Relative or absolute file path"},
            "start_line": {"type": "integer", "description": "1-based start line (default 1)"},
            "end_line": {"type": "integer", "description": "1-based inclusive end line (default 200)"},
        },
        ["path"],
    ),
    _fn_schema(
        "read",
        "Read an entire small text file and register its hash for safe editing.",
        {"path": {"type": "string"}},
        ["path"],
    ),
    _fn_schema(
        "edit",
        "Replace exact text in a previously read file. Fails loudly if text is missing or ambiguous; returns unified diff.",
        {
            "path": {"type": "string"},
            "old": {"type": "string", "description": "Exact existing block to replace (include surrounding context)"},
            "new": {"type": "string", "description": "Replacement text"},
            "occurrence": {"type": "string", "description": "'unique' (default, safest), 'all', or integer count"},
        },
        ["path", "old", "new"],
    ),
    _fn_schema(
        "write",
        "Create a new file or overwrite an existing file with full contents.",
        {"path": {"type": "string"}, "content": {"type": "string"}},
        ["path", "content"],
    ),
    _fn_schema(
        "append",
        "Append text to the end of a file.",
        {"path": {"type": "string"}, "content": {"type": "string"}},
        ["path", "content"],
    ),
    _fn_schema(
        "list",
        "List directory entries (folders end with '/').",
        {"path": {"type": "string", "description": "Directory path (default '.')"}},
    ),
    _fn_schema(
        "mkdir",
        "Create a directory (with parents).",
        {"path": {"type": "string"}},
        ["path"],
    ),
    _fn_schema(
        "find_files",
        "Recursively find files matching a glob or substring (skips .git, __pycache__, node_modules, AGENT_RUNS).",
        {
            "pattern": {"type": "string", "description": "Glob like '*.py' or substring"},
            "path": {"type": "string", "description": "Root directory (default '.')"},
            "max_results": {"type": "integer"},
        },
        ["pattern"],
    ),
    _fn_schema(
        "grep_search",
        "Search codebase files with regex or literal pattern, returning file:line: snippet matches.",
        {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "Directory or file (default '.')"},
            "file_glob": {"type": "string", "description": "Filename glob filter (default '*')"},
            "max_matches": {"type": "integer"},
        },
        ["pattern"],
    ),
    _fn_schema("git_status", "Inspect git branch and modified/untracked files in the workspace.", {}),
    _fn_schema(
        "git_diff",
        "Inspect unstaged unified git diff in the workspace (optionally for one file path).",
        {"path": {"type": "string"}},
    ),
    _fn_schema(
        "run_shell_command",
        "Execute a shell command in the workspace (subject to user permission gates).",
        {
            "cmd": {"type": "string"},
            "timeout": {"type": "integer", "description": "Command timeout in seconds (5-300, default 60)"},
        },
        ["cmd"],
    ),
    _fn_schema(
        "run_python_script",
        "Execute a Python script inside the workspace and return stdout/stderr/return code.",
        {"path": {"type": "string"}, "timeout": {"type": "integer"}},
        ["path"],
    ),
    _fn_schema(
        "web_search",
        "Search web/news for current technical info or docs.",
        {"query": {"type": "string"}, "num_results": {"type": "string"}},
        ["query"],
    ),
    _fn_schema(
        "web_fetch_txt",
        "Fetch clean text content from a URL.",
        {"url": {"type": "string"}, "max_chars": {"type": "string"}},
        ["url"],
    ),
    _fn_schema(
        "skill_search",
        "Search verified remote skill repositories (Anthropic, Google, OpenAI) for SKILL.md files.",
        {"query": {"type": "string"}},
    ),
    _fn_schema(
        "skill_download",
        "Download a verified SKILL.md into SKILLS/ (asks user permission first).",
        {"url_or_name": {"type": "string"}},
        ["url_or_name"],
    ),
    _fn_schema("timestamp", "Return current local date and time.", {}),
    _fn_schema(
        "finish",
        "Signal task completion. Triggers mechanical verification (syntax/diff/audit) before exiting.",
        {"summary": {"type": "string", "description": "Concise grounded summary of what was verified and completed"}},
        ["summary"],
    ),
]


if __name__ == "__main__":
    t = Tools()
    try:
        attr = sys.argv[1]
        fn = getattr(t, attr)
        print(fn(*sys.argv[2:]))
    except Exception as e:
        print(f"Error: {e}")
