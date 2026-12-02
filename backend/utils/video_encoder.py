"""Phase 3, Gate 4 — NVENC encode tier.

Hardware encode where it exists, libx264 where it doesn't — same
output contract (1080x1920, yuv420p, faststart), validated before a
video is marked complete.

Encoder selection (``get_encoder``)
-----------------------------------
``h264_nvenc`` is selected only when it can actually open:

1. ffmpeg lists ``h264_nvenc`` in ``ffmpeg -encoders`` (via the
   cached ``gpu_capability`` snapshot — never re-probed per call),
   AND
2. an NVIDIA GPU/driver is actually present (the capability
   snapshot's ``gpu_model`` — from ``nvidia-smi`` or torch CUDA).

Condition 2 is load-bearing and was verified live on this VM
(Dec 2, 2026): this VM's ffmpeg DOES list ``h264_nvenc``, but a
real NVENC encode fails with ``Cannot load libcuda.so.1`` — there
is no NVIDIA driver here. The plan's literal probe (condition 1
alone) would therefore select an encoder that cannot open on any
GPU-less machine whose ffmpeg was built with NVENC, and every
render would fail over to the MoviePy fallback. "NVENC is
available" means the encoder can open, not just that it is listed.

``VIDEO_ENCODER=cpu`` forces libx264 even when NVENC is usable
(any other value, including the default ``auto``, means "NVENC
when usable"). A probe failure degrades to libx264 — ``get_encoder``
never raises.

Quality: ``quality`` is the CRF (libx264) / CQ (NVENC) value,
default ``"23"`` (the plan's value). Call sites pass their existing
quality so the CPU path's output is unchanged by this gate
(``_ffmpeg_image_to_mp4`` keeps 20, ``assemble_video_ffmpeg``
keeps its ``VIDEO_FFMPEG_CRF`` env value, default 21).

Output validation (``validate_output``)
---------------------------------------
ffprobe checks, before a video may be marked complete:

* the file exists and ffprobe can read it;
* exactly 1080x1920 video;
* an audio stream is present (a silent MP4 is a broken Short);
* when a planned duration is given, the duration is within
  +/-0.5s of it.

Returns ``{"ok": bool, "reason": str, "details": dict}`` — never
raises, so a validation failure is a value the caller records,
never a crash. A failed validation never marks the video complete
(see ``shot_plan_render`` — it marks the plan ``failed`` with the
ffprobe reason).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

from utils.gpu_capability import get_gpu_capability

logger = logging.getLogger("threadangle.video_encoder")

NVENC_CODEC = "h264_nvenc"
CPU_CODEC = "libx264"
DEFAULT_QUALITY = "23"

EXPECTED_WIDTH = 1080
EXPECTED_HEIGHT = 1920
DEFAULT_DURATION_TOLERANCE_S = 0.5


def _video_encoder_mode() -> str:
    """``VIDEO_ENCODER``: ``auto`` (default) or ``cpu`` (force libx264)."""
    return str(os.getenv("VIDEO_ENCODER", "auto") or "auto").strip().lower()


def _nvenc_usable() -> tuple[bool, str]:
    """Is NVENC actually usable on this machine?

    Returns ``(True, reason)`` only when ffmpeg lists ``h264_nvenc``
    AND an NVIDIA GPU/driver is present (``gpu_model`` from
    ``nvidia-smi`` or torch CUDA). Never raises — a probe failure
    means "not usable" with the reason, never a crash in the render
    path.
    """
    try:
        cap = get_gpu_capability()
    except Exception as exc:  # noqa: BLE001 — probe must degrade, not raise
        return False, f"capability probe failed: {exc}"
    if not cap.get("nvenc_available"):
        return False, "ffmpeg has no h264_nvenc encoder"
    gpu_model = cap.get("gpu_model")
    if not gpu_model:
        return (
            False,
            "ffmpeg lists h264_nvenc but no NVIDIA GPU/driver was "
            "found (nvidia-smi / torch CUDA absent) — NVENC cannot "
            "open without libcuda",
        )
    return True, f"NVENC available: {gpu_model}"


def get_encoder(quality: str | None = None) -> tuple[str, list[str]]:
    """Pick the video encoder for this machine.

    Returns ``(codec, ffmpeg_args)`` — the args are the codec's
    preset + quality + pixel format, to be spliced into the ffmpeg
    command after ``-c:v <codec>``::

        ("h264_nvenc", ["-preset", "p4", "-cq", "23",
                        "-pix_fmt", "yuv420p"])
        ("libx264",    ["-preset", "veryfast", "-crf", "23",
                        "-pix_fmt", "yuv420p"])

    ``quality`` overrides the ``"23"`` default (CRF for libx264, CQ
    for NVENC — the same quality scale, so a call site keeps its
    existing value). ``VIDEO_ENCODER=cpu`` forces libx264. Never
    raises.
    """
    q = str(quality if quality is not None else DEFAULT_QUALITY)
    cpu = (CPU_CODEC, ["-preset", "veryfast", "-crf", q, "-pix_fmt", "yuv420p"])
    if _video_encoder_mode() == "cpu":
        logger.debug("[ENCODER] VIDEO_ENCODER=cpu — forcing libx264")
        return cpu
    usable, reason = _nvenc_usable()
    if usable:
        logger.debug("[ENCODER] using h264_nvenc (%s)", reason)
        return (
            NVENC_CODEC,
            ["-preset", "p4", "-cq", q, "-pix_fmt", "yuv420p"],
        )
    logger.debug("[ENCODER] NVENC not usable (%s) — using libx264", reason)
    return cpu


def _ffprobe_json(path: str) -> dict | None:
    """ffprobe streams + format duration as a dict, or ``None`` when
    the file cannot be probed."""
    try:
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_entries",
                "stream=codec_type,width,height",
                "-show_entries",
                "format=duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 — timeout / missing binary
        logger.debug("[ENCODER] ffprobe failed to run on %s: %s", path, exc)
        return None
    if out.returncode != 0:
        logger.debug(
            "[ENCODER] ffprobe exited %s on %s: %s",
            out.returncode,
            path,
            (out.stderr or "").strip()[:200],
        )
        return None
    try:
        return json.loads(out.stdout or "{}")
    except ValueError:
        return None


def validate_output(
    path: str | Path,
    expected_duration_s: float | None = None,
    *,
    tolerance_s: float = DEFAULT_DURATION_TOLERANCE_S,
) -> dict:
    """Validate an assembled MP4 before it may be marked complete.

    Checks (ffprobe): the file exists and is readable, the video
    stream is exactly 1080x1920, an audio stream is present, and —
    when ``expected_duration_s`` is given — the duration is within
    ``tolerance_s`` (default +/-0.5s) of planned.

    Returns ``{"ok": bool, "reason": str, "details": dict}`` where
    ``reason`` is ``"ok"`` on pass and names the failure otherwise
    (``"wrong resolution ..."``, ``"no audio stream"``,
    ``"duration ... differs from planned ..."``, ...). Never raises.
    """
    path = str(path)
    details: dict = {"path": path}
    if not path or not Path(path).is_file():
        return {
            "ok": False,
            "reason": f"output file missing: {path}",
            "details": details,
        }
    probe = _ffprobe_json(path)
    if probe is None:
        return {
            "ok": False,
            "reason": f"ffprobe could not read output: {path}",
            "details": details,
        }
    streams = probe.get("streams") or []
    video = next(
        (s for s in streams if s.get("codec_type") == "video"), None
    )
    if video is None:
        return {
            "ok": False,
            "reason": "no video stream in output",
            "details": details,
        }
    width = video.get("width")
    height = video.get("height")
    details.update(
        {
            "width": width,
            "height": height,
            "video_codec": video.get("codec_name"),
            "has_audio": any(
                s.get("codec_type") == "audio" for s in streams
            ),
        }
    )
    if width != EXPECTED_WIDTH or height != EXPECTED_HEIGHT:
        return {
            "ok": False,
            "reason": (
                f"wrong resolution {width}x{height}, "
                f"expected {EXPECTED_WIDTH}x{EXPECTED_HEIGHT}"
            ),
            "details": details,
        }
    if not details["has_audio"]:
        return {
            "ok": False,
            "reason": "no audio stream in output",
            "details": details,
        }
    try:
        duration = float((probe.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    details["duration_s"] = duration
    if expected_duration_s is not None and float(expected_duration_s) > 0:
        expected = float(expected_duration_s)
        if abs(duration - expected) > float(tolerance_s):
            return {
                "ok": False,
                "reason": (
                    f"duration {duration:.2f}s differs from planned "
                    f"{expected:.2f}s by {abs(duration - expected):.2f}s "
                    f"(tolerance ±{tolerance_s:.2f}s)"
                ),
                "details": details,
            }
    return {"ok": True, "reason": "ok", "details": details}
