"""Phase 3, Gate 1 — GPU capability probe (single source of truth).

Answers "what hardware is here" for the whole backend: NVIDIA GPU via
``nvidia-smi``, CUDA/torch (imported LAZILY, inside a function — never
at module top, so the backend boots on a machine with no GPU and no
torch installed), ffmpeg NVENC support, and system RAM (psutil when
present, ``/proc/meminfo`` fallback on Linux, ``None`` when neither
works).

The result is cached for a short TTL (probing spawns subprocesses)
and is a plain JSON-able dict, so ``GET /api/generate/video/gpu-status``
can return it verbatim.

This module NEVER raises for a missing GPU / missing torch / missing
``nvidia-smi`` / missing ffmpeg: on a GPU-less machine it returns
``available: False`` with a ``reason`` naming why. The only way it
raises is a programming error in the caller (e.g. a bad argument).
"""
from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path

logger = logging.getLogger("threadangle.gpu_capability")

# VRAM headroom the scheduler reserves on top of a job's request
# (plan Appendix A1: GPU_MAX_VRAM_MB=7168 leaves 800 MB headroom on
# an 8 GB card).
GPU_HEADROOM_MB = 800
DEFAULT_MAX_VRAM_MB = 7168

_CACHE_TTL_S = 30.0
_cache: dict | None = None
_cache_at: float = 0.0


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(str(os.getenv(name, "") or "").strip() or default))
    except (TypeError, ValueError):
        return default


def local_gpu_enabled() -> str:
    """`LOCAL_GPU_ENABLED`: ``auto`` | ``off`` | ``on`` (default ``auto``)."""
    mode = str(os.getenv("LOCAL_GPU_ENABLED", "auto") or "auto").strip().lower()
    return mode if mode in {"auto", "off", "on"} else "auto"


def gpu_max_vram_mb() -> int:
    """VRAM budget for SDXL-era tiers (plan §5: 7168 MB default)."""
    return _env_int("GPU_MAX_VRAM_MB", DEFAULT_MAX_VRAM_MB)


def _system_ram_mb() -> dict:
    """Total / available system RAM in MB.

    psutil when installed; ``/proc/meminfo`` on Linux otherwise;
    ``None`` values when neither works (Windows without psutil) —
    never raises.
    """
    total = available = None
    try:
        import psutil  # type: ignore[import-not-found]  # optional dep

        mem = psutil.virtual_memory()
        total = int(mem.total // (1024 * 1024))
        available = int(mem.available // (1024 * 1024))
        return {"total_mb": total, "available_mb": available, "source": "psutil"}
    except Exception:  # noqa: BLE001 — psutil absent or unusable: fall back
        pass
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
        fields: dict[str, int] = {}
        for line in meminfo.splitlines():
            m = re.match(r"(\w+):\s+(\d+)\s+kB", line)
            if m:
                fields[m.group(1)] = int(m.group(2))
        if "MemTotal" in fields:
            total = fields["MemTotal"] // 1024
            available = fields.get("MemAvailable", fields.get("MemFree", 0)) // 1024
            return {
                "total_mb": total,
                "available_mb": available,
                "source": "/proc/meminfo",
            }
    except Exception:  # noqa: BLE001 — not Linux, or unreadable: report None
        pass
    return {"total_mb": None, "available_mb": None, "source": None}


def _probe_nvidia_smi() -> dict:
    """Parse ``nvidia-smi`` (one GPU: the first row wins).

    Returns ``{"found": bool, "model": str|None, "vram_total_mb": int|None,
    "vram_free_mb": int|None, "driver_version": str|None, "reason": str}``.
    Never raises.
    """
    exe = shutil.which("nvidia-smi")
    if not exe:
        return {
            "found": False,
            "model": None,
            "vram_total_mb": None,
            "vram_free_mb": None,
            "driver_version": None,
            "reason": "nvidia-smi not found on PATH (no NVIDIA driver)",
        }
    try:
        out = subprocess.run(
            [
                exe,
                "--query-gpu=name,memory.total,memory.free,driver_version",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as exc:  # noqa: BLE001 — timeout, permission, ...
        return {
            "found": False,
            "model": None,
            "vram_total_mb": None,
            "vram_free_mb": None,
            "driver_version": None,
            "reason": f"nvidia-smi failed to run: {exc}",
        }
    if out.returncode != 0:
        return {
            "found": False,
            "model": None,
            "vram_total_mb": None,
            "vram_free_mb": None,
            "driver_version": None,
            "reason": (
                "nvidia-smi exited non-zero: "
                f"{(out.stderr or '').strip()[:200]}"
            ),
        }
    first = (out.stdout or "").strip().splitlines()
    if not first or not first[0].strip():
        return {
            "found": False,
            "model": None,
            "vram_total_mb": None,
            "vram_free_mb": None,
            "driver_version": None,
            "reason": "nvidia-smi returned no GPU rows",
        }
    parts = [p.strip() for p in first[0].split(",")]
    try:
        total = int(parts[1]) if len(parts) > 1 else None
    except ValueError:
        total = None
    try:
        free = int(parts[2]) if len(parts) > 2 else None
    except ValueError:
        free = None
    return {
        "found": True,
        "model": parts[0] if parts else None,
        "vram_total_mb": total,
        "vram_free_mb": free,
        "driver_version": parts[3] if len(parts) > 3 else None,
        "reason": "",
    }


def _probe_nvenc() -> dict:
    """Check ffmpeg for the ``h264_nvenc`` encoder.

    Returns ``{"ffmpeg_available": bool, "nvenc_available": bool,
    "reason": str}``. Never raises.
    """
    exe = shutil.which("ffmpeg")
    if not exe:
        return {
            "ffmpeg_available": False,
            "nvenc_available": False,
            "reason": "ffmpeg not found on PATH",
        }
    try:
        out = subprocess.run(
            [exe, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as exc:  # noqa: BLE001 — timeout, permission, ...
        return {
            "ffmpeg_available": True,
            "nvenc_available": False,
            "reason": f"ffmpeg -encoders failed to run: {exc}",
        }
    text = out.stdout or ""
    if "h264_nvenc" in text:
        return {
            "ffmpeg_available": True,
            "nvenc_available": True,
            "reason": "",
        }
    return {
        "ffmpeg_available": True,
        "nvenc_available": False,
        "reason": "ffmpeg has no h264_nvenc encoder (no NVENC build)",
    }


def _probe_torch() -> dict:
    """Lazy torch probe — the ONLY place torch is imported in Gate 1.

    Returns ``{"installed": bool, "version": str|None,
    "cuda_available": bool, "device_name": str|None,
    "vram_total_mb": int|None, "reason": str}``. Never raises.
    """
    try:
        import torch  # noqa: PLC0415 — lazy by design (see module docstring)
    except Exception as exc:  # noqa: BLE001 — torch not installed
        return {
            "installed": False,
            "version": None,
            "cuda_available": False,
            "device_name": None,
            "vram_total_mb": None,
            "reason": f"torch not installed ({exc})",
        }
    try:
        version = str(getattr(torch, "__version__", "") or "")
        cuda_available = bool(torch.cuda.is_available())
        device_name = None
        vram_total = None
        if cuda_available:
            device_name = str(torch.cuda.get_device_name(0))
            vram_total = int(
                torch.cuda.get_device_properties(0).total_memory
                // (1024 * 1024)
            )
        return {
            "installed": True,
            "version": version or None,
            "cuda_available": cuda_available,
            "device_name": device_name,
            "vram_total_mb": vram_total,
            "reason": (
                ""
                if cuda_available
                else "torch installed but torch.cuda.is_available() is False"
            ),
        }
    except Exception as exc:  # noqa: BLE001 — CUDA init failure, ...
        return {
            "installed": True,
            "version": str(getattr(torch, "__version__", "") or "") or None,
            "cuda_available": False,
            "device_name": None,
            "vram_total_mb": None,
            "reason": f"torch CUDA probe failed: {exc}",
        }


def get_gpu_capability(*, force_refresh: bool = False) -> dict:
    """The capability snapshot. Cached for 30s; ``force_refresh`` re-probes.

    Shape (stable — the gpu-status endpoint returns this verbatim)::

        {
          "available": bool,        # GPU usable for heavy jobs right now
          "reason": str,            # "" when available, else why not
          "enabled_mode": "auto"|"off"|"on",
          "health": "ok"|"disabled"|"no-gpu",
          "gpu_model": str|None, "vram_total_mb": int|None,
          "vram_free_mb": int|None, "driver_version": str|None,
          "torch_version": str|None, "torch_cuda_available": bool,
          "nvenc_available": bool, "ffmpeg_available": bool,
          "ram_total_mb": int|None, "ram_available_mb": int|None,
          "cpu_count": int, "platform": str,
          "gpu_max_vram_mb": int, "gpu_headroom_mb": int,
        }

    Never raises on a GPU-less machine.
    """
    global _cache, _cache_at
    now = time.monotonic()
    if (
        not force_refresh
        and _cache is not None
        and (now - _cache_at) < _CACHE_TTL_S
    ):
        return dict(_cache)

    mode = local_gpu_enabled()
    smi = _probe_nvidia_smi()
    nvenc = _probe_nvenc()
    torch_info = _probe_torch()
    ram = _system_ram_mb()

    # GPU model / VRAM prefer torch (it is what the tiers actually use);
    # nvidia-smi is the fallback when torch is absent.
    gpu_model = torch_info.get("device_name") or smi.get("model")
    vram_total = torch_info.get("vram_total_mb")
    if vram_total is None:
        vram_total = smi.get("vram_total_mb")
    vram_free = smi.get("vram_free_mb")

    if mode == "off":
        available, reason, health = (
            False,
            "LOCAL_GPU_ENABLED=off (GPU disabled by configuration)",
            "disabled",
        )
    elif mode == "on":
        if torch_info["cuda_available"]:
            available, reason, health = True, "", "ok"
        else:
            available, reason, health = (
                False,
                "LOCAL_GPU_ENABLED=on but no CUDA GPU is available: "
                f"{torch_info['reason'] or smi['reason']}",
                "no-gpu",
            )
    else:  # auto
        if torch_info["cuda_available"]:
            available, reason, health = True, "", "ok"
        elif not smi["found"] and not torch_info["installed"]:
            available, reason, health = (
                False,
                "no GPU: " + (smi["reason"] or torch_info["reason"]),
                "no-gpu",
            )
        else:
            available, reason, health = (
                False,
                "no usable GPU: "
                + (torch_info["reason"] or smi["reason"]),
                "no-gpu",
            )

    result = {
        "available": available,
        "reason": reason,
        "enabled_mode": mode,
        "health": health,
        "gpu_model": gpu_model,
        "vram_total_mb": vram_total,
        "vram_free_mb": vram_free,
        "driver_version": smi.get("driver_version"),
        "torch_version": torch_info.get("version"),
        "torch_cuda_available": bool(torch_info["cuda_available"]),
        "nvenc_available": bool(nvenc["nvenc_available"]),
        "ffmpeg_available": bool(nvenc["ffmpeg_available"]),
        "ram_total_mb": ram.get("total_mb"),
        "ram_available_mb": ram.get("available_mb"),
        "cpu_count": os.cpu_count() or 0,
        "platform": platform.system(),
        "gpu_max_vram_mb": gpu_max_vram_mb(),
        "gpu_headroom_mb": GPU_HEADROOM_MB,
    }
    _cache = dict(result)
    _cache_at = now
    logger.info(
        "[GPU] capability available=%s mode=%s model=%s "
        "vram_total_mb=%s torch=%s nvenc=%s reason=%s",
        available,
        mode,
        gpu_model,
        vram_total,
        torch_info.get("version"),
        nvenc["nvenc_available"],
        reason,
    )
    return dict(result)


def clear_capability_cache() -> None:
    """Drop the cached snapshot (tests + the gpu-status endpoint)."""
    global _cache, _cache_at
    _cache = None
    _cache_at = 0.0


def whisper_device() -> dict:
    """Device faster-whisper should use (Gate 3).

    The caption code asks this ONE question instead of re-probing::

        {"device": "cuda" | "cpu", "reason": str}

    ``"cuda"`` when CUDA is available AND ``LOCAL_GPU_ENABLED`` is not
    ``"off"``; otherwise ``"cpu"`` with the reason (GPU absent, torch
    without CUDA, or disabled by configuration). Never raises — a
    GPU-less machine returns ``"cpu"``. ``LOCAL_GPU_ENABLED=on`` with
    no CUDA also returns ``"cpu"`` here (the loud failure for ``on``
    lives in the benchmark harness, not in the caption path, which
    must always degrade to CPU timings).
    """
    mode = local_gpu_enabled()
    if mode == "off":
        return {
            "device": "cpu",
            "reason": "LOCAL_GPU_ENABLED=off (GPU disabled by configuration)",
        }
    cap = get_gpu_capability()
    if cap.get("torch_cuda_available"):
        model = cap.get("gpu_model") or "CUDA GPU"
        return {"device": "cuda", "reason": f"CUDA available: {model}"}
    return {
        "device": "cpu",
        "reason": cap.get("reason") or "no CUDA GPU available",
    }


def get_capability_json(*, force_refresh: bool = False) -> str:
    """The capability snapshot as a JSON string (for logs / scripts)."""
    return json.dumps(
        get_gpu_capability(force_refresh=force_refresh), sort_keys=True
    )
