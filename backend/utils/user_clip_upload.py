"""User-uploaded scene clips for the main video flow (issue #138).

Modelled on the sports pattern ``_save_uploaded_scene_clips``
(``routes/generate.py``) but parallel to it — the sports flow is not
touched. Each upload is validated (a readable video with a sane
duration) and optionally trimmed; a bad upload raises
``ClipUploadError`` with a clear message — it is never silently
dropped or replaced by stock. Local ffmpeg/ffprobe only: no provider
call, no spend, no render.
"""
from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

ALLOWED_SUFFIXES = {".mp4", ".mov", ".webm"}
MAX_UPLOAD_BYTES = 200 * 1024 * 1024
MIN_DURATION_S = 0.5
MAX_DURATION_S = 600.0
UPLOADS_SUBDIR = "user-uploads"


class ClipUploadError(ValueError):
    """A rejected upload; the message is shown to the user."""


def probe_video(path: Path) -> float:
    """Duration in seconds of a readable video, else ``ClipUploadError``."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_type:format=duration",
             "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30,
        )
        info = json.loads(out.stdout or "{}")
        has_video = bool(info.get("streams"))
        duration = float((info.get("format") or {}).get("duration") or 0)
    except Exception as exc:  # noqa: BLE001
        raise ClipUploadError(f"Uploaded file could not be read as a video ({exc}).") from exc
    if out.returncode != 0 or not has_video:
        raise ClipUploadError("Uploaded file is not a readable video.")
    return duration


def _check_duration(duration: float) -> None:
    if duration < MIN_DURATION_S:
        raise ClipUploadError(
            f"Uploaded clip is too short ({duration:.2f}s); minimum is {MIN_DURATION_S:.1f}s."
        )
    if duration > MAX_DURATION_S:
        raise ClipUploadError(
            f"Uploaded clip is too long ({duration:.0f}s); maximum is {MAX_DURATION_S:.0f}s."
        )


def store_scene_clip(
    *,
    root: Path,
    plan_id: str,
    scene_idx: int,
    filename: str,
    data: bytes,
    trim_start: float | None = None,
    trim_end: float | None = None,
) -> tuple[Path, float]:
    """Validate, save (and trim) one clip. Returns ``(path, duration_s)``.

    The file lands in ``<root>/user-uploads/<plan_id>/``. Trim is
    baked in at upload (re-encoded with ffmpeg), so the stored clip
    is exactly what the user approves.
    """
    suffix = Path(filename or "").suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise ClipUploadError("Uploaded clips must be MP4, MOV, or WebM.")
    if not data:
        raise ClipUploadError("Uploaded clip is empty.")
    if len(data) > MAX_UPLOAD_BYTES:
        raise ClipUploadError("Uploaded clip is too large (max 200 MB).")
    if trim_start is not None and trim_start < 0:
        raise ClipUploadError("Trim start cannot be negative.")
    if trim_end is not None and trim_start is not None and trim_end <= trim_start:
        raise ClipUploadError("Trim end must be after trim start.")

    target_dir = Path(root) / UPLOADS_SUBDIR / plan_id
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = f"scene{int(scene_idx)}_{uuid.uuid4().hex[:8]}"
    raw = target_dir / f"{stem}_raw{suffix}"
    raw.write_bytes(data)
    try:
        duration = probe_video(raw)
        _check_duration(duration)
        if trim_start is None and trim_end is None:
            final = target_dir / f"{stem}{suffix}"
            raw.replace(final)
            return final, duration
        start = trim_start or 0.0
        end = min(trim_end, duration) if trim_end is not None else duration
        if start >= duration:
            raise ClipUploadError(
                f"Trim start {start:.2f}s is past the end of the clip ({duration:.2f}s)."
            )
        final = target_dir / f"{stem}.mp4"
        proc = subprocess.run(
            ["ffmpeg", "-y", "-ss", f"{start}", "-to", f"{end}", "-i", str(raw),
             "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
             "-an", "-movflags", "+faststart", str(final)],
            capture_output=True, text=True, timeout=300,
        )
        if proc.returncode != 0 or not final.is_file():
            raise ClipUploadError("Could not trim the uploaded clip.")
        trimmed = probe_video(final)
        _check_duration(trimmed)
        raw.unlink(missing_ok=True)
        return final, trimmed
    except BaseException:
        raw.unlink(missing_ok=True)
        raise
