"""Gate 1 — GPU capability probe tests (Phase 3).

The probe is the single source of truth for "what hardware is here".
On this VM there is no GPU, no torch and no nvidia-smi, so the
snapshot must say ``available: False`` with a reason — and must never
raise. The probe paths are exercised with mocks (fake nvidia-smi
output, fake ffmpeg encoder lists, a fake torch module).
"""
from __future__ import annotations

import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils import gpu_capability  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.delenv("LOCAL_GPU_ENABLED", raising=False)
    monkeypatch.delenv("GPU_MAX_VRAM_MB", raising=False)
    gpu_capability.clear_capability_cache()
    yield
    gpu_capability.clear_capability_cache()


def test_no_gpu_machine_returns_available_false_with_reason():
    """This VM: no GPU, no torch — available False + a reason, no raise."""
    cap = gpu_capability.get_gpu_capability(force_refresh=True)
    assert cap["available"] is False
    assert cap["reason"], "a no-GPU snapshot must name the reason"
    assert cap["health"] == "no-gpu"
    assert cap["torch_cuda_available"] is False
    assert cap["gpu_model"] is None
    assert cap["gpu_max_vram_mb"] == 7168
    assert cap["gpu_headroom_mb"] == 800
    assert cap["cpu_count"] > 0
    assert cap["ram_total_mb"] is None or cap["ram_total_mb"] > 0


def test_capability_never_raises_when_probes_fail():
    """Every probe raising still yields a snapshot, never an exception."""
    with (
        patch.object(gpu_capability.shutil, "which", return_value=None),
        patch.object(
            gpu_capability.subprocess, "run", side_effect=OSError("boom")
        ),
        patch.dict(sys.modules, {"torch": None}),
    ):
        # torch=None in sys.modules makes `import torch` raise ImportError.
        cap = gpu_capability.get_gpu_capability(force_refresh=True)
    assert cap["available"] is False
    assert cap["reason"]


def test_local_gpu_enabled_off_forces_unavailable():
    """LOCAL_GPU_ENABLED=off disables the GPU even if one were present."""
    with patch.dict(os.environ, {"LOCAL_GPU_ENABLED": "off"}):
        cap = gpu_capability.get_gpu_capability(force_refresh=True)
    assert cap["available"] is False
    assert cap["health"] == "disabled"
    assert "off" in cap["reason"]


def test_local_gpu_enabled_on_without_gpu_is_no_gpu():
    """LOCAL_GPU_ENABLED=on with no CUDA GPU: False + a loud reason."""
    with patch.dict(os.environ, {"LOCAL_GPU_ENABLED": "on"}):
        cap = gpu_capability.get_gpu_capability(force_refresh=True)
    assert cap["available"] is False
    assert cap["health"] == "no-gpu"
    assert "on" in cap["reason"]


def _fake_run_factory(stdout: str, returncode: int = 0):
    def _fake_run(*args, **kwargs):
        from subprocess import CompletedProcess

        return CompletedProcess(args=args[0], returncode=returncode, stdout=stdout)
    return _fake_run


def test_nvenc_probe_detects_nvenc_encoder():
    """ffmpeg listing h264_nvenc -> nvenc_available True."""
    with patch.object(
        gpu_capability.subprocess,
        "run",
        _fake_run_factory(" Encoders:\n V..... h264_nvenc  NVIDIA NVENC H.264 encoder\n"),
    ):
        probe = gpu_capability._probe_nvenc()
    assert probe["ffmpeg_available"] is True
    assert probe["nvenc_available"] is True


def test_nvenc_probe_reports_absence():
    """ffmpeg without h264_nvenc -> nvenc_available False + reason."""
    with patch.object(
        gpu_capability.subprocess,
        "run",
        _fake_run_factory(" Encoders:\n V..... libx264  libx264 H.264 encoder\n"),
    ):
        probe = gpu_capability._probe_nvenc()
    assert probe["ffmpeg_available"] is True
    assert probe["nvenc_available"] is False
    assert "h264_nvenc" in probe["reason"]


def test_nvidia_smi_parsing():
    """A realistic nvidia-smi CSV row parses to model / VRAM / driver."""
    csv_out = "NVIDIA GeForce RTX 5070 Laptop GPU, 8188, 7900, 621.47\n"
    with (
        patch.object(gpu_capability.shutil, "which", return_value="/usr/bin/nvidia-smi"),
        patch.object(
            gpu_capability.subprocess, "run", _fake_run_factory(csv_out)
        ),
    ):
        probe = gpu_capability._probe_nvidia_smi()
    assert probe["found"] is True
    assert probe["model"] == "NVIDIA GeForce RTX 5070 Laptop GPU"
    assert probe["vram_total_mb"] == 8188
    assert probe["vram_free_mb"] == 7900
    assert probe["driver_version"] == "621.47"


def test_nvidia_smi_missing_is_not_found_with_reason():
    with patch.object(gpu_capability.shutil, "which", return_value=None):
        probe = gpu_capability._probe_nvidia_smi()
    assert probe["found"] is False
    assert probe["reason"]


def test_torch_probe_with_mocked_cuda_torch():
    """A fake torch with CUDA available -> installed + device + VRAM."""
    fake_cuda = types.SimpleNamespace(
        is_available=lambda: True,
        get_device_name=lambda idx: "NVIDIA GeForce RTX 5070 Laptop GPU",
        get_device_properties=lambda idx: types.SimpleNamespace(
            total_memory=8188 * 1024 * 1024
        ),
    )
    fake_torch = types.ModuleType("torch")
    fake_torch.__version__ = "2.9.1+cu128"
    fake_torch.cuda = fake_cuda
    with patch.dict(sys.modules, {"torch": fake_torch}):
        probe = gpu_capability._probe_torch()
    assert probe["installed"] is True
    assert probe["version"] == "2.9.1+cu128"
    assert probe["cuda_available"] is True
    assert probe["device_name"] == "NVIDIA GeForce RTX 5070 Laptop GPU"
    assert probe["vram_total_mb"] == 8188


def test_full_snapshot_with_mocked_gpu():
    """Mocked torch + nvidia-smi + NVENC -> available True, all fields set."""
    fake_cuda = types.SimpleNamespace(
        is_available=lambda: True,
        get_device_name=lambda idx: "NVIDIA GeForce RTX 5070 Laptop GPU",
        get_device_properties=lambda idx: types.SimpleNamespace(
            total_memory=8188 * 1024 * 1024
        ),
    )
    fake_torch = types.ModuleType("torch")
    fake_torch.__version__ = "2.9.1+cu128"
    fake_torch.cuda = fake_cuda

    def _fake_run(cmd, **kwargs):
        from subprocess import CompletedProcess

        if "nvidia-smi" in str(cmd[0]):
            out = "NVIDIA GeForce RTX 5070 Laptop GPU, 8188, 7900, 621.47\n"
        else:
            out = " V..... h264_nvenc  NVIDIA NVENC H.264 encoder\n"
        return CompletedProcess(args=cmd, returncode=0, stdout=out)

    with (
        patch.dict(sys.modules, {"torch": fake_torch}),
        patch.object(
            gpu_capability.shutil,
            "which",
            lambda name: f"/usr/bin/{name}",
        ),
        patch.object(gpu_capability.subprocess, "run", _fake_run),
    ):
        cap = gpu_capability.get_gpu_capability(force_refresh=True)
    assert cap["available"] is True
    assert cap["reason"] == ""
    assert cap["health"] == "ok"
    assert cap["gpu_model"] == "NVIDIA GeForce RTX 5070 Laptop GPU"
    assert cap["vram_total_mb"] == 8188
    assert cap["driver_version"] == "621.47"
    assert cap["torch_version"] == "2.9.1+cu128"
    assert cap["nvenc_available"] is True


def test_snapshot_is_cached_within_ttl():
    """A second call inside the TTL does not re-probe (same content)."""
    first = gpu_capability.get_gpu_capability(force_refresh=True)
    with patch.object(
        gpu_capability.subprocess,
        "run",
        side_effect=AssertionError("must not re-probe inside TTL"),
    ):
        second = gpu_capability.get_gpu_capability()
    assert second == first


# ── Gate 3 — whisper_device() ─────────────────────────────────────────────

def _fake_capability(*, cuda: bool) -> dict:
    """A capability snapshot shaped like get_gpu_capability()'s."""
    return {
        "available": cuda,
        "reason": "" if cuda else "no GPU: nvidia-smi not found on PATH",
        "enabled_mode": "auto",
        "health": "ok" if cuda else "no-gpu",
        "gpu_model": (
            "NVIDIA GeForce RTX 5070 Laptop GPU" if cuda else None
        ),
        "vram_total_mb": 8188 if cuda else None,
        "vram_free_mb": 7900 if cuda else None,
        "driver_version": "621.47" if cuda else None,
        "torch_version": "2.9.1+cu128" if cuda else None,
        "torch_cuda_available": cuda,
        "nvenc_available": cuda,
        "ffmpeg_available": True,
        "ram_total_mb": 16384,
        "ram_available_mb": 12000,
        "cpu_count": 16,
        "platform": "Windows",
        "gpu_max_vram_mb": 7168,
        "gpu_headroom_mb": 800,
    }


def test_whisper_device_cuda_when_available(monkeypatch):
    """Mocked CUDA snapshot -> "cuda" + a reason naming the GPU."""
    monkeypatch.setattr(
        gpu_capability,
        "get_gpu_capability",
        lambda **kwargs: _fake_capability(cuda=True),
    )
    result = gpu_capability.whisper_device()
    assert result["device"] == "cuda"
    assert "RTX 5070" in result["reason"]


def test_whisper_device_cpu_when_no_gpu(monkeypatch):
    """No-GPU snapshot -> "cpu" + a reason; never raises."""
    monkeypatch.setattr(
        gpu_capability,
        "get_gpu_capability",
        lambda **kwargs: _fake_capability(cuda=False),
    )
    result = gpu_capability.whisper_device()
    assert result["device"] == "cpu"
    assert result["reason"], "the cpu answer must name why"


def test_whisper_device_cpu_when_disabled_even_with_gpu(monkeypatch):
    """LOCAL_GPU_ENABLED=off -> "cpu" even with a GPU present."""
    monkeypatch.setenv("LOCAL_GPU_ENABLED", "off")
    monkeypatch.setattr(
        gpu_capability,
        "get_gpu_capability",
        lambda **kwargs: _fake_capability(cuda=True),
    )
    result = gpu_capability.whisper_device()
    assert result["device"] == "cpu"
    assert "off" in result["reason"]


def test_whisper_device_real_vm_is_cpu():
    """This VM (no GPU, no torch): the real probe says "cpu"."""
    result = gpu_capability.whisper_device()
    assert result["device"] == "cpu"
    assert result["reason"]
