"""
Minik-Ajan v3 Web Control Center (server.py)
--------------------------------------------
Monolithic, Python 3.14-safe stdlib HTTP/SSE server + minimal Antigravity-style chat UI:
  - Left sidebar: multi-chat list (+ New Chat, Docker/Folder + Edit/Plan badges, switch/delete)
  - Center chat: clean conversation stream, collapsible <details> tool/team cards,
    inline permission Approve/Deny bar, clickable /slash command bar (/plan /edit /compact /new /learn /permissions /teamwork /<skill>)
  - Collapsible right inspector: pinned SKILLS/, modified files, live git diff, exact USD cost
  - Zero third-party deps, zero `cgi`, strict session-ID path validation, safe textContent DOM rendering
"""

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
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
RUNS_ROOT = (_HERE / "AGENT_RUNS").resolve()
SESSIONS_ROOT.mkdir(parents=True, exist_ok=True)
RUNS_ROOT.mkdir(parents=True, exist_ok=True)

_SID_RE = re.compile(r"^chat_[0-9a-f]{8}$")
_CACHE_LOCK = threading.Lock()
_SESSIONS: dict[str, AgentSession] = {}
_SESSION_LOCKS: dict[str, threading.Lock] = {}


def _valid_sid(sid: str) -> Path | None:
    if not _SID_RE.match(sid or ""):
        return None
    p = (SESSIONS_ROOT / sid).resolve()
    return p if SESSIONS_ROOT in p.parents else None


def _get_session(sid: str) -> AgentSession | None:
    sdir = _valid_sid(sid)
    if not sdir or not sdir.exists():
        return None
    with _CACHE_LOCK:
        if sid in _SESSIONS:
            return _SESSIONS[sid]
        sp = sdir / "session_state.json"
        st = json.loads(sp.read_text(encoding="utf-8")) if sp.exists() else {}
        ws = Path(st.get("workspace_dir") or (RUNS_ROOT / sid)).resolve()
        os.environ["INTERACTIVE_TTY"] = "0"
        sess = AgentSession(
            workspace_dir=ws,
            session_dir=sdir,
            session_id=sid,
            execution_mode=st.get("execution_mode", "docker"),
            agent_mode=st.get("agent_mode", "edit"),
            permission_policy=st.get("permission_policy", "auto"),
            title=st.get("title", "New Chat"),
        )
        _SESSIONS[sid] = sess
        _SESSION_LOCKS.setdefault(sid, threading.Lock())
        return sess


def _create_session(payload: dict[str, Any]) -> dict[str, Any]:
    sid = f"chat_{uuid.uuid4().hex[:8]}"
    sdir = SESSIONS_ROOT / sid
    raw_ws = str(payload.get("workspace") or "").strip()
    ws = Path(raw_ws).expanduser().resolve() if raw_ws else (RUNS_ROOT / sid).resolve()
    ws.mkdir(parents=True, exist_ok=True)
    exec_mode = str(payload.get("execution_mode") or "docker").lower()
    agent_mode = str(payload.get("agent_mode") or "edit").lower()
    perm = str(payload.get("permission_policy") or "auto").lower()
    os.environ["INTERACTIVE_TTY"] = "0"
    sess = AgentSession(
        workspace_dir=ws,
        session_dir=sdir,
        session_id=sid,
        execution_mode=exec_mode if exec_mode in ("docker", "folder") else "docker",
        agent_mode=agent_mode if agent_mode in ("edit", "plan") else "edit",
        permission_policy=perm if perm in ("auto", "ask", "strict") else "auto",
        title=str(payload.get("title") or "New Chat")[:48],
    )
    with _CACHE_LOCK:
        _SESSIONS[sid] = sess
        _SESSION_LOCKS[sid] = threading.Lock()
    return json.loads((sdir / "session_state.json").read_text(encoding="utf-8"))


def _list_sessions() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for d in SESSIONS_ROOT.iterdir():
        if not d.is_dir() or not _SID_RE.match(d.name):
            continue
        sp = d / "session_state.json"
        if sp.exists():
            try:
                items.append(json.loads(sp.read_text(encoding="utf-8")))
            except Exception:
                pass
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return items


def _read_events(sdir: Path, limit: int = 300) -> list[dict[str, Any]]:
    ep = sdir / "events.jsonl"
    if not ep.exists():
        return []
    lines = ep.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    out: list[dict[str, Any]] = []
    for ln in lines:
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
  --bg-l:#f7f8fa; --bg-d:#0e1116; --panel-l:#ffffff; --panel-d:#161b22;
  --card-l:#eef1f6; --card-d:#1e2530; --bd-l:#d8dee6; --bd-d:#2d3644;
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
body { margin:0; height:100dvh; display:grid; grid-template-columns:250px 1fr auto; background:var(--bg); color:var(--tx);
  font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif; overflow:hidden; }
aside.left { background:var(--panel); border-right:1px solid var(--bd); display:flex; flex-direction:column; min-height:0; }
.brand { padding:12px 14px; border-bottom:1px solid var(--bd); display:flex; align-items:center; justify-content:space-between; font-weight:700; }
.new-box { padding:10px; border-bottom:1px solid var(--bd); display:grid; gap:6px; }
.new-box input, .new-box select { width:100%; padding:6px 8px; border:1px solid var(--bd); border-radius:6px; background:var(--bg); color:var(--tx); font:inherit; font-size:12px; }
.btn { padding:6px 10px; border:1px solid var(--bd); border-radius:6px; background:var(--card); color:var(--tx); cursor:pointer; font:inherit; font-size:12px; }
.btn.primary { background:var(--acc); color:#fff; border-color:transparent; font-weight:600; }
.btn:hover { filter:brightness(1.08); }
.chat-list { flex:1; overflow-y:auto; padding:8px; display:flex; flex-direction:column; gap:4px; }
.chat-item { padding:8px 10px; border-radius:8px; cursor:pointer; border:1px solid transparent; display:flex; flex-direction:column; gap:4px; }
.chat-item:hover { background:var(--card); }
.chat-item.active { background:var(--card); border-color:var(--acc); }
.chat-row { display:flex; justify-content:space-between; align-items:center; gap:6px; }
.chat-title { font-weight:600; font-size:13px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.del-btn { background:none; border:none; color:var(--mut); cursor:pointer; font-size:14px; padding:0 4px; }
.del-btn:hover { color:#ef4444; }
.pills { display:flex; gap:4px; flex-wrap:wrap; font-size:11px; color:var(--mut); }
.pill { padding:1px 6px; border-radius:999px; background:var(--bg); border:1px solid var(--bd); font-size:10px; text-transform:uppercase; }
.pill.docker { border-color:var(--acc); color:var(--acc); }
.pill.plan { border-color:var(--warn); color:var(--warn); }
.dot { width:7px; height:7px; border-radius:50%; background:var(--ok); display:inline-block; margin-right:4px; }
main { display:flex; flex-direction:column; min-width:0; min-height:0; }
header.top { padding:10px 16px; border-bottom:1px solid var(--bd); background:var(--panel); display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; }
.top-meta { display:flex; align-items:center; gap:8px; flex-wrap:wrap; font-size:12px; color:var(--mut); }
.feed { flex:1; overflow-y:auto; padding:18px 20px; display:flex; flex-direction:column; gap:10px; max-width:920px; width:100%; margin:0 auto; }
.msg { padding:10px 14px; border-radius:12px; max-width:88%; white-space:pre-wrap; word-break:break-word; }
.msg.user { align-self:flex-end; background:var(--acc); color:#fff; }
.msg.assistant { align-self:flex-start; background:var(--panel); border:1px solid var(--bd); }
.msg.slash, .msg.system { align-self:stretch; max-width:100%; background:var(--card); border-left:3px solid var(--acc); font-size:12.5px; }
.msg.team { align-self:stretch; max-width:100%; background:var(--card); border-left:3px solid var(--ok); font-size:12.5px; }
.msg.error { align-self:stretch; max-width:100%; background:var(--card); border-left:3px solid #ef4444; font-size:12.5px; }
details.tool { align-self:stretch; max-width:100%; background:var(--panel); border:1px solid var(--bd); border-radius:8px; padding:6px 10px; font-size:12px; }
details.tool summary { cursor:pointer; color:var(--mut); font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
details.tool pre { margin:8px 0 0; padding:8px; background:var(--bg); border-radius:6px; overflow-x:auto; font-size:11.5px; white-space:pre-wrap; }
.perm-bar { margin:0 auto 8px; max-width:920px; width:calc(100% - 40px); padding:10px 12px; border:1px solid var(--warn); background:var(--card); border-radius:10px; display:none; gap:8px; align-items:center; flex-wrap:wrap; }
.perm-bar.show { display:flex; }
.composer { border-top:1px solid var(--bd); background:var(--panel); padding:10px 16px 14px; }
.composer-inner { max-width:920px; margin:0 auto; display:flex; flex-direction:column; gap:8px; }
.slash-bar { display:flex; gap:6px; flex-wrap:wrap; }
.chip { padding:3px 8px; border-radius:999px; border:1px solid var(--bd); background:var(--bg); color:var(--tx); font-size:11.5px; cursor:pointer; font-family:ui-monospace,monospace; }
.chip:hover { border-color:var(--acc); color:var(--acc); }
.input-row { display:flex; gap:8px; align-items:flex-end; }
textarea#prompt { flex:1; resize:none; min-height:42px; max-height:160px; padding:10px 12px; border:1px solid var(--bd); border-radius:10px; background:var(--bg); color:var(--tx); font:inherit; }
aside.right { width:310px; background:var(--panel); border-left:1px solid var(--bd); padding:12px; overflow-y:auto; display:none; flex-direction:column; gap:12px; font-size:12px; }
aside.right.open { display:flex; }
aside.right h4 { margin:0 0 6px; font-size:11px; text-transform:uppercase; letter-spacing:.04em; color:var(--mut); }
aside.right pre { margin:0; padding:8px; background:var(--bg); border:1px solid var(--bd); border-radius:6px; overflow-x:auto; font-size:11px; max-height:360px; white-space:pre-wrap; }
</style>
</head>
<body>
<aside class="left">
  <div class="brand"><span>Minik-Ajan v3</span><button class="btn primary" id="btnNew">+ New</button></div>
  <div class="new-box">
    <input id="wsInput" placeholder="Workspace path (optional)">
    <div style="display:flex;gap:6px">
      <select id="modeSel"><option value="docker">Docker (Default)</option><option value="folder">Folder Only</option></select>
      <select id="permSel"><option value="auto">Perm: Auto</option><option value="ask">Perm: Ask</option><option value="strict">Perm: Strict</option></select>
    </div>
  </div>
  <div class="chat-list" id="chatList"></div>
</aside>

<main>
  <header class="top">
    <div>
      <strong id="activeTitle">Select or create a chat</strong>
      <div class="top-meta" id="activeMeta"></div>
    </div>
    <div style="display:flex;gap:6px;flex-wrap:wrap">
      <button class="btn" id="btnToggleExec">Mode</button>
      <button class="btn" id="btnTogglePlan">Plan/Edit</button>
      <button class="btn" id="btnToggleDrawer">Inspector</button>
    </div>
  </header>

  <div class="feed" id="feed"></div>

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
        <textarea id="prompt" rows="1" placeholder="Message Minik-Ajan or type /plan, /edit, /compact, /new, /learn, /permissions, /teamwork, /<skill>..."></textarea>
        <button class="btn primary" id="btnSend" style="height:42px;padding:0 16px">Send</button>
      </div>
    </div>
  </div>
</main>

<aside class="right" id="drawer">
  <div><h4>Pinned Skills</h4><div id="skillList" class="pills"></div></div>
  <div><h4>Modified Files</h4><pre id="modFiles">(none)</pre></div>
  <div><h4>Git Diff</h4><pre id="gitDiff">(none)</pre></div>
</aside>

<script>
let activeId = null, es = null, currentState = null;
const $ = id => document.getElementById(id);

function mk(tag, cls, text) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (text !== undefined) el.textContent = text;
  return el;
}

function renderEvent(ev) {
  const feed = $('feed');
  if (ev.type === 'tool') {
    const d = mk('details', 'tool');
    d.append(mk('summary', '', `[${ev.ts}] ${ev.text}`));
    if (ev.meta && ev.meta.preview) d.append(mk('pre', '', ev.meta.preview));
    feed.append(d);
  } else if (ev.type === 'usage') {
    feed.append(mk('div', 'msg system', `Telemetry: ${ev.text}`));
  } else {
    feed.append(mk('div', `msg ${ev.type || 'system'}`, ev.text || ''));
  }
  feed.scrollTop = feed.scrollHeight;
}

function renderSlashBar(skills) {
  const bar = $('slashBar');
  bar.replaceChildren();
  const cmds = ['/plan', '/edit', '/compact', '/new', '/learn ', '/permissions ', '/teamwork ', '/docker', '/folder', '/status'];
  (skills || []).forEach(s => cmds.push('/' + s));
  cmds.forEach(c => {
    const b = mk('button', 'chip', c.trim());
    b.onclick = () => {
      if (c.endsWith(' ')) { $('prompt').value = c; $('prompt').focus(); }
      else sendText(c);
    };
    bar.append(b);
  });
}

function renderHeader(st) {
  currentState = st;
  $('activeTitle').textContent = st.title || st.id;
  const meta = $('activeMeta');
  meta.replaceChildren(
    mk('span', `pill ${st.execution_mode === 'docker' ? 'docker' : ''}`, st.execution_mode),
    mk('span', `pill ${st.agent_mode === 'plan' ? 'plan' : ''}`, st.agent_mode),
    mk('span', 'pill', `perm:${st.permission_policy}`),
    mk('span', '', `${st.provider}/${st.model}`),
    mk('span', '', `${(st.usage_totals?.total_tokens || 0).toLocaleString()} tok · $${(st.usage_totals?.estimated_cost_usd || 0).toFixed(5)}`),
    mk('span', '', st.workspace_dir || '')
  );
  $('btnToggleExec').textContent = st.execution_mode === 'docker' ? 'Switch -> Folder' : 'Switch -> Docker';
  $('btnTogglePlan').textContent = st.agent_mode === 'plan' ? 'Switch -> /edit' : 'Switch -> /plan';
  renderSlashBar(st.available_skills);
  const sl = $('skillList'); sl.replaceChildren();
  (st.pinned_skills || []).forEach(s => sl.append(mk('span', 'pill docker', s)));
  if (!(st.pinned_skills || []).length) sl.textContent = '(none pinned)';
  $('modFiles').textContent = (st.modified_files || []).join('\n') || '(none)';
}

async function refreshList() {
  const res = await fetch('/api/sessions');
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
    del.onclick = async e => { e.stopPropagation(); await fetch(`/api/sessions/${st.id}`, {method:'DELETE'}); if (activeId === st.id) activeId = null; await refreshList(); };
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
  const res = await fetch(`/api/sessions/${id}`);
  if (!res.ok) return;
  const data = await res.json();
  renderHeader(data.state);
  $('gitDiff').textContent = data.git_diff || '(none)';
  $('feed').replaceChildren();
  (data.events || []).forEach(renderEvent);
  updatePerm(data.pending_permission);
  es = new EventSource(`/api/sessions/${id}/stream?offset=${(data.events || []).length}`);
  es.onmessage = e => {
    try { renderEvent(JSON.parse(e.data)); } catch {}
    syncMeta();
  };
  await refreshList();
}

async function syncMeta() {
  if (!activeId) return;
  const r = await fetch(`/api/sessions/${activeId}?meta_only=1`);
  if (!r.ok) return;
  const d = await r.json();
  renderHeader(d.state);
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
    bar.classList.remove('show');
    $('sudoPw').value = '';
  }
}

async function sendText(txt) {
  const text = (txt ?? $('prompt').value).trim();
  if (!text) return;
  if (!activeId) await createChat();
  $('prompt').value = '';
  await fetch(`/api/sessions/${activeId}/send`, {
    method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({text})
  });
  setTimeout(syncMeta, 400);
}

async function createChat() {
  const r = await fetch('/api/sessions', {
    method: 'POST', headers: {'Content-Type':'application/json'},
    body: JSON.stringify({ workspace: $('wsInput').value, execution_mode: $('modeSel').value, permission_policy: $('permSel').value })
  });
  const st = await r.json();
  await selectChat(st.id);
}

$('btnNew').onclick = createChat;
$('btnSend').onclick = () => sendText();
$('prompt').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendText(); } });
$('btnToggleExec').onclick = () => currentState && sendText(currentState.execution_mode === 'docker' ? '/folder' : '/docker');
$('btnTogglePlan').onclick = () => currentState && sendText(currentState.agent_mode === 'plan' ? '/edit' : '/plan');
$('btnToggleDrawer').onclick = () => { $('drawer').classList.toggle('open'); syncMeta(); };
$('btnAllow').onclick = async () => {
  await fetch(`/api/sessions/${activeId}/permission`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({allow:true, sudo_password:$('sudoPw').value})});
  updatePerm(null);
};
$('btnDeny').onclick = async () => {
  await fetch(`/api/sessions/${activeId}/permission`, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({allow:false})});
  updatePerm(null);
};
setInterval(() => { if (activeId) syncMeta(); }, 2500);
refreshList();
</script>
</body>
</html>
"""


class MinikHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        return  # Keep server stdout clean

    def _send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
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

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path == "/" or path == "/index.html":
            raw = HTML_UI.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if path == "/api/sessions":
            return self._send_json(_list_sessions())

        m = re.match(r"^/api/sessions/(chat_[0-9a-f]{8})(?:/(stream))?$", path)
        if m:
            sid, sub = m.group(1), m.group(2)
            sdir = _valid_sid(sid)
            if not sdir or not sdir.exists():
                return self._send_json({"error": "session not found"}, 404)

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
                    for _ in range(1200):  # ~10 min clean SSE lifetime; browser EventSource auto-reconnects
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
            pending_perm = json.loads(perm_f.read_text(encoding="utf-8")) if perm_f.exists() else None
            ws = Path(st.get("workspace_dir") or (RUNS_ROOT / sid))
            resp = {
                "state": st,
                "pending_permission": pending_perm,
                "git_diff": _git_diff_safe(ws),
            }
            if qs.get("meta_only") != ["1"]:
                resp["events"] = _read_events(sdir)
            return self._send_json(resp)

        self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/api/sessions":
            return self._send_json(_create_session(self._read_json()), 201)

        m = re.match(r"^/api/sessions/(chat_[0-9a-f]{8})/(send|permission)$", path)
        if m:
            sid, action = m.group(1), m.group(2)
            sdir = _valid_sid(sid)
            if not sdir or not sdir.exists():
                return self._send_json({"error": "session not found"}, 404)
            body = self._read_json()

            if action == "permission":
                (sdir / "PERMISSION_RESPONSE.json").write_text(
                    json.dumps({"allow": bool(body.get("allow")), "sudo_password": str(body.get("sudo_password") or "")}),
                    encoding="utf-8",
                )
                return self._send_json({"ok": True})

            text = str(body.get("text") or "").strip()
            if not text:
                return self._send_json({"error": "empty text"}, 400)
            sess = _get_session(sid)
            if not sess:
                return self._send_json({"error": "session load failed"}, 500)

            def _worker() -> None:
                lock = _SESSION_LOCKS.setdefault(sid, threading.Lock())
                with lock:
                    sess.send(text)

            threading.Thread(target=_worker, daemon=True).start()
            return self._send_json({"ok": True, "queued": True})

        self._send_json({"error": "not found"}, 404)

    def do_DELETE(self) -> None:
        m = re.match(r"^/api/sessions/(chat_[0-9a-f]{8})$", urllib.parse.urlparse(self.path).path)
        if not m:
            return self._send_json({"error": "invalid session id"}, 400)
        sid = m.group(1)
        sdir = _valid_sid(sid)
        with _CACHE_LOCK:
            sess = _SESSIONS.pop(sid, None)
            _SESSION_LOCKS.pop(sid, None)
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
