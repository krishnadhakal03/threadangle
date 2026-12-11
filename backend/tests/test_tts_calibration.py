"""Gate 2 — TTS calibration tests (ThreadAngle 2.0 Phase 2).

Covers ``backend/utils/tts_calibration.py`` (math + constants) and
``backend/scripts/calibrate_tts.py`` (constants-file rewrite).

Calibration status: the constants on this VM are UNMEASURED — Edge TTS
was unreachable from this VM (see ``scripts/calibrate_tts.py``
docstring). So every duration below is a FIXTURE, labelled as such:
fixture durations exercise the MATH (median, residual, estimate,
cross-check) to exact expected values; they are never presented as
measurements. The ±10% check against LIVE synthesis is laptop
acceptance L3, not a VM test. No test here touches the network.
"""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.tts_calibration import (  # noqa: E402
    CORPUS,
    CORPUS_SHA,
    WPM_MEDIAN,
    CHARS_PER_SEC,
    MEASURED,
    PROVENANCE,
    compute_calibration,
    corpus_stats,
    estimate_seconds,
    get_calibration,
)

# ── FIXTURE durations (seconds) for the 10 corpus sentences, in order ──────
# LABELLED FIXTURES — not measurements. Chosen so the median words/sec
# is exactly 22/9 (146.67 WPM) and the worst residual is exactly 1/11
# (9.09%): sentence 3 runs at 8/3 wps, the median pair both at 22/9.
FIXTURE_DURATIONS = [2.0, 3.0, 6.0, 5.0, 5.0, 9.0, 7.0, 4.5, 6.5, 8.5]

EXPECTED_WORDS_PER_SENTENCE = [5, 7, 16, 13, 12, 22, 17, 11, 16, 20]


def _fixture_measurements():
    return [
        {"text": sentence, "duration_s": duration}
        for sentence, duration in zip(CORPUS, FIXTURE_DURATIONS)
    ]


# ── Corpus (Appendix C, verbatim) ───────────────────────────────────────────

def test_corpus_is_the_ten_fixed_appendix_c_sentences():
    assert len(CORPUS) == 10
    assert CORPUS[0] == "Can you pass this test?"
    assert CORPUS[1] == "Stand up from a chair ten times."
    assert CORPUS[2] == (
        "People in the top fifth lived forty-five percent longer in a "
        "study of thirteen thousand adults."
    )
    assert CORPUS[3] == (
        "Your grip strength predicts your future health — here's the "
        "test doctors actually use."
    )
    assert CORPUS[4] == (
        "How long can you stand on one leg with your eyes closed?"
    )
    assert CORPUS[5] == (
        "Three things happen in your body when you hold a wall sit for "
        "sixty seconds, and the third one surprises most people."
    )
    assert CORPUS[6] == (
        "Walk faster, live longer: every zero point one metres per "
        "second cuts mortality by about twelve percent."
    )
    assert CORPUS[7] == (
        "Try it now, count your reps, and comment your number below."
    )
    assert CORPUS[8] == (
        "The chair-stand test takes thirty seconds, needs no equipment, "
        "and reveals more than a blood test."
    )
    assert CORPUS[9] == (
        "If you can't do five chair stands in thirty seconds, talk to "
        "your doctor — and start with one a day."
    )
    # SHA is over the exact text; any rewording changes it.
    assert CORPUS_SHA == hashlib.sha256(
        "\n".join(CORPUS).encode("utf-8")
    ).hexdigest()
    assert CORPUS_SHA == (
        "bf49445c6a59c8f5ee8bbd3ec5f3e4bffe8b6dbf78cc61612333fa25a1988463"
    )


def test_corpus_word_counts_are_the_computed_ones():
    """The plan's parenthetical counts are wrong for sentences 3/4/9/10
    (16/13/16/20, not 18/15/17/21) — the SENTENCES are exact, the
    annotations were miscounted. The test asserts the computed counts
    (139 words total, 770 chars), not the plan's annotations."""
    stats = corpus_stats()
    assert stats["words_per_sentence"] == EXPECTED_WORDS_PER_SENTENCE
    assert stats["total_words"] == 139
    assert stats["total_chars"] == 770
    assert stats["corpus_sha"] == CORPUS_SHA


# ── Constants honesty (unmeasured on this VM) ───────────────────────────────

def test_constants_are_honestly_marked_unmeasured():
    """While Edge TTS is unreachable here, the constants must say so —
    nothing downstream may mistake the placeholder for a measurement."""
    assert MEASURED is False
    assert "UNMEASURED" in PROVENANCE
    assert "pending laptop synthesis" in PROVENANCE
    calibration = get_calibration()
    assert calibration["measured"] is False
    assert calibration["corpus_sha"] == CORPUS_SHA
    assert calibration["measured_at"] is None
    assert calibration["worst_residual_pct"] is None
    # Placeholder derivation is documented, not hidden: 60 / 0.38.
    assert WPM_MEDIAN == pytest.approx(60 / 0.38, abs=0.01)
    assert CHARS_PER_SEC == pytest.approx(
        (60 / 0.38) / 60 * (770 / 139), abs=0.01
    )


# ── Calibration math (fixture durations → exact values) ─────────────────────

def test_compute_calibration_median_and_residual_from_fixtures():
    result = compute_calibration(
        _fixture_measurements(),
        voice="en-US-GuyNeural",
        measured_at="2026-12-02",
        edge_tts_version="7.2.1",
    )
    # Median words/sec is exactly 22/9 (sentences 6 and 8 both run at
    # 22/9 wps, straddling the even-count median).
    assert result.wpm_median == pytest.approx(22 / 9 * 60, abs=0.001)
    assert result.wpm_median == pytest.approx(146.667, abs=0.001)
    # Median chars/sec: sorted cps middle pair (11.5, 14.615…) → 13.0556.
    assert result.chars_per_sec == pytest.approx(13.0556, abs=0.001)
    # Worst residual: sentence 3 at 8/3 wps vs median 22/9 → 1/11.
    assert result.worst_residual_pct == pytest.approx(100 / 11, abs=0.001)
    assert result.voice == "en-US-GuyNeural"
    assert result.measured_at == "2026-12-02"
    assert result.edge_tts_version == "7.2.1"
    assert len(result.per_sentence) == 10
    assert result.per_sentence[0]["words"] == 5
    assert result.per_sentence[0]["duration_s"] == 2.0
    assert result.per_sentence[0]["words_per_sec"] == pytest.approx(2.5)
    assert result.as_dict()["corpus_sha"] == CORPUS_SHA


def test_compute_calibration_rejects_bad_measurements():
    base = _fixture_measurements()
    # Wrong count.
    with pytest.raises(ValueError, match="got 9"):
        compute_calibration(
            base[:9],
            voice="en-US-GuyNeural",
            measured_at="2026-12-02",
            edge_tts_version="7.2.1",
        )
    # Sentence text does not match the fixed corpus.
    tampered = _fixture_measurements()
    tampered[0] = {"text": "Can you pass this other test?", "duration_s": 2.0}
    with pytest.raises(ValueError, match="does not match the fixed corpus"):
        compute_calibration(
            tampered,
            voice="en-US-GuyNeural",
            measured_at="2026-12-02",
            edge_tts_version="7.2.1",
        )
    # Non-positive duration.
    zeroed = _fixture_measurements()
    zeroed[4] = {"text": CORPUS[4], "duration_s": 0}
    with pytest.raises(ValueError, match="no positive duration"):
        compute_calibration(
            zeroed,
            voice="en-US-GuyNeural",
            measured_at="2026-12-02",
            edge_tts_version="7.2.1",
        )


# ── Estimate math ───────────────────────────────────────────────────────────

def test_estimate_seconds_words_based_with_chars_cross_check():
    # 139 words (the whole corpus) at the fixture median 146.667 WPM
    # → 139 / (146.667/60) = 56.86s; chars 779 (770 + 9 newlines) /
    # 13.0556 = 59.67s.
    est = estimate_seconds(
        "\n".join(CORPUS), wpm=22 / 9 * 60, chars_per_sec=13.055555555555555
    )
    assert est.words == 139
    assert est.chars == 779
    assert est.seconds == pytest.approx(56.86, abs=0.05)
    assert est.words_seconds == pytest.approx(56.86, abs=0.05)
    assert est.chars_seconds == pytest.approx(59.67, abs=0.05)
    # The two agree within 15% → no cross-check failure.
    assert est.cross_check_failed is False
    assert est.disagreement_pct == pytest.approx(4.93, abs=0.2)


def test_estimate_seconds_cross_check_failure_words_figure_wins():
    # A beat of many short words ("a a a …") vs few long words: the
    # chars-based figure diverges >15% and the words-based one wins.
    text = " ".join(["a"] * 60)  # 60 words, 119 chars
    est = estimate_seconds(text, wpm=150.0, chars_per_sec=14.0)
    assert est.words_seconds == pytest.approx(24.0, abs=0.01)
    assert est.chars_seconds == pytest.approx(8.5, abs=0.01)
    assert est.cross_check_failed is True
    assert est.disagreement_pct == pytest.approx(64.58, abs=0.1)
    assert est.seconds == est.words_seconds  # words-based wins


def test_estimate_seconds_empty_text_is_zero():
    est = estimate_seconds("")
    assert est.words == 0
    assert est.seconds == 0.0
    assert est.cross_check_failed is False


# ── Constants-file rewrite (calibrate_tts.py, tmp copy — never the real file)

def test_write_constants_rewrites_only_the_generated_block(tmp_path, monkeypatch):
    import scripts.calibrate_tts as calib

    real_text = (BACKEND_DIR / "utils" / "tts_calibration.py").read_text(
        encoding="utf-8"
    )
    copy_path = tmp_path / "tts_calibration.py"
    copy_path.write_text(real_text, encoding="utf-8")
    monkeypatch.setattr(calib, "CONSTANTS_PATH", copy_path)

    result = compute_calibration(
        _fixture_measurements(),
        voice="en-US-GuyNeural",
        measured_at="2026-12-02",
        edge_tts_version="7.2.1",
    )
    calib.write_constants(result)

    rewritten = copy_path.read_text(encoding="utf-8")
    assert "WPM_MEDIAN: float = 146.67" in rewritten
    assert "CHARS_PER_SEC: float = 13.06" in rewritten
    assert 'VOICE: str = "en-US-GuyNeural"' in rewritten
    assert 'MEASURED_AT: str | None = "2026-12-02"' in rewritten
    assert 'EDGE_TTS_VERSION: str | None = "7.2.1"' in rewritten
    assert "WORST_RESIDUAL_PCT: float | None = 9.09" in rewritten
    assert "MEASURED: bool = True" in rewritten
    assert "MEASURED 2026-12-02" in rewritten
    # Everything outside the generated block is byte-identical.
    before = real_text.split("# BEGIN GENERATED CONSTANTS")[0]
    after = real_text.split("# END GENERATED CONSTANTS")[1]
    assert rewritten.startswith(before)
    assert rewritten.endswith("# END GENERATED CONSTANTS" + after)


def test_write_constants_refuses_without_markers(tmp_path, monkeypatch):
    import scripts.calibrate_tts as calib

    bad_path = tmp_path / "tts_calibration.py"
    bad_path.write_text("# no markers here\nWPM_MEDIAN = 1\n", encoding="utf-8")
    monkeypatch.setattr(calib, "CONSTANTS_PATH", bad_path)
    result = compute_calibration(
        _fixture_measurements(),
        voice="en-US-GuyNeural",
        measured_at="2026-12-02",
        edge_tts_version="7.2.1",
    )
    with pytest.raises(RuntimeError, match="markers not found"):
        calib.write_constants(result)


# ── gTTS block (#163) ───────────────────────────────────────────────────────

def test_gtts_constants_are_measured_with_provenance():
    from utils.tts_calibration import get_gtts_calibration

    cal = get_gtts_calibration()
    assert cal["measured"] is True
    assert cal["provenance"].startswith("MEASURED ")
    assert "gtts" in cal["provenance"]
    assert cal["gtts_version"]
    assert cal["measured_at"]
    assert cal["corpus_sha"] == CORPUS_SHA
    # Slower than the unmeasured Edge placeholder (~157.89 WPM).
    assert cal["wpm_median"] < WPM_MEDIAN


def test_estimate_seconds_gtts_provider_uses_gtts_constants():
    from utils.tts_calibration import GTTS_WPM_MEDIAN

    text = "one two three four five six seven eight nine ten"
    est = estimate_seconds(text, provider="gtts")
    assert est.words_seconds == pytest.approx(10 / (GTTS_WPM_MEDIAN / 60), abs=0.01)


def test_write_gtts_constants_rewrites_only_gtts_block(tmp_path, monkeypatch):
    import scripts.calibrate_tts as calib

    real_text = (BACKEND_DIR / "utils" / "tts_calibration.py").read_text(
        encoding="utf-8"
    )
    copy_path = tmp_path / "tts_calibration.py"
    copy_path.write_text(real_text, encoding="utf-8")
    monkeypatch.setattr(calib, "CONSTANTS_PATH", copy_path)
    result = compute_calibration(
        _fixture_measurements(),
        voice="gtts-en",
        measured_at="2026-12-11",
        edge_tts_version="2.5.4",
    )
    calib.write_gtts_constants(result)
    rewritten = copy_path.read_text(encoding="utf-8")
    assert "GTTS_WPM_MEDIAN: float = 146.67" in rewritten
    assert 'GTTS_VERSION: str | None = "2.5.4"' in rewritten
    assert "GTTS_MEASURED: bool = True" in rewritten
    before = real_text.split("# BEGIN GTTS GENERATED CONSTANTS")[0]
    after = real_text.split("# END GTTS GENERATED CONSTANTS")[1]
    assert rewritten.startswith(before)
    assert rewritten.endswith("# END GTTS GENERATED CONSTANTS" + after)


# ── #148: pyttsx3 set + provider mapping ───────────────────────────────────

def test_pyttsx3_constants_are_measured_with_provenance():
    from utils.tts_calibration import get_pyttsx3_calibration

    cal = get_pyttsx3_calibration()
    assert cal["measured"] is True
    assert cal["provenance"].startswith("MEASURED")
    assert "pyttsx3" in cal["provenance"]
    assert cal["pyttsx3_version"]
    assert cal["measured_at"]
    assert CORPUS_SHA[:12] in cal["provenance"]
    assert cal["wpm_median"] != WPM_MEDIAN  # not the Edge placeholder


def test_estimate_seconds_pyttsx3_uses_pyttsx3_constants():
    from utils.tts_calibration import get_pyttsx3_calibration

    text = "one two three four five six seven eight nine ten"
    est = estimate_seconds(text, provider="pyttsx3")
    wpm = get_pyttsx3_calibration()["wpm_median"]
    assert est.seconds == pytest.approx(10 / (wpm / 60.0), abs=1e-3)
    assert est.calibration_set == "pyttsx3"
    assert est.measured is True and est.fallback is False


@pytest.mark.parametrize(
    "recorded,expected_set,measured",
    [
        ("edge", "edge", False),
        ("edge_tts", "edge", False),  # what voice_gen records
        ("EDGE_TTS", "edge", False),
        ("gtts", "gtts", True),
        ("pyttsx3", "pyttsx3", True),
        ("kokoro", "kokoro", False),
    ],
)
def test_recorded_provider_names_map_to_constant_sets(
    recorded, expected_set, measured
):
    est = estimate_seconds("a b c d e f", provider=recorded)
    assert est.calibration_set == expected_set
    assert est.measured is measured
    assert est.fallback is False


@pytest.mark.parametrize("provider", ["elevenlabs", "free", "silent", "nope"])
def test_providers_without_constants_fall_back_flagged(provider):
    est = estimate_seconds("a b c d e f", provider=provider)
    assert est.fallback is True
    assert est.measured is False
    assert est.calibration_set == "edge"
    assert est.seconds == estimate_seconds("a b c d e f").seconds


def test_explicit_wpm_override_is_not_reported_measured():
    est = estimate_seconds("a b c", provider="gtts", wpm=150.0)
    assert est.measured is False


def test_get_all_calibrations_covers_every_provider():
    from utils.tts_calibration import get_all_calibrations

    allc = get_all_calibrations()
    assert set(allc) == {"edge", "gtts", "pyttsx3", "kokoro", "elevenlabs"}
    assert allc["elevenlabs"]["measured"] is False


def test_write_pyttsx3_constants_rewrites_only_pyttsx3_block(tmp_path, monkeypatch):
    sys.path.insert(0, str(BACKEND_DIR))
    import scripts.calibrate_tts as calib

    target = tmp_path / "tts_calibration.py"
    original = calib.CONSTANTS_PATH.read_text(encoding="utf-8")
    target.write_text(original, encoding="utf-8")
    monkeypatch.setattr(calib, "CONSTANTS_PATH", target)
    result = compute_calibration(
        [{"text": s, "duration_s": d} for s, d in zip(CORPUS, FIXTURE_DURATIONS)],
        voice="default",
        measured_at="2030-01-01",
        edge_tts_version="9.9",
    )
    calib.write_pyttsx3_constants(result)
    new = target.read_text(encoding="utf-8")
    assert 'PYTTSX3_VERSION: str | None = "9.9"' in new
    assert "PYTTSX3_MEASURED: bool = True" in new

    def _outside(text):
        a = text.index("# BEGIN PYTTSX3")
        b = text.index("# END PYTTSX3")
        return text[:a], text[b:]

    assert _outside(new)[0] == _outside(original)[0]
    assert _outside(new)[1] == _outside(original)[1]
