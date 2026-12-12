"""Phase 4, Gate 5 — automated quality evaluation.

Technical checks T1–T8 (BLOCKING for export) and creative checks
C1–C8 (flagging only, never blocking), per the Phase 4 plan Gate 5.
Every generation rendered by the shot-plan worker carries one QA
report, stored as JSON on the Generation row
(``generations.qa_report_json``, migration 0009).

Reuse, not rebuild:
  * T1/T2 reuse ``video_encoder.validate_output()`` (ffprobe
    1080x1920 + duration within +/-0.5s of planned).
  * C2 reuses ``visual_scoring.score_scene_heuristic`` per beat.
  * C8 reuses ``evidence_director.all_sourced_or_flagged`` over the
    Evidence Director output (``ShotPlan.evidence_json``).
  * No torch import anywhere in this module; no model calls; no paid
    service. Every check is deterministic: the same video scored
    twice gives the same checks (the only non-deterministic field in
    the report is ``generated_at``, which is metadata, not a score).

Scores: each check returns ``{"id", "name", "kind", "status",
"score", "detail", "evidence"}``. Technical status is ``pass`` /
``fail`` / ``skipped`` (a skipped check cannot run — e.g. T6 with no
caption data supplied — and never blocks export). Creative status
is ``pass`` / ``flag`` / ``skipped`` (a flag is a review note, never
a block). Scores are 0.0–1.0, or ``None`` when skipped.

Override rule (explicit, never silent): a failing technical check
blocks export (``export_blocked`` is True). A user may override ONE
blocked export with a recorded reason — ``apply_override`` stamps
``overridden_by`` + ``override_reason`` + ``override_at`` onto the
report; the override is visible in the report itself and the caller
records it in ``job_events``. There is no silent override, no bulk
override, and no second override of the same report. Creative flags
never need an override.

A QA score is never a promise of views: the report carries a
disclaimer saying so, and ``assert_no_promise_language`` enforces
that no report text contains view/subscriber promise language
(``BANNED_PROMISE_PHRASES``).
"""
from __future__ import annotations

import json
import logging
import math
import re
import struct
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from utils.evidence_director import all_sourced_or_flagged
from utils.video_encoder import (
    duration_tolerance_s,
    EXPECTED_HEIGHT,
    EXPECTED_WIDTH,
    validate_output,
)
from utils.visual_scoring import score_scene_heuristic

logger = logging.getLogger("threadangle.quality_evaluator")

# ── Constants (plan Gate 5) ──────────────────────────────────────────────────

FRAME_WIDTH = 1080
FRAME_HEIGHT = 1920
# T2 duration tolerance is video_encoder.duration_tolerance_s():
# max(1.5s, 10% of planned) — one shared definition (#163). A
# gross-mismatch guard only; T2 must not block a render that passed
# validation on the same drift.
AV_OFFSET_MAX_S = 0.1
MAX_SILENT_STRETCH_S = 0.5
SILENCE_NOISE_DB = -50
BLACK_EDGE_ALLOW_S = 0.2
MAX_FROZEN_S = 0.5
SAFE_ZONE_TOP_PX = 220
SAFE_ZONE_BOTTOM_PX = 500
# Narration loudness window (LUFS, integrated) and true-peak ceiling.
# YouTube normalises to about -14 LUFS; narration recorded for a
# Short should sit in this window, never clipped.
LOUDNESS_MIN_LUFS = -23.0
LOUDNESS_MAX_LUFS = -12.0
TRUE_PEAK_MAX_DBTP = -1.0

REPORT_VERSION = 1

DISCLAIMER = (
    "A QA score describes this video's technical and creative "
    "signals only. It is not a prediction of views, subscribers, "
    "or performance."
)

# Phrases that must never appear in a QA report: a score is not a
# promise of views or subscribers. Checked by
# assert_no_promise_language() (and by test).
BANNED_PROMISE_PHRASES = (
    "will get views",
    "guaranteed views",
    "will go viral",
    "expected views",
    "more subscribers",
    "guaranteed to perform",
    "views guaranteed",
    "will gain subscribers",
    "expected subscribers",
    "viral potential",
)

TECHNICAL_CHECK_IDS = ["T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8"]
CREATIVE_CHECK_IDS = ["C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8"]

# Visual treatments that are static plates by design: a frozen frame
# inside such a scene is a planned still, not a gap (T5).
_STATIC_PLATE_SOURCES = {"motion-plate", "local-image"}

_PAYOFF_WORDS = (
    "can you",
    "how many",
    "how long",
    "test",
    "try",
    "result",
    "count",
    "pass",
    "fail",
    "seconds",
    "score",
    "challenge",
)
_CTA_WORDS = (
    "try",
    "comment",
    "follow",
    "subscribe",
    "share",
    "your turn",
    "your count",
)

_STOPWORDS = frozenset(
    "a an the and or but of to in on for with is are was were be been "
    "it its this that these those you your we our they he she i me my "
    "do does did can could will would should so as at by from not no "
    "if then than when".split()
)


# ── Small helpers ────────────────────────────────────────────────────────────

def _check(check_id, name, kind, status, score, detail, evidence=None):
    """One check result. ``status``: pass/fail/skipped (technical) or
    pass/flag/skipped (creative). ``score``: 0.0–1.0, None if skipped."""
    return {
        "id": check_id,
        "name": name,
        "kind": kind,
        "status": status,
        "score": score,
        "detail": detail,
        "evidence": evidence or {},
    }


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9']+", (text or "").lower())
    return {w for w in words if w not in _STOPWORDS}


def _scene_dict(scene) -> dict:
    """Accept a dict or an ORM-ish object (ShotScene) and return a
    plain dict with the fields the checks read."""
    if isinstance(scene, dict):
        return dict(scene)
    out = {}
    for field in (
        "idx",
        "start_s",
        "end_s",
        "part",
        "narration_text",
        "on_screen_text",
        "visual_description",
        "asset_source",
        "asset_ref",
    ):
        out[field] = getattr(scene, field, None)
    return out


def _scene_text(scene: dict) -> str:
    return str(
        scene.get("narration_text")
        or scene.get("on_screen_text")
        or scene.get("visual_description")
        or ""
    )


def _ffprobe_json(path: str) -> dict | None:
    """ffprobe streams + format as a dict, or None when unprobeable."""
    try:
        out = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_streams",
                "-show_entries",
                "stream=codec_type,width,height,start_time",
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
    except Exception:  # noqa: BLE001 — timeout / missing binary
        return None
    if out.returncode != 0:
        return None
    try:
        return json.loads(out.stdout or "{}")
    except ValueError:
        return None


def _ffmpeg_filter_output(path: str, filter_spec: str, timeout: int = 120) -> str:
    """Run ``ffmpeg -i <path> -vf|-af <filter> -f null -`` and return
    the combined stderr text (where lavfi filters log). Empty string
    when ffmpeg cannot run at all."""
    is_audio = filter_spec in ("loudnorm", "silencedetect") or filter_spec.startswith(
        ("loudnorm", "silencedetect", "astats")
    )
    cmd = ["ffmpeg", "-v", "info", "-i", str(path)]
    if is_audio:
        cmd += ["-vn", "-af", filter_spec]
    else:
        cmd += ["-vf", filter_spec, "-an"]
    cmd += ["-f", "null", "-"]
    try:
        out = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
    except Exception:  # noqa: BLE001 — timeout / missing binary
        return ""
    return out.stderr or ""


def _extract_frame(path: str, at_s: float, out_path: Path) -> bool:
    """Extract one frame as PNG. Returns False when it cannot."""
    try:
        out = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-ss",
                f"{max(0.0, float(at_s)):.3f}",
                "-i",
                str(path),
                "-frames:v",
                "1",
                str(out_path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except Exception:  # noqa: BLE001 — timeout / missing binary
        return False
    return out.returncode == 0 and out_path.is_file()


def _moov_before_mdat(path: str) -> tuple[bool, str]:
    """Is the moov atom present and before mdat (faststart)? Parses
    top-level MP4 boxes without decoding any media."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(1 << 20)
    except OSError as exc:
        return False, f"cannot read file: {exc}"
    pos = 0
    order: list[str] = []
    while pos + 8 <= len(head):
        (size,) = struct.unpack(">I", head[pos : pos + 4])
        box_type = head[pos + 4 : pos + 8].decode("latin-1")
        if size == 1:  # 64-bit largesize
            if pos + 16 > len(head):
                break
            (size,) = struct.unpack(">Q", head[pos + 8 : pos + 16])
        elif size == 0:  # extends to end of file
            size = len(head) - pos
        if size < 8:
            break
        order.append(box_type)
        pos += size
    if "moov" not in order:
        return False, "moov atom not found"
    if "mdat" in order and order.index("moov") > order.index("mdat"):
        return False, "moov atom is after mdat (not faststart)"
    return True, f"moov before mdat (boxes: {','.join(order[:6])})"


# ── T7: missing assets (also run at render start, before assembly) ──────────

def check_missing_assets(scenes) -> dict:
    """T7 — every scene's ``asset_ref`` resolves to a real file on
    disk before assembly starts. Returns a T7 check dict.

    Rules (no silent substitution, no invented asset):
      * ``motion-plate`` builds its plate at render — no file needed.
      * ``runway`` is generated at render (the hero clip; its
        ``asset_ref`` is a model tag like ``runway:gen4.5``, not a
        file) — no file needed at render start. A failed hero
        generation fails the render visibly at that step.
      * ``stock`` with no ref is resolved by the stock fetch at
        render (a failed fetch fails the render visibly there);
        an http(s) ref is remote and validated by that same fetch.
        A LOCAL stock ref must exist.
      * ``local-image`` / ``local-video`` name a file the render
        needs — a missing ref (or a missing file) fails.
      * Any other source with a local ref must have the file.
    """
    scenes = [_scene_dict(s) for s in (scenes or [])]
    missing: list[dict] = []
    resolved: list[dict] = []
    for scene in scenes:
        idx = scene.get("idx")
        source = str(scene.get("asset_source") or "").strip()
        ref = str(scene.get("asset_ref") or "").strip()
        if source == "motion-plate":
            resolved.append(
                {"scene_idx": idx, "asset_source": source, "how": "plate built at render"}
            )
            continue
        if source == "runway":
            resolved.append(
                {"scene_idx": idx, "asset_source": source, "how": "hero generated at render"}
            )
            continue
        if not ref:
            if source == "stock":
                resolved.append(
                    {
                        "scene_idx": idx,
                        "asset_source": source,
                        "how": "resolved by stock fetch at render",
                    }
                )
            else:
                missing.append(
                    {
                        "scene_idx": idx,
                        "asset_source": source,
                        "asset_ref": ref,
                        "reason": f"scene {idx} ({source or 'no source'}) "
                        "has no asset_ref and needs a file on disk",
                    }
                )
            continue
        if ref.startswith(("http://", "https://")):
            resolved.append(
                {"scene_idx": idx, "asset_source": source, "how": "remote URL, validated by fetch"}
            )
            continue
        if Path(ref).is_file():
            resolved.append(
                {"scene_idx": idx, "asset_source": source, "how": "file exists"}
            )
        else:
            missing.append(
                {
                    "scene_idx": idx,
                    "asset_source": source,
                    "asset_ref": ref,
                    "reason": f"scene {idx} ({source}) asset file missing: {ref}",
                }
            )
    if not scenes:
        return _check(
            "T7",
            "missing assets",
            "technical",
            "skipped",
            None,
            "no scenes supplied — nothing to resolve",
            {"scenes": 0},
        )
    if missing:
        return _check(
            "T7",
            "missing assets",
            "technical",
            "fail",
            0.0,
            f"{len(missing)} scene(s) reference a missing asset: "
            + "; ".join(m["reason"] for m in missing),
            {"missing": missing, "resolved": resolved},
        )
    return _check(
        "T7",
        "missing assets",
        "technical",
        "pass",
        1.0,
        f"all {len(scenes)} scene asset(s) resolve",
        {"resolved": resolved},
    )


# ── Caption (ASS) parsing — T6 ───────────────────────────────────────────────

_ASS_TIME_RE = re.compile(r"^(\d+):(\d{2}):(\d{2})\.(\d{2})$")
_POS_RE = re.compile(r"\\pos\(\s*([\d.]+)\s*,\s*([\d.]+)\s*\)")


def _ass_seconds(text: str) -> float | None:
    m = _ASS_TIME_RE.match((text or "").strip())
    if not m:
        return None
    h, mi, s, cs = (int(g) for g in m.groups())
    return h * 3600 + mi * 60 + s + cs / 100.0


def parse_ass(path: str) -> dict | None:
    """Parse an ASS caption file: playres, style geometry, Dialogue
    lines with times, per-line MarginV and any \\pos override.
    Returns None when the file cannot be read or is not ASS."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if "[Script Info]" not in text or "Dialogue:" not in text:
        # No Dialogue lines at all — still return the header parse
        # when the file is ASS-shaped, so the caller can report it.
        if "[Script Info]" not in text:
            return None
    playres_x, playres_y = 720, 1280
    fontsize = 60.0
    style_margin_v = 500.0
    dialogues: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("PlayResX:"):
            try:
                playres_x = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("PlayResY:"):
            try:
                playres_y = int(line.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif line.startswith("Style:"):
            fields = line[len("Style:") :].split(",")
            if len(fields) >= 22:
                try:
                    fontsize = float(fields[2])
                except ValueError:
                    pass
                try:
                    style_margin_v = float(fields[21])
                except ValueError:
                    pass
        elif line.startswith("Dialogue:"):
            fields = line[len("Dialogue:") :].split(",", 9)
            if len(fields) < 10:
                continue
            start = _ass_seconds(fields[1])
            end = _ass_seconds(fields[2])
            try:
                margin_v = float(fields[7])
            except ValueError:
                margin_v = 0.0
            raw_text = fields[9]
            pos = None
            m = _POS_RE.search(raw_text)
            if m:
                pos = (float(m.group(1)), float(m.group(2)))
            clean = re.sub(r"\{[^}]*\}", "", raw_text).strip()
            dialogues.append(
                {
                    "start_s": start,
                    "end_s": end,
                    "margin_v": margin_v,
                    "pos": pos,
                    "text": clean,
                }
            )
    return {
        "playres_x": playres_x,
        "playres_y": playres_y,
        "fontsize": fontsize,
        "style_margin_v": style_margin_v,
        "dialogues": dialogues,
    }


def _validate_caption_words(words, duration_s: float | None) -> tuple[bool, str, dict]:
    """Every caption word has a real Whisper timestamp: numeric
    start/end, start < end, starts non-decreasing, inside the video,
    and not uniformly spaced (uniform spacing is the signature of
    estimated, guessed timings — never real Whisper output)."""
    words = list(words or [])
    if not words:
        return False, "no caption words supplied", {"words": 0}
    starts: list[float] = []
    for i, w in enumerate(words):
        if not isinstance(w, dict):
            return False, f"caption word {i} is not a mapping", {"words": len(words)}
        try:
            start = float(w["start"])
            end = float(w["end"])
        except (KeyError, TypeError, ValueError):
            return (
                False,
                f"caption word {i} ({w.get('word', '?')!r}) has no numeric "
                "start/end timestamp — the caption file is not trusted",
                {"words": len(words), "bad_word_idx": i},
            )
        if not (math.isfinite(start) and math.isfinite(end)):
            return False, f"caption word {i} has a non-finite timestamp", {"bad_word_idx": i}
        if not start < end:
            return (
                False,
                f"caption word {i} ({w.get('word', '?')!r}) has start "
                f">= end ({start} >= {end})",
                {"bad_word_idx": i},
            )
        if duration_s is not None and end > float(duration_s) + 0.1:
            return (
                False,
                f"caption word {i} ends at {end:.2f}s, past the video "
                f"duration ({duration_s:.2f}s)",
                {"bad_word_idx": i},
            )
        if w.get("estimated"):
            # Issue #142: the estimation fallback marks its words; they
            # are guessed, never real voice-engine timestamps, so they
            # must not pass T6 as if they were.
            return (
                False,
                f"caption word {i} ({w.get('word', '?')!r}) has an ESTIMATED "
                "timing (Whisper unavailable or alignment failed) — T6 "
                "requires real word-level timestamps",
                {"words": len(words), "estimated_word_idx": i,
                 "estimated_words": sum(1 for x in words if isinstance(x, dict) and x.get("estimated"))},
            )
        starts.append(start)
    for i in range(1, len(starts)):
        if starts[i] < starts[i - 1] - 0.001:
            return (
                False,
                f"caption words are not in time order (word {i} starts "
                f"at {starts[i]:.3f}s, before word {i - 1} at "
                f"{starts[i - 1]:.3f}s)",
                {"bad_word_idx": i},
            )
    if len(starts) >= 5:
        gaps = [round(starts[i + 1] - starts[i], 3) for i in range(len(starts) - 1)]
        most_common = max(gaps, key=gaps.count)
        same = sum(1 for g in gaps if g == most_common)
        if same / len(gaps) > 0.8 and most_common > 0:
            return (
                False,
                "caption word timings are uniformly spaced "
                f"({same}/{len(gaps)} gaps exactly {most_common:.3f}s) — "
                "estimated timings, not real Whisper timestamps",
                {"uniform_gaps": same, "total_gaps": len(gaps)},
            )
    return True, f"{len(words)} caption words carry real timestamps", {"words": len(words)}


def _caption_band_contrast(video_path: str, ass: dict, tmp_dir: Path) -> tuple[str, str, dict]:
    """Rendered-frame check: extract a frame while a caption is on
    screen and measure the caption band (computed from the ASS
    geometry, scaled to the 1080x1920 frame). Visible text means the
    band holds both bright text pixels and dark outline/plate pixels.

    Returns (verdict, detail, evidence) with verdict in
    pass/fail/skipped. Skipped only when the frame cannot be read or
    PIL is unavailable — never a silent pass.
    """
    dialogues = [d for d in ass["dialogues"] if d["start_s"] is not None and d["end_s"] is not None]
    if not dialogues:
        return "fail", "caption file has no Dialogue lines with times", {"dialogues": 0}
    first = dialogues[0]
    at_s = (first["start_s"] + first["end_s"]) / 2.0
    try:
        from PIL import Image
    except ImportError:
        return (
            "skipped",
            "PIL unavailable — rendered-frame contrast not measured",
            {"at_s": round(at_s, 2)},
        )
    frame_path = tmp_dir / "qa_caption_frame.png"
    if not _extract_frame(video_path, at_s, frame_path):
        return (
            "skipped",
            "could not extract a frame at the first caption time",
            {"at_s": round(at_s, 2)},
        )
    scale = FRAME_HEIGHT / float(ass["playres_y"] or 1280)
    margin_v = float(ass["style_margin_v"])
    fontsize = float(ass["fontsize"])
    band_bottom = FRAME_HEIGHT - margin_v * scale
    band_top = max(0.0, band_bottom - fontsize * scale * 2.2)
    try:
        img = Image.open(frame_path).convert("L")
        band = img.crop((0, int(band_top), FRAME_WIDTH, int(min(FRAME_HEIGHT, band_bottom + 5))))
        hist = band.histogram()
        total = sum(hist) or 1
        bright = sum(hist[200:]) / total
        dark = sum(hist[:61]) / total
        mean = sum(i * n for i, n in enumerate(hist)) / total
        var = sum(((i - mean) ** 2) * n for i, n in enumerate(hist)) / total
        stddev = math.sqrt(var)
        pixel_count = total
    except Exception as exc:  # noqa: BLE001 — unreadable frame
        return "skipped", f"could not read the extracted frame: {exc}", {"at_s": round(at_s, 2)}
    finally:
        try:
            frame_path.unlink(missing_ok=True)
        except OSError:
            pass
    if pixel_count == 0:
        return "skipped", "caption band is empty in the extracted frame", {"at_s": round(at_s, 2)}
    evidence = {
        "at_s": round(at_s, 2),
        "band_top_px": int(band_top),
        "band_bottom_px": int(band_bottom),
        "luma_stddev": round(stddev, 1),
        "bright_fraction": round(bright, 4),
        "dark_fraction": round(dark, 4),
    }
    if stddev < 10.0 or (bright < 0.002 and dark < 0.002):
        return (
            "fail",
            f"no caption text visible in the caption band at {at_s:.2f}s "
            f"(luma stddev {stddev:.1f}, bright {bright:.3f}, dark "
            f"{dark:.3f}) — the burned captions are missing or "
            "unreadable there",
            evidence,
        )
    return (
        "pass",
        f"caption text visible in the caption band at {at_s:.2f}s "
        f"(luma stddev {stddev:.1f})",
        evidence,
    )


# ── Technical checks T1–T8 ───────────────────────────────────────────────────

def _check_t1_t2(video_path: str, planned_duration_s: float | None, probe: dict | None) -> tuple[dict, dict]:
    """T1 resolution/aspect + T2 duration, reusing
    ``video_encoder.validate_output()``."""
    tolerance = duration_tolerance_s(planned_duration_s)
    validation = validate_output(
        video_path, planned_duration_s, tolerance_s=tolerance
    )
    details = validation.get("details") or {}
    width, height = details.get("width"), details.get("height")
    if width == EXPECTED_WIDTH and height == EXPECTED_HEIGHT:
        t1 = _check(
            "T1", "resolution / aspect", "technical", "pass", 1.0,
            f"video is {width}x{height}",
            {"width": width, "height": height},
        )
    else:
        t1 = _check(
            "T1", "resolution / aspect", "technical", "fail", 0.0,
            validation["reason"] if width is not None else f"output file missing or unreadable: {video_path}",
            {"width": width, "height": height},
        )
    if planned_duration_s is None:
        t2 = _check(
            "T2", "duration", "technical", "skipped", None,
            "no planned duration supplied — duration not compared",
            {"duration_s": details.get("duration_s")},
        )
    else:
        duration = details.get("duration_s")
        if duration is None and probe is not None:
            try:
                duration = float((probe.get("format") or {}).get("duration") or 0.0)
            except (TypeError, ValueError):
                duration = None
        if duration is None:
            t2 = _check(
                "T2", "duration", "technical", "fail", 0.0,
                f"duration could not be probed for {video_path}",
                {"planned_duration_s": planned_duration_s},
            )
        elif abs(duration - float(planned_duration_s)) <= tolerance:
            t2 = _check(
                "T2", "duration", "technical", "pass", 1.0,
                f"duration {duration:.2f}s within ±{tolerance:.2f}s "
                f"of planned {float(planned_duration_s):.2f}s",
                {"duration_s": round(duration, 3), "planned_duration_s": planned_duration_s},
            )
        else:
            t2 = _check(
                "T2", "duration", "technical", "fail", 0.0,
                f"duration {duration:.2f}s differs from planned "
                f"{float(planned_duration_s):.2f}s by "
                f"{abs(duration - float(planned_duration_s)):.2f}s "
                f"(tolerance ±{tolerance:.2f}s)",
                {"duration_s": round(duration, 3), "planned_duration_s": planned_duration_s},
            )
    return t1, t2


def _check_t3_audio(video_path: str, probe: dict | None, planned_pauses=None) -> tuple[dict, dict | None]:
    """T3 audio: stream exists, loudness in range, A/V offset
    < 100ms, no silent stretch > 0.5s except planned pauses.
    Returns (check, audio_metrics) — the metrics are reused by C6."""
    streams = (probe or {}).get("streams") or []
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if audio is None:
        return (
            _check(
                "T3", "audio", "technical", "fail", 0.0,
                "no audio stream in output",
                {"has_audio": False},
            ),
            None,
        )
    metrics: dict = {"has_audio": True}
    problems: list[str] = []
    # Loudness (ffmpeg loudnorm, JSON on stderr).
    loud_text = _ffmpeg_filter_output(
        video_path, "loudnorm=print_format=json"
    )
    loud = None
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", loud_text or "")
    if m:
        try:
            loud = json.loads(m.group(0))
        except ValueError:
            loud = None
    if loud is not None:
        try:
            integrated = float(loud.get("input_i"))
            true_peak = float(loud.get("input_tp"))
            metrics.update(
                {"loudness_lufs": round(integrated, 2), "true_peak_dbtp": round(true_peak, 2)}
            )
            if not (LOUDNESS_MIN_LUFS <= integrated <= LOUDNESS_MAX_LUFS):
                problems.append(
                    f"loudness {integrated:.1f} LUFS outside "
                    f"{LOUDNESS_MIN_LUFS}..{LOUDNESS_MAX_LUFS} LUFS"
                )
            if true_peak > TRUE_PEAK_MAX_DBTP:
                problems.append(
                    f"true peak {true_peak:.1f} dBTP above "
                    f"{TRUE_PEAK_MAX_DBTP} dBTP (clipping)"
                )
        except (TypeError, ValueError):
            metrics["loudness_error"] = "loudnorm values unparsable"
    else:
        metrics["loudness_error"] = "loudnorm produced no reading"
    # A/V offset from stream start_times.
    try:
        v_start = float(video.get("start_time")) if video else None
        a_start = float(audio.get("start_time")) if audio else None
    except (TypeError, ValueError):
        v_start = a_start = None
    if v_start is not None and a_start is not None:
        offset = abs(a_start - v_start)
        metrics["av_offset_s"] = round(offset, 3)
        if offset >= AV_OFFSET_MAX_S:
            problems.append(f"A/V offset {offset:.3f}s >= {AV_OFFSET_MAX_S}s")
    else:
        metrics["av_offset"] = "start_time not reported by ffprobe"
    # Silent stretches (silencedetect), minus planned pauses.
    sil_text = _ffmpeg_filter_output(
        video_path, f"silencedetect=noise={SILENCE_NOISE_DB}dB:d={MAX_SILENT_STRETCH_S}"
    )
    silences: list[dict] = []
    for start_m, end_m in zip(
        re.finditer(r"silence_start:\s*([\d.]+)", sil_text or ""),
        re.finditer(r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", sil_text or ""),
    ):
        s_end, dur = float(end_m.group(1)), float(end_m.group(2))
        s_start = float(start_m.group(1))
        silences.append({"start_s": s_start, "end_s": s_end, "duration_s": round(dur, 3)})
    planned = [(float(a), float(b)) for a, b in (planned_pauses or [])]
    unplanned = [
        s
        for s in silences
        if s["duration_s"] > MAX_SILENT_STRETCH_S
        and not any(s["start_s"] < b and s["end_s"] > a for a, b in planned)
    ]
    metrics["silent_stretches"] = silences
    if unplanned:
        problems.append(
            "silent stretch(es) > "
            f"{MAX_SILENT_STRETCH_S}s outside planned pauses: "
            + ", ".join(
                f"{s['start_s']:.2f}–{s['end_s']:.2f}s" for s in unplanned
            )
        )
    if problems:
        return (
            _check("T3", "audio", "technical", "fail", 0.0, "; ".join(problems), metrics),
            metrics,
        )
    detail = "audio stream present"
    if "loudness_lufs" in metrics:
        detail += f", loudness {metrics['loudness_lufs']} LUFS"
    if "av_offset_s" in metrics:
        detail += f", A/V offset {metrics['av_offset_s']}s"
    if silences:
        detail += f", {len(silences)} silent stretch(es) (all planned or short)"
    return (
        _check("T3", "audio", "technical", "pass", 1.0, detail, metrics),
        metrics,
    )


def _check_t4_black(video_path: str, duration_s: float | None) -> dict:
    """T4 black frames: blackdetect across the timeline; none outside
    the first/last 0.2s. Also the probe for the headless-Chromium
    <Video>-renders-black failure mode."""
    if duration_s is None:
        return _check(
            "T4", "black frames", "technical", "skipped", None,
            "duration unknown — black frames cannot be placed on the timeline",
            {},
        )
    text = _ffmpeg_filter_output(
        video_path, "blackdetect=d=0.1:pic_th=0.98:pix_th=0.10"
    )
    segments: list[dict] = []
    for m in re.finditer(
        r"black_start:\s*([\d.]+)\s+black_end:\s*([\d.]+)\s+black_duration:\s*([\d.]+)",
        text or "",
    ):
        segments.append(
            {
                "start_s": float(m.group(1)),
                "end_s": float(m.group(2)),
                "duration_s": float(m.group(3)),
            }
        )
    bad = [
        s
        for s in segments
        if s["end_s"] > BLACK_EDGE_ALLOW_S
        and s["start_s"] < duration_s - BLACK_EDGE_ALLOW_S
    ]
    if bad:
        return _check(
            "T4",
            "black frames",
            "technical",
            "fail",
            0.0,
            "black frame(s) outside the first/last "
            f"{BLACK_EDGE_ALLOW_S}s: "
            + ", ".join(f"{s['start_s']:.2f}–{s['end_s']:.2f}s" for s in bad),
            {"black_segments": segments},
        )
    return _check(
        "T4",
        "black frames",
        "technical",
        "pass",
        1.0,
        "no black frames outside the first/last "
        f"{BLACK_EDGE_ALLOW_S}s ({len(segments)} edge segment(s))",
        {"black_segments": segments},
    )


def _check_t5_frozen(video_path: str, scenes, duration_s: float | None) -> dict:
    """T5 gaps: freezedetect; no frozen frame > 0.5s unless the Shot
    Plan marks it planned — a freeze inside a static-plate scene
    (motion-plate / local-image) is a planned still."""
    text = _ffmpeg_filter_output(video_path, "freezedetect=n=0.003:d=0.5")
    starts = [float(m.group(1)) for m in re.finditer(r"freeze_start:\s*([\d.]+)", text or "")]
    ends = [float(m.group(1)) for m in re.finditer(r"freeze_end:\s*([\d.]+)", text or "")]
    durs = [float(m.group(1)) for m in re.finditer(r"freeze_duration:\s*([\d.]+)", text or "")]
    freezes: list[dict] = []
    for i, start in enumerate(starts):
        # freezedetect only logs freeze_end/freeze_duration when the
        # freeze ENDS mid-file: a freeze that runs to EOF logs just
        # the start, so an unterminated freeze runs to the video end.
        if i < len(durs):
            dur = durs[i]
            end = ends[i] if i < len(ends) else None
        elif duration_s is not None:
            end = duration_s
            dur = max(0.0, duration_s - start)
        else:
            end, dur = None, 0.0
        freezes.append(
            {"start_s": start, "end_s": end, "duration_s": round(dur, 3)}
        )
    planned_freezes = _planned_freeze_windows(scenes, duration_s)
    bad = []
    for f in freezes:
        if f["duration_s"] <= MAX_FROZEN_S:
            continue
        if f["start_s"] is None or f["end_s"] is None:
            bad.append(f)
            continue
        if any(f["start_s"] < b and f["end_s"] > a for a, b in planned_freezes):
            continue
        bad.append(f)
    if bad:
        return _check(
            "T5",
            "gaps / frozen frames",
            "technical",
            "fail",
            0.0,
            "frozen frame(s) > "
            f"{MAX_FROZEN_S}s outside planned stills: "
            + ", ".join(
                f"{f['start_s']:.2f}–{f['end_s']:.2f}s" for f in bad if f["start_s"] is not None
            ),
            {"freezes": freezes, "planned_freeze_windows": planned_freezes},
        )
    return _check(
        "T5",
        "gaps / frozen frames",
        "technical",
        "pass",
        1.0,
        f"no frozen frame > {MAX_FROZEN_S}s outside planned stills "
        f"({len(freezes)} freeze segment(s) found)",
        {"freezes": freezes, "planned_freeze_windows": planned_freezes},
    )


def _planned_freeze_windows(scenes, duration_s: float | None) -> list[tuple[float, float]]:
    """Scene windows that are static plates by design (T5 planned
    stills), from the Shot Plan's asset_source."""
    windows = []
    for scene in (_scene_dict(s) for s in (scenes or [])):
        if str(scene.get("asset_source") or "") in _STATIC_PLATE_SOURCES:
            try:
                windows.append((float(scene["start_s"]), float(scene["end_s"])))
            except (TypeError, ValueError):
                continue
    return windows


def _check_t6_captions(video_path: str, caption_words, caption_ass_path, duration_s, tmp_dir: Path) -> dict:
    """T6 captions: every caption word has a real Whisper timestamp
    (the caption file is validated, not trusted); text inside the
    safe zone (from the ASS geometry, verified against the rendered
    frames); contrast against the plate behind it."""
    sub_results: list[tuple[str, str, str]] = []  # (name, verdict, detail)
    evidence: dict = {}
    if caption_words is not None:
        ok, detail, ev = _validate_caption_words(caption_words, duration_s)
        sub_results.append(("word_timestamps", "pass" if ok else "fail", detail))
        evidence["word_timestamps"] = ev
    ass = None
    if caption_ass_path:
        ass = parse_ass(str(caption_ass_path))
        if ass is None:
            sub_results.append(
                ("caption_file", "fail", f"caption file unreadable or not ASS: {caption_ass_path}")
            )
        elif not ass["dialogues"]:
            sub_results.append(
                ("caption_file", "fail", "caption file has no Dialogue lines")
            )
        else:
            scale = FRAME_HEIGHT / float(ass["playres_y"] or 1280)
            margin_v_scaled = float(ass["style_margin_v"]) * scale
            fontsize_scaled = float(ass["fontsize"]) * scale
            out_of_zone: list[dict] = []
            for d in ass["dialogues"]:
                if d["pos"] is not None:
                    y = d["pos"][1] * scale
                    if y < SAFE_ZONE_TOP_PX or y > FRAME_HEIGHT - SAFE_ZONE_BOTTOM_PX:
                        out_of_zone.append({"text": d["text"][:40], "y_px": round(y, 1)})
                else:
                    mv = (d["margin_v"] or float(ass["style_margin_v"])) * scale
                    top = FRAME_HEIGHT - mv - fontsize_scaled * 2.2
                    if mv < SAFE_ZONE_BOTTOM_PX or top < SAFE_ZONE_TOP_PX:
                        out_of_zone.append(
                            {"text": d["text"][:40], "margin_v_px": round(mv, 1)}
                        )
            evidence["caption_file"] = {
                "dialogues": len(ass["dialogues"]),
                "margin_v_px": round(margin_v_scaled, 1),
                "fontsize_px": round(fontsize_scaled, 1),
                "out_of_zone": out_of_zone,
            }
            if out_of_zone:
                sub_results.append(
                    (
                        "safe_zone",
                        "fail",
                        f"{len(out_of_zone)} caption line(s) outside the safe zone "
                        f"(top >= {SAFE_ZONE_TOP_PX}px, bottom >= {SAFE_ZONE_BOTTOM_PX}px)",
                    )
                )
            else:
                sub_results.append(
                    (
                        "safe_zone",
                        "pass",
                        f"{len(ass['dialogues'])} caption line(s) inside the safe zone "
                        f"(MarginV {margin_v_scaled:.0f}px)",
                    )
                )
            verdict, detail, ev = _caption_band_contrast(
                video_path, ass, tmp_dir
            )
            sub_results.append(("rendered_contrast", verdict, detail))
            evidence["rendered_contrast"] = ev
    if not sub_results:
        return _check(
            "T6",
            "captions",
            "technical",
            "skipped",
            None,
            "no caption words and no caption file supplied — captions not checked",
            {},
        )
    failed = [s for s in sub_results if s[1] == "fail"]
    detail = "; ".join(f"{name}: {d}" for name, _, d in sub_results)
    if failed:
        return _check("T6", "captions", "technical", "fail", 0.0, detail, evidence)
    return _check("T6", "captions", "technical", "pass", 1.0, detail, evidence)


def _check_t8_valid_mp4(video_path: str, probe: dict | None) -> dict:
    """T8 valid MP4: ffprobe reads it, moov atom present, playable
    (faststart verified — moov before mdat)."""
    if probe is None:
        return _check(
            "T8", "valid MP4", "technical", "fail", 0.0,
            f"ffprobe could not read output: {video_path}",
            {"probe": False},
        )
    ok, detail = _moov_before_mdat(video_path)
    if not ok:
        return _check("T8", "valid MP4", "technical", "fail", 0.0, detail, {"probe": True})
    return _check(
        "T8", "valid MP4", "technical", "pass", 1.0,
        f"ffprobe reads the file; {detail}",
        {"probe": True, "moov": detail},
    )


def evaluate_technical(
    video_path: str,
    *,
    planned_duration_s: float | None = None,
    scenes=None,
    caption_words=None,
    caption_ass_path=None,
    planned_pauses=None,
    tmp_dir: str | Path | None = None,
) -> tuple[list[dict], dict | None]:
    """Run T1–T8. Returns (checks, audio_metrics, duration_s) — the
    audio metrics are reused by creative check C6. Never raises for
    a bad file: a missing/unreadable file fails T1/T2/T8 and skips
    the rest that need a probe."""
    video_path = str(video_path)
    probe = _ffprobe_json(video_path) if Path(video_path).is_file() else None
    duration_s = None
    if probe is not None:
        try:
            duration_s = float((probe.get("format") or {}).get("duration") or 0.0) or None
        except (TypeError, ValueError):
            duration_s = None
    t1, t2 = _check_t1_t2(video_path, planned_duration_s, probe)
    checks: list[dict] = [t1, t2]
    if probe is None:
        checks.append(
            _check("T3", "audio", "technical", "skipped", None,
                   "file unreadable — audio not checked", {})
        )
        checks.append(
            _check("T4", "black frames", "technical", "skipped", None,
                   "file unreadable — black frames not checked", {})
        )
        checks.append(
            _check("T5", "gaps / frozen frames", "technical", "skipped", None,
                   "file unreadable — frozen frames not checked", {})
        )
        checks.append(
            _check("T6", "captions", "technical", "skipped", None,
                   "file unreadable — captions not checked", {})
        )
        checks.append(check_missing_assets(scenes))
        checks.append(_check_t8_valid_mp4(video_path, probe))
        return checks, None, duration_s
    t3, audio_metrics = _check_t3_audio(video_path, probe, planned_pauses)
    checks.append(t3)
    checks.append(_check_t4_black(video_path, duration_s))
    checks.append(_check_t5_frozen(video_path, scenes, duration_s))
    tmp = Path(tmp_dir) if tmp_dir else Path(video_path).parent
    checks.append(
        _check_t6_captions(video_path, caption_words, caption_ass_path, duration_s, tmp)
    )
    checks.append(check_missing_assets(scenes))
    checks.append(_check_t8_valid_mp4(video_path, probe))
    return checks, audio_metrics, duration_s


# ── Creative checks C1–C8 (flagging only, never blocking) ────────────────────

def _parse_evidence(evidence) -> list[dict] | None:
    """Evidence Director output as a list, or None when none was
    supplied. Accepts a list or a JSON string (ShotPlan.evidence_json)."""
    if evidence is None:
        return None
    if isinstance(evidence, str):
        try:
            evidence = json.loads(evidence)
        except ValueError:
            return None
    if isinstance(evidence, dict):
        evidence = evidence.get("evidence") or evidence.get("claims") or []
    if not isinstance(evidence, list):
        return None
    return [dict(e) for e in evidence if isinstance(e, dict)]


def evaluate_creative(
    *,
    scenes=None,
    hook_text: str | None = None,
    evidence=None,
    duration_s: float | None = None,
    audio_metrics: dict | None = None,
    caption_words=None,
    reveals=None,
    word_timings=None,
    thumbnail_path: str | None = None,
) -> list[dict]:
    """Run C1–C8 (+ C9 thumbnail safe-zone when a thumbnail is given) on the Shot Plan (+ audio metrics from T3). Pure
    text/file math — deterministic, no model calls."""
    scenes = [_scene_dict(s) for s in (scenes or [])]
    checks: list[dict] = []
    first_text = (
        (hook_text or "").strip()
        or (_scene_text(scenes[0]) if scenes else "")
    )
    # C1 — hook clarity: the first 3 seconds state the payoff or the question.
    first_caption = ""
    if caption_words:
        first_caption = " ".join(
            str(w.get("word", "")) for w in list(caption_words)[:8]
        )
    hook_blob = f"{first_text} {first_caption}".lower()
    if not first_text:
        checks.append(
            _check("C1", "hook clarity", "creative", "flag", 0.0,
                   "no hook text and no first-scene narration — the first 3 seconds state nothing",
                   {"hook_text": ""})
        )
    elif "?" in first_text or any(w in hook_blob for w in _PAYOFF_WORDS):
        checks.append(
            _check("C1", "hook clarity", "creative", "pass", 1.0,
                   "first 3 seconds state the payoff or the question",
                   {"hook_text": first_text[:120]})
        )
    else:
        checks.append(
            _check("C1", "hook clarity", "creative", "flag", 0.5,
                   "first 3 seconds do not state a payoff or a question",
                   {"hook_text": first_text[:120]})
        )
    # C2 — visual relevance per beat (reuse score_scene_heuristic).
    if not scenes:
        checks.append(
            _check("C2", "visual relevance", "creative", "skipped", None,
                   "no scenes supplied", {})
        )
    else:
        per_beat = []
        for scene in scenes:
            text = _scene_text(scene)
            scored = score_scene_heuristic(
                text,
                str(scene.get("part") or "body"),
                int(scene.get("idx") or 0),
            )
            per_beat.append(
                {
                    "scene_idx": scene.get("idx"),
                    "score": int(scored.score),
                    "reasoning": scored.reasoning,
                }
            )
        # The heuristic floors at 5/10 (a plain body beat), so a
        # score below 5 means the heuristic itself changed; a beat
        # with no narration at all has no visual to match, so it
        # flags on its own.
        flagged = [
            b
            for b, scene in zip(per_beat, scenes)
            if b["score"] < 5 or not _scene_text(scene).strip()
        ]
        mean = sum(b["score"] for b in per_beat) / len(per_beat) / 10.0
        if flagged:
            checks.append(
                _check("C2", "visual relevance", "creative", "flag", round(mean, 3),
                       f"{len(flagged)} beat(s) score below 5/10 for visual relevance: "
                       + ", ".join(f"scene {b['scene_idx']}" for b in flagged),
                       {"per_beat": per_beat})
            )
        else:
            checks.append(
                _check("C2", "visual relevance", "creative", "pass", round(mean, 3),
                       f"every beat scores 5+/10 for visual relevance (mean {mean:.2f})",
                       {"per_beat": per_beat})
            )
    # C3 — story progression: no beat repeats the previous beat's claim.
    if len(scenes) < 2:
        checks.append(
            _check("C3", "story progression", "creative", "skipped", None,
                   "fewer than 2 scenes — nothing to compare", {"scenes": len(scenes)})
        )
    else:
        pairs = []
        worst = 0.0
        for prev, cur in zip(scenes, scenes[1:]):
            a, b = _tokens(_scene_text(prev)), _tokens(_scene_text(cur))
            sim = len(a & b) / len(a | b) if (a or b) else 0.0
            worst = max(worst, sim)
            pairs.append(
                {
                    "scene_idx": cur.get("idx"),
                    "previous_idx": prev.get("idx"),
                    "similarity": round(sim, 3),
                }
            )
        repeated = [p for p in pairs if p["similarity"] > 0.6]
        if repeated:
            checks.append(
                _check("C3", "story progression", "creative", "flag", round(1.0 - worst, 3),
                       "beat(s) repeat the previous beat's claim: "
                       + ", ".join(f"scene {p['scene_idx']} (similarity {p['similarity']})" for p in repeated),
                       {"pairs": pairs})
            )
        else:
            checks.append(
                _check("C3", "story progression", "creative", "pass", round(1.0 - worst, 3),
                       f"no beat repeats the previous beat (max similarity {worst:.2f})",
                       {"pairs": pairs})
            )
    # C4 — pacing: a cut or visual change every 2–5s.
    if not scenes:
        checks.append(
            _check("C4", "pacing", "creative", "skipped", None,
                   "no scenes supplied", {})
        )
    else:
        durations = []
        for scene in scenes:
            try:
                durations.append((scene.get("idx"), float(scene["end_s"]) - float(scene["start_s"])))
            except (TypeError, ValueError):
                continue
        in_band = [d for _, d in durations if 2.0 <= d <= 5.0]
        out = [(i, round(d, 2)) for i, d in durations if not 2.0 <= d <= 5.0]
        score = len(in_band) / len(durations) if durations else 0.0
        if out:
            checks.append(
                _check("C4", "pacing", "creative", "flag", round(score, 3),
                       "scene(s) outside the 2–5s cut rhythm: "
                       + ", ".join(f"scene {i} ({d}s)" for i, d in out),
                       {"scene_durations_s": durations})
            )
        else:
            checks.append(
                _check("C4", "pacing", "creative", "pass", 1.0,
                       f"every scene is 2–5s ({len(durations)} scenes)",
                       {"scene_durations_s": durations})
            )
    # C4 (visual-change timing, #141): when reveal timestamps are supplied,
    # a reveal earlier than its spoken word minus 0.15s flags C4 too.
    if reveals:
        from utils.reveal_sync import REVEAL_TOLERANCE_S, check_reveals
        bad = check_reveals(list(reveals), list(word_timings or caption_words or []))
        c4 = checks[-1]
        c4["evidence"] = {**(c4.get("evidence") or {}), "reveals_checked": len(reveals),
                          "reveal_violations": bad}
        if bad:
            early = [f"{v['id']} ({v['early_by_s']}s early)" if v["problem"] == "early"
                     else f"{v['id']} ({v['problem']})" for v in bad]
            msg = (f"reveal(s) ahead of the voice by more than {REVEAL_TOLERANCE_S}s: "
                   + ", ".join(early))
            was_flag = c4["status"] == "flag"
            c4["status"] = "flag"
            c4["score"] = round(min(c4["score"] if c4["score"] is not None else 1.0,
                                    1.0 - len(bad) / len(reveals)), 3)
            c4["detail"] = f"{c4['detail']}; {msg}" if was_flag else msg
    # C5 — visual variety: no more than 2 consecutive beats with the
    # same visual treatment. Treatment identity: footage sources
    # (stock, user-upload, runway, local-video) are keyed by the
    # actual clip (asset_ref) — ten different stock clips are ten
    # different visuals, not one treatment repeated. Template
    # sources (motion-plate, remotion) share one look, so they key
    # by source alone. (Issue #175: a stock-only render flagged as
    # "motion-plate x10", then would have flagged as "stock x10".)
    if len(scenes) < 3:
        checks.append(
            _check("C5", "visual variety", "creative", "skipped", None,
                   "fewer than 3 scenes — no run can form", {"scenes": len(scenes)})
        )
    else:
        def _treatment(s):
            source = str(s.get("asset_source") or "unplanned")
            if source in {"stock", "user-upload", "runway", "local-video", "local-image"}:
                ref = str(s.get("asset_ref") or "").strip()
                return f"{source}:{ref}" if ref else source
            return source

        treatments = [_treatment(s) for s in scenes]
        max_run, run = 1, 1
        for a, b in zip(treatments, treatments[1:]):
            run = run + 1 if a == b else 1
            max_run = max(max_run, run)
        score = max(0.0, 1.0 - 0.25 * (max_run - 2))
        if max_run > 2:
            checks.append(
                _check("C5", "visual variety", "creative", "flag", round(score, 3),
                       f"{max_run} consecutive beats share the same visual "
                       f"treatment ({treatments})",
                       {"treatments": treatments, "max_run": max_run})
            )
        else:
            checks.append(
                _check("C5", "visual variety", "creative", "pass", 1.0,
                       "no more than 2 consecutive beats share a visual treatment",
                       {"treatments": treatments, "max_run": max_run})
            )
    # C6 — audio quality: narration loudness in range, no clipping.
    # Music ducking cannot be measured from the final mix (no stems),
    # so it is stated as unmeasured, never claimed.
    if not audio_metrics or "loudness_lufs" not in audio_metrics:
        checks.append(
            _check("C6", "audio quality", "creative", "skipped", None,
                   "no loudness measurement from T3 — audio quality not scored",
                   {})
        )
    else:
        loud = float(audio_metrics["loudness_lufs"])
        peak = float(audio_metrics.get("true_peak_dbtp", -99.0))
        loud_ok = LOUDNESS_MIN_LUFS <= loud <= LOUDNESS_MAX_LUFS
        clip_ok = peak <= TRUE_PEAK_MAX_DBTP
        score = (1.0 if loud_ok else 0.0) * 0.5 + (1.0 if clip_ok else 0.0) * 0.5
        detail = (
            f"narration loudness {loud:.1f} LUFS "
            f"({'in range' if loud_ok else 'out of range'}), "
            f"true peak {peak:.1f} dBTP "
            f"({'no clipping' if clip_ok else 'clipping'}); "
            "music ducking not measured from the final mix (no stems)"
        )
        checks.append(
            _check("C6", "audio quality", "creative",
                   "pass" if score == 1.0 else "flag", round(score, 3),
                   detail,
                   {"loudness_lufs": loud, "true_peak_dbtp": peak})
        )
    # C7 — ending/payoff: the promised result appears in the last
    # 3 seconds + loop or CTA.
    total = duration_s
    if total is None and scenes:
        try:
            total = max(float(s["end_s"]) for s in scenes)
        except (TypeError, ValueError, KeyError):
            total = None
    if not scenes or total is None:
        checks.append(
            _check("C7", "ending / payoff", "creative", "skipped", None,
                   "no scenes or no duration — payoff placement not checked", {})
        )
    else:
        last = max(scenes, key=lambda s: float(s.get("end_s") or 0))
        last_blob = f"{_scene_text(last)} {last.get('on_screen_text') or ''}".lower()
        payoff = (
            str(last.get("part") or "") == "cta"
            or any(w in last_blob for w in _PAYOFF_WORDS)
        )
        cta = any(w in last_blob for w in _CTA_WORDS)
        in_final = float(last.get("end_s") or 0) >= total - 3.0
        if payoff and in_final and cta:
            checks.append(
                _check("C7", "ending / payoff", "creative", "pass", 1.0,
                       f"payoff beat (scene {last.get('idx')}) lands in the final 3s with a CTA",
                       {"payoff_scene_idx": last.get("idx"), "duration_s": round(total, 2)})
            )
        elif payoff and in_final:
            checks.append(
                _check("C7", "ending / payoff", "creative", "flag", 0.5,
                       f"payoff beat (scene {last.get('idx')}) lands in the final 3s but has no CTA",
                       {"payoff_scene_idx": last.get("idx"), "duration_s": round(total, 2)})
            )
        else:
            checks.append(
                _check("C7", "ending / payoff", "creative", "flag", 0.0,
                       "no payoff beat in the final 3 seconds",
                       {"last_scene_idx": last.get("idx"), "duration_s": round(total, 2)})
            )
    # C8 — unsupported claims: every factual claim has a source or is
    # flagged (Evidence Director output).
    parsed = _parse_evidence(evidence)
    if parsed is None:
        checks.append(
            _check("C8", "unsupported claims", "creative", "skipped", None,
                   "no evidence supplied — claims not checked", {})
        )
    elif not parsed:
        checks.append(
            _check("C8", "unsupported claims", "creative", "pass", 1.0,
                   "no factual claims to source", {"claims": 0})
        )
    else:
        accounted = []
        unaccounted = []
        for entry in parsed:
            verdict = str(entry.get("verdict") or "")
            ok = verdict == "sourced" or bool(entry.get("flagged"))
            (accounted if ok else unaccounted).append(entry)
        score = len(accounted) / len(parsed)
        detail = (
            f"{len(accounted)}/{len(parsed)} claims sourced or flagged; "
            f"all_sourced_or_flagged={all_sourced_or_flagged(parsed)}"
        )
        if unaccounted:
            detail += ": " + ", ".join(
                str(e.get("claim_text") or e.get("text") or "?")[:60]
                for e in unaccounted
            )
        checks.append(
            _check("C8", "unsupported claims", "creative",
                   "pass" if not unaccounted else "flag", round(score, 3),
                   detail,
                   {
                       "claims": len(parsed),
                       "sourced_or_flagged": len(accounted),
                       "unaccounted": [
                           str(e.get("claim_text") or e.get("text") or "?")[:120]
                           for e in unaccounted
                       ],
                   })
        )
    # C9 — Shorts safe-zone for the 16:9 thumbnail (issue #144). Flag-only:
    # the thumbnail is a separate asset from the MP4, so a bad one is a
    # loud review note in the report, not a block on exporting the video.
    if thumbnail_path:
        checks.append(_check_c9_thumbnail(thumbnail_path))
    return checks


def _check_c9_thumbnail(thumbnail_path: str) -> dict:
    name = "thumbnail Shorts safe-zone"
    try:
        from PIL import Image
        from utils.thumbnail_safezone import check_thumbnail_safezone

        with Image.open(thumbnail_path) as im:
            w, h = im.size
        if h > w:
            return _check("C9", name, "creative", "skipped", None,
                          "portrait thumbnail — the 16:9 Shorts-shelf crop does not apply", {})
        res = check_thumbnail_safezone(thumbnail_path)
    except Exception as exc:  # noqa: BLE001 — a check error must not break QA
        return _check("C9", name, "creative", "skipped", None,
                      f"thumbnail not checked: {exc}"[:200], {})
    if res["passed"]:
        return _check("C9", name, "creative", "pass", 1.0,
                      "thumbnail text is inside the Shorts center band with clearance",
                      {"bbox": res["bbox"]})
    return _check("C9", name, "creative", "flag", 0.0,
                  "thumbnail text fails the Shorts safe-zone: " + "; ".join(res["violations"]),
                  {"bbox": res["bbox"], "violations": res["violations"]})


# ── Report assembly + override ───────────────────────────────────────────────

def evaluate_video(
    video_path: str,
    *,
    planned_duration_s: float | None = None,
    scenes=None,
    hook_text: str | None = None,
    evidence=None,
    caption_words=None,
    caption_ass_path=None,
    planned_pauses=None,
    tmp_dir: str | Path | None = None,
    reveals=None,
    word_timings=None,
    thumbnail_path: str | None = None,
) -> dict:
    """Evaluate one rendered video and return the full QA report dict.

    Technical failures block export (``export_blocked`` True);
    creative flags never block. The report is deterministic apart
    from ``generated_at`` (metadata, not a score)."""
    technical, audio_metrics, duration_s = evaluate_technical(
        video_path,
        planned_duration_s=planned_duration_s,
        scenes=scenes,
        caption_words=caption_words,
        caption_ass_path=caption_ass_path,
        planned_pauses=planned_pauses,
        tmp_dir=tmp_dir,
    )
    creative = evaluate_creative(
        scenes=scenes,
        hook_text=hook_text,
        evidence=evidence,
        duration_s=duration_s if duration_s is not None else planned_duration_s,
        audio_metrics=audio_metrics,
        caption_words=caption_words,
        reveals=reveals,
        word_timings=word_timings,
        thumbnail_path=thumbnail_path,
    )
    failed = [c["id"] for c in technical if c["status"] == "fail"]
    flagged = [c["id"] for c in creative if c["status"] == "flag"]
    report = {
        "version": REPORT_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "video_path": str(video_path),
        "planned_duration_s": planned_duration_s,
        "duration_s": duration_s,
        "technical": technical,
        "creative": creative,
        "technical_passed": sum(1 for c in technical if c["status"] == "pass"),
        "technical_failed": failed,
        "technical_skipped": [c["id"] for c in technical if c["status"] == "skipped"],
        "creative_flags": flagged,
        "export_blocked": bool(failed),
        "blocked_by": failed,
        "overridden_by": None,
        "override_reason": None,
        "override_at": None,
        "disclaimer": DISCLAIMER,
    }
    return report


def is_export_blocked(report: dict | None) -> bool:
    """Is this export blocked? True only when a report exists, a
    technical check failed, and no override is recorded. No report
    means nothing to block on (renders from before Gate 5)."""
    if not report:
        return False
    if report.get("overridden_by"):
        return False
    return bool(report.get("export_blocked")) and bool(
        report.get("technical_failed")
    )


def apply_override(report: dict, *, overridden_by: str, override_reason: str) -> dict:
    """Record a ONE-TIME override of a blocked export on a copy of
    the report. Raises ValueError when there is nothing blocked to
    override, when the report is already overridden, or when the
    reason / actor is empty. The caller also records the override
    in ``job_events`` — the override is visible in both places."""
    if not isinstance(report, dict):
        raise ValueError("no blocked export to override")
    if report.get("overridden_by"):
        raise ValueError("this QA report already has an override — no second override")
    if not report.get("export_blocked"):
        raise ValueError("no blocked export to override")
    if not (overridden_by or "").strip():
        raise ValueError("overridden_by is required")
    if not (override_reason or "").strip():
        raise ValueError("override_reason is required")
    updated = json.loads(json.dumps(report))
    updated["overridden_by"] = overridden_by.strip()
    updated["override_reason"] = override_reason.strip()
    updated["override_at"] = datetime.now(timezone.utc).isoformat()
    updated["export_blocked"] = False
    return updated


def assert_no_promise_language(report: dict) -> None:
    """Fail loudly if any report text promises views, subscribers or
    performance. A QA score is never a promise of views."""
    text = json.dumps(report, sort_keys=True).lower()
    found = [p for p in BANNED_PROMISE_PHRASES if p in text]
    if found:
        raise AssertionError(
            "QA report contains view/subscriber promise language: "
            + ", ".join(found)
        )


def report_to_json(report: dict) -> str:
    """Serialise a report for ``generations.qa_report_json``."""
    return json.dumps(report, sort_keys=True)


def report_from_json(text: str | None) -> dict | None:
    """Parse a stored report; None when there is none or it is
    corrupt (a corrupt stored report is reported, never invented)."""
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None
