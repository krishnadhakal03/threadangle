"""Gate 4 — NVENC encode tier (Phase 3).

Encoder selection (mocked capability probe — the probe is the unit
under test, not the hardware): NVENC listed + GPU present ->
``h264_nvenc``; NVENC absent -> ``libx264``; NVENC listed but NO
GPU/driver -> ``libx264`` (the live VM finding: this VM's ffmpeg
lists ``h264_nvenc`` yet a real encode fails with ``Cannot load
libcuda.so.1`` — listing alone must never select NVENC);
``VIDEO_ENCODER=cpu`` -> ``libx264`` even with NVENC present. The
real, unmocked capability on this VM is also asserted (libx264).

``validate_output``: a good file passes; a wrong-size file, a
silent file and a short file each fail with a NAMED reason. All
bad fixtures are built with real ffmpeg, so the failures are
genuine, not mocked.

Assembly (mocked encoder selection only — the encode itself is
real ffmpeg where the binary can do it): the ffmpeg command built
for a mocked-NVENC selection carries ``h264_nvenc`` + ``p4``/``cq``;
a mocked-NVENC assembly on this VM still produces a valid MP4 via
the existing libx264 fallback — the fallback is asserted, never a
claimed NVENC encode.

Worker wiring: a validation failure after assembly marks the plan
``failed`` with the ffprobe reason on ``ShotPlan.error_message``
(Gate 1 column) — never a silently broken MP4 marked done.

No model is downloaded by any test in this file; no network is
used (real ffmpeg/ffprobe subprocesses only, which are local).
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils import video_encoder  # noqa: E402
from utils.video_encoder import get_encoder, validate_output  # noqa: E402

NVENC_CAPABILITY = {
    "available": True,
    "nvenc_available": True,
    "torch_cuda_available": True,
    "gpu_model": "NVIDIA GeForce RTX 5070 Laptop GPU",
    "ffmpeg_available": True,
}
NO_NVENC_CAPABILITY = {
    "available": False,
    "nvenc_available": False,
    "torch_cuda_available": False,
    "gpu_model": None,
    "ffmpeg_available": True,
}
# This VM's real shape: ffmpeg lists h264_nvenc, no driver/GPU.
LISTED_BUT_NO_GPU_CAPABILITY = {
    "available": False,
    "nvenc_available": True,
    "torch_cuda_available": False,
    "gpu_model": None,
    "ffmpeg_available": True,
}


def _fake_capability(capability):
    def _fake():
        return dict(capability)

    return _fake


# ── Encoder selection ─────────────────────────────────────────────────

def test_nvenc_present_and_gpu_present_selects_nvenc(monkeypatch):
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NVENC_CAPABILITY),
    )
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder() == (
        "h264_nvenc",
        ["-preset", "p4", "-cq", "23", "-pix_fmt", "yuv420p"],
    )


def test_nvenc_absent_selects_libx264(monkeypatch):
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NO_NVENC_CAPABILITY),
    )
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder() == (
        "libx264",
        ["-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p"],
    )


def test_nvenc_listed_but_no_gpu_selects_libx264(monkeypatch):
    """The live VM finding: ``ffmpeg -encoders`` lists h264_nvenc
    here, but a real encode fails (``Cannot load libcuda.so.1``).
    Listing alone must never select NVENC."""
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(LISTED_BUT_NO_GPU_CAPABILITY),
    )
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder()[0] == "libx264"


def test_real_vm_capability_selects_libx264():
    """Unmocked: this VM has no GPU/driver, so the real probe must
    select libx264 even though its ffmpeg lists h264_nvenc."""
    assert get_encoder()[0] == "libx264"


def test_video_encoder_cpu_forces_libx264_even_with_nvenc(monkeypatch):
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NVENC_CAPABILITY),
    )
    monkeypatch.setenv("VIDEO_ENCODER", "cpu")
    assert get_encoder()[0] == "libx264"


def test_capability_probe_failure_degrades_to_libx264(monkeypatch):
    def _boom():
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(video_encoder, "get_gpu_capability", _boom)
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder()[0] == "libx264"


def test_quality_param_flows_to_crf_and_cq(monkeypatch):
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NVENC_CAPABILITY),
    )
    monkeypatch.delenv("VIDEO_ENCODER", raising=False)
    assert get_encoder(quality="20") == (
        "h264_nvenc",
        ["-preset", "p4", "-cq", "20", "-pix_fmt", "yuv420p"],
    )
    monkeypatch.setattr(
        video_encoder,
        "get_gpu_capability",
        _fake_capability(NO_NVENC_CAPABILITY),
    )
    assert get_encoder(quality="20") == (
        "libx264",
        ["-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p"],
    )


# ── validate_output fixtures (real ffmpeg) ────────────────────────────

def _make_video(path: Path, *, duration: float, size: str,
                with_audio: bool = True) -> Path:
    cmd = [
        "ffmpeg", "-y", "-f", "lavfi",
        "-i", f"color=c=0xE8E8E8:s={size}:r=30:d={duration}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    cmd += [
        "-c:v", "libx264", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart",
    ]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += [str(path)]
    subprocess.run(
        cmd, check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def test_validate_output_passes_good_file(tmp_path):
    good = _make_video(
        tmp_path / "good.mp4", duration=6.0, size="1080x1920"
    )
    result = validate_output(good, expected_duration_s=6.0)
    assert result["ok"] is True, result
    assert result["reason"] == "ok"
    assert result["details"]["width"] == 1080
    assert result["details"]["height"] == 1920
    assert result["details"]["has_audio"] is True


def test_validate_output_passes_without_planned_duration(tmp_path):
    good = _make_video(
        tmp_path / "good.mp4", duration=6.0, size="1080x1920"
    )
    assert validate_output(good)["ok"] is True


def test_validate_output_passes_duration_within_tolerance(tmp_path):
    # 5.8s vs 6.0s planned: inside ±0.5s.
    good = _make_video(
        tmp_path / "good.mp4", duration=5.8, size="1080x1920"
    )
    assert validate_output(good, expected_duration_s=6.0)["ok"] is True


def test_validate_output_fails_wrong_size_with_named_reason(tmp_path):
    wrong = _make_video(
        tmp_path / "wrong.mp4", duration=6.0, size="1280x720"
    )
    result = validate_output(wrong, expected_duration_s=6.0)
    assert result["ok"] is False
    assert "wrong resolution 1280x720" in result["reason"], result
    assert "1080x1920" in result["reason"]


def test_validate_output_fails_silent_file_with_named_reason(tmp_path):
    silent = _make_video(
        tmp_path / "silent.mp4", duration=6.0, size="1080x1920",
        with_audio=False,
    )
    result = validate_output(silent, expected_duration_s=6.0)
    assert result["ok"] is False
    assert result["reason"] == "no audio stream in output", result


def test_validate_output_fails_short_file_with_named_reason(tmp_path):
    short = _make_video(
        tmp_path / "short.mp4", duration=3.0, size="1080x1920"
    )
    result = validate_output(short, expected_duration_s=6.0)
    assert result["ok"] is False
    assert "differs from planned 6.00s" in result["reason"], result
    assert "3.00s" in result["reason"]


def test_validate_output_fails_just_outside_tolerance(tmp_path):
    # 5.4s vs 6.0s planned: 0.6s out, just past the ±0.5s bar.
    short = _make_video(
        tmp_path / "edge.mp4", duration=5.4, size="1080x1920"
    )
    result = validate_output(short, expected_duration_s=6.0)
    assert result["ok"] is False
    assert "differs from planned" in result["reason"], result


def test_validate_output_fails_missing_file(tmp_path):
    result = validate_output(tmp_path / "does-not-exist.mp4", 6.0)
    assert result["ok"] is False
    assert "missing" in result["reason"], result
