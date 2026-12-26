"""
Minik-Ajan v3 Web Control Center (server.py)
--------------------------------------------
Monolithic, Python 3.14-safe stdlib HTTP/SSE server + spacious Antigravity-style UI:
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
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from wrapper import AgentSession  # noqa: E402

HOST = os.getenv("MINIK_HOST", "0.0.0.0")
PORT = int(os.getenv("MINIK_PORT", "8080"))
SESSIONS_ROOT = (_HERE / "SESSIONS").resolve()
USERS_ROOT = (SESSIONS_ROOT / "users").resolve()
USERS_DB = (SESSIONS_ROOT / "users.json").resolve()
SECRET_FILE = (SESSIONS_ROOT / ".auth_secret").resolve()
RUNS_ROOT = (_HERE / "AGENT_RUNS").resolve()
for _d in (SESSIONS_ROOT, USERS_ROOT, RUNS_ROOT):
    _d.mkdir(parents=True, exist_ok=True)

_SID_RE = re.compile(r"^chat_[0-9a-f]{8}$")
_USER_RE = re.compile(r"^[a-zA-Z0-9_-]{2,32}$")
_AUTH_LOCK = threading.Lock()
_CACHE_LOCK = threading.Lock()
_SESSIONS: dict[str, AgentSession] = {}
_SESSION_LOCKS: dict[str, threading.Lock] = {}


def _get_auth_secret() -> bytes:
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
    if not USERS_DB.exists():
        return {}
    try:
        return json.loads(USERS_DB.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_users(db: dict[str, dict[str, str]]) -> None:
    USERS_DB.write_text(json.dumps(db, indent=2), encoding="utf-8")
    os.chmod(USERS_DB, 0o600)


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
    if not _USER_RE.match(user):
        return None
    try:
        if int(exp_s) < int(time.time()):
            return None
    except ValueError:
        return None
    expected = hmac.new(_AUTH_SECRET, f"{user}:{exp_s}".encode("utf-8"), hashlib.sha256).hexdigest()
    return user if hmac.compare_digest(sig, expected) else None


def _user_dir(username: str) -> Path:
    d = (USERS_ROOT / username).resolve()
    assert USERS_ROOT in d.parents
    (d / "chats").mkdir(parents=True, exist_ok=True)
    return d


def _user_memory_path(username: str) -> Path:
    return _user_dir(username) / "MEMORY.md"


def _valid_user_sid(username: str, sid: str) -> Path | None:
    if not _SID_RE.match(sid or ""):
        return None
    chats_dir = _user_dir(username) / "chats"
    p = (chats_dir / sid).resolve()
    return p if chats_dir in p.parents else None


def _cache_key(username: str, sid: str) -> str:
    return f"{username}:{sid}"


def _get_session(username: str, sid: str) -> AgentSession | None:
    sdir = _valid_user_sid(username, sid)
    if not sdir or not sdir.exists():
        return None
    ck = _cache_key(username, sid)
    with _CACHE_LOCK:
        if ck in _SESSIONS:
            return _SESSIONS[ck]
        sp = sdir / "session_state.json"
        st = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
        ws = Path(st.get("workspace_dir") or (RUNS_ROOT / username / sid)).resolve()
        os.environ["INTERACTIVE_TTY"] = "0"
        sess = AgentSession(
            workspace_dir=ws,
            session_dir=sdir,
            session_id=sid,
            execution_mode=st.get("execution_mode", "docker"),
            agent_mode=st.get("agent_mode", "edit"),
            permission_policy=st.get("permission_policy", "auto"),
            title=st.get("title", "New Chat"),
            user_id=username,
            memory_file=_user_memory_path(username),
            context_limit_tokens=int(st.get("context_limit_tokens") or 25_000),
            max_steps=int(st.get("max_steps") or 25),
        )
        _SESSIONS[ck] = sess
        _SESSION_LOCKS.setdefault(ck, threading.Lock())
        return sess


def _create_session(username: str, payload: dict[str, Any]) -> dict[str, Any]:
    sid = f"chat_{uuid.uuid4().hex[:8]}"
    sdir = _user_dir(username) / "chats" / sid
    raw_ws = str(payload.get("workspace") or "").strip()
    ws = Path(raw_ws).expanduser().resolve() if raw_ws else (RUNS_ROOT / username / sid).resolve()
    ws.mkdir(parents=True, exist_ok=True)
    exec_mode = str(payload.get("execution_mode") or "docker").lower()
    agent_mode = str(payload.get("agent_mode") or "edit").lower()
    perm = str(payload.get("permission_policy") or "auto").lower()
    ctx_lim = max(2000, min(250_000, int(payload.get("context_limit_tokens") or 25_000)))
    m_steps = max(3, min(200, int(payload.get("max_steps") or 25)))
    os.environ["INTERACTIVE_TTY"] = "0"
    sess = AgentSession(
        workspace_dir=ws,
        session_dir=sdir,
        session_id=sid,
        execution_mode=exec_mode if exec_mode in ("docker", "folder") else "docker",
        agent_mode=agent_mode if agent_mode in ("edit", "plan") else "edit",
        permission_policy=perm if perm in ("auto", "ask", "strict") else "auto",
        title=str(payload.get("title") or "New Chat")[:48],
        user_id=username,
        memory_file=_user_memory_path(username),
        context_limit_tokens=ctx_lim,
        max_steps=m_steps,
    )
    ck = _cache_key(username, sid)
    with _CACHE_LOCK:
        _SESSIONS[ck] = sess
        _SESSION_LOCKS[ck] = threading.Lock()
    return json.loads((sdir / "session_state.json").read_text(encoding="utf-8"))


def _list_sessions(username: str) -> list[dict[str, Any]]:
    chats_dir = _user_dir(username) / "chats"
    items: list[dict[str, Any]] = []
    for d in chats_dir.iterdir():
        if not d.is_dir() or not _SID_RE.match(d.name):
            continue
        sp = d / "session_state.json"
        if sp.exists():
            try:
                st = json.loads(sp.read_text(encoding="utf-8"))
                ck = _cache_key(username, d.name)
                with _CACHE_LOCK:
                    live = _SESSIONS.get(ck)
                if st.get("status") == "running" and (live is None or live.status != "running"):
                    st["status"] = "idle"
                items.append(st)
            except Exception:
                pass
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return items


def _read_events(sdir: Path, limit: int = 300) -> list[dict[str, Any]]:
    ep = sdir / "events.jsonl"
    if not ep.exists():
        return []
    out: list[dict[str, Any]] = []
    for ln in ep.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
        try:
            out.append(json.loads(ln))
        except Exception:
            pass
    return out


def _git_diff_safe(ws: Path) -> str:
    try:
        r = subprocess.run(["git", "diff"], cwd=str(ws), text=True, capture_output=True, timeout=5)
        return (r.stdout.strip()[:12000] or "(no unstaged git diff)") if r.returncode == 0 else "(not a git repo)"
    except Exception:
        return "(git unavailable)"


def _cleanup_all() -> None:
    with _CACHE_LOCK:
        for s in list(_SESSIONS.values()):
            s.close()


atexit.register(_cleanup_all)


HTML_UI = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Minik-Ajan v3</title>
<style>
:root {
  color-scheme: light dark;
  --bg-l:#f7f8fa; --bg-d:#0d1015; --panel-l:#ffffff; --panel-d:#141921;
  --card-l:#eef1f6; --card-d:#1c232e; --bd-l:#d8dee6; --bd-d:#2a3342;
  --tx-l:#141923; --tx-d:#e6edf3; --mut-l:#5c6773; --mut-d:#8b949e;
  --acc-l:#2563eb; --acc-d:#58a6ff; --ok-l:#16a34a; --ok-d:#3fb950; --warn-l:#d97706; --warn-d:#d29922;
  --bg:var(--bg-l); --panel:var(--panel-l); --card:var(--card-l); --bd:var(--bd-l);
  --tx:var(--tx-l); --mut:var(--mut-l); --acc:var(--acc-l); --ok:var(--ok-l); --warn:var(--warn-l);
}
@media (prefers-color-scheme: dark) {
  :root { --bg:var(--bg-d); --panel:var(--panel-d); --card:var(--card-d); --bd:var(--bd-d);
    --tx:var(--tx-d); --mut:var(--mut-d); --acc:var(--acc-d); --ok:var(--ok-d); --warn:var(--warn-d); }
}
@supports (color: light-dark(white, black)) {
  :root {
    --bg:light-dark(var(--bg-l),var(--bg-d)); --panel:light-dark(var(--panel-l),var(--panel-d));
    --card:light-dark(var(--card-l),var(--card-d)); --bd:light-dark(var(--bd-l),var(--bd-d));
    --tx:light-dark(var(--tx-l),var(--tx-d)); --mut:light-dark(var(--mut-l),var(--mut-d));
    --acc:light-dark(var(--acc-l),var(--acc-d)); --ok:light-dark(var(--ok-l),var(--ok-d)); --warn:light-dark(var(--warn-l),var(--warn-d));
    scrollbar-color: var(--bd) transparent;
  }
}
* { box-sizing:border-box; }
body { margin:0; height:100dvh; display:grid; grid-template-columns:265px 1fr auto; background:var(--bg); color:var(--tx);
  font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; overflow:hidden; }
.auth-overlay { position:fixed; inset:0; background:var(--bg); display:none; place-items:center; z-index:50; }
.auth-overlay.show { display:grid; }
.auth-card { width:min(360px,92vw); background:var(--panel); border:1px solid var(--bd); border-radius:14px; padding:22px; display:grid; gap:10px; }
.auth-card h2 { margin:0 0 4px; font-size:18px; }
.auth-card input, .sb-settings input, .sb-settings select { width:100%; padding:7px 9px; border:1px solid var(--bd); border-radius:7px; background:var(--bg); color:var(--tx); font:inherit; font-size:12.5px; }
.btn { padding:6px 10px; border:1px solid var(--bd); border-radius:7px; background:var(--card); color:var(--tx); cursor:pointer; font:inherit; font-size:12px; }
.btn.primary { background:var(--acc); color:#fff; border-color:transparent; font-weight:600; }
.btn.danger { background:#dc2626; color:#fff; border-color:transparent; font-weight:600; }
.btn.active-pill { border-color:var(--acc); color:var(--acc); font-weight:600; }
.btn:hover { filter:brightness(1.08); }
aside.left { background:var(--panel); border-right:1px solid var(--bd); display:flex; flex-direction:column; min-height:0; }
.brand { padding:10px 12px; border-bottom:1px solid var(--bd); display:flex; align-items:center; justify-content:space-between; gap:6px; }
.user-tag { font-size:12px; color:var(--mut); display:flex; align-items:center; gap:6px; }
.chat-list { flex:1; overflow-y:auto; padding:8px; display:flex; flex-direction:column; gap:4px; min-height:90px; }
.chat-item { padding:7px 9px; border-radius:8px; cursor:pointer; border:1px solid transparent; display:flex; flex-direction:column; gap:3px; }
.chat-item:hover { background:var(--card); }
.chat-item.active { background:var(--card); border-color:var(--acc); }
.chat-row { display:flex; justify-content:space-between; align-items:center; gap:6px; }
.chat-title { font-weight:600; font-size:12.5px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.del-btn { background:none; border:none; color:var(--mut); cursor:pointer; font-size:14px; padding:0 4px; }
.del-btn:hover { color:#ef4444; }
.pills { display:flex; gap:4px; flex-wrap:wrap; font-size:10.5px; color:var(--mut); align-items:center; }
.pill { padding:1px 6px; border-radius:999px; background:var(--bg); border:1px solid var(--bd); font-size:10px; text-transform:uppercase; }
.pill.docker { border-color:var(--acc); color:var(--acc); }
.pill.plan { border-color:var(--warn); color:var(--warn); }
.dot { width:7px; height:7px; border-radius:50%; background:var(--ok); display:inline-block; margin-right:4px; }
.sb-settings { border-top:1px solid var(--bd); padding:8px 10px 10px; background:var(--panel); overflow-y:auto; max-height:52dvh; }
.sb-settings summary { cursor:pointer; font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:.05em; color:var(--mut); margin-bottom:6px; }
.set-grid { display:grid; gap:7px; font-size:12px; }
.set-row { display:grid; grid-template-columns:1fr 1fr; gap:6px; }
.set-label { font-size:10.5px; color:var(--mut); margin-bottom:2px; display:block; }
.ctx-bar { height:5px; border-radius:999px; background:var(--bg); border:1px solid var(--bd); overflow:hidden; margin-top:4px; }
.ctx-fill { height:100%; background:var(--acc); width:0%; transition:width .25s; }
main { display:flex; flex-direction:column; min-width:0; min-height:0; }
header.slim { padding:6px 16px; border-bottom:1px solid var(--bd); background:var(--panel); display:flex; align-items:center; justify-content:space-between; gap:10px; font-size:12.5px; }
.feed { flex:1; overflow-y:auto; padding:18px 24px; display:flex; flex-direction:column; gap:10px; max-width:1200px; width:100%; margin:0 auto; }
.msg { padding:11px 15px; border-radius:12px; max-width:90%; white-space:pre-wrap; word-break:break-word; }
.msg.user { align-self:flex-end; background:var(--acc); color:#fff; }
.msg.user.steering { border:1px dashed rgba(255,255,255,.7); }
.msg.assistant { align-self:flex-start; background:var(--panel); border:1px solid var(--bd); }
.msg.slash, .msg.system { align-self:stretch; max-width:100%; background:var(--card); border-left:3px solid var(--acc); font-size:12.5px; }
.msg.team { align-self:stretch; max-width:100%; background:var(--card); border-left:3px solid var(--ok); font-size:12.5px; }
.msg.critic { align-self:stretch; max-width:100%; background:var(--card); border-left:3px solid #a855f7; font-size:12px; }
.msg.critic.warn { border-left-color:var(--warn); }
.msg.critic.abort { border-left-color:#ef4444; }
.msg.progress { align-self:flex-start; max-width:92%; background:transparent; border-left:3px solid var(--acc); padding:4px 10px; font-size:13px; color:var(--tx); font-weight:600; }
.turn-tools { align-self:stretch; max-width:100%; background:var(--panel); border:1px solid var(--bd); border-radius:10px; padding:7px 11px; font-size:12px; }
.turn-tools > summary { cursor:pointer; color:var(--mut); font-weight:600; user-select:none; }
.turn-tools-body { display:flex; flex-direction:column; gap:6px; margin-top:8px; }
.working-bar { display:none; align-items:center; gap:8px; max-width:1200px; width:calc(100% - 48px); margin:0 auto 6px; padding:6px 12px; border-radius:8px; background:var(--card); font-size:12px; color:var(--mut); }
.working-bar.show { display:flex; }
.msg.error { align-self:stretch; max-width:100%; background:var(--card); border-left:3px solid #ef4444; font-size:12.5px; }
details.tool { align-self:stretch; max-width:100%; background:var(--panel); border:1px solid var(--bd); border-radius:8px; padding:6px 10px; font-size:12px; }
details.tool summary { cursor:pointer; color:var(--mut); font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
details.tool pre { margin:8px 0 0; padding:8px; background:var(--bg); border-radius:6px; overflow-x:auto; font-size:11.5px; white-space:pre-wrap; max-height:460px; overflow-y:auto; }
.trim-warn { display:inline-block; margin-top:5px; padding:2px 7px; border-radius:6px; border:1px solid var(--warn); color:var(--warn); font-size:11px; font-family:ui-monospace,monospace; }
.perm-bar { margin:0 auto 8px; max-width:1200px; width:calc(100% - 48px); padding:10px 12px; border:1px solid var(--warn); background:var(--card); border-radius:10px; display:none; gap:8px; align-items:center; flex-wrap:wrap; }
.perm-bar.show { display:flex; }
.composer { border-top:1px solid var(--bd); background:var(--panel); padding:10px 20px 14px; }
.composer-inner { max-width:1200px; margin:0 auto; display:flex; flex-direction:column; gap:7px; }
.slash-bar { display:flex; gap:5px; flex-wrap:wrap; }
.chip { padding:2px 8px; border-radius:999px; border:1px solid var(--bd); background:var(--bg); color:var(--tx); font-size:11px; cursor:pointer; font-family:ui-monospace,monospace; }
.chip:hover { border-color:var(--acc); color:var(--acc); }
.input-row { display:flex; gap:8px; align-items:flex-end; }
textarea#prompt { flex:1; resize:vertical; field-sizing:content; min-height:54px; max-height:280px; overflow-y:auto; padding:11px 13px; border:1px solid var(--bd); border-radius:10px; background:var(--bg); color:var(--tx); font:inherit; line-height:1.45; }
aside.right { width:320px; background:var(--panel); border-left:1px solid var(--bd); padding:12px; overflow-y:auto; display:none; flex-direction:column; gap:12px; font-size:12px; }
aside.right.open { display:flex; }
aside.right h4 { margin:0 0 6px; font-size:11px; text-transform:uppercase; letter-spacing:.04em; color:var(--mut); display:flex; justify-content:space-between; align-items:center; }
aside.right pre { margin:0; padding:8px; background:var(--bg); border:1px solid var(--bd); border-radius:6px; overflow-x:auto; font-size:11px; max-height:260px; white-space:pre-wrap; }
aside.right textarea { width:100%; min-height:110px; padding:7px; border:1px solid var(--bd); border-radius:6px; background:var(--bg); color:var(--tx); font:11.5px/1.4 ui-monospace,monospace; resize:vertical; }
</style>
</head>
<body>

<div class="auth-overlay show" id="authOverlay">
  <div class="auth-card">
    <h2>Minik-Ajan v3</h2>
    <div style="font-size:12px;color:var(--mut)">Sign in or create a local profile for isolated chats & persistent memory.</div>
    <input id="authUser" placeholder="Username (2-32 chars: letters, numbers, _ -)" autocomplete="username">
    <input id="authPass" type="password" placeholder="Password (min 4 chars)" autocomplete="current-password">
    <div id="authErr" style="color:#ef4444;font-size:12px;min-height:16px"></div>
    <div style="display:flex;gap:8px">
      <button class="btn primary" id="btnLogin" style="flex:1">Sign In</button>
      <button class="btn" id="btnRegister" style="flex:1">Register</button>
    </div>
  </div>
</div>

<aside class="left">
  <div class="brand">
    <div>
      <strong style="font-size:13.5px">Minik-Ajan v3</strong>
      <div class="user-tag"><span id="userBadge">@...</span><button class="del-btn" id="btnLogout" title="Logout" style="font-size:11px">logout</button></div>
    </div>
    <button class="btn primary" id="btnNew">+ New</button>
  </div>

  <div class="chat-list" id="chatList"></div>

  <details class="sb-settings" open>
    <summary>Session Settings & Controls</summary>
    <div class="set-grid">
      <div>
        <span class="set-label">Execution Mode (Default: Docker)</span>
        <div class="set-row">
          <button class="btn" id="btnModeDocker">Docker</button>
          <button class="btn" id="btnModeFolder">Folder</button>
        </div>
      </div>
      <div>
        <span class="set-label">Agent Mode</span>
        <div class="set-row">
          <button class="btn" id="btnAgentEdit">/edit</button>
          <button class="btn" id="btnAgentPlan">/plan</button>
        </div>
      </div>
      <div>
        <span class="set-label">Permissions (Inherited by /teamwork)</span>
        <select id="permSel">
          <option value="auto">Auto (workspace/container)</option>
          <option value="ask">Ask (prompt shell/sudo)</option>
          <option value="strict">Strict (prompt every edit+cmd)</option>
        </select>
      </div>
      <div>
        <span class="set-label">Auto-Compact Context Limit (tokens)</span>
        <div style="display:flex;gap:5px">
          <input id="ctxLimitInput" type="number" min="2000" max="250000" step="1000" value="25000">
          <button class="btn" id="btnSetLimit">Set</button>
        </div>
        <div class="ctx-bar"><div class="ctx-fill" id="ctxFill"></div></div>
        <div id="ctxInfo" style="font-size:10.5px;color:var(--mut);margin-top:2px">0 / 25,000 tok</div>
      </div>
      <div>
        <span class="set-label">Max Steps per Turn (stops & reports)</span>
        <div style="display:flex;gap:5px">
          <input id="maxStepsInput" type="number" min="3" max="200" step="5" value="25">
          <button class="btn" id="btnSetSteps">Set</button>
        </div>
      </div>
      <div>
        <span class="set-label">Wall-Clock Budget (auto: 30s / 120s swarm, or off)</span>
        <div style="display:flex;gap:5px">
          <input id="budgetInput" placeholder="auto" style="flex:1">
          <button class="btn" id="btnSetBudget">Set</button>
        </div>
      </div>
      <div>
        <span class="set-label">Swarm Research Mode</span>
        <select id="swarmSel">
          <option value="auto">auto (parallel when 2+ workers)</option>
          <option value="on">on (pin playbook + 120s budget)</option>
          <option value="off">off (single-agent only)</option>
        </select>
      </div>
      <div>
        <span class="set-label">New Chat Workspace (optional)</span>
        <input id="wsInput" placeholder="/path/to/repo">
      </div>
      <div class="set-row">
        <button class="btn" id="btnMetaCogToggle">Meta-Cog: ON</button>
        <button class="btn" id="btnFactCheckToggle">Fact-Check: ON</button>
      </div>
      <div class="set-row">
        <button class="btn" id="btnUrgencyToggle">Urgency: ON</button>
        <button class="btn" id="btnTurnCtrlToggle">Turn-Ctrl: ON</button>
      </div>
      <div class="set-row">
        <button class="btn" id="btnVerifyToggle">Verify: ON</button>
        <button class="btn" id="btnFullOutToggle">Output: Trimmed</button>
      </div>
      <div class="set-row">
        <button class="btn" id="btnPackNow">Pack ZIP</button>
        <button class="btn" id="btnCompactNow">/compact</button>
      </div>
      <button class="btn" id="btnToggleDrawer">Inspector & Memory</button>
      <a class="btn primary" id="btnDlPayload" href="#" style="display:none;text-align:center;text-decoration:none">Download PAYLOAD.zip</a>
    </div>
  </details>
</aside>

<main>
  <header class="slim">
    <strong id="activeTitle" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">Select or create a chat</strong>
    <div id="slimStats" style="color:var(--mut);font-size:11.5px;white-space:nowrap"></div>
  </header>

  <div class="feed" id="feed"></div>

  <div class="working-bar" id="workBar"><span class="dot"></span><span id="workText" style="flex:1">Minik-Ajan is working...</span><button class="btn danger" id="btnStopBar" style="padding:3px 10px;font-size:11.5px">Stop</button></div>
  <div class="perm-bar" id="permBar">
    <strong style="color:var(--warn)">Permission needed:</strong>
    <span id="permDetails" style="flex:1;font-family:monospace;font-size:12px"></span>
    <input id="sudoPw" type="password" placeholder="sudo password" style="display:none;padding:4px 8px;border:1px solid var(--bd);border-radius:6px;background:var(--bg);color:var(--tx)">
    <button class="btn primary" id="btnAllow">Approve</button>
    <button class="btn" id="btnDeny">Deny</button>
  </div>

  <div class="composer">
    <div class="composer-inner">
      <div class="slash-bar" id="slashBar"></div>
      <div class="input-row">
        <textarea id="prompt" rows="1" placeholder="Message Minik-Ajan or type /stop, /plan, /edit, /compact, /new, /learn, /remember, /permissions, /teamwork, /<skill>..."></textarea>
        <button class="btn danger" id="btnStop" style="display:none;height:46px;padding:0 16px">Stop</button>
        <button class="btn primary" id="btnSend" style="height:46px;padding:0 18px">Send</button>
      </div>
    </div>
  </div>
</main>

<aside class="right" id="drawer">
  <div>
    <h4>User Memory (MEMORY.md) <button class="btn" id="btnSaveMem" style="padding:2px 7px;font-size:10.5px">Save</button></h4>
    <textarea id="memBox" placeholder="Long-term facts & preferences saved across all your chats (or use /remember <note>)..."></textarea>
  </div>
  <div><h4>Pinned Skills</h4><div id="skillList" class="pills"></div></div>
  <div><h4>Workspace & Modified Files</h4><pre id="modFiles">(none)</pre></div>
  <div><h4>Git Diff</h4><pre id="gitDiff">(none)</pre></div>
</aside>

<script>
let activeId = null, es = null, currentState = null, currentUser = null, curTurnTools = null;
let showFullOutput = localStorage.getItem('minik_full_output') === '1';
let feedEvents = [];
const $ = id => document.getElementById(id);

function mk(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  return el;
}

async function api(url, opts) {
  const r = await fetch(url, opts);
  if (r.status === 401) { showAuth(); throw new Error('unauthorized'); }
  return r;
}

function showAuth() {
  if (es) { es.close(); es = null; }
  currentUser = null; activeId = null;
  $('authOverlay').classList.add('show');
}

async function doAuth(mode) {
  $('authErr').textContent = '';
  const r = await fetch(`/api/auth/${mode}`, {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username: $('authUser').value.trim(), password: $('authPass').value})
  });
  const d = await r.json();
  if (!r.ok) { $('authErr').textContent = d.error || 'Auth failed'; return; }
  $('authPass').value = '';
  $('authOverlay').classList.remove('show');
  await bootUser(d.username);
}

async function bootUser(uname) {
  currentUser = uname;
  $('userBadge').textContent = '@' + uname;
  await loadMemory();
  await refreshList();
}

async function loadMemory() {
  const r = await api('/api/memory');
  const d = await r.json();
  $('memBox').value = d.memory || '';
}

function syncFullOutBtn() {
  const b = $('btnFullOutToggle');
  if (!b) return;
  b.textContent = showFullOutput ? 'Output: Full' : 'Output: Trimmed';
  b.classList.toggle('active-pill', showFullOutput);
}

function rerenderFeed() {
  curTurnTools = null;
  $('feed').replaceChildren();
  feedEvents.forEach(e => renderEvent(e, false));
}

function renderEvent(ev, record = true) {
  if (record) feedEvents.push(ev);
  const feed = $('feed');
  const isSteering = Boolean(ev.meta && ev.meta.steering);
  if ((ev.type === 'user' && !isSteering) || ev.type === 'assistant' || ev.type === 'slash') {
    curTurnTools = null;
  }
  if (ev.type === 'tool') {
    if (!curTurnTools) {
      const grp = mk('details', 'turn-tools');
      const sum = mk('summary', '', 'Tools used in this turn (0 calls)');
      const body = mk('div', 'turn-tools-body');
      grp.append(sum, body);
      grp._sum = sum; grp._body = body; grp._count = 0; grp._err = 0; grp._ms = 0;
      curTurnTools = grp;
      feed.append(grp);
    }
    const d = mk('details', 'tool');
    const isTrimmed = Boolean(ev.meta && ev.meta.trimmed);
    const totalChars = Number(ev.meta?.total_chars || (ev.meta?.preview || '').length);
    const sumLabel = (showFullOutput && ev.meta?.full_args)
      ? `[${ev.ts}] ${ev.meta.tool || 'tool'}(${ev.meta.full_args}) -> ${totalChars}c in ${Math.round(Number(ev.meta.elapsed_ms) || 0)}ms${ev.meta.error ? ' [ERR]' : ''}`
      : `[${ev.ts}] ${ev.text}` + ((!showFullOutput && isTrimmed) ? ' <ui-show-trimmed>' : '');
    d.append(mk('summary', '', sumLabel));
    const shownOut = showFullOutput ? (ev.meta?.full_output || ev.meta?.preview || '') : (ev.meta?.preview || '');
    if (shownOut) d.append(mk('pre', '', shownOut));
    if (!showFullOutput && isTrimmed) {
      d.append(mk('div', 'trim-warn', `<ui-show-trimmed: showing ${Math.min(600, totalChars)} of ${totalChars.toLocaleString()} chars — switch to "Output: Full" to see everything>`));
    }
    curTurnTools._body.append(d);
    curTurnTools._count += 1;
    if (ev.meta && ev.meta.error) curTurnTools._err += 1;
    curTurnTools._ms += Number(ev.meta?.elapsed_ms) || 0;
    const errTxt = curTurnTools._err ? ` · ${curTurnTools._err} err` : '';
    curTurnTools._sum.textContent = `Tools used in this turn (${curTurnTools._count} call${curTurnTools._count === 1 ? '' : 's'}${errTxt} · ${(curTurnTools._ms / 1000).toFixed(2)}s)`;
    feed.append(curTurnTools);
  } else if (ev.type === 'team') {
    const isTrimmed = Boolean(ev.meta && ev.meta.trimmed);
    const bodyTxt = (showFullOutput && ev.meta?.full_text) ? ev.meta.full_text : (ev.text || '');
    const box = mk('div', 'msg team', bodyTxt);
    if (!showFullOutput && isTrimmed) {
      box.append(mk('div', 'trim-warn', `<ui-show-trimmed: showing 320 of ${(ev.meta?.total_chars || bodyTxt.length).toLocaleString()} chars — switch to "Output: Full" to inspect full brief>`));
    }
    feed.append(box);
  } else if (ev.type === 'usage') {
    feed.append(mk('div', 'msg system', `Telemetry: ${ev.text}`));
  } else if (ev.type === 'progress') {
    feed.append(mk('div', 'msg progress', `🔵 ${ev.text || ''}`));
    if (curTurnTools) feed.append(curTurnTools);
  } else if (ev.type === 'critic') {
    const h = (ev.meta && ev.meta.health) || 'ok';
    feed.append(mk('div', `msg critic ${h}`, `🟣 Meta-Cog: ${ev.text || ''}`));
    if (curTurnTools) feed.append(curTurnTools);
  } else if (ev.type === 'user' && isSteering) {
    feed.append(mk('div', 'msg user steering', `[live] ${ev.text || ''}`));
  } else {
    feed.append(mk('div', `msg ${ev.type || 'system'}`, ev.text || ''));
  }
  feed.scrollTop = feed.scrollHeight;
}

function renderSlashBar(skills) {
  const bar = $('slashBar'); bar.replaceChildren();
  const cmds = ['/stop', '/meta-cog ', '/fact-check ', '/urgency ', '/budget ', '/swarm-research ', '/turn-control ', '/plan', '/edit', '/compact', '/new', '/learn ', '/remember ', '/memory', '/permissions ', '/teamwork ', '/limit '];
  (skills || []).filter(s => s !== 'fact-check' && s !== 'swarm-research').forEach(s => cmds.push('/' + s));
  cmds.forEach(c => {
    const b = mk('button', 'chip', c.trim());
    b.onclick = () => {
      if (c.endsWith(' ')) { $('prompt').value = c; $('prompt').focus(); }
      else sendText(c);
    };
    bar.append(b);
  });
}

function renderState(st) {
  currentState = st;
  $('activeTitle').textContent = st.title || st.id;
  const est = st.context_est_tokens || 0;
  const lim = st.context_limit_tokens || 25000;
  const pct = Math.min(100, Math.round((est / Math.max(lim, 1)) * 100));
  const res = st.resource || {};
  const vramBadge = (res.local && res.vram_pct != null) ? ` · VRAM ${res.vram_pct}%` : '';
  const tpsBadge = res.avg_tps ? ` · ${res.avg_tps} t/s` : '';
  const bBadge = st.budget_enabled === false ? ' · budget OFF' : (st.budget_override_s ? ` · ${st.budget_override_s}s` : ` · ${st.classic_budget_s || 30}s/${st.swarm_budget_s || 120}s`);
  $('slimStats').textContent = `${st.execution_mode.toUpperCase()} · ${st.agent_mode.toUpperCase()} · ${st.model}${vramBadge}${tpsBadge}${bBadge} · ${(st.usage_totals?.total_tokens || 0).toLocaleString()} tok · $${(st.usage_totals?.estimated_cost_usd || 0).toFixed(5)}`;
  $('btnModeDocker').classList.toggle('active-pill', st.execution_mode === 'docker');
  $('btnModeFolder').classList.toggle('active-pill', st.execution_mode === 'folder');
  $('btnAgentEdit').classList.toggle('active-pill', st.agent_mode === 'edit');
  $('btnAgentPlan').classList.toggle('active-pill', st.agent_mode === 'plan');
  $('permSel').value = st.permission_policy || 'auto';
  if (document.activeElement !== $('ctxLimitInput')) $('ctxLimitInput').value = lim;
  if (document.activeElement !== $('maxStepsInput')) $('maxStepsInput').value = st.max_steps || 25;
  if (document.activeElement !== $('budgetInput')) $('budgetInput').value = st.budget_enabled === false ? 'off' : (st.budget_override_s || 'auto');
  if (st.swarm_mode) $('swarmSel').value = st.swarm_mode;
  const dc = st.double_check !== false;
  $('btnVerifyToggle').textContent = dc ? 'Verify: ON' : 'Verify: OFF'; $('btnVerifyToggle').classList.toggle('active-pill', dc);
  const mc = st.meta_cog_enabled !== false;
  $('btnMetaCogToggle').textContent = mc ? 'Meta-Cog: ON' : 'Meta-Cog: OFF'; $('btnMetaCogToggle').classList.toggle('active-pill', mc);
  const fc = st.fact_check_enabled !== false;
  $('btnFactCheckToggle').textContent = fc ? 'Fact-Check: ON' : 'Fact-Check: OFF'; $('btnFactCheckToggle').classList.toggle('active-pill', fc);
  const ur = st.urgency_enabled !== false;
  $('btnUrgencyToggle').textContent = ur ? 'Urgency: ON' : 'Urgency: OFF'; $('btnUrgencyToggle').classList.toggle('active-pill', ur);
  const tc = st.turn_control_enabled !== false;
  $('btnTurnCtrlToggle').textContent = tc ? 'Turn-Ctrl: ON' : 'Turn-Ctrl: OFF'; $('btnTurnCtrlToggle').classList.toggle('active-pill', tc);
  const dl = $('btnDlPayload'); dl.style.display = st.has_payload ? 'block' : 'none'; dl.href = `/api/sessions/${st.id}/payload`;
  $('ctxFill').style.width = pct + '%';
  $('ctxInfo').textContent = `${est.toLocaleString()} / ${lim.toLocaleString()} tok (${pct}% before auto-compact)`;
  renderSlashBar(st.available_skills);
  const sl = $('skillList'); sl.replaceChildren();
  (st.pinned_skills || []).forEach(s => sl.append(mk('span', 'pill docker', s)));
  if (!(st.pinned_skills || []).length) sl.textContent = '(none pinned)';
  $('modFiles').textContent = `${st.workspace_dir || ''}\n` + ((st.modified_files || []).join('\n') || '(no modified files)');
  const wb = $('workBar');
  const sb = $('btnStop');
  const sbar = $('btnStopBar');
  if (st.status === 'running') {
    wb.classList.add('show');
    sb.style.display = 'inline-block';
    $('workText').textContent = `Minik-Ajan is working (${st.usage_totals?.tool_calls || 0} tool calls · ${st.usage_totals?.llm_calls || 0} LLM turns · $${(st.usage_totals?.estimated_cost_usd || 0).toFixed(4)})...`;
  } else {
    wb.classList.remove('show');
    sb.style.display = 'none';
    sb.disabled = false; sb.textContent = 'Stop';
    sbar.disabled = false; sbar.textContent = 'Stop';
  }
}

async function refreshList() {
  const res = await api('/api/sessions');
  const list = await res.json();
  const box = $('chatList'); box.replaceChildren();
  list.forEach(st => {
    const item = mk('div', `chat-item ${st.id === activeId ? 'active' : ''}`);
    const row = mk('div', 'chat-row');
    const title = mk('span', 'chat-title');
    if (st.status === 'running') title.append(mk('span', 'dot'));
    title.append(document.createTextNode(st.title || st.id));
    const del = mk('button', 'del-btn', '×');
    del.title = 'Delete chat';
    del.onclick = async e => { e.stopPropagation(); await api(`/api/sessions/${st.id}`, {method:'DELETE'}); if (activeId === st.id) { activeId = null; $('feed').replaceChildren(); } await refreshList(); };
    row.append(title, del);
    const pills = mk('div', 'pills');
    pills.append(mk('span', `pill ${st.execution_mode === 'docker' ? 'docker' : ''}`, st.execution_mode));
    pills.append(mk('span', `pill ${st.agent_mode === 'plan' ? 'plan' : ''}`, st.agent_mode));
    pills.append(mk('span', '', `$${(st.usage_totals?.estimated_cost_usd || 0).toFixed(4)}`));
    item.append(row, pills);
    item.onclick = () => selectChat(st.id);
    box.append(item);
  });
  if (!activeId && list.length) selectChat(list[0].id);
}

async function selectChat(id) {
  activeId = id;
  if (es) { es.close(); es = null; }
  const res = await api(`/api/sessions/${id}`);
  if (!res.ok) return;
  const data = await res.json();
  renderState(data.state);
  $('gitDiff').textContent = data.git_diff || '(none)';
  curTurnTools = null;
  feedEvents = [];
  $('feed').replaceChildren();
  (data.events || []).forEach(e => renderEvent(e, true));
  updatePerm(data.pending_permission);
  es = new EventSource(`/api/sessions/${id}/stream?offset=${(data.events || []).length}`);
  es.onmessage = e => {
    try { renderEvent(JSON.parse(e.data)); } catch {}
    syncMeta();
  };
  await refreshList();
}

async function syncMeta() {
  if (!activeId || !currentUser) return;
  const r = await api(`/api/sessions/${activeId}?meta_only=1`);
  if (!r.ok) return;
  const d = await r.json();
  renderState(d.state);
  $('gitDiff').textContent = d.git_diff || '(none)';
  updatePerm(d.pending_permission);
}

function updatePerm(p) {
  const bar = $('permBar');
  if (p) {
    $('permDetails').textContent = `[${p.category}] ${p.details}`;
    $('sudoPw').style.display = p.requires_sudo ? 'inline-block' : 'none';
    bar.classList.add('show');
  } else {
    bar.classList.remove('show'); $('sudoPw').value = '';
  }
}

async function stopRun() {
  if (!activeId) return;
  $('btnStop').disabled = true; $('btnStop').textContent = 'Stopping...';
  $('btnStopBar').disabled = true; $('btnStopBar').textContent = 'Stopping...';
  try {
    await api(`/api/sessions/${activeId}/stop`, {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
  } finally {
    setTimeout(syncMeta, 250);
    setTimeout(refreshList, 500);
  }
}

async function sendText(txt) {
  const fromBox = (txt === undefined);
  const text = (fromBox ? $('prompt').value : txt).trim();
  if (!text) return;
  if (!activeId) await createChat();
  if (fromBox) { $('prompt').value = ''; autoGrowPrompt(); }
  if (['/stop', '/cancel', '/abort'].includes(text.toLowerCase())) {
    await stopRun();
    return;
  }
  await api(`/api/sessions/${activeId}/send`, {
    method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({text})
  });
  if (text.startsWith('/remember') || text.startsWith('/forget')) setTimeout(loadMemory, 500);
  setTimeout(syncMeta, 400);
}

async function createChat() {
  const r = await api('/api/sessions', {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({
      workspace: $('wsInput').value,
      execution_mode: currentState?.execution_mode || 'docker',
      permission_policy: $('permSel').value || 'auto',
      context_limit_tokens: Number($('ctxLimitInput').value) || 25000,
      max_steps: Number($('maxStepsInput').value) || 25
    })
  });
  const st = await r.json();
  await selectChat(st.id);
}

$('btnLogin').onclick = () => doAuth('login');
$('btnRegister').onclick = () => doAuth('register');
$('authPass').addEventListener('keydown', e => { if (e.key === 'Enter') doAuth('login'); });
$('btnLogout').onclick = async () => { await fetch('/api/auth/logout', {method:'POST'}); showAuth(); };
$('btnNew').onclick = createChat;
$('btnSend').onclick = () => sendText();
$('btnStop').onclick = stopRun;
$('btnStopBar').onclick = stopRun;
function autoGrowPrompt() { const el = $('prompt'); el.style.height = 'auto'; el.style.height = Math.min(Math.max(el.scrollHeight, 54), 280) + 'px'; }
$('prompt').addEventListener('input', autoGrowPrompt);
$('prompt').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendText(); } });
$('btnModeDocker').onclick = () => activeId ? sendText('/docker') : null;
$('btnModeFolder').onclick = () => activeId ? sendText('/folder') : null;
$('btnAgentEdit').onclick = () => activeId ? sendText('/edit') : null;
$('btnAgentPlan').onclick = () => activeId ? sendText('/plan') : null;
$('permSel').onchange = () => activeId && sendText('/permissions ' + $('permSel').value);
$('btnSetLimit').onclick = () => activeId && sendText('/limit ' + $('ctxLimitInput').value);
$('btnSetSteps').onclick = () => activeId && sendText('/steps ' + $('maxStepsInput').value);
$('btnVerifyToggle').onclick = () => currentState && sendText(currentState.double_check === false ? '/verify on' : '/verify off');
$('btnFullOutToggle').onclick = () => { showFullOutput = !showFullOutput; localStorage.setItem('minik_full_output', showFullOutput ? '1' : '0'); syncFullOutBtn(); rerenderFeed(); };
syncFullOutBtn();
$('btnMetaCogToggle').onclick = () => currentState && sendText(currentState.meta_cog_enabled === false ? '/meta-cog on' : '/meta-cog off');
$('btnFactCheckToggle').onclick = () => currentState && sendText(currentState.fact_check_enabled === false ? '/fact-check on' : '/fact-check off');
$('btnUrgencyToggle').onclick = () => currentState && sendText(currentState.urgency_enabled === false ? '/urgency on' : '/urgency off');
$('btnTurnCtrlToggle').onclick = () => currentState && sendText(currentState.turn_control_enabled === false ? '/turn-control on' : '/turn-control off');
$('swarmSel').onchange = () => activeId && sendText('/swarm-research ' + $('swarmSel').value);
$('btnSetBudget').onclick = () => activeId && sendText('/budget ' + ($('budgetInput').value.trim() || 'auto'));
$('btnPackNow').onclick = () => activeId && sendText('/pack');
$('btnCompactNow').onclick = () => activeId && sendText('/compact');
$('btnToggleDrawer').onclick = () => { $('drawer').classList.toggle('open'); syncMeta(); loadMemory(); };
$('btnSaveMem').onclick = async () => {
  await api('/api/memory', {method:'PUT', headers:{'Content-Type':'application/json'}, body:JSON.stringify({memory:$('memBox').value})});
  $('btnSaveMem').textContent = 'Saved!'; setTimeout(() => $('btnSaveMem').textContent = 'Save', 1200);
};
$('btnAllow').onclick = async () => {
  await api(`/api/sessions/${activeId}/permission`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({allow:true, sudo_password:$('sudoPw').value})});
  updatePerm(null);
};
$('btnDeny').onclick = async () => {
  await api(`/api/sessions/${activeId}/permission`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({allow:false})});
  updatePerm(null);
};

setInterval(() => { if (activeId && currentUser) syncMeta(); }, 2500);
(async () => {
  const r = await fetch('/api/me');
  if (r.ok) { const d = await r.json(); $('authOverlay').classList.remove('show'); await bootUser(d.username); }
  else showAuth();
})();
</script>
</body>
</html>
"""


class MinikHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return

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
        n = int(self.headers.get("Content-Length", "0"))
        if n <= 0 or n > 1_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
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

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/", "/index.html"):
            raw = HTML_UI.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        user = self._current_user()
        if not user:
            return self._send_json({"error": "authentication required"}, 401)

        if path == "/api/me":
            return self._send_json({"username": user})

        if path == "/api/memory":
            mp = _user_memory_path(user)
            return self._send_json({"username": user, "memory": mp.read_text(encoding="utf-8") if mp.exists() else ""})

        if path == "/api/sessions":
            return self._send_json(_list_sessions(user))

        m = re.match(r"^/api/sessions/(chat_[0-9a-f]{8})(?:/(stream|payload))?$", path)
        if m:
            sid, sub = m.group(1), m.group(2)
            sdir = _valid_user_sid(user, sid)
            if not sdir or not sdir.exists():
                return self._send_json({"error": "session not found"}, 404)

            if sub == "payload":
                sp_f = sdir / "session_state.json"
                st_p = json.loads(sp_f.read_text(encoding="utf-8")) if sp_f.exists() else {}
                ws_p = Path(st_p.get("workspace_dir") or (RUNS_ROOT / user / sid)).resolve()
                zp = ws_p / "PAYLOAD.zip"
                if not zp.exists():
                    return self._send_json({"error": "PAYLOAD.zip not generated yet (click Pack ZIP or run /pack)"}, 404)
                raw_z = zp.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Disposition", f'attachment; filename="{sid}_PAYLOAD.zip"')
                self.send_header("Content-Length", str(len(raw_z)))
                self.end_headers()
                self.wfile.write(raw_z)
                return

            if sub == "stream":
                offset = int((qs.get("offset") or ["0"])[0])
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                ep = sdir / "events.jsonl"
                sent = offset
                try:
                    for _ in range(1200):
                        if ep.exists():
                            lines = ep.read_text(encoding="utf-8", errors="replace").splitlines()
                            while sent < len(lines):
                                self.wfile.write(f"data: {lines[sent]}\n\n".encode("utf-8"))
                                self.wfile.flush()
                                sent += 1
                        time.sleep(0.5)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return

            sp = sdir / "session_state.json"
            st = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {"id": sid}
            perm_f = sdir / "PERMISSION_REQUEST.json"
            pending = json.loads(perm_f.read_text(encoding="utf-8")) if perm_f.exists() else None
            ws = Path(st.get("workspace_dir") or (RUNS_ROOT / user / sid))
            resp = {"state": st, "pending_permission": pending, "git_diff": _git_diff_safe(ws)}
            if qs.get("meta_only") != ["1"]:
                resp["events"] = _read_events(sdir)
            return self._send_json(resp)

        self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        path = urllib.parse.urlparse(self.path).path
        body = self._read_json()

        if path in ("/api/auth/register", "/api/auth/login"):
            uname = str(body.get("username") or "").strip()
            pw = str(body.get("password") or "")
            if not _USER_RE.match(uname):
                return self._send_json({"error": "Username must be 2-32 chars (letters, digits, _ or -)."}, 400)
            if len(pw) < 4:
                return self._send_json({"error": "Password must be at least 4 characters."}, 400)
            with _AUTH_LOCK:
                db = _load_users()
                if path.endswith("/register"):
                    if uname in db:
                        return self._send_json({"error": "Username already exists."}, 409)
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
                {"username": uname},
                200,
                {"Set-Cookie": f"minik_auth={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age=1209600"},
            )

        if path == "/api/auth/logout":
            return self._send_json({"ok": True}, 200, {"Set-Cookie": "minik_auth=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"})

        user = self._current_user()
        if not user:
            return self._send_json({"error": "authentication required"}, 401)

        if path == "/api/sessions":
            return self._send_json(_create_session(user, body), 201)

        m = re.match(r"^/api/sessions/(chat_[0-9a-f]{8})/(send|permission|stop)$", path)
        if m:
            sid, action = m.group(1), m.group(2)
            sdir = _valid_user_sid(user, sid)
            if not sdir or not sdir.exists():
                return self._send_json({"error": "session not found"}, 404)

            if action == "permission":
                (sdir / "PERMISSION_RESPONSE.json").write_text(
                    json.dumps({"allow": bool(body.get("allow")), "sudo_password": str(body.get("sudo_password") or "")}),
                    encoding="utf-8",
                )
                return self._send_json({"ok": True})

            if action == "stop":
                sess = _get_session(user, sid)
                if not sess:
                    return self._send_json({"error": "session load failed"}, 500)
                was_running = sess.request_stop()
                if not was_running:
                    sess.status = "idle"
                    sess._save_state()
                return self._send_json({"ok": True, "stopped": True, "was_running": was_running})

            text = str(body.get("text") or "").strip()
            if not text:
                return self._send_json({"error": "empty text"}, 400)
            sess = _get_session(user, sid)
            if not sess:
                return self._send_json({"error": "session load failed"}, 500)

            # Intercept /stop out-of-band so it never deadlocks behind _SESSION_LOCKS!
            if text.lower() in ("/stop", "/cancel", "/abort"):
                was_running = sess.request_stop()
                if not was_running:
                    sess.emit("slash", "No active run to stop.")
                return self._send_json({"ok": True, "stopped": True, "was_running": was_running})

            lock = _SESSION_LOCKS.setdefault(_cache_key(user, sid), threading.Lock())
            # If the agent (or a sub-agent) is actively running, slip the user's message straight into its live inbox!
            if not lock.acquire(blocking=False):
                sess.enqueue_user_message(text)
                return self._send_json({"ok": True, "injected": True})

            def _worker(initial_text: str) -> None:
                try:
                    cur = initial_text
                    while cur:
                        sess.send(cur)
                        # Catch any message that slipped into _inbox during the final microsecond before unlock
                        leftover: list[str] = []
                        while True:
                            try:
                                leftover.append(sess._inbox.get_nowait())
                            except Exception:
                                break
                        cur = "\n\n".join(leftover) if (leftover and not sess._stop_event.is_set()) else ""
                finally:
                    lock.release()

            threading.Thread(target=_worker, args=(text,), daemon=True).start()
            return self._send_json({"ok": True, "queued": True})

        self._send_json({"error": "not found"}, 404)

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
        ck = _cache_key(user, sid)
        with _CACHE_LOCK:
            sess = _SESSIONS.pop(ck, None)
            _SESSION_LOCKS.pop(ck, None)
        if sess:
            sess.close()
        if sdir and sdir.exists():
            shutil.rmtree(sdir, ignore_errors=True)
        return self._send_json({"deleted": sid})


def main() -> None:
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
