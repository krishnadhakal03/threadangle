"""Phase 3, Gate 1 — GPU scheduler (one heavy job at a time).

8 GB VRAM and 16 GB RAM do not allow parallel heavy jobs, so the
scheduler is a FIFO gate, not a pool:

* a single ``threading.Semaphore`` (``GPU_MAX_CONCURRENT_JOBS``, default
  1) — a second heavy job waits for the slot, or gets ``GPUBusyError``
  from the non-blocking path the render guard uses (which turns it
  into the existing 429 + ``Retry-After: 60`` contract);
* VRAM reservation with 800 MB headroom (``GPU_MAX_VRAM_MB``, default
  7168): a job whose request does not fit the budget is refused before
  it loads anything;
* load → run → unload: ``torch.cuda.empty_cache()`` runs between jobs
  (torch is imported lazily, inside the function — never at module
  top — so this module works on a machine with no torch at all);
* OOM is a fallback ladder, never a silent failure: retry smaller
  (lower resolution / smaller model) → CPU fallback → cloud ONLY if
  ``ALLOW_CLOUD_FALLBACK=1`` AND the job was approved for cloud.
  Every fallback is logged (stdlib logging) AND appended to the
  in-memory fallback log (``get_fallback_log()``) with its reason, so
  tests and the benchmark harness can count fallbacks from
  ``job_events``-style records instead of grepping logs.

This module never imports torch at the top level and never raises
for a missing GPU: on a GPU-less machine a GPU job simply has no
GPU to reserve and the caller falls back (see ``run_heavy_job``).
"""
from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager

logger = logging.getLogger("threadangle.gpu_scheduler")

GPU_HEADROOM_MB = 800
DEFAULT_MAX_VRAM_MB = 7168
DEFAULT_MAX_CONCURRENT_JOBS = 1
# How long run_heavy_job waits for the single slot before giving up.
DEFAULT_ACQUIRE_TIMEOUT_S = 300.0


class GPUBusyError(RuntimeError):
    """The GPU slot is held by another heavy job (render guard → 429)."""


class GPUOutOfMemoryError(RuntimeError):
    """Marker for a GPU OOM — also detected by message (see _is_oom)."""


class GPURefusedError(RuntimeError):
    """The job does not fit the VRAM budget / GPU is disabled."""


_lock = threading.Lock()
_semaphore: threading.Semaphore | None = None
_current_job: dict | None = None
_fallback_log: list[dict] = []


def _env_int(name: str, default: int) -> int:
    try:
        return max(0, int(str(os.getenv(name, "") or "").strip() or default))
    except (TypeError, ValueError):
        return default


def max_vram_mb() -> int:
    """VRAM budget for SDXL-era tiers (plan §5: 7168 MB default)."""
    return _env_int("GPU_MAX_VRAM_MB", DEFAULT_MAX_VRAM_MB)


def max_concurrent_jobs() -> int:
    """Heavy jobs allowed at once (plan: 1 — enforced, not a convention)."""
    return max(1, _env_int("GPU_MAX_CONCURRENT_JOBS", DEFAULT_MAX_CONCURRENT_JOBS))


def cloud_fallback_allowed() -> bool:
    """Cloud fallback is OFF by default; ``ALLOW_CLOUD_FALLBACK=1`` only."""
    return str(os.getenv("ALLOW_CLOUD_FALLBACK", "0")).strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _get_semaphore() -> threading.Semaphore:
    global _semaphore
    with _lock:
        if _semaphore is None:
            _semaphore = threading.Semaphore(max_concurrent_jobs())
        return _semaphore


def _log_fallback(job_name: str, stage: str, reason: str) -> None:
    entry = {
        "job": job_name,
        "stage": stage,
        "reason": reason,
        "at": time.time(),
    }
    with _lock:
        _fallback_log.append(entry)
    logger.warning(
        "[GPU_SCHEDULER] job=%s fallback stage=%s reason=%s",
        job_name,
        stage,
        reason,
    )


def get_fallback_log() -> list[dict]:
    """All fallback entries recorded so far (copies — caller-owned)."""
    with _lock:
        return [dict(e) for e in _fallback_log]


def clear_fallback_log() -> None:
    with _lock:
        _fallback_log.clear()


def get_current_job() -> dict | None:
    """The heavy job currently holding the GPU slot, if any."""
    with _lock:
        return dict(_current_job) if _current_job else None


def vram_fits(vram_mb: int) -> bool:
    """True when the request fits the budget with headroom to spare."""
    return int(vram_mb) + GPU_HEADROOM_MB <= max_vram_mb()


def try_acquire_gpu(job_name: str, vram_mb: int) -> bool:
    """Non-blocking GPU reservation (the render guard's path).

    Returns False — without raising — when the slot is busy or the
    request does not fit the VRAM budget. The caller turns False into
    its own busy signal (the render guard raises 429).
    """
    if not vram_fits(vram_mb):
        _log_fallback(
            job_name,
            "reserve-refused",
            f"requested {vram_mb}MB + {GPU_HEADROOM_MB}MB headroom exceeds "
            f"GPU_MAX_VRAM_MB={max_vram_mb()}",
        )
        return False
    acquired = _get_semaphore().acquire(blocking=False)
    if not acquired:
        _log_fallback(
            job_name,
            "reserve-busy",
            "GPU slot held by another heavy job",
        )
        return False
    with _lock:
        global _current_job
        _current_job = {
            "job": job_name,
            "vram_mb": int(vram_mb),
            "started_at": time.time(),
        }
    return True


def release_gpu_slot() -> None:
    """Release the GPU slot (and drop GPU memory) after a job."""
    with _lock:
        global _current_job
        _current_job = None
    try:
        _get_semaphore().release()
    except ValueError:
        # Releasing an unacquired semaphore: a caller bug, not a crash.
        logger.warning("[GPU_SCHEDULER] release_gpu_slot called with no holder")
    release_gpu_memory()


def release_gpu_memory() -> None:
    """``torch.cuda.empty_cache()`` when torch+CUDA exist; no-op otherwise.

    Never raises — a GPU-less machine simply has nothing to free.
    """
    try:
        import torch  # noqa: PLC0415 — lazy by design (see module docstring)
    except Exception:  # noqa: BLE001 — torch not installed: nothing to free
        return
    try:
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception as exc:  # noqa: BLE001 — CUDA teardown, etc.: log, move on
        logger.warning("[GPU_SCHEDULER] empty_cache failed: %s", exc)


@contextmanager
def gpu_reservation(job_name: str, vram_mb: int):
    """``with gpu_reservation(name, vram_mb):`` — reserve, run, release.

    Raises :class:`GPUBusyError` when the slot is busy and
    :class:`GPURefusedError` when the request does not fit the budget.
    Always releases the slot and frees GPU memory on exit.
    """
    if not vram_fits(vram_mb):
        reason = (
            f"requested {vram_mb}MB + {GPU_HEADROOM_MB}MB headroom exceeds "
            f"GPU_MAX_VRAM_MB={max_vram_mb()}"
        )
        _log_fallback(job_name, "reserve-refused", reason)
        raise GPURefusedError(reason)
    acquired = _get_semaphore().acquire(blocking=False)
    if not acquired:
        _log_fallback(job_name, "reserve-busy", "GPU slot held by another job")
        raise GPUBusyError("GPU slot held by another heavy job")
    with _lock:
        global _current_job
        _current_job = {
            "job": job_name,
            "vram_mb": int(vram_mb),
            "started_at": time.time(),
        }
    try:
        yield
    finally:
        release_gpu_slot()


def _is_oom(exc: BaseException) -> bool:
    if isinstance(exc, GPUOutOfMemoryError):
        return True
    text = str(exc).lower()
    return "out of memory" in text or "cuda oom" in text or "oom" in text


def run_heavy_job(
    job_name: str,
    *,
    vram_mb: int,
    gpu_fn,
    cpu_fn=None,
    smaller_fn=None,
    allow_cloud: bool = False,
    cloud_fn=None,
    acquire_timeout_s: float = DEFAULT_ACQUIRE_TIMEOUT_S,
):
    """Run a heavy job through the OOM fallback ladder.

    1. Wait up to ``acquire_timeout_s`` for the single GPU slot
       (``GPUBusyError`` on timeout).
    2. Run ``gpu_fn()``. On OOM: free memory, log the fallback, and
       try ``smaller_fn()`` when given (lower resolution / smaller
       model); a second OOM falls through to the CPU step.
    3. CPU fallback: ``cpu_fn()`` when given (logged with the reason).
    4. Cloud: ``cloud_fn()`` ONLY when ``allow_cloud`` is True AND
       ``ALLOW_CLOUD_FALLBACK=1`` (logged with the reason).
    5. No fallback left: the original OOM is re-raised.

    ``torch.cuda.empty_cache()`` runs between jobs (after the GPU
    attempt and after the smaller attempt). Non-OOM exceptions from
    ``gpu_fn`` propagate immediately — they are bugs, not fallbacks.
    """
    if not vram_fits(vram_mb):
        reason = (
            f"requested {vram_mb}MB + {GPU_HEADROOM_MB}MB headroom exceeds "
            f"GPU_MAX_VRAM_MB={max_vram_mb()}"
        )
        _log_fallback(job_name, "reserve-refused", reason)
        raise GPURefusedError(reason)

    acquired = _get_semaphore().acquire(
        blocking=True, timeout=float(acquire_timeout_s)
    )
    if not acquired:
        _log_fallback(
            job_name,
            "acquire-timeout",
            f"no GPU slot within {acquire_timeout_s}s",
        )
        raise GPUBusyError(
            f"GPU slot busy — no heavy-job slot within {acquire_timeout_s}s"
        )
    with _lock:
        global _current_job
        _current_job = {
            "job": job_name,
            "vram_mb": int(vram_mb),
            "started_at": time.time(),
        }
    try:
        try:
            return gpu_fn()
        except Exception as exc:  # noqa: BLE001 — OOM is the ladder trigger
            if not _is_oom(exc):
                raise
            _log_fallback(job_name, "oom-gpu", f"GPU job OOM: {exc}")
            release_gpu_memory()
            if smaller_fn is not None:
                try:
                    return smaller_fn()
                except Exception as exc2:  # noqa: BLE001 — ladder continues
                    if not _is_oom(exc2):
                        raise
                    _log_fallback(
                        job_name, "oom-smaller", f"smaller retry OOM: {exc2}"
                    )
                    release_gpu_memory()
                    exc = exc2
            if cpu_fn is not None:
                _log_fallback(
                    job_name,
                    "cpu-fallback",
                    f"falling back to CPU after OOM: {exc}",
                )
                return cpu_fn()
            if allow_cloud and cloud_fallback_allowed() and cloud_fn is not None:
                _log_fallback(
                    job_name,
                    "cloud-fallback",
                    f"falling back to cloud after OOM (approved): {exc}",
                )
                return cloud_fn()
            if allow_cloud and not cloud_fallback_allowed():
                _log_fallback(
                    job_name,
                    "cloud-refused",
                    "cloud fallback requested but ALLOW_CLOUD_FALLBACK != 1",
                )
            raise
    finally:
        release_gpu_slot()


def reset_gpu_scheduler_for_tests() -> None:
    """Drop the semaphore / current job / fallback log (tests only).

    Only safe when no job is running — tests hold the slot only inside
    a single test, so a fresh semaphore per test is the honest reset.
    """
    global _semaphore, _current_job
    with _lock:
        _semaphore = None
        _current_job = None
        _fallback_log.clear()
