from __future__ import annotations

import ast
import difflib
import fnmatch
import hashlib
import html as _html
import json
import netrc
import os
import re
import shlex
import signal
import subprocess
import stat
import shutil
import sys
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, NamedTuple

import requests

try:
    import yaml
except ImportError:
    yaml = None


# ==========================================
# ENV & ~/.netrc CREDENTIAL RESOLUTION (v3.0)
# ==========================================
_DDG_MIN_INTERVAL_S: float = max(0.5, float(os.getenv("MINIK_DDG_MIN_INTERVAL_S", "2.0")))
_DDG_COOLDOWN_S: float = max(10.0, float(os.getenv("MINIK_DDG_COOLDOWN_S", "60.0")))
_TR_QUERY_RE = re.compile(r"[çğıöşüÇĞİÖŞÜ]|\b(türkiye|turkey|turkish|tcmb|bist|ankara|istanbul|izmir|erdoğan|ekonomi|enflasyon|deprem|son dakika)\b", flags=re.I)


def _strip_html_tags(raw: str) -> str:
    txt = _html.unescape(raw or "")
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _feed_item(item: ET.Element, *, atom: bool) -> str:
    def field(name: str) -> str:
        return _strip_html_tags(item.findtext(f"{{*}}{name}") or "")

    title = field("title")
    published = field("updated" if atom else "pubDate")
    summary = field("summary" if atom else "description")[:360]
    if not atom and summary.lower() == title.lower():
        summary = ""
    # An Atom link can have an href but no children, so test for None explicitly.
    link = item.find("{*}link")
    url = ""
    if link is not None:
        url = link.get("href", "") if atom else link.text or ""
    fields = (
        ("Source", "" if atom else field("source")),
        ("Published", published), ("Summary", summary), ("URL", url.strip()),
    )
    lines = [f"Title: {title}"]
    lines.extend(f"{label}: {value}" for label, value in fields if value)
    return "\n".join(lines) + "\n---"


def _parse_rss_xml(xml_text: str, max_items: int = 20) -> str | None:
    """Extract plain text from RSS and Atom without treating ordinary HTML as a feed."""
    text = (xml_text or "").lstrip()
    if not text.startswith(("<?xml", "<rss", "<feed")):
        return None
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, LookupError, ValueError):
        return None
    items = root.findall(".//{*}item")
    if not items:
        entries = root.findall(".//{*}entry")
        return "\n".join(_feed_item(entry, atom=True) for entry in entries[:max_items]) or None
    title = _strip_html_tags(root.findtext("./{*}channel/{*}title") or "")
    lines = [f"Feed: {title}"] if title else []
    lines.extend(_feed_item(item, atom=False) for item in items[:max_items])
    return "\n".join(lines) or None


_SEARCH_ROT_LOCK = threading.Lock()
_SEARCH_ROT_IDX: int = 0
_SEARCH_GLOBAL_NEXT: float = 0.0
_SEARCH_GLOBAL_INTERVAL_S: float = max(0.1, float(os.getenv("MINIK_SEARCH_GLOBAL_INTERVAL_S", "0.5")))
_PROVIDER_COOLDOWN: dict[str, float] = {}
_PROVIDER_NEXT_ALLOWED: dict[str, float] = {}
_SEARCH_NEWS_RE = re.compile(r"\b(news|today|latest|202\d|december|aralık|son dakika|bugün|gündem|headlines)\b", flags=re.I)


def _global_search_throttle(control: TurnControl) -> None:
    """Global cross-provider rate limiter across all parallel threads/workers."""
    global _SEARCH_GLOBAL_NEXT
    wait_s = 0.0
    with _SEARCH_ROT_LOCK:
        now = time.monotonic()
        wait_s = max(0.0, _SEARCH_GLOBAL_NEXT - now)
        _SEARCH_GLOBAL_NEXT = max(now, _SEARCH_GLOBAL_NEXT) + _SEARCH_GLOBAL_INTERVAL_S
    if wait_s > 0:
        control.wait(min(wait_s, 3.0))


def _provider_ready(name: str, min_interval_s: float) -> float | None:
    """Return wait seconds if provider is healthy, or None if on cooldown."""
    now = time.monotonic()
    with _SEARCH_ROT_LOCK:
        if now < _PROVIDER_COOLDOWN.get(name, 0.0):
            return None
        wait_s = max(0.0, _PROVIDER_NEXT_ALLOWED.get(name, 0.0) - now)
        if wait_s > 2.5:
            return None
        _PROVIDER_NEXT_ALLOWED[name] = max(now, _PROVIDER_NEXT_ALLOWED.get(name, 0.0)) + min_interval_s
        return wait_s


def _trip_provider(name: str, cooldown_s: float = 60.0) -> None:
    with _SEARCH_ROT_LOCK:
        _PROVIDER_COOLDOWN[name] = time.monotonic() + cooldown_s


def _search_result(title, source, date, snippet, url) -> str:
    lines = [f"Title: {_strip_html_tags(str(title or ''))}"]
    for label, value in (("Source", source), ("Published", date), ("Snippet", snippet)):
        if value:
            text = _strip_html_tags(str(value))
            lines.append(f"{label}: {text[:320] if label == 'Snippet' else text}")
    if url:
        lines.append(f"URL: {str(url).strip()}")
    return "\n".join(lines) + "\n---"


def _search_provider(provider: str, query: str, num: int, is_tr: bool, key: str, control: TurnControl) -> list[str]:
    news = bool(_SEARCH_NEWS_RE.search(query))
    if provider == "serper":
        endpoint = "https://google.serper.dev/" + ("news" if news else "search")
        payload = {"q": query, "num": num}
        if is_tr:
            payload.update(gl="tr", hl="tr")
        result = control.request("POST", endpoint, headers={"X-API-KEY": key}, json=payload, timeout=5)
    else:
        endpoint = "https://api.search.brave.com/res/v1/" + ("news" if news else "web") + "/search"
        params = {"q": query, "count": min(num, 10)}
        if is_tr:
            params.update(country="TR", search_lang="tr")
        result = control.request("GET", endpoint, headers={"X-Subscription-Token": key}, params=params, timeout=5)
    result.raise_for_status()
    data = result.json()
    if provider == "serper":
        items = data.get("news") or data.get("organic") or []
    else:
        items = (data if news else data.get("web") or {}).get("results") or []
    return [
        _search_result(item.get("title"), (item.get("meta_url") or {}).get("hostname") or item.get("source"),
                       item.get("date") or item.get("age") or item.get("page_age"),
                       item.get("snippet") or item.get("description"), item.get("link") or item.get("url"))
        for item in items[:num]
    ]


def _search_ddg(query: str, num: int, headers: dict, control: TurnControl) -> list[str]:
    from bs4 import BeautifulSoup

    result = control.request("POST", "https://lite.duckduckgo.com/lite/", data={"q": query}, headers=headers, timeout=3)
    result.raise_for_status()
    if "captcha" in result.text.lower():
        raise ValueError("DuckDuckGo requires a CAPTCHA.")
    soup = BeautifulSoup(result.text, "html.parser")
    snippets = soup.select("td.result-snippet")
    return [
        _search_result(link.get_text(strip=True), "", "", snippets[i].get_text(" ", strip=True) if i < len(snippets) else "",
                       link.get("href", ""))
        for i, link in enumerate(soup.select("a.result-link")[:num])
    ]


_secret_values: set[str] = set()


def _get_api_key_env_or_netrc(env_name: str, netrc_fn) -> str:
    val = os.getenv(env_name, "").strip() or netrc_fn()
    if len(val) >= 12:
        _secret_values.add(val)
    return val


def _next_search_order(has_serper: bool, has_brave: bool) -> list[str]:
    """Rotate across all active search providers (Serper, Brave, DuckDuckGo) with Google News RSS as clean safety net."""
    global _SEARCH_ROT_IDX
    pool: list[str] = []
    if has_serper:
        pool.append("serper")
    if has_brave:
        pool.append("brave")
    pool.append("ddg")
    if len(pool) > 1:
        with _SEARCH_ROT_LOCK:
            idx = _SEARCH_ROT_IDX % len(pool)
            _SEARCH_ROT_IDX += 1
        pool = pool[idx:] + pool[:idx]
    return pool + ["gnews"]


def _netrc_fallback(path: Path, hosts: tuple[str, ...]) -> str:
    """Recover a matching entry when an unrelated credential breaks the standard parser."""
    raw = read_regular_file(path.resolve(), 1024 * 1024).decode("utf-8", errors="ignore")
    wanted = {host.lower() for host in hosts}
    machine = ""
    for line in raw.splitlines():
        words = iter(line.split())
        for word in words:
            if word.startswith("#"):
                break
            token = word.lower()
            if token == "machine":
                machine = next(words, "").lower()
            elif token == "default":
                machine = ""
            elif token == "password":
                value = next(words, "").strip("'\"")
                if machine in wanted:
                    return value
    return ""


def get_api_key_from_netrc(hosts: tuple[str, ...]) -> str:
    path = Path.home() / ".netrc"
    try:
        parsed = netrc.netrc(str(path))
        for host in hosts:
            auth = parsed.authenticators(host)
            if auth and auth[2]:
                return auth[2].strip()
    except (OSError, ValueError, netrc.NetrcParseError):
        pass
    try:
        return _netrc_fallback(path, hosts)
    except (OSError, ValueError):
        return ""


def get_openrouter_api_key_from_netrc() -> str:
    return get_api_key_from_netrc(("openrouter.ai", "openrouter", "api.openrouter.ai"))


def get_brave_api_key_from_netrc() -> str:
    return get_api_key_from_netrc(("api.search.brave.com", "brave.com", "brave-api"))


def get_serper_api_key_from_netrc() -> str:
    return get_api_key_from_netrc(("google.serper.dev", "serper.dev", "serper-dev"))


def get_deepinfra_api_key_from_netrc() -> str:
    return get_api_key_from_netrc(("api.deepinfra.com", "deepinfra.com", "deepinfra"))


def get_deepseek_api_key_from_netrc() -> str:
    return get_api_key_from_netrc(("api.deepseek.com", "deepseek.com", "deepseek"))


MODEL_DEFAULTS = {
    "deepseek": "deepseek-flash",
    "deepinfra": "deepseek-ai/DeepSeek-V4.1-Flash",
    "openrouter": "@preset/deepseek-flash-fast",
    "ollama": "lfm3:latest",
    "codex": "sol",
    "agy": "helium",
}


def resolve_llm_provider(provider_override: str = "", model_override: str = "") -> dict[str, str]:
    """Select active OpenAI-compatible provider (DeepSeek, DeepInfra, or OpenRouter) without exposing secrets."""
    prov = (provider_override or os.getenv("LLM_PROVIDER", "")).strip().lower()
    model = (model_override or os.getenv("MODEL_NAME", "")).strip()
    if prov in ("ollama", "codex", "agy"):
        url = ""
        if prov == "ollama":
            base = os.getenv("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
            url = base.removesuffix("/v1/chat/completions").removesuffix("/v1") + "/v1/chat/completions"
        return {"provider": prov, "model": model or MODEL_DEFAULTS[prov], "url": url, "api_key": ""}
    ds_key = _get_api_key_env_or_netrc("DEEPSEEK_API_KEY", get_deepseek_api_key_from_netrc)
    di_key = _get_api_key_env_or_netrc("DEEPINFRA_API_KEY", get_deepinfra_api_key_from_netrc)
    or_key = _get_api_key_env_or_netrc("OPENROUTER_API_KEY", get_openrouter_api_key_from_netrc)

    if not prov:
        if ds_key and (model in ("", "deepseek-flash", "deepseek-chat", "deepseek-reasoner", "deepseek-v4-pro") or not di_key):
            prov = "deepseek"
        elif di_key and (not or_key or model.startswith("deepseek-ai/")):
            prov = "deepinfra"
        elif or_key:
            prov = "openrouter"
        else:
            prov = "deepinfra"

    defaults = {
        "deepseek": ("https://api.deepseek.com/v1", ds_key),
        "deepinfra": ("https://api.deepinfra.com/v1/openai", di_key),
        "openrouter": ("https://openrouter.ai/api/v1", or_key),
    }
    if prov not in defaults:
        prov = "openrouter"
    url, key = defaults[prov]
    base = os.getenv(f"{prov.upper()}_URL", url).rstrip("/")
    return {
        "provider": prov,
        "url": base if base.endswith("/chat/completions") else base + "/chat/completions",
        "api_key": key,
        "model": model or MODEL_DEFAULTS[prov],
    }


# Outbound secret redaction: scrubs provider tokens before tool output ever enters an LLM prompt.
SECRET_PATTERNS = [
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"sk-or-v1-[A-Za-z0-9_-]{16,}"),
    re.compile(r"sk-ant-[A-Za-z0-9_-]{16,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"ATATT3x[A-Za-z0-9_=-]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"fw_[A-Za-z0-9_-]{20,}"),
    re.compile(r"hf_[A-Za-z0-9]{20,}"),
    re.compile(r"tskey-[A-Za-z0-9_-]{20,}"),
    re.compile(r"pdl_live_apikey_[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bBSA[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"(?i)(?<=\bpassword\s)\S{12,}"),
]


def redact_secrets(text: str) -> tuple[str, int]:
    """Replace recognized API keys/tokens with [REDACTED_SECRET]; returns (scrubbed_text, hit_count)."""
    if not text or os.getenv("REDACT_SECRETS", "1") == "0":
        return text, 0
    hits = 0
    scrubbed = text
    for value in sorted(_secret_values.copy(), key=len, reverse=True):
        hits += scrubbed.count(value)
        scrubbed = scrubbed.replace(value, "[REDACTED_SECRET]")
    for pat in SECRET_PATTERNS:
        scrubbed, n = pat.subn("[REDACTED_SECRET]", scrubbed)
        hits += n
    return scrubbed, hits


def load_dotenv_simple():
    """Read only the app's configuration. Resolve netrc keys on demand."""
    root = Path(__file__).resolve().parent
    for candidate in (root / "config.env", root / ".env"):
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break



load_dotenv_simple()


# ==========================================
# SANDBOX & PERMISSION GATES
# ==========================================
SANDBOX_DIR = Path(os.getenv("AGENT_WORK_DIR", os.getcwd())).resolve()
ASK_SUDO = os.getenv("ASK_SUDO", "1") == "1"
ASK_SKILL_DOWNLOAD = os.getenv("ASK_SKILL_DOWNLOAD", "1") == "1"
STRICT_READ_BEFORE_EDIT = os.getenv("STRICT_READ_BEFORE_EDIT", "1") == "1"

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "AGENT_RUNS", ".pytest_cache", ".mypy_cache"}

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


def verified_skill_url(url: str) -> tuple[str, str]:
    """Match exact HTTPS origins and repository path components."""
    parsed = urllib.parse.urlsplit(url)
    path = parsed.path.rstrip("/")
    parts = path.split("/")
    if (parsed.scheme != "https" or parsed.netloc != parsed.hostname
            or any(part in ("", ".", "..") for part in parts[1:])
            or not re.fullmatch(r"/[a-zA-Z0-9_./-]+", path)):
        raise ValueError("Invalid skill URL.")
    origins = (urllib.parse.urlsplit(prefix) for prefix in VERIFIED_SKILL_HOSTS)
    if not any(parsed.hostname == origin.hostname and
               path.startswith(origin.path.rstrip("/") + "/") for origin in origins):
        raise ValueError("Unverified skill source.")
    name = parts[-2] if parts[-1].lower() == "skill.md" else parts[-1]
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", name):
        raise ValueError("Invalid skill name.")
    if parsed.hostname == "github.com" and len(parts) >= 6 and parts[3] == "blob":
        del parts[3]
        return "https://raw.githubusercontent.com" + "/".join(parts), name
    return parsed._replace(fragment="").geturl(), name


MAX_FILE_BYTES = 5 * 1024 * 1024
ACCESS_MODES = ("workspace", "ask", "host")


def read_regular_file(path: Path, limit: int = MAX_FILE_BYTES) -> bytes:
    """Check the open descriptor and bound the read even if the file grows."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"Expected a regular file: {path}")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected a regular file: {path}")
        if info.st_size > limit:
            raise ValueError(f"File exceeds {limit} bytes: {path}")
        data = source.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"File exceeds {limit} bytes: {path}")
        return data


def command_env() -> dict[str, str]:
    """Pass only execution essentials, never the agent's provider credentials."""
    allowed = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME",
               "VIRTUAL_ENV", "SYSTEMROOT", "WINDIR", "PATHEXT", "COMSPEC")
    return {key: os.environ[key] for key in allowed if key in os.environ}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class RunCancelledError(Exception):
    """The user stopped the active turn."""


class BudgetExceededError(Exception):
    """The active phase has reached its monotonic deadline."""


_HTTP_REQUEST = """
import ipaddress
import json
import socket
import sys
from urllib.parse import urlsplit, urljoin
import requests

def public_url(url):
    target = urlsplit(url)
    if target.scheme not in ("http", "https") or not target.hostname or target.username is not None:
        sys.exit("Expected a public HTTP or HTTPS URL.")
    addresses = socket.getaddrinfo(target.hostname, target.port, type=socket.SOCK_STREAM)
    if any(not ipaddress.ip_address(addr[4][0]).is_global for addr in addresses):
        sys.exit("Private or reserved network address blocked.")

try:
    options = json.load(sys.stdin.buffer)
    limit = options.pop("max_bytes", 2 * 1024 * 1024)
    public = options.pop("public", False)
    with requests.Session() as session:
        session.trust_env = False
        if public:
            options["allow_redirects"] = False
        for _ in range(6):
            if public:
                public_url(options["url"])
            response = session.request(**options, stream=True)
            if not public or not response.is_redirect:
                break
            options["url"] = urljoin(response.url, response.headers["Location"])
            response.close()
        else:
            sys.exit("Too many redirects.")
        body = bytearray()
        for chunk in response.iter_content(65536):
            if len(body) + len(chunk) > limit:
                sys.exit(f"Response exceeds {limit} bytes")
            body.extend(chunk)
except requests.RequestException as exc:
    sys.exit(str(exc))
metadata = [response.status_code, response.encoding, dict(response.headers)]
sys.stdout.buffer.write(json.dumps(metadata).encode() + b"\\n" + body)
"""


class TurnControl:
    """Shared limits for blocking operations within one agent turn."""

    def __init__(self):
        self.permissions: PermissionQueue | None = None
        self.stop = threading.Event()
        self.deadline: float | None = None

    def check(self) -> None:
        if self.stop.is_set():
            raise RunCancelledError("Stopped by user.")
        if self.deadline is not None and time.perf_counter() >= self.deadline:
            raise BudgetExceededError("Wall-clock budget exceeded.")

    def limit(self, seconds: float) -> float:
        self.check()
        if self.deadline is None:
            return seconds
        return max(0.0, min(seconds, self.deadline - time.perf_counter()))

    def wait(self, seconds: float) -> None:
        self.stop.wait(self.limit(seconds))
        self.check()

    def request(self, method: str, url: str, *, timeout: float, **kwargs) -> requests.Response:
        """Bound the whole request, including DNS, redirects and slow streaming bodies."""
        # requests' own timeout is per socket operation. Isolate the blocking call
        # so a stop can reap it even while DNS or a response read is blocked.
        payload = json.dumps({"method": method, "url": url, "timeout": self.limit(timeout), **kwargs})
        result = self.run(
            [sys.executable, "-P", "-c", _HTTP_REQUEST],
            input=payload.encode(), capture_output=True, timeout=timeout,
        )
        if result.returncode:
            raise requests.RequestException(result.stderr.decode(errors="replace").strip())
        metadata, _, body = result.stdout.partition(b"\n")
        status, encoding, headers = json.loads(metadata)
        response = requests.Response()
        response.status_code = status
        response.encoding = encoding
        response.headers.update(headers)
        response.url = url
        response._content = body
        response._content_consumed = True
        return response

    def run(self, argv, *, timeout, input=None, capture_output=False, **kwargs):
        """Reap the command and kill its process group on cancellation or timeout."""
        self.check()
        end = time.perf_counter() + timeout
        if capture_output:
            kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if input is not None:
            kwargs["stdin"] = subprocess.PIPE
        kwargs.setdefault("env", command_env())
        with subprocess.Popen(argv, start_new_session=os.name == "posix", **kwargs) as proc:
            try:
                while True:
                    remaining = end - time.perf_counter()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout)
                    try:
                        stdout, stderr = proc.communicate(input, timeout=self.limit(min(remaining, 0.1)))
                        self.check()
                        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
                    except subprocess.TimeoutExpired:
                        input = None
            except BaseException:
                try:
                    if os.name == "posix":
                        os.killpg(proc.pid, signal.SIGKILL)
                    else:
                        proc.kill()
                except ProcessLookupError:
                    pass
                proc.wait()
                raise


class PermissionQueue:
    """One FIFO per Web session. A response belongs to exactly one live request."""

    def __init__(self):
        self._lock = threading.Lock()
        self._pending = {}
        self._answers = {}

    def pending(self):
        with self._lock:
            return next(iter(self._pending.values()), None)

    def respond(self, request_id: str, approved: bool, password: str = "") -> bool:
        with self._lock:
            if not request_id or request_id != next(iter(self._pending), None):
                return False
            item = self._pending.pop(request_id)
            self._answers[request_id] = (approved, password if approved and item["requires_sudo"] else "")
            return True

    def wait(self, item: dict, control: TurnControl) -> tuple[bool, str]:
        request_id = item["id"]
        with self._lock:
            self._pending[request_id] = item
        expires = time.monotonic() + 300
        try:
            while time.monotonic() < expires:
                control.check()
                with self._lock:
                    if request_id in self._answers:
                        return self._answers.pop(request_id)
                control.wait(0.1)
            return False, ""
        finally:
            with self._lock:
                self._pending.pop(request_id, None)
                self._answers.pop(request_id, None)


_cli_approval_lock = threading.Lock()


def request_user_permission(
    category: str,
    detail: str,
    requires_sudo: bool = False,
    sandbox_dir: Path | None = None,
    control: TurnControl | None = None,
) -> tuple[bool, str]:
    """Route approvals to the Web session, interactive CLI, or legacy file client."""
    control = control or TurnControl()
    control.check()
    item = {"id": uuid.uuid4().hex, "category": category, "detail": detail, "requires_sudo": requires_sudo}
    if control.permissions is not None:
        return control.permissions.wait(item, control)
    if os.getenv("PERMISSION_MODE", "interactive") == "auto_approve":
        return True, ""
    while not _cli_approval_lock.acquire(timeout=control.limit(0.1)):
        control.check()
    try:
        root = (sandbox_dir or SANDBOX_DIR).resolve()
        print(f"Permission request [{category}] in {root}: {detail}", file=sys.stderr, flush=True)
        if os.getenv("INTERACTIVE_TTY", "1") == "1" and os.isatty(0):
            import select

            print("Approve / Onayla? [y/N]: ", end="", file=sys.stderr, flush=True)
            while not select.select([sys.stdin], [], [], control.limit(0.1))[0]:
                control.check()
            approved = sys.stdin.readline().strip().lower() in ("y", "yes", "e", "evet")
            if approved and requires_sudo:
                import getpass

                return True, getpass.getpass("Enter sudo password (empty for passwordless/cached): ")
            return approved, ""
        return _file_permission(root, item, control)
    finally:
        _cli_approval_lock.release()


def _file_permission(root: Path, item: dict, control: TurnControl) -> tuple[bool, str]:
    """Legacy noninteractive clients can approve or deny, with no password exchange."""
    request = root / "PERMISSION_REQUEST.json"
    response = root / "PERMISSION_RESPONSE.json"
    response.unlink(missing_ok=True)
    request.unlink(missing_ok=True)
    with request.open("x", encoding="utf-8") as stream:
        json.dump(item, stream, ensure_ascii=False)
    try:
        expires = time.monotonic() + 300
        while time.monotonic() < expires:
            control.check()
            if response.exists():
                try:
                    data = json.loads(read_regular_file(response, 8192))
                    response.unlink()
                    if data.get("id", item["id"]) == item["id"]:
                        return str(data.get("approved", "")).lower() in ("true", "1", "yes", "y", "evet", "e"), ""
                except (OSError, ValueError):
                    pass
            control.wait(0.1)
        return False, ""
    finally:
        request.unlink(missing_ok=True)
        response.unlink(missing_ok=True)


def resolve_sandbox_path(
    raw_path: str,
    action_name: str = "file_access",
    sandbox_dir: Path | None = None,
    control: TurnControl | None = None,
    permission_dir: Path | None = None,
    access_scope: str = "ask",
) -> tuple[bool, Path | str]:
    """Resolve path relative to workspace root; ask user permission if escaping root."""
    work_root = (sandbox_dir or SANDBOX_DIR).resolve()
    p = Path(raw_path)
    resolved = (p if p.is_absolute() else (work_root / p)).resolve()
    is_inside = (resolved == work_root) or (work_root in resolved.parents)
    if not is_inside and access_scope not in ("host", "ask"):
        return False, f"PERMISSION_DENIED: Outside workspace: {resolved}"
    if not is_inside and access_scope == "ask":
        ok, _ = request_user_permission(
            "OUTSIDE_SANDBOX_DIRECTORY",
            f"Tool '{action_name}' wants to access path outside workspace: {resolved}",
            sandbox_dir=permission_dir or work_root,
            control=control,
        )
        if not ok:
            return False, f"PERMISSION_DENIED: Access outside workspace ({resolved}) was rejected by user."
    return True, resolved


# ==========================================
# GROUNDED SKILL REGISTRY (Antigravity / Codex SKILL.md compatible)
# Why pinned skills over one-off tool outputs:
#   Tool observations get truncated/dropped during compaction; pinned skills stay anchored in system context.
# ==========================================
def _skill_metadata(raw: str) -> dict:
    if yaml is not None:
        try:
            meta = yaml.safe_load(raw)
            if isinstance(meta, dict):
                return meta
        except yaml.YAMLError:
            pass
    # Keep simple key/value skills usable without PyYAML or with malformed YAML.
    fields = {}
    for line in raw.splitlines():
        key, separator, value = line.partition(":")
        if separator and value.strip():
            fields[key.strip()] = value.strip().strip("'\"")
    return fields


def _parse_skill_frontmatter(md_text: str, fallback_name: str) -> tuple[str, str, str]:
    """Extract name, description and body from a SKILL.md file."""
    parts = md_text.split("---", 2)
    meta, body = {}, md_text
    if md_text.startswith("---") and len(parts) == 3:
        meta = _skill_metadata(parts[1].strip())
        body = parts[2].strip()
    name = str(meta.get("name") or fallback_name).strip()
    description = str(meta.get("description") or "").strip()
    if not description:
        first_line = next((line.strip("# ").strip() for line in body.splitlines() if line.strip()), "Local skill")
        description = first_line[:160]
    return name, description, body


class SkillRegistry:
    """Discovers SKILL.md files across workspace/repo/user dirs and pins loaded skills across compaction."""

    def __init__(self, workspace_dir: Path, extra_dirs: list[Path] | None = None):
        self.workspace_dir = workspace_dir.resolve()
        self.repo_dir = Path(__file__).resolve().parent
        self.search_roots: list[Path] = []
        for candidate in [
            self.workspace_dir / "SKILLS",
            self.repo_dir / "SKILLS",
            *(extra_dirs or []),
        ]:
            resolved = candidate.resolve()
            if candidate == self.workspace_dir / "SKILLS" and not resolved.is_relative_to(self.workspace_dir):
                continue
            if resolved not in self.search_roots:
                self.search_roots.append(resolved)

        for item in os.getenv("SKILL_DIRS", "").split(os.pathsep):
            if item.strip():
                path = Path(item.strip()).expanduser().resolve()
                if path not in self.search_roots:
                    self.search_roots.append(path)

        self.index: dict[str, dict[str, Any]] = {}
        self.pinned: dict[str, str] = {}
        self.refresh()

    def refresh(self) -> None:
        """Scan skill roots for SKILL.md or *_SKILL.md files (first-found wins by priority)."""
        index = {}
        for root in self.search_roots:
            if not root.is_dir():
                continue
            for md_file in sorted(root.rglob("*.md")):
                if md_file.name != "SKILL.md" and not md_file.name.endswith("_SKILL.md"):
                    continue
                try:
                    if not md_file.resolve().is_relative_to(root):
                        continue
                    text = read_regular_file(md_file).decode("utf-8", errors="replace")
                except Exception:
                    continue
                fallback = md_file.parent.name if md_file.name == "SKILL.md" else md_file.stem.replace("_SKILL", "")
                name, desc, _ = _parse_skill_frontmatter(text, fallback)
                index.setdefault(name, {"name": name, "description": desc, "path": md_file})
        self.index = index

    def format_index_for_prompt(self) -> str:
        """Lean one-line-per-skill index for the system prompt (low token footprint)."""
        self.refresh()
        if not self.index:
            return ""
        lines = [
            "AVAILABLE LOCAL SKILLS (call load_skill(name) BEFORE starting a matching task so its rules stay pinned):"
        ]
        for name, info in sorted(self.index.items()):
            lines.append(f"- {name}: {info['description']}")
        return "\n".join(lines)

    def load(self, name: str, max_chars: int = 8000) -> str:
        """Load and pin a skill by name so it survives context compaction."""
        self.refresh()
        key = name.strip()
        info = self.index.get(key)
        if not info:
            # Case-insensitive or substring fallback
            low = key.lower()
            matches = [v for k, v in self.index.items() if low == k.lower() or low in k.lower()]
            if len(matches) == 1:
                info = matches[0]
            elif len(matches) > 1:
                return "ERROR: Ambiguous skill name. Matches: " + ", ".join(m["name"] for m in matches)
            else:
                avail = ", ".join(sorted(self.index.keys())) or "(none)"
                return f"ERROR: Skill '{name}' not found. Available local skills: {avail}"
        try:
            text = read_regular_file(Path(info["path"])).decode("utf-8", errors="replace")
            _, _, body = _parse_skill_frontmatter(text, info["name"])
            trimmed = body[:max_chars]
            self.pinned[info["name"]] = trimmed
            return f"SKILL PINNED [{info['name']}] ({info['path']}):\n\n{trimmed}"
        except Exception as exc:
            return f"ERROR loading skill '{name}': {exc}"

    def format_pinned_for_prompt(self) -> str:
        """Return all pinned skills to anchor inside system/pinned context."""
        if not self.pinned:
            return ""
        blocks = ["ACTIVE PINNED SKILLS (obey strictly):"]
        for name, body in self.pinned.items():
            blocks.append(f"### SKILL: {name}\n{body}")
        return "\n\n".join(blocks)


# ==========================================
# IN-PROCESS TOOL RUNTIME (v3.0 CODEX + ANTIGRAVITY CORE)
# ==========================================
def _pick_default_docker_image(run=subprocess.run) -> str:
    env_img = os.getenv("MINIK_DOCKER_IMAGE", "").strip()
    if env_img:
        return env_img
    for candidate in ("minik-ajan:base", "minik-harness-base:latest", "python:3.12-slim"):
        try:
            r = run(["docker", "image", "inspect", candidate], capture_output=True, timeout=5)
            if r.returncode == 0:
                return candidate
        except Exception:
            break
    return "python:3.12-slim"


def docker_available(run=subprocess.run) -> bool:
    try:
        r = run(["docker", "info"], capture_output=True, timeout=5)
        return r.returncode == 0
    except Exception:
        return False


class ToolRuntime:
    """
    Dual-mode in-process tool runtime:
      - execution_mode='docker' (DEFAULT): executes shell/python inside a persistent isolated Docker container
        with ONLY workspace_dir bind-mounted at /workspace (host API keys never enter the container).
      - execution_mode='folder': executes strictly contained to workspace_dir on host (zero Docker needed).
      - agent_mode='edit'|'plan': mechanical read-only gate blocking all MUTATING_TOOLS in /plan mode.
      - permission_policy='auto'|'ask'|'strict': explicit permission profile inherited cleanly by team members.
    """

    def __init__(
        self,
        workspace_dir: str | Path | None = None,
        strict_read_before_edit: bool | None = None,
        extra_skill_dirs: list[Path] | None = None,
        execution_mode: str | None = None,
        agent_mode: str = "edit",
        permission_policy: str | None = None,
        permission_dir: str | Path | None = None,
        access_scope: str = "workspace",
        docker_image: str = "",
        container_name: str | None = None,
        allow_folder_fallback: bool | None = None,
    ):
        self.workspace_dir = Path(workspace_dir or SANDBOX_DIR).resolve()
        self.workspace_dir.mkdir(parents=True, exist_ok=True)
        self.permission_dir = Path(permission_dir or self.workspace_dir).resolve()
        self.permission_dir.mkdir(parents=True, exist_ok=True)
        self.strict_read_before_edit = (
            STRICT_READ_BEFORE_EDIT if strict_read_before_edit is None else strict_read_before_edit
        )
        req_exec = (execution_mode or os.getenv("AGENT_EXEC_MODE", "docker")).strip().lower()
        self.execution_mode = req_exec if req_exec in ("docker", "folder") else "docker"
        self.agent_mode = agent_mode if agent_mode in ("edit", "plan") else "edit"
        default_perm = "auto" if os.getenv("PERMISSION_MODE", "").lower() == "auto_approve" else "ask"
        req_perm = (permission_policy or os.getenv("AGENT_PERMISSION_POLICY", default_perm)).strip().lower()
        self.permission_policy = req_perm if req_perm in ("auto", "ask", "strict") else "ask"
        self.access_scope = access_scope if access_scope in ACCESS_MODES else "workspace"
        self.control = TurnControl()
        self.docker_image = docker_image or os.getenv("MINIK_DOCKER_IMAGE", "").strip()
        self._docker_lock = threading.RLock()
        self._container_owner: ToolRuntime | None = None
        self.container_name: str | None = container_name
        self._owns_container: bool = container_name is None
        self.allow_folder_fallback = (
            (os.getenv("ALLOW_FOLDER_FALLBACK", "0") == "1")
            if allow_folder_fallback is None
            else allow_folder_fallback
        )
        self.fallback_notice: str = ""
        self.read_hashes: dict[str, str] = {}
        self.modified_files: list[str] = []
        self.redactions_count: int = 0
        self.tool_stats: list[dict[str, Any]] = []
        self.skills = SkillRegistry(self.workspace_dir, extra_dirs=extra_skill_dirs)

    def ensure_docker_container(self) -> tuple[bool, str]:
        """Start the persistent isolated Docker container for this workspace if not already running."""
        with self._docker_lock:
            return self._ensure_docker_container()

    def _docker_failure(self, reason: str) -> tuple[bool, str]:
        self.control.check()
        if not self.allow_folder_fallback or self.access_scope == "host":
            return False, f"ERROR: {reason} Start Docker or switch to Folder mode explicitly."
        self.execution_mode = "folder"
        self.fallback_notice = f"{reason[:180]} Fell back to workspace-contained Folder mode."
        return True, "folder_fallback"

    def _container_running(self) -> bool:
        if not self.container_name:
            return False
        check = self.control.run(
            ["docker", "inspect", "-f", "{{.State.Running}}", self.container_name],
            capture_output=True, text=True, timeout=5,
        )
        return check.returncode == 0 and check.stdout.strip() == "true"

    def _ensure_docker_container(self) -> tuple[bool, str]:
        self.control.check()
        if self.execution_mode != "docker":
            return True, "folder_mode"
        if self._container_running():
            return True, self.container_name
        if not self._owns_container:
            return False, "ERROR: Shared Docker container is unavailable."
        if self.container_name:
            self.close()
            if self.container_name:
                return False, "ERROR: Docker cleanup incomplete."
        if not docker_available(self.control.run):
            return self._docker_failure("Docker daemon unavailable.")
        if not self.docker_image:
            self.docker_image = _pick_default_docker_image(self.control.run)
            self.control.check()
        cname = self.container_name or f"minik-ajan-{uuid.uuid4().hex[:8]}"
        cmd = [
            "docker", "run", "-d", "--rm",
            "--name", cname,
            "--security-opt=no-new-privileges", "--cap-drop=ALL", "--pids-limit=256",
            "--user", f"{os.getuid()}:{os.getgid()}" if hasattr(os, "getuid") else "1000:1000",
            "--env", "HOME=/tmp", "--env", "PATH=/tmp/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "-v", f"{self.workspace_dir}:/workspace",
            "-w", "/workspace",
            "--memory", os.getenv("MINIK_DOCKER_MEM", "2g"),
            "--cpus", os.getenv("MINIK_DOCKER_CPUS", "2"),
            self.docker_image,
            "sleep", "infinity",
        ]
        try:
            res = self.control.run(cmd, capture_output=True, text=True, timeout=60)
        except (RunCancelledError, BudgetExceededError, subprocess.TimeoutExpired):
            self.container_name = cname
            self.close()
            raise
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "docker run failed").strip()
            return self._docker_failure(f"Failed starting Docker container ({self.docker_image}): {err}")
        self.container_name = cname
        return True, cname

    def close(self) -> None:
        """Stop and remove the workspace Docker container if this runtime owns it."""
        with self._docker_lock:
            self._close_container()

    def _close_container(self) -> None:
        if self.container_name and self._owns_container:
            try:
                result = subprocess.run(["docker", "rm", "-f", self.container_name], env=command_env(), capture_output=True, timeout=2)
                if result.returncode and b"No such container" not in result.stderr:
                    return
            except (OSError, subprocess.TimeoutExpired):
                return
            self.container_name = None

    def set_execution_mode(self, mode: str) -> str:
        m = mode.strip().lower()
        if m not in ("docker", "folder"):
            return f"ERROR: Unknown mode '{mode}'. Use 'docker' or 'folder'."
        if m == self.execution_mode:
            return f"Already in {m} mode."
        if m == "folder":
            self.close()
            if self.container_name:
                return "ERROR: Docker cleanup incomplete."
            self.execution_mode = "folder"
            return f"Switched to folder-contained mode ({self.workspace_dir})."
        self.execution_mode = "docker"
        ok, info = self.ensure_docker_container()
        if not ok:
            return info
        if self.execution_mode == "folder":
            return self.fallback_notice
        return f"Switched to Docker container mode ({info}, image={self.docker_image}, mount=/workspace)."

    def _to_container_path(self, target: Path) -> str:
        return str(Path("/workspace") / target.relative_to(self.workspace_dir))

    def _check_permission(self, category: str, details: str, requires_sudo: bool = False) -> tuple[bool, str]:
        if self.permission_policy == "auto" and not (requires_sudo and ASK_SUDO):
            return True, ""
        return request_user_permission(category, details, requires_sudo=requires_sudo,
                                       sandbox_dir=self.permission_dir, control=self.control)

    def _resolve(self, raw_path: str, action: str) -> tuple[bool, Path | str]:
        # Translate /workspace/... convenience paths seamlessly when in Docker mode
        cleaned = str(raw_path or "").strip()
        if cleaned == "/workspace":
            cleaned = "."
        elif cleaned.startswith("/workspace/"):
            cleaned = cleaned[len("/workspace/"):]
        return resolve_sandbox_path(
            cleaned, action_name=action, sandbox_dir=self.workspace_dir,
            control=self.control, permission_dir=self.permission_dir, access_scope=self.access_scope,
        )

    def _record_modified(self, target: Path) -> None:
        try:
            self.read_hashes[str(target)] = _sha256_bytes(read_regular_file(target))
        except (OSError, ValueError):
            self.read_hashes.pop(str(target), None)
        rel = str(target.relative_to(self.workspace_dir)) if self.workspace_dir in target.parents else str(target)
        if rel not in self.modified_files:
            self.modified_files.append(rel)

    def _invoke_tool(self, handler: Callable, arguments: dict | list) -> str:
        if isinstance(arguments, dict):
            result = handler(self, **arguments)
        elif isinstance(arguments, list):
            result = handler(self, *arguments)
        else:
            result = handler(self, arguments)
        return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)

    def dispatch(self, name: str, arguments: dict[str, Any] | list[Any]) -> tuple[str, float]:
        """Dispatch tool call with mechanical /plan gate, permission checks, and secret redaction."""
        self.control.check()
        t0 = time.perf_counter()
        tool = TOOL_REGISTRY.get(name)
        if tool is None or tool.handler is None:
            return f"ERROR: Unknown tool '{name}'.", (time.perf_counter() - t0) * 1000.0

        # Mechanical Plan-Mode read-only enforcement
        if self.agent_mode == "plan" and name in MUTATING_TOOLS:
            out_str = (
                f"BLOCKED (PLAN MODE): Tool '{name}' is disabled in read-only /plan mode. "
                "Inspect and plan only; ask the user to switch to /edit to make changes."
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            self.tool_stats.append({"tool": name, "elapsed_ms": round(elapsed_ms, 1), "blocked": "plan_mode"})
            return out_str, elapsed_ms

        # Strict-mode file mutation permission check
        if self.permission_policy == "strict" and tool.permission == "file":
            ok_p, _ = self._check_permission("FILE_WRITE", f"{name}: {json.dumps(arguments, default=str, ensure_ascii=False)}")
            if not ok_p:
                return f"PERMISSION_DENIED: User rejected {name}.", (time.perf_counter() - t0) * 1000.0

        try:
            out_str = self._invoke_tool(tool.handler, arguments)
        except (RunCancelledError, BudgetExceededError):
            raise
        except TypeError as te:
            out_str = f"ERROR: Invalid arguments for '{name}': {te}"
        except Exception as exc:
            out_str = f"ERROR: Tool '{name}' raised {type(exc).__name__}: {exc}"
        self.control.check()
        out_str, red_hits = redact_secrets(out_str)
        if red_hits:
            self.redactions_count += red_hits
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.tool_stats.append({"tool": name, "elapsed_ms": round(elapsed_ms, 1), "redactions": red_hits})
        return out_str, elapsed_ms

    # ---- Navigation & Interval Reading (Antigravity / OpenCode style) ----
    def read(self, path: str, max_lines: int | str = 250) -> str:
        try:
            cap = max(20, min(1000, int(max_lines)))
        except ValueError:
            cap = 250
        return self._read_lines(path, 1, cap, "read")

    def read_range(self, path: str, start_line: int | str = 1, end_line: int | str = 200) -> str:
        try:
            start = max(1, int(start_line))
            end = min(max(start, int(end_line)), start + 399)
        except ValueError:
            return f"ERROR: start_line ({start_line}) and end_line ({end_line}) must be integers."
        return self._read_lines(path, start, end, "read_range")

    def _read_lines(self, path: str, start: int, end: int, action: str) -> str:
        ok, target = self._resolve(path, action)
        if not ok:
            return str(target)
        try:
            raw = read_regular_file(target)
        except (OSError, ValueError) as exc:
            return f"ERROR reading {path}: {exc}"
        self.read_hashes[str(target)] = _sha256_bytes(raw)
        lines = raw.decode("utf-8", errors="replace").splitlines()
        total = len(lines)
        if not total:
            return f"[{path}: empty file (0 lines)]"
        start, end = min(start, total), min(end, total)
        body = "\n".join(f"{n:5d} | {lines[n - 1]}" for n in range(start, end + 1))
        if action == "read_range":
            return f"[{path}: lines {start}-{end} of {total}]\n{body}"
        if end == total:
            return f"[{path}: {total} lines]\n{body}"
        return (f"[{path}: showing lines 1-{end} of {total}]\n{body}\n"
                f"[Truncated: call read_range('{path}', {end + 1}, {min(total, end + 200)}) or file_outline('{path}')]")

    @staticmethod
    def _python_symbols(nodes: list[ast.stmt], indent: str = "") -> Iterator[str]:
        for node in nodes:
            location = f"{indent}L{node.lineno}-L{node.end_lineno}"
            if isinstance(node, ast.ClassDef) and not indent:
                yield f"{location}: class {node.name}"
                yield from ToolRuntime._python_symbols(node.body, "  ")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = ", ".join(arg.arg for arg in node.args.args)
                yield f"{location}: def {node.name}({args})"

    def file_outline(self, path: str) -> str:
        """Give read_range line numbers for symbols and headings."""
        ok, target = self._resolve(path, "file_outline")
        if not ok:
            return str(target)
        try:
            text = read_regular_file(target).decode("utf-8", errors="replace")
            lines = text.splitlines()
            heading = f"Outline of {path} ({len(lines)} lines)"
            ext = target.suffix.lower()
            if ext == ".py":
                tree = ast.parse(text, filename=str(target))
                symbols = list(self._python_symbols(tree.body))
                empty = "no top-level defs/classes"
            else:
                markdown = ext in (".md", ".markdown")
                pattern = re.compile(r"^#{1,6}\s+" if markdown else (
                    r"^\s*(?:export\s+)?(?:async\s+)?"
                    r"(?:function|class|def|fn|func|struct|interface|type)\s+[A-Za-z_]\w*"
                ))
                symbols = [
                    f"L{index}: {line.strip() if markdown else line.strip()[:120]}"
                    for index, line in enumerate(lines, 1) if pattern.match(line)
                ]
                empty = "no markdown headings" if markdown else "no symbols matched"
            if not symbols:
                return f"[{heading}: {empty}]"
            return "\n".join([f"[{heading}]", *symbols])
        except SyntaxError as exc:
            return f"SYNTAX_ERROR in {path} at line {exc.lineno}: {exc.msg}"
        except (OSError, ValueError) as exc:
            return f"ERROR outlining {path}: {exc}"

    def _walk_files(self, target: Path) -> Iterator[Path]:
        """Share traversal order and pruning. Stop walking as soon as the caller has enough."""
        for root, dirs, files in os.walk(target):
            dirs[:] = sorted(name for name in dirs if name not in SKIP_DIRS)
            for name in sorted(files):
                self.control.check()
                yield Path(root) / name

    def find_files(self, pattern: str = "*", path: str = ".", max_results: int | str = 100) -> str:
        """Recursively find files matching glob or substring, skipping noisy dirs."""
        ok, target = self._resolve(path, "find_files")
        if not ok:
            return str(target)
        try:
            limit = max(1, min(500, int(max_results)))
        except ValueError:
            limit = 100
        matches: list[str] = []
        has_wild = any(ch in pattern for ch in "*?[")
        for file in self._walk_files(target):
            rel = str(file.relative_to(target))
            matched = (
                fnmatch.fnmatch(file.name, pattern) or fnmatch.fnmatch(rel, pattern)
                if has_wild else pattern.lower() in rel.lower()
            )
            if matched:
                matches.append(rel)
                if len(matches) >= limit:
                    return "\n".join(matches) + f"\n... (truncated at {limit})"
        return "\n".join(matches) if matches else f"No files matched '{pattern}' under {path}."

    @staticmethod
    def _grep_match(path: str, lines: list[str], index: int, context: int) -> str:
        if not context:
            return f"{path}:{index + 1}: {lines[index].strip()[:200]}"
        block = [f"-- {path}:{index + 1} --"]
        for pos in range(max(0, index - context), min(len(lines), index + context + 1)):
            mark = ">" if pos == index else " "
            block.append(f"{mark} {pos + 1:5d} | {lines[pos][:200]}")
        return "\n".join(block)

    def grep_search(
        self,
        pattern: str,
        path: str = ".",
        file_glob: str = "*",
        context_lines: int | str = 0,
        max_matches: int | str = 50,
    ) -> str:
        """Pure-Python regex/literal codebase search with optional +-context lines."""
        ok, target = self._resolve(path, "grep_search")
        if not ok:
            return str(target)
        try:
            limit = max(1, min(200, int(max_matches)))
            ctx = max(0, min(5, int(context_lines)))
        except ValueError:
            limit, ctx = 50, 0
        try:
            rx = re.compile(pattern)
        except re.error:
            rx = re.compile(re.escape(pattern))

        files = [target] if target.is_file() else (
            file for file in self._walk_files(target) if fnmatch.fnmatch(file.name, file_glob)
        )
        hits: list[str] = []
        for file in files:
            try:
                raw = read_regular_file(file, 2_000_000)
            except (OSError, ValueError):
                continue
            if b"\x00" in raw[:4096]:
                continue
            lines = raw.decode("utf-8", errors="replace").splitlines()
            rel = str(file.relative_to(self.workspace_dir)) if self.workspace_dir in file.parents else str(file)
            for index, line in enumerate(lines):
                if rx.search(line):
                    hits.append(self._grep_match(rel, lines, index, ctx))
                    if len(hits) >= limit:
                        return "\n".join(hits) + f"\n... (truncated at {limit} matches)"
        return "\n".join(hits) if hits else f"No matches for /{pattern}/ under {path}."

    def list(self, path: str = ".") -> str:
        ok, target = self._resolve(path, "list")
        if not ok:
            return str(target)
        try:
            entries = sorted(os.listdir(target))
            return "\n".join(f"{n}/" if (target / n).is_dir() else n for n in entries) or "(empty directory)"
        except Exception as e:
            return f"ERROR listing {path}: {e}"

    def mkdir(self, path: str) -> str:
        ok, target = self._resolve(path, "mkdir")
        if not ok:
            return str(target)
        try:
            os.makedirs(target, exist_ok=True)
            return f"Created directory {path}"
        except Exception as e:
            return f"ERROR creating directory {path}: {e}"

    def write(self, path: str, content: str) -> str:
        ok, target = self._resolve(path, "write")
        if not ok:
            return str(target)
        try:
            existed = target.exists()
            old_lines = read_regular_file(target).decode("utf-8", errors="replace").splitlines() if existed else []
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            self._record_modified(target)
            return f"Written {path} ({len(content.splitlines())} lines, {'overwritten' if existed else 'created'}; was {len(old_lines)} lines)"
        except Exception as e:
            return f"ERROR writing {path}: {e}"

    def append(self, path: str, content: str) -> str:
        ok, target = self._resolve(path, "append")
        if not ok:
            return str(target)
        try:
            if target.exists() and not stat.S_ISREG(target.stat().st_mode):
                return f"ERROR: Expected a regular file: {path}"
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a", encoding="utf-8") as f:
                f.write(content)
            self._record_modified(target)
            return f"Appended {len(content)} chars to {path}"
        except Exception as e:
            return f"ERROR appending {path}: {e}"

    @staticmethod
    def _edit_preview(path: str, before: str, after: str) -> str:
        diff = list(difflib.unified_diff(
            before.splitlines(), after.splitlines(), fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="", n=2
        ))
        preview = "\n".join(diff[:60])
        if len(diff) > 60:
            preview += f"\n... ({len(diff) - 60} more diff lines)"
        return preview

    def _edit_guard(self, path: str, target: Path, raw: bytes) -> str | None:
        if not self.strict_read_before_edit:
            return None
        seen_hash = self.read_hashes.get(str(target))
        if seen_hash is None:
            return f"ERROR: Read-before-edit guard blocked '{path}'. Call read_range('{path}', ...) first."
        if seen_hash != _sha256_bytes(raw):
            return f"ERROR: Stale-file guard blocked '{path}' (file changed since last read). Re-read first."
        return None

    def edit(self, path: str, old: str, new: str, occurrence: int | str = "unique") -> str:
        """Strict anti-hallucination editor: read-before-edit hash guard, loud miss/ambiguity errors, unified diff."""
        ok, target = self._resolve(path, "edit")
        if not ok:
            return str(target)
        if not target.exists():
            return f"ERROR: Cannot edit '{path}' because file does not exist. Use 'write' to create new files."
        if not old:
            return "ERROR: 'old' text cannot be empty."

        try:
            raw = read_regular_file(target)
            error = self._edit_guard(path, target, raw)
            if error:
                return error
            content = raw.decode("utf-8", errors="replace")
            count = content.count(old)
            if count == 0:
                return f"ERROR: Target text not found in '{path}'. Verify exact lines with read_range('{path}', ...)."

            mode = str(occurrence).strip().lower()
            if mode == "unique" and count > 1:
                return f"ERROR: Target text matches {count} times in '{path}'. Add more context lines or set occurrence='all'."
            try:
                limit = int({"unique": 1, "all": -1}.get(mode, mode))
            except ValueError:
                return f"ERROR: occurrence '{occurrence}' must be 'unique', 'all', or an integer."
            new_content = content.replace(old, new, limit)
            replaced = count if limit < 0 else min(count, limit)

            if new_content == content:
                return f"WARNING: No changes made to '{path}' (old and new text identical)."

            target.write_text(new_content, encoding="utf-8")
            self._record_modified(target)
            preview = self._edit_preview(path, content, new_content)
            return f"Edited {path} ({replaced} occurrence(s)):\n{preview}"
        except Exception as e:
            return f"ERROR editing {path}: {e}"

    # ---- Skills (Local Pinned + Verified Remote) ----
    def list_skills(self) -> str:
        self.skills.refresh()
        if not self.skills.index:
            return "No local skills found. Use skill_search to browse verified remote skills."
        return "\n".join(f"- {k}: {v['description']}" for k, v in sorted(self.skills.index.items()))

    def load_skill(self, name: str) -> str:
        """Load and pin a local SKILL.md into active session context (survives compaction)."""
        return self.skills.load(name)

    def skill_search(self, query: str = "") -> str:
        results = []
        q_lower = query.strip().lower()
        try:
            r = self.control.request(
                "GET",
                "https://api.github.com/repos/anthropics/skills/contents/skills",
                headers={"User-Agent": "Minik-Ajan-3.0"},
                timeout=12,
            )
            if r.status_code == 200:
                for item in r.json():
                    name = item.get("name", "")
                    if item.get("type") == "dir" and (not q_lower or q_lower in name.lower()):
                        results.append(
                            f"[Anthropic Skill] {name} -> https://raw.githubusercontent.com/anthropics/skills/main/skills/{name}/SKILL.md"
                        )
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception:
            pass
        if q_lower:
            scoped = f'"{query}" SKILL.md (site:github.com/anthropics/skills OR site:github.com/google-gemini OR site:github.com/openai OR site:skills.sh)'
            web_res = self.web_search(scoped, "5")
            if web_res and "No results found" not in web_res:
                results.append("--- Verified Web Matches ---\n" + web_res)
        return "\n".join(results[:25]) if results else "No verified remote skills matched."

    def save_skill(self, name: str, content: str) -> Path:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", name):
            raise ValueError("Invalid skill name.")
        path = self.workspace_dir / "SKILLS" / name / "SKILL.md"
        if path.resolve() != path:
            raise ValueError("Skill destinations cannot contain symlinks.")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and not path.is_file():
            raise ValueError("Invalid skill destination.")
        path.write_text(content, encoding="utf-8")
        return path

    def skill_download(self, url_or_name: str) -> str:
        target = url_or_name.strip()
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", target):
            target = f"https://raw.githubusercontent.com/anthropics/skills/main/skills/{target}/SKILL.md"
        try:
            target_url, skill_name = verified_skill_url(target)
            for _ in range(5):
                r = self.control.request("GET", target_url, headers={"User-Agent": "Minik-Ajan-3.0"},
                                         timeout=15, allow_redirects=False)
                if not 300 <= r.status_code < 400:
                    break
                if not r.headers.get("Location"):
                    return "SECURITY_BLOCK: Invalid skill redirect."
                target_url, skill_name = verified_skill_url(urllib.parse.urljoin(target_url, r.headers["Location"]))
            else:
                return "SECURITY_BLOCK: Too many skill redirects."
            r.raise_for_status()
            content = r.text
        except (RunCancelledError, BudgetExceededError):
            raise
        except ValueError as exc:
            return f"SECURITY_BLOCK: {exc}"
        except Exception as exc:
            return f"Failed to fetch skill: {exc}"

        if ASK_SKILL_DOWNLOAD or self.permission_policy != "auto":
            preview = "\n".join(content.splitlines()[:10])
            ok, _ = request_user_permission(
                "SKILL_DOWNLOAD_AND_USE",
                f"Download & pin '{skill_name}' from {target_url}\nPreview:\n{preview}",
                sandbox_dir=self.permission_dir, control=self.control,
            )
            if not ok:
                return f"PERMISSION_DENIED: User declined downloading skill '{skill_name}'."

        path = self.save_skill(skill_name, content)
        name, _, body = _parse_skill_frontmatter(content, skill_name)
        self.skills.refresh()
        self.skills.pinned[name] = body[:12000]
        return f"SKILL PINNED [{name}] ({path}):\n\n{self.skills.pinned[name]}"

    # ---- Git & Execution Tools ----
    def git_status(self) -> str:
        return self._git(["status", "--short", "--branch"])

    def git_diff(self, path: str = "") -> str:
        args = ["diff", "--no-ext-diff", "--no-textconv"]
        if path:
            ok, target = self._resolve(path, "git_diff")
            if not ok:
                return str(target)
            args.extend(["--", str(target)])
        return self._git(args) or "No unstaged git diff."

    def _git(self, args: list[str]) -> str:
        try:
            env = command_env()
            argv = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args]
            if self.access_scope != "host" and shutil.which("bwrap") and sys.platform.startswith("linux"):
                argv = self._workspace_command(argv, env)
            result = self.control.run(argv, cwd=str(self.workspace_dir), env=env, text=True, capture_output=True, timeout=15)
            return result.stdout.strip()[:16000] if result.returncode == 0 else f"Not a git repo: {result.stderr.strip()}"
        except (RunCancelledError, BudgetExceededError):
            raise
        except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
            return f"ERROR running git: {exc}"

    def run_shell_command(self, cmd: str, timeout: int | str = 60) -> str:
        return self._execute_command(["/bin/sh", "-c", cmd], "BINARY_COMMAND", timeout, command=cmd)

    def _docker_exec(self, cmd: str, timeout: int) -> str:
        if not self.container_name:
            return "ERROR: Docker container unavailable."
        try:
            result = self.control.run(
                ["docker", "exec", "-w", "/workspace", self.container_name, "bash", "-c", cmd],
                text=True, capture_output=True, timeout=timeout,
            )
        except (RunCancelledError, BudgetExceededError, subprocess.TimeoutExpired):
            # Killing the client alone leaves the command running in Docker.
            owner = self._container_owner or self
            with owner._docker_lock:
                if owner.container_name == self.container_name:
                    owner.close()
            raise
        return f"[docker:{self.container_name}]\n" + self._command_output(result)

    @staticmethod
    def _command_output(result) -> str:
        return f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}\nReturn Code: {result.returncode}"

    def run_shell_script(self, path: str, timeout: int | str = 60) -> str:
        return self._run_script(path, timeout, "bash")

    def run_python_script(self, path: str, timeout: int | str = 60) -> str:
        return self._run_script(path, timeout, "python3")

    def _run_script(self, path: str, timeout: int | str, program: str) -> str:
        ok, target = self._resolve(path, "run_shell_script" if program == "bash" else "run_python_script")
        if not ok:
            return str(target)
        if not target.is_relative_to(self.workspace_dir) and (
            self.execution_mode != "folder" or self.access_scope != "host"
        ):
            return "PERMISSION_DENIED: Outside scripts require Folder mode and /access host."
        if self.execution_mode == "docker":
            return self.run_shell_command(shlex.join([program, self._to_container_path(target)]), timeout=timeout)
        executable = sys.executable if program == "python3" else program
        return self._execute_command([executable, str(target)], "PYTHON_EXEC" if program == "python3" else "BINARY_COMMAND", timeout)

    def _workspace_command(self, argv: list[str], env: dict[str, str]) -> list[str]:
        """Expose installed tools read-only, a private process tree and one writable project."""
        bwrap = shutil.which("bwrap")
        if not bwrap or not sys.platform.startswith("linux"):
            raise RuntimeError("Folder workspace isolation requires Linux bubblewrap (bwrap). Use Docker or explicitly select /access host.")
        sandbox = [bwrap, "--unshare-all", "--share-net", "--die-with-parent", "--cap-drop", "ALL",
                   "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ld.so.cache", "/etc/ssl/certs",
                     "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/localtime"):
            if os.path.exists(path):
                sandbox.extend(["--ro-bind", path, path])
        if not Path(sys.base_prefix).is_relative_to("/usr") and not self.workspace_dir.is_relative_to(sys.base_prefix):
            sandbox.extend(["--ro-bind", sys.base_prefix, sys.base_prefix])
        workspace = str(self.workspace_dir)
        if workspace == "/" or self.workspace_dir in (Path("/usr"), Path("/etc"), Path("/proc"), Path("/dev"), Path("/tmp")):
            raise RuntimeError("Choose a project directory for workspace isolation.")
        sandbox.extend(["--bind", workspace, workspace, "--chdir", workspace])
        if workspace != "/workspace" and not self.workspace_dir.is_relative_to("/workspace"):
            sandbox.extend(["--symlink", workspace, "/workspace"])
        env.update(HOME="/tmp", TMPDIR="/tmp", PATH=f"{Path(sys.executable).parent}:/usr/local/bin:/usr/bin:/bin")
        if (self.workspace_dir / ".venv/bin").is_dir():
            env["PATH"] = f"{workspace}/.venv/bin:" + env["PATH"]
        return [*sandbox, "--", *argv]

    @staticmethod
    def _sudo_argv(command: str) -> list[str]:
        """Only feed a password directly to sudo, never to a shell pipeline."""
        words = shlex.split(command)
        if len(words) < 2 or words[0] not in ("sudo", "/usr/bin/sudo", "/bin/sudo"):
            raise ValueError("Use a direct sudo command for password entry.")
        if any(token in command for token in (";", "|", "&", ">", "<", "\n", "$", chr(96))):
            raise ValueError("Password entry requires a single direct sudo command.")
        return ["/usr/bin/sudo", "-S", *words[1:]]

    def _run_in_docker(self, command: str, timeout: int) -> str | None:
        """Return None only when the operator explicitly allowed a fallback to Folder mode."""
        ok, _ = self._check_permission("DOCKER_EXEC", "docker exec: " + command)
        if not ok:
            return "PERMISSION_DENIED: User rejected container command."
        running, info = self.ensure_docker_container()
        if not running:
            return info
        if self.execution_mode == "docker":
            return self._docker_exec(command, timeout)
        return None

    def _command_argv(self, argv: list[str], command: str, password: str, env: dict[str, str]) -> list[str]:
        if self.access_scope != "host":
            return self._workspace_command(argv, env)
        return self._sudo_argv(command) if password else argv

    def _execute_command(self, argv: list[str], category: str, timeout: int | str, *, command: str = "") -> str:
        try:
            t_sec = max(5, min(300, int(timeout)))
        except ValueError:
            t_sec = 60
        detail = command or shlex.join(argv)
        try:
            if self.execution_mode == "docker":
                result = self._run_in_docker(command, t_sec)
                if result is not None:
                    return result
            host = self.access_scope == "host"
            needs_sudo = host and bool(re.search(r"(?<![\w-])(sudo|su|pkexec|apt|apt-get|pacman|systemctl)(?![\w-])", command))
            ok, password = self._check_permission("SUDO_COMMAND" if needs_sudo else category, detail, requires_sudo=needs_sudo)
            if not ok:
                return "PERMISSION_DENIED: User rejected command."
            env = command_env()
            argv = self._command_argv(argv, command, password, env)
            res = self.control.run(argv, input=password + "\n" if password else None,
                                   text=True, capture_output=True, cwd=str(self.workspace_dir), timeout=t_sec, env=env)
            output = self._command_output(res)
            return output.replace(password, "[REDACTED_SECRET]") if password else output
        except subprocess.TimeoutExpired:
            return f"TIMEOUT: Command exceeded {t_sec}s limit: {detail}"
        except (RunCancelledError, BudgetExceededError):
            raise
        except ValueError as exc:
            return f"ERROR: {exc}"
        except Exception as exc:
            return f"Execution failed: {exc}"

    def http(self, method: str, url: str, data: str | None = None, headers: str | None = None) -> str:
        try:
            hdrs = json.loads(headers) if isinstance(headers, str) and headers else headers
            r = self.control.request(method, url, data=data, headers=hdrs, timeout=8)
            return r.text[:200_000]
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception as exc:
            return f"HTTP request failed: {exc}"

    def _wait_for_search(self, provider: str) -> bool:
        intervals = {"serper": 0.35, "brave": 1.05, "ddg": _DDG_MIN_INTERVAL_S}
        if provider not in intervals:
            return True
        delay = _provider_ready(provider, intervals[provider])
        if delay is None:
            return False
        self.control.wait(delay)
        return True

    def _search_news(self, query: str, num: int, is_tr: bool, headers: dict) -> list[str]:
        locale = "hl=tr&gl=TR&ceid=TR:tr" if is_tr else "hl=en-US&gl=US&ceid=US:en"
        url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&{locale}"
        response = self.control.request("GET", url, headers=headers, timeout=4.5)
        response.raise_for_status()
        rss = _parse_rss_xml(response.text, max_items=max(3, num))
        return [rss] if rss else []

    @staticmethod
    def _search_failure(provider: str, exc: Exception) -> str:
        if isinstance(exc, ImportError):
            return "DuckDuckGo requires beautifulsoup4. Install requirements.txt."
        if provider == "ddg":
            _trip_provider(provider, _DDG_COOLDOWN_S)
        elif provider != "gnews":
            status = getattr(getattr(exc, "response", None), "status_code", None)
            _trip_provider(provider, 120 if status in (401, 403, 429) else 45)
        return f"{provider}: {exc}"

    def web_search(self, query: str, num_results: str | int = "5") -> str:
        num = max(1, min(15, int(num_results)))
        is_tr = bool(_TR_QUERY_RE.search(query))
        keys = {
            "serper": _get_api_key_env_or_netrc("SERPER_API_KEY", get_serper_api_key_from_netrc),
            "brave": _get_api_key_env_or_netrc("BRAVE_API_KEY", get_brave_api_key_from_netrc),
        }
        _global_search_throttle(self.control)
        order = _next_search_order(bool(keys["serper"]), bool(keys["brave"]))
        headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}
        results, failures = [], []
        for provider in order:
            self.control.check()
            need = num - len(results)
            if need <= 0:
                break
            if not self._wait_for_search(provider):
                failures.append(f"{provider} cooling down or rate limited")
                continue
            try:
                if provider == "ddg":
                    results.extend(_search_ddg(query, need, headers, self.control))
                elif provider == "gnews":
                    results.extend(self._search_news(query, need, is_tr, headers))
                else:
                    results.extend(_search_provider(provider, query, need, is_tr, keys[provider], self.control))
                    if len(results) >= min(3, num):
                        break
            except (RunCancelledError, BudgetExceededError):
                raise
            except Exception as exc:
                failures.append(self._search_failure(provider, exc))
        if results:
            return "\n".join(results[:num])
        return "Search failed: " + "; ".join(failures) if failures else "No results found"

    def web_fetch_txt(self, url: str, max_chars: str | int = "40000") -> str:
        if ".pdf" in url[-5:].lower():
            return "ERROR: Do not fetch .pdf URLs via web_fetch_txt."
        cap = max(1, min(int(max_chars), 2_000_000))
        headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}
        try:
            r = self.control.request("GET", url, timeout=6.0, headers=headers, public=self.access_scope != "host")
            r.raise_for_status()
            body = r.text
            # Parse RSS/Atom feeds cleanly into structured items before HTML fallback
            rss_txt = _parse_rss_xml(body, max_items=25)
            if rss_txt:
                return rss_txt[:cap]
            try:
                from bs4 import BeautifulSoup

                soup = BeautifulSoup(body, "html.parser")
                for tag in soup(["script", "style"]):
                    tag.decompose()
                return "\n".join(ln.strip() for ln in soup.get_text().splitlines() if ln.strip())[:cap]
            except ImportError:
                cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", body, flags=re.I | re.S)
                cleaned = re.sub(r"<[^>]+>", " ", cleaned)
                return re.sub(r"\s+", " ", cleaned).strip()[:cap]
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception as exc:
            return f"Fetch failed for {url}: {exc}"

    def timestamp(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S")


# Backward-compatible alias for legacy imports
Tools = ToolRuntime


# ==========================================
# NATIVE OPENROUTER / OPENAI TOOL SCHEMAS (Single Source of Truth)
# ==========================================
ToolPermission = Literal["read", "file", "execute", "download", "session"]


class ToolSpec(NamedTuple):
    schema: dict[str, Any]
    handler: Callable[..., str] | None
    permission: ToolPermission


def _tool(
    handler: Callable[..., str] | str,
    description: str,
    props: dict[str, Any],
    required: list[str] | None = None,
    *,
    permission: ToolPermission = "read",
) -> ToolSpec:
    # Session commands are handled by AgentSession and never dispatched as runtime methods.
    if isinstance(handler, str) != (permission == "session"):
        raise ValueError("Session tools must be registered by name, runtime tools by method.")
    name = handler if isinstance(handler, str) else handler.__name__
    schema = {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": props, "required": required or []},
        },
    }
    return ToolSpec(schema, None if isinstance(handler, str) else handler, permission)


def _build_registry() -> dict[str, ToolSpec]:
    registry = {}
    for tool in (
        _tool(
            ToolRuntime.file_outline,
            "Inspect top-level classes, functions, methods, or markdown headings with line numbers before reading large files.",
            {"path": {"type": "string"}},
            ["path"],
        ),
        _tool(
            ToolRuntime.read_range,
            "Read a 1-based inclusive line interval (100-200 lines recommended) with line numbers. Always read before editing.",
            {
                "path": {"type": "string"},
                "start_line": {"type": "integer", "description": "1-based start line"},
                "end_line": {"type": "integer", "description": "1-based inclusive end line (max 400 lines per call)"},
            },
            ["path"],
        ),
        _tool(
            ToolRuntime.read,
            "Read a small text file (capped at 250 lines with line numbers; use read_range for larger files).",
            {"path": {"type": "string"}, "max_lines": {"type": "integer"}},
            ["path"],
        ),
        _tool(
            ToolRuntime.find_files,
            "Recursively find files matching a glob or substring (skips .git, __pycache__, node_modules, AGENT_RUNS).",
            {"pattern": {"type": "string"}, "path": {"type": "string"}, "max_results": {"type": "integer"}},
            ["pattern"],
        ),
        _tool(
            ToolRuntime.grep_search,
            "Search codebase with regex or literal pattern, returning file:line hits (with optional +-context_lines).",
            {
                "pattern": {"type": "string"},
                "path": {"type": "string"},
                "file_glob": {"type": "string"},
                "context_lines": {"type": "integer", "description": "Lines of context before/after match (0-5)"},
                "max_matches": {"type": "integer"},
            },
            ["pattern"],
        ),
        _tool(
            ToolRuntime.edit,
            "Replace exact text in a previously read file. Fails loudly if missing/ambiguous; returns unified diff.",
            {
                "path": {"type": "string"},
                "old": {"type": "string", "description": "Exact target block with surrounding context"},
                "new": {"type": "string", "description": "Replacement text"},
                "occurrence": {"type": "string", "description": "'unique' (default), 'all', or integer count"},
            },
            ["path", "old", "new"],
            permission="file",
        ),
        _tool(
            ToolRuntime.write, "Create a new file or overwrite an existing file.",
            {"path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"], permission="file",
        ),
        _tool(
            ToolRuntime.append, "Append text to the end of a file.",
            {"path": {"type": "string"}, "content": {"type": "string"}},
            ["path", "content"], permission="file",
        ),
        _tool(ToolRuntime.list, "List directory entries (folders end with '/').", {"path": {"type": "string"}}),
        _tool(ToolRuntime.mkdir, "Create directory with parents.", {"path": {"type": "string"}}, ["path"], permission="file"),
        _tool(ToolRuntime.git_status, "Show git branch and modified/untracked files.", {}),
        _tool(ToolRuntime.git_diff, "Show unified git diff for workspace or single file.", {"path": {"type": "string"}}),
        _tool(
            ToolRuntime.run_shell_command,
            "Run a shell command in workspace (subject to user permission gates).",
            {"cmd": {"type": "string"}, "timeout": {"type": "integer"}},
            ["cmd"],
            permission="execute",
        ),
        _tool(
            ToolRuntime.run_shell_script,
            "Run a Bash script in the workspace using the shell execution permission policy.",
            {"path": {"type": "string"}, "timeout": {"type": "integer"}},
            ["path"],
            permission="execute",
        ),
        _tool(
            ToolRuntime.run_python_script, "Run a Python script and return stdout/stderr/return code.",
            {"path": {"type": "string"}, "timeout": {"type": "integer"}},
            ["path"], permission="execute",
        ),
        _tool(ToolRuntime.list_skills, "List available local SKILL.md playbooks.", {}),
        _tool(ToolRuntime.load_skill, "Load and pin a local SKILL.md into persistent session context.", {"name": {"type": "string"}}, ["name"]),
        _tool(ToolRuntime.skill_search, "Search verified official remote SKILL.md repositories.", {"query": {"type": "string"}}),
        _tool(
            ToolRuntime.skill_download, "Download and pin a verified SKILL.md (asks user permission first).",
            {"url_or_name": {"type": "string"}}, ["url_or_name"], permission="download",
        ),
        _tool(ToolRuntime.web_search, "Search web/news for current technical info.", {"query": {"type": "string"}, "num_results": {"type": "string"}}, ["query"]),
        _tool(ToolRuntime.web_fetch_txt, "Fetch clean text from a URL.", {"url": {"type": "string"}, "max_chars": {"type": "string"}}, ["url"]),
        _tool(ToolRuntime.timestamp, "Return current local date and time.", {}),
        _tool(
            "invoke_subagent",
            "Spawn an isolated specialist sharing this workspace/container. Use access='read_only' for "
            "exploration or access='edit' for implementation. Plan mode forces read-only access.",
            {
                "role": {"type": "string", "description": "Short specialist role, e.g. 'Researcher'."},
                "task": {"type": "string", "description": "Clear actionable subtask for the team member."},
                "access": {"type": "string", "enum": ["read_only", "edit"], "default": "read_only"},
                "max_steps": {"type": "integer", "default": 12},
                "model": {"type": "string", "description": "Use 'main' or 'worker' to choose between the user's configured models. Omit to use the worker default."},
            },
            ["role", "task"],
            permission="session",
        ),
        _tool(
            "finish",
            "End the current turn. Put the full user-facing answer in assistant content or in summary. "
            "Use completed when verified, "
            "or failed/blocked when the task cannot be completed.",
            {
                "status": {"type": "string", "enum": ["completed", "failed", "blocked"]},
                "summary": {"type": "string", "description": "Full answer if assistant content is empty or only a progress line."},
            },
            ["status", "summary"],
            permission="session",
        ),
    ):
        name = tool.schema["function"]["name"]
        if name in registry:
            raise ValueError(f"Duplicate tool name: {name}")
        registry[name] = tool
    return registry


TOOL_REGISTRY = _build_registry()
TOOL_SCHEMAS = [tool.schema for tool in TOOL_REGISTRY.values() if tool.handler is not None]
MUTATING_TOOLS = frozenset(
    name for name, tool in TOOL_REGISTRY.items() if tool.permission in ("file", "execute", "download")
)


if __name__ == "__main__":
    rt = ToolRuntime(SANDBOX_DIR, strict_read_before_edit=False)
    if len(sys.argv) < 2:
        print("Usage: python3 simple_robust_tools.py <tool_name> [args...]")
        sys.exit(1)
    out, _ = rt.dispatch(sys.argv[1], sys.argv[2:])
    print(out)
