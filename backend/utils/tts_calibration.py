"""TTS calibration constants + math — Gate 2, ThreadAngle 2.0 Phase 2.

The planner's duration estimates are computed from the REAL Edge TTS
voice — measured, never guessed (plan F2: the proportional
``_SECS_PER_WORD = 0.38`` guess in ``caption_generator.py`` is what
broke Shorts 02/03/04). The calibration protocol is plan Appendix C:
10 fixed sentences, synthesized with the default Edge TTS voice via
the production ``generate_edge_tts_sync()``, each MP3 timed with
ffprobe, median words/sec + chars/sec + worst per-sentence residual.

Per-provider status (task #148, 2026-12-11):

* ``gtts``    — MEASURED (#163).
* ``pyttsx3`` — MEASURED (#148), production path: rate 180, default
  voice, WAV + ``_post_process_voice``; duration of the post-processed
  file.
* ``edge`` (``edge_tts``) — UNMEASURED placeholder. GATED on the user's
  network approval for speech.platform.bing.com (live Edge synthesis
  is not permitted from this VM until then; the laptop is being
  returned). Issue #148's Edge acceptance (MEASURED flips True, ±10%)
  stays open until that approval.
* ``kokoro``  — UNMEASURED placeholder, dormant. GATED on installing
  kokoro + torch and the ~327MB model download (not on this VM).
* ``elevenlabs`` — NO constants exist (paid API, no key, no spend).
  ``estimate_seconds`` falls back to the Edge placeholder for it and
  flags the estimate (``measured=False``, ``fallback=True``).

(Original VM note, 2026-12-02: **UNMEASURED**. Edge TTS
was unreachable from this VM in three attempts (see
``scripts/calibrate_tts.py`` docstring for the exact failures), so
the constants below are PLACEHOLDERS, not measurements:

* ``WPM_MEDIAN`` is derived from the repo's existing caption-fallback
  pace (``_SECS_PER_WORD = 0.38`` → 60 / 0.38 ≈ 157.89 WPM) — a
  documented fallback rate, NOT a measured voice rate.
* ``CHARS_PER_SEC`` is that rate × the corpus's mean chars/word
  (770 chars / 139 words ≈ 5.54) ≈ 14.58 — likewise derived, not
  measured.

``MEASURED`` is False and ``PROVENANCE`` says so in plain language;
``get_calibration()`` reports it, and the script planner includes it
in every plan, so nothing downstream can mistake a placeholder for a
measurement. The planner math is tested against labelled fixture
durations (``test_tts_calibration.py``); the ±10% check against LIVE
synthesis is laptop acceptance L3, not a VM test. Re-measure on the
laptop with ``scripts/calibrate_tts.py`` or
``POST /api/creative/tts-calibration`` — either rewrites ONLY the
generated constants block below (between the markers) and never
edits a constant by hand.
"""
from __future__ import annotations

import hashlib
import logging
import statistics
import subprocess
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# ── Corpus (plan Appendix C — FIXED, verbatim) ─────────────────────────────
# Do not reword any sentence: changing the corpus changes CORPUS_SHA
# and invalidates the constants. (The plan's parenthetical word counts
# are wrong for sentences 3/4/9/10 — 16/13/16/20 words, not 18/15/17/21
# — but the SENTENCES are exact; the counts below are what
# ``count_words()`` computes from them, and the SHA is over the text.)
CORPUS: tuple[str, ...] = (
    "Can you pass this test?",
    "Stand up from a chair ten times.",
    "People in the top fifth lived forty-five percent longer in a study "
    "of thirteen thousand adults.",
    "Your grip strength predicts your future health — here's the test "
    "doctors actually use.",
    "How long can you stand on one leg with your eyes closed?",
    "Three things happen in your body when you hold a wall sit for sixty "
    "seconds, and the third one surprises most people.",
    "Walk faster, live longer: every zero point one metres per second "
    "cuts mortality by about twelve percent.",
    "Try it now, count your reps, and comment your number below.",
    "The chair-stand test takes thirty seconds, needs no equipment, and "
    "reveals more than a blood test.",
    "If you can't do five chair stands in thirty seconds, talk to your "
    "doctor — and start with one a day.",
)

CORPUS_SHA = hashlib.sha256("\n".join(CORPUS).encode("utf-8")).hexdigest()

# ── Generated constants (measured) ─────────────────────────────────────────
# BEGIN GENERATED CONSTANTS — rewritten by scripts/calibrate_tts.py
# (and POST /api/creative/tts-calibration). Never edit by hand.
#: Words per minute, median across the corpus. PLACEHOLDER (unmeasured):
#: derived from the repo's existing caption-fallback pace
#: ``_SECS_PER_WORD = 0.38`` (60 / 0.38), NOT a measured voice rate.
WPM_MEDIAN: float = 157.89
#: Characters per second, median across the corpus. PLACEHOLDER
#: (unmeasured): WPM rate × corpus mean chars/word (770 / 139).
CHARS_PER_SEC: float = 14.58
#: Voice the constants were measured against (or would be).
VOICE: str = "en-US-GuyNeural"
#: Date the constants were measured (ISO date), or None if unmeasured.
MEASURED_AT: str | None = None
#: edge-tts package version used for the measurement.
EDGE_TTS_VERSION: str | None = None
#: Worst per-sentence residual: max |sentence rate − median| / median,
#: as a percentage. None while unmeasured.
WORST_RESIDUAL_PCT: float | None = None
#: False until a real synthesis run has populated the constants above.
MEASURED: bool = False
#: Plain-language provenance. Never present a placeholder as measured.
PROVENANCE: str = "UNMEASURED — pending laptop synthesis"
# END GENERATED CONSTANTS

# ── Kokoro generated constants (measured) ──────────────────────────────
# BEGIN KOKORO GENERATED CONSTANTS — rewritten by
# scripts/calibrate_tts.py --provider kokoro. Never edit by hand.
# The Edge block above is rewritten ONLY by the Edge run; the Kokoro
# block ONLY by the Kokoro run — neither run touches the other
# voice's constants. Same corpus, same math (compute_calibration),
# Kokoro audio instead of Edge audio; duration is measured from the
# WAV header (local_tts.measure_wav_duration_seconds), not ffprobe.
#: Words per minute, median across the corpus. PLACEHOLDER
#: (unmeasured): same fallback derivation as the Edge constants
#: (60 / 0.38), NOT a measured Kokoro rate.
KOKORO_WPM_MEDIAN: float = 157.89
#: Characters per second, median across the corpus. PLACEHOLDER
#: (unmeasured): same fallback derivation as the Edge constants.
KOKORO_CHARS_PER_SEC: float = 14.58
#: Voice the constants were measured against (or would be).
KOKORO_VOICE: str = "af_heart"
#: Date the constants were measured (ISO date), or None if unmeasured.
KOKORO_MEASURED_AT: str | None = None
#: kokoro package version used for the measurement.
KOKORO_VERSION: str | None = None
#: Worst per-sentence residual (%), None while unmeasured.
KOKORO_WORST_RESIDUAL_PCT: float | None = None
#: False until a real Kokoro synthesis run has populated the
#: constants above.
KOKORO_MEASURED: bool = False
#: Plain-language provenance. Never present a placeholder as measured.
KOKORO_PROVENANCE: str = "UNMEASURED — pending laptop synthesis (Kokoro af_heart)"
# END KOKORO GENERATED CONSTANTS

# ── pyttsx3 generated constants (measured) ─────────────────────────────
# BEGIN PYTTSX3 GENERATED CONSTANTS — rewritten by scripts/calibrate_tts.py --provider pyttsx3
# (never by the other provider runs). Never edit by hand.
PYTTSX3_WPM_MEDIAN: float = 199.87
PYTTSX3_CHARS_PER_SEC: float = 17.41
PYTTSX3_VOICE: str = "default"
PYTTSX3_MEASURED_AT: str | None = "2026-12-11"
PYTTSX3_VERSION: str | None = "2.90"
PYTTSX3_WORST_RESIDUAL_PCT: float | None = 21.88
PYTTSX3_MEASURED: bool = True
PYTTSX3_PROVENANCE: str = "MEASURED 2026-12-11 voice default pyttsx3 2.90 corpus bf49445c6a59"
# END PYTTSX3 GENERATED CONSTANTS

# ── gTTS generated constants (measured) ────────────────────────────────
# BEGIN GTTS GENERATED CONSTANTS — rewritten by scripts/calibrate_tts.py --provider gtts
# (never by the Edge or Kokoro runs). Never edit by hand.
GTTS_WPM_MEDIAN: float = 146.86
GTTS_CHARS_PER_SEC: float = 13.57
GTTS_VOICE: str = "gtts-en"
GTTS_MEASURED_AT: str | None = "2026-12-11"
GTTS_VERSION: str | None = "2.5.4"
GTTS_WORST_RESIDUAL_PCT: float | None = 19.84
GTTS_MEASURED: bool = True
GTTS_PROVENANCE: str = "MEASURED 2026-12-11 voice gtts-en gtts 2.5.4 corpus bf49445c6a59"
# END GTTS GENERATED CONSTANTS

#: Disagreement between the words-based and chars-based estimates above
#: which the words-based figure wins and the disagreement is logged.
CROSS_CHECK_TOLERANCE_PCT: float = 15.0


def count_words(text: str) -> int:
    """Word count, same definition as the hook rubric
    (``utils.hook_engine.count_words``): tokens containing at least one
    alphanumeric character; a standalone em-dash is NOT a word."""
    from utils.hook_engine import count_words as _count_words

    return _count_words(text)


def corpus_stats() -> dict:
    """Word/char totals of the fixed corpus (used by the placeholder
    derivation and by tests — pure text facts, not measurements)."""
    words = [count_words(s) for s in CORPUS]
    return {
        "sentences": len(CORPUS),
        "total_words": sum(words),
        "total_chars": sum(len(s) for s in CORPUS),
        "words_per_sentence": words,
        "corpus_sha": CORPUS_SHA,
    }


@dataclass
class CalibrationResult:
    """Outcome of measuring the corpus against one voice."""

    voice: str
    measured_at: str  # ISO date
    edge_tts_version: str
    wpm_median: float
    chars_per_sec: float
    worst_residual_pct: float
    per_sentence: list[dict]

    def as_dict(self) -> dict:
        return {
            "voice": self.voice,
            "measured_at": self.measured_at,
            "edge_tts_version": self.edge_tts_version,
            "wpm_median": round(self.wpm_median, 2),
            "chars_per_sec": round(self.chars_per_sec, 2),
            "worst_residual_pct": round(self.worst_residual_pct, 2),
            "corpus_sha": CORPUS_SHA,
            "per_sentence": self.per_sentence,
        }


def compute_calibration(
    measurements: list[dict],
    *,
    voice: str,
    measured_at: str,
    edge_tts_version: str,
) -> CalibrationResult:
    """Pure math over measured durations — no synthesis, no I/O.

    ``measurements`` is one ``{"text": str, "duration_s": float}`` per
    corpus sentence, in corpus order. Returns the median words/sec ×
    60 (WPM), the median chars/sec, and the worst per-sentence
    residual (words/sec basis). Raises ValueError on a wrong count or
    a non-positive duration — a bad measurement fails loudly, it is
    never averaged away.
    """
    if len(measurements) != len(CORPUS):
        raise ValueError(
            f"Calibration needs {len(CORPUS)} measurements, "
            f"got {len(measurements)}."
        )
    words_per_sec: list[float] = []
    chars_per_sec: list[float] = []
    per_sentence: list[dict] = []
    for idx, (sentence, m) in enumerate(zip(CORPUS, measurements)):
        if m.get("text", sentence) != sentence:
            raise ValueError(
                f"Measurement {idx + 1} text does not match the fixed "
                "corpus — re-measurement must use the exact sentences."
            )
        duration = float(m.get("duration_s") or 0)
        if duration <= 0:
            raise ValueError(
                f"Measurement {idx + 1} has no positive duration "
                f"({m.get('duration_s')!r})."
            )
        wps = count_words(sentence) / duration
        cps = len(sentence) / duration
        words_per_sec.append(wps)
        chars_per_sec.append(cps)
        per_sentence.append(
            {
                "sentence": sentence,
                "words": count_words(sentence),
                "chars": len(sentence),
                "duration_s": round(duration, 3),
                "words_per_sec": round(wps, 4),
                "chars_per_sec": round(cps, 4),
            }
        )
    wps_median = statistics.median(words_per_sec)
    cps_median = statistics.median(chars_per_sec)
    worst_residual = max(
        abs(wps - wps_median) / wps_median for wps in words_per_sec
    )
    return CalibrationResult(
        voice=voice,
        measured_at=measured_at,
        edge_tts_version=edge_tts_version,
        wpm_median=wps_median * 60,
        chars_per_sec=cps_median,
        worst_residual_pct=worst_residual * 100,
        per_sentence=per_sentence,
    )


def measure_mp3_duration_seconds(path: str) -> float:
    """ffprobe duration of an MP3. No estimation anywhere in this
    step (Appendix C step 2)."""
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            path,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"ffprobe failed on {path}: {result.stderr.strip()}"
        )
    try:
        duration = float(result.stdout.strip())
    except ValueError as exc:
        raise RuntimeError(
            f"ffprobe returned no duration for {path}: "
            f"{result.stdout.strip()!r}"
        ) from exc
    if duration <= 0:
        raise RuntimeError(f"ffprobe returned non-positive duration for {path}")
    return duration


def get_calibration() -> dict:
    """Current constants + provenance, for the planner and the API.
    The ``measured`` flag is the honesty marker — callers must surface
    it, never hide it."""
    return {
        "wpm_median": WPM_MEDIAN,
        "chars_per_sec": CHARS_PER_SEC,
        "voice": VOICE,
        "measured_at": MEASURED_AT,
        "edge_tts_version": EDGE_TTS_VERSION,
        "corpus_sha": CORPUS_SHA,
        "worst_residual_pct": WORST_RESIDUAL_PCT,
        "measured": MEASURED,
        "provenance": PROVENANCE,
    }


def get_kokoro_calibration() -> dict:
    """Current Kokoro constants + provenance (Gate 7).

    Same shape as :func:`get_calibration`, same corpus — the
    Kokoro voice's own measured set. ``measured`` is False until
    ``scripts/calibrate_tts.py --provider kokoro`` has run on the
    laptop; until then the WPM figures are the same fallback
    derivation as the Edge placeholders, flagged UNMEASURED.
    """
    return {
        "wpm_median": KOKORO_WPM_MEDIAN,
        "chars_per_sec": KOKORO_CHARS_PER_SEC,
        "voice": KOKORO_VOICE,
        "measured_at": KOKORO_MEASURED_AT,
        "kokoro_version": KOKORO_VERSION,
        "corpus_sha": CORPUS_SHA,
        "worst_residual_pct": KOKORO_WORST_RESIDUAL_PCT,
        "measured": KOKORO_MEASURED,
        "provenance": KOKORO_PROVENANCE,
    }


def get_gtts_calibration() -> dict:
    """Current gTTS constants + provenance (#163), same shape as
    :func:`get_kokoro_calibration`."""
    return {
        "wpm_median": GTTS_WPM_MEDIAN,
        "chars_per_sec": GTTS_CHARS_PER_SEC,
        "voice": GTTS_VOICE,
        "measured_at": GTTS_MEASURED_AT,
        "gtts_version": GTTS_VERSION,
        "corpus_sha": CORPUS_SHA,
        "worst_residual_pct": GTTS_WORST_RESIDUAL_PCT,
        "measured": GTTS_MEASURED,
        "provenance": GTTS_PROVENANCE,
    }


def get_pyttsx3_calibration() -> dict:
    """Current pyttsx3 constants + provenance (#148), same shape as
    :func:`get_gtts_calibration`."""
    return {
        "wpm_median": PYTTSX3_WPM_MEDIAN,
        "chars_per_sec": PYTTSX3_CHARS_PER_SEC,
        "voice": PYTTSX3_VOICE,
        "measured_at": PYTTSX3_MEASURED_AT,
        "pyttsx3_version": PYTTSX3_VERSION,
        "corpus_sha": CORPUS_SHA,
        "worst_residual_pct": PYTTSX3_WORST_RESIDUAL_PCT,
        "measured": PYTTSX3_MEASURED,
        "provenance": PYTTSX3_PROVENANCE,
    }


#: Provider names the product records (routes/voice_gen.py,
#: utils/cost.py FREE_TTS_PROVIDERS) → constant set. ``edge_tts`` is
#: what ``generate_voice`` records for Edge; ``edge`` is the legacy
#: calibration name. ``free``/``silent`` are not voices.
_PROVIDER_SET = {
    "edge": "edge",
    "edge_tts": "edge",
    "gtts": "gtts",
    "pyttsx3": "pyttsx3",
    "kokoro": "kokoro",
}


def resolve_provider(provider: str | None) -> tuple[str, bool]:
    """Map a recorded provider name to ``(constant_set, fallback)``.
    Unknown/absent-constant providers (``elevenlabs``, ``free``, …)
    return ``("edge", True)`` — the Edge placeholder, flagged."""
    key = (provider or "edge").strip().lower()
    if key in _PROVIDER_SET:
        return _PROVIDER_SET[key], False
    return "edge", True


def get_all_calibrations() -> dict:
    """Every provider's constant set, keyed by set name, for the API."""
    return {
        "edge": get_calibration(),
        "gtts": get_gtts_calibration(),
        "pyttsx3": get_pyttsx3_calibration(),
        "kokoro": get_kokoro_calibration(),
        "elevenlabs": {
            "measured": False,
            "provenance": (
                "NO CONSTANTS — paid API, no key, no spend; estimates "
                "fall back to the Edge placeholder, flagged"
            ),
        },
    }


@dataclass
class DurationEstimate:
    """Per-beat duration estimate from the calibration constants."""

    words: int
    chars: int
    words_seconds: float
    chars_seconds: float
    seconds: float  # the chosen figure (words-based, per the plan)
    disagreement_pct: float
    cross_check_failed: bool  # True when the two disagree by >15%
    calibration_set: str = "edge"  # constant set actually used
    measured: bool = False  # that set's MEASURED flag (False if wpm override)
    fallback: bool = False  # provider has no constants of its own


def estimate_seconds(
    text: str,
    *,
    wpm: float | None = None,
    chars_per_sec: float | None = None,
    provider: str = "edge",
) -> DurationEstimate:
    """Duration of ``text`` at the calibrated rate.

    ``provider`` selects that provider's constant set (``edge_tts`` is
    an alias of ``edge``); a provider with no constants (``elevenlabs``,
    unknown) uses the Edge placeholder and the returned estimate has
    ``fallback=True`` / ``measured=False`` (a warning is logged).
    An explicit ``wpm`` / ``chars_per_sec`` still wins over both.
    Words-based figure is primary: ``words ÷ (WPM / 60)``. Chars/sec
    is the cross-check: ``chars ÷ CHARS_PER_SEC``. If the two disagree
    by more than ``CROSS_CHECK_TOLERANCE_PCT`` (15%), the words-based
    figure wins and the disagreement is logged (and flagged on the
    returned estimate so the planner can report it).
    """
    cal_set, fallback = resolve_provider(provider)
    if fallback:
        logger.warning(
            "No TTS calibration constants for provider %r — using the "
            "UNMEASURED Edge placeholder.",
            provider,
        )
    cal = get_all_calibrations()[cal_set]
    set_measured = bool(cal["measured"]) and not fallback
    if wpm is None:
        wpm = cal["wpm_median"]
    else:
        set_measured = False
    if chars_per_sec is None:
        cps = cal["chars_per_sec"]
    else:
        cps = chars_per_sec
        set_measured = False
    words = count_words(text)
    chars = len(text or "")
    words_seconds = words / (wpm / 60.0) if wpm > 0 else 0.0
    chars_seconds = chars / cps if cps > 0 else 0.0
    if words_seconds > 0:
        disagreement = (
            abs(words_seconds - chars_seconds) / words_seconds * 100.0
        )
    else:
        disagreement = 0.0 if chars_seconds == 0 else 100.0
    failed = disagreement > CROSS_CHECK_TOLERANCE_PCT
    if failed:
        logger.warning(
            "TTS duration cross-check failed for %d-word beat: "
            "words-based %.2fs vs chars-based %.2fs (%.1f%% apart) — "
            "words-based figure wins.",
            words,
            words_seconds,
            chars_seconds,
            disagreement,
        )
    return DurationEstimate(
        words=words,
        chars=chars,
        words_seconds=round(words_seconds, 3),
        chars_seconds=round(chars_seconds, 3),
        seconds=round(words_seconds, 3),
        disagreement_pct=round(disagreement, 2),
        cross_check_failed=failed,
        calibration_set=cal_set,
        measured=set_measured,
        fallback=fallback,
    )
