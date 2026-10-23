# Minik-Ajan v2.0 (English & Türkçe)

**Minik-Ajan** is a lightweight, frugal, human-hackable local AI agent written in plain Python. In **v2.0**, it runs natively inside an isolated local directory sandbox (no Docker daemon, no LangChain, no LangGraph required), features a zero-dependency Web Control Center with color-coded logs and foldable `[OBSERVATION]` blocks, automatically switches between **English** and **Turkish** based on your prompt, and enforces user permission gates for binary execution, outside-sandbox access, `sudo` commands, and verified web skill (`SKILL.md`) downloads.

**Minik-Ajan**, ağır kütüphaneler (LangChain, LangGraph) veya Docker gerektirmeden doğrudan yerel bir klasör (sandbox) içinde çalışan, tutumlu, kendi kendini denetleyen (Self-Audit) ve Türkçe/İngilizce dilini otomatik algılayan küçük ve yetenekli bir yapay zeka ajanıdır. Bakkaldan sakız alır gibi kuruşlarla (`deepseek/deepseek-v4.1-flash` vb. modellerle) çalışır, anlaşılması ve özelleştirilmesi son derece kolaydır.

---

## 📸 Example Runs & Screenshots / Örnek Çalışmalar ve Ekran Görüntüleri

### 1. Code Generation, Verification & Self-Audit / Kod Yazımı ve Doğrulama
Automatic Turkish prompt detection, writing `fibonacci.py`, verifying execution via shell, updating the live `TASK PROGRESS` checklist, and folding tool outputs (`👁️ [OBSERVATION]`):

![Example 1 - Fibonacci Code Generation & Self-Audit](screenshots/example_1_fibonacci_tr.png)

### 2. Fast Parallel Web & RSS News Analysis / Hızlı Paralel Web ve Haber Analizi
Fetching live global news feeds in parallel (`web_fetch_txt` & `web_search`), filtering top stories in 15 seconds (4 ReAct loops), and packaging the verified `REPORT.md` and `PAYLOAD.zip`:

![Example 2 - Global News RSS Analysis](screenshots/example_2_global_news_rss.png)

### 3. Local Network & Device Reconnaissance (`PAYLOAD.zip` + `REPORT.md`) / Cihaz ve Ağ Keşfi
Multi-step autonomous LAN device discovery and service enumeration (`192.168.5.66` Orange Pi 3 LTS), automatically compiling raw scan logs and a structured Markdown executive report inside `PAYLOAD.zip`:

![Example 3 - Device Information Report & Payload](screenshots/example_3_device_recon_payload.png)

---

## ✨ What's New in v2.0 / v2.0 Yenilikleri

- **Local Directory Sandbox (No Docker Required) / Klasör İzolasyonu:** Every task runs inside its own `./AGENT_RUNS/agent_<id>/` sandbox directory. Any attempt to access files outside the sandbox pauses and requests your permission.
- **Security & Sudo Permission Gates / Güvenlik ve Sudo İzin Kapıları:** Configurable permission prompts (`ASK_OUTSIDE_DIR`, `ASK_BINARY_EXEC`, `ASK_SUDO`, `ASK_SKILL_DOWNLOAD`) in `config.env` / `.env`, including a special **Sudo Permission Gate** with interactive approval in both CLI and the Web UI.
- **Verified Web Skills (`skill_search` & `skill_download`) / Doğrulanmış Web Yetenekleri:** Searches and downloads `SKILL.md` files exclusively from verified official repositories (**Anthropic/Claude** `github.com/anthropics/skills`, **Google Gemini** `github.com/google-gemini`, **OpenAI** `github.com/openai`, `skills.sh`, `clawhub.ai`) and asks your permission before activating them.
- **Automatic Bilingual Switching (EN / TR) / Otomatik Dil Algılama:** Detects whether your prompt is in Turkish or English and adapts its reasoning (`thought`), `TASK_PROGRESS.md`, `REPORT.md`, and UI labels automatically.
- **Zero-Dependency Web Control Center (`server.py`):** Color-coded `[SYSTEM]`, `[USAGE]`, `[THOUGHT]`, `[TOOL_CALL]`, and `[AUDIT]` cards with collapsible `<details>` `[OBSERVATION]` accordions, live `TASK PROGRESS` streaming, and one-click `PAYLOAD.zip` download.

---

## 🚀 Quick Start / Hızlı Başlangıç

```bash
git clone https://github.com/TeaCult/Minik-Ajan.git
cd Minik-Ajan

# 1. Configure your OpenRouter API key / API anahtarınızı ayarlayın:
cp config.env.example config.env
# Edit config.env and set OPENROUTER_API_KEY=sk-or-v1-...

# 2. Install optional Python helpers / Yardımcı paketleri kurun:
pip install -r requirements.txt

# 3. Launch the Web Control Center / Web Kontrol Merkezini başlatın:
python3 server.py
# Open http://127.0.0.1:5000 in your browser!

# Or run directly from the CLI Orchestrator / Veya doğrudan terminalden çalıştırın:
python3 orchestrator.py --once --task "İlk 12 Fibonacci sayısını hesaplayan bir Python betiği yaz, çalıştırarak doğrula ve REPORT.md oluştur."
```

---

## 📄 License / Lisans

MIT License — see `LICENSE` (English) and `LISANS` (Türkçe).
