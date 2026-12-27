<p align="center">
  <img src="docs/assets/hero-banner.svg" alt="Minik-Ajan v3.1 — Modular Autonomous Agent Engine" width="100%" />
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
  <b>A personal research prototype for experimenting with coding agents, model routing and parallel research.</b><br/>
  Pick a main model and a separate worker model for each chat. Run cloud APIs, local Ollama or the signed-in Codex and AGY CLIs.<br/>
  Inspect tool calls, change review settings during a run and branch a conversation from an earlier message.
</p>

<p align="center">
  <a href="#why-minik-ajan">Why Minik-Ajan</a> •
  <a href="#engine-architecture">Architecture</a> •
  <a href="#6th-sense-meta-cognition--urgency-criticality-first">6th-Sense &amp; Urgency</a> •
  <a href="#model-selection">Models</a> •
  <a href="#session-controls">Control Switches</a> •
  <a href="#gpu-vram-governor-live-steering--search">GPU &amp; Search</a> •
  <a href="#see-it-in-action">Showcase</a> •
  <a href="#benchmarks">Benchmarks</a> •
  <a href="#quick-start">Quick Start</a> •
  <a href="#reference">Reference</a>
</p>

---

## Why Minik-Ajan?

Minik-Ajan starts with one agent, one workspace and one tool loop. Read the turn sequence in [wrapper.py](wrapper.py), then follow the model client and tool handlers in [internal_tools](internal_tools) and [simple_robust_tools.py](simple_robust_tools.py). The Web UI and advanced features load on demand.

- **Inspectable control plane:** Read every loop guard, meta-cognitive check, budget gate, and compaction rule top-to-bottom without hunting across abstraction layers.
- **Engine-level reliability:** Hard Python failed-tool and cycle loop breakers, fetch URL provenance checks, socket-closing cancellation, and a local `<90%` VRAM governor protect both cloud runs and consumer GPUs.
- **Mixed-model experiments:** Keep a coordinator on DeepSeek Flash and delegate research to AGY, Codex or a local Ollama model. The model choices persist per chat.
- **Reproducible conversations:** Expand each worker’s activity, copy the full transcript and branch from an edited message. The new chat starts with a fresh workspace.

---

## Engine Architecture

```mermaid
flowchart LR
    subgraph UI["Interfaces & Live Control"]
        WEB["Web Control Center<br/>server.py · SSE · /stop · _inbox"]
        CLI["Interactive REPL<br/>orchestrator.py · TTY"]
    end

    subgraph CORE["AgentSession Control Plane (wrapper.py)"]
        LOOP["ReAct Execution Loop<br/>+ Mid-Flight _inbox Drain"]
        MC["6th-Sense Meta-Cog<br/>Jev JSON Watchdog"]
        UG["Urgency & Budget<br/>45% / 20% / 0% Gates"]
        FC["Fact-Check Guard<br/>Fetch URL Guard"]
        TC["Turn Control<br/>Loop Breaker + Intent"]
        SW["Swarm Fan-Out<br/>ThreadPoolExecutor"]
        LOOP --- MC
        LOOP --- UG
        LOOP --- FC
        LOOP --- TC
        LOOP --- SW
    end

    subgraph SYS["Resource & Execution Layer (simple_robust_tools.py)"]
        GOV["GPU VRAM Governor<br/>Under 90% Cap · Cloud No-op"]
        HTTP["Cancelable HTTP<br/>Socket-Closing http.client"]
        RT["ToolRuntime<br/>Docker Container | Folder"]
        SRCH["3-Way Search Rotation<br/>Serper · Brave · DDG (.netrc)"]
    end

    WEB --> LOOP
    CLI --> LOOP
    SW --> GOV
    LOOP --> HTTP
    LOOP --> RT
    RT --> SRCH
```

---

## 6th-Sense Meta-Cognition & Urgency-Criticality First

Minik-Ajan v3.1 separates **process-health sensing**, **criticality prioritization**, and **wall-clock deadlines** into independent mechanical subsystems instead of conflating them into a single prompt instruction.

### 1. 6th-Sense Meta-Cognition (`/meta-cog on|off`)

**The 6th-Sense Pattern:** Autonomous agents operating over untrusted web pages, shell outputs, and multi-agent fan-outs can drift, hallucinate, or absorb malicious external effects (prompt injection, poisoned tool payloads, or unexpected environment manipulation) while their main reasoning loop appears normal. Rather than paying for heavy verification on every turn, **6th-Sense Meta-Cognition** acts as a fast proprioceptive anomaly check: whenever the trajectory smells wrong—internal failure or suspicious outside influence—it becomes the trigger layer to steer, abort, or escalate to heavier inspection (routing audits to a larger `CRITIC_MODEL`, or triggering deeper deterministic/DSL-style and LLM-based verification).

**What `v3.1` executes today (`run_meta_critic` in `wrapper.py`):**

- **Out-of-band watchdog:** Audits compact step and tool-trace digests every two model steps and immediately after sub-agent fan-outs, isolated from the active worker's conversational thread.
- **Strict JSON verdict (`health` / `issue` / `steer`):** Returns `{"health": "ok" | "warn" | "abort", "issue": "...", "steer": "..."}` via fast non-thinking local Ollama `/api/chat` (`think: false`, `format: "json"`, ~1–3s) or routes the audit to any stronger model set in `CRITIC_MODEL`.
- **Mid-flight intervention & deterministic companions:** Injects a concise `steer` correction on `warn` and halts fatal grounding collapse or failure loops on `abort`, pairing with 0ms mechanical checks (`/fact-check` URL provenance, `_ToolLoopGuard`, and `REDACT_SECRETS`) and providing a clean extension seam for automated larger-model or DSL-rule escalation hooks on anomaly.

### 2. Urgency-Criticality First (`/urgency on|off`) & Wall-Clock Budget (`/budget <sec|auto|off>`)

`/urgency` controls *how* the engine prioritizes and compresses work; `/budget` controls *whether* a hard wall-clock timer is enforced.

| Mode Combination | Runtime Behavior |
| :--- | :--- |
| `/urgency on` + `/budget <sec\|auto>` | Injects the critical-facts-first policy and activates three progressive gates as remaining time drops: **Gate 1 (`<=45%`)** tightens reasoning and caps output to `2,560` tokens; **Gate 2 (`<=20%`)** asks the model to stop new searches/workers and caps output to `2,048` tokens; **Gate 3 (`<=15%`)** reserves time for final synthesis. Local Ollama uses think: false. The fallback makes one API attempt. |
| `/urgency on` + `/budget off` | Keeps the critical-facts-first system policy active and caps per-step generation to `2,560` tokens without enforcing a hard clock timeout. |
| `/urgency off` + `/budget <sec\|auto>` | Disables early `45%` / `20%` compression nudges while retaining the synthesis reserve and wall-clock deadline. |
| `/urgency off` + `/budget off` | Fully unconstrained wall-clock execution; **Stop** (`/stop`) and the `<90%` local VRAM ceiling always remain active. |

The final 15% of a timed turn is reserved for synthesis. Tools, model calls, retries, verification and subagents share the turn deadline. At expiry the agent returns available evidence without starting another model call.

> **Why socket-closing HTTP matters:** Abandoning a blocked `requests.post` thread leaves the underlying TCP socket open, causing local Ollama servers to keep burning GPU slots on dead calls. Minik-Ajan routes cancelable LLM calls through a custom `http.client` transport (`_post_json_cancelable`) that closes the raw socket within ~200ms on Stop or deadline expiry so Ollama immediately logs `cancel task` and frees all GPU slots.

---

## Model selection

Use the **Main model** and **Worker model** menus or type \`/model\` to list choices. Each chat saves both selections. Type a slash command or skill prefix, use the arrow keys to select a suggestion, and press Tab to complete it. Escape closes the list.

- \`/model ollama qwen3:4b\` selects an installed Ollama model. Use a model that supports tool calls. Set \`OLLAMA_URL\` for a different Ollama server.
- \`/model deepinfra deepseek-ai/DeepSeek-V4.1-Flash\` selects a cloud model. DeepSeek and OpenRouter also accept explicit model IDs.
- \`/model codex sol\` or \`/model agy helium\` runs the corresponding signed-in CLI directly. Install the chosen CLI on the server's PATH. These one-shot calls receive the current task, a compact tool list and recent context. Minik-Ajan runs requested tools under the chat's permissions. Subscription limits still apply.
- \`/model worker agy helium\` gives workers a separate model. Use \`/model worker inherit\` to follow the main selection and \`/model default\` to restore the configured main model. Set models between turns.

Codex and AGY run directly in temporary directories with their existing sign-ins. Codex uses an ephemeral session with optional tools and bundled skills disabled. AGY uses a minimal agent profile with no tools. Minik-Ajan sends the current task and a bounded slice of recent context, then handles tool requests through its own permission checks. These integrations require the corresponding CLI on PATH.

## Session Controls

A turn starts with a user message. Each step is a model call that can request several tools or launch a batch of workers. The parent step limit and elapsed time limit are independent. Set them between turns with \`/steps 500\` and \`/budget 5m\`, or disable either with \`off\`. Parallel workers usually get 8 steps each, sequential workers 12, with a maximum of 20. They share the parent deadline and can have shorter deadlines.


Set controls in the Web UI sidebar, via `/` commands, or at startup via environment variables:

| Switch | Values | Default Env Var | Responsibility |
| :--- | :--- | :--- | :--- |
| /gpu | on or off | MINIK_GPU_MONITOR=0 | Monitor local GPU memory and adapt worker and context limits. |
| /verify | on or off | MINIK_VERIFY=0 | Request an additional model audit after tool use. Python syntax checks still run on explicit completion. |
| `/meta-cog` | `on \| off` | `MINIK_META_COG=0` | 6th-sense Jev process-health watchdog (`ok \| warn \| abort` + mid-flight `steer`). |
| `/fact-check` | `on \| off \| <claim>` | `MINIK_FACT_CHECK=0` | Checks proposed web_fetch_txt URLs against known sources when available, with RSS and prefix exceptions + pins `SKILLS/fact-check/SKILL.md`. |
| `/urgency` | `on \| off` | `MINIK_URGENCY=1` | Critical-info-first ordering, `2,560`-token cap, and `45% / 20% / 0%` compression gates when paired with `/budget`. |
| `/budget` | `<sec> \| auto \| off` | `MINIK_DEFAULT_BUDGET=1` (`30s` / `120s`) | Independent wall-clock deadline (`MINIK_CLASSIC_BUDGET_S`, `MINIK_SWARM_BUDGET_S`) enforced down to HTTP socket cancellation. |
| `/swarm-research` | `on \| auto \| off` | `MINIK_SWARM_MODE=off` | Parallel `ThreadPoolExecutor` sub-agent fan-out (`auto` activates when 2+ sub-agents run; `on` pins `SKILLS/swarm-research/SKILL.md`). |
| `/turn-control` | `on \| off` | `MINIK_TURN_CONTROL=1` | Hard Python failed-tool & identical-cycle loop breaker (`_ToolLoopGuard`) + mandatory `🔵 <what> in order to <why>` narration. |

---

## GPU VRAM Governor, Live Steering & Search

### Local GPU VRAM Governor (`<90%` Safety Ceiling)

When pointed at a localhost or LAN endpoint (`127.0.0.1`, `localhost`, RFC1918), `_LocalResourceGovernor` polls AMD sysfs (`mem_info_vram_used` / `mem_info_vram_total`), `nvidia-smi`, Ollama `/api/ps`, and rolling generation `tok/s`:

- **Automatic worker gating:** Scales down concurrent `ThreadPoolExecutor` fan-out workers as VRAM approaches `85%` and caps concurrency at `1` above `90%` so local multi-agent swarms do not trigger OOM or GTT spill crashes.
- **Adaptive pressure relief:** Automatically tightens working-memory compaction thresholds and per-step output caps under high VRAM pressure or throughput degradation.
- **Cloud auto-noop:** Immediately bypasses all GPU polling when talking to remote cloud endpoints.

### Live Interactive Control Center (`server.py`)

- **Markdown replies:** Assistant and team messages support headings, tables, lists, links and copyable code blocks. The browser shows raw HTML and image descriptions as text. Saved messages keep the original Markdown.
- **Lock-free Stop (`/stop`):** Clicking **Stop** or calling `POST /api/sessions/<id>/stop` interrupts active LLM calls, sub-agents, and tool batches without waiting for the session mutex.
- **Mid-flight `_inbox` steering:** Messages sent while an agent or swarm is actively running slip straight into `_inbox`, are drained before the next LLM step, and propagate down into active sub-agents.
- **Activity:** Expand a turn, then a worker, then a tool call. **Output: Full** shows the saved output. Scrolling up pauses automatic scrolling until the turn finishes.
- **Edit:** Branch from a user message or assistant reply. The new chat has a fresh workspace and the visible dialogue up to the edit. The original chat remains available.
- **Copy and save:** Copy a single message or tool result, or use **Copy chat** and **Save chat** for the entire recorded timeline, including collapsed activity and older events. The download is a UTF-8 text file. Status messages and review warnings place Copy alongside the text.
- **Live Meta-Cog:** Toggle the progress critic during a run. It checks the next eligible step using the latest eight tool results.
- **Mandatory intent narration:** Every turn announces `🔵 <what> in order to <why>` before executing tool calls (toggleable via `/turn-control`).

### Resilient 3-Way `~/.netrc` Web Search Rotation

To eliminate single-provider rate limits and hangs during parallel research swarms, `web_search` in `simple_robust_tools.py` runs:

- **Global cross-worker throttle:** Coordinates all concurrent workers through a shared minimum interval (`MINIK_SEARCH_GLOBAL_INTERVAL_S`, default `0.5s`).
- **3-way round-robin rotation:** Cycles across **Serper.dev**, **Brave Search**, and **DuckDuckGo Lite**, backed by 60-second per-provider circuit breakers (`MINIK_DDG_COOLDOWN_S`) and a locale-aware Google News RSS + stdlib XML RSS parser fallback.
- **Zero-repo credentials:** Reads `api.search.brave.com` and `google.serper.dev` keys directly from `~/.netrc` (`chmod 600`), with resilient block parsing and outbound `BSA*` secret redaction (`REDACT_SECRETS=1`).

---

## See It in Action

### Budget- & Urgency-Controlled, Meta-Cognitively Checked Outcome (`v3.1`, Local `lfm3:latest`, `$0.00`)

A live local GPU run (`lfm3:latest`, `36.4%` VRAM at `94.5 t/s`, `$0.000000` cost) with **`Meta-Cog: ON`**, **`Fact-Check: ON`**, **`Urgency: ON`**, **`Turn-Ctrl: ON`**, **`Verify: ON`**, and a **`60s` wall-clock `/budget`**. After the prior turn halted cleanly at `budget_reached`, the follow-up converged under `/urgency` compression in **`38.77s`** with `🔵` intent narration, a single foldable tool tray (`<ui-show-trimmed>`), `Double-check OK`, and a cross-checked bilingual briefing.

<p align="center">
  <img src="screenshots/v31_budget_urgency_metacog_live.jpg" alt="Minik-Ajan v3.1 live Web Control Center showing a successful 60s budget- and urgency-controlled, meta-cognitively checked run on local lfm3:latest" width="92%" />
</p>

### Compact v3.0 Showcase — Autonomous Street Fighter II Netplay Build (`DeepSeek-V4.1-Flash`, `~$0.058`)

In one Docker-isolated session (`~$0.058`), Minik-Ajan researched EmulatorJS cores, built an HTTP Range ZIP extractor and Python Socket.IO netplay backend, fixed missing WASM assets, and delivered working 1P Solo + 2P Netplay modes:

<table>
  <tr>
    <td width="50%" align="center">
      <img src="screenshots/v3_01_prompt_and_setup.jpeg" alt="Docker Mode Prompt & Skill Pinning" width="100%" /><br/>
      <sub>Docker mode prompt &amp; <code>/grounded-coding</code> skill</sub>
    </td>
    <td width="50%" align="center">
      <img src="screenshots/v3_02_live_narration_and_sidebar.jpeg" alt="Live Narration & Sidebar Controls" width="100%" /><br/>
      <sub>Live <code>🔵</code> narration, context meter &amp; slash bar</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <img src="screenshots/v3_03_sf2_live_side_by_side.jpeg" alt="Live Playable Street Fighter II Side-by-Side" width="100%" /><br/>
      <sub>Playable Street Fighter II side-by-side</sub>
    </td>
    <td width="50%" align="center">
      <img src="screenshots/v3_04_netplay_lobby_and_match.jpeg" alt="1P Solo / 2P Netplay Lobby & Running Match" width="100%" /><br/>
      <sub>1P Solo / 2P Netplay lobby &amp; live match</sub>
    </td>
  </tr>
</table>

### Verified Local GPU Swarm Telemetry (`v3.1`, `lfm3:latest` on AMD RX 7600 XT 16 GB)

Measured on an unconstrained 4-worker parallel news cross-check swarm (`OLLAMA_NUM_PARALLEL=6`, `49,152` context, `q8_0` KV cache, 3-way `~/.netrc` search rotation):

| Metric | Observed Result |
| :--- | :--- |
| **Workers & Status** | 4 parallel workers · `completed` |
| **Total Wall Time & Tokens** | `374s` · `185.6K` total tokens (`48.2K` completion) · `$0.00` local cost |
| **Peak GPU VRAM** | `6.85 GB / 17.16 GB` (`39.9%`, governed well below `90%` ceiling) |
| **6th-Sense `/meta-cog`** | 2 Jev JSON audits (`1.47s`, `2.52s`, both `[OK]`) |
| **`/fact-check` Guard** | Screens fetch URLs before tool execution. Final answer claims require a separate check. |
| **Socket Cancellation Check** | Stop / deadline hangup verified in `1.20s` (`Ollama cancel task` -> `all slots are idle`) |

---

## Benchmarks

### Harness Efficiency Baseline (`DeepSeek-V4.1-Flash`, v3.0 Harbor Suite)

On a 20-task fixed-model pure-harness evaluation (`deepseek-ai/DeepSeek-V4.1-Flash` via Harbor):

| Harness | Passed | Exceptions | Total Tokens | Total Cost |
| :--- | :---: | :---: | ---: | ---: |
| **`minik-ajan-v3`** | **20 / 20** | **0** | 493,281 | **$0.02417** |
| `terminus-2` | 20 / 20 | 0 | 459,876 | — |
| `opencode` | 15 / 20 | 13 | 739,669 | — |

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

| File | Responsibility |
| :--- | :--- |
| [wrapper.py](wrapper.py) | Session state, turn loop, tool batch execution, cancellation and budget handling |
| [simple_robust_tools.py](simple_robust_tools.py) | Tool registry, permissions, workspace execution, file operations, search and skills |
| [llm.py](internal_tools/llm.py) | OpenAI-compatible model client, cancellation, retries and Ollama synthesis |
| [models.py](internal_tools/models.py) | Model discovery, selection and direct one-shot calls to Codex and AGY |
| [turn.py](internal_tools/turn.py) | Tool call parsing, context compaction, loop detection, progress and syntax checks |
| [commands.py](internal_tools/commands.py) | Slash commands, learning and packaging |
| [swarm.py](internal_tools/swarm.py) | Optional workers, parallel dispatch and teamwork |
| [review.py](internal_tools/review.py) | Optional URL grounding, progress critic and goal audit |
| [resources.py](internal_tools/resources.py) | Optional GPU and Ollama telemetry |
| [markdown.py](internal_tools/markdown.py) | Markdown parsing for Web UI events |
| [orchestrator.py](orchestrator.py) | Interactive terminal |
| [server.py](server.py) and [web/index.html](web/index.html) | HTTP, authentication, approvals, events and browser UI |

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
<summary><b>Unified Slash Commands (CLI &amp; Web UI)</b></summary>

| Command | Action |
| :--- | :--- |
| `/meta-cog [on\|off]` | Toggle 6th-sense Jev process-health watchdog (`ok \| warn \| abort` + `steer`) |
| `/fact-check [on\|off\|<claim>]` | Toggle the fetch URL guard and `fact-check` skill (or run a check immediately) |
| `/urgency [on\|off]` | Toggle critical-info-first policy and `45% / 20% / 0%` compression gates |
| `/model [provider model]` / `/model worker <provider> [model]` | List or select the main and worker models |
| `/budget [<sec>\|auto\|off]` | Set wall-clock deadline (`30s` classic / `120s` swarm defaults, custom seconds/minutes, or `off`) |
| `/swarm-research [on\|auto\|off]` | Control parallel `ThreadPoolExecutor` fan-out & `swarm-research` playbook |
| `/turn-control [on\|off]` | Toggle hard failed-tool/cycle loop breaker & mandatory `🔵 <what> in order to <why>` narration |
| `/stop` (`/cancel`, `/abort`) | Lock-free immediate stop interrupting active LLM sockets and sub-agents |
| `/plan` / `/edit` | Mechanically block edits & shell (`plan`) or restore full execution (`edit`) |
| `/docker` / `/folder` | Switch between isolated Docker container mode and Folder mode with Linux bubblewrap or explicit host access |
| `/permissions [auto\|ask\|strict]` | Set live approval policy inherited by all spawned sub-agents |
| /access [workspace\|ask\|host] | Set filesystem scope for the session and its workers |
| `/teamwork <goal>` | Run coordinated `Researcher (read-only) -> Builder -> Reviewer (read-only)` pipeline |
| `/compact` / `/limit <tokens>` | Manual compaction or live auto-compact context ceiling (`2,000`–`250,000` tokens) |
| `/steps <number >= 3\|off>` / `/verify [on\|off]` | Set the parent turn step limit (default 25), disable it with off, or toggle final goal double-check |
| /gpu [on\|off] | Toggle resource monitoring and GPU-based limits |
| `/remember <note>` / `/memory` / `/forget <kw>` | Manage persistent per-user `MEMORY.md` across sessions |
| `/learn <name> [notes]` / `/<skill>` | Distill session lessons into `SKILLS/<name>/SKILL.md` or pin any installed skill |
| `/pack [zip_name]` | Write `REPORT.md` and zip clean workspace deliverables (excludes `.git` and secrets) |
| `/status` / `/new` / `/help` | Inspect live runtime telemetry (switches, VRAM, `tok/s`, tokens, cost), reset thread, or show help |

</details>

<details>
<summary><b>CLI Flags, Server Endpoints &amp; Environment Variables</b></summary>

#### CLI Flags (`orchestrator.py` & `wrapper.py`)

| Flag | Default | Description |
| :--- | :--- | :--- |
| `--workspace <PATH>` | `AGENT_RUNS/<id>` | Target folder or Git repository. The wrapper defaults to AGENT_WORK_DIR or the current directory. |
| `--mode <docker\|folder>` | `AGENT_EXEC_MODE` (`docker`) | Execution runtime |
| `--agent-mode <edit\|plan>` | `edit` | Initial read/write or mechanical read-only mode |
| `--permission <auto\|ask\|strict>` | `AGENT_PERMISSION_POLICY` (`auto`) | Tool approval policy inherited by sub-agents |
| --access <workspace\|ask\|host> | workspace | Filesystem scope for new sessions. Resumes retain their setting unless overridden. |
| `--provider <NAME>` / `--model <ID>` | Auto-detected | Override provider (`deepseek`, `deepinfra`, `openrouter`, `ollama`, `codex`, `agy`) and model |
| --task <TEXT> | — | Run an initial prompt. |
| `--max-steps <N>` | `MAX_STEPS` (`25`) | Maximum agent steps per turn |
| --session-id <ID> | Generated | Session identifier. The orchestrator resumes under SESSIONS/. |
| --once | Off | Orchestrator only. Exit after the initial task. |
| --session-dir <PATH> | Unset | Wrapper only. Store or resume a session in the specified directory. |
| --task-file <PATH> | Unset | Wrapper only. Read a prompt from a file. |
| --json-out <PATH> | Unset | Wrapper only. Save the result as JSON. |
| --keep-container | Off | Wrapper only. Keep the Docker container after the turn. |

#### Key Environment Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `LLM_PROVIDER`, `MODEL_NAME` | Auto | Select provider (`deepseek`, `deepinfra`, `openrouter`, `ollama`, `codex`, `agy`) and model slug |
| `OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama server for discovery and model calls |
| `DEEPSEEK_URL`, `DEEPINFRA_URL`, `OPENROUTER_URL` | Provider defaults | Custom OpenAI-compatible base URL (e.g. local Ollama `http://127.0.0.1:11434/v1`) |
| `CRITIC_MODEL` | Active `MODEL_NAME` | Dedicated model for `/meta-cog` Jev JSON health checks |
| MINIK_META_COG, MINIK_FACT_CHECK, MINIK_GPU_MONITOR, MINIK_VERIFY | 0 | Optional review and telemetry features |
| MINIK_URGENCY, MINIK_TURN_CONTROL | 1 | Progressive compression and loop guard |
| `MINIK_DEFAULT_BUDGET`, `MINIK_CLASSIC_BUDGET_S`, `MINIK_SWARM_BUDGET_S` | `1`, `30`, `120` | Default wall-clock budget enablement and classic/swarm seconds |
| `MINIK_SWARM_MODE`, `MINIK_MAX_PARALLEL_WORKERS` | off, 6 | Swarm trigger mode (`on \| auto \| off`) and hard worker cap (`1..12`) |
| `MINIK_SEARCH_GLOBAL_INTERVAL_S`, `MINIK_DDG_MIN_INTERVAL_S`, `MINIK_DDG_COOLDOWN_S` | `0.5`, `2.0`, `60.0` | Cross-worker search throttle and DuckDuckGo rate/circuit-breaker tuning |
| `ALLOW_FOLDER_FALLBACK` | `0` | Set to 1 to allow isolated Folder fallback when Docker is unavailable or fails to start. |
| `AGENT_EXEC_MODE`, `MINIK_DOCKER_IMAGE`, `MINIK_DOCKER_MEM`, `MINIK_DOCKER_CPUS` | `docker`, `python:3.12-slim`, `2g`, `2` | Sandbox mode and container resource limits |
| `REDACT_SECRETS`, `STRICT_READ_BEFORE_EDIT`, `AGENT_LANG` | `1`, `1`, `auto` | Outbound secret scrubbing, SHA-256 edit locks, and response language (`auto \| en \| tr`) |
| `MINIK_HOST`, `MINIK_PORT` | `127.0.0.1`, `8080` | IPv4 bind address and port for `server.py` |
| `MINIK_ALLOW_LAN` | `0` | Set to `1` to permit non-loopback binding |
| `MINIK_ALLOWED_WORKSPACE_ROOTS` | Empty | Existing project directories available in the web UI |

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
