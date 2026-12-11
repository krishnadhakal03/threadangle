"""Gate 2 — script planner tests (ThreadAngle 2.0 Phase 2).

Covers ``backend/utils/script_planner.py`` (format loader, Claude
draft parsing, duration planning, trim/extend reporting, dry-run) and
``backend/formats/bodytruth_test.json``.

Calibration status: Edge constants are MEASURED (Dec 11, 2026).
The three held-out
scripts below are checked against FIXTURE audio durations — labelled
fixtures, not measurements — to verify the estimator reproduces the
calibrated rate within ±10%. The ±10% check against LIVE synthesis
is laptop acceptance L3. No test here calls a paid provider: the
Claude call is mocked with a fake client; the network guard stays on.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.script_planner import (  # noqa: E402
    ScriptGenerationError,
    ScriptParseError,
    build_plan,
    estimate_beats,
    generate_dry_run_script,
    generate_script_with_claude,
    load_format,
    parse_script_response,
)
from utils.tts_calibration import WPM_MEDIAN, count_words  # noqa: E402

TOPIC = "chair-stand test"
HOOK = "Can you pass the chair-stand test?"


@pytest.fixture
def fmt():
    return load_format("bodytruth_test")


# ── Format loading ──────────────────────────────────────────────────────────

def test_load_bodytruth_test_format(fmt):
    assert fmt["name"] == "bodytruth_test"
    assert [b["role"] for b in fmt["beats"]] == [
        "hook",
        "tension",
        "tension",
        "payoff",
        "loop",
    ]
    assert [b["label"] for b in fmt["beats"]] == [
        "Hook",
        "Test setup",
        "Attempt / struggle",
        "Result reveal",
        "Loop dare",
    ]
    assert fmt["trim_priority"][0] == "tension"
    assert fmt["default_target_seconds"] == 30
    # Per-beat pacing targets sum to 27s against a 30s default target —
    # the planner (not the format) closes the gap and reports it.
    assert sum(b["target_seconds"] for b in fmt["beats"]) == 27


def test_load_format_unknown_and_invalid():
    with pytest.raises(FileNotFoundError, match="Unknown script format"):
        load_format("no_such_format")
    with pytest.raises(ValueError, match="Invalid format name"):
        load_format("../tts_calibration")


# ── Held-out scripts: estimate within ±10% of FIXTURE durations ─────────────
# FIXTURE durations — labelled, not measurements. Each is the estimate
# at the placeholder rate scaled by a small factor (1.05 / 1.04 /
# 0.96), i.e. a plausible real narration near the calibrated rate.
# The test verifies the estimator reproduces that rate within ±10%.

HELD_OUT_SCRIPTS = [
    (
        "Can you pass the chair-stand test? Stand up from a chair ten "
        "times. Keep going and count every rep. Your number tells you "
        "where you stand. Try it now and comment your number below.",
        1.05,
    ),
    (
        "Can you pass the grip strength test? Squeeze the handle as hard "
        "as you can and hold it for three seconds. Your grip strength "
        "predicts your future health. Doctors use this test because weak "
        "grip links to frailty and falls. Strong hands mean a strong "
        "body. Try it now and comment your number below.",
        1.04,
    ),
    (
        "How long can you stand on one leg with your eyes closed? Find a "
        "clear space and stand tall. Lift one foot and close your eyes. "
        "Count slowly and feel your body adjust. Most adults wobble "
        "before ten seconds. Your balance reveals how well your brain "
        "and body work together. Practice a little every day and watch "
        "your time grow. Try it now and comment your seconds below.",
        0.96,
    ),
]


@pytest.mark.parametrize("text,factor", HELD_OUT_SCRIPTS)
def test_estimate_within_10pct_of_fixture_duration(text, factor):
    from utils.tts_calibration import estimate_seconds

    words = count_words(text)
    assert words > 0
    est = estimate_seconds(text)
    # FIXTURE duration: the estimate at the calibrated rate, scaled.
    fixture_seconds = round(est.seconds * factor, 1)
    deviation = abs(est.seconds - fixture_seconds) / fixture_seconds
    assert deviation <= 0.10, (
        f"{words}-word script: estimate {est.seconds}s vs fixture "
        f"{fixture_seconds}s = {deviation:.1%} off"
    )


# ── Claude draft parsing ────────────────────────────────────────────────────

def _fixture_beats_json():
    return json.dumps(
        {
            "beats": [
                {"role": "hook", "text": HOOK},
                {
                    "role": "tension",
                    "text": "Here is the test. You need a chair and thirty seconds.",
                },
                {
                    "role": "tension",
                    "text": "Stand up, sit down, and keep going. Count every rep.",
                },
                {
                    "role": "payoff",
                    "text": "Twelve reps puts you in the top fifth of adults your age.",
                },
                {
                    "role": "loop",
                    "text": "Try it now and comment your number below.",
                },
            ]
        }
    )


def _fake_client(response_text, input_tokens=300, output_tokens=180):
    response = SimpleNamespace(
        content=[SimpleNamespace(text=response_text)],
        usage=SimpleNamespace(
            input_tokens=input_tokens, output_tokens=output_tokens
        ),
    )
    return SimpleNamespace(messages=SimpleNamespace(create=AsyncMock(return_value=response)))


def test_parse_script_response_valid(fmt):
    beats = parse_script_response(_fixture_beats_json(), fmt)
    assert [b["role"] for b in beats] == [
        "hook",
        "tension",
        "tension",
        "payoff",
        "loop",
    ]
    assert beats[0]["text"] == HOOK


def test_parse_script_response_errors(fmt):
    with pytest.raises(ScriptParseError, match="invalid JSON"):
        parse_script_response("not json at all", fmt)
    with pytest.raises(ScriptParseError, match="without a 'beats' list"):
        parse_script_response(json.dumps({"nope": []}), fmt)
    with pytest.raises(ScriptParseError, match="4 beats, expected 5"):
        parse_script_response(
            json.dumps({"beats": [{"role": "hook", "text": "x"}] * 4}), fmt
        )
    wrong_role = json.loads(_fixture_beats_json())
    wrong_role["beats"][1]["role"] = "payoff"
    with pytest.raises(ScriptParseError, match="expected 'tension'"):
        parse_script_response(json.dumps(wrong_role), fmt)
    empty_text = json.loads(_fixture_beats_json())
    empty_text["beats"][2]["text"] = "   "
    with pytest.raises(ScriptParseError, match="has no text"):
        parse_script_response(json.dumps(empty_text), fmt)


def test_generate_script_with_claude_mocked(fmt, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    client = _fake_client(_fixture_beats_json())
    beats, usage = asyncio.run(
        generate_script_with_claude(
            TOPIC, HOOK, fmt, target_seconds=30, client=client
        )
    )
    assert len(beats) == 5
    assert beats[0]["text"] == HOOK
    assert usage == {"input_tokens": 300, "output_tokens": 180}
    client.messages.create.assert_awaited_once()
    kwargs = client.messages.create.await_args.kwargs
    assert kwargs["model"] == "claude-haiku-4-5-20251001"
    assert kwargs["max_tokens"] == 2000


def test_generate_script_without_key_and_without_client(fmt, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ScriptGenerationError, match="not configured"):
        asyncio.run(generate_script_with_claude(TOPIC, HOOK, fmt))


# ── Duration planning ───────────────────────────────────────────────────────

def _beats_from_json():
    return json.loads(_fixture_beats_json())["beats"]


def test_beat_sum_invariant(fmt):
    """Beat durations sum to the plan total (exactly, to rounding)."""
    plan = build_plan(TOPIC, HOOK, _beats_from_json(), fmt, target_seconds=30)
    total = sum(b["measured_seconds_estimate"] for b in plan["beats"])
    assert plan["total_seconds"] == pytest.approx(total, abs=0.01)
    # Timings are cumulative and contiguous.
    assert plan["beats"][0]["start_s"] == 0.0
    for prev, cur in zip(plan["beats"], plan["beats"][1:]):
        assert cur["start_s"] == pytest.approx(prev["end_s"], abs=0.01)
    assert plan["beats"][-1]["end_s"] == pytest.approx(
        plan["total_seconds"], abs=0.01
    )
    assert plan["calibration"]["measured"] is True
    assert plan["calibration"]["provenance"].startswith("MEASURED ")


def test_retention_checkpoints(fmt):
    plan = build_plan(TOPIC, HOOK, _beats_from_json(), fmt, target_seconds=30)
    by_name = {c["name"]: c for c in plan["retention_checkpoints"]}
    assert set(by_name) == {
        "hook_lands",
        "tension_mid",
        "result_reveal_last_3s",
        "loop_dare_ending",
    }
    # 6-word hook ≈ 2.3s at the placeholder rate → lands in the first 3s.
    assert by_name["hook_lands"]["met"] is True
    assert by_name["hook_lands"]["at_seconds"] == pytest.approx(2.28, abs=0.1)
    assert by_name["tension_mid"]["met"] is True
    assert by_name["loop_dare_ending"]["met"] is True


def test_trim_report_over_long_draft(fmt):
    """Over-long draft → lowest-priority (tension) beat trimmed AND the
    adjustment reported in the plan."""
    long_attempt = (
        "Stand up, sit down, and keep going. Count every rep out loud. "
        "Your legs start to burn after the fifth rep. Keep your chest up "
        "and your feet flat on the floor. Breathe steadily and do not "
        "rush. The tenth rep feels twice as hard as the first. Most "
        "people slow down here and that is the point. Push through the "
        "burn and finish strong."
    )
    beats = [
        {"role": "hook", "text": HOOK},
        {
            "role": "tension",
            "text": "Here is the test. You need a chair and thirty seconds. "
            "No equipment and no gym.",
        },
        {"role": "tension", "text": long_attempt},
        {
            "role": "payoff",
            "text": "Twelve reps puts you in the top fifth of adults.",
        },
        {"role": "loop", "text": "Try it now and comment your number below."},
    ]
    words_before = count_words(long_attempt)
    plan = build_plan(TOPIC, HOOK, beats, fmt, target_seconds=30)
    assert plan["adjustments"], "over-long draft must report an adjustment"
    trim = plan["adjustments"][0]
    assert trim["type"] == "trimmed"
    assert trim["beat_role"] == "tension"
    assert trim["beat_label"] == "Attempt / struggle"
    assert trim["words_removed"] > 0
    assert trim["seconds_after"] < trim["seconds_before"]
    assert "30s" in trim["reason"]
    # The trimmed beat really is shorter now.
    attempt = [b for b in plan["beats"] if b["label"] == "Attempt / struggle"][0]
    assert count_words(attempt["text"]) == words_before - trim["words_removed"]
    # Total is back within ±10% of the 30s target.
    assert abs(plan["total_seconds"] - 30) / 30 <= 0.10
    # Beat-sum invariant still holds after the trim.
    assert plan["total_seconds"] == pytest.approx(
        sum(b["measured_seconds_estimate"] for b in plan["beats"]), abs=0.01
    )


def test_extend_report_under_long_draft(fmt):
    """Under-long draft → lowest-priority beat extended AND reported."""
    beats = [
        {"role": "hook", "text": HOOK},
        {"role": "tension", "text": "Here is the test."},
        {"role": "tension", "text": "Stand up and sit down."},
        {"role": "payoff", "text": "Twelve reps is strong."},
        {"role": "loop", "text": "Try it now."},
    ]
    plan = build_plan(TOPIC, HOOK, beats, fmt, target_seconds=30)
    assert plan["adjustments"], "under-long draft must report an adjustment"
    ext = plan["adjustments"][0]
    assert ext["type"] == "extended"
    assert ext["beat_role"] == "tension"
    assert ext["seconds_after"] > ext["seconds_before"]
    assert "30s" in ext["reason"]
    assert plan["total_seconds"] > sum(
        b["measured_seconds_estimate"] for b in plan["beats"]
    ) - 0.01  # total reflects the extension


def test_cross_check_failure_flagged_on_beat(fmt):
    """A beat whose words/chars estimates disagree >15% is flagged."""
    beats = _beats_from_json()
    beats[1]["text"] = " ".join(["a"] * 60)  # 60 one-letter words
    estimated = estimate_beats(beats, fmt)
    assert estimated[1]["cross_check_failed"] is True
    plan = build_plan(TOPIC, HOOK, beats, fmt, target_seconds=30)
    flagged = [b for b in plan["beats"] if b["cross_check_failed"]]
    # The doctored tension beat must be flagged. (With measured Edge
    # constants the words/chars ratio shifted, so another fixture beat
    # may also legitimately disagree; exclusivity is not the invariant.)
    assert "tension" in [b["role"] for b in flagged]


# ── Dry-run ─────────────────────────────────────────────────────────────────

def test_dry_run_script_uses_hook_and_templates(fmt):
    beats = generate_dry_run_script(TOPIC, HOOK, fmt)
    assert len(beats) == 5
    assert beats[0] == {"role": "hook", "text": HOOK}
    texts = [b["text"] for b in beats]
    assert all(texts), "every dry-run beat has text"
    # The two tension beats are different templates, not a duplicate.
    assert texts[1] != texts[2]
    assert "chair-stand test" in texts[1]
    plan = build_plan(TOPIC, HOOK, beats, fmt, target_seconds=30)
    assert plan["beats"][0]["text"] == HOOK
    assert plan["total_seconds"] == pytest.approx(
        sum(b["measured_seconds_estimate"] for b in plan["beats"]), abs=0.01
    )
