"""Reveal-sync rule (#141): a data-page reveal (line, number, bar, stat)
may never appear earlier than the word that introduces it is spoken,
minus a small tolerance.

Single source of truth: word timings are the same ``{"word", "start",
"end"}`` dicts the caption pipeline uses (``caption_generator.
_whisper_word_timings``). ``load_words_abs`` adapts the Remotion
``words_abs.json`` shape (``{"t","s","e"}`` per scene) to that shape
without altering any number. Reveal times are DERIVED from those words
(``reveal_time_for_phrase``) — never hand-written, never a proportional
sentence split, never a scene-start offset.
"""
from __future__ import annotations

import json
from pathlib import Path

from utils.caption_generator import _normalize_word_token

# Same tolerance as the base-vs-small Whisper parity check
# (tests/test_whisper_gpu.py PARITY_TOLERANCE_S).
REVEAL_TOLERANCE_S = 0.15


def load_words_abs(path: str | Path) -> list[dict]:
    """Flatten ``words_abs.json`` ({scene: [{t,s,e}]}) into caption-style
    word timings, ordered by start time. Values are copied verbatim."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    words = [
        {"word": w["t"], "start": float(w["s"]), "end": float(w["e"])}
        for scene in raw.values()
        for w in scene
    ]
    return sorted(words, key=lambda w: w["start"])


def reveal_time_for_phrase(
    words: list[dict], phrase: str, occurrence: int = 0, after_s: float = 0.0
) -> float | None:
    """Start time of the first word of ``phrase`` in ``words`` (the
    ``occurrence``-th match starting at or after ``after_s``), or None
    if the phrase is not spoken. Matching uses the caption pipeline's
    own token normaliser."""
    target = [_normalize_word_token(t) for t in phrase.split()]
    target = [t for t in target if t]
    if not target:
        return None
    toks = [_normalize_word_token(w.get("word", "")) for w in words]
    seen = 0
    for i in range(len(words) - len(target) + 1):
        if float(words[i]["start"]) < after_s:
            continue
        if toks[i:i + len(target)] == target:
            if seen == occurrence:
                return float(words[i]["start"])
            seen += 1
    return None


def check_reveals(
    reveals: list[dict], words: list[dict], tolerance_s: float = REVEAL_TOLERANCE_S
) -> list[dict]:
    """Return the violations of the reveal-sync rule (empty list = OK).

    Each reveal: ``{"id", "at_s", "phrase", optional "occurrence",
    "after_s"}`` where ``at_s`` is when the reveal appears on screen and
    ``phrase`` is the spoken text that introduces it. A reveal is a
    violation when ``at_s < spoken_start - tolerance_s``, when it has no
    phrase anchor (cannot be tied to a word timing), or when its phrase
    is never spoken.
    """
    out: list[dict] = []
    for r in reveals:
        rid = r.get("id")
        phrase = r.get("phrase")
        if not phrase:
            out.append({"id": rid, "problem": "unanchored", "at_s": r.get("at_s")})
            continue
        spoken = reveal_time_for_phrase(
            words, phrase, int(r.get("occurrence", 0)), float(r.get("after_s", 0.0))
        )
        if spoken is None:
            out.append({"id": rid, "problem": "phrase_not_spoken", "phrase": phrase,
                        "at_s": r.get("at_s")})
            continue
        at = float(r["at_s"])
        if at < spoken - tolerance_s:
            out.append({"id": rid, "problem": "early", "phrase": phrase,
                        "at_s": at, "spoken_s": spoken,
                        "early_by_s": round(spoken - at, 3)})
    return out
