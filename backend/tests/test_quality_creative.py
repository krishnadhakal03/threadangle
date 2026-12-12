"""Phase 4, Gate 5 — creative checks C1–C8 tests.

C1–C8 run on fixture Shot Plans (plain dicts, no DB, no video
render except the determinism test, which scores one real file
twice). Every check is deterministic: the same plan scored twice
gives an identical report.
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
    evaluate_creative,
    evaluate_video,
)

DURATION = 2.0

GOOD_WORDS = [
    {"word": "Can", "start": 0.05, "end": 0.34},
    {"word": "you", "start": 0.38, "end": 0.61},
    {"word": "pass", "start": 0.66, "end": 1.04},
    {"word": "the", "start": 1.10, "end": 1.27},
    {"word": "test", "start": 1.33, "end": 1.86},
]

SOURCED_EVIDENCE = [
    {
        "claim_text": "Top fifth 45% lower mortality",
        "source": "Wu et al. JAMA 2026",
        "status": "sourced",
        "verdict": "sourced",
        "flagged": False,
    },
    {
        "claim_text": "Chair-stand predicts falls",
        "source": "Studenski 2011",
        "status": "sourced",
        "verdict": "sourced",
        "flagged": False,
    },
]


def _good_scenes() -> list[dict]:
    """Hook 0–3s, body 3–6s, CTA 6–9s — a well-formed plan."""
    return [
        {
            "idx": 0,
            "start_s": 0.0,
            "end_s": 3.0,
            "part": "hook",
            "narration_text": "Can you pass the chair-stand test?",
            "on_screen_text": "CAN YOU PASS?",
            "visual_description": "Hero close-up mid-test",
            "asset_source": "stock",
            "asset_ref": "https://example.com/clip.mp4",
        },
        {
            "idx": 1,
            "start_s": 3.0,
            "end_s": 6.0,
            "part": "body",
            "narration_text": "Stand up ten times in thirty seconds, arms crossed.",
            "on_screen_text": "TEN TIMES",
            "visual_description": "Five people, one fails",
            "asset_source": "motion-plate",
            "asset_ref": None,
        },
        {
            "idx": 2,
            "start_s": 6.0,
            "end_s": 9.0,
            "part": "cta",
            "narration_text": "Try it now and comment your count.",
            "on_screen_text": "YOUR TURN",
            "visual_description": "Same subject, direct to camera",
            "asset_source": "stock",
            "asset_ref": "https://example.com/clip2.mp4",
        },
    ]


def _by_id(checks: list[dict]) -> dict[str, dict]:
    return {c["id"]: c for c in checks}


def _good_audio() -> dict:
    return {"has_audio": True, "loudness_lufs": -18.0, "true_peak_dbtp": -3.0}


# ── C1 hook clarity ─────────────────────────────────────────────────────────

def test_C1_hook_with_question_passes():
    checks = _by_id(
        evaluate_creative(
            scenes=_good_scenes(),
            hook_text="Can you pass the chair-stand test?",
        )
    )
    assert checks["C1"]["status"] == "pass"
    assert checks["C1"]["score"] == 1.0


def test_C1_hook_without_payoff_or_question_flags():
    scenes = _good_scenes()
    scenes[0]["narration_text"] = "Welcome back to the channel."
    checks = _by_id(
        evaluate_creative(scenes=scenes, hook_text="Welcome back to the channel.")
    )
    assert checks["C1"]["status"] == "flag"
    assert checks["C1"]["score"] == 0.5


def test_C1_empty_hook_flags_zero():
    checks = _by_id(evaluate_creative(scenes=[], hook_text=""))
    assert checks["C1"]["status"] == "flag"
    assert checks["C1"]["score"] == 0.0


# ── C2 visual relevance ─────────────────────────────────────────────────────

def test_C2_surfaces_per_beat_heuristic_scores():
    checks = _by_id(
        evaluate_creative(scenes=_good_scenes(), evidence=SOURCED_EVIDENCE)
    )
    c2 = checks["C2"]
    assert c2["status"] == "pass"
    per_beat = c2["evidence"]["per_beat"]
    assert [b["scene_idx"] for b in per_beat] == [0, 1, 2]
    assert all("score" in b and "reasoning" in b for b in per_beat)
    # The hook beat scores highest (position 10 in the heuristic).
    assert per_beat[0]["score"] >= per_beat[1]["score"]


def test_C2_empty_narration_flags_the_beat():
    scenes = _good_scenes()
    scenes[1]["narration_text"] = ""
    scenes[1]["on_screen_text"] = ""
    scenes[1]["visual_description"] = ""
    checks = _by_id(evaluate_creative(scenes=scenes))
    assert checks["C2"]["status"] == "flag"
    assert "scene 1" in checks["C2"]["detail"]


# ── C3 story progression ────────────────────────────────────────────────────

def test_C3_repeated_claim_flags():
    scenes = _good_scenes()
    scenes[1]["narration_text"] = "Can you pass the chair-stand test?"
    checks = _by_id(evaluate_creative(scenes=scenes))
    assert checks["C3"]["status"] == "flag"
    assert "scene 1" in checks["C3"]["detail"]


def test_C3_distinct_beats_pass():
    checks = _by_id(evaluate_creative(scenes=_good_scenes()))
    assert checks["C3"]["status"] == "pass"


# ── C4 pacing ───────────────────────────────────────────────────────────────

def test_C4_all_scenes_2_to_5s_pass():
    checks = _by_id(evaluate_creative(scenes=_good_scenes()))
    assert checks["C4"]["status"] == "pass"
    assert checks["C4"]["score"] == 1.0


def test_C4_overlong_scene_flags():
    scenes = _good_scenes()
    scenes[1]["end_s"] = 11.0  # 8s body scene, no cut for 8s
    scenes[2]["start_s"] = 11.0
    scenes[2]["end_s"] = 14.0
    checks = _by_id(evaluate_creative(scenes=scenes))
    assert checks["C4"]["status"] == "flag"
    assert "scene 1" in checks["C4"]["detail"]
    assert checks["C4"]["score"] < 1.0


# ── C5 visual variety ───────────────────────────────────────────────────────

def test_C5_three_consecutive_same_treatment_flags():
    scenes = _good_scenes()
    for s in scenes:
        s["asset_source"] = "stock"
        s["asset_ref"] = None  # unknown clip identity = same treatment
    checks = _by_id(evaluate_creative(scenes=scenes))
    assert checks["C5"]["status"] == "flag"
    assert checks["C5"]["evidence"]["max_run"] == 3


def test_C5_alternating_treatments_pass():
    checks = _by_id(evaluate_creative(scenes=_good_scenes()))
    assert checks["C5"]["status"] == "pass"


def test_C5_distinct_stock_clips_are_distinct_treatments():
    """Issue #175: ten different stock clips are visual variety, not
    one treatment repeated."""
    scenes = _good_scenes()
    for n, s in enumerate(scenes):
        s["asset_source"] = "stock"
        s["asset_ref"] = f"https://videos.pexels.com/clip-{n}.mp4"
    checks = _by_id(evaluate_creative(scenes=scenes))
    assert checks["C5"]["status"] == "pass"


def test_C5_same_stock_clip_repeated_flags():
    scenes = _good_scenes()
    for s in scenes:
        s["asset_source"] = "stock"
        s["asset_ref"] = "https://videos.pexels.com/same.mp4"
    checks = _by_id(evaluate_creative(scenes=scenes))
    assert checks["C5"]["status"] == "flag"
    assert checks["C5"]["evidence"]["max_run"] == 3


def test_C5_motion_plates_share_one_treatment():
    scenes = _good_scenes()
    for n, s in enumerate(scenes):
        s["asset_source"] = "motion-plate"
        s["asset_ref"] = f"plate-{n}"
    checks = _by_id(evaluate_creative(scenes=scenes))
    assert checks["C5"]["status"] == "flag"


# ── C6 audio quality ────────────────────────────────────────────────────────

def test_C6_loudness_in_range_and_no_clipping_pass():
    checks = _by_id(
        evaluate_creative(scenes=_good_scenes(), audio_metrics=_good_audio())
    )
    assert checks["C6"]["status"] == "pass"
    assert checks["C6"]["score"] == 1.0
    # Music ducking is stated as unmeasured, never claimed.
    assert "not measured" in checks["C6"]["detail"]


def test_C6_quiet_narration_flags():
    checks = _by_id(
        evaluate_creative(
            scenes=_good_scenes(),
            audio_metrics={"loudness_lufs": -30.0, "true_peak_dbtp": -3.0},
        )
    )
    assert checks["C6"]["status"] == "flag"
    assert checks["C6"]["score"] == 0.5


def test_C6_no_audio_metrics_skips():
    checks = _by_id(evaluate_creative(scenes=_good_scenes()))
    assert checks["C6"]["status"] == "skipped"
    assert checks["C6"]["score"] is None


# ── C7 ending / payoff ──────────────────────────────────────────────────────

def test_C7_payoff_in_final_3s_with_cta_passes():
    checks = _by_id(
        evaluate_creative(scenes=_good_scenes(), duration_s=9.0)
    )
    assert checks["C7"]["status"] == "pass"
    assert checks["C7"]["score"] == 1.0


def test_C7_no_payoff_in_final_3s_flags():
    scenes = _good_scenes()
    scenes[2]["part"] = "body"
    scenes[2]["narration_text"] = "And that is how it works."
    scenes[2]["on_screen_text"] = "THE END"
    checks = _by_id(evaluate_creative(scenes=scenes, duration_s=9.0))
    assert checks["C7"]["status"] == "flag"
    assert checks["C7"]["score"] == 0.0


# ── C8 unsupported claims ───────────────────────────────────────────────────

def test_C8_all_claims_sourced_passes():
    checks = _by_id(
        evaluate_creative(scenes=_good_scenes(), evidence=SOURCED_EVIDENCE)
    )
    assert checks["C8"]["status"] == "pass"
    assert checks["C8"]["score"] == 1.0


def test_C8_flagged_claim_counts_as_accounted():
    evidence = SOURCED_EVIDENCE + [
        {
            "claim_text": "Everyone can do this at home",
            "source": None,
            "status": "needs-source",
            "verdict": "needs-source",
            "flagged": True,
        }
    ]
    checks = _by_id(
        evaluate_creative(scenes=_good_scenes(), evidence=evidence)
    )
    assert checks["C8"]["status"] == "pass"


def test_C8_unsourced_and_unflagged_claim_flags():
    evidence = SOURCED_EVIDENCE + [
        {
            "claim_text": "Doctors hate this one trick",
            "source": None,
            "status": "needs-source",
            "verdict": "needs-source",
            "flagged": False,
        }
    ]
    checks = _by_id(
        evaluate_creative(scenes=_good_scenes(), evidence=evidence)
    )
    assert checks["C8"]["status"] == "flag"
    assert "Doctors hate" in checks["C8"]["detail"]


def test_C8_accepts_evidence_json_string():
    checks = _by_id(
        evaluate_creative(
            scenes=_good_scenes(),
            evidence=json.dumps(SOURCED_EVIDENCE),
        )
    )
    assert checks["C8"]["status"] == "pass"


def test_C8_no_evidence_skips():
    checks = _by_id(evaluate_creative(scenes=_good_scenes(), evidence=None))
    assert checks["C8"]["status"] == "skipped"


def test_C8_no_claims_passes():
    checks = _by_id(evaluate_creative(scenes=_good_scenes(), evidence=[]))
    assert checks["C8"]["status"] == "pass"


# ── Creative flags never block export + determinism ─────────────────────────

def test_creative_flags_never_block_export(tmp_path):
    """A plan with creative flags but a clean video: the report
    carries the flags and export_blocked stays False."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=size=1080x1920:rate=30:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-filter:a", "volume=1.0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-movflags", "+faststart",
            str(tmp_path / "good.mp4"),
        ],
        check=True, timeout=120,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    scenes = [
        {
            "idx": 0, "start_s": 0.0, "end_s": 1.0, "part": "hook",
            "narration_text": "Welcome back to the channel.",
            "on_screen_text": "HELLO",
            "visual_description": "Host on camera",
            "asset_source": "stock",
            "asset_ref": str(tmp_path / "good.mp4"),
        },
        {
            "idx": 1, "start_s": 1.0, "end_s": 9.0, "part": "body",
            "narration_text": "Welcome back to the channel.",
            "on_screen_text": "HELLO AGAIN",
            "visual_description": "Host on camera",
            "asset_source": "stock",
            "asset_ref": str(tmp_path / "good.mp4"),
        },
    ]
    report = evaluate_video(
        str(tmp_path / "good.mp4"),
        planned_duration_s=DURATION,
        scenes=scenes,
        hook_text="Welcome back to the channel.",
        evidence=None,
    )
    assert report["creative_flags"], report["creative"]
    assert report["export_blocked"] is False
    assert report["blocked_by"] == []
    assert_no_promise_language(report)


def test_same_plan_scored_twice_gives_identical_report(tmp_path):
    """Determinism: same video + same plan → identical checks.
    Only ``generated_at`` (metadata, not a score) may differ."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "testsrc=size=1080x1920:rate=30:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-filter:a", "volume=1.0",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            "-movflags", "+faststart",
            str(tmp_path / "good.mp4"),
        ],
        check=True, timeout=120,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    kwargs = dict(
        planned_duration_s=DURATION,
        scenes=_good_scenes(),
        hook_text="Can you pass the chair-stand test?",
        evidence=SOURCED_EVIDENCE,
        caption_words=GOOD_WORDS,
        tmp_dir=str(tmp_path),
    )
    first = evaluate_video(str(tmp_path / "good.mp4"), **kwargs)
    second = evaluate_video(str(tmp_path / "good.mp4"), **kwargs)
    first.pop("generated_at")
    second.pop("generated_at")
    assert first == second
    # The creative half alone is identical too.
    assert evaluate_creative(
        scenes=_good_scenes(),
        hook_text="Can you pass the chair-stand test?",
        evidence=SOURCED_EVIDENCE,
        duration_s=9.0,
        audio_metrics=_good_audio(),
        caption_words=GOOD_WORDS,
    ) == evaluate_creative(
        scenes=_good_scenes(),
        hook_text="Can you pass the chair-stand test?",
        evidence=SOURCED_EVIDENCE,
        duration_s=9.0,
        audio_metrics=_good_audio(),
        caption_words=GOOD_WORDS,
    )
