"""Issue #142 — caption-style presets, word timings to T6, safe zones.

Criterion 4: ESTIMATED timings must FAIL T6, real timings must PASS.
Criterion 5: rendered caption pixels stay inside the safe zone
(>=220px below top, >=500px above bottom of the 1080x1920 frame).
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.caption_generator import (  # noqa: E402
    CAPTION_SAFE_BOTTOM_PX,
    CAPTION_SAFE_TOP_PX,
    CAPTION_STYLE_PRESETS,
    DEFAULT_CAPTION_STYLE,
    _estimate_word_timings,
    generate_ass_from_scenes,
    list_caption_styles,
    resolve_caption_style,
)
from utils.quality_evaluator import evaluate_video  # noqa: E402

DURATION = 2.0
TEXT = "Can you stand up from a chair ten times without using your hands"

REAL_WORDS = [
    {"word": "Can", "start": 0.05, "end": 0.34},
    {"word": "you", "start": 0.38, "end": 0.61},
    {"word": "pass", "start": 0.66, "end": 1.04},
    {"word": "the", "start": 1.10, "end": 1.27},
    {"word": "test", "start": 1.33, "end": 1.86},
]


def _clip(path: Path) -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "testsrc=size=1080x1920:rate=30:duration=2",
         "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
         "-movflags", "+faststart", str(path)],
        check=True, timeout=120,
    )
    return path


def _t6(report):
    return {c["id"]: c for c in report["technical"]}["T6"]


def _scene(idx, text, start, end, role="hook"):
    return SimpleNamespace(
        idx=idx, subtitle=text, source_text=text,
        role_label=role, start=start, end=end,
    )


# ── Criterion 1: presets ────────────────────────────────────────────────────

def test_chair_stand_is_first_and_default():
    styles = list_caption_styles()
    assert styles[0]["key"] == "chair_stand"
    assert DEFAULT_CAPTION_STYLE == "chair_stand"
    assert resolve_caption_style(None) == "chair_stand"
    assert resolve_caption_style("Chair-Stand") == "chair_stand"


def test_unknown_style_rejected():
    with pytest.raises(ValueError):
        resolve_caption_style("neon_glitter")


def test_chair_stand_ass_is_bold_white_with_gold_keywords():
    style = CAPTION_STYLE_PRESETS["chair_stand"]["ass_style"]
    fields = style.split(",")
    assert fields[3] == "&H00FFFFFF"      # white primary
    assert fields[7] == "-1"              # bold
    ass = generate_ass_from_scenes(
        [_scene(1, "Stop scrolling. Do this chair test every day.", 0.0, 5.0)],
        caption_style="chair_stand",
    )
    assert "&H0000B8FF&" in ass           # gold/amber keyword highlight


# ── Criterion 2: style reaches the ASS render ───────────────────────────────

def test_selected_style_changes_generated_ass():
    scenes = [_scene(1, "Stop scrolling. Do this chair test every day.", 0.0, 5.0)]
    chair = generate_ass_from_scenes(scenes, caption_style="chair_stand")
    classic = generate_ass_from_scenes(scenes, caption_style="classic")
    assert chair != classic
    assert CAPTION_STYLE_PRESETS["chair_stand"]["ass_style"] in chair
    assert CAPTION_STYLE_PRESETS["classic"]["ass_style"] in classic
    assert "&H0000B8FF&" not in classic


def test_generated_ass_has_no_indented_dialogue_lines():
    """Leading whitespace before the first Dialogue line makes libass hide
    the second event; no generated line may start with whitespace."""
    scenes = [_scene(1, "Stop scrolling. Do this chair test every day.", 0.0, 5.0)]
    for style in ("chair_stand", "classic"):
        ass = generate_ass_from_scenes(scenes, caption_style=style)
        dialogue = [ln for ln in ass.splitlines() if "Dialogue:" in ln]
        assert dialogue, "expected at least one Dialogue line"
        for ln in dialogue:
            assert ln.startswith("Dialogue:"), f"indented Dialogue line: {ln!r}"


# ── Criterion 3/6: word list + estimated marking ────────────────────────────

def test_timing_info_collects_words_and_marks_estimated():
    info: dict = {}
    generate_ass_from_scenes(
        [_scene(1, TEXT, 0.0, 5.0)], audio_path=None, timing_info=info
    )
    assert info["words"], "word-timing list must be exposed for T6"
    assert info["timing_source"] == "estimated"
    assert all(w.get("estimated") for w in info["words"])
    assert info["caption_style"] == "chair_stand"


# ── Criterion 4: estimated FAILS, real PASSES ───────────────────────────────

def test_estimated_timings_fail_T6(tmp_path):
    video = _clip(tmp_path / "v.mp4")
    est = _estimate_word_timings(TEXT)
    assert all(w["estimated"] for w in est)
    t6 = _t6(evaluate_video(str(video), planned_duration_s=DURATION,
                            caption_words=est))
    assert t6["status"] == "fail"


def test_estimated_flag_alone_fails_T6_even_if_not_uniform(tmp_path):
    """Marker must fail on its own, not only via uniform spacing."""
    video = _clip(tmp_path / "v.mp4")
    words = [dict(w, estimated=True) for w in REAL_WORDS]
    t6 = _t6(evaluate_video(str(video), planned_duration_s=DURATION,
                            caption_words=words))
    assert t6["status"] == "fail"
    assert "ESTIMATED" in t6["detail"]


def test_real_timings_pass_T6(tmp_path):
    video = _clip(tmp_path / "v.mp4")
    t6 = _t6(evaluate_video(str(video), planned_duration_s=DURATION,
                            caption_words=REAL_WORDS))
    assert t6["status"] == "pass"


# ── Criterion 5: rendered safe zone ─────────────────────────────────────────

@pytest.mark.parametrize("style", ["chair_stand"])
def test_rendered_caption_pixels_inside_safe_zone(tmp_path, style):
    """Burn the ASS onto a black 1080x1920 frame and measure the rows
    that contain caption pixels: none above 220px, none below 1920-500."""
    PIL = pytest.importorskip("PIL.Image")
    ass = generate_ass_from_scenes(
        [_scene(1, "Can you stand up from a chair ten times without using "
                   "your hands today", 0.0, 4.0)],
        caption_style=style,
    )
    ass_path = tmp_path / "c.ass"
    ass_path.write_text(ass, encoding="utf-8")
    png = tmp_path / "frame.png"
    # Frame at 1.5s, when a caption is on screen. Output is 1080x1920,
    # ASS PlayRes is 720x1280 (libass scales).
    proc = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         "color=c=black:size=1080x1920:rate=30:duration=4",
         "-vf", f"subtitles={ass_path.name}", "-ss", "1.5",
         "-frames:v", "1", str(png)],
        cwd=tmp_path, capture_output=True, timeout=120,
    )
    if proc.returncode != 0:
        pytest.skip(f"ffmpeg/libass could not render: {proc.stderr[-200:]!r}")
    img = PIL.open(png).convert("L")
    assert img.size == (1080, 1920)
    w, h = img.size
    px = img.load()
    rows = [y for y in range(h)
            if any(px[x, y] > 60 for x in range(0, w, 2))]
    assert rows, "no caption pixels rendered"
    assert min(rows) >= CAPTION_SAFE_TOP_PX, f"caption at y={min(rows)}"
    assert max(rows) <= h - CAPTION_SAFE_BOTTOM_PX, f"caption at y={max(rows)}"


# ── #148: T6 caption overshoot (narration longer than trimmed video) ───────

def test_caption_overshoot_past_trimmed_video_fails_then_clamp_passes():
    """Observed e2e (#143, bodytruth_test): narration 28.83s, video
    normalized to the planned 27.37s, last Whisper word ends 27.56s.
    Raw words fail T6; clamped to the final video length they pass —
    with starts untouched and no word shifted earlier."""
    from utils.caption_generator import clamp_caption_words_to_duration
    from utils.quality_evaluator import _validate_caption_words

    words = [
        {"word": "Go", "start": 26.40, "end": 26.70},
        {"word": "now", "start": 26.80, "end": 27.10},
        {"word": "outside", "start": 27.20, "end": 27.56},  # past 27.37+0.1
        {"word": "tail", "start": 27.60, "end": 27.90},  # entirely cut off
    ]
    video_dur = 27.37
    ok, _detail, _ev = _validate_caption_words(words, video_dur)
    assert ok is False

    fitted = clamp_caption_words_to_duration(words, video_dur)
    assert [w["word"] for w in fitted] == ["Go", "now", "outside"]
    assert fitted[2]["start"] == 27.20  # not shifted
    assert fitted[2]["end"] == pytest.approx(27.37)
    assert fitted[0] == words[0] and fitted[1] == words[1]  # in-range untouched
    assert all(f["start"] == w["start"] for f, w in zip(fitted, words))
    ok, detail, _ev = _validate_caption_words(
        # non-uniform spacing so only the overshoot rule is under test
        [{"word": "a", "start": 0.0, "end": 0.31}] + fitted, video_dur
    )
    assert ok is True, detail


def test_clamp_leaves_in_range_words_and_input_unmodified():
    from utils.caption_generator import clamp_caption_words_to_duration

    words = [{"word": "a", "start": 0.0, "end": 0.5}]
    out = clamp_caption_words_to_duration(words, 10.0)
    assert out == words and out is not words
    assert clamp_caption_words_to_duration(words, None) == words
