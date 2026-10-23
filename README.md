# Minik-Ajan v2.0 (English & Türkçe)

**Minik-Ajan** is a lightweight, frugal, human-hackable ReAct + DAG Planner + Self-Auditing local agent written in plain Python without heavy frameworks (no LangChain, no LangGraph, no Docker daemon required).

**Minik-Ajan**, ağır kütüphaneler (LangChain, LangGraph) veya Docker gerektirmeden doğrudan yerel bir klasör (sandbox) içinde çalışan, tutumlu, kendi kendini denetleyen (Self-Audit) ve Türkçe/İngilizce dilini otomatik algılayan küçük bir yapay zeka ajanıdır.

---

## Key Features / Özellikler (v2.0)

1. **Directory Sandboxed (No Docker Required) / Klasör İzolasyonu:**
   - Every run is isolated inside `./AGENT_RUNS/agent_<id>/`.
   - Any attempt to read/write outside the sandbox directory pauses and asks for your explicit permission.
2. **Binary & Sudo Permission Gates / İkili Komut ve Sudo İzin Kapısı:**
   - Running shell commands (`run_shell_command`, `run_shell_script`, `pip_install`) asks for user approval.
   - Any `sudo` or `apt_install` command triggers a special **Sudo Permission Gate** with optional password prompt.
3. **Automatic Bilingual Detection (EN / TR) / Otomatik Dil Algılama:**
   - Write your prompt in English or Turkish—`Minik-Ajan` automatically switches its internal reasoning, progress logs, and final `REPORT.md` to match your language.
4. **Verified Web Skills with User Approval / Doğrulanmış Web Yetenekleri (`SKILL.md`):**
   - Built-in `skill_search` and `skill_download` tools search official verified skill repositories (**Anthropic/Claude**, **Google Gemini**, **OpenAI**, `skills.sh`, `clawhub.ai`) and ask for your approval before activating any skill.
5. **`.env` Configuration (Tested with `deepseek/deepseek-v4.1-flash`):**
   - Copy `.env.example` to `.env` and add your `OPENROUTER_API_KEY`.

---

## Quick Start / Hızlı Başlangıç

```bash
cp .env.example .env
# Edit .env and set OPENROUTER_API_KEY=sk-or-v1-...
pip install -r requirements.txt

# English Task (CLI Orchestrator)
python3 orchestrator.py --once --task "Search verified skills for pdf, write a Python script that generates a report, and verify it."

# Türkçe Görev (CLI Orchestrator)
python3 orchestrator.py --once --task "İlk 15 asal sayıyı hesaplayan bir Python betiği yaz, çalıştırarak doğrula ve sonucu REPORT.md dosyasına raporla."

# Launch Web Control Center (EN / TR UI + Live Permission Approval Modal)
python3 server.py
```
