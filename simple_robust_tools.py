import sys, os, subprocess, requests, json, time, xml.etree.ElementTree as ET
from pathlib import Path
try:
    from openpyxl import Workbook
except ImportError:
    Workbook = None

def load_dotenv_simple():
    """Lightweight .env loader so python-dotenv is not required."""
    for candidate in [Path.cwd() / "config.env", Path.cwd() / ".env", Path(__file__).resolve().parent / "config.env", Path(__file__).resolve().parent / ".env", Path(__file__).resolve().parent.parent / "config.env", Path(__file__).resolve().parent.parent / ".env"]:
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break

load_dotenv_simple()
import json
import uuid



# ==========================================
# SANDBOX & USER PERMISSION GATE (v2.0)
# ==========================================
SANDBOX_DIR = Path(os.getenv("AGENT_WORK_DIR", os.getcwd())).resolve()
ASK_OUTSIDE_DIR = os.getenv("ASK_OUTSIDE_DIR", "1") == "1"
ASK_BINARY_EXEC = os.getenv("ASK_BINARY_EXEC", "1") == "1"
ASK_SUDO = os.getenv("ASK_SUDO", "1") == "1"
ASK_SKILL_DOWNLOAD = os.getenv("ASK_SKILL_DOWNLOAD", "1") == "1"


def request_user_permission(category: str, detail: str, requires_sudo: bool = False) -> tuple[bool, str]:
    """
    Ask the user for explicit permission before performing sensitive actions:
    - Accessing files outside SANDBOX_DIR
    - Running binary/shell commands
    - Running sudo / apt_install commands (Special Sudo Gate)
    - Downloading external skills from the web

    Works both in interactive terminal (/dev/tty) and via PERMISSION_REQUEST.json
    so the Orchestrator CLI and Web UI (server.py) can display an approval modal.
    """
    req_id = uuid.uuid4().hex[:8]
    req_file = SANDBOX_DIR / "PERMISSION_REQUEST.json"
    resp_file = SANDBOX_DIR / "PERMISSION_RESPONSE.json"

    badge = "🛑 [SUDO PERMISSION REQUIRED / SUDO İZNİ GEREKLİ]" if requires_sudo else f"⚠️  [PERMISSION REQUEST / İZİN İSTEĞİ: {category}]"
    prompt_msg = (
        f"\n{'='*65}\n"
        f"{badge}\n"
        f"Sandbox Dir : {SANDBOX_DIR}\n"
        f"Action      : {detail}\n"
        f"{'='*65}"
    )

    # Write request file so Web UI / Orchestrator can also see and answer it
    req_payload = {
        "id": req_id,
        "category": category,
        "detail": detail,
        "requires_sudo": requires_sudo,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        if resp_file.exists():
            resp_file.unlink()
        req_file.write_text(json.dumps(req_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass

    # If launched directly in an interactive terminal, prompt via /dev/tty alongside file polling
    if os.getenv("PERMISSION_MODE", "interactive") == "auto_approve":
        if req_file.exists():
            req_file.unlink()
        return True, ""

    try:
        # Try opening controlling terminal directly if available and not in background daemon mode
        if os.getenv("INTERACTIVE_TTY", "1") == "1" and os.isatty(0):
            print(prompt_msg, file=sys.stderr, flush=True)
            ans = input("Approve / Onayla? [y/N]: ").strip().lower()
            sudo_pw = ""
            if ans in ("y", "yes", "e", "evet") and requires_sudo:
                import getpass
                sudo_pw = getpass.getpass("Enter sudo password (leave empty if passwordless/cached): ")
            if req_file.exists():
                req_file.unlink()
            return ans in ("y", "yes", "e", "evet"), sudo_pw
    except Exception:
        pass

    # Otherwise wait for Orchestrator CLI or Web UI to write PERMISSION_RESPONSE.json
    print(prompt_msg + "\nWaiting for user approval via Orchestrator / Web UI...", file=sys.stderr, flush=True)
    start_wait = time.time()
    while time.time() - start_wait < 300:
        if resp_file.exists():
            try:
                data = json.loads(resp_file.read_text(encoding="utf-8"))
                resp_file.unlink()
                if req_file.exists():
                    req_file.unlink()
                approved = str(data.get("approved", "false")).lower() in ("true", "1", "yes", "y", "evet", "e")
                sudo_pw = data.get("sudo_password", "")
                return approved, sudo_pw
            except Exception:
                pass
        time.sleep(0.5)

    if req_file.exists():
        req_file.unlink()
    return False, ""


def resolve_sandbox_path(raw_path: str, action_name: str = "file_access") -> tuple[bool, Path | str]:
    """
    Resolves a path relative to SANDBOX_DIR.
    If the target escapes SANDBOX_DIR (e.g. '../' or '/etc/passwd'), prompts user for permission.
    """
    p = Path(raw_path)
    resolved = (p if p.is_absolute() else (SANDBOX_DIR / p)).resolve()

    # Check if resolved path is inside SANDBOX_DIR
    is_inside = (resolved == SANDBOX_DIR) or (SANDBOX_DIR in resolved.parents)
    if not is_inside and ASK_OUTSIDE_DIR:
        ok, _ = request_user_permission(
            "OUTSIDE_SANDBOX_DIRECTORY",
            f"Tool '{action_name}' wants to access path outside sandbox: {resolved}"
        )
        if not ok:
            return False, f"PERMISSION_DENIED: Access outside sandbox ({resolved}) was rejected by user."
    return True, resolved


class Tools:
    @staticmethod
    def read(path):
        ok, target = resolve_sandbox_path(path, "read")
        if not ok:
            return target
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                return f.read(10_000_000)
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def write(path, content):
        ok, target = resolve_sandbox_path(path, "write")
        if not ok:
            return target
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "w", encoding="utf-8") as f:
                f.write(content)
            return f"Written {path}"
        except Exception as e:
            return f"Error writing {path}: {e}"

    @staticmethod
    def list(path="."):
        ok, target = resolve_sandbox_path(path, "list")
        if not ok:
            return target
        try:
            return "\n".join(sorted(os.listdir(target)))
        except Exception as e:
            return f"Error listing {path}: {e}"

    @staticmethod
    def append(path, content):
        ok, target = resolve_sandbox_path(path, "append")
        if not ok:
            return target
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a", encoding="utf-8") as f:
                f.write(content)
            return f"Appended to {path}"
        except Exception as e:
            return f"Error appending {path}: {e}"

    @staticmethod
    def mkdir(path):
        ok, target = resolve_sandbox_path(path, "mkdir")
        if not ok:
            return target
        try:
            os.makedirs(target, exist_ok=True)
            return f"Created directory {path}"
        except Exception as e:
            return f"Error creating directory {path}: {e}"

    @staticmethod
    def edit(path, old, new, occ=1):
        ok, target = resolve_sandbox_path(path, "edit")
        if not ok:
            return target
        try:
            with open(target, "r", encoding="utf-8") as f:
                content = f.read()
            try:
                occ_int = int(occ)
            except ValueError:
                return f"Error: Occurrence '{occ}' is not an integer"
            new_content = content.replace(old, new, occ_int)
            with open(target, "w", encoding="utf-8") as f:
                f.write(new_content)
            return f"Edited {path}"
        except Exception as e:
            return f"Error editing {path}: {e}"

    @staticmethod
    def run_shell_command(cmd):
        try:
            needs_sudo = any(tok in f" {cmd} " for tok in (" sudo ", " su ", " pkexec ", " apt ", " apt-get ", " pacman ", " systemctl "))
            if needs_sudo and ASK_SUDO:
                ok, sudo_pw = request_user_permission("SUDO_COMMAND", f"run_shell_command: {cmd}", requires_sudo=True)
                if not ok:
                    return "PERMISSION_DENIED: User rejected sudo/privileged command execution."
                if sudo_pw and "sudo " in cmd and "sudo -S" not in cmd:
                    cmd = cmd.replace("sudo ", "sudo -S ", 1)
                    result = subprocess.run(cmd, shell=True, input=sudo_pw + "\n", text=True, capture_output=True, cwd=str(SANDBOX_DIR))
                    return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
            elif ASK_BINARY_EXEC:
                ok, _ = request_user_permission("BINARY_COMMAND", f"run_shell_command: {cmd}", requires_sudo=False)
                if not ok:
                    return "PERMISSION_DENIED: User rejected binary/shell command execution."

            result = subprocess.run(cmd, shell=True, text=True, capture_output=True, cwd=str(SANDBOX_DIR))
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except Exception as e:
            return f"Execution failed: {e}"

    @staticmethod
    def run_shell_script(path):
        ok_path, target = resolve_sandbox_path(path, "run_shell_script")
        if not ok_path:
            return target
        if ASK_BINARY_EXEC:
            ok, _ = request_user_permission("SHELL_SCRIPT", f"bash {target}")
            if not ok:
                return "PERMISSION_DENIED: User rejected shell script execution."
        try:
            result = subprocess.run(["bash", str(target)], text=True, capture_output=True, cwd=str(SANDBOX_DIR))
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except Exception as e:
            return f"Execution failed: {e}"

    @staticmethod
    def run_python_script(path):
        ok_path, target = resolve_sandbox_path(path, "run_python_script")
        if not ok_path:
            return target
        try:
            result = subprocess.run([sys.executable, str(target)], text=True, capture_output=True, cwd=str(SANDBOX_DIR))
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except Exception as e:
            return f"Execution failed: {e}"

    @staticmethod
    def pip_install(pkgs):
        if ASK_BINARY_EXEC:
            ok, _ = request_user_permission("PIP_INSTALL", f"pip install {pkgs}")
            if not ok:
                return "PERMISSION_DENIED: User rejected pip package installation."
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pip", "install"] + pkgs.split(" "), text=True, capture_output=True, cwd=str(SANDBOX_DIR)
            )
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        except Exception as e:
            return f"Install failed: {e}"

    @staticmethod
    def apt_install(pkgs):
        if ASK_SUDO:
            ok, sudo_pw = request_user_permission("SUDO_APT_INSTALL", f"sudo apt-get install -y {pkgs}", requires_sudo=True)
            if not ok:
                return "PERMISSION_DENIED: User rejected sudo package installation (apt_install)."
        else:
            sudo_pw = ""
        try:
            if "apt-get" in os.popen("ps -ef").read():
                return "apt_install (apt-get install) cannot be used concurently !"

            prefix = ["sudo", "-S"] if sudo_pw else (["sudo"] if os.geteuid() != 0 else [])
            inp = (sudo_pw + "\n") if sudo_pw else None
            subprocess.run(prefix + ["apt-get", "update"], input=inp, text=True, capture_output=True)
            result = subprocess.run(
                prefix + ["apt-get", "install", "-y"] + pkgs.split(" "),
                input=inp,
                text=True,
                capture_output=True,
            )
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        except Exception as e:
            return f"Install failed: {e}"

    @staticmethod
    def http(method, url, data=None, headers=None):
        try:
            if headers:
                try:
                    headers = json.loads(headers) if isinstance(headers, str) else headers
                except json.JSONDecodeError:
                    return f"Error: Malformed JSON headers"
            r = requests.request(method, url, data=data, headers=headers, timeout=15)
            return r.text[:200_000]
        except Exception as e:
            return f"HTTP request failed: {e}"

    @staticmethod
    def web_search(query, num_results="5"):
        """Search the web via DDGS with automatic fallback to DuckDuckGo HTML."""
        num = int(num_results)
        try:
            from duckduckgo_search import DDGS
            with DDGS() as ddgs:
                results = []
                for r in ddgs.text(query, max_results=num):
                    results.append(f"Title: {r['title']}\nSnippet: {r['body']}\nURL: {r['href']}\n---")
                if results:
                    return "\n".join(results)
        except Exception:
            pass

        # Fallback: zero-dependency DuckDuckGo HTML scrape
        try:
            import urllib.parse, re
            url = f"https://html.duckduckgo.com/html/?q={urllib.parse.quote(query)}"
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            matches = re.findall(
                r'<a[^>]*class="result__a"[^>]*>(.*?)</a>.*?<a[^>]*class="result__url"[^>]*>(.*?)</a>.*?<a[^>]*class="result__snippet"[^>]*>(.*?)</a>',
                r.text[:60000],
                re.DOTALL,
            )
            formatted = []
            for title, href, snippet in matches[:num]:
                clean_t = re.sub(r"<[^>]+>", "", title).strip()
                clean_u = re.sub(r"<[^>]+>", "", href).strip()
                clean_s = re.sub(r"<[^>]+>", "", snippet).strip()
                formatted.append(f"Title: {clean_t}\nSnippet: {clean_s}\nURL: {clean_u}\n---")
            return "\n".join(formatted) if formatted else "No results found"
        except Exception as e:
            return f"Search failed: {e}"

    @staticmethod
    def web_fetch(url, output_format="text", max_chars="40000"):
        """Fetch web content with multiple fallback methods.
        output_format: "text", "html", or "markdown"
        Fallback chain: httpx -> selenium -> requests
        """
        if ".pdf" in url[-5:].lower():
            return "Error: You should not fetch .pdf urls via web_fetch tool."

        max_chars_int = int(max_chars)

        def extract_text(html):
            try:
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(html, 'html.parser')
                for script in soup(["script", "style"]):
                    script.decompose()
                text = soup.get_text()
                lines = (line.strip() for line in text.splitlines())
                chunks = (phrase.strip() for line in lines for phrase in line.split("  "))
                return '\n'.join(chunk for chunk in chunks if chunk)[:max_chars_int]
            except ImportError:
                return html[:max_chars_int]

        def extract_markdown(html):
            try:
                import html2text
                h = html2text.HTML2Text()
                h.ignore_links = False
                h.ignore_images = True
                return h.handle(html)[:max_chars_int]
            except ImportError:
                return extract_text(html)

        def process_html(html, fmt):
            if fmt == "html":
                return html[:max_chars_int]
            elif fmt == "markdown":
                return extract_markdown(html)
            else:
                return extract_text(html)

        # Fallback 1: httpx
        try:
            import httpx
            with httpx.Client(timeout=30.0, follow_redirects=True, headers={"User-Agent": "Mozilla/5.0"}) as client:
                response = client.get(url)
                response.raise_for_status()
                return process_html(response.text, output_format)
        except Exception as e1:
            # Fallback 2: selenium
            try:
                from selenium import webdriver
                from selenium.webdriver.chrome.options import Options
                chrome_options = Options()
                chrome_options.add_argument("--headless")
                chrome_options.add_argument("--no-sandbox")
                chrome_options.add_argument("--disable-dev-shm-usage")
                chrome_options.add_argument("user-agent=Mozilla/5.0")
                driver = webdriver.Chrome(options=chrome_options)
                driver.get(url)
                html = driver.page_source
                driver.quit()
                return process_html(html, output_format)
            except Exception as e2:
                # Fallback 3: requests
                try:
                    headers = {"User-Agent": "Mozilla/5.0"}
                    response = requests.get(url, timeout=30, headers=headers)
                    response.raise_for_status()
                    return process_html(response.text, output_format)
                except Exception as e3:
                    return f"All fetch methods failed: httpx({e1}), selenium({e2}), requests({e3})"

    @staticmethod
    def web_fetch_txt2file(url: str, out_path: str = "web_page.txt", raw: bool = False) -> str:
        """Fetch page to file.
        raw=False -> text/markdown (default)
        raw=True  -> raw HTML
        """
        fmt = "html" if raw else "text"
        content = Tools.web_fetch(url, output_format=fmt)
        if content.startswith("Error") or content.startswith("All fetch"):
            return content

        # unique filename if it already exists
        base, ext = os.path.splitext(out_path)
        while os.path.exists(out_path):
            out_path = f"{base}.{uuid.uuid4().hex}{ext}"

        try:
            os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
            with open(out_path, "w", encoding="utf-8") as f:
                f.write(content)
        except Exception as e:
            return f"Write failed for {out_path}: {e}"

        return out_path

    @staticmethod
    def web_fetch_txt(url, max_chars="40000"):
        """Fetch page text content only."""
        return Tools.web_fetch(url, output_format="text", max_chars=max_chars)


    # ===== NEW (v2.0): VERIFIED WEB SKILL SEARCH & DOWNLOAD =====
    VERIFIED_SKILL_HOSTS = (
        "https://github.com/anthropics/skills",
        "https://raw.githubusercontent.com/anthropics/skills",
        "https://github.com/google-gemini/",
        "https://raw.githubusercontent.com/google-gemini/",
        "https://github.com/google/",
        "https://raw.githubusercontent.com/google/",
        "https://github.com/openai/",
        "https://raw.githubusercontent.com/openai/",
        "https://www.skills.sh",
        "https://skills.sh",
        "https://clawhub.ai",
    )

    @staticmethod
    def skill_search(query: str = ""):
        """
        Search verified official skill repositories (Anthropic/Claude, Google Gemini, OpenAI)
        for SKILL.md capabilities matching `query`.
        """
        results = []
        q_lower = query.strip().lower()
        # 1. Query official anthropics/skills directory via GitHub API
        try:
            api_url = "https://api.github.com/repos/anthropics/skills/contents/skills"
            r = requests.get(api_url, headers={"User-Agent": "Minik-Ajan-2.0"}, timeout=15)
            if r.status_code == 200:
                for item in r.json():
                    name = item.get("name", "")
                    if item.get("type") == "dir" and (not q_lower or q_lower in name.lower()):
                        raw_url = f"https://raw.githubusercontent.com/anthropics/skills/main/skills/{name}/SKILL.md"
                        results.append(f"[Claude/Anthropic Official Skill] {name} -> {raw_url}")
        except Exception:
            pass

        # 2. Also run a scoped web search across verified skill repositories
        if q_lower:
            scoped_q = (
                f'"{query}" SKILL.md (site:github.com/anthropics/skills OR '
                f'site:github.com/google-gemini OR site:github.com/openai OR site:skills.sh)'
            )
            web_res = Tools.web_search(scoped_q, "5")
            if web_res and "No results found" not in web_res:
                results.append("--- Verified Web Search Matches ---\n" + web_res)

        if not results:
            return (
                "No verified skills matched directly. Try calling skill_search with a broader keyword "
                "or empty string '' to list official Claude/Anthropic skills."
            )
        return "\n".join(results[:25])

    @staticmethod
    def skill_download(url_or_name: str):
        """
        Download and activate a SKILL.md from a verified source (Google, Claude/Anthropic, OpenAI).
        Strictly enforces source verification and asks the user for permission before saving/using.
        """
        target = url_or_name.strip()
        # Allow shorthand skill name from anthropics/skills (e.g. "pdf", "mcp-builder", "webapp-testing")
        if not target.startswith("http://") and not target.startswith("https://"):
            safe_slug = "".join(c for c in target if c.isalnum() or c in ("-", "_"))
            target_url = f"https://raw.githubusercontent.com/anthropics/skills/main/skills/{safe_slug}/SKILL.md"
            skill_name = safe_slug
        else:
            target_url = target
            # Convert github.com/.../blob/... URL to raw.githubusercontent.com if needed
            if "github.com/" in target_url and "/blob/" in target_url:
                target_url = target_url.replace("https://github.com/", "https://raw.githubusercontent.com/").replace("/blob/", "/")
            skill_name = Path(target_url).parent.name or "custom_skill"

        # 1. Enforce Verified Source Allowlist
        if not any(target_url.lower().startswith(prefix) for prefix in Tools.VERIFIED_SKILL_HOSTS):
            return (
                f"SECURITY_BLOCK: '{target_url}' is NOT from a verified skill provider.\n"
                f"Allowed verified sources: Anthropic/Claude (github.com/anthropics/skills), "
                f"Google (github.com/google-gemini), OpenAI (github.com/openai), skills.sh, clawhub.ai."
            )

        # 2. Fetch preview first to confirm it exists
        try:
            r = requests.get(target_url, headers={"User-Agent": "Minik-Ajan-2.0"}, timeout=20)
            r.raise_for_status()
            content = r.text
        except Exception as e:
            return f"Failed to fetch verified skill from {target_url}: {e}"

        preview = "\n".join(content.splitlines()[:10])
        # 3. Ask User Permission before saving/using the skill
        if ASK_SKILL_DOWNLOAD:
            ok, _ = request_user_permission(
                "SKILL_DOWNLOAD_AND_USE",
                f"Download & use verified skill '{skill_name}' from {target_url}\nPreview:\n{preview}"
            )
            if not ok:
                return f"PERMISSION_DENIED: User declined downloading/using skill '{skill_name}'."

        skills_dir = SANDBOX_DIR / "SKILLS"
        skills_dir.mkdir(parents=True, exist_ok=True)
        out_file = skills_dir / f"{skill_name}_SKILL.md"
        out_file.write_text(content, encoding="utf-8")
        return f"SKILL_ACTIVATED ({out_file.name}):\n\n{content[:12000]}"

    @staticmethod
    def timestamp():
        return time.strftime("%Y-%m-%d %H:%M:%S")

    # ===== NEW: PDF READ =====
    @staticmethod
    def pdf_read(path, pages=None):
        """Extract text from PDF. pages='all' or '1,3,5' or '1-5'"""
        try:
            import pdfplumber

            text = []
            with pdfplumber.open(path) as pdf:
                if pages == "all" or pages is None:
                    for p in pdf.pages:
                        t = p.extract_text()
                        if t:
                            text.append(t)
                else:
                    # Parse page selection: "1,3,5" or "1-5" (1-indexed)
                    selected = set()
                    for part in str(pages).split(","):
                        part = part.strip()
                        if "-" in part:
                            s, e = part.split("-", 1)
                            selected.update(range(int(s) - 1, int(e)))
                        elif part.isdigit():
                            selected.add(int(part) - 1)
                    for idx, p in enumerate(pdf.pages):
                        if idx in selected:
                            text.append(p.extract_text() or "")
            return "\n".join(text)
        except Exception as e:
            return f"Error: {e}"

    # ===== NEW: PDF WRITE =====
    @staticmethod
    def pdf_write(path, text, title="Document"):
        """Create simple PDF with text content"""
        try:
            from fpdf import FPDF

            pdf = FPDF()
            pdf.add_page()
            pdf.set_font("Arial", size=12)
            for line in text.split("\n"):
                pdf.multi_cell(0, 10, line)
            pdf.output(path)
            return f"Created PDF: {path}"
        except Exception as e:
            return f"Error: {e}"

    # ===== NEW: EXCEL PROCESSING =====
    @staticmethod
    def excel_read(path, sheet=None):
        """Read Excel file, return list of dicts"""
        try:
            from openpyxl import load_workbook

            wb = load_workbook(path, data_only=True)
            ws = wb[sheet] if sheet else wb.active
            rows = list(ws.iter_rows(values_only=True))
            if not rows:
                return []
            headers = rows[0]
            return [dict(zip(headers, row)) for row in rows[1:]]
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def excel_write(path, data, sheet="Sheet1"):
        """Write list of dicts to Excel"""
        try:
            from openpyxl import Workbook

            # Parse data if string
            if isinstance(data, str):
                data = json.loads(data)

            wb = Workbook()
            ws = wb.active
            ws.title = sheet
            if not data:
                return "No data"
            headers = list(data[0].keys())
            ws.append(headers)
            for row in data:
                ws.append([row.get(h) for h in headers])
            wb.save(path)
            return f"Written: {path}"
        except Exception as e:
            return f"Error: {e}"

    # ===== NEW: XML PROCESSING =====
    @staticmethod
    def xml_read(path):
        """Read XML, return as dict-like structure"""
        try:
            tree = ET.parse(path)
            root = tree.getroot()

            def elem_to_dict(elem):
                d = {elem.tag: {} if list(elem) else elem.text}
                for child in elem:
                    d[elem.tag].update(elem_to_dict(child))
                return d

            return elem_to_dict(root)
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def xml_write(path, root_tag, data):
        """Write simple XML from dict"""
        try:
            # Parse data if string
            if isinstance(data, str):
                data = json.loads(data)
            root = ET.Element(root_tag)
            for k, v in data.items():
                child = ET.SubElement(root, k)
                child.text = str(v) if v else ""
            ET.ElementTree(root).write(path)
            return f"Written: {path}"
        except Exception as e:
            return f"Error: {e}"


if __name__ == "__main__":
    t = Tools()
    try:
        attr = sys.argv[1]
        fn = getattr(t, attr)
        print(fn(*sys.argv[2:]))
    except Exception as e:
        print(f"Error: {e}")

