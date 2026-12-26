import ast
import difflib
import fnmatch
import hashlib
import html as _html
import json
import netrc
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

try:
    import yaml
except ImportError:
    yaml = None


# ==========================================
# ENV & ~/.netrc CREDENTIAL RESOLUTION (v3.0)
# ==========================================
_DDG_LOCK = threading.Lock()
_DDG_NEXT_ALLOWED: float = 0.0
_DDG_COOLDOWN_UNTIL: float = 0.0
_DDG_MIN_INTERVAL_S: float = max(0.5, float(os.getenv("MINIK_DDG_MIN_INTERVAL_S", "2.0")))
_DDG_COOLDOWN_S: float = max(10.0, float(os.getenv("MINIK_DDG_COOLDOWN_S", "60.0")))
_TR_QUERY_RE = re.compile(r"[çğıöşüÇĞİÖŞÜ]|\b(türkiye|turkey|turkish|tcmb|bist|ankara|istanbul|izmir|erdoğan|ekonomi|enflasyon|deprem|son dakika)\b", flags=re.I)


def _strip_html_tags(raw: str) -> str:
    txt = _html.unescape(raw or "")
    txt = re.sub(r"<[^>]+>", " ", txt)
    return re.sub(r"\s+", " ", txt).strip()


def _parse_rss_xml(xml_text: str, max_items: int = 20) -> str | None:
    """Parse RSS 2.0 or Atom XML feeds cleanly without BeautifulSoup XML warnings or HTML tag noise."""
    s = (xml_text or "").lstrip()
    if not (s.startswith("<?xml") or s.startswith("<rss") or s.startswith("<feed")):
        return None
    try:
        root = ET.fromstring(s)
    except Exception:
        return None
    lines: list[str] = []
    # RSS 2.0 <channel>/<item>
    items = root.findall(".//item")
    if items:
        chan_title = _strip_html_tags(root.findtext("./channel/title") or "")
        if chan_title:
            lines.append(f"Feed: {chan_title}")
        for it in items[:max_items]:
            title = _strip_html_tags(it.findtext("title") or "")
            pub = _strip_html_tags(it.findtext("pubDate") or "")
            src = _strip_html_tags(it.findtext("source") or "")
            desc = _strip_html_tags(it.findtext("description") or "")[:360]
            link = (it.findtext("link") or "").strip()
            block = [f"Title: {title}"]
            if src:
                block.append(f"Source: {src}")
            if pub:
                block.append(f"Published: {pub}")
            if desc and desc.lower() != title.lower():
                block.append(f"Summary: {desc}")
            if link:
                block.append(f"URL: {link}")
            lines.append("\n".join(block) + "\n---")
        return "\n".join(lines) if lines else None
    # Atom <entry>
    entries = root.findall(".//{http://www.w3.org/2005/Atom}entry") or root.findall(".//entry")
    if entries:
        for ent in entries[:max_items]:
            title = _strip_html_tags(ent.findtext("{http://www.w3.org/2005/Atom}title") or ent.findtext("title") or "")
            pub = _strip_html_tags(ent.findtext("{http://www.w3.org/2005/Atom}updated") or ent.findtext("updated") or "")
            summ = _strip_html_tags(ent.findtext("{http://www.w3.org/2005/Atom}summary") or ent.findtext("summary") or "")[:360]
            link_el = ent.find("{http://www.w3.org/2005/Atom}link") or ent.find("link")
            link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
            block = [f"Title: {title}"]
            if pub:
                block.append(f"Published: {pub}")
            if summ:
                block.append(f"Summary: {summ}")
            if link:
                block.append(f"URL: {link}")
            lines.append("\n".join(block) + "\n---")
        return "\n".join(lines) if lines else None
    return None


_SEARCH_ROT_LOCK = threading.Lock()
_SEARCH_ROT_IDX: int = 0
_SEARCH_GLOBAL_NEXT: float = 0.0
_SEARCH_GLOBAL_INTERVAL_S: float = max(0.1, float(os.getenv("MINIK_SEARCH_GLOBAL_INTERVAL_S", "0.5")))
_PROVIDER_COOLDOWN: dict[str, float] = {}
_PROVIDER_NEXT_ALLOWED: dict[str, float] = {}
_SEARCH_NEWS_RE = re.compile(r"\b(news|today|latest|202\d|december|aralık|son dakika|bugün|gündem|headlines)\b", flags=re.I)


def _global_search_throttle() -> None:
    """Global cross-provider rate limiter across all parallel threads/workers."""
    global _SEARCH_GLOBAL_NEXT
    wait_s = 0.0
    with _SEARCH_ROT_LOCK:
        now = time.monotonic()
        wait_s = max(0.0, _SEARCH_GLOBAL_NEXT - now)
        _SEARCH_GLOBAL_NEXT = max(now, _SEARCH_GLOBAL_NEXT) + _SEARCH_GLOBAL_INTERVAL_S
    if wait_s > 0:
        time.sleep(min(wait_s, 3.0))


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


def _search_serper(query: str, num: int, is_tr: bool, api_key: str) -> list[str]:
    wait_s = _provider_ready("serper", 0.35)
    if wait_s is None:
        return []
    if wait_s > 0:
        time.sleep(wait_s)
    is_news = bool(_SEARCH_NEWS_RE.search(query))
    endpoint = "https://google.serper.dev/news" if is_news else "https://google.serper.dev/search"
    payload: dict[str, Any] = {"q": query, "num": num}
    if is_tr:
        payload["gl"] = "tr"
        payload["hl"] = "tr"
    try:
        r = requests.post(
            endpoint,
            headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
            json=payload,
            timeout=5.0,
        )
        if r.status_code != 200:
            _trip_provider("serper", 120.0 if r.status_code in (401, 403, 429) else 45.0)
            return []
        data = r.json()
        items = data.get("news") or data.get("organic") or []
        out: list[str] = []
        for it in items[:num]:
            title = _strip_html_tags(str(it.get("title") or ""))
            src = _strip_html_tags(str(it.get("source") or ""))
            dt = _strip_html_tags(str(it.get("date") or ""))
            snip = _strip_html_tags(str(it.get("snippet") or ""))[:320]
            link = str(it.get("link") or "").strip()
            lines = [f"Title: {title}"]
            if src:
                lines.append(f"Source: {src}")
            if dt:
                lines.append(f"Published: {dt}")
            if snip:
                lines.append(f"Snippet: {snip}")
            if link:
                lines.append(f"URL: {link}")
            out.append("\n".join(lines) + "\n---")
        return out
    except Exception:
        _trip_provider("serper", 45.0)
        return []


def _search_brave(query: str, num: int, is_tr: bool, api_key: str) -> list[str]:
    wait_s = _provider_ready("brave", 1.05)  # Respect Brave free-tier 1 req/sec globally across parallel workers
    if wait_s is None:
        return []
    if wait_s > 0:
        time.sleep(wait_s)
    is_news = bool(_SEARCH_NEWS_RE.search(query))
    endpoint = "https://api.search.brave.com/res/v1/news/search" if is_news else "https://api.search.brave.com/res/v1/web/search"
    params: dict[str, Any] = {"q": query, "count": min(num, 10)}
    if is_tr:
        params["country"] = "TR"
        params["search_lang"] = "tr"
    try:
        r = requests.get(
            endpoint,
            headers={"Accept": "application/json", "X-Subscription-Token": api_key},
            params=params,
            timeout=5.0,
        )
        if r.status_code != 200:
            _trip_provider("brave", 120.0 if r.status_code in (401, 403, 429) else 45.0)
            return []
        data = r.json()
        items = (data.get("results") if is_news else ((data.get("web") or {}).get("results"))) or []
        out: list[str] = []
        for it in items[:num]:
            title = _strip_html_tags(str(it.get("title") or ""))
            src = _strip_html_tags(str((it.get("meta_url") or {}).get("hostname") or it.get("source") or ""))
            dt = _strip_html_tags(str(it.get("age") or it.get("page_age") or ""))
            snip = _strip_html_tags(str(it.get("description") or ""))[:320]
            link = str(it.get("url") or "").strip()
            lines = [f"Title: {title}"]
            if src:
                lines.append(f"Source: {src}")
            if dt:
                lines.append(f"Published: {dt}")
            if snip:
                lines.append(f"Snippet: {snip}")
            if link:
                lines.append(f"URL: {link}")
            out.append("\n".join(lines) + "\n---")
        return out
    except Exception:
        _trip_provider("brave", 45.0)
        return []


def _get_api_key_env_or_netrc(env_name: str, netrc_fn) -> str:
    val = os.getenv(env_name, "").strip()
    if val:
        return val
    return netrc_fn()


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


def get_api_key_from_netrc(hosts: tuple[str, ...]) -> str:
    """Resolve an API key from ~/.netrc for any matching host (with resilient fallback if another entry has non-RFC tokens)."""
    netrc_path = Path.home() / ".netrc"
    if not netrc_path.exists():
        return ""
    try:
        parsed = netrc.netrc(str(netrc_path))
        for host in hosts:
            auth = parsed.authenticators(host)
            if auth and auth[2]:
                return auth[2].strip()
    except Exception:
        pass
    # Resilient line/block parser: survives non-standard tokens in unrelated ~/.netrc entries.
    try:
        want = {h.lower() for h in hosts}
        cur_host = ""
        for raw_ln in netrc_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            ln = raw_ln.strip()
            if not ln or ln.startswith("#"):
                continue
            toks = ln.split()
            i = 0
            while i < len(toks):
                t = toks[i].lower()
                if t == "machine" and i + 1 < len(toks):
                    cur_host = toks[i + 1].lower()
                    i += 2
                elif t == "default":
                    cur_host = "default"
                    i += 1
                elif t == "password" and i + 1 < len(toks):
                    if cur_host in want:
                        return toks[i + 1].strip().strip('"').strip("'")
                    i += 2
                else:
                    i += 1
    except Exception:
        return ""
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


def resolve_llm_provider(provider_override: str = "", model_override: str = "") -> dict[str, str]:
    """Select active OpenAI-compatible provider (DeepSeek, DeepInfra, or OpenRouter) without exposing secrets."""
    prov = (provider_override or os.getenv("LLM_PROVIDER", "")).strip().lower()
    model = (model_override or os.getenv("MODEL_NAME", "")).strip()
    ds_key = os.getenv("DEEPSEEK_API_KEY", "").strip() or get_deepseek_api_key_from_netrc()
    di_key = os.getenv("DEEPINFRA_API_KEY", "").strip() or get_deepinfra_api_key_from_netrc()
    or_key = os.getenv("OPENROUTER_API_KEY", "").strip() or get_openrouter_api_key_from_netrc()

    if not prov:
        if ds_key and (model in ("", "deepseek-flash", "deepseek-chat", "deepseek-reasoner", "deepseek-v4-pro") or not di_key):
            prov = "deepseek"
        elif di_key and (not or_key or model.startswith("deepseek-ai/")):
            prov = "deepinfra"
        elif or_key:
            prov = "openrouter"
        else:
            prov = "deepinfra"

    if prov == "deepseek":
        base = os.getenv("DEEPSEEK_URL", "https://api.deepseek.com/v1").rstrip("/")
        return {
            "provider": "deepseek",
            "url": f"{base}/chat/completions" if not base.endswith("/chat/completions") else base,
            "api_key": ds_key,
            "model": model or "deepseek-flash",
        }
    if prov == "deepinfra":
        base = os.getenv("DEEPINFRA_URL", "https://api.deepinfra.com/v1/openai").rstrip("/")
        return {
            "provider": "deepinfra",
            "url": f"{base}/chat/completions" if not base.endswith("/chat/completions") else base,
            "api_key": di_key,
            "model": model or "deepseek-ai/DeepSeek-V4.1-Flash",
        }
    base = os.getenv("OPENROUTER_URL", "https://openrouter.ai/api/v1").rstrip("/")
    return {
        "provider": "openrouter",
        "url": f"{base}/chat/completions" if not base.endswith("/chat/completions") else base,
        "api_key": or_key,
        "model": model or "@preset/deepseek-flash-fast",
    }


# Outbound secret redaction: scrubs provider tokens before tool output ever enters an LLM prompt.
SECRET_PATTERNS = [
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
    for pat in SECRET_PATTERNS:
        scrubbed, n = pat.subn("[REDACTED_SECRET]", scrubbed)
        hits += n
    return scrubbed, hits


def load_dotenv_simple():
    """Lightweight .env loader (no python-dotenv required) with ~/.netrc fallback."""
    for candidate in [
        Path.cwd() / "config.env",
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / "config.env",
        Path(__file__).resolve().parent / ".env",
        Path(__file__).resolve().parent.parent / "config.env",
        Path(__file__).resolve().parent.parent / ".env",
    ]:
        if candidate.exists():
            for line in candidate.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            break

    if not os.getenv("DEEPINFRA_API_KEY", "").strip():
        di_key = get_deepinfra_api_key_from_netrc()
        if di_key:
            os.environ["DEEPINFRA_API_KEY"] = di_key
    if not os.getenv("OPENROUTER_API_KEY", "").strip():
        or_key = get_openrouter_api_key_from_netrc()
        if or_key:
            os.environ["OPENROUTER_API_KEY"] = or_key
    if not os.getenv("BRAVE_API_KEY", "").strip():
        br_key = get_brave_api_key_from_netrc()
        if br_key:
            os.environ["BRAVE_API_KEY"] = br_key
    if not os.getenv("SERPER_API_KEY", "").strip():
        sp_key = get_serper_api_key_from_netrc()
        if sp_key:
            os.environ["SERPER_API_KEY"] = sp_key


load_dotenv_simple()


# ==========================================
# SANDBOX & PERMISSION GATES
# ==========================================
SANDBOX_DIR = Path(os.getenv("AGENT_WORK_DIR", os.getcwd())).resolve()
ASK_OUTSIDE_DIR = os.getenv("ASK_OUTSIDE_DIR", "1") == "1"
ASK_BINARY_EXEC = os.getenv("ASK_BINARY_EXEC", "1") == "1"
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


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def request_user_permission(
    category: str,
    detail: str,
    requires_sudo: bool = False,
    sandbox_dir: Path | None = None,
) -> tuple[bool, str]:
    """Prompt user via /dev/tty or PERMISSION_REQUEST.json (Orchestrator / Web UI)."""
    if os.getenv("PERMISSION_MODE", "interactive") == "auto_approve":
        return True, ""

    work_root = (sandbox_dir or SANDBOX_DIR).resolve()
    req_file = work_root / "PERMISSION_REQUEST.json"
    resp_file = work_root / "PERMISSION_RESPONSE.json"
    badge = (
        "🛑 [SUDO PERMISSION REQUIRED / SUDO İZNİ GEREKLİ]"
        if requires_sudo
        else f"⚠️  [PERMISSION REQUEST / İZİN İSTEĞİ: {category}]"
    )
    prompt_msg = f"\n{'='*65}\n{badge}\nWorkspace   : {work_root}\nAction      : {detail}\n{'='*65}"

    req_payload = {
        "id": uuid.uuid4().hex[:8],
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

    try:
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
                return approved, data.get("sudo_password", "")
            except Exception:
                pass
        time.sleep(0.5)

    if req_file.exists():
        req_file.unlink()
    return False, ""


def resolve_sandbox_path(
    raw_path: str,
    action_name: str = "file_access",
    sandbox_dir: Path | None = None,
) -> tuple[bool, Path | str]:
    """Resolve path relative to workspace root; ask user permission if escaping root."""
    work_root = (sandbox_dir or SANDBOX_DIR).resolve()
    p = Path(raw_path)
    resolved = (p if p.is_absolute() else (work_root / p)).resolve()
    is_inside = (resolved == work_root) or (work_root in resolved.parents)
    if not is_inside and ASK_OUTSIDE_DIR:
        ok, _ = request_user_permission(
            "OUTSIDE_SANDBOX_DIRECTORY",
            f"Tool '{action_name}' wants to access path outside workspace: {resolved}",
            sandbox_dir=work_root,
        )
        if not ok:
            return False, f"PERMISSION_DENIED: Access outside workspace ({resolved}) was rejected by user."
    return True, resolved


# ==========================================
# GROUNDED SKILL REGISTRY (Antigravity / Codex SKILL.md compatible)
# Why pinned skills over one-off tool outputs:
#   Tool observations get truncated/dropped during compaction; pinned skills stay anchored in system context.
# ==========================================
def _parse_skill_frontmatter(md_text: str, fallback_name: str) -> tuple[str, str, str]:
    """Extract (name, description, body) from YAML frontmatter SKILL.md."""
    name = fallback_name
    desc = ""
    body = md_text
    if md_text.startswith("---"):
        parts = md_text.split("---", 2)
        if len(parts) == 3:
            raw_meta, body = parts[1].strip(), parts[2].strip()
            meta = None
            if yaml is not None:
                try:
                    meta = yaml.safe_load(raw_meta)
                except Exception:
                    meta = None
            if isinstance(meta, dict):
                name = str(meta.get("name") or fallback_name).strip()
                desc = str(meta.get("description") or "").strip()
            else:
                for line in raw_meta.splitlines():
                    if ":" in line:
                        k, v = line.split(":", 1)
                        if k.strip() == "name" and v.strip():
                            name = v.strip().strip('"\'')
                        elif k.strip() == "description" and v.strip():
                            desc = v.strip().strip('"\'')
    if not desc:
        first_line = next((ln.strip("# ").strip() for ln in body.splitlines() if ln.strip()), "Local skill")
        desc = first_line[:160]
    return name, desc, body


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
            if resolved not in self.search_roots:
                self.search_roots.append(resolved)

        # Optional user-configured external skill dirs (e.g., SKILL_DIRS=~/.codex/skills:~/.gemini/skills)
        env_dirs = os.getenv("SKILL_DIRS", "").strip()
        if env_dirs:
            for item in env_dirs.split(os.pathsep):
                if item.strip():
                    p = Path(item.strip()).expanduser().resolve()
                    if p not in self.search_roots:
                        self.search_roots.append(p)

        self.index: dict[str, dict[str, Any]] = {}
        self.pinned: dict[str, str] = {}
        self.refresh()

    def refresh(self) -> None:
        """Scan skill roots for SKILL.md or *_SKILL.md files (first-found wins by priority)."""
        self.index.clear()
        for root in self.search_roots:
            if not root.exists() or not root.is_dir():
                continue
            for md_file in sorted(root.rglob("*.md")):
                if md_file.name != "SKILL.md" and not md_file.name.endswith("_SKILL.md"):
                    continue
                try:
                    text = md_file.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                fallback = md_file.parent.name if md_file.name == "SKILL.md" else md_file.stem.replace("_SKILL", "")
                name, desc, _ = _parse_skill_frontmatter(text, fallback)
                if name not in self.index:
                    self.index[name] = {"name": name, "description": desc, "path": md_file}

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
            text = Path(info["path"]).read_text(encoding="utf-8", errors="replace")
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
MUTATING_TOOLS = frozenset({
    "write", "append", "edit", "mkdir",
    "run_shell_command", "run_shell_script", "run_python_script", "skill_download",
})


def _pick_default_docker_image() -> str:
    env_img = os.getenv("MINIK_DOCKER_IMAGE", "").strip()
    if env_img:
        return env_img
    for candidate in ("minik-ajan:base", "minik-harness-base:latest", "python:3.12-slim"):
        try:
            r = subprocess.run(["docker", "image", "inspect", candidate], capture_output=True, timeout=5)
            if r.returncode == 0:
                return candidate
        except Exception:
            break
    return "python:3.12-slim"


def docker_available() -> bool:
    try:
        r = subprocess.run(["docker", "info"], capture_output=True, timeout=5)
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
        self.docker_image = docker_image or _pick_default_docker_image()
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
        if self.execution_mode != "docker":
            return True, "folder_mode"
        if self.container_name:
            chk = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}}", self.container_name],
                capture_output=True, text=True, timeout=5,
            )
            if chk.returncode == 0 and chk.stdout.strip() == "true":
                return True, self.container_name
        if not docker_available():
            if self.allow_folder_fallback:
                self.execution_mode = "folder"
                self.fallback_notice = "Docker daemon unavailable; fell back to folder-contained mode."
                return True, "folder_fallback"
            return False, (
                "ERROR: Docker mode is default but Docker daemon is unavailable. "
                "Start Docker or switch to folder mode (--mode folder or /folder)."
            )
        cname = self.container_name or f"minik-ajan-{uuid.uuid4().hex[:8]}"
        cmd = [
            "docker", "run", "-d", "--rm",
            "--name", cname,
            "-v", f"{self.workspace_dir}:/workspace",
            "-w", "/workspace",
            "--memory", os.getenv("MINIK_DOCKER_MEM", "2g"),
            "--cpus", os.getenv("MINIK_DOCKER_CPUS", "2"),
            self.docker_image,
            "sleep", "infinity",
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            err = (res.stderr or res.stdout or "docker run failed").strip()
            if self.allow_folder_fallback:
                self.execution_mode = "folder"
                self.fallback_notice = f"Docker start failed ({err[:120]}); fell back to folder mode."
                return True, "folder_fallback"
            return False, f"ERROR: Failed starting Docker container ({self.docker_image}): {err}"
        self.container_name = cname
        self._owns_container = True
        return True, cname

    def close(self) -> None:
        """Stop and remove the workspace Docker container if this runtime owns it."""
        if self.container_name and self._owns_container:
            try:
                subprocess.run(["docker", "rm", "-f", self.container_name], capture_output=True, timeout=15)
            except Exception:
                pass
            self.container_name = None

    def set_execution_mode(self, mode: str) -> str:
        m = mode.strip().lower()
        if m not in ("docker", "folder"):
            return f"ERROR: Unknown mode '{mode}'. Use 'docker' or 'folder'."
        if m == self.execution_mode:
            return f"Already in {m} mode."
        if m == "folder":
            self.close()
            self.execution_mode = "folder"
            return f"Switched to folder-contained mode ({self.workspace_dir})."
        self.execution_mode = "docker"
        ok, info = self.ensure_docker_container()
        if not ok:
            self.execution_mode = "folder"
            return info
        return f"Switched to Docker container mode ({info}, image={self.docker_image}, mount=/workspace)."

    def _to_container_path(self, target: Path) -> str:
        try:
            rel = target.resolve().relative_to(self.workspace_dir)
            return f"/workspace/{rel.as_posix()}" if str(rel) != "." else "/workspace"
        except Exception:
            return "/workspace"

    def _check_permission(self, category: str, details: str, requires_sudo: bool = False) -> tuple[bool, str]:
        """Enforce runtime permission_policy ('auto'|'ask'|'strict'); team members inherit this gate."""
        if self.permission_policy == "auto":
            if requires_sudo and self.execution_mode == "folder" and ASK_SUDO:
                return request_user_permission(category, details, requires_sudo=True, sandbox_dir=self.permission_dir)
            return True, ""
        if self.permission_policy == "ask":
            if category in ("FILE_WRITE", "FILE_EDIT", "FILE_MKDIR") and not requires_sudo:
                return True, ""
            return request_user_permission(category, details, requires_sudo=requires_sudo, sandbox_dir=self.permission_dir)
        # strict: ask on every mutating action & shell execution
        return request_user_permission(category, details, requires_sudo=requires_sudo, sandbox_dir=self.permission_dir)

    def _resolve(self, raw_path: str, action: str) -> tuple[bool, Path | str]:
        # Translate /workspace/... convenience paths seamlessly when in Docker mode
        cleaned = str(raw_path or "").strip()
        if cleaned == "/workspace":
            cleaned = "."
        elif cleaned.startswith("/workspace/"):
            cleaned = cleaned[len("/workspace/"):]
        return resolve_sandbox_path(cleaned, action_name=action, sandbox_dir=self.workspace_dir)

    def _record_read(self, target: Path) -> None:
        try:
            self.read_hashes[str(target)] = _sha256_bytes(target.read_bytes())
        except Exception:
            pass

    def _record_modified(self, target: Path) -> None:
        self._record_read(target)
        rel = str(target.relative_to(self.workspace_dir)) if self.workspace_dir in target.parents else str(target)
        if rel not in self.modified_files:
            self.modified_files.append(rel)

    def dispatch(self, name: str, arguments: dict[str, Any] | list[Any]) -> tuple[str, float]:
        """Dispatch tool call with mechanical /plan gate, permission checks, and secret redaction."""
        t0 = time.perf_counter()
        fn = getattr(self, name, None)
        if fn is None or name.startswith("_") or name in ("dispatch", "close", "ensure_docker_container", "set_execution_mode") or not callable(fn):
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
        if self.permission_policy == "strict" and name in ("write", "append", "edit", "mkdir"):
            ok_p, _ = self._check_permission("FILE_WRITE", f"{name}: {json.dumps(arguments, default=str)[:180]}")
            if not ok_p:
                return f"PERMISSION_DENIED: User rejected {name}.", (time.perf_counter() - t0) * 1000.0

        try:
            if isinstance(arguments, dict):
                out = fn(**arguments)
            elif isinstance(arguments, list):
                out = fn(*arguments)
            else:
                out = fn(arguments)
            out_str = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False, default=str)
        except TypeError as te:
            out_str = f"ERROR: Invalid arguments for '{name}': {te}"
        except Exception as exc:
            out_str = f"ERROR: Tool '{name}' raised {type(exc).__name__}: {exc}"
        out_str, red_hits = redact_secrets(out_str)
        if red_hits:
            self.redactions_count += red_hits
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.tool_stats.append({"tool": name, "elapsed_ms": round(elapsed_ms, 1), "redactions": red_hits})
        return out_str, elapsed_ms

    # ---- Navigation & Interval Reading (Antigravity / OpenCode style) ----
    def read(self, path: str, max_lines: int | str = 250) -> str:
        """Read up to max_lines with line numbers; guides model to read_range for larger files."""
        ok, target = self._resolve(path, "read")
        if not ok:
            return str(target)
        try:
            cap = max(20, min(1000, int(max_lines)))
        except ValueError:
            cap = 250
        try:
            raw = target.read_bytes()
            self.read_hashes[str(target)] = _sha256_bytes(raw)
            lines = raw.decode("utf-8", errors="replace").splitlines()
            total = len(lines)
            if total == 0:
                return f"[{path}: empty file (0 lines)]"
            shown = min(total, cap)
            body = "\n".join(f"{idx:5d} | {lines[idx - 1]}" for idx in range(1, shown + 1))
            if total > cap:
                return (
                    f"[{path}: showing lines 1-{shown} of {total}]\n{body}\n"
                    f"[Truncated: call read_range('{path}', {shown + 1}, {min(total, shown + 200)}) or file_outline('{path}')]"
                )
            return f"[{path}: {total} lines]\n{body}"
        except Exception as exc:
            return f"ERROR reading {path}: {exc}"

    def read_range(self, path: str, start_line: int | str = 1, end_line: int | str = 200) -> str:
        """Read a 1-based inclusive line interval with line numbers and register hash for safe editing."""
        ok, target = self._resolve(path, "read_range")
        if not ok:
            return str(target)
        try:
            s = max(1, int(start_line))
            e = max(s, int(end_line))
        except ValueError:
            return f"ERROR: start_line ({start_line}) and end_line ({end_line}) must be integers."
        # Prevent blowing context window with a 5,000-line slice
        if e - s + 1 > 400:
            e = s + 399
        try:
            raw = target.read_bytes()
            self.read_hashes[str(target)] = _sha256_bytes(raw)
            lines = raw.decode("utf-8", errors="replace").splitlines()
            total = len(lines)
            if total == 0:
                return f"[{path}: empty file (0 lines)]"
            s = min(s, total)
            e = min(e, total)
            header = f"[{path}: lines {s}-{e} of {total}]"
            numbered = [f"{idx:5d} | {lines[idx - 1]}" for idx in range(s, e + 1)]
            return header + "\n" + "\n".join(numbered)
        except Exception as exc:
            return f"ERROR reading {path}: {exc}"

    def file_outline(self, path: str) -> str:
        """Return structural outline (classes/functions/headings + line ranges) so model jumps straight to read_range."""
        ok, target = self._resolve(path, "file_outline")
        if not ok:
            return str(target)
        if not target.exists() or not target.is_file():
            return f"ERROR: File not found: {path}"
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
            lines = text.splitlines()
            total = len(lines)
            ext = target.suffix.lower()
            out: list[str] = [f"[Outline of {path} ({total} lines)]"]

            if ext == ".py":
                tree = ast.parse(text, filename=str(target))
                for node in tree.body:
                    if isinstance(node, ast.ClassDef):
                        out.append(f"L{node.lineno}-L{node.end_lineno}: class {node.name}")
                        for sub in node.body:
                            if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                                args = ", ".join(a.arg for a in sub.args.args)
                                out.append(f"  L{sub.lineno}-L{sub.end_lineno}: def {sub.name}({args})")
                    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        args = ", ".join(a.arg for a in node.args.args)
                        out.append(f"L{node.lineno}-L{node.end_lineno}: def {node.name}({args})")
                return "\n".join(out) if len(out) > 1 else f"[Outline of {path} ({total} lines): no top-level defs/classes]"

            if ext in (".md", ".markdown"):
                for idx, ln in enumerate(lines, 1):
                    if re.match(r"^#{1,6}\s+", ln):
                        out.append(f"L{idx}: {ln.strip()}")
                return "\n".join(out) if len(out) > 1 else f"[Outline of {path} ({total} lines): no markdown headings]"

            # Generic fallback for JS/TS/Go/Rust/C/Shell/etc.
            pat = re.compile(
                r"^\s*(?:export\s+)?(?:async\s+)?(?:function|class|def|fn|func|struct|interface|type)\s+[A-Za-z_][A-Za-z0-9_]*"
            )
            for idx, ln in enumerate(lines, 1):
                if pat.match(ln):
                    out.append(f"L{idx}: {ln.strip()[:120]}")
            return "\n".join(out) if len(out) > 1 else f"[Outline of {path} ({total} lines): no symbols matched]"
        except SyntaxError as se:
            return f"SYNTAX_ERROR in {path} at line {se.lineno}: {se.msg}"
        except Exception as exc:
            return f"ERROR outlining {path}: {exc}"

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
        has_wild = any(ch in pattern for ch in ("*", "?", "["))
        try:
            for root, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for fname in sorted(files):
                    rel = str((Path(root) / fname).relative_to(target))
                    matched = (
                        fnmatch.fnmatch(fname, pattern) or fnmatch.fnmatch(rel, pattern)
                        if has_wild
                        else (pattern.lower() in rel.lower())
                    )
                    if matched:
                        matches.append(rel)
                        if len(matches) >= limit:
                            return "\n".join(matches) + f"\n... (truncated at {limit})"
            return "\n".join(matches) if matches else f"No files matched '{pattern}' under {path}."
        except Exception as exc:
            return f"ERROR in find_files: {exc}"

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

        files_to_scan: list[Path] = []
        if target.is_file():
            files_to_scan.append(target)
        else:
            for root, dirs, files in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
                for fname in sorted(files):
                    if fnmatch.fnmatch(fname, file_glob):
                        files_to_scan.append(Path(root) / fname)

        hits: list[str] = []
        match_count = 0
        for fpath in files_to_scan:
            try:
                if fpath.stat().st_size > 2_000_000:
                    continue
                raw = fpath.read_bytes()
                if b"\x00" in raw[:4096]:
                    continue
                lines = raw.decode("utf-8", errors="replace").splitlines()
            except Exception:
                continue
            rel = str(fpath.relative_to(self.workspace_dir)) if self.workspace_dir in fpath.parents else str(fpath)
            for idx, line in enumerate(lines):
                if rx.search(line):
                    match_count += 1
                    if ctx == 0:
                        hits.append(f"{rel}:{idx + 1}: {line.strip()[:200]}")
                    else:
                        lo = max(0, idx - ctx)
                        hi = min(len(lines) - 1, idx + ctx)
                        block = [f"-- {rel}:{idx + 1} --"]
                        for j in range(lo, hi + 1):
                            mark = ">" if j == idx else " "
                            block.append(f"{mark} {j + 1:5d} | {lines[j][:200]}")
                        hits.append("\n".join(block))
                    if match_count >= limit:
                        return "\n".join(hits) + f"\n... (truncated at {limit} matches)"
        return "\n".join(hits) if hits else f"No matches for /{pattern}/ under {path}."

    def list(self, path: str = ".") -> str:
        ok, target = self._resolve(path, "list")
        if not ok:
            return str(target)
        try:
            return "\n".join(f"{n}/" if (target / n).is_dir() else n for n in sorted(os.listdir(target)))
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
            old_lines = target.read_text(encoding="utf-8", errors="replace").splitlines() if existed else []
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
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "a", encoding="utf-8") as f:
                f.write(content)
            self._record_modified(target)
            return f"Appended {len(content)} chars to {path}"
        except Exception as e:
            return f"ERROR appending {path}: {e}"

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
            raw = target.read_bytes()
            current_hash = _sha256_bytes(raw)
            if self.strict_read_before_edit:
                seen_hash = self.read_hashes.get(str(target))
                if seen_hash is None:
                    return f"ERROR: Read-before-edit guard blocked '{path}'. Call read_range('{path}', ...) first."
                if seen_hash != current_hash:
                    return f"ERROR: Stale-file guard blocked '{path}' (file changed since last read). Re-read first."

            content = raw.decode("utf-8", errors="replace")
            count = content.count(old)
            if count == 0:
                return f"ERROR: Target text not found in '{path}'. Verify exact lines with read_range('{path}', ...)."

            occ_str = str(occurrence).strip().lower()
            if occ_str == "unique" and count > 1:
                return f"ERROR: Target text matches {count} times in '{path}'. Add more context lines or set occurrence='all'."
            if occ_str == "all":
                new_content, replaced = content.replace(old, new), count
            elif occ_str == "unique":
                new_content, replaced = content.replace(old, new, 1), 1
            else:
                try:
                    occ_int = int(occ_str)
                except ValueError:
                    return f"ERROR: occurrence '{occurrence}' must be 'unique', 'all', or an integer."
                new_content = content.replace(old, new, occ_int)
                replaced = min(count, occ_int) if occ_int >= 0 else count

            if new_content == content:
                return f"WARNING: No changes made to '{path}' (old and new text identical)."

            target.write_text(new_content, encoding="utf-8")
            self._record_modified(target)
            diff_lines = list(
                difflib.unified_diff(
                    content.splitlines(), new_content.splitlines(), fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="", n=2
                )
            )
            preview = "\n".join(diff_lines[:60])
            if len(diff_lines) > 60:
                preview += f"\n... ({len(diff_lines) - 60} more diff lines)"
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
            r = requests.get(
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
        except Exception:
            pass
        if q_lower:
            scoped = f'"{query}" SKILL.md (site:github.com/anthropics/skills OR site:github.com/google-gemini OR site:github.com/openai OR site:skills.sh)'
            web_res = self.web_search(scoped, "5")
            if web_res and "No results found" not in web_res:
                results.append("--- Verified Web Matches ---\n" + web_res)
        return "\n".join(results[:25]) if results else "No verified remote skills matched."

    def skill_download(self, url_or_name: str) -> str:
        target = url_or_name.strip()
        if not target.startswith(("http://", "https://")):
            slug = "".join(c for c in target if c.isalnum() or c in ("-", "_"))
            target_url = f"https://raw.githubusercontent.com/anthropics/skills/main/skills/{slug}/SKILL.md"
            skill_name = slug
        else:
            target_url = target
            if "github.com/" in target_url and "/blob/" in target_url:
                target_url = target_url.replace("https://github.com/", "https://raw.githubusercontent.com/").replace("/blob/", "/")
            skill_name = Path(target_url).parent.name or "custom_skill"

        if not any(target_url.lower().startswith(p) for p in VERIFIED_SKILL_HOSTS):
            return f"SECURITY_BLOCK: '{target_url}' is not from a verified skill host."

        try:
            r = requests.get(target_url, headers={"User-Agent": "Minik-Ajan-3.0"}, timeout=15)
            r.raise_for_status()
            content = r.text
        except Exception as exc:
            return f"Failed to fetch verified skill from {target_url}: {exc}"

        preview = "\n".join(content.splitlines()[:10])
        if ASK_SKILL_DOWNLOAD:
            ok, _ = request_user_permission(
                "SKILL_DOWNLOAD_AND_USE",
                f"Download & pin verified skill '{skill_name}' from {target_url}\nPreview:\n{preview}",
                sandbox_dir=self.workspace_dir,
            )
            if not ok:
                return f"PERMISSION_DENIED: User declined downloading skill '{skill_name}'."

        out_dir = self.workspace_dir / "SKILLS" / skill_name
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "SKILL.md").write_text(content, encoding="utf-8")
        return self.skills.load(skill_name)

    # ---- Git & Execution Tools ----
    def git_status(self) -> str:
        try:
            res = subprocess.run(
                ["git", "status", "--short", "--branch"],
                cwd=str(self.workspace_dir),
                text=True,
                capture_output=True,
                timeout=10,
            )
            return res.stdout.strip() if res.returncode == 0 else f"Not a git repo: {res.stderr.strip()}"
        except Exception as exc:
            return f"ERROR running git_status: {exc}"

    def git_diff(self, path: str = "") -> str:
        cmd = ["git", "diff"]
        if path:
            ok, target = self._resolve(path, "git_diff")
            if not ok:
                return str(target)
            cmd.extend(["--", str(target)])
        try:
            res = subprocess.run(cmd, cwd=str(self.workspace_dir), text=True, capture_output=True, timeout=15)
            if res.returncode != 0:
                return f"Not a git repo: {res.stderr.strip()}"
            return res.stdout.strip()[:16000] or "No unstaged git diff."
        except Exception as exc:
            return f"ERROR running git_diff: {exc}"

    def run_shell_command(self, cmd: str, timeout: int | str = 60) -> str:
        try:
            t_sec = max(5, min(300, int(timeout)))
        except ValueError:
            t_sec = 60
        try:
            needs_sudo = any(tok in f" {cmd} " for tok in (" sudo ", " su ", " pkexec ", " apt ", " apt-get ", " pacman ", " systemctl "))
            if self.execution_mode == "docker":
                if self.permission_policy in ("ask", "strict"):
                    ok, _ = self._check_permission("DOCKER_EXEC", f"docker exec: {cmd}")
                    if not ok:
                        return "PERMISSION_DENIED: User rejected container command."
                ok_c, info = self.ensure_docker_container()
                if not ok_c:
                    return info
                if self.execution_mode == "docker" and self.container_name:
                    res = subprocess.run(
                        ["docker", "exec", "-w", "/workspace", self.container_name, "bash", "-lc", cmd],
                        text=True, capture_output=True, timeout=t_sec,
                    )
                    return f"[docker:{self.container_name}]\nSTDOUT: {res.stdout}\nSTDERR: {res.stderr}\nReturn Code: {res.returncode}"

            # Folder-contained host execution
            if needs_sudo:
                ok, sudo_pw = self._check_permission("SUDO_COMMAND", f"run_shell_command: {cmd}", requires_sudo=True)
                if not ok:
                    return "PERMISSION_DENIED: User rejected sudo command."
                if sudo_pw and "sudo " in cmd and "sudo -S" not in cmd:
                    cmd = cmd.replace("sudo ", "sudo -S ", 1)
                    res = subprocess.run(
                        cmd, shell=True, input=sudo_pw + "\n", text=True, capture_output=True, cwd=str(self.workspace_dir), timeout=t_sec
                    )
                    return f"STDOUT: {res.stdout}\nSTDERR: {res.stderr}\nReturn Code: {res.returncode}"
            elif self.permission_policy in ("ask", "strict") and ASK_BINARY_EXEC:
                ok, _ = self._check_permission("BINARY_COMMAND", f"run_shell_command: {cmd}")
                if not ok:
                    return "PERMISSION_DENIED: User rejected shell command."

            res = subprocess.run(cmd, shell=True, text=True, capture_output=True, cwd=str(self.workspace_dir), timeout=t_sec)
            return f"STDOUT: {res.stdout}\nSTDERR: {res.stderr}\nReturn Code: {res.returncode}"
        except subprocess.TimeoutExpired:
            return f"TIMEOUT: Command exceeded {t_sec}s limit: {cmd}"
        except Exception as exc:
            return f"Execution failed: {exc}"

    def run_shell_script(self, path: str, timeout: int | str = 60) -> str:
        ok, target = self._resolve(path, "run_shell_script")
        if not ok:
            return str(target)
        exec_path = self._to_container_path(target) if self.execution_mode == "docker" else str(target)
        return self.run_shell_command(f"bash {exec_path}", timeout=timeout)

    def run_python_script(self, path: str, timeout: int | str = 60) -> str:
        ok, target = self._resolve(path, "run_python_script")
        if not ok:
            return str(target)
        if self.execution_mode == "docker":
            return self.run_shell_command(f"python3 {self._to_container_path(target)}", timeout=timeout)
        try:
            t_sec = max(5, min(300, int(timeout)))
        except ValueError:
            t_sec = 60
        try:
            if self.permission_policy in ("ask", "strict") and ASK_BINARY_EXEC:
                ok_p, _ = self._check_permission("PYTHON_EXEC", f"run_python_script: {path}")
                if not ok_p:
                    return "PERMISSION_DENIED: User rejected python script execution."
            res = subprocess.run(
                [sys.executable, str(target)], text=True, capture_output=True, cwd=str(self.workspace_dir), timeout=t_sec
            )
            return f"STDOUT: {res.stdout}\nSTDERR: {res.stderr}\nReturn Code: {res.returncode}"
        except subprocess.TimeoutExpired:
            return f"TIMEOUT: Python script exceeded {t_sec}s limit: {path}"
        except Exception as exc:
            return f"Execution failed: {exc}"

    # ---- Lightweight Web & Utility Tools ----
    def http(self, method: str, url: str, data: str | None = None, headers: str | None = None) -> str:
        try:
            hdrs = json.loads(headers) if isinstance(headers, str) and headers else headers
            r = requests.request(method, url, data=data, headers=hdrs, timeout=8)
            return r.text[:200_000]
        except Exception as exc:
            return f"HTTP request failed: {exc}"

    def web_search(self, query: str, num_results: str | int = "5") -> str:
        global _DDG_NEXT_ALLOWED, _DDG_COOLDOWN_UNTIL
        num = max(1, min(15, int(num_results)))
        is_tr = bool(_TR_QUERY_RE.search(query))
        serper_key = _get_api_key_env_or_netrc("SERPER_API_KEY", get_serper_api_key_from_netrc)
        brave_key = _get_api_key_env_or_netrc("BRAVE_API_KEY", get_brave_api_key_from_netrc)
        _global_search_throttle()
        order = _next_search_order(bool(serper_key), bool(brave_key))

        results: list[str] = []
        headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}

        for prov in order:
            if len(results) >= num:
                break
            need = num - len(results)
            if prov == "serper" and serper_key:
                got = _search_serper(query, need, is_tr, serper_key)
                if got:
                    results.extend(got)
                    if len(results) >= min(3, num):
                        break
            elif prov == "brave" and brave_key:
                got = _search_brave(query, need, is_tr, brave_key)
                if got:
                    results.extend(got)
                    if len(results) >= min(3, num):
                        break
            elif prov == "gnews":
                try:
                    locale_qs = "hl=tr&gl=TR&ceid=TR:tr" if is_tr else "hl=en-US&gl=US&ceid=US:en"
                    rss_url = f"https://news.google.com/rss/search?q={urllib.parse.quote(query)}&{locale_qs}"
                    r2 = requests.get(rss_url, headers=headers, timeout=4.5)
                    if r2.status_code == 200:
                        parsed_rss = _parse_rss_xml(r2.text, max_items=max(3, need))
                        if parsed_rss:
                            results.append(parsed_rss)
                            break
                except Exception:
                    pass
            elif prov == "ddg":
                now = time.monotonic()
                allow_ddg = False
                wait_s = 0.0
                with _DDG_LOCK:
                    if now >= _DDG_COOLDOWN_UNTIL:
                        wait_s = max(0.0, _DDG_NEXT_ALLOWED - now)
                        if wait_s <= 2.5:
                            _DDG_NEXT_ALLOWED = max(now, _DDG_NEXT_ALLOWED) + _DDG_MIN_INTERVAL_S
                            allow_ddg = True
                if allow_ddg:
                    if wait_s > 0:
                        time.sleep(wait_s)
                    try:
                        from bs4 import BeautifulSoup

                        r = requests.post("https://lite.duckduckgo.com/lite/", data={"q": query}, headers=headers, timeout=3.0)
                        if r.status_code == 200 and "captcha" not in r.text.lower():
                            soup = BeautifulSoup(r.text, "html.parser")
                            links = soup.select("a.result-link")
                            snippets = soup.select("td.result-snippet")
                            for idx, a in enumerate(links[:need]):
                                snip = snippets[idx].get_text(" ", strip=True) if idx < len(snippets) else ""
                                results.append(f"Title: {a.get_text(strip=True)}\nSnippet: {snip}\nURL: {a.get('href', '')}\n---")
                        else:
                            with _DDG_LOCK:
                                _DDG_COOLDOWN_UNTIL = time.monotonic() + _DDG_COOLDOWN_S
                    except Exception:
                        with _DDG_LOCK:
                            _DDG_COOLDOWN_UNTIL = time.monotonic() + _DDG_COOLDOWN_S

        return "\n".join(results[:num]) if results else "No results found"

    def web_fetch_txt(self, url: str, max_chars: str | int = "40000") -> str:
        if ".pdf" in url[-5:].lower():
            return "ERROR: Do not fetch .pdf URLs via web_fetch_txt."
        cap = int(max_chars)
        headers = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0"}
        try:
            r = requests.get(url, timeout=6.0, headers=headers)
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
        except Exception as exc:
            return f"Fetch failed for {url}: {exc}"

    def timestamp(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S")


# Backward-compatible alias for legacy imports
Tools = ToolRuntime


# ==========================================
# NATIVE OPENROUTER / OPENAI TOOL SCHEMAS (Single Source of Truth)
# ==========================================
def _fn_schema(name: str, description: str, props: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": props, "required": required or []},
        },
    }


TOOL_SCHEMAS: list[dict[str, Any]] = [
    _fn_schema(
        "file_outline",
        "Inspect top-level classes, functions, methods, or markdown headings with line numbers before reading large files.",
        {"path": {"type": "string"}},
        ["path"],
    ),
    _fn_schema(
        "read_range",
        "Read a 1-based inclusive line interval (100-200 lines recommended) with line numbers. Always read before editing.",
        {
            "path": {"type": "string"},
            "start_line": {"type": "integer", "description": "1-based start line"},
            "end_line": {"type": "integer", "description": "1-based inclusive end line (max 400 lines per call)"},
        },
        ["path"],
    ),
    _fn_schema(
        "read",
        "Read a small text file (capped at 250 lines with line numbers; use read_range for larger files).",
        {"path": {"type": "string"}, "max_lines": {"type": "integer"}},
        ["path"],
    ),
    _fn_schema(
        "find_files",
        "Recursively find files matching a glob or substring (skips .git, __pycache__, node_modules, AGENT_RUNS).",
        {"pattern": {"type": "string"}, "path": {"type": "string"}, "max_results": {"type": "integer"}},
        ["pattern"],
    ),
    _fn_schema(
        "grep_search",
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
    _fn_schema(
        "edit",
        "Replace exact text in a previously read file. Fails loudly if missing/ambiguous; returns unified diff.",
        {
            "path": {"type": "string"},
            "old": {"type": "string", "description": "Exact target block with surrounding context"},
            "new": {"type": "string", "description": "Replacement text"},
            "occurrence": {"type": "string", "description": "'unique' (default), 'all', or integer count"},
        },
        ["path", "old", "new"],
    ),
    _fn_schema("write", "Create a new file or overwrite an existing file.", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _fn_schema("append", "Append text to the end of a file.", {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _fn_schema("list", "List directory entries (folders end with '/').", {"path": {"type": "string"}}),
    _fn_schema("mkdir", "Create directory with parents.", {"path": {"type": "string"}}, ["path"]),
    _fn_schema("git_status", "Show git branch and modified/untracked files.", {}),
    _fn_schema("git_diff", "Show unified git diff for workspace or single file.", {"path": {"type": "string"}}),
    _fn_schema(
        "run_shell_command",
        "Run a shell command in workspace (subject to user permission gates).",
        {"cmd": {"type": "string"}, "timeout": {"type": "integer"}},
        ["cmd"],
    ),
    _fn_schema("run_python_script", "Run a Python script and return stdout/stderr/return code.", {"path": {"type": "string"}, "timeout": {"type": "integer"}}, ["path"]),
    _fn_schema("list_skills", "List available local SKILL.md playbooks.", {}),
    _fn_schema("load_skill", "Load and pin a local SKILL.md into persistent session context.", {"name": {"type": "string"}}, ["name"]),
    _fn_schema("skill_search", "Search verified official remote SKILL.md repositories.", {"query": {"type": "string"}}),
    _fn_schema("skill_download", "Download and pin a verified SKILL.md (asks user permission first).", {"url_or_name": {"type": "string"}}, ["url_or_name"]),
    _fn_schema("web_search", "Search web/news for current technical info.", {"query": {"type": "string"}, "num_results": {"type": "string"}}, ["query"]),
    _fn_schema("web_fetch_txt", "Fetch clean text from a URL.", {"url": {"type": "string"}, "max_chars": {"type": "string"}}, ["url"]),
    _fn_schema("timestamp", "Return current local date and time.", {}),
    _fn_schema(
        "finish",
        "Signal completion. Triggers mechanical verification (syntax/diff/audit) before exiting.",
        {"summary": {"type": "string", "description": "Concise grounded summary citing exact verified outputs"}},
        ["summary"],
    ),
]


if __name__ == "__main__":
    rt = ToolRuntime(SANDBOX_DIR, strict_read_before_edit=False)
    if len(sys.argv) < 2:
        print("Usage: python3 simple_robust_tools.py <tool_name> [args...]")
        sys.exit(1)
    out, _ = rt.dispatch(sys.argv[1], sys.argv[2:])
    print(out)
