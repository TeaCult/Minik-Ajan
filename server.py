# fmt: off
import asyncio
import json
import os
import pathlib
import shutil
import signal
import sys
import uuid
from typing import List
import uvicorn
from fastapi import FastAPI, Request, UploadFile, File
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse, FileResponse

app = FastAPI(title="Minik-Ajan v2.0 Control Center")

BASE_PATH = pathlib.Path(__file__).resolve().parent
ORCHESTRATOR_PY = BASE_PATH / "orchestrator.py"
AGENT_FOLDERS = "AGENT_RUNS"


def is_pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


@app.get("/")
async def index():
    return HTMLResponse(
        """
    <!DOCTYPE html>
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
                    const text = e.target.value;
                    e.target.value = '';
                    await fetch('/message', {
                        method: 'POST',
                        body: JSON.stringify({ agent: currentAgent, text: text }),
                        headers: { 'Content-Type': 'application/json' }
                    });
                    logDiv.innerText += `\n[YOU] -> [${currentAgent}]: ${text}\n`;
                }
            };

            document.getElementById('task').onkeydown = async (e) => {
                if (e.key === 'Enter') {
                    const taskVal = e.target.value.trim();
                    if (!taskVal) return;
                    e.target.value = '';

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
                }
            };
        </script>
    </body>
    </html>
    """
    )


@app.post("/upload_kb")
async def upload_kb(files: List[UploadFile] = File(...)):
    kb_id = str(uuid.uuid4())
    kb_dir = BASE_PATH / "kb_uploads" / kb_id
    kb_dir.mkdir(parents=True, exist_ok=True)
    for file in files:
        file_path = kb_dir / file.filename
        file_path.parent.mkdir(parents=True, exist_ok=True)
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    return {"kb_path": str(kb_dir)}


@app.get("/agents")
async def list_agents():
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
    return JSONResponse({"agents": agents})


@app.post("/launch")
async def launch_agent_endpoint(request: Request):
    data = await request.json()
    task = data.get("task", "").strip()
    kb = data.get("kb", "").strip() or None
    if not task:
        return JSONResponse({"error": "Empty task"}, status_code=400)

    from orchestrator import setup_and_launch
    agent_name, host_path, proc, lang = setup_and_launch(task_text=task, kb_folder=kb, once=True)
    return JSONResponse({"agent": agent_name, "pid": proc.pid, "lang": lang})


@app.get("/permission")
async def check_permission(agent: str):
    req_file = BASE_PATH / AGENT_FOLDERS / agent / "PERMISSION_REQUEST.json"
    if req_file.exists():
        try:
            return JSONResponse({"pending": True, "request": json.loads(req_file.read_text(encoding="utf-8"))})
        except Exception:
            pass
    return JSONResponse({"pending": False})


@app.post("/permission_respond")
async def respond_permission(request: Request):
    data = await request.json()
    agent = data.get("agent", "")
    approved = bool(data.get("approved", False))
    sudo_password = data.get("sudo_password", "")
    resp_file = BASE_PATH / AGENT_FOLDERS / agent / "PERMISSION_RESPONSE.json"
    resp_file.write_text(json.dumps({"approved": approved, "sudo_password": sudo_password}), encoding="utf-8")
    return JSONResponse({"status": "ok"})


@app.get("/progress")
async def progress(agent: str):
    path = BASE_PATH / AGENT_FOLDERS / agent / "TASK_PROGRESS.md"

    async def watch():
        last = ""
        while True:
            if path.exists():
                try:
                    content = path.read_text(encoding="utf-8", errors="replace")
                    if content != last:
                        last = content
                        yield f"data: {json.dumps(content)}\n\n"
                except Exception:
                    pass
            await asyncio.sleep(1)

    return StreamingResponse(watch(), media_type="text/event-stream")


@app.get("/logs")
async def stream_sandbox_logs(agent: str):
    path = BASE_PATH / AGENT_FOLDERS / agent / "session_log.txt"

    async def watch():
        last_pos = 0
        while True:
            if path.exists():
                try:
                    with open(path, "r", encoding="utf-8", errors="replace") as f:
                        f.seek(last_pos)
                        lines = f.readlines()
                        last_pos = f.tell()
                    for line in lines:
                        yield f"data: {line.rstrip()}\n\n"
                except Exception:
                    pass
            await asyncio.sleep(0.5)

    return StreamingResponse(watch(), media_type="text/event-stream")


@app.get("/kill")
async def kill_agent(agent: str):
    agent_dir = BASE_PATH / AGENT_FOLDERS / agent
    (agent_dir / "INCOMING_MESSAGE.md").write_text("//_SIGKILL", encoding="utf-8")
    pid_file = agent_dir / "agent.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            pass
    return JSONResponse({"status": "killed"})


@app.get("/logs/download")
async def download_logs(agent: str):
    agent_dir = BASE_PATH / AGENT_FOLDERS / agent
    candidates = list(agent_dir.glob("session_log*.txt"))
    if not candidates:
        return JSONResponse({"error": "File not found"}, status_code=404)
    return FileResponse(candidates[0], media_type="text/plain", filename=f"{agent}_session_log.txt")


@app.get("/logs/download_payload")
async def download_payload(agent: str):
    agent_dir = BASE_PATH / AGENT_FOLDERS / agent
    candidates = list(agent_dir.glob("PAYLOAD*.zip"))
    if not candidates:
        return JSONResponse({"error": "File not found"}, status_code=404)
    return FileResponse(candidates[0], media_type="application/zip", filename=f"{agent}_PAYLOAD.zip")


@app.post("/message")
async def write_message(request: Request):
    data = await request.json()
    agent, text = data.get("agent"), data.get("text")
    if agent and text:
        target_file = BASE_PATH / AGENT_FOLDERS / agent / "INCOMING_MESSAGE.md"
        with open(target_file, "a", encoding="utf-8") as f:
            f.write(f"\n{text}\n")
    return JSONResponse({"status": "ok"})


if __name__ == "__main__":
    print(f"Minik-Ajan v2.0 Control Center Ready at http://127.0.0.1:5000 (Base: {BASE_PATH})")
    uvicorn.run(app, host="0.0.0.0", port=5000)
