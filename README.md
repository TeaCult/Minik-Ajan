<p align="center">
  <img src="screenshots/minik-ajan-hero-banner.webp" alt="Minik-Ajan v3.5 — Autonomous Agent Engine with 6th-Sense Meta-Cognition, Urgency-Criticality First and Swarm Research" width="100%" />
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Release-v3.1.0-485e4e?style=flat-square&labelColor=14181b" alt="Release v3.1.0" />
  <img src="https://img.shields.io/badge/Python-3.11%E2%80%933.14-3a4540?style=flat-square&labelColor=14181b" alt="Python 3.11-3.14" />
  <img src="https://img.shields.io/badge/Engine-Single_Agent_Core-526058?style=flat-square&labelColor=14181b" alt="Single Agent Core" />
  <img src="https://img.shields.io/badge/Sandbox-Docker_%7C_Folder-3a4540?style=flat-square&labelColor=14181b" alt="Docker or Folder Sandbox" />
  <img src="https://img.shields.io/badge/Controls-6_Orthogonal_Switches-485e4e?style=flat-square&labelColor=14181b" alt="6 Orthogonal Switches" />
  <img src="https://img.shields.io/badge/License-MIT-2c3430?style=flat-square&labelColor=14181b" alt="MIT License" />
</p>

<p align="center">
  <b>A minimalistic agentic loop experimentation with its tools and some showcase innovative features around it. </b><br/>
  Works with cloud APIs, local Ollama or the signed-in Codex and AGY CLIs.<br/>
  Gives the intuition about how things work without reading thousands of lines of code being easy and cheap to experiment on.
</p>

<p align="center">
  <a href="#why-minik-ajan">Why Minik-Ajan</a> •
  <a href="#engine-architecture">Architecture</a> •
  <a href="#6th-sense-meta-cognition--urgency-criticality-first">6th-Sense & Urgency</a> •
  <a href="#model-selection">Models</a> •
  <a href="#session-controls">Control Switches</a> •
  <a href="#gpu-vram-governor-live-steering--search">GPU & Search</a> •
  <a href="#see-it-in-action">Showcase</a> •
  <a href="#benchmarks">Benchmarks</a> •
  <a href="#quick-start">Quick Start</a> •
  <a href="#reference">Reference</a>
</p>

---

## Why Minik-Ajan?

I needed a minimalistic agentic platform which is easy to read, understand and experiment on.  It's also like a showcase of my ideas and recent takes on what can be done with agentic loops. Safety is provided with some permission settings and docker container isolation. 


---

## Experimental Innovative Features



| Feature                             | Description                                                                                                                                                                                                                                                                    |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| **6th-Sense Meta-Cognition:**       | A JEV like System One utilization of current working model with the idea that malicious outside influence on the model can deviate its output from normal and may trigger a warning by the same model, folding the idea that "a model cannot reliably check itself" on itself. |
| **Urgency and Criticality check :** | Prioritizes critical facts, tightens output limits and directs tool usage being aware of wall clock time constraints.                                                                                                                                                          |
| **GPU-aware scheduling:**           | Protects against local model GPU crashes and reduces concurrent calls due to time constraints speeding up things when needed.                                                                                                                                                  |



---

### Old innovations ~ today's Standards :

| Models and agents          | **Model selection and delegation**           | Choose separate main and worker models for each chat. Use the Codex or AGY CLI, local Ollama models or cloud APIs.                                                                                        |
| -------------------------- | -------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Models and agents          | **Swarm fan-out**                            | Run consecutive read-only subagent requests in parallel and return their findings to the main agent.                                                                                                      |
| Models and agents          | **Role-based teamwork**                      | Run a researcher, builder and reviewer in sequence with `/teamwork`. The researcher and reviewer are read-only. The builder can modify files in edit mode.                                                |
| Run controls               | **Time budget**                              | Share a wall-clock deadline across the agent and workers. Reserve the final 15% for synthesis and return the evidence collected so far if time expires.                                                   |
| Run controls               | **Independent step limit**                   | `/steps 10` pauses the agent after ten model calls, even if time remains. Reply `continue` to resume.                                                                                                     |
| Run controls               | **Loop detection**                           | Block repeated failed calls and stop the turn when identical tool batches recur or failures accumulate.                                                                                                   |
| Run controls               | **Live steering**                            | Send instructions during a run. The agent and active workers receive them before their next model step.                                                                                                   |
| Run controls               | **Cancellation**                             | Stop the main agent and its workers. For HTTP model calls, the harness closes active connections to interrupt generation.                                                                                 |
| Research and verification  | **Search rotation**                          | Rotate among available search providers, temporarily skip failing providers and fall back to Google News RSS.                                                                                             |
| Research and verification  | **Fact-checking**                            | Check proposed fetch URLs against known sources and load a playbook for comparing individual claims with evidence.                                                                                        |
| Research and verification  | **Verification**                             | Compare the proposed answer with the original task and recent tool activity. The reviewer can send the agent back to address a missing requirement.                                                       |
| Coding                     | **Grounded coding**                          | Locate code with `find_files` or `grep_search`. For files over 150 lines, outline symbols before reading targeted ranges. Make a minimal edit, inspect the diff, run relevant checks and report failures. |
| Coding                     | **Targeted code reading**                    | Use `file_outline` to find line numbers for Python symbols and Markdown headings, then `read_range` to inspect the relevant sections.                                                                     |
| Coding                     | **Stale-file protection**                    | Compare the file’s current hash with the one recorded at the last read. Require a fresh read if the contents changed.                                                                                     |
| Coding                     | **Precise editing**                          | Reject missing or ambiguous text matches by default and return a diff of successful edits.                                                                                                                |
| Workspaces and permissions | **Workspace selection**                      | Start with a fresh workspace or choose an approved project. Switch between Docker and Folder mode.                                                                                                        |
| Workspaces and permissions | **Permission controls**                      | Choose automatic execution, approval for commands or approval for every edit and command. Set filesystem access separately.                                                                               |
| Workspaces and permissions | **Plan and edit modes**                      | Use `/plan` for read-only investigation, then `/edit` to let the agent implement the plan.                                                                                                                |
| Conversations and memory   | **Chat branching**                           | Edit an earlier prompt or reply and continue in a new chat with a fresh workspace. The original conversation stays available.                                                                             |
| Conversations and memory   | **Fresh conversation in the same workspace** | Use `/new` to clear the active conversation context while keeping project files and session settings.                                                                                                     |
| Conversations and memory   | **Context compaction**                       | Condense older history while preserving the original task, system instructions, pinned skills and recent messages.                                                                                        |
| Conversations and memory   | **Persistent memory**                        | Save preferences across chats with `/remember`, edit `MEMORY.md` in the GUI or remove entries with `/forget`.                                                                                             |
| Conversations and memory   | **Learn a skill**                            | Use `/learn <name>` to turn recent conversation and optional notes into a reusable `SKILL.md`, then invoke it with `/<name>`.                                                                             |
| Interfaces and automation  | **Web UI and terminal**                      | Use the same slash commands in both interfaces, with command and skill autocomplete in the browser.                                                                                                       |
| Interfaces and automation  | **Run inspector**                            | Expand **Activity** to inspect each worker’s model, tool calls and outputs. View modified files, Git diffs and pinned skills in the inspector.                                                            |
| Interfaces and automation  | **Resumable live feed**                      | After a browser disconnect, resume streaming from the last received event.                                                                                                                                |
| Interfaces and automation  | **Export**                                   | Copy or save the full conversation, or use `/pack` to generate a `REPORT.md` and downloadable workspace ZIP.                                                                                              |
| Interfaces and automation  | **Scriptable CLI**                           | Use `--task` and `--once` to run a single prompt from a script. Use `--session-id` to resume an existing session.                                                                                         |
| Reliability and privacy    | **Tool-call fallback**                       | Convert a tool request emitted as JSON text into a structured tool call.                                                                                                                                  |
| Reliability and privacy    | **Automatic retries**                        | Retry model requests after rate limits and selected server errors, with increasing delays bounded by the turn deadline.                                                                                   |
| Reliability and privacy    | **Secret redaction**                         | Mask recognized credential patterns in tool output and count redactions.                                                                                                                                  |

---



## See It in Action



The sidebar shows **AGY Gemini Neon Low** as the main model and **Codex Luna** as the worker model. The main agent handled this question with **12 tool calls and zero subagents**. The chat shows progress warnings, a Turkish Markdown reply and the controls for copying, editing and saving the conversation.



<p align="center">
  <img src="screenshots/model_selection_research.jpg" alt="Model selectors, session controls and a Turkish research reply with 12 tool calls and no subagents" width="100%" />
</p>



---



### Street Fighter II netplay demonstration (v3.0)

The Docker session used DeepSeek V4.1 Flash to build a browser lobby with solo play and two-player rooms. The screenshots show the initial request, the lobby and startup screen, and the agent investigating missing emulator files beside the game preview.

<p align="center">
  <img src="screenshots/v3_01_prompt_and_setup.jpeg" alt="Docker session with the initial request, context settings and grounded-coding skill load" width="100%" />
  <br/><sub>Project request and skill setup</sub>
</p>

<p align="center">
  <img src="screenshots/v3_04_netplay_lobby_and_match.jpeg" alt="Solo and two-player lobby controls beside the emulator startup screen" width="100%" />
  <br/><sub>Lobby controls and emulator startup</sub>
</p>

<p align="center">
  <img src="screenshots/v3_03_sf2_live_side_by_side.jpeg" alt="Game preview beside Minik-Ajan investigating missing emulator files" width="100%" />
  <br/><sub>Game preview and live troubleshooting</sub>
</p>

### Verified Local GPU Swarm Telemetry (`v3.1`, `lfm3:latest` on AMD RX 7600 XT 16 GB)

Measured on an unconstrained 4-worker parallel news cross-check swarm (`OLLAMA_NUM_PARALLEL=6`, `49,152` context, `q8_0` KV cache, 3-way `~/.netrc` search rotation):

| Metric                        | Observed Result                                                                           |
|:----------------------------- |:----------------------------------------------------------------------------------------- |
| **Workers & Status**          | 4 parallel workers · `completed`                                                          |
| **Total Wall Time & Tokens**  | `374s` · `185.6K` total tokens (`48.2K` completion) · `$0.00` local cost                  |
| **Peak GPU VRAM**             | `6.85 GB / 17.16 GB` (`39.9%`, governed well below `90%` ceiling)                         |
| **6th-Sense `/meta-cog`**     | 2 progress checks (`1.47s`, `2.52s`, both `[OK]`)                                         |
| **`/fact-check` Guard**       | Screens fetch URLs before tool execution. Final answer claims require a separate check.   |
| **Socket Cancellation Check** | Stop / deadline hangup verified in `1.20s` (`Ollama cancel task` -> `all slots are idle`) |

---

## Benchmarks

### Harness Efficiency Baseline (`DeepSeek-V4.1-Flash`, v3.0 Harbor Suite)

On a 20-task fixed-model pure-harness evaluation (`deepseek-ai/DeepSeek-V4.1-Flash` via Harbor):

| Harness             | Passed      | Exceptions | Total Tokens | Total Cost   |
|:------------------- |:-----------:|:----------:| ------------:| ------------:|
| **`minik-ajan-v3`** | **20 / 20** | **0**      | 493,281      | **$0.02417** |
| `terminus-2`        | 20 / 20     | 0          | 459,876      | —            |
| `opencode`          | 15 / 20     | 13         | 739,669      | —            |

*(20 synthetic harness tasks evaluate architectural efficiency and reliability rather than full leaderboard standing; on a 5-task official Terminal-Bench 2.0 pilot, `minik-ajan-v3` passed `4/5` for `$0.045` total. Full per-task tables and the reproducible Harbor generator live in [`BENCHMARKS.md`](BENCHMARKS.md).)*

---

## Quick Start

### 1. Install Minimal Dependencies (Python 3.11–3.14)

```bash
git clone https://github.com/TeaCult/Minik-Ajan.git
cd Minik-Ajan
pip install -r requirements.txt
```

### 2. Configure Credentials Safely via `~/.netrc` (Recommended)

Store API keys outside the repository in `~/.netrc` (`chmod 600 ~/.netrc`)—or copy `config.env.example` to `config.env` for local overrides:

```netrc
# LLM Providers (configure any one or more)
machine api.deepinfra.com
  password YOUR_DEEPINFRA_API_KEY

machine api.deepseek.com
  password YOUR_DEEPSEEK_API_KEY

machine openrouter.ai
  password YOUR_OPENROUTER_API_KEY

# Optional Web Search Rotation (falls back cleanly to DuckDuckGo + Google News RSS if omitted)
machine api.search.brave.com
  password YOUR_BRAVE_SEARCH_KEY

machine google.serper.dev
  password YOUR_SERPER_DEV_KEY
```

### 3. Launch Web Control Center or Interactive CLI

```bash
# Web Control Center (stdlib HTTP/SSE server, default http://localhost:8080)
python3 server.py

# Interactive CLI in Docker mode (default — mounts only /workspace, host keys never enter container)
python3 orchestrator.py --mode docker

# Explicit host execution in Folder mode
python3 orchestrator.py --mode folder --workspace /path/to/your/repo
```

The web server listens on loopback by default. Register the first owner locally before enabling LAN access. Existing accounts can sign in.

#### Try a mixed-model run

With a DeepInfra key configured and the AGY CLI signed in, enter these commands one at a time in a new chat.

```text
/model deepinfra deepseek-ai/DeepSeek-V4.1-Flash
/model worker agy helium
/swarm-research on
/budget 5m
```

Ask the main agent to delegate a focused question to a read-only worker and summarize its answer. Expand **Activity** to inspect the worker’s model, messages and tool calls. The five-minute budget covers the whole turn. Each worker can have a shorter deadline.

**Permissions** control when the agent asks. Auto runs ordinary commands and edits without prompts. Ask prompts for commands. Strict also prompts for each file mutation. Skill downloads and sudo have their own approval gates. Plan mode remains read-only.

**Filesystem access** controls where tools run. New sessions start with Workspace only. In Folder mode, install bubblewrap (bwrap) on Linux for isolated commands with read-only system tools, private temporary storage and a writable project. Docker commands use only the project mount and the container filesystem. Both modes allow network access. If isolation fails, command execution fails closed.

Use /access ask for individual outside file requests. Choose /access host for outside paths and unrestricted Folder commands under your account. Full host access is for trusted projects and gives commands access to your personal files. The Web UI exposes these settings alongside /permissions. Changes persist per session and apply to sub-agents. Switch back with /access workspace.

For a hands-off project demo, use **Auto** with **Workspace only**. For trusted host commands, select **Folder** and **Full host access**. Web approvals use a per-session queue. Passwords for direct sudo commands go to sudo over stdin. Skill downloads check the source and every redirect. Regular file reads are limited to 5 MiB. Public web fetches check each destination and limit responses to 2 MiB. Full host access permits local web endpoints.

Choose **Fresh workspace** for a new per-chat directory. To offer existing projects, set `MINIK_ALLOWED_WORKSPACE_ROOTS` to their absolute paths separated by the platform path separator and restart the server.

```bash
MINIK_ALLOWED_WORKSPACE_ROOTS=/path/to/project:/path/to/second-project python3 server.py
```

The UI lists approved projects after sign-in. Older chats using external projects require the same approval. Both Docker and Folder mode support these choices. For trusted LAN access set `MINIK_ALLOW_LAN=1` and `MINIK_HOST` to the desired IPv4 address.

### 4. Running Against Local GPU Ollama (Parallel Swarms)

```bash
# Terminal 1: Start Ollama with parallel slots for swarm workers
OLLAMA_NUM_PARALLEL=6 OLLAMA_MAX_LOADED_MODELS=1 OLLAMA_KV_CACHE_TYPE=q8_0 \
  ollama serve

# Terminal 2: Point Minik-Ajan at your local Ollama OpenAI-compatible endpoint
LLM_PROVIDER=ollama \
OLLAMA_URL=http://127.0.0.1:11434 \
MODEL_NAME=lfm3:latest \
MINIK_SWARM_MODE=auto MINIK_GPU_MONITOR=1 \
MINIK_PORT=8090 \
  python3 server.py
```

---

## Architecture

| File                                                        | Responsibility                                                                      |
|:----------------------------------------------------------- |:----------------------------------------------------------------------------------- |
| [wrapper.py](wrapper.py)                                    | Session state, turn loop, tool batch execution, cancellation and budget handling    |
| [simple_robust_tools.py](simple_robust_tools.py)            | Tool registry, permissions, workspace execution, file operations, search and skills |
| [llm.py](internal_tools/llm.py)                             | OpenAI-compatible model client, cancellation, retries and Ollama synthesis          |
| [models.py](internal_tools/models.py)                       | Model discovery, selection and direct one-shot calls to Codex and AGY               |
| [turn.py](internal_tools/turn.py)                           | Tool call parsing, context compaction, loop detection, progress and syntax checks   |
| [commands.py](internal_tools/commands.py)                   | Slash commands, learning and packaging                                              |
| [swarm.py](internal_tools/swarm.py)                         | Optional workers, parallel dispatch and teamwork                                    |
| [review.py](internal_tools/review.py)                       | Optional URL grounding, progress critic and goal audit                              |
| [resources.py](internal_tools/resources.py)                 | Optional GPU and Ollama telemetry                                                   |
| [markdown.py](internal_tools/markdown.py)                   | Markdown parsing for Web UI events                                                  |
| [orchestrator.py](orchestrator.py)                          | Interactive terminal                                                                |
| [server.py](server.py) and [web/index.html](web/index.html) | HTTP, authentication, approvals, events and browser UI                              |

To follow a turn, start at `AgentSession.send` in [wrapper.py](wrapper.py), then read `_run_steps` and `_execute_tool_batch`. The tool registry in [simple_robust_tools.py](simple_robust_tools.py) connects the schemas shown to the model with their Python handlers.

Run the regression suite from the repository root after installing the requirements. The tests use temporary workspaces and mock model replies.

```bash
python3 -m unittest discover -s tests
```

New sessions start without automatic workers, GPU monitoring, fact-checking, the progress critic or the extra goal audit. Existing sessions retain saved settings. Use /teamwork for a single coordinated task or /swarm-research auto to enable worker tools for the session. Use /gpu on to enable GPU-based limits when running local models.

Built-in playbooks under [`SKILLS/`](SKILLS/): `grounded-coding`, `swarm-research`, and `fact-check` (plus dynamic `/learn <name>` skill distillation).

---

## Reference

<details>
<summary><b>Unified Slash Commands (CLI & Web UI)</b></summary>

| Command                                                        | Action                                                                                                      |
|:-------------------------------------------------------------- |:----------------------------------------------------------------------------------------------------------- |
| `/meta-cog [on\|off]`                                          | Toggle the progress critic (`ok \| warn \| abort` + `steer`)                                                |
| `/fact-check [on\|off\|<claim>]`                               | Toggle the fetch URL guard and `fact-check` skill (or run a check immediately)                              |
| `/urgency [on\|off]`                                           | Toggle critical-info-first policy and `45% / 20% / 0%` compression gates                                    |
| `/model [provider model]` / `/model worker <provider> [model]` | List or select the main and worker models                                                                   |
| `/budget [<sec>\|auto\|off]`                                   | Set wall-clock deadline (`30s` classic / `120s` swarm defaults, custom seconds/minutes, or `off`)           |
| `/swarm-research [on\|auto\|off]`                              | Control parallel `ThreadPoolExecutor` fan-out & `swarm-research` playbook                                   |
| `/turn-control [on\|off]`                                      | Toggle hard failed-tool/cycle loop breaker & mandatory `🔵 <what> in order to <why>` narration              |
| `/stop` (`/cancel`, `/abort`)                                  | Lock-free immediate stop interrupting active LLM sockets and sub-agents                                     |
| `/plan` / `/edit`                                              | Mechanically block edits & shell (`plan`) or restore full execution (`edit`)                                |
| `/docker` / `/folder`                                          | Switch between isolated Docker container mode and Folder mode with Linux bubblewrap or explicit host access |
| `/permissions [auto\|ask\|strict]`                             | Set live approval policy inherited by all spawned sub-agents                                                |
| /access [workspace\|ask\|host]                                 | Set filesystem scope for the session and its workers                                                        |
| `/teamwork <goal>`                                             | Run coordinated `Researcher (read-only) -> Builder -> Reviewer (read-only)` pipeline                        |
| `/compact` / `/limit <tokens>`                                 | Manual compaction or live auto-compact context ceiling (`2,000`–`250,000` tokens)                           |
| `/steps <number >= 3\|off>` / `/verify [on\|off]`              | Set the parent turn step limit (default 25), disable it with off, or toggle final goal double-check         |
| /gpu [on\|off]                                                 | Toggle resource monitoring and GPU-based limits                                                             |
| `/remember <note>` / `/memory` / `/forget <kw>`                | Manage persistent per-user `MEMORY.md` across sessions                                                      |
| `/learn <name> [notes]` / `/<skill>`                           | Distill session lessons into `SKILLS/<name>/SKILL.md` or pin any installed skill                            |
| `/pack [zip_name]`                                             | Write `REPORT.md` and zip clean workspace deliverables (excludes `.git` and secrets)                        |
| `/status` / `/new` / `/help`                                   | Inspect live runtime telemetry (switches, VRAM, `tok/s`, tokens, cost), reset thread, or show help          |

</details>

<details>
<summary><b>CLI Flags, Server Endpoints & Environment Variables</b></summary>

#### CLI Flags (`orchestrator.py` & `wrapper.py`)

| Flag                                 | Default                            | Description                                                                                       |
|:------------------------------------ |:---------------------------------- |:------------------------------------------------------------------------------------------------- |
| `--workspace <PATH>`                 | `AGENT_RUNS/<id>`                  | Target folder or Git repository. The wrapper defaults to AGENT_WORK_DIR or the current directory. |
| `--mode <docker\|folder>`            | `AGENT_EXEC_MODE` (`docker`)       | Execution runtime                                                                                 |
| `--agent-mode <edit\|plan>`          | `edit`                             | Initial read/write or mechanical read-only mode                                                   |
| `--permission <auto\|ask\|strict>`   | `AGENT_PERMISSION_POLICY` (`auto`) | Tool approval policy inherited by sub-agents                                                      |
| --access <workspace\|ask\|host>      | workspace                          | Filesystem scope for new sessions. Resumes retain their setting unless overridden.                |
| `--provider <NAME>` / `--model <ID>` | Auto-detected                      | Override provider (`deepseek`, `deepinfra`, `openrouter`, `ollama`, `codex`, `agy`) and model     |
| --task <TEXT>                        | —                                  | Run an initial prompt.                                                                            |
| `--max-steps <N>`                    | `MAX_STEPS` (`25`)                 | Maximum agent steps per turn                                                                      |
| --session-id <ID>                    | Generated                          | Session identifier. The orchestrator resumes under SESSIONS/.                                     |
| --once                               | Off                                | Orchestrator only. Exit after the initial task.                                                   |
| --session-dir <PATH>                 | Unset                              | Wrapper only. Store or resume a session in the specified directory.                               |
| --task-file <PATH>                   | Unset                              | Wrapper only. Read a prompt from a file.                                                          |
| --json-out <PATH>                    | Unset                              | Wrapper only. Save the result as JSON.                                                            |
| --keep-container                     | Off                                | Wrapper only. Keep the Docker container after the turn.                                           |

#### Key Environment Variables

| Variable                                                                             | Default                                 | Purpose                                                                                          |
|:------------------------------------------------------------------------------------ |:--------------------------------------- |:------------------------------------------------------------------------------------------------ |
| `LLM_PROVIDER`, `MODEL_NAME`                                                         | Auto                                    | Select provider (`deepseek`, `deepinfra`, `openrouter`, `ollama`, `codex`, `agy`) and model slug |
| `OLLAMA_URL`                                                                         | `http://127.0.0.1:11434`                | Ollama server for discovery and model calls                                                      |
| `DEEPSEEK_URL`, `DEEPINFRA_URL`, `OPENROUTER_URL`                                    | Provider defaults                       | Custom OpenAI-compatible base URL (e.g. local Ollama `http://127.0.0.1:11434/v1`)                |
| `CRITIC_MODEL`                                                                       | Current chat model                      | Optional model override for the progress critic on the same provider                             |
| MINIK_META_COG, MINIK_FACT_CHECK, MINIK_GPU_MONITOR, MINIK_VERIFY                    | 0                                       | Optional review and telemetry features                                                           |
| MINIK_URGENCY, MINIK_TURN_CONTROL                                                    | 1                                       | Progressive compression and loop guard                                                           |
| `MINIK_DEFAULT_BUDGET`, `MINIK_CLASSIC_BUDGET_S`, `MINIK_SWARM_BUDGET_S`             | `1`, `30`, `120`                        | Default wall-clock budget enablement and classic/swarm seconds                                   |
| `MINIK_SWARM_MODE`, `MINIK_MAX_PARALLEL_WORKERS`                                     | off, 6                                  | Swarm trigger mode (`on \| auto \| off`) and hard worker cap (`1..12`)                           |
| `MINIK_SEARCH_GLOBAL_INTERVAL_S`, `MINIK_DDG_MIN_INTERVAL_S`, `MINIK_DDG_COOLDOWN_S` | `0.5`, `2.0`, `60.0`                    | Cross-worker search throttle and DuckDuckGo rate/circuit-breaker tuning                          |
| `ALLOW_FOLDER_FALLBACK`                                                              | `0`                                     | Set to 1 to allow isolated Folder fallback when Docker is unavailable or fails to start.         |
| `AGENT_EXEC_MODE`, `MINIK_DOCKER_IMAGE`, `MINIK_DOCKER_MEM`, `MINIK_DOCKER_CPUS`     | `docker`, `python:3.12-slim`, `2g`, `2` | Sandbox mode and container resource limits                                                       |
| `REDACT_SECRETS`, `STRICT_READ_BEFORE_EDIT`, `AGENT_LANG`                            | `1`, `1`, `auto`                        | Outbound secret scrubbing, SHA-256 edit locks, and response language (`auto \| en \| tr`)        |
| `MINIK_HOST`, `MINIK_PORT`                                                           | `127.0.0.1`, `8080`                     | IPv4 bind address and port for `server.py`                                                       |
| `MINIK_ALLOW_LAN`                                                                    | `0`                                     | Set to `1` to permit non-loopback binding                                                        |
| `MINIK_ALLOWED_WORKSPACE_ROOTS`                                                      | Empty                                   | Existing project directories available in the web UI                                             |

#### Web Server Endpoints (`server.py`)

- `GET /api/auth/status`, `POST /api/auth/register`, `POST /api/auth/login`, `POST /api/auth/logout`, `GET /api/me`
- `GET /api/sessions`, `POST /api/sessions`, `GET /api/sessions/<id>`, `DELETE /api/sessions/<id>`
- `POST /api/sessions/<id>/send`, `POST /api/sessions/<id>/stop`, `POST /api/sessions/<id>/permission (id, allow, optional sudo_password)`
- `GET /api/sessions/<id>/stream` (SSE), `GET /api/sessions/<id>/payload`
- `GET /api/memory`, `PUT /api/memory`

</details>

---

## License

MIT License — applies to the entire repository including the agent engine, Web Control Center, and `benchmarks/` harness evaluation suite (see [`LICENSE`](LICENSE) / [`LISANS`](LISANS)). Retention of the copyright and MIT license notice is required for any reuse or benchmark derivatives.
