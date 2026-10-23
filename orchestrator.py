# fmt: off
import os
import sys
import json
import time
import signal
import secrets
import shutil
import argparse
import threading
import subprocess
from pathlib import Path

AGENT_FOLDERS = "AGENT_RUNS"


def load_dotenv_simple():
    """Load .env from project root without requiring python-dotenv."""
    for env_name in ("config.env", ".env"):
        env_path = Path(__file__).resolve().parent / env_name
        if env_path.exists():
            for line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv_simple()


def detect_lang_ui(text: str) -> str:
    """Auto-detect Turkish ('tr') vs English ('en') from the task prompt."""
    forced = os.getenv("AGENT_LANG", "auto").strip().lower()
    if forced in ("tr", "en"):
        return forced
    if any(ch in set("çğıöşüÇĞİÖŞÜ") for ch in text):
        return "tr"
    return "en"


def setup_and_launch(
    task_text: str,
    kb_folder: str = None,
    system_prompt_file: str = None,
    once: bool = False,
    auto_approve: bool = False,
):
    """
    Create an isolated local sandbox directory under ./AGENT_RUNS/agent_<id>
    and launch wrapper.py as a restricted local subprocess (No Docker required).
    """
    base_dir = Path(__file__).resolve().parent
    unique_id = secrets.token_hex(6)
    agent_name = f"agent_{unique_id}"
    host_path = (base_dir / AGENT_FOLDERS / agent_name).resolve()
    host_path.mkdir(parents=True, exist_ok=True)
    (host_path / "SKILLS").mkdir(parents=True, exist_ok=True)

    lang = detect_lang_ui(task_text)
    if lang == "tr":
        print(f"[*] İzole çalışma alanı (Sandbox) hazırlanıyor: {host_path}")
    else:
        print(f"[*] Initializing isolated sandbox workspace at: {host_path}")

    required_paths = ["wrapper.py", "simple_robust_tools.py", "sub_agent.py", "SKILLS"]
    for name in required_paths:
        src = base_dir / name
        dst = host_path / name
        if not src.exists():
            continue
        if src.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(src, dst)
        else:
            shutil.copy2(src, dst)

    if kb_folder:
        kb_source = Path(kb_folder).resolve()
        if kb_source.exists() and kb_source.is_dir():
            kb_dest = host_path / "kb"
            if kb_dest.exists():
                shutil.rmtree(kb_dest)
            shutil.copytree(kb_source, kb_dest)
            print(f"[+] Copied Knowledge Base -> {kb_dest}")
        else:
            print(f"[!] Warning: KB folder '{kb_folder}' not found.")

    (host_path / "task.md").write_text(f"# Task Assignment\n\n{task_text}\n", encoding="utf-8")

    if system_prompt_file and Path(system_prompt_file).exists():
        shutil.copy2(system_prompt_file, host_path / "custom_system_prompt.txt")
        print("[+] Custom system prompt injected.")

    env = os.environ.copy()
    env["AGENT_WORK_DIR"] = str(host_path)
    env["INTERACTIVE_TTY"] = "0"  # Route permission prompts through PERMISSION_REQUEST.json
    env["AGENT_RUN_ONCE"] = "1" if once else "0"
    if auto_approve:
        env["PERMISSION_MODE"] = "auto_approve"

    log_file = host_path / "session_log.txt"
    log_handle = open(log_file, "a", encoding="utf-8")

    cmd = [sys.executable, "-u", str(host_path / "wrapper.py")]
    if once:
        cmd.append("--once")

    proc = subprocess.Popen(
        cmd,
        cwd=str(host_path),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=log_handle,
        start_new_session=True,
    )
    (host_path / "agent.pid").write_text(str(proc.pid), encoding="utf-8")

    if lang == "tr":
        print(f"[+] Ajan {agent_name} (PID: {proc.pid}) sandbox içinde çalışıyor.")
        print(f"[+] Kayıtlar: {log_file}")
    else:
        print(f"[+] Local Sandboxed Agent {agent_name} (PID: {proc.pid}) is running.")
        print(f"[+] Logs are being written to {log_file}")

    return agent_name, host_path, proc, lang


def tail_and_watch_permissions(host_path: Path, proc: subprocess.Popen, stop_event: threading.Event):
    """Stream session_log.txt lines and alert whenever PERMISSION_REQUEST.json appears."""
    log_file = host_path / "session_log.txt"
    req_file = host_path / "PERMISSION_REQUEST.json"
    last_pos = 0
    last_req_id = None

    while not stop_event.is_set():
        if log_file.exists():
            try:
                with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(last_pos)
                    chunk = f.read()
                    if chunk:
                        colored = chunk
                        for lbl, col in [
                            ("[SYSTEM]", "\033[96m[SYSTEM]"),
                            ("[USAGE]", "\033[33m[USAGE]"),
                            ("[THOUGHT]", "\033[95m[THOUGHT]"),
                            ("[TOOL_CALL]", "\033[92m[TOOL_CALL]"),
                            ("[OBSERVATION]", "\033[94m[OBSERVATION]"),
                            ("[AUDIT]", "\033[92m[AUDIT]"),
                            ("[ERROR]", "\033[91m[ERROR]"),
                        ]:
                            colored = colored.replace(lbl, col)
                        sys.stdout.write(colored + "\033[0m")
                        sys.stdout.flush()
                        last_pos = f.tell()
            except Exception:
                pass

        if req_file.exists():
            try:
                req = json.loads(req_file.read_text(encoding="utf-8"))
                if req.get("id") != last_req_id:
                    last_req_id = req.get("id")
                    sudo_tag = " [SUDO REQUIRED / SUDO GEREKLİ]" if req.get("requires_sudo") else ""
                    print(
                        f"\n\033[93m{'='*65}\n"
                        f"⚠️  PERMISSION REQUEST / İZİN İSTEĞİ ({req.get('category')}){sudo_tag}\n"
                        f"Detail / Detay: {req.get('detail')}\n"
                        f"Type 'y' (or 'evet') to APPROVE, 'n' (or 'red') to DENY:\n"
                        f"{'='*65}\033[0m",
                        flush=True,
                    )
            except Exception:
                pass

        if proc.poll() is not None:
            # Flush remaining logs before exit
            if log_file.exists():
                with open(log_file, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(last_pos)
                    rem = f.read()
                    if rem:
                        sys.stdout.write(rem)
                        sys.stdout.flush()
            stop_event.set()
            break

        time.sleep(0.4)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Launch Local Sandboxed Minik-Ajan v2.0")
    parser.add_argument("--task", type=str, help="The task string / Görev metni", required=True)
    parser.add_argument("--kb", type=str, help="Path to local Knowledge Base folder", default=None)
    parser.add_argument("--system", type=str, help="Path to custom system prompt file", default=None)
    parser.add_argument("--once", action="store_true", help="Exit automatically when task finishes")
    parser.add_argument("--auto-approve", action="store_true", help="Auto-approve tool permission prompts (for testing)")

    args = parser.parse_args()

    agent_name, host_path, proc, lang = setup_and_launch(
        task_text=args.task,
        kb_folder=args.kb,
        system_prompt_file=args.system,
        once=args.once,
        auto_approve=args.auto_approve,
    )

    stop_event = threading.Event()
    watcher = threading.Thread(target=tail_and_watch_permissions, args=(host_path, proc, stop_event), daemon=True)
    watcher.start()

    inc_path = host_path / "INCOMING_MESSAGE.md"
    req_path = host_path / "PERMISSION_REQUEST.json"
    resp_path = host_path / "PERMISSION_RESPONSE.json"

    if args.once and args.auto_approve:
        # Non-interactive single run: wait for subprocess to finish
        proc.wait()
        stop_event.set()
        watcher.join(timeout=2)
        sys.exit(proc.returncode or 0)

    prompt_label = (
        f"[{agent_name}] Yönlendirme mesajı, izin ('y'/'n') veya komut ('audit' / 'kill' / 'quit'):\n> "
        if lang == "tr"
        else f"[{agent_name}] Redirection message, permission ('y'/'n'), or command ('audit' / 'kill' / 'quit'):\n> "
    )

    while not stop_event.is_set():
        try:
            s = input(prompt_label).strip()
            if not s:
                continue

            # If there is an active permission request and user typed y/n/evet/red
            if req_path.exists() and s.lower() in ("y", "yes", "evet", "e", "allow", "n", "no", "hayir", "hayır", "red", "deny"):
                approved = s.lower() in ("y", "yes", "evet", "e", "allow")
                req_data = json.loads(req_path.read_text(encoding="utf-8"))
                sudo_pw = ""
                if approved and req_data.get("requires_sudo"):
                    import getpass
                    sudo_pw = getpass.getpass("Sudo password / Sudo şifresi (boş bırakılabilir): ")
                resp_path.write_text(json.dumps({"approved": approved, "sudo_password": sudo_pw}), encoding="utf-8")
                print(f"[+] Permission {'APPROVED / ONAYLANDI' if approved else 'DENIED / REDDEDİLDİ'}.")
                continue

            if s.lower() in ("quit", "exit", "çıkış"):
                break
            elif s.lower() == "kill":
                inc_path.write_text("//_SIGKILL", encoding="utf-8")
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
                except Exception:
                    pass
                print("[+] SIGKILL sent.")
                break
            elif s.lower() == "audit":
                inc_path.write_text("//_AUDIT", encoding="utf-8")
                print("[+] Audit triggered.")
            else:
                inc_path.write_text(s, encoding="utf-8")
                print(f"--> {s}")
        except (KeyboardInterrupt, EOFError):
            print("\nExiting orchestrator view...")
            break
        except Exception as e:
            print(f"Error: {e}")
