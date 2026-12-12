"""Caption alignment: number words + partial-alignment fill.

Live failure Dec 11, 2026 (chair-stand first render): script said
"thirty", Whisper heard "30" — the word missed, and the whole scene's
timings were replaced with estimates, failing QA T6 for every word.
"""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.caption_generator import (  # noqa: E402
    _match_scene_word_timings,
    _normalize_word_token,
)


def test_number_words_normalize_to_digits():
    assert _normalize_word_token("thirty") == "30"
    assert _normalize_word_token("forty-five") == "45"
    assert _normalize_word_token("sixty-five") == "65"
    assert _normalize_word_token("nineteen") == "19"
    assert _normalize_word_token("13,423") == "13423"
    assert _normalize_word_token("45%") == "45percent"
    assert _normalize_word_token("%") == "percent"
    assert _normalize_word_token("Count") == "count"


def test_scene_with_number_word_aligns_fully():
    whisper = [
        {"word": "Count", "start": 5.86, "end": 5.98},
        {"word": "how", "start": 5.98, "end": 6.18},
        {"word": "many", "start": 6.18, "end": 6.38},
        {"word": "times", "start": 6.38, "end": 6.70},
        {"word": "in", "start": 6.70, "end": 6.92},
        {"word": "30", "start": 6.92, "end": 7.18},
        {"word": "seconds.", "start": 7.18, "end": 7.70},
    ]
    matched, _nxt, aligned, conf, reason, _mode = _match_scene_word_timings(
        whisper, 0, "Count how many times in thirty seconds.", 5.79, 8.80
    )
    assert aligned == 7
    assert conf == 1.0
    assert reason == "OK"
    assert all(not w.get("estimated") for w in matched)
    assert matched[5]["word"] == "thirty"
    assert matched[5]["start"] == 6.92


def test_partial_alignment_keeps_real_timings():
    """One unmatchable word: neighbours keep Whisper timings, only the
    skipped word is interpolated and marked estimated."""
    whisper = [
        {"word": "Your", "start": 1.0, "end": 1.2},
        {"word": "legs", "start": 1.2, "end": 1.5},
        {"word": "predict", "start": 1.5, "end": 1.9},
        {"word": "more", "start": 1.9, "end": 2.1},
        {"word": "than", "start": 2.1, "end": 2.3},
        {"word": "you", "start": 2.3, "end": 2.45},
        {"word": "think.", "start": 2.45, "end": 2.8},
    ]
    matched, _nxt, aligned, _conf, reason, _mode = _match_scene_word_timings(
        whisper, 0, "Your legs predict zanzibar more than you think.", 0.9, 3.0
    )
    assert reason == "OK"
    assert aligned == 7
    assert len(matched) == 8
    estimated = [w for w in matched if w.get("estimated")]
    assert [w["word"] for w in estimated] == ["zanzibar"]
    real = {w["word"]: w for w in matched if not w.get("estimated")}
    assert real["legs"]["start"] == 1.2
    assert real["more"]["start"] == 1.9
    # Interpolated word sits between its neighbours.
    assert 1.9 <= estimated[0]["start"] < estimated[0]["end"] <= 1.9 + 0.12


def test_doctors_abbreviation_and_plural_stem():
    assert _normalize_word_token("Doctors") == _normalize_word_token("Dr.")
    assert _normalize_word_token("points.") == _normalize_word_token("point")
    assert _normalize_word_token("hands") == _normalize_word_token("hand")
