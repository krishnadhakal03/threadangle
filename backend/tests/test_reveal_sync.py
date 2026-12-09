"""#141 — data-page reveals must not run ahead of the voice.

Word timings are real values from the v4 fire-drill words_abs.json
(page B lines, spoken 25.76s "Close doors…", and page C "60%" 33.70s).
The early fixture uses the reveal times the shipped v4 actually had
(COMPARISON_V3_V4.md): 24.0s and 30.0s.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from utils.quality_evaluator import evaluate_creative  # noqa: E402
from utils.reveal_sync import (  # noqa: E402
    REVEAL_TOLERANCE_S,
    check_reveals,
    load_words_abs,
    reveal_time_for_phrase,
)

WORDS = [
    {"word": "Get", "start": 24.8, "end": 24.84},
    {"word": "out.", "start": 24.84, "end": 25.14},
    {"word": "Stay", "start": 25.14, "end": 25.28},
    {"word": "out.", "start": 25.28, "end": 25.76},
    {"word": "Close", "start": 25.76, "end": 25.86},
    {"word": "doors", "start": 25.86, "end": 26.02},
    {"word": "behind", "start": 26.02, "end": 26.28},
    {"word": "you.", "start": 26.28, "end": 26.5},
    {"word": "by", "start": 33.56, "end": 33.7},
    {"word": "60%.", "start": 33.7, "end": 34.3},
]

EARLY = [  # what shipped v4 did
    {"id": "page-b-close-doors", "at_s": 24.0, "phrase": "Close doors behind you"},
    {"id": "page-c-60pct", "at_s": 30.0, "phrase": "60%"},
]
IN_SYNC = [
    {"id": "page-b-close-doors", "at_s": 25.76, "phrase": "Close doors behind you"},
    {"id": "page-c-60pct", "at_s": 33.7, "phrase": "60%"},
]


def test_tolerance_matches_whisper_parity():
    assert REVEAL_TOLERANCE_S == 0.15


def test_in_sync_reveals_pass():
    assert check_reveals(IN_SYNC, WORDS) == []


def test_reveal_after_word_passes():
    assert check_reveals([{"id": "x", "at_s": 26.5, "phrase": "Close doors"}], WORDS) == []


def test_reveal_within_tolerance_passes():
    r = [{"id": "x", "at_s": 25.76 - 0.15, "phrase": "Close doors"}]
    assert check_reveals(r, WORDS) == []


def test_early_reveals_fail():
    bad = check_reveals(EARLY, WORDS)
    assert [v["id"] for v in bad] == ["page-b-close-doors", "page-c-60pct"]
    assert bad[0]["early_by_s"] == pytest.approx(1.76)
    assert bad[1]["early_by_s"] == pytest.approx(3.7)


def test_just_past_tolerance_fails():
    r = [{"id": "x", "at_s": 25.76 - 0.16, "phrase": "Close doors"}]
    assert check_reveals(r, WORDS)[0]["problem"] == "early"


def test_unanchored_and_unspoken_reveals_fail():
    bad = check_reveals([{"id": "a", "at_s": 30.0},
                         {"id": "b", "at_s": 30.0, "phrase": "never said"}], WORDS)
    assert [v["problem"] for v in bad] == ["unanchored", "phrase_not_spoken"]


def test_occurrence_selects_later_word():
    assert reveal_time_for_phrase(WORDS, "out", occurrence=1) == 25.28
    assert reveal_time_for_phrase(WORDS, "stay out") == 25.14


def test_load_words_abs_is_verbatim(tmp_path):
    p = tmp_path / "w.json"
    p.write_text(json.dumps({"s07": [{"t": "Close", "s": 25.76, "e": 25.86}]}))
    assert load_words_abs(p) == [{"word": "Close", "start": 25.76, "end": 25.86}]


def _c4(reveals):
    out = evaluate_creative(
        scenes=[{"idx": 1, "start_s": 0, "end_s": 3, "narration": "x"}],
        reveals=reveals, word_timings=WORDS)
    return next(c for c in out if c["id"] == "C4")


def test_C4_flags_early_reveals():
    c4 = _c4(EARLY)
    assert c4["status"] == "flag"
    assert "page-c-60pct (3.7s early)" in c4["detail"]
    assert len(c4["evidence"]["reveal_violations"]) == 2


def test_C4_passes_in_sync_reveals():
    assert _c4(IN_SYNC)["status"] == "pass"


def test_C4_unchanged_without_reveals():
    assert "reveal_violations" not in _c4(None)["evidence"]
