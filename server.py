# fmt: off
import asyncio
import os
import pathlib
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, StreamingResponse, JSONResponse

app = FastAPI()

BASE_PATH = pathlib.Path(__file__).resolve().parent
ORCHESTRATOR_PY = BASE_PATH / "orchestrator.py"
AGENT_FOLDERS="AGENT_RUNS"

@app.get("/")
async def index():
    return HTMLResponse(
        """
    <!DOCTYPE html>
    <html>
    <head><title>Agent Control Center</title>
    <style>
        body { font-family: monospace; display: grid; grid-template-columns: 250px 1fr 300px; height: 100vh; margin: 0; background: #111; color: #0f0; overflow: hidden; }
        #left { padding: 10px; border-right: 1px solid #333; overflow-y: scroll; background: #1a1a1a; }
        #logs { overflow-y: scroll; padding: 10px; border-right: 1px solid #333; white-space: pre-wrap; margin-bottom: 50px; }
        #right { padding: 10px; background: #222; font-size: 12px; overflow-y: auto; }
        #input-pane { position: fixed; bottom: 0; left: 250px; width: calc(100% - 550px); background: #000; padding: 10px; display: flex; gap: 10px;}
        input { flex: 1; background: #222; color: #0f0; border: 1px solid #0f0; padding: 5px; }
        .agent-item { cursor: pointer; padding: 5px; border-bottom: 1px solid #333; color: #aaa; }
        .agent-item:hover, .active-agent { background: #333; color: #0f0; }
    </style>
    </head>
    <body>
        <div id="left">
            <strong>AGENTS</strong><hr>
            <div id="agent-list"></div>
        </div>
        <div id="logs">LOGS WILL APPEAR HERE...<br></div>
        <div id="right">
            <strong>PROGRESS</strong><hr>
            <div id="progress">IDLE</div>

        </div>
        <div id="input-pane">
            <input id="task" placeholder="[LAUNCH] Enter task + Enter to start new" type="text">
            <input id="msg" placeholder="[MESSAGE] Enter message to Selected Agent" type="text" disabled>
            <div>
                <input type="file" id="kb-picker" webkitdirectory directory multiple title="Select KB Folder" />
                <a id="download-logs" href="#" target="_blank" style="display: none; padding: 5px; background: #333; color: white; text-decoration: none;">⬇ Download Full Log</a>
                <a id="download-payload" href="#" target="_blank" style="display: none; padding: 5px; background: #333; color: white; text-decoration: none;">⬇ Download PAYLAOD</a>
                <button onclick="fetch('/kill?agent=' + currentAgent)" style="background: red; color: white;">Kill Agent</button>
            </div>
        </div>


        <script>
            const logDiv = document.getElementById('logs');
            const progDiv = document.getElementById('progress');
            const msgInput = document.getElementById('msg');
            let currentAgent = null;
            let logStream = null;
            let progStream = null;

            // Load Agents
            async function fetchAgents() {
                try {
                    const res = await fetch('/agents');
                    const data = await res.json();
                    document.getElementById('agent-list').innerHTML = data.agents.map(a => {
                        const activeClass = a.name === currentAgent ? 'active-agent' : '';
                        const statusColor = a.running ? '#0f0' : '#555'; // Green if running, Gray if stopped
                        return `<div class="agent-item ${activeClass}" onclick="selectAgent('${a.name}')">
                            <span style="color: ${statusColor}">●</span> ${a.name}
                        </div>`;
                    }).join('');
                } catch(e) {}
            }
            setInterval(fetchAgents, 5000);
            fetchAgents();

            // Select & Monitor Agent
            window.selectAgent = function(agentId) {
                currentAgent = agentId;
                msgInput.disabled = false;

                const dlBtn = document.getElementById('download-logs');
                dlBtn.href = `/logs/download?agent=${agentId}`;
                dlBtn.style.display = 'inline-block';
                
                const dlBtn2 = document.getElementById('download-payload');
                dlBtn2.href = `/logs/download_payload?agent=${agentId}`;
                dlBtn2.style.display = 'inline-block';
    

                fetchAgents(); // update UI selection

                if(logStream) logStream.close();
                if(progStream) progStream.close();

                logDiv.innerHTML = `\\n[SYSTEM] Connected to docker logs for ${agentId}...\\n`;
                
                // Docker logs stream
                logStream = new EventSource(`/logs?agent=${agentId}`);
                logStream.onmessage = e => {
                    logDiv.innerText += e.data + "\\n";
                    logDiv.scrollTop = logDiv.scrollHeight;
                };

                // Progress stream
                // PROGRESS FILE MONITOR
                progStream = new EventSource(`/progress?agent=${agentId}`);
                progStream.onmessage = e => {
                    let rawData = "";
                    try { rawData = JSON.parse(e.data); } catch(err) { rawData = e.data; }
                    
                    // Extract everything after "TASK PROGRESS" if it exists
                    const splitData = rawData.split(/TASK PROGRESS/i);
                    const progressSection = splitData.length > 1 ? splitData[1].trim() : rawData;

                    // Render like a continuous session log instead of previous structure
                    progDiv.innerHTML = `<pre style="white-space: pre-wrap; font-family: monospace; margin: 0;">[TASK PROGRESS]\n${progressSection}</pre>`;
                    progDiv.scrollTop = progDiv.scrollHeight;
                };
            };

            // Messaging
            msgInput.onkeydown = async (e) => {
                if (e.key === 'Enter' && currentAgent) {
                    const text = e.target.value;
                    e.target.value = '';
                    await fetch('/message', {
                        method: 'POST',
                        body: JSON.stringify({ agent: currentAgent, text: text }),
                        headers: { 'Content-Type': 'application/json' }
                    });
                    logDiv.innerText += `\\n[YOU] -> [${currentAgent}]: ${text}\\n`;
                    logDiv.scrollTop = logDiv.scrollHeight;
                }
            };

            // Launching
            document.getElementById('task').onkeydown = async (e) => {
                if (e.key === 'Enter') {
                    const taskVal = e.target.value;
                    e.target.value = '';
                    
                    const kbFiles = document.getElementById('kb-picker').files;
                    let kbQueryArg = "";

                    // 1. Upload Folder if selected
                    if (kbFiles.length > 0) {
                        logDiv.innerHTML = `\\n[SYSTEM] Uploading KB folder...\\n`;
                        const formData = new FormData();
                        for (let file of kbFiles) {
                            // webkitRelativePath preserves backend folder structure needed for processing
                            formData.append('files', file, file.webkitRelativePath); 
                        }
                        const res = await fetch('/upload_kb', { method: 'POST', body: formData });
                        const data = await res.json();
                        kbQueryArg = `&kb=${encodeURIComponent(data.kb_path)}`;
                    }

                    if(logStream) logStream.close();
                    if(progStream) progStream.close();
                    currentAgent = null;
                    msgInput.disabled = true;

                    logDiv.innerHTML = `\\n[SYSTEM] Launching task: ${taskVal}\\n`;
                    
                    const response = await fetch(`/launch?task=${encodeURIComponent(taskVal)}${kbQueryArg}`);
                    const reader = response.body.getReader();
                    const decoder = new TextDecoder();

                    while (true) {
                        const { value, done } = await reader.read();
                        if (done) break;
                        const chunk = decoder.decode(value);
                        const cleanChunk = chunk.replace(/data: /g, '');
                        logDiv.innerText += cleanChunk;
                        logDiv.scrollTop = logDiv.scrollHeight;

                        const match = cleanChunk.match(/agent_[a-zA-Z0-9_]+/);
                        if (match && !currentAgent) {
                            selectAgent(match[0].trim());
                            return; // Hands over control to selectAgent streams
                        }
                    }
                }
            };
        </script>
    </body>
    </html>
    """
    )


import json

from fastapi import UploadFile, File
from typing import List
import shutil
import uuid


@app.post("/upload_kb")
async def upload_kb(files: List[UploadFile] = File(...)):
    # Create a unique folder for this upload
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
    # Fetch all containers (running and stopped) matching 'agent_*'
    cmd = 'docker ps -a --filter "name=^agent_" --format "{{.Names}}|{{.State}}"'
    process = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, _ = await process.communicate()

    agents = []
    for line in stdout.decode().split("\n"):
        line = line.strip()
        if line:
            parts = line.split("|")
            name = parts[0]
            is_running = parts[1] == "running" if len(parts) > 1 else False
            agents.append({"name": name, "running": is_running})

    agents.sort(key=lambda x: x["name"], reverse=True)
    return JSONResponse({"agents": agents})


@app.get("/progress")
async def progress(agent: str):
    path = BASE_PATH / AGENT_FOLDERS/ agent / "TASK_PROGRESS.md"

    async def watch():
        # –‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑
        # 1️⃣ File‑existence check –‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑‑-
        if not path.exists():
            # Send a single SSE payload and stop
            yield f"data: <FILE DOES NOT EXISTS>\n\n"
            return  # ← end the generator

        last = ""
        while True:
            try:
                content = path.read_text()
                if content != last:
                    last = content
                    # json.dumps escapes newlines → safe for SSE
                    yield f"data: {json.dumps(content)}\n\n"
            except Exception:
                pass
            await asyncio.sleep(1)

    return StreamingResponse(watch(), media_type="text/event-stream")


@app.get("/logs")
async def stream_docker_logs(agent: str):
    async def watch():
        path =  BASE_PATH / AGENT_FOLDERS/ agent / "session_log.txt"
        # Fetch the last 100 lines and stream new ones continuously
        cmd = f"tail -n 100 -f {path}"
        process = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
        )
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            yield f"data: {line.decode().strip()}\n\n"

    return StreamingResponse(watch(), media_type="text/event-stream")


from fastapi.responses import FileResponse


@app.get("/kill")
async def kill_agent(agent: str):
    await asyncio.create_subprocess_shell(f"docker kill {agent}")
    return JSONResponse({"status": "killed"})


@app.get("/logs/download")
async def download_logs(agent: str):
    path =  BASE_PATH / AGENT_FOLDERS/ agent / "session_log.txt"
    if not path.exists():
        return {"error": "File not found"}
    return FileResponse(path, media_type="text/plain", filename=f"{agent}_session_log.txt")


@app.get("/logs/download_payload")
async def download_payload(agent: str):
    path = BASE_PATH / AGENT_FOLDERS / agent / "PAYLOAD.zip"
    if not path.exists():
        return {"error": "File not found"}
    return FileResponse(path, media_type="text/plain", filename=f"{agent}_PAYLOAD.zip")


@app.post("/message")
async def write_message(request: Request):
    data = await request.json()
    agent, text = data.get("agent"), data.get("text")
    if agent and text:
        target_file = BASE_PATH / AGENT_FOLDERS/ agent / "INCOMING_MESSAGE.md"
        with open(target_file, "a") as f:
            f.write(f"\n{text}\n")
    return JSONResponse({"status": "ok"})


@app.get("/launch")
async def launch(task: str, kb: str = ""):
    async def stream_output():
        if not ORCHESTRATOR_PY.exists():
            yield f"data: ERROR: File not found\n\n"
            return

        cmd = f"python3 -u {ORCHESTRATOR_PY} --task '{task}'"
        if kb:
            cmd += f" --kb '{kb}'"

        process = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, cwd=str(BASE_PATH)
        )

        while True:
            line = await process.stdout.readline()
            if not line:
                break
            yield f"data: {line.decode()}\n\n"

    return StreamingResponse(stream_output(), media_type="text/event-stream")



if __name__ == "__main__":
    print(f"Ready. Listening on Base path: {BASE_PATH}")
    uvicorn.run(app, host="0.0.0.0", port=5000)
