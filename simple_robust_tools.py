import sys, os, subprocess, requests, json, time, xml.etree.ElementTree as ET
from pathlib import Path
try:
    from openpyxl import Workbook
except ImportError:
    Workbook = None

def load_dotenv_simple():
    """Lightweight .env loader so python-dotenv is not required."""
    for candidate in [Path.cwd() / ".env", Path(__file__).resolve().parent / ".env", Path(__file__).resolve().parent.parent / ".env"]:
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


class Tools:
    @staticmethod
    def read(path):
        try:
            with open(path, "r") as f:
                return f.read(10_000_000)
        except Exception as e:
            return f"Error: {e}"

    @staticmethod
    def write(path, content):
        try:
            with open(path, "w") as f:
                f.write(content)
            return f"Written {path}"
        except Exception as e:
            return f"Error writing {path}: {e}"

    @staticmethod
    def list(path="."):
        try:
            return "\n".join(os.listdir(path))
        except Exception as e:
            return f"Error listing {path}: {e}"

    @staticmethod
    def append(path, content):
        try:
            with open(path, "a") as f:
                f.write(content)
            return f"Appended to {path}"
        except Exception as e:
            return f"Error appending {path}: {e}"

    @staticmethod
    def mkdir(path):
        try:
            os.makedirs(path, exist_ok=True)
            return f"Created directory {path}"
        except Exception as e:
            return f"Error creating directory {path}: {e}"

    @staticmethod
    def edit(path, old, new, occ=1):
        try:
            with open(path, "r") as f:
                content = f.read()
            try:
                occ_int = int(occ)
            except ValueError:
                return f"Error: Occurrence '{occ}' is not an integer"
            new_content = content.replace(old, new, occ_int)
            with open(path, "w") as f:
                f.write(new_content)
            return f"Edited {path}"
        except Exception as e:
            return f"Error editing {path}: {e}"

    @staticmethod
    def run_shell_command(cmd):
        try:
            result = subprocess.run(cmd, shell=True, text=True, capture_output=True)
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except Exception as e:
            return f"Execution failed: {e}"

    @staticmethod
    def run_shell_script(path):
        try:
            result = subprocess.run(["bash", path], text=True, capture_output=True)
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except Exception as e:
            return f"Execution failed: {e}"

    @staticmethod
    def run_python_script(path):
        try:
            result = subprocess.run([sys.executable, path], text=True, capture_output=True)
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"
        except Exception as e:
            return f"Execution failed: {e}"

    @staticmethod
    def pip_install(pkgs):
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pip", "install"] + pkgs.split(" "), text=True, capture_output=True
            )
            return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        except Exception as e:
            return f"Install failed: {e}"

    @staticmethod
    def apt_install(pkgs):
        try:
            if "apt-get" in os.popen("ps -ef").read():
                return "apt_install (apt-get install) cannot be used concurently !"

            subprocess.run(["apt-get", "update"], text=True, capture_output=True)
            result = subprocess.run(
                ["apt-get", "install", "-y"] + pkgs.split(" "),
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
        try:
            from duckduckgo_search import DDGS
            with DDGS() as ddgs:
                results = []
                for r in ddgs.text(query, max_results=int(num_results)):
                    results.append(f"Title: {r['title']}\nSnippet: {r['body']}\nURL: {r['href']}\n---")
                return "\n".join(results) if results else "No results found"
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

