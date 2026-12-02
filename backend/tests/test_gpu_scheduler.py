"""Gate 1 — GPU scheduler tests (Phase 3).

The scheduler is the one-heavy-job-at-a-time gate: a second job
waits (or is refused non-blocking, which the render guard turns
into 429), OOM walks the fallback ladder (smaller → CPU → cloud
only when approved), and ``empty_cache`` runs between jobs.
torch is a fake module injected into ``sys.modules`` — the real
torch is never installed on this VM.
"""
from __future__ import annotations

import os
import sys
import threading
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils import gpu_scheduler  # noqa: E402
from utils.gpu_scheduler import GPUBusyError, GPURefusedError  # noqa: E402


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.delenv("GPU_MAX_VRAM_MB", raising=False)
    monkeypatch.delenv("GPU_MAX_CONCURRENT_JOBS", raising=False)
    monkeypatch.delenv("ALLOW_CLOUD_FALLBACK", raising=False)
    gpu_scheduler.reset_gpu_scheduler_for_tests()
    yield
    gpu_scheduler.reset_gpu_scheduler_for_tests()


def _fake_torch():
    """A torch whose empty_cache records calls; CUDA available."""
    fake_cuda = MagicMock()
    fake_cuda.is_available.return_value = True
    fake_torch = types.ModuleType("torch")
    fake_torch.cuda = fake_cuda
    return fake_torch, fake_cuda


def test_second_heavy_job_is_refused_non_blocking():
    """Slot held -> try_acquire_gpu returns False (guard turns it 429)."""
    assert gpu_scheduler.try_acquire_gpu("job-1", 1024) is True
    assert gpu_scheduler.get_current_job()["job"] == "job-1"
    assert gpu_scheduler.try_acquire_gpu("job-2", 1024) is False
    # The refusal is logged with its reason.
    stages = [e["stage"] for e in gpu_scheduler.get_fallback_log()]
    assert "reserve-busy" in stages
    gpu_scheduler.release_gpu_slot()
    assert gpu_scheduler.try_acquire_gpu("job-2", 1024) is True
    gpu_scheduler.release_gpu_slot()


def test_run_heavy_job_blocks_second_job_until_first_finishes():
    """run_heavy_job holds the slot for its whole run (FIFO, one at a time)."""
    started = threading.Event()
    release_first = threading.Event()
    results = {}

    def _first():
        started.set()
        release_first.wait(timeout=5)
        return "first-done"

    def _run_first():
        results["first"] = gpu_scheduler.run_heavy_job(
            "first", vram_mb=1024, gpu_fn=_first, acquire_timeout_s=5
        )

    t = threading.Thread(target=_run_first, daemon=True)
    t.start()
    assert started.wait(timeout=5)

    # The second job cannot acquire while the first runs (short timeout).
    with pytest.raises(GPUBusyError):
        gpu_scheduler.run_heavy_job(
            "second", vram_mb=1024, gpu_fn=lambda: "x", acquire_timeout_s=0.2
        )
    release_first.set()
    t.join(timeout=5)
    assert results["first"] == "first-done"
    assert gpu_scheduler.get_current_job() is None


def test_vram_request_over_budget_is_refused():
    """Request + 800MB headroom over GPU_MAX_VRAM_MB -> refused, logged."""
    assert gpu_scheduler.vram_fits(7168) is False  # 7168 + 800 > 7168
    assert gpu_scheduler.vram_fits(6000) is True   # 6000 + 800 <= 7168
    assert gpu_scheduler.try_acquire_gpu("too-big", 7168) is False
    with pytest.raises(GPURefusedError):
        gpu_scheduler.run_heavy_job(
            "too-big", vram_mb=7168, gpu_fn=lambda: "x"
        )
    reasons = [e["reason"] for e in gpu_scheduler.get_fallback_log()]
    assert any("headroom" in r for r in reasons)


def test_oom_falls_back_to_cpu_and_logs_reason():
    """GPU OOM -> CPU fallback runs, fallback log names the reason."""
    def _gpu():
        raise RuntimeError("CUDA out of memory. Tried to allocate 2.00 GiB")

    result = gpu_scheduler.run_heavy_job(
        "oom-job",
        vram_mb=1024,
        gpu_fn=_gpu,
        cpu_fn=lambda: "cpu-result",
    )
    assert result == "cpu-result"
    log = gpu_scheduler.get_fallback_log()
    assert any(e["stage"] == "oom-gpu" for e in log)
    assert any(e["stage"] == "cpu-fallback" for e in log)
    assert gpu_scheduler.get_current_job() is None


def test_oom_retries_smaller_before_cpu():
    """OOM -> smaller retry succeeds -> CPU never runs."""
    calls = []

    def _gpu():
        calls.append("gpu")
        raise RuntimeError("CUDA out of memory")

    def _smaller():
        calls.append("smaller")
        return "smaller-result"

    result = gpu_scheduler.run_heavy_job(
        "oom-smaller-job",
        vram_mb=1024,
        gpu_fn=_gpu,
        smaller_fn=_smaller,
        cpu_fn=lambda: "cpu-result",
    )
    assert result == "smaller-result"
    assert calls == ["gpu", "smaller"]
    assert any(
        e["stage"] == "oom-gpu" for e in gpu_scheduler.get_fallback_log()
    )


def test_oom_with_no_fallback_reraises():
    """OOM with no CPU/cloud fallback -> the OOM propagates (loud, not silent)."""
    with pytest.raises(RuntimeError, match="out of memory"):
        gpu_scheduler.run_heavy_job(
            "oom-alone", vram_mb=1024,
            gpu_fn=lambda: (_ for _ in ()).throw(
                RuntimeError("CUDA out of memory")
            ),
        )


def test_cloud_fallback_needs_approval_and_env():
    """Cloud runs only when the job allows it AND ALLOW_CLOUD_FALLBACK=1."""
    def _gpu():
        raise RuntimeError("CUDA out of memory")

    # Job approved for cloud but env off -> cloud refused, OOM re-raised.
    with patch.dict(os.environ, {"ALLOW_CLOUD_FALLBACK": "0"}):
        with pytest.raises(RuntimeError, match="out of memory"):
            gpu_scheduler.run_heavy_job(
                "cloud-off",
                vram_mb=1024,
                gpu_fn=_gpu,
                allow_cloud=True,
                cloud_fn=lambda: "cloud-result",
            )
    stages = [e["stage"] for e in gpu_scheduler.get_fallback_log()]
    assert "cloud-refused" in stages

    # Env on + job approved -> cloud runs.
    with patch.dict(os.environ, {"ALLOW_CLOUD_FALLBACK": "1"}):
        result = gpu_scheduler.run_heavy_job(
            "cloud-on",
            vram_mb=1024,
            gpu_fn=_gpu,
            allow_cloud=True,
            cloud_fn=lambda: "cloud-result",
        )
    assert result == "cloud-result"

    # Env on but job NOT approved -> cloud never runs.
    with patch.dict(os.environ, {"ALLOW_CLOUD_FALLBACK": "1"}):
        with pytest.raises(RuntimeError, match="out of memory"):
            gpu_scheduler.run_heavy_job(
                "cloud-unapproved",
                vram_mb=1024,
                gpu_fn=_gpu,
                allow_cloud=False,
                cloud_fn=lambda: "cloud-result",
            )


def test_non_oom_error_propagates_immediately():
    """A non-OOM exception is a bug, not a fallback — it propagates."""
    with pytest.raises(ValueError, match="bad prompt"):
        gpu_scheduler.run_heavy_job(
            "bad-job",
            vram_mb=1024,
            gpu_fn=lambda: (_ for _ in ()).throw(ValueError("bad prompt")),
            cpu_fn=lambda: "cpu-result",
        )
    assert gpu_scheduler.get_fallback_log() == []


def test_empty_cache_called_between_jobs_with_mocked_torch():
    """empty_cache runs when a job finishes (mocked torch records it)."""
    fake_torch, fake_cuda = _fake_torch()
    with patch.dict(sys.modules, {"torch": fake_torch}):
        gpu_scheduler.run_heavy_job(
            "cache-job", vram_mb=1024, gpu_fn=lambda: "ok"
        )
        assert fake_cuda.empty_cache.call_count >= 1
        # And on a bare release too.
        gpu_scheduler.release_gpu_memory()
        assert fake_cuda.empty_cache.call_count >= 2


def test_release_gpu_memory_is_noop_without_torch():
    """No torch installed -> release_gpu_memory does nothing, never raises."""
    with patch.dict(sys.modules, {"torch": None}):
        gpu_scheduler.release_gpu_memory()  # must not raise
