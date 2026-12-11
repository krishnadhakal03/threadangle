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
# Duration validation is a GROSS-mismatch guard only (L2 fix, user
# decision Dec 5: ±1.5s): the assembled video routinely drifts a
# fraction of a second from planned (TTS narration runs longer than
# the estimate — L2 assembled 30.72s vs 30.02s planned) and a good
# render must not fail on that. Sub-second drift is removed
# beforehand by normalize_output_duration(); this tolerance only
# catches a render that is seconds off plan.
DEFAULT_DURATION_TOLERANCE_S = 1.5
# Proportional share of the planned duration (#163): provider pace
# differs a few percent from the calibrated rate (gTTS ~7% slower), so a
# flat 1.5s trips on ~30s plans. Matches the calibration module's ±10%
# live standard. Caption sync uses real Whisper word timings, so total
# drift at this scale is not a sync defect; gross mismatch still fails.
DURATION_TOLERANCE_FRACTION = 0.10


def duration_tolerance_s(planned_s: float | None) -> float:
    """Single shared T2 / validate_output tolerance:
    ``max(1.5s, 10% of planned)``."""
    planned = float(planned_s or 0.0)
    return max(DEFAULT_DURATION_TOLERANCE_S, DURATION_TOLERANCE_FRACTION * planned)

# Largest drift normalize_output_duration will trim/pad away. Anything
# larger is left untouched so validate_output can fail it visibly.
# Same bar as the validation tolerance above: one number, ±1.5s.
MAX_DURATION_NORMALIZE_S = 1.5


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
    tolerance_s: float | None = None,
) -> dict:
    """Validate an assembled MP4 before it may be marked complete.

    Checks (ffprobe): the file exists and is readable, the video
    stream is exactly 1080x1920, an audio stream is present, and —
    when ``expected_duration_s`` is given — the duration is within
    ``tolerance_s`` of planned (default ``max(1.5s, 10% of planned)``).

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
        if tolerance_s is None:
            tolerance_s = duration_tolerance_s(expected)
        details["tolerance_s"] = float(tolerance_s)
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


def normalize_output_duration(
    path: str | Path,
    target_s: float,
    *,
    max_adjust_s: float = MAX_DURATION_NORMALIZE_S,
) -> dict:
    """Trim/pad an assembled MP4 to the planned duration (L2 fix).

    Assembly drift is normal: the narration audio usually runs a little
    longer than the estimate, so the muxed file ends up a fraction of a
    second over plan. Before this fix the render then FAILED validation
    on that sub-second drift (L2: 30.72s vs 30.02s planned, 0.70s over
    a ±0.50s tolerance) even though the video was good.

    * drift within 0.05s: no-op.
    * over plan by <= ``max_adjust_s``: stream-copy trim (``-t`` + ``-c
      copy`` — packet-accurate, no re-encode).
    * under plan by <= ``max_adjust_s``: pad by cloning the last video
      frame (``tpad``) and padding the audio (``apad``) — a re-encode,
      so only used for small gaps.
    * drift larger than ``max_adjust_s`` either way: left untouched so
      ``validate_output`` can fail it visibly as a gross mismatch.

    The file is replaced in place (via a temp file + ``os.replace``)
    only when the adjusted file probes within 0.5s of target.
    Returns ``{"adjusted": bool, "duration_s": float, "reason": str}``.
    Never raises.
    """
    path = str(path)
    try:
        target = float(target_s)
    except (TypeError, ValueError):
        return {
            "adjusted": False,
            "duration_s": 0.0,
            "reason": f"invalid target duration: {target_s!r}",
        }
    if target <= 0:
        return {
            "adjusted": False,
            "duration_s": 0.0,
            "reason": f"invalid target duration: {target_s!r}",
        }
    probe = _ffprobe_json(path)
    if probe is None:
        return {
            "adjusted": False,
            "duration_s": 0.0,
            "reason": f"ffprobe could not read output: {path}",
        }
    try:
        duration = float((probe.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        return {
            "adjusted": False,
            "duration_s": duration,
            "reason": f"output has no duration: {path}",
        }
    drift = duration - target
    if abs(drift) <= 0.05:
        return {
            "adjusted": False,
            "duration_s": duration,
            "reason": "within 0.05s of planned — no adjustment",
        }
    if abs(drift) > float(max_adjust_s):
        return {
            "adjusted": False,
            "duration_s": duration,
            "reason": (
                f"drift {drift:+.2f}s exceeds normalize window "
                f"±{float(max_adjust_s):.2f}s — leaving as-is"
            ),
        }
    tmp = str(Path(path).with_suffix(".norm.mp4"))
    try:
        if drift > 0:
            cmd = [
                "ffmpeg", "-y",
                "-i", path,
                "-t", f"{target:.3f}",
                "-c", "copy",
                "-movflags", "+faststart",
                tmp,
            ]
        else:
            gap = -drift
            codec, encoder_args = get_encoder(quality=DEFAULT_QUALITY)
            cmd = [
                "ffmpeg", "-y",
                "-i", path,
                "-vf", f"tpad=stop_mode=clone:stop_duration={gap:.3f}",
                "-af", f"apad=whole_dur={target:.3f}",
                "-t", f"{target:.3f}",
                "-c:v", codec, *encoder_args,
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart",
                tmp,
            ]
        subprocess.run(
            cmd, check=True, timeout=600,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        adjusted_probe = _ffprobe_json(tmp)
        if adjusted_probe is None:
            return {
                "adjusted": False,
                "duration_s": duration,
                "reason": "adjusted file could not be probed — keeping original",
            }
        try:
            new_duration = float(
                (adjusted_probe.get("format") or {}).get("duration") or 0.0
            )
        except (TypeError, ValueError):
            new_duration = 0.0
        if abs(new_duration - target) > 0.5:
            return {
                "adjusted": False,
                "duration_s": duration,
                "reason": (
                    f"adjustment landed at {new_duration:.2f}s, still "
                    f"over 0.5s from planned {target:.2f}s — keeping original"
                ),
            }
        import os as _os

        _os.replace(tmp, path)
        return {
            "adjusted": True,
            "duration_s": new_duration,
            "reason": (
                f"trimmed/padded {duration:.2f}s -> {new_duration:.2f}s "
                f"(planned {target:.2f}s)"
            ),
        }
    except Exception as exc:  # noqa: BLE001 — never fail the render here
        try:
            Path(tmp).unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 — best effort cleanup
            pass
        return {
            "adjusted": False,
            "duration_s": duration,
            "reason": f"normalization failed ({exc}) — keeping original",
        }
