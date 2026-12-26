# Minik-Ajan v3.0 (English & Türkçe)

### 💡 Core Philosophy & Value Proposition / Temel Fikir ve Katma Değer

**Why Minik-Ajan Exists (EN):** The core idea behind **Minik-Ajan** is to provide a fast, transparent, zero-boilerplate laboratory for **testing agentic hypotheses, slash-command workflows, and custom memory structures** (user-scoped `MEMORY.md`, pinned `SKILL.md` playbooks, context compaction, permission-inheriting `/teamwork` sub-agents, and mechanical self-verification). Heavy frameworks bury the agent loop beneath opaque abstractions; **Minik-Ajan v3.0** keeps the entire engine, dual-mode Docker/Folder runtime, CLI, and Antigravity-inspired Web UI inside **4 lean monolithic Python files (~3,300 LOC total, stdlib + `requests` + `PyYAML`)** so you can inspect every line, test new memory or harness ideas in minutes, and run real multi-step engineering tasks for pennies.

**Neden Minik-Ajan? (TR):** **Minik-Ajan**'ın arkasındaki temel fikir; **yeni ajan hipotezlerini, bellek (memory) yapılarını ve yetenek (`SKILL.md`) akışlarını** şeffaf ve yalın bir deney ortamında hızla test etmektir. Ağır framework'lerin karmaşık soyutlamaları yerine tüm ajan döngüsünü, varsayılan Docker konteyner izolasyonunu, klasör modunu, `/` komutlarını ve Web arayüzünü yalnızca **4 sade Python dosyasında** tutarak birkaç dakika içinde yeni ajan fikirleri geliştirip kuruşlarla (`DeepSeek-V4.1-Flash` vb.) gerçek görevlerde doğrulayabilirsiniz.

---

## 📸 Minik-Ajan v3.0 in Action — Live Autonomous Full-Stack Build (`$0.058`)

In a single Docker-isolated chat session (`deepseek-ai/DeepSeek-V4.1-Flash`, total cost **~$0.058**), Minik-Ajan v3 autonomously researched EmulatorJS cores, built an HTTP Range ZIP extractor, configured a Python Socket.IO netplay backend, fixed missing WASM assets after user feedback, added 1P Solo + 2P Netplay lobby modes, and exposed a live Cloudflare Tunnel — narrating every step with `🔵` updates and collapsible tool cards:

### 1. Docker Mode Prompt, Auto-Compact Limit & `/grounded-coding` Skill
![v3 Prompt, Docker Mode & Skill Pinning](screenshots/v3_01_prompt_and_setup.jpeg)

### 2. Live `🔵` Step Narration, Sidebar Controls, Context Meter & Slash Bar
![v3 Live Narration, Sidebar Controls & Slash Commands](screenshots/v3_02_live_narration_and_sidebar.jpeg)

### 3. Live Playable Street Fighter II: Champion Edition Side-by-Side With Minik-Ajan v3
![v3 Live Arcade Side-by-Side](screenshots/v3_03_sf2_live_side_by_side.jpeg)

### 4. Working 1P Solo / 2P Netplay Lobby & Running Match
![v3 Netplay Lobby & Match](screenshots/v3_04_netplay_lobby_and_match.jpeg)

---

## 🧠 What's New in v3.1 — 6th-Sense Meta-Cognition, Urgency-Criticality First & Swarm Control

- **6th-Sense Meta-Cognition (`/meta-cog on|off`):** Independent process-health watchdog auditing compact step/tool trace digests every 2 turns and after sub-agent fan-outs, returning strict JSON (`ok | warn | abort` + `steer`) to nudge drifting agents mid-flight or halt fatal grounding/logic collapse (reuses local Ollama with `think: false` JSON or any `CRITIC_MODEL`).
- **Urgency & Criticality-First (`/urgency on|off`) + Wall-Clock Budget (`/budget <sec|auto|off>`):** Separate switches for critical-info-first compression gates (`45%` / `20%` / `0%` remaining) and pure wall-clock ceilings (`30s` classic / `120s` swarm defaults), backed by socket-closing `http.client` cancellation so local Ollama frees GPU slots immediately on Stop or deadline expiry.
- **6 Orthogonal Control Toggles (CLI & Web UI):** Toggle `/meta-cog`, `/fact-check` (0ms URL provenance guard + `SKILLS/fact-check`), `/urgency`, `/budget`, `/swarm-research [on|auto|off]` (`SKILLS/swarm-research` + `ThreadPoolExecutor` parallel fan-out), and `/turn-control` (hard Python failed-tool & cycle loop-breaker + mandatory `🔵 <what> in order to <why>` narration) independently without affecting cloud `DeepSeek-V4.1-Flash` workflows.
- **Local GPU VRAM Governor (`<90%` Safety Ceiling):** On localhost/LAN endpoints (auto no-op on cloud APIs), reads AMD sysfs / `nvidia-smi`, Ollama `/api/ps`, and rolling `tok/s` to gate parallel sub-agent workers below 85–90% VRAM and tighten compaction/output limits automatically under load.
- **Live Mid-Flight Steering, Foldable Tool Tray & 3-Way `~/.netrc` Search:** Lock-free **Stop** button (`/stop`), live `_inbox` steering that slips into active agents and nested sub-agents, one collapsible per-turn tool tray with **Output: Trimmed / Full** toggle (`<ui-show-trimmed>` warning badge), and globally throttled **Serper.dev ↔ Brave Search ↔ DuckDuckGo** round-robin rotation (+ locale-aware Google News RSS & stdlib XML RSS parsing) reading keys strictly from `~/.netrc`.

---

## ✨ What's New in v3.0 / v3.0 Yenilikleri

- **Docker-First Dual Execution Modes (`--mode docker` default & `--mode folder`):**
  - **Docker Mode (Default):** Runs shell and Python execution inside an isolated per-chat container mounting *only* `/workspace`. Host API keys (`~/.netrc` / `config.env`) **never enter the container**.
  - **Folder Mode (Zero-Docker Option):** Contains all reads, edits, and execution strictly inside the target workspace folder (`--mode folder` or `/folder`).
- **Unified `/` Slash Commands (CLI & Web UI):**
  - `/plan` (mechanical read-only gate blocking edits & shell) · `/edit` (full editing)
  - `/docker` · `/folder` (switch execution runtime)
  - `/compact` · `/limit <tokens>` (manual & live-configurable auto-compaction preserving pinned skills)
  - `/new` (fresh thread) · `/steps <n>` (adjustable max steps per turn with clean pause/resume notice)
  - `/learn <name> [notes]` (distills session lessons into `SKILLS/<name>/SKILL.md`) · `/<skillname>` (load & pin any `SKILL.md`)
  - `/permissions [auto|ask|strict]` (live policy inherited by all spawned team members)
  - `/remember <note>` · `/memory` · `/forget <kw>` (persistent cross-chat user memory in `MEMORY.md`)
  - `/teamwork <goal>` (coordinated `Researcher [read-only] -> Builder [inherits parent mode/container/permissions] -> Reviewer [read-only]` pipeline; sub-agents can never escalate past parent permissions)
- **Antigravity-Style Minimal Web UI (`server.py`, Python 3.14-safe stdlib):**
  - Salted PBKDF2-HMAC-SHA256 local user login with isolated per-user chats and persistent `MEMORY.md`.
  - Left chat sidebar + consolidated session settings (`Docker`/`Folder`, `/edit`/`/plan`, Permissions, Auto-Compact context fill bar, Max Steps, Inspector & Memory drawer).
  - Live `🔵` progress narration, collapsible `<details>` tool cards, inline Approve/Deny permission bar, and auto-growing multi-line composer.
- **Hardened Core Engineering (`simple_robust_tools.py` & `wrapper.py`):**
  - Native OpenAI-compatible `tools` function calling for **DeepSeek** (`api.deepseek.com`), **DeepInfra** (`api.deepinfra.com`), and **OpenRouter** (`openrouter.ai`) with `~/.netrc` credential resolution (`requests.Session(trust_env=False)`).
  - Automatic **outbound secret redaction** (`REDACT_SECRETS=1`) scrubbing `sk-*`, `ghp_*`, `ATATT*`, `AIza*`, etc. before tool outputs ever reach an LLM provider.
  - Codex-style navigation (`file_outline`, `grep_search` with context, `read_range`, `find_files`, `git_diff`), strict SHA-256 read-before-edit locks, and mechanical `py_compile` verification before completion.

---

## 📊 Harness Efficiency Snapshot (`DeepSeek-V4.1-Flash`)

On a 20-task fixed-model pure-harness evaluation (`deepseek-ai/DeepSeek-V4.1-Flash` via Harbor):
- **`minik-ajan-v3`:** `20/20` passed (`0` exceptions), `519K` total tokens, **`$0.025`** total cost.
- **`terminus-2`:** `20/20` passed (`0` exceptions), `486K` total tokens.
- **`opencode`:** `15/20` passed (`13` exceptions incl. container setup timeouts), `824K` total tokens.

*(Note: 20 synthetic harness tasks measure architectural efficiency and reliability rather than full leaderboard rankings; on a 5-task official Terminal-Bench 2.0 pilot, `minik-ajan-v3` passed `4/5` for `$0.045` total.)*

👉 **Full per-task tables, reproducible Harbor generator (`benchmarks/`), and methodology:** see [`BENCHMARKS.md`](BENCHMARKS.md).

---

## 🚀 Quick Start / Hızlı Başlangıç

```bash
git clone https://github.com/TeaCult/Minik-Ajan.git
cd Minik-Ajan

# 1. Install minimal dependencies (Python 3.11–3.14):
pip install -r requirements.txt

# 2. Configure an API key via ~/.netrc (recommended, chmod 600) OR config.env:
cp config.env.example config.env
# Edit config.env with your DEEPSEEK_API_KEY, DEEPINFRA_API_KEY, or OPENROUTER_API_KEY

# 3. Launch the Web Control Center (Python 3.14 stdlib, no external web framework):
python3 server.py
# Open http://localhost:8080 -> Register a local profile -> Start chatting!

# Or run the interactive CLI directly (defaults to Docker mode):
python3 orchestrator.py --mode docker
# Or without Docker (folder-contained mode):
python3 orchestrator.py --mode folder --workspace /path/to/your/repo
```

---

## 🏗️ Monolithic Architecture (4 Files)

| File | Responsibility |
| :--- | :--- |
| `simple_robust_tools.py` | Dual-mode `ToolRuntime` (`docker` / `folder`), Codex navigation & SHA-256 `edit`, `SkillRegistry`, outbound secret redaction, provider & `~/.netrc` auth |
| `wrapper.py` | Multi-turn `AgentSession`, unified `/` slash commands, permission-inheriting `/teamwork` & `invoke_subagent`, compaction, `py_compile` verify gate |
| `orchestrator.py` | Lean interactive CLI client (`~96` LOC) |
| `server.py` | Stdlib HTTP/SSE server, PBKDF2 user auth, per-user `MEMORY.md`, embedded Antigravity-style Web UI |

---

## 📄 License / Lisans

MIT License — applies to the entire repository including the agent core, Web UI, and the `benchmarks/` harness evaluation suite (see [`LICENSE`](LICENSE) / [`LISANS`](LISANS)). Retention of the copyright and MIT license notice is required for any reuse or benchmark derivatives.
