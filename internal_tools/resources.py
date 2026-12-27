"""Resources for Minik-Ajan."""

from __future__ import annotations

import ipaddress
import os
import threading
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any

from simple_robust_tools import BudgetExceededError, RunCancelledError, TurnControl
from .llm import is_local_endpoint, ollama_base_url


class _LocalResourceGovernor:
    """Local GPU VRAM + Ollama performance governor (auto no-op for remote cloud endpoints)."""

    def __init__(self) -> None:
        self._tps_samples: deque[float] = deque(maxlen=8)
        self._lock = threading.Lock()

    is_local_endpoint = staticmethod(is_local_endpoint)
    ollama_base_url = staticmethod(ollama_base_url)

    @staticmethod
    def is_loopback(url: str) -> bool:
        host = urllib.parse.urlparse(url).hostname
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    @staticmethod
    def read_gpu_vram(control: TurnControl | None = None) -> dict[str, Any]:
        # Fast Linux AMD sysfs read (<0.2ms, zero subprocess overhead)
        try:
            for card in sorted(Path("/sys/class/drm").glob("card*/device")):
                tot_f = card / "mem_info_vram_total"
                used_f = card / "mem_info_vram_used"
                if tot_f.exists() and used_f.exists():
                    tot = int(tot_f.read_text(encoding="utf-8").strip())
                    used = int(used_f.read_text(encoding="utf-8").strip())
                    if tot > 0:
                        return {
                            "available": True,
                            "vendor": "amd",
                            "used_gb": round(used / 1e9, 2),
                            "total_gb": round(tot / 1e9, 2),
                            "pct": round(100.0 * used / tot, 1),
                        }
        except Exception:
            pass
        # Optional NVIDIA fallback
        try:
            r = (control or TurnControl()).run(
                ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=1.5,
            )
            if r.returncode == 0 and r.stdout.strip():
                parts = [x.strip() for x in r.stdout.strip().splitlines()[0].split(",")]
                if len(parts) == 2:
                    used_mb, tot_mb = float(parts[0]), float(parts[1])
                    if tot_mb > 0:
                        return {
                            "available": True,
                            "vendor": "nvidia",
                            "used_gb": round(used_mb / 1024.0, 2),
                            "total_gb": round(tot_mb / 1024.0, 2),
                            "pct": round(100.0 * used_mb / tot_mb, 1),
                        }
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception:
            pass
        return {"available": False, "pct": None, "used_gb": None, "total_gb": None}

    @classmethod
    def read_ollama_ps(cls, api_url: str, control: TurnControl | None = None) -> list[dict[str, Any]]:
        base = cls.ollama_base_url(api_url)
        if not base:
            return []
        try:
            r = (control or TurnControl()).request("GET", f"{base}/api/ps", timeout=1.5)
            if r.status_code == 200:
                return r.json().get("models") or []
        except (RunCancelledError, BudgetExceededError):
            raise
        except Exception:
            pass
        return []

    def record_tps(self, completion_tokens: int, elapsed_ms: float) -> None:
        if completion_tokens > 0 and elapsed_ms > 10.0:
            tps = completion_tokens / (elapsed_ms / 1000.0)
            with self._lock:
                self._tps_samples.append(tps)

    def avg_tps(self) -> float | None:
        with self._lock:
            if not self._tps_samples:
                return None
            return round(sum(self._tps_samples) / len(self._tps_samples), 1)

    def snapshot(self, api_url: str, control: TurnControl | None = None) -> dict[str, Any]:
        is_local = self.is_local_endpoint(api_url)
        if not is_local:
            return {"local": False, "vram_pct": None, "vram_used_gb": None, "vram_total_gb": None, "avg_tps": self.avg_tps(), "loaded_models": []}
        ps_models = self.read_ollama_ps(api_url, control)
        gpu = self.read_gpu_vram(control) if self.is_loopback(api_url) else {
            "used_gb": round(sum(m.get("size_vram") or 0 for m in ps_models) / 1024**3, 2) if ps_models else None,
        }
        return {
            "local": True,
            "vram_pct": gpu.get("pct"),
            "vram_used_gb": gpu.get("used_gb"),
            "vram_total_gb": gpu.get("total_gb"),
            "avg_tps": self.avg_tps(),
            "loaded_models": [str(m.get("name", "")) for m in ps_models],
        }

    def recommend_parallel_workers(self, api_url: str, requested: int, control: TurnControl | None = None) -> tuple[int, str, bool]:
        """Return (allowed_workers, reason, vram_critical_90pct)."""
        req = max(1, int(requested))
        hard_cap = max(1, min(12, int(os.getenv("MINIK_MAX_PARALLEL_WORKERS", "6"))))
        if not self.is_local_endpoint(api_url):
            return min(req, hard_cap), "remote cloud API (VRAM check skipped)", False
        gpu = self.read_gpu_vram(control) if self.is_loopback(api_url) else {}
        pct = gpu.get("pct")
        if pct is None:
            return min(req, 3), "GPU capacity unavailable (conservative cap=3)", False
        if pct >= 90.0:
            return 1, f"VRAM {pct:.1f}% >= 90% hard ceiling (parallel fan-out blocked to prevent crash)", True
        if pct >= 85.0:
            return 1, f"VRAM {pct:.1f}% >= 85% (serialized to 1 worker for headroom)", False
        if pct >= 75.0:
            return min(req, 2), f"VRAM {pct:.1f}% (75-85% band; capped at 2 parallel workers)", False
        return min(req, hard_cap), f"VRAM {pct:.1f}% ({gpu['used_gb']}/{gpu['total_gb']} GB) healthy", False

    def adjust_limits(self, api_url: str, base_ctx_chars: int, base_max_tokens: int, control: TurnControl | None = None) -> tuple[int, int, str | None]:
        """Adapt compaction threshold and max_tokens on local GPUs under VRAM/speed pressure (no-op on cloud)."""
        if not self.is_local_endpoint(api_url):
            return base_ctx_chars, base_max_tokens, None
        gpu = self.read_gpu_vram(control) if self.is_loopback(api_url) else {}
        pct = gpu.get("pct")
        tps = self.avg_tps()
        if pct is not None and pct >= 85.0:
            return int(base_ctx_chars * 0.65), min(base_max_tokens, 1024), f"VRAM {pct:.1f}% high -> tightened compaction & max_tokens=1024"
        if (pct is not None and pct >= 80.0) or (tps is not None and tps < 18.0):
            why = f"VRAM {pct:.1f}%" if (pct is not None and pct >= 80.0) else f"speed {tps:.1f} t/s"
            return int(base_ctx_chars * 0.80), min(base_max_tokens, 2048), f"{why} -> tightened compaction & max_tokens=2048"
        return base_ctx_chars, base_max_tokens, None


_RESOURCE_GOV = _LocalResourceGovernor()
