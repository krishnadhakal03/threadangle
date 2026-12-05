"""Phase 4, Gate 5 — technical checks T1–T8 tests.

Each check runs on a REAL file: the suite builds tiny fixtures
with ffmpeg (2s 1080x1920 clips, not full renders) plus deliberately
broken fixtures: black frames, missing audio, wrong size, frozen
frames, silent gaps, loud/quiet audio, missing assets, a corrupt
file, a non-faststart file.

Audio calibration (measured on this VM, 2026-12-02): a sine tone at
``volume=1.0`` measures -21.8 LUFS / -17.7 dBTP (inside the
-23..-12 LUFS window); ``volume=0.5`` measures -27.8 LUFS (too
quiet); ``volume=8.0`` measures about -3.7 LUFS with clipping (too
loud). The fixtures use those volumes, not guesses.
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.quality_evaluator import (  # noqa: E402
    assert_no_promise_language,
    apply_override,
    check_missing_assets,
    evaluate_video,
    is_export_blocked,
    report_from_json,
    report_to_json,
)

DURATION = 2.0

_ASS_TEMPLATE = """[Script Info]
Title: Threadforge Dynamic Captions
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: 720
PlayResY: 1280

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
Style: Default,Impact,60,&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,1,2,30,30,{margin_v},1

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
Dialogue: 0,0:00:00.00,0:00:01.00,Default,,0,0,0,,CAN YOU PASS?
Dialogue: 0,0:00:01.00,0:00:02.00,Default,,0,0,0,,STAND UP TEN TIMES
"""

# Real-looking Whisper word timings: non-uniform gaps, strictly
# increasing, inside the 2s video.
GOOD_WORDS = [
    {"word": "Can", "start": 0.05, "end": 0.34},
    {"word": "you", "start": 0.38, "end": 0.61},
    {"word": "pass", "start": 0.66, "end": 1.04},
    {"word": "the", "start": 1.10, "end": 1.27},
    {"word": "test", "start": 1.33, "end": 1.86},
]


def _ffmpeg(*args: str) -> None:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", *args],
        check=True,
        timeout=120,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _clip(
    path: Path,
    *,
    video: str = "testsrc=size=1080x1920:rate=30:duration=2",
    audio_volume: float | None = 1.0,
    audio_filter: str | None = None,
    faststart: bool = True,
) -> Path:
    """2s 1080x1920 clip. ``audio_volume=None`` means no audio track
    at all. ``audio_filter`` replaces the plain volume filter (e.g.
    a mid-clip mute for the silent-gap fixture)."""
    cmd = ["-f", "lavfi", "-i", video]
    if audio_volume is not None or audio_filter is not None:
        cmd += ["-f", "lavfi", "-i", "sine=frequency=440:duration=2"]
        filters = []
        if audio_volume is not None:
            filters.append(f"volume={audio_volume}")
        if audio_filter is not None:
            filters.append(audio_filter)
        cmd += ["-filter:a", ",".join(filters)]
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac"]
    else:
        cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if faststart:
        cmd += ["-movflags", "+faststart"]
    cmd += [str(path)]
    _ffmpeg(*cmd)
    return path


def _ass_file(path: Path, *, margin_v: int = 500) -> Path:
    path.write_text(_ASS_TEMPLATE.format(margin_v=margin_v), encoding="utf-8")
    return path


def _burned(path: Path, src: Path, ass: Path) -> Path:
    """Burn the ASS captions into a copy of ``src`` (plain ffmpeg
    subtitles invocation — the one that works on this VM)."""
    _ffmpeg(
        "-i", str(src),
        "-vf", f"subtitles={ass}",
        "-c:a", "copy",
        "-movflags", "+faststart",
        str(path),
    )
    return path


def _good_scenes(clip_path: Path) -> list[dict]:
    """Two scenes over the 2s fixture: a stock scene whose local
    clip exists, and a motion-plate scene (a planned still)."""
    return [
        {
            "idx": 0,
            "start_s": 0.0,
            "end_s": 1.0,
            "part": "hook",
            "narration_text": "Can you pass the test?",
            "on_screen_text": "CAN YOU PASS?",
            "visual_description": "Hero close-up mid-test",
            "asset_source": "stock",
            "asset_ref": str(clip_path),
        },
        {
            "idx": 1,
            "start_s": 1.0,
            "end_s": 2.0,
            "part": "cta",
            "narration_text": "Try it now and comment your count.",
            "on_screen_text": "YOUR TURN",
            "visual_description": "Same subject, direct to camera",
            "asset_source": "motion-plate",
            "asset_ref": None,
        },
    ]


def _by_id(report: dict, kind: str) -> dict[str, dict]:
    return {c["id"]: c for c in report[kind]}


# ── Happy path ──────────────────────────────────────────────────────────────

def test_good_video_passes_all_technical_checks(tmp_path):
    """Moving 1080x1920 clip + in-range audio + burned captions with
    real word timestamps + resolving assets → every T1–T8 passes
    and export is not blocked."""
    base = _clip(tmp_path / "base.mp4")
    ass = _ass_file(tmp_path / "cap.ass")
    video = _burned(tmp_path / "good.mp4", base, ass)
    report = evaluate_video(
        str(video),
        planned_duration_s=DURATION,
        scenes=_good_scenes(base),
        hook_text="Can you pass the chair-stand test?",
        evidence=[
            {
                "claim_text": "Top fifth 45% lower mortality",
                "source": "Wu et al. JAMA 2026",
                "status": "sourced",
                "verdict": "sourced",
                "flagged": False,
            }
        ],
        caption_words=GOOD_WORDS,
        caption_ass_path=str(ass),
        tmp_dir=str(tmp_path),
    )
    tech = _by_id(report, "technical")
    assert sorted(tech) == ["T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8"]
    for check_id, check in tech.items():
        assert check["status"] == "pass", (check_id, check)
    assert report["export_blocked"] is False
    assert report["blocked_by"] == []
    assert report["technical_failed"] == []
    assert_no_promise_language(report)


def test_report_round_trip_json(tmp_path):
    base = _clip(tmp_path / "base.mp4")
    report = evaluate_video(str(base), planned_duration_s=DURATION)
    text = report_to_json(report)
    assert json.loads(text)["video_path"] == str(base)
    assert report_from_json(text)["version"] == report["version"]
    assert report_from_json(None) is None
    assert report_from_json("") is None
    assert report_from_json("not json at all") is None
    assert report_from_json("[1, 2]") is None


# ── T1 / T2 ─────────────────────────────────────────────────────────────────

def test_wrong_size_fails_T1_only(tmp_path):
    video = _clip(
        tmp_path / "small.mp4",
        video="testsrc=size=720x1280:rate=30:duration=2",
    )
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    tech = _by_id(report, "technical")
    assert tech["T1"]["status"] == "fail"
    assert "720x1280" in tech["T1"]["detail"]
    assert tech["T2"]["status"] == "pass"
    assert report["export_blocked"] is True
    assert report["blocked_by"] == ["T1"]


def test_wrong_duration_fails_T2(tmp_path):
    video = _clip(tmp_path / "short.mp4")
    report = evaluate_video(str(video), planned_duration_s=5.0)
    tech = _by_id(report, "technical")
    assert tech["T2"]["status"] == "fail"
    assert "5.00s" in tech["T2"]["detail"]
    assert tech["T1"]["status"] == "pass"


def test_duration_tolerance_boundary(tmp_path):
    video = _clip(tmp_path / "edge.mp4")
    # 2.7s planned vs 2.0s actual: 0.7s drift — the L2 case, sub-second
    # drift no longer fails (the bar moved from ±0.5s to the shared
    # ±1.5s guard, user decision Dec 5).
    report = evaluate_video(str(video), planned_duration_s=2.7)
    assert _by_id(report, "technical")["T2"]["status"] == "pass"
    # 3.35s planned: 1.35s drift, just inside the ±1.5s tolerance.
    report = evaluate_video(str(video), planned_duration_s=3.35)
    assert _by_id(report, "technical")["T2"]["status"] == "pass"
    # 3.65s planned: 1.65s drift, just outside the tolerance.
    report = evaluate_video(str(video), planned_duration_s=3.65)
    assert _by_id(report, "technical")["T2"]["status"] == "fail"


def test_missing_file_fails_T1_T2_T8_and_skips_the_rest(tmp_path):
    missing = tmp_path / "nope.mp4"
    report = evaluate_video(str(missing), planned_duration_s=DURATION)
    tech = _by_id(report, "technical")
    assert tech["T1"]["status"] == "fail"
    assert tech["T2"]["status"] == "fail"
    assert tech["T8"]["status"] == "fail"
    for check_id in ("T3", "T4", "T5", "T6"):
        assert tech[check_id]["status"] == "skipped", check_id
    assert report["export_blocked"] is True


# ── T3 ──────────────────────────────────────────────────────────────────────

def test_missing_audio_fails_T3(tmp_path):
    video = _clip(tmp_path / "silent.mp4", audio_volume=None)
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    tech = _by_id(report, "technical")
    assert tech["T3"]["status"] == "fail"
    assert "no audio stream" in tech["T3"]["detail"]
    assert report["export_blocked"] is True


def test_silent_gap_fails_T3_unless_it_is_a_planned_pause(tmp_path):
    # Base volume 2.0 (-15.8 LUFS) so that the 1s gap alone does not
    # push integrated loudness out of range: only the silence itself
    # may fail this check.
    video = _clip(
        tmp_path / "gap.mp4",
        audio_volume=2.0,
        audio_filter="volume=0:enable='between(t,0.5,1.5)'",
    )
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    tech = _by_id(report, "technical")
    assert tech["T3"]["status"] == "fail"
    assert "silent stretch" in tech["T3"]["detail"]
    # The same 1s silence inside a planned pause is not a failure.
    report = evaluate_video(
        str(video),
        planned_duration_s=DURATION,
        planned_pauses=[(0.5, 1.5)],
    )
    assert _by_id(report, "technical")["T3"]["status"] == "pass"


def test_loud_audio_fails_T3(tmp_path):
    video = _clip(tmp_path / "loud.mp4", audio_volume=8.0)
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    tech = _by_id(report, "technical")
    assert tech["T3"]["status"] == "fail"
    assert "LUFS" in tech["T3"]["detail"] or "clipping" in tech["T3"]["detail"]


def test_quiet_audio_fails_T3(tmp_path):
    video = _clip(tmp_path / "quiet.mp4", audio_volume=0.5)
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    tech = _by_id(report, "technical")
    assert tech["T3"]["status"] == "fail"
    assert "LUFS" in tech["T3"]["detail"]


# ── T4 / T5 ─────────────────────────────────────────────────────────────────

def test_black_frames_fail_T4(tmp_path):
    video = _clip(
        tmp_path / "black.mp4",
        video="color=c=black:s=1080x1920:r=30:d=2",
    )
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    tech = _by_id(report, "technical")
    assert tech["T4"]["status"] == "fail"
    assert "black frame" in tech["T4"]["detail"]
    assert report["export_blocked"] is True


def test_frozen_frames_fail_T5_for_stock_but_not_for_a_planned_still(tmp_path):
    video = _clip(
        tmp_path / "frozen.mp4",
        video="color=c=0x808080:s=1080x1920:r=30:d=2",
    )
    stock_scenes = [
        {
            "idx": 0, "start_s": 0.0, "end_s": 2.0, "part": "body",
            "narration_text": "Stand up ten times.",
            "asset_source": "stock", "asset_ref": str(video),
        }
    ]
    report = evaluate_video(
        str(video), planned_duration_s=DURATION, scenes=stock_scenes
    )
    assert _by_id(report, "technical")["T5"]["status"] == "fail"
    # The same frozen frames inside a motion-plate scene are a
    # planned still, not a gap.
    plate_scenes = [
        {
            "idx": 0, "start_s": 0.0, "end_s": 2.0, "part": "body",
            "narration_text": "Stand up ten times.",
            "asset_source": "motion-plate", "asset_ref": None,
        }
    ]
    report = evaluate_video(
        str(video), planned_duration_s=DURATION, scenes=plate_scenes
    )
    assert _by_id(report, "technical")["T5"]["status"] == "pass"


def test_mid_clip_freeze_is_caught(tmp_path):
    # Moving 0.5s, frozen 1.0s, moving 0.5s — the freeze is mid-clip,
    # so freezedetect logs start + duration + end.
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=1080x1920:rate=30:duration=0.5",
        "-f", "lavfi", "-i", "color=c=0x808080:s=1080x1920:r=30:d=1.0",
        "-f", "lavfi", "-i", "testsrc=size=1080x1920:rate=30:duration=0.5",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
        "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v]",
        "-map", "[v]", "-map", "3:a",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
        "-movflags", "+faststart",
        str(tmp_path / "midfreeze.mp4"),
    )
    report = evaluate_video(
        str(tmp_path / "midfreeze.mp4"), planned_duration_s=DURATION
    )
    t5 = _by_id(report, "technical")["T5"]
    assert t5["status"] == "fail"
    assert "0.50" in t5["detail"]


# ── T6 ──────────────────────────────────────────────────────────────────────

def test_caption_words_without_timestamps_fail_T6(tmp_path):
    video = _clip(tmp_path / "base.mp4")
    bad_words = [
        {"word": "Can", "start": 0.05},
        {"word": "you", "start": 0.38, "end": 0.61},
    ]
    report = evaluate_video(
        str(video), planned_duration_s=DURATION, caption_words=bad_words
    )
    t6 = _by_id(report, "technical")["T6"]
    assert t6["status"] == "fail"
    assert "timestamp" in t6["detail"]


def test_uniformly_spaced_word_timings_fail_T6(tmp_path):
    video = _clip(tmp_path / "base.mp4")
    # Exactly 0.4s apart, every word — estimated timings, never real
    # Whisper output.
    uniform = [
        {"word": f"w{i}", "start": round(0.1 + i * 0.4, 3), "end": round(0.4 + i * 0.4, 3)}
        for i in range(5)
    ]
    report = evaluate_video(
        str(video), planned_duration_s=DURATION, caption_words=uniform
    )
    t6 = _by_id(report, "technical")["T6"]
    assert t6["status"] == "fail"
    assert "uniformly spaced" in t6["detail"]


def test_no_caption_data_skips_T6_without_blocking(tmp_path):
    video = _clip(tmp_path / "base.mp4")
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    t6 = _by_id(report, "technical")["T6"]
    assert t6["status"] == "skipped"
    assert t6["score"] is None
    assert report["export_blocked"] is False


def test_caption_margin_too_low_fails_T6_safe_zone(tmp_path):
    video = _clip(tmp_path / "base.mp4")
    ass = _ass_file(tmp_path / "low.ass", margin_v=100)
    report = evaluate_video(
        str(video),
        planned_duration_s=DURATION,
        caption_words=GOOD_WORDS,
        caption_ass_path=str(ass),
        tmp_dir=str(tmp_path),
    )
    t6 = _by_id(report, "technical")["T6"]
    assert t6["status"] == "fail"
    assert "safe zone" in t6["detail"]


def test_caption_file_with_no_dialogue_fails_T6(tmp_path):
    video = _clip(tmp_path / "base.mp4")
    empty_ass = tmp_path / "empty.ass"
    empty_ass.write_text(
        "[Script Info]\nPlayResX: 720\nPlayResY: 1280\n\n[Events]\n",
        encoding="utf-8",
    )
    report = evaluate_video(
        str(video),
        planned_duration_s=DURATION,
        caption_words=GOOD_WORDS,
        caption_ass_path=str(empty_ass),
        tmp_dir=str(tmp_path),
    )
    t6 = _by_id(report, "technical")["T6"]
    assert t6["status"] == "fail"
    assert "no Dialogue" in t6["detail"]


def test_captions_claimed_but_not_burned_fail_T6_contrast(tmp_path):
    # Flat grey plate, no captions burned — the ASS file claims text
    # is on screen, but the rendered frame shows none in the band.
    video = _clip(
        tmp_path / "flat.mp4",
        video="color=c=0x808080:s=1080x1920:r=30:d=2",
    )
    ass = _ass_file(tmp_path / "cap.ass")
    report = evaluate_video(
        str(video),
        planned_duration_s=DURATION,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 2.0, "part": "body",
                "narration_text": "Stand up ten times.",
                "asset_source": "motion-plate", "asset_ref": None,
            }
        ],
        caption_words=GOOD_WORDS,
        caption_ass_path=str(ass),
        tmp_dir=str(tmp_path),
    )
    t6 = _by_id(report, "technical")["T6"]
    assert t6["status"] == "fail"
    assert "no caption text visible" in t6["detail"]


# ── T7 ──────────────────────────────────────────────────────────────────────

def test_T7_missing_assets():
    existing = Path(__file__)
    assert check_missing_assets([])["status"] == "skipped"
    # Motion-plate builds its plate: no file needed.
    assert check_missing_assets(
        [{"idx": 0, "asset_source": "motion-plate", "asset_ref": None}]
    )["status"] == "pass"
    # Runway is generated at render (asset_ref is a model tag like
    # "runway:gen4.5", not a file): no file needed at render start.
    assert check_missing_assets(
        [{"idx": 0, "asset_source": "runway", "asset_ref": "runway:gen4.5"}]
    )["status"] == "pass"
    assert check_missing_assets(
        [{"idx": 0, "asset_source": "runway", "asset_ref": None}]
    )["status"] == "pass"
    # Stock with no ref is resolved by the stock fetch at render.
    assert check_missing_assets(
        [{"idx": 0, "asset_source": "stock", "asset_ref": None}]
    )["status"] == "pass"
    # Remote stock URL is validated by the fetch, not by disk.
    assert check_missing_assets(
        [
            {
                "idx": 0,
                "asset_source": "stock",
                "asset_ref": "https://example.com/clip.mp4",
            }
        ]
    )["status"] == "pass"
    # Local-image with a real file passes; with a missing one fails.
    assert check_missing_assets(
        [{"idx": 0, "asset_source": "local-image", "asset_ref": str(existing)}]
    )["status"] == "pass"
    missing = check_missing_assets(
        [{"idx": 0, "asset_source": "local-image", "asset_ref": "/nonexistent/x.png"}]
    )
    assert missing["status"] == "fail"
    assert "scene 0" in missing["detail"]
    # Local-image with no ref at all fails (it needs a file).
    assert check_missing_assets(
        [{"idx": 1, "asset_source": "local-image", "asset_ref": None}]
    )["status"] == "fail"
    # A local stock ref that is gone fails.
    assert check_missing_assets(
        [{"idx": 0, "asset_source": "stock", "asset_ref": "/nonexistent/clip.mp4"}]
    )["status"] == "fail"


def test_T7_missing_asset_blocks_export(tmp_path):
    video = _clip(tmp_path / "base.mp4")
    scenes = [
        {
            "idx": 0, "start_s": 0.0, "end_s": 2.0, "part": "body",
            "narration_text": "Stand up ten times.",
            "asset_source": "local-image",
            "asset_ref": "/nonexistent/sdxl.png",
        }
    ]
    report = evaluate_video(
        str(video), planned_duration_s=DURATION, scenes=scenes
    )
    assert _by_id(report, "technical")["T7"]["status"] == "fail"
    assert report["export_blocked"] is True


# ── T8 ──────────────────────────────────────────────────────────────────────

def test_not_faststart_fails_T8(tmp_path):
    video = _clip(tmp_path / "nofast.mp4", faststart=False)
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    t8 = _by_id(report, "technical")["T8"]
    assert t8["status"] == "fail"
    assert "faststart" in t8["detail"]


def test_corrupt_file_fails_T8(tmp_path):
    bad = tmp_path / "corrupt.mp4"
    bad.write_bytes(b"this is not a video file at all" * 10)
    report = evaluate_video(str(bad), planned_duration_s=DURATION)
    assert _by_id(report, "technical")["T8"]["status"] == "fail"
    assert report["export_blocked"] is True


# ── Override rule + promise language ─────────────────────────────────────────

def test_override_rule(tmp_path):
    video = _clip(
        tmp_path / "small.mp4",
        video="testsrc=size=720x1280:rate=30:duration=2",
    )
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    assert is_export_blocked(report) is True
    assert report["overridden_by"] is None
    # Empty reason / actor are refused.
    with pytest.raises(ValueError, match="override_reason"):
        apply_override(report, overridden_by="krishna@example.com", override_reason="  ")
    with pytest.raises(ValueError, match="overridden_by"):
        apply_override(report, overridden_by=" ", override_reason="known bad size, still usable")
    overridden = apply_override(
        report,
        overridden_by="krishna@example.com",
        override_reason="Known bad size, still usable for a phone check",
    )
    assert overridden["export_blocked"] is False
    assert overridden["overridden_by"] == "krishna@example.com"
    assert overridden["override_reason"] == "Known bad size, still usable for a phone check"
    assert overridden["override_at"]
    # The failed check stays visible after the override.
    assert overridden["blocked_by"] == ["T1"]
    assert is_export_blocked(overridden) is False
    # No second override of the same report.
    with pytest.raises(ValueError, match="already has an override"):
        apply_override(
            overridden,
            overridden_by="krishna@example.com",
            override_reason="again",
        )
    # The original report is untouched (override returns a copy).
    assert report["export_blocked"] is True
    assert report["overridden_by"] is None


def test_override_refused_when_nothing_is_blocked(tmp_path):
    video = _clip(tmp_path / "good.mp4")
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    assert is_export_blocked(report) is False
    with pytest.raises(ValueError, match="no blocked export"):
        apply_override(
            report,
            overridden_by="krishna@example.com",
            override_reason="no need",
        )
    assert is_export_blocked(None) is False


def test_no_promise_language_in_report_or_doctored_report(tmp_path):
    video = _clip(tmp_path / "good.mp4")
    report = evaluate_video(str(video), planned_duration_s=DURATION)
    # The disclaimer states the limit; no promise language anywhere.
    assert_no_promise_language(report)
    assert "not a prediction" in report["disclaimer"]
    doctored = json.loads(json.dumps(report))
    doctored["technical"][0]["detail"] = "This will get views for sure"
    with pytest.raises(AssertionError, match="promise language"):
        assert_no_promise_language(doctored)
