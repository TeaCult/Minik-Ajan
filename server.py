"""
Minik-Ajan v3 Web Control Center (server.py)
--------------------------------------------
Python stdlib HTTP/SSE server serving the browser interface from web/index.html.
  - Salted PBKDF2-HMAC-SHA256 user login/register + signed HttpOnly cookie auth
  - Per-user isolated chat threads (SESSIONS/users/<user>/chats/) & persistent cross-chat MEMORY.md
  - Spacious full-height chat window (slim 1-line title strip; all controls organized in left sidebar Settings)
  - Live Auto-Compact Context Window Limit control (tokens) + context-fill indicator
  - Docker-default / Folder mode, Plan / Edit mode, Auto / Ask / Strict permissions, clickable /slash bar
"""

from __future__ import annotations

import atexit
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from simple_robust_tools import ACCESS_MODES, PermissionQueue, command_env, redact_secrets  # noqa: E402
from wrapper import AgentSession  # noqa: E402
from internal_tools.markdown import browser_event  # noqa: E402

PORT = int(os.getenv("MINIK_PORT", "8080"))
SESSIONS_ROOT = _HERE / "SESSIONS"
USERS_ROOT = SESSIONS_ROOT / "users"
USERS_DB = SESSIONS_ROOT / "users.json"
SECRET_FILE = SESSIONS_ROOT / ".auth_secret"
RUNS_ROOT = _HERE / "AGENT_RUNS"
for _d in (SESSIONS_ROOT, USERS_ROOT, RUNS_ROOT):
    if _d.resolve() != _d:
        raise ValueError("Server storage directories must not be symlinks.")
    _d.mkdir(parents=True, exist_ok=True)

_SID_RE = re.compile(r"^chat_[0-9a-f]{8}$")
_USER_RE = re.compile(r"^[a-zA-Z0-9_-]{2,32}$")
_AUTH_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_SESSIONS: dict[str, AgentSession] = {}
_WORKERS: dict[str, threading.Thread] = {}
_STOPPING: set[str] = set()


class PolicyError(ValueError):
    """The web server cannot authorize this operation."""


@dataclass(frozen=True)
class WebPolicy:
    host: str
    projects: tuple[Path, ...]

    @classmethod
    def from_env(cls) -> WebPolicy:
        host = os.getenv("MINIK_HOST", "127.0.0.1").strip()
        if host == "localhost":
            host = "127.0.0.1"
        try:
            address = ipaddress.IPv4Address(host)
        except ValueError as exc:
            raise PolicyError("MINIK_HOST must be localhost or an IPv4 address.") from exc
        if not address.is_loopback and os.getenv("MINIK_ALLOW_LAN") != "1":
            raise PolicyError("Non-loopback binding requires MINIK_ALLOW_LAN=1.")
        projects = []
        for value in os.getenv("MINIK_ALLOWED_WORKSPACE_ROOTS", "").split(os.pathsep):
            if not value.strip():
                continue
            project = Path(value.strip()).expanduser()
            if not project.is_absolute() or not project.is_dir():
                raise PolicyError("Approved projects must be existing absolute directories.")
            project = project.resolve(strict=True)
            if project == project.parent or project == Path.home().resolve():
                raise PolicyError("Choose a project folder instead of the filesystem root or home directory.")
            if any(project.is_relative_to(root) or root.is_relative_to(project) for root in (SESSIONS_ROOT, RUNS_ROOT)):
                raise PolicyError("Project folders must exclude server storage and automatic workspaces.")
            if project not in projects:
                projects.append(project)
        return cls(str(address), tuple(projects))

    def can_register(self, client: str, users: dict[str, Any]) -> bool:
        return not users and ipaddress.ip_address(client).is_loopback

    @staticmethod
    def _prepare_run(fresh: Path, resolved: Path, create: bool, supplied: bool) -> None:
        # Only the server can allocate a new run. Reject symlinks and client-selected run paths.
        if resolved != fresh or (create and supplied):
            raise PolicyError("Invalid automatic workspace.")
        if create:
            fresh.mkdir(parents=True, exist_ok=False)

    def workspace(self, username: str, sid: str, value: str = "", *, create: bool = False) -> Path:
        """Only the session's own run directory or an explicitly approved project is usable."""
        if not _USER_RE.fullmatch(username) or not _SID_RE.fullmatch(sid):
            raise PolicyError("Invalid workspace owner or session.")
        if not isinstance(value, str):
            raise PolicyError("Invalid workspace.")
        fresh = RUNS_ROOT / username / sid
        try:
            requested = Path(value).expanduser() if value else fresh
            if not requested.is_absolute():
                raise PolicyError("Select an approved project or a fresh workspace.")
            path = requested.resolve()
            if requested == fresh:
                self._prepare_run(fresh, path, create, bool(value))
            elif path not in self.projects or requested != path:
                raise PolicyError("Workspace is outside the approved projects.")
            if not path.is_dir() or path.resolve(strict=True) != path:
                raise PolicyError("Workspace is unavailable or has changed.")
            return path
        except PolicyError:
            raise
        except (OSError, RuntimeError, ValueError) as exc:
            raise PolicyError("Workspace is unavailable.") from exc


POLICY = WebPolicy.from_env()
HOST = POLICY.host


def _get_auth_secret() -> bytes:
    if SECRET_FILE.is_symlink():
        raise PolicyError("Invalid authentication secret path.")
    if SECRET_FILE.exists():
        return SECRET_FILE.read_bytes().strip()
    sec = secrets.token_hex(32).encode("ascii")
    SECRET_FILE.write_bytes(sec)
    os.chmod(SECRET_FILE, 0o600)
    return sec


_AUTH_SECRET = _get_auth_secret()


def _hash_pw(password: str, salt_hex: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 200_000)
    return dk.hex()


def _load_users() -> dict[str, dict[str, str]]:
    if USERS_DB.is_symlink():
        raise PolicyError("Invalid account database.")
    if not USERS_DB.exists():
        return {}
    try:
        db = json.loads(USERS_DB.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PolicyError("Account database unavailable.") from exc
    if not isinstance(db, dict):
        raise PolicyError("Invalid account database.")
    return db


def _save_users(db: dict[str, dict[str, str]]) -> None:
    temp = USERS_DB.with_name(f".users-{uuid.uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8") as out:
            os.chmod(temp, 0o600)
            json.dump(db, out, indent=2)
        os.replace(temp, USERS_DB)
    finally:
        temp.unlink(missing_ok=True)


def _sign_token(username: str) -> str:
    exp = int(time.time()) + 86400 * 14
    payload = f"{username}:{exp}"
    sig = hmac.new(_AUTH_SECRET, payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def _verify_token(token: str) -> str | None:
    parts = (token or "").split(":")
    if len(parts) != 3:
        return None
    user, exp_s, sig = parts
    if not _USER_RE.fullmatch(user):
        return None
    try:
        if int(exp_s) < int(time.time()):
            return None
    except ValueError:
        return None
    expected = hmac.new(_AUTH_SECRET, f"{user}:{exp_s}".encode("utf-8"), hashlib.sha256).hexdigest()
    return user if hmac.compare_digest(sig, expected) else None


def _user_dir(username: str) -> Path:
    d = USERS_ROOT / username
    if not _USER_RE.fullmatch(username) or (d / "chats").resolve() != d / "chats":
        raise PolicyError("Invalid user directory.")
    (d / "chats").mkdir(parents=True, exist_ok=True)
    return d


def _user_memory_path(username: str) -> Path:
    return _user_dir(username) / "MEMORY.md"


def _valid_user_sid(username: str, sid: str) -> Path | None:
    if not _SID_RE.fullmatch(sid or ""):
        return None
    chats_dir = _user_dir(username) / "chats"
    p = chats_dir / sid
    return p if p.resolve() == p else None


def _cache_key(username: str, sid: str) -> str:
    return f"{username}:{sid}"


def _session_state(username: str, sid: str, sdir: Path) -> tuple[dict[str, Any], Path]:
    """Validate persisted state before opening a workspace, including cached sessions."""
    state_file = sdir / "session_state.json"
    try:
        if state_file.is_symlink():
            raise PolicyError("Invalid session state.")
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PolicyError("Session state unavailable.") from exc
    if not isinstance(state, dict) or state.get("id", sid) != sid:
        raise PolicyError("Invalid session state.")
    saved = state.get("workspace_dir", "")
    if isinstance(saved, str) and saved and not Path(saved).is_absolute():
        # Only persisted paths can be relative. Client requests still go through
        # the absolute-path policy, including ownership and symlink checks.
        if ".." in Path(saved).parts or saved != str(Path(saved)):
            raise PolicyError("Invalid saved workspace.")
        saved = str(_HERE / saved)
    workspace = POLICY.workspace(username, sid, saved)
    state["workspace_dir"] = str(workspace)
    return state, workspace


def _open_session(username: str, sid: str, ws: Path, **options) -> AgentSession:
    return AgentSession(
        workspace_dir=ws, session_dir=_user_dir(username) / "chats" / sid, session_id=sid,
        user_id=username, memory_file=_user_memory_path(username), permissions=PermissionQueue(),
        **options,
    )


def _get_session(username: str, sid: str) -> AgentSession | None:
    sdir = _valid_user_sid(username, sid)
    if not sdir or not sdir.exists():
        return None
    ck = _cache_key(username, sid)
    with _CACHE_LOCK:
        if ck in _STOPPING or not sdir.exists():
            return None
        _, ws = _session_state(username, sid, sdir)
        if ck in _SESSIONS:
            sess = _SESSIONS[ck]
            if sess.workspace_dir != ws:
                raise PolicyError("Session workspace has changed.")
            return sess
        sess = _open_session(username, sid, ws)
        _SESSIONS[ck] = sess
        return sess


def _create_session(username: str, payload: dict[str, Any], history: list[dict] | None = None) -> dict[str, Any]:
    sid = f"chat_{uuid.uuid4().hex[:8]}"
    sdir = _user_dir(username) / "chats" / sid
    ws = POLICY.workspace(username, sid, payload.get("workspace", ""), create=True)
    scope = payload.get("access_scope", "workspace")
    if scope not in ACCESS_MODES:
        raise PolicyError("Invalid access scope.")
    try:
        ctx_lim = max(2000, min(250_000, int(payload.get("context_limit_tokens") or 25_000)))
        m_steps = AgentSession.parse_max_steps(payload.get("max_steps", 25))
    except (TypeError, ValueError, OverflowError) as exc:
        raise PolicyError("Invalid context or step limit.") from exc
    sess = _open_session(
        username, sid, ws,
        execution_mode=str(payload.get("execution_mode") or "docker").lower(),
        agent_mode=str(payload.get("agent_mode") or "edit").lower(),
        permission_policy=str(payload.get("permission_policy") or "auto").lower(),
        access_scope=scope, title=str(payload.get("title") or "New Chat")[:48],
        context_limit_tokens=ctx_lim, max_steps=m_steps,
        budget_enabled=payload.get("budget_enabled"), budget_override_s=payload.get("budget_override_s"),
        swarm_mode=payload.get("swarm_mode"),
        provider=payload.get("provider", "") if history else "",
        model=payload.get("model", "") if history else "",
        worker_model=payload.get("worker_model", "") if history else "",
    )
    if history:
        # Restore the visible dialogue without replaying any tool calls.
        sess._refresh_system_message()
        for event in history:
            if event["type"] in ("user", "assistant"):
                sess.messages.append({"role": event["type"], "content": event["text"]})
            elif event["type"] == "slash" and event["text"].startswith("Started fresh conversation thread"):
                del sess.messages[1:]
        sess._save_state()
        with (sdir / "events.jsonl").open("x", encoding="utf-8") as log:
            for event in history:
                log.write(json.dumps(event, ensure_ascii=False) + "\n")
    ck = _cache_key(username, sid)
    with _CACHE_LOCK:
        _SESSIONS[ck] = sess
    return _session_state(username, sid, sdir)[0]


def _list_sessions(username: str) -> list[dict[str, Any]]:
    chats_dir = _user_dir(username) / "chats"
    items: list[dict[str, Any]] = []
    for d in chats_dir.iterdir():
        if d.is_symlink() or not d.is_dir() or not _SID_RE.fullmatch(d.name):
            continue
        sp = d / "session_state.json"
        if sp.exists():
            try:
                st, _ = _session_state(username, d.name, d)
                ck = _cache_key(username, d.name)
                with _CACHE_LOCK:
                    live = _SESSIONS.get(ck)
                if st.get("status") == "running" and (live is None or live.status != "running"):
                    st["status"] = "idle"
                items.append(st)
            except PolicyError:
                items.append({"id": d.name, "title": "Unavailable workspace", "status": "unavailable"})
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return items


def _read_events(sdir: Path, limit: int | None = 300) -> tuple[list[dict[str, Any]], int]:
    """Use the same line numbers for historical events, live events and edits."""
    from collections import deque

    recent = deque(maxlen=limit)
    count = 0
    try:
        with (sdir / "events.jsonl").open("rb") as log:
            for line in log:
                if not line.endswith(b"\n"):
                    break
                count += 1
                recent.append((count, line))
    except FileNotFoundError:
        pass
    events = []
    for number, line in recent:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            event["event_id"] = number
            events.append(browser_event(event) if limit is not None else event)
    return events, count


def _branch_session(user: str, sid: str, directory: Path, body: dict) -> dict:
    """Fork an idle chat at a visible message, using a fresh workspace."""
    text = body.get("text")
    number = body.get("event_id")
    if not isinstance(text, str) or not text.strip() or type(number) is not int:
        raise PolicyError("Choose a message and enter its replacement.")
    with _CACHE_LOCK:
        key = _cache_key(user, sid)
        if key in _WORKERS or key in _STOPPING:
            raise PolicyError("Wait for the current turn to finish before editing.")
        state, _ = _session_state(user, sid, directory)
        events, _ = _read_events(directory, limit=None)
    history = [event for event in events if event["event_id"] <= number]
    if not history or history[-1]["event_id"] != number or history[-1].get("type") not in ("user", "assistant"):
        raise PolicyError("Select a user message or main agent reply.")
    target = history[-1]
    if target.get("meta", {}).get("steering"):
        raise PolicyError("Select a regular message.")
    target.update(text=text, meta={"edited": True})
    for event in history:
        event.pop("event_id")
    settings = {
        name: state[name] for name in (
            "execution_mode", "agent_mode", "max_steps", "context_limit_tokens",
            "budget_enabled", "budget_override_s", "swarm_mode", "provider", "model", "worker_model",
        ) if name in state
    }
    settings["title"] = "Edit · " + state.get("title", sid)
    return _create_session(user, settings, history)


def _event_offset(value: str) -> int:
    try:
        return max(0, int(value))
    except ValueError:
        return 0


def _git_diff_safe(ws: Path) -> str:
    try:
        git_dir = ws / ".git"
        if git_dir.is_symlink():
            return "(outside workspace)"
        if not git_dir.is_dir():
            return "(not a standalone git repo)"
        r = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "diff", "--no-ext-diff", "--no-textconv"], cwd=str(ws),
            text=True, capture_output=True, timeout=5, env=command_env(),
        )
        return (redact_secrets(r.stdout)[0].strip()[:12000] or "(no unstaged git diff)") if r.returncode == 0 else "(not a git repo)"
    except Exception:
        return "(git unavailable)"


def _steer_turn(sess: AgentSession, text: str) -> dict[str, bool]:
    """Apply live controls locally and send ordinary steering to the agent."""
    command, *args = text.lower().split()
    name = command.removeprefix("/")
    if command.startswith("/") and sess._ALIASES.get(name, name) == "meta-cog" and args in (["on"], ["off"]):
        sess._set_switch("meta-cog", args[0])
        return {"ok": True, "applied": True}
    if command in ("/access", "/permissions", "/docker", "/folder", "/steps", "/budget", "/model"):
        return {"ok": False, "busy": True}
    sess.enqueue_user_message(text)
    return {"ok": True, "injected": True}


def _queue_turn(key: str, sess: AgentSession, text: str) -> dict[str, bool] | None:
    def worker() -> None:
        current = text
        try:
            while current:
                sess._send(current)
                with _CACHE_LOCK:
                    leftover = []
                    while not sess._inbox.empty():
                        leftover.append(sess._inbox.get_nowait())
                    if not leftover or sess._stop_event.is_set():
                        _WORKERS.pop(key, None)
                        return
                    current = "\n\n".join(leftover)
        finally:
            with _CACHE_LOCK:
                if _WORKERS.get(key) is threading.current_thread():
                    _WORKERS.pop(key)

    with _CACHE_LOCK:
        if key in _STOPPING or _SESSIONS.get(key) is not sess:
            return None
        if key in _WORKERS:
            return _steer_turn(sess, text)
        sess._stop_event.clear()
        thread = threading.Thread(target=worker, daemon=True)
        _WORKERS[key] = thread
        try:
            thread.start()
        except Exception:
            _WORKERS.pop(key)
            raise
        return {"ok": True, "queued": True}


def _stop_session(key: str, *, delete: Path | None = None) -> bool | None:
    """Block new work until the running turn has finished saving its state."""
    with _CACHE_LOCK:
        if key in _STOPPING:
            return None
        _STOPPING.add(key)
        worker = _WORKERS.get(key)
        sess = _SESSIONS.get(key)
    try:
        if sess:
            sess.request_stop()
        if worker:
            worker.join()
        if sess:
            sess.close()
            if sess.runtime.container_name:
                raise OSError("Docker cleanup incomplete. Retry after the daemon is available.")
        if delete is not None:
            if delete.exists():
                shutil.rmtree(delete)
            with _CACHE_LOCK:
                _SESSIONS.pop(key, None)
        return worker is not None
    finally:
        with _CACHE_LOCK:
            _STOPPING.discard(key)


def _cleanup_all() -> None:
    with _CACHE_LOCK:
        keys = list(_SESSIONS)
    for key in keys:
        try:
            _stop_session(key)
        except OSError as exc:
            print(exc, file=sys.stderr)


atexit.register(_cleanup_all)


HTML_UI = (_HERE / "web" / "index.html").read_text(encoding="utf-8")


class MinikHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send_json(self, obj: Any, status: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        try:
            n = int(self.headers.get("Content-Length", "0"))
            if n <= 0 or n > 1_000_000:
                return {}
            body = json.loads(self.rfile.read(n).decode("utf-8"))
            return body if isinstance(body, dict) else {}
        except Exception:
            return {}

    def _current_user(self) -> str | None:
        raw = self.headers.get("Cookie", "")
        if not raw:
            return None
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return None
        m = c.get("minik_auth")
        return _verify_token(m.value) if m else None

    def _profile(self, user: str) -> dict[str, Any]:
        return {"username": user, "projects": [str(path) for path in POLICY.projects]}

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            raw = HTML_UI.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        if path == "/api/auth/status":
            try:
                with _AUTH_LOCK:
                    registration_open = POLICY.can_register(self.client_address[0], _load_users())
            except PolicyError as exc:
                return self._send_json({"error": str(exc)}, 503)
            return self._send_json({"registration_open": registration_open})

        user = self._current_user()
        if not user:
            return self._send_json({"error": "authentication required"}, 401)
        if path == "/api/me":
            return self._send_json(self._profile(user))
        if path == "/api/memory":
            memory = _user_memory_path(user)
            text = memory.read_text(encoding="utf-8") if memory.exists() else ""
            return self._send_json({"username": user, "memory": text})
        if path == "/api/models":
            from internal_tools.commands import command_names
            from internal_tools.models import model_catalog

            return self._send_json({"models": model_catalog(), "commands": command_names()})
        if path == "/api/sessions":
            return self._send_json(_list_sessions(user))
        match = re.fullmatch(r"/api/sessions/(chat_[0-9a-f]{8})(?:/(stream|payload|transcript))?", path)
        if not match:
            return self._send_json({"error": "not found"}, 404)
        return self._get_chat(user, *match.groups(), urllib.parse.parse_qs(parsed.query))

    def _get_chat(self, user: str, sid: str, action: str | None, query: dict) -> None:
        directory = _valid_user_sid(user, sid)
        if not directory or not directory.exists():
            return self._send_json({"error": "session not found"}, 404)
        try:
            state, workspace = _session_state(user, sid, directory)
        except PolicyError as exc:
            return self._send_json({"error": str(exc)}, 403)
        if action == "transcript":
            events, _ = _read_events(directory, limit=None)
            return self._send_json({"events": events})
        if action == "payload":
            return self._send_archive(sid, workspace / "PAYLOAD.zip")
        if action == "stream":
            # A reconnect resumes after the last event the browser actually received.
            offset = self.headers.get("Last-Event-ID") or query.get("offset", ["0"])[0]
            return self._stream_events(directory / "events.jsonl", _event_offset(offset))

        with _CACHE_LOCK:
            session = _SESSIONS.get(_cache_key(user, sid))
            pending = session.runtime.control.permissions.pending() if session else None
        response = {"state": state, "pending_permission": pending}
        if query.get("meta_only") != ["1"]:
            response["events"], response["total_events"] = _read_events(directory)
        if query.get("diff") != ["0"]:
            response["git_diff"] = _git_diff_safe(workspace)
        return self._send_json(response)

    def _send_archive(self, sid: str, path: Path) -> None:
        if path.is_symlink():
            return self._send_json({"error": "Invalid archive path."}, 403)
        if not path.is_file():
            return self._send_json({"error": "PAYLOAD.zip not generated yet (click Pack ZIP or run /pack)"}, 404)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            archive = os.fdopen(os.open(path, flags), "rb")
        except OSError:
            return self._send_json({"error": "Archive unavailable."}, 403)
        with archive:
            info = os.fstat(archive.fileno())
            if not stat.S_ISREG(info.st_mode):
                return self._send_json({"error": "Invalid archive."}, 403)
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{sid}_PAYLOAD.zip"')
            self.send_header("Content-Length", str(info.st_size))
            self.end_headers()
            shutil.copyfileobj(archive, self.wfile, length=65536)

    def _send_events(self, log, sent: int, offset: int) -> int:
        while True:
            start = log.tell()
            line = log.readline()
            if not line.endswith(b"\n"):
                # The writer may still be appending a JSON record. Retry from its start.
                log.seek(start)
                return sent
            sent += 1
            if sent <= offset:
                continue
            try:
                event = browser_event(json.loads(line))
            except ValueError:
                continue
            event["event_id"] = sent
            data = json.dumps(event, ensure_ascii=False).encode("utf-8")
            self.wfile.write(f"id: {sent}\ndata: ".encode() + data + b"\n\n")

    def _stream_events(self, path: Path, offset: int) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        log = None
        sent = 0
        try:
            for tick in range(1200):
                if not path.parent.exists():
                    break
                if log is None and path.exists():
                    log = path.open("rb")
                if log is not None:
                    sent = self._send_events(log, sent, offset)
                    offset = min(offset, sent)
                if tick % 30 == 0:
                    self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, FileNotFoundError):
            pass
        finally:
            if log:
                log.close()

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        body = self._read_json()
        if path in ("/api/auth/register", "/api/auth/login"):
            return self._authenticate(body, register=path.endswith("/register"))
        if path == "/api/auth/logout":
            return self._send_json({"ok": True}, 200, {"Set-Cookie": "minik_auth=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"})

        user = self._current_user()
        if not user:
            return self._send_json({"error": "authentication required"}, 401)
        if path == "/api/sessions":
            try:
                return self._send_json(_create_session(user, body), 201)
            except PolicyError as exc:
                return self._send_json({"error": str(exc)}, 403)

        match = re.fullmatch(r"/api/sessions/(chat_[0-9a-f]{8})/(send|permission|stop|branch)", path)
        if not match:
            return self._send_json({"error": "not found"}, 404)
        sid, action = match.groups()
        directory = _valid_user_sid(user, sid)
        if not directory or not directory.exists():
            return self._send_json({"error": "session not found"}, 404)
        if action == "branch":
            return self._edit_chat(user, sid, directory, body)
        if action == "permission":
            return self._answer_permission(user, sid, directory, body)
        return self._send_turn(user, sid, action, body)

    def _edit_chat(self, user: str, sid: str, directory: Path, body: dict) -> None:
        try:
            return self._send_json(_branch_session(user, sid, directory, body), 201)
        except PolicyError as exc:
            return self._send_json({"error": str(exc)}, 409)

    def _authenticate(self, body: dict, *, register: bool) -> None:
        uname = str(body.get("username") or "").strip()
        pw = str(body.get("password") or "")
        if not _USER_RE.fullmatch(uname):
            return self._send_json({"error": "Username must be 2-32 chars (letters, digits, _ or -)."}, 400)
        if len(pw) < 4:
            return self._send_json({"error": "Password must be at least 4 characters."}, 400)
        # Registration, including the first-owner check, is one locked operation.
        with _AUTH_LOCK:
            try:
                db = _load_users()
            except PolicyError as exc:
                return self._send_json({"error": str(exc)}, 503)
            if register:
                if not POLICY.can_register(self.client_address[0], db):
                    return self._send_json({"error": "Registration is only available to the first local owner."}, 403)
                salt = secrets.token_hex(16)
                db[uname] = {"salt": salt, "hash": _hash_pw(pw, salt), "created_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
                _save_users(db)
                _user_dir(uname)
            else:
                rec = db.get(uname)
                if not rec or not hmac.compare_digest(_hash_pw(pw, rec["salt"]), rec["hash"]):
                    return self._send_json({"error": "Invalid username or password."}, 401)
        tok = _sign_token(uname)
        return self._send_json(
            self._profile(uname),
            200,
            {"Set-Cookie": f"minik_auth={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=1209600"},
        )

    def _answer_permission(self, user: str, sid: str, sdir: Path, body: dict) -> None:
        try:
            _session_state(user, sid, sdir)
        except PolicyError as exc:
            return self._send_json({"error": str(exc)}, 403)
        with _CACHE_LOCK:
            session = _SESSIONS.get(_cache_key(user, sid))
            accepted = session and session.runtime.control.permissions.respond(
                body.get("id"), body.get("allow") is True, str(body.get("sudo_password") or ""),
            )
        if not accepted:
            return self._send_json({"error": "Permission request expired or changed."}, 409)
        return self._send_json({"ok": True})

    def _send_turn(self, user: str, sid: str, action: str, body: dict) -> None:
        key = _cache_key(user, sid)
        text = str(body.get("text") or "").strip()
        if action == "stop" or text.lower() in ("/stop", "/cancel", "/abort"):
            try:
                was_running = _stop_session(key)
            except OSError as exc:
                return self._send_json({"error": str(exc)}, 500)
            if was_running is None:
                return self._send_json({"error": "session is stopping"}, 409)
            return self._send_json({"ok": True, "stopped": True, "was_running": was_running})
        if not text:
            return self._send_json({"error": "empty text"}, 400)
        try:
            sess = _get_session(user, sid)
        except PolicyError as exc:
            return self._send_json({"error": str(exc)}, 403)
        result = _queue_turn(key, sess, text) if sess else None
        if result is None:
            return self._send_json({"error": "session unavailable"}, 409)
        return self._send_json(result, 409 if result.get("busy") else 200)

    def do_PUT(self) -> None:
        user = self._current_user()
        if not user:
            return self._send_json({"error": "authentication required"}, 401)
        if urllib.parse.urlparse(self.path).path == "/api/memory":
            body = self._read_json()
            mem = str(body.get("memory") or "")[:32000]
            _user_memory_path(user).write_text(mem, encoding="utf-8")
            # Refresh active sessions for this user so updated memory takes effect immediately
            with _CACHE_LOCK:
                for ck, sess in _SESSIONS.items():
                    if ck.startswith(f"{user}:"):
                        sess._refresh_system_message()
            return self._send_json({"ok": True})
        self._send_json({"error": "not found"}, 404)

    def do_DELETE(self) -> None:
        user = self._current_user()
        if not user:
            return self._send_json({"error": "authentication required"}, 401)
        m = re.match(r"^/api/sessions/(chat_[0-9a-f]{8})$", urllib.parse.urlparse(self.path).path)
        if not m:
            return self._send_json({"error": "invalid session id"}, 400)
        sid = m.group(1)
        sdir = _valid_user_sid(user, sid)
        if not sdir or not sdir.exists():
            return self._send_json({"error": "session not found"}, 404)
        try:
            if _stop_session(_cache_key(user, sid), delete=sdir) is None:
                return self._send_json({"error": "session is stopping"}, 409)
        except OSError as exc:
            return self._send_json({"error": str(exc)}, 500)
        return self._send_json({"deleted": sid})


def main() -> None:
    if not ipaddress.ip_address(HOST).is_loopback:
        print("LAN access enabled. Anyone with an account can run commands on this host.", file=sys.stderr)
    srv = ThreadingHTTPServer((HOST, PORT), MinikHandler)
    print(f"🚀 Minik-Ajan v3 Web Control Center listening on http://{HOST}:{PORT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _cleanup_all()
        srv.server_close()


if __name__ == "__main__":
    main()
