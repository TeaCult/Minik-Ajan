# fmt: off
"""
Minik-Ajan v2.0 Web Control Center
Zero-dependency multi-threaded HTTP + SSE server (runs on any Python 3 without FastAPI/Starlette conflicts).
"""
import json
import os
import pathlib
import shutil
import signal
import sys
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_PATH = pathlib.Path(__file__).resolve().parent
ORCHESTRATOR_PY = BASE_PATH / "orchestrator.py"
AGENT_FOLDERS = "AGENT_RUNS"

INDEX_HTML = r"""<!DOCTYPE html>
    <html>
    <head>
        <meta charset="utf-8">
        <title>Minik-Ajan v2.0 Control Center</title>
        <style>
            body { font-family: monospace; display: grid; grid-template-columns: 260px 1fr 320px; height: 100vh; margin: 0; background: #111; color: #0f0; overflow: hidden; }
            #left { padding: 10px; border-right: 1px solid #333; overflow-y: auto; background: #1a1a1a; }
            #logs { overflow-y: auto; padding: 12px; border-right: 1px solid #333; white-space: pre-wrap; margin-bottom: 65px; }
            #right { padding: 10px; background: #181818; font-size: 12px; overflow-y: auto; }
            #input-pane { position: fixed; bottom: 0; left: 260px; width: calc(100% - 580px); background: #000; padding: 10px; display: flex; gap: 8px; align-items: center; border-top: 1px solid #333; }
            input[type="text"], input[type="password"] { flex: 1; background: #222; color: #0f0; border: 1px solid #0f0; padding: 6px; font-family: monospace; }
            button { background: #222; color: #0f0; border: 1px solid #0f0; padding: 5px 10px; cursor: pointer; font-family: monospace; }
            button:hover { background: #0f0; color: #000; }
            .agent-item { cursor: pointer; padding: 6px; border-bottom: 1px solid #333; color: #aaa; }
            .agent-item:hover, .active-agent { background: #333; color: #0f0; }
            #perm-banner { display: none; background: #332200; border: 2px solid #ffcc00; color: #ffcc00; padding: 10px; margin-bottom: 10px; border-radius: 4px; }
            .log-entry { margin: 6px 0; padding: 6px 10px; border-left: 3px solid #444; background: #161616; border-radius: 3px; white-space: pre-wrap; word-break: break-word; }
            .log-SYSTEM { border-left-color: #00e5ff; color: #80f0ff; background: #0c1d22; }
            .log-USAGE { border-left-color: #ffb300; color: #ffd54f; background: #1f1909; font-size: 11px; }
            .log-THOUGHT { border-left-color: #d980fa; color: #f3c6ff; background: #1e1124; }
            .log-TOOL_CALL { border-left-color: #00e676; color: #69f0ae; background: #0b2214; }
            .log-AUDIT { border-left-color: #69f0ae; color: #b9f6ca; background: #0d2618; }
            .log-ERROR, .log-AUDIT_FAIL { border-left-color: #ff5252; color: #ff8a80; background: #260e0e; }
            details.log-OBSERVATION { margin: 6px 0; border-left: 3px solid #4fc3f7; background: #0e1924; color: #b3e5fc; border-radius: 3px; padding: 4px 10px; }
            details.log-OBSERVATION summary { cursor: pointer; font-weight: bold; color: #4fc3f7; outline: none; user-select: none; padding: 2px 0; }
            details.log-OBSERVATION summary:hover { color: #81d4fa; }
            details.log-OBSERVATION .obs-body { margin-top: 6px; padding-top: 6px; border-top: 1px dashed #234; white-space: pre-wrap; word-break: break-word; color: #d0f0ff; }
        </style>
    </head>
    <body>
        <div id="left">
            <div style="display:flex; justify-content:space-between; align-items:center;">
                <strong id="lbl-agents">AGENTS (SANDBOX)</strong>
                <button onclick="toggleLang()" id="lang-btn">TR / EN</button>
            </div>
            <hr style="border-color:#333;">
            <div id="agent-list"></div>
        </div>

        <div id="logs">
            <div id="perm-banner">
                <strong id="perm-title">⚠️ PERMISSION REQUEST</strong>
                <pre id="perm-detail" style="white-space:pre-wrap; color:#fff; margin:6px 0;"></pre>
                <input id="sudo-pw" type="password" placeholder="Sudo password (if sudo requested)" style="display:none; margin-bottom:6px; width:95%;">
                <div>
                    <button onclick="respondPermission(true)" style="border-color:#0f0; color:#0f0;">✓ Approve / Onayla</button>
                    <button onclick="respondPermission(false)" style="border-color:#f44; color:#f44;">✗ Deny / Reddet</button>
                </div>
            </div>
            <div id="log-content">MINIK-AJAN v2.0 LOGS WILL APPEAR HERE...<br></div>
        </div>

        <div id="right">
            <strong id="lbl-progress">TASK PROGRESS</strong><hr style="border-color:#333;">
            <div id="progress">IDLE</div>
        </div>

        <div id="input-pane">
            <input id="task" placeholder="[LAUNCH] Enter task in EN or TR + Enter" type="text">
            <button onclick="launchTask()" id="btn-launch" style="border-color:#0f0; color:#0f0;">▶ Launch</button>
            <input id="msg" placeholder="[REDIRECT] Send live steering message to Agent" type="text" disabled>
            <input type="file" id="kb-picker" webkitdirectory directory multiple title="Select KB Folder" style="max-width:130px;" />
            <a id="download-logs" href="#" target="_blank" style="display:none; padding:5px; background:#333; color:white; text-decoration:none;">⬇ Log</a>
            <a id="download-payload" href="#" target="_blank" style="display:none; padding:5px; background:#333; color:white; text-decoration:none;">⬇ Payload</a>
            <button onclick="if(currentAgent) fetch('/kill?agent=' + currentAgent)" style="border-color:red; color:white; background:#900;">Kill</button>
        </div>

        <script>
            const logDiv = document.getElementById('log-content');
            const progDiv = document.getElementById('progress');
            const msgInput = document.getElementById('msg');
            const permBanner = document.getElementById('perm-banner');
            const permDetail = document.getElementById('perm-detail');
            const sudoInput = document.getElementById('sudo-pw');
            let currentAgent = null;
            let logStream = null;
            let progStream = null;
            let uiLang = 'en';

            const i18n = {
                en: {
                    agents: 'AGENTS (SANDBOX)',
                    progress: 'TASK PROGRESS',
                    taskPh: '[LAUNCH] Enter task in EN or TR + Enter',
                    msgPh: '[REDIRECT] Send live message to Selected Agent'
                },
                tr: {
                    agents: 'AJANLAR (SANDBOX)',
                    progress: 'GÖREV İLERLEMESİ',
                    taskPh: '[BAŞLAT] Görevi Türkçe veya İngilizce yazıp Enter\'a basın',
                    msgPh: '[YÖNLENDİR] Seçili ajana canlı mesaj gönderin'
                }
            };

            window.toggleLang = function() {
                uiLang = uiLang === 'en' ? 'tr' : 'en';
                document.getElementById('lbl-agents').innerText = i18n[uiLang].agents;
                document.getElementById('lbl-progress').innerText = i18n[uiLang].progress;
                document.getElementById('task').placeholder = i18n[uiLang].taskPh;
                document.getElementById('msg').placeholder = i18n[uiLang].msgPh;
            };

            async function fetchAgents() {
                try {
                    const res = await fetch('/agents');
                    const data = await res.json();
                    document.getElementById('agent-list').innerHTML = data.agents.map(a => {
                        const activeClass = a.name === currentAgent ? 'active-agent' : '';
                        const statusColor = a.running ? '#0f0' : '#555';
                        return `<div class="agent-item ${activeClass}" onclick="selectAgent('${a.name}')">
                            <span style="color: ${statusColor}">●</span> ${a.name}
                        </div>`;
                    }).join('');
                } catch(e) {}
            }

            async function pollPermissions() {
                if (!currentAgent) return;
                try {
                    const res = await fetch('/permission?agent=' + currentAgent);
                    const data = await res.json();
                    if (data.pending) {
                        permBanner.style.display = 'block';
                        permDetail.innerText = `[${data.request.category}]\n${data.request.detail}`;
                        sudoInput.style.display = data.request.requires_sudo ? 'block' : 'none';
                    } else {
                        permBanner.style.display = 'none';
                    }
                } catch(e) {}
            }

            window.respondPermission = async function(approved) {
                if (!currentAgent) return;
                await fetch('/permission_respond', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        agent: currentAgent,
                        approved: approved,
                        sudo_password: sudoInput.value || ''
                    })
                });
                sudoInput.value = '';
                permBanner.style.display = 'none';
            };

            setInterval(fetchAgents, 3000);
            setInterval(pollPermissions, 1200);
            fetchAgents();

            window.selectAgent = function(agentId) {
                currentAgent = agentId;
                msgInput.disabled = false;
                document.getElementById('download-logs').href = `/logs/download?agent=${agentId}`;
                document.getElementById('download-logs').style.display = 'inline-block';
                document.getElementById('download-payload').href = `/logs/download_payload?agent=${agentId}`;
                document.getElementById('download-payload').style.display = 'inline-block';
                fetchAgents();
                pollPermissions();

                if(logStream) logStream.close();
                if(progStream) progStream.close();

                logDiv.innerHTML = `<div class="log-entry log-SYSTEM">[SYSTEM] Connected to sandbox logs for ${agentId}...</div>`;
                let currentBlock = null;
                let currentBodyNode = null;

                function stripAnsi(str) {
                    return str.replace(/\x1b\[[0-9;]*m/g, '');
                }

                logStream = new EventSource(`/logs?agent=${agentId}`);
                logStream.onmessage = e => {
                    const line = stripAnsi(e.data);
                    if (!line.trim()) return;

                    const headerMatch = line.match(/^\[([A-Z_\- ]+)\]\((.*?)\):\s*(.*)$/);
                    if (headerMatch) {
                        const rawLabel = headerMatch[1].trim();
                        const normLabel = rawLabel.replace(/\s+/g, '_');
                        const ts = headerMatch[2];
                        const firstLine = headerMatch[3];

                        if (normLabel === 'OBSERVATION') {
                            const details = document.createElement('details');
                            details.className = 'log-OBSERVATION';
                            const summary = document.createElement('summary');
                            const preview = firstLine.length > 85 ? firstLine.slice(0, 85) + '...' : firstLine;
                            summary.textContent = `👁️ [OBSERVATION] (${ts}) — ${preview || 'click to expand/fold'}`;
                            const body = document.createElement('div');
                            body.className = 'obs-body';
                            body.textContent = firstLine;
                            details.appendChild(summary);
                            details.appendChild(body);
                            logDiv.appendChild(details);
                            currentBlock = details;
                            currentBodyNode = body;
                        } else {
                            const div = document.createElement('div');
                            div.className = `log-entry log-${normLabel}`;
                            div.textContent = `[${rawLabel}](${ts}): ${firstLine}`;
                            logDiv.appendChild(div);
                            currentBlock = div;
                            currentBodyNode = div;
                        }
                    } else if (currentBodyNode) {
                        currentBodyNode.textContent += "\n" + line;
                    } else {
                        const div = document.createElement('div');
                        div.className = 'log-entry';
                        div.textContent = line;
                        logDiv.appendChild(div);
                        currentBlock = div;
                        currentBodyNode = div;
                    }
                    logDiv.parentElement.scrollTop = logDiv.parentElement.scrollHeight;
                };

                progStream = new EventSource(`/progress?agent=${agentId}`);
                progStream.onmessage = e => {
                    let rawData = e.data;
                    try { rawData = JSON.parse(e.data); } catch(err) {}
                    progDiv.innerHTML = `<pre style="white-space: pre-wrap; font-family: monospace; margin: 0;">${rawData}</pre>`;
                };
            };

            msgInput.onkeydown = async (e) => {
                if (e.key === 'Enter' && currentAgent) {
                    e.preventDefault();
                    const text = e.target.value.trim();
                    if (!text) return;
                    e.target.value = '';
                    await fetch('/message', {
                        method: 'POST',
                        body: JSON.stringify({ agent: currentAgent, text: text }),
                        headers: { 'Content-Type': 'application/json' }
                    });
                    const div = document.createElement('div');
                    div.className = 'log-entry log-SYSTEM';
                    div.textContent = `[YOU] -> [${currentAgent}]: ${text}`;
                    logDiv.appendChild(div);
                    logDiv.parentElement.scrollTop = logDiv.parentElement.scrollHeight;
                }
            };

            window.launchTask = async function() {
                const taskInput = document.getElementById('task');
                const taskVal = taskInput.value.trim();
                if (!taskVal) return;
                taskInput.value = '';

                logDiv.innerHTML = `<div class="log-entry log-SYSTEM">[SYSTEM] Launching sandboxed agent for task: ${taskVal}</div>`;

                const kbFiles = document.getElementById('kb-picker').files;
                let kbPath = '';
                if (kbFiles.length > 0) {
                    const formData = new FormData();
                    for (let file of kbFiles) {
                        formData.append('files', file, file.webkitRelativePath);
                    }
                    const res = await fetch('/upload_kb', { method: 'POST', body: formData });
                    const data = await res.json();
                    kbPath = data.kb_path || '';
                }

                const res = await fetch('/launch', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ task: taskVal, kb: kbPath })
                });
                const data = await res.json();
                if (data.agent) {
                    selectAgent(data.agent);
                }
            };

            document.getElementById('task').addEventListener('keydown', (e) => {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    window.launchTask();
                }
            });
        </script>
    </body>
    </html>"""


def is_pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class AgentControlHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # Keep console clean from polling noise
        pass

    def _send_json(self, data: dict, status: int = 200):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        agent = qs.get("agent", [""])[0]

        if route == "/":
            raw = INDEX_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        if route == "/agents":
            runs_dir = BASE_PATH / AGENT_FOLDERS
            runs_dir.mkdir(parents=True, exist_ok=True)
            agents = []
            for d in sorted(runs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                if d.is_dir() and d.name.startswith("agent_"):
                    pid_file = d / "agent.pid"
                    running = False
                    if pid_file.exists():
                        try:
                            running = is_pid_running(int(pid_file.read_text().strip()))
                        except Exception:
                            running = False
                    agents.append({"name": d.name, "running": running})
            self._send_json({"agents": agents})
            return

        if route == "/permission":
            req_file = BASE_PATH / AGENT_FOLDERS / agent / "PERMISSION_REQUEST.json"
            if agent and req_file.exists():
                try:
                    self._send_json({"pending": True, "request": json.loads(req_file.read_text(encoding="utf-8"))})
                    return
                except Exception:
                    pass
            self._send_json({"pending": False})
            return

        if route == "/kill":
            if agent:
                agent_dir = BASE_PATH / AGENT_FOLDERS / agent
                if agent_dir.exists():
                    (agent_dir / "INCOMING_MESSAGE.md").write_text("//_SIGKILL", encoding="utf-8")
                    pid_file = agent_dir / "agent.pid"
                    if pid_file.exists():
                        try:
                            pid = int(pid_file.read_text().strip())
                            os.killpg(os.getpgid(pid), signal.SIGTERM)
                        except Exception:
                            pass
            self._send_json({"status": "killed"})
            return

        if route == "/logs/download":
            agent_dir = BASE_PATH / AGENT_FOLDERS / agent
            candidates = list(agent_dir.glob("session_log*.txt")) if agent_dir.exists() else []
            if not candidates:
                self._send_json({"error": "File not found"}, 404)
                return
            data = candidates[0].read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Disposition", f'attachment; filename="{agent}_session_log.txt"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if route == "/logs/download_payload":
            agent_dir = BASE_PATH / AGENT_FOLDERS / agent
            candidates = list(agent_dir.glob("PAYLOAD*.zip")) if agent_dir.exists() else []
            if not candidates:
                self._send_json({"error": "File not found"}, 404)
                return
            data = candidates[0].read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Disposition", f'attachment; filename="{agent}_PAYLOAD.zip"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if route == "/logs":
            path = BASE_PATH / AGENT_FOLDERS / agent / "session_log.txt"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last_pos = 0
            try:
                while True:
                    if path.exists():
                        with open(path, "r", encoding="utf-8", errors="replace") as f:
                            f.seek(last_pos)
                            lines = f.readlines()
                            last_pos = f.tell()
                        for line in lines:
                            msg = f"data: {line.rstrip()}\n\n".encode("utf-8")
                            self.wfile.write(msg)
                        if lines:
                            self.wfile.flush()
                    time.sleep(0.4)
            except (BrokenPipeError, ConnectionResetError):
                return

        if route == "/progress":
            path = BASE_PATH / AGENT_FOLDERS / agent / "TASK_PROGRESS.md"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            last = ""
            try:
                while True:
                    if path.exists():
                        content = path.read_text(encoding="utf-8", errors="replace")
                        if content != last:
                            last = content
                            msg = f"data: {json.dumps(content)}\n\n".encode("utf-8")
                            self.wfile.write(msg)
                            self.wfile.flush()
                    time.sleep(1.0)
            except (BrokenPipeError, ConnectionResetError):
                return

        self._send_json({"error": "Not found"}, 404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        route = parsed.path

        if route == "/launch":
            data = self._read_json_body()
            task = data.get("task", "").strip()
            kb = data.get("kb", "").strip() or None
            if not task:
                self._send_json({"error": "Empty task"}, 400)
                return
            from orchestrator import setup_and_launch
            agent_name, host_path, proc, lang = setup_and_launch(task_text=task, kb_folder=kb, once=True)
            self._send_json({"agent": agent_name, "pid": proc.pid, "lang": lang})
            return

        if route == "/permission_respond":
            data = self._read_json_body()
            agent = data.get("agent", "")
            approved = bool(data.get("approved", False))
            sudo_password = data.get("sudo_password", "")
            if agent:
                resp_file = BASE_PATH / AGENT_FOLDERS / agent / "PERMISSION_RESPONSE.json"
                resp_file.write_text(json.dumps({"approved": approved, "sudo_password": sudo_password}), encoding="utf-8")
            self._send_json({"status": "ok"})
            return

        if route == "/message":
            data = self._read_json_body()
            agent, text = data.get("agent"), data.get("text")
            if agent and text:
                target_file = BASE_PATH / AGENT_FOLDERS / agent / "INCOMING_MESSAGE.md"
                with open(target_file, "a", encoding="utf-8") as f:
                    f.write(f"\n{text}\n")
            self._send_json({"status": "ok"})
            return

        if route == "/upload_kb":
            import warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                import cgi
            form = cgi.FieldStorage(
                fp=self.rfile,
                headers=self.headers,
                environ={"REQUEST_METHOD": "POST", "CONTENT_TYPE": self.headers.get("Content-Type", "")},
            )
            kb_id = str(uuid.uuid4())
            kb_dir = BASE_PATH / "kb_uploads" / kb_id
            kb_dir.mkdir(parents=True, exist_ok=True)
            files_field = form["files"] if "files" in form else []
            if not isinstance(files_field, list):
                files_field = [files_field]
            for item in files_field:
                if getattr(item, "filename", None):
                    file_path = kb_dir / item.filename
                    file_path.parent.mkdir(parents=True, exist_ok=True)
                    with open(file_path, "wb") as out_f:
                        shutil.copyfileobj(item.file, out_f)
            self._send_json({"kb_path": str(kb_dir)})
            return

        self._send_json({"error": "Not found"}, 404)


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), AgentControlHandler)
    print(f"Minik-Ajan v2.0 Control Center Ready at http://127.0.0.1:{port} (Base: {BASE_PATH})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Control Center...")
        server.server_close()
