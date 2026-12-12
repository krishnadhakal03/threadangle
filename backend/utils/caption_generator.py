"""
Dynamic caption generator — MrBeast/TikTok-style ASS word highlighting.

Produces .ass files that FFmpeg's `subtitles=` filter renders natively.
Zero API credits consumed. Timing is estimated when no audio analysis available.

ASS colour format: &HAABBGGRR (alpha, blue, green, red)
  White  = &H00FFFFFF
  Yellow = &H0000FFFF   (karaoke/highlight colour)
  Black  = &H00000000
"""
from __future__ import annotations

import os
import re
import math
import difflib
from pathlib import Path
from typing import List, Optional


from utils.gpu_capability import whisper_device


# ── Timing constants ──────────────────────────────────────────────────────────
_SECS_PER_WORD = 0.38     # estimated average reading/speech pace
_CHUNK_SIZE    = 4        # words per caption line (mobile-friendly)
_NUMBERED_STARTERS = {"method", "step", "tip", "tips", "way", "ways", "reason", "reasons"}
_ACTION_WORDS = {"sell", "make", "grow", "build", "start", "stop", "use", "create", "edit", "turn", "scale"}
_PAYOFF_CONNECTORS = {"for", "with", "into", "through", "using", "to"}
_WEAK_CONNECTOR_ENDINGS = {"and", "or", "to", "for", "with", "of", "in", "on", "the", "a", "an"}

# ── ASS style template ────────────────────────────────────────────────────────
# Fields: Name,Font,Size,PrimaryColour,SecondaryColour,OutlineColour,BackColour,
#         Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,
#         BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
_ASS_STYLE = (
    "Style: Default,"
    "Impact,"           # font — Impact gives TikTok aesthetic; Arial Bold is fallback
    "60,"               # size
    "&H00FFFFFF,"       # primary   = white (unplayed text)
    "&H0000FFFF,"       # secondary = yellow (karaoke fill sweep)
    "&H00000000,"       # outline   = black
    "&H80000000,"       # back      = semi-transparent black shadow box
    "-1,"               # bold
    "0,0,0,"            # italic, underline, strikeout
    "100,100,"          # scaleX, scaleY
    "0,0,"              # spacing, angle
    "1,"                # border style 1=outline+shadow
    "5,"                # outline thickness (thick = readable on any background)
    "1,"                # shadow
    "2,"                # alignment = bottom-centre (\an2)
    "30,30,"            # marginL, marginR
    "500,"              # marginV from bottom — places captions in the 3rd quarter
                        # (PlayResY=1280: 500px up clears YouTube's bottom UI;
                        # Gate 6: was 460, which sat under the UI overlay)
    "1"                 # encoding
)

# ── Caption style presets (Issue #142) ────────────────────────────────────────
# The form's caption-style selector picks one of these by key. The FIRST
# entry is the approved chair-stand preset (BodyTruth, approved Dec 9 2026):
# bold white text + GOLD/AMBER keyword highlight, word-level timings from the
# voice engine (never proportional guesses), safe zones >=220px top /
# >=500px bottom of the 1080x1920 frame.
#
# ASS colours are &HAABBGGRR. Amber/gold #FFB800 -> &H0000B8FF.
# Safe zone: PlayResY is 1280 and the video is 1920 tall, so MarginV 500
# (script px) = 750px real from the bottom edge (>=500 required). Captions
# are bottom-anchored, max 2 lines of <=4 words, so the top of the text sits
# far below 220px.
CAPTION_GOLD_ASS = "&H0000B8FF&"
CAPTION_SAFE_TOP_PX = 220
CAPTION_SAFE_BOTTOM_PX = 500
_VIDEO_H_PX = 1920
_PLAYRES_H = 1280

_CHAIR_STAND_ASS_STYLE = (
    "Style: Default,"
    "Arial,"
    "62,"
    "&H00FFFFFF,"       # primary   = white
    "&H00FFFFFF,"       # secondary = white (no colour sweep; gold is keyword-only)
    "&H00000000,"       # outline   = black
    "&H80000000,"       # back
    "-1,"               # bold
    "0,0,0,"
    "100,100,"
    "0,0,"
    "1,"
    "5,"
    "1,"
    "2,"                # bottom-centre
    "30,30,"
    "500,"              # MarginV 500 @ PlayResY 1280 = 750px real from bottom
    "1"
)

CAPTION_STYLE_PRESETS: "dict[str, dict]" = {
    "chair_stand": {
        "label": "Chair-stand (bold white + gold keywords)",
        "description": (
            "Bold white captions with a gold/amber keyword highlight, "
            "word-level timings, safe zones >=220px top / >=500px bottom."
        ),
        "ass_style": _CHAIR_STAND_ASS_STYLE,
        "keyword_colour": CAPTION_GOLD_ASS,
    },
    "classic": {
        "label": "Classic (white to yellow karaoke)",
        "description": "The original yellow karaoke sweep, uppercase Impact.",
        "ass_style": _ASS_STYLE,
        "keyword_colour": None,
    },
}
DEFAULT_CAPTION_STYLE = "chair_stand"


def list_caption_styles() -> List[dict]:
    """Presets in display order (chair_stand FIRST) for the form selector."""
    return [
        {"key": k, "label": v["label"], "description": v["description"]}
        for k, v in CAPTION_STYLE_PRESETS.items()
    ]


def resolve_caption_style(name: Optional[str]) -> str:
    """Normalise a style key. None/blank -> the default preset;
    an unknown key raises ValueError (never silently substituted)."""
    key = str(name or "").strip().lower().replace("-", "_")
    if not key:
        return DEFAULT_CAPTION_STYLE
    if key not in CAPTION_STYLE_PRESETS:
        raise ValueError(
            f"unknown caption style {name!r}; choose one of "
            f"{', '.join(CAPTION_STYLE_PRESETS)}"
        )
    return key



def _ass_time(seconds: float) -> str:
    """Convert seconds to ASS timestamp format h:mm:ss.cs"""
    seconds = max(0.0, float(seconds))
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    cs = int(round((seconds % 1) * 100))
    # Guard against rounding overflow (e.g., 25.999 -> 25.100), which is invalid ASS.
    if cs >= 100:
        cs = 0
        s += 1
        if s >= 60:
            s = 0
            m += 1
            if m >= 60:
                m = 0
                h += 1
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _chunk_words(words: List[str], size: int) -> List[List[str]]:
    return [words[i:i + size] for i in range(0, len(words), size)]


def _word_count(text: str) -> int:
    return len([w for w in re.split(r"\s+", (text or "").strip()) if w])


def _normalize_word_token(token: str) -> str:
    """
    Normalize a single Whisper/script token for deterministic matching.
    - lowercase
    - normalize common unicode dashes to '-'
    - normalize curly apostrophes to "'"
    - strip punctuation
    """
    t = str(token or "").lower()
    # Whisper emits "%" as its own token; scripts spell "percent".
    t = t.replace("%", "percent")
    # Dash normalization
    t = (
        t.replace("—", "-")
        .replace("–", "-")
        .replace("‑", "-")
        .replace("−", "-")
    )
    # Apostrophe normalization
    t = t.replace("’", "'").replace("`", "'")
    # Remove punctuation (keep alnum + apostrophe), then normalize
    # number words: Whisper emits digits ("30", "45", "65") while
    # scripts spell them out ("thirty", "forty-five", "sixty-five" ->
    # "sixtyfive" after punctuation strip). Without this, one number
    # word fails alignment and poisons the whole scene's timings.
    t = re.sub(r"[^a-z0-9']+", "", t)
    t = _number_word_to_digits(t)
    homophone_words = {
        "eye": "ai",
        # Whisper routinely swaps than/then; in sequential alignment
        # they are the same slot. Live miss Dec 11, 2026.
        "then": "than",
        # Whisper abbreviates "Doctors" to "Dr." (live Dec 11, 2026).
        "dr": "doctor",
        # Whisper hears "Know" as "No" (live Dec 11, 2026).
        "no": "know",
    }
    t = homophone_words.get(t, t)
    # Decades: script "fifties" vs whisper "-50s" (live Dec 11, 2026).
    decades = {"twenties": "20", "thirties": "30", "forties": "40",
               "fifties": "50", "sixties": "60", "seventies": "70",
               "eighties": "80", "nineties": "90"}
    t = decades.get(t, t)
    if t[:2].isdigit() and t.endswith("s") and len(t) == 3:
        t = t[:2]
    # Plural stemming, applied to both sides: doctors->doctor,
    # points->point. Sequential alignment makes this safe.
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        t = t[:-1]
    return t


_NUMBER_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19,
}
_NUMBER_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}


def _number_word_to_digits(t: str) -> str:
    """'thirty' -> '30', 'sixtyfive' -> '65'; non-numbers unchanged."""
    if t in _NUMBER_UNITS:
        return str(_NUMBER_UNITS[t])
    if t in _NUMBER_TENS:
        return str(_NUMBER_TENS[t])
    for tens_word, tens_val in _NUMBER_TENS.items():
        if t.startswith(tens_word):
            rest = t[len(tens_word):]
            if rest in _NUMBER_UNITS and 1 <= _NUMBER_UNITS[rest] <= 9:
                return str(tens_val + _NUMBER_UNITS[rest])
    return t


def _token_match_score(expected: str, candidate: str) -> float:
    exp = _normalize_word_token(expected)
    cand = _normalize_word_token(candidate)
    if not exp or not cand:
        return 0.0
    if exp == cand:
        return 1.0
    if len(exp) >= 4 and (exp.startswith(cand) or cand.startswith(exp)):
        return 0.92
    return difflib.SequenceMatcher(None, exp, cand).ratio()


def _tokens_match(expected: str, candidate: str) -> bool:
    score = _token_match_score(expected, candidate)
    exp = _normalize_word_token(expected)
    cand = _normalize_word_token(candidate)
    if exp == cand:
        return True
    if min(len(exp), len(cand)) <= 3:
        return score >= 0.84
    return score >= 0.78


def _is_numeric_caption_token(token: str) -> bool:
    return bool(re.sub(r"[^0-9]", "", str(token or "")))


def _match_scene_word_timings(
    all_word_timings: List[dict],
    start_index: int,
    text: str,
    scene_start: float,
    scene_end: float,
    max_lookahead: int = 120,
    max_whisper_skips: int = 28,
    max_expected_skips: int = 4,
    min_confidence: float = 0.62,
) -> tuple[Optional[List[dict]], int, int, float, str, str]:
    """
    Deterministic sequential alignment:
    - consumes Whisper words in order across scenes
    - tolerates punctuation/tokenization differences
    - allows small skips/mismatches

    Returns: (timings|None, next_index, aligned_words, confidence, reason, mode)
    """
    # Preserve original subtitle words for display while matching on normalized forms.
    raw_tokens = [w for w in re.split(r"\s+", str(text or "").strip()) if w]
    expected_pairs = [(surface, _normalize_word_token(surface)) for surface in raw_tokens if _normalize_word_token(surface)]
    expected = [norm for _, norm in expected_pairs]
    if not expected:
        return None, start_index, 0, 0.0, "EMPTY_TEXT", "none"

    i = max(0, int(start_index or 0))
    j = 0
    whisper_skips = 0
    expected_skips = 0
    matched: List[dict] = []

    while j < len(expected) and i < len(all_word_timings):
        target = expected[j]
        found_at = None
        merged_found = False
        upper = min(len(all_word_timings), i + max(1, int(max_lookahead)))
        for k in range(i, upper):
            cand = _normalize_word_token(all_word_timings[k].get("word", ""))
            if _tokens_match(target, cand):
                found_at = k
                break
            if k + 1 < upper:
                merged_two = _normalize_word_token(
                    f"{all_word_timings[k].get('word', '')}{all_word_timings[k + 1].get('word', '')}"
                )
                if _tokens_match(target, merged_two):
                    found_at = k
                    merged_found = True
                    break

        if found_at is not None:
            matched_item = dict(all_word_timings[found_at])
            if merged_found and found_at + 1 < len(all_word_timings):
                matched_item["end"] = all_word_timings[found_at + 1].get("end", matched_item.get("end"))
            matched_item["word"] = expected_pairs[j][0]
            matched_item["_expected_idx"] = j
            matched.append(matched_item)
            i = found_at + (2 if merged_found else 1)
            j += 1
            continue

        # For short scenes, prefer skipping a stubborn script token before
        # burning through the sequential Whisper cursor.
        if len(expected) <= 10:
            if expected_skips < max_expected_skips and j + 1 < len(expected):
                j += 1
                expected_skips += 1
                continue
            if whisper_skips < max_whisper_skips and i + 1 < len(all_word_timings):
                i += 1
                whisper_skips += 1
                continue
        else:
            if expected_skips < max_expected_skips and j + 1 < len(expected):
                j += 1
                expected_skips += 1
                continue
            if whisper_skips < max_whisper_skips and i + 1 < len(all_word_timings):
                i += 1
                whisper_skips += 1
                continue
        break

    aligned_words = len(matched)
    confidence = aligned_words / max(1, len(expected))

    expected_len = int(len(expected))
    acceptance_mode = "strong"
    if expected_len <= 6:
        min_aligned = max(2, int(math.ceil(0.30 * expected_len)))
        min_conf = 0.45
    elif expected_len <= 10:
        min_aligned = max(2, int(math.ceil(0.40 * expected_len)))
        min_conf = 0.55
    else:
        min_aligned = max(3, int(math.ceil(0.45 * expected_len)))
        min_conf = float(min_confidence)

    # Allow more graceful partial acceptance for short/medium scenes once at least
    # a few anchor words are locked to the real audio.
    if expected_len <= 12 and aligned_words >= 2:
        if aligned_words < min_aligned or confidence < min_conf:
            acceptance_mode = "partial"
    else:
        if aligned_words < min_aligned:
            return None, start_index, aligned_words, confidence, "TOO_FEW_ALIGNED_WORDS", "none"
        if confidence < min_conf:
            return None, start_index, aligned_words, confidence, "LOW_CONFIDENCE", "none"

    try:
        first_start = float(matched[0].get("start", scene_start))
        last_end = float(matched[-1].get("end", scene_end))
        allowed_drift = 0.75
        if expected_len <= 10:
            allowed_drift = 1.50
        if expected_len > 10 and confidence >= 0.75 and aligned_words >= 3:
            allowed_drift = max(allowed_drift, 2.50)
        if expected_len > 12 and (first_start < scene_start - allowed_drift or last_end > scene_end + allowed_drift):
            if confidence < 0.60 or aligned_words < 3:
                return None, start_index, aligned_words, confidence, "DRIFT_OUTSIDE_SCENE_WINDOW", "none"
    except Exception:
        pass

    normalized: List[dict] = []
    cursor = float(max(0.0, matched[0].get("start", scene_start)))
    for idx2, item in enumerate(matched):
        raw_start = float(item.get("start", cursor))
        raw_end = float(item.get("end", raw_start + 0.1))
        start = max(cursor, raw_start)
        end = max(raw_end, start + 0.12)
        if idx2 == len(matched) - 1:
            end = max(end, start + 0.12)
        normalized.append({
            "word": item.get("word", ""),
            "start": round(start, 3),
            "end": round(end, 3),
            "_expected_idx": item.get("_expected_idx"),
        })
        cursor = end

    if not normalized or normalized[-1]["end"] <= normalized[0]["start"]:
        return None, start_index, aligned_words, confidence, "INVALID_CLAMP", "none"

    # Partial alignment: matched words keep their REAL Whisper timings;
    # only skipped script words are interpolated between their matched
    # neighbours (and marked estimated). Replacing the whole scene
    # with estimated timings because one word missed (e.g. a number
    # word) fails T6 for every word in the scene.
    if aligned_words < expected_len:
        normalized = _fill_skipped_words(
            expected_pairs, matched, normalized, scene_start, scene_end
        )

    for item in normalized:
        item.pop("_expected_idx", None)
    return normalized, i, aligned_words, confidence, "OK", acceptance_mode


def _fill_skipped_words(expected_pairs, matched, normalized, scene_start, scene_end):
    """Full subtitle word list: real timings where matched, interpolated
    (estimated) timings only for skipped script words."""
    by_idx = {item.get("_expected_idx"): item for item in normalized}
    out: List[dict] = []
    total = len(expected_pairs)
    for idx, (surface, _norm) in enumerate(expected_pairs):
        if idx in by_idx:
            item = dict(by_idx[idx])
            item.pop("_expected_idx", None)
            out.append(item)
            continue
        # Interpolate between previous emitted end and next matched start.
        prev_end = out[-1]["end"] if out else float(scene_start)
        next_start = None
        for k in range(idx + 1, total):
            if k in by_idx:
                next_start = float(by_idx[k]["start"])
                break
        if next_start is None:
            next_start = max(prev_end + 0.12, float(scene_end))
        # Share the gap evenly among consecutive skipped words.
        run = 1
        while idx + run < total and (idx + run) not in by_idx:
            run += 1
        gap = max(0.12 * run, next_start - prev_end)
        step = gap / run
        start = prev_end
        out.append({
            "word": surface,
            "start": round(start, 3),
            "end": round(start + step, 3),
            "estimated": True,
        })
    return out

def _chunk_word_timings_phrase_aware(word_timings: List[dict], max_words: int = _CHUNK_SIZE) -> List[List[dict]]:
    """Chunk timings with punctuation-aware boundaries for better mobile readability."""
    if not word_timings:
        return []

    chunks: List[List[dict]] = []
    current: List[dict] = []
    for item in word_timings:
        current.append(item)
        token = str(item.get("word", "")).strip()
        end_punct = token[-1:] in {".", "!", "?", ":", ";", "—"}
        if len(current) >= max_words or (end_punct and len(current) >= 2):
            chunks.append(current)
            current = []

    if current:
        chunks.append(current)

    # Merge single-word tail fragments into previous chunk when possible.
    if len(chunks) >= 2 and len(chunks[-1]) == 1 and len(chunks[-2]) < max_words + 1:
        chunks[-2].extend(chunks[-1])
        chunks.pop()
    return chunks


def _chunk_word_timings_phrase_aware(word_timings: List[dict], max_words: int = _CHUNK_SIZE) -> List[List[dict]]:
    """Chunk timings with phrase-aware boundaries for sharper mobile readability."""
    if not word_timings:
        return []

    units: List[List[dict]] = []
    idx = 0
    while idx < len(word_timings):
        current = [word_timings[idx]]
        token = _normalize_word_token(word_timings[idx].get("word", ""))

        if (
            token in _NUMBERED_STARTERS
            and idx + 1 < len(word_timings)
            and _is_numeric_caption_token(word_timings[idx + 1].get("word", ""))
        ):
            current.append(word_timings[idx + 1])
            idx += 2
            units.append(current)
            continue

        if token in _ACTION_WORDS:
            next_idx = idx + 1
            while next_idx < len(word_timings) and len(current) < 3:
                next_token = _normalize_word_token(word_timings[next_idx].get("word", ""))
                if next_token in _WEAK_CONNECTOR_ENDINGS:
                    break
                current.append(word_timings[next_idx])
                next_idx += 1
            idx = next_idx
            units.append(current)
            continue

        if token in _PAYOFF_CONNECTORS:
            next_idx = idx + 1
            while next_idx < len(word_timings) and len(current) < 3:
                current.append(word_timings[next_idx])
                next_idx += 1
            idx = next_idx
            units.append(current)
            continue

        idx += 1
        units.append(current)

    chunks: List[List[dict]] = []
    current_chunk: List[dict] = []
    current_word_count = 0
    for unit in units:
        unit_word_count = len(unit)
        end_punct = str(unit[-1].get("word", "")).strip()[-1:] in {".", "!", "?", ":", ";", "—"}

        if current_chunk and current_word_count + unit_word_count > max_words:
            tail_token = _normalize_word_token(current_chunk[-1].get("word", ""))
            if tail_token in _WEAK_CONNECTOR_ENDINGS and len(current_chunk) > 1:
                current_chunk.pop()
                current_word_count -= 1
            chunks.append(current_chunk)
            current_chunk = []
            current_word_count = 0

        current_chunk.extend(unit)
        current_word_count += unit_word_count

        if end_punct and current_word_count >= 2:
            tail_token = _normalize_word_token(current_chunk[-1].get("word", ""))
            if tail_token in _WEAK_CONNECTOR_ENDINGS and len(current_chunk) > 1:
                current_chunk.pop()
                current_word_count -= 1
            chunks.append(current_chunk)
            current_chunk = []
            current_word_count = 0

    if current_chunk:
        tail_token = _normalize_word_token(current_chunk[-1].get("word", ""))
        if tail_token in _WEAK_CONNECTOR_ENDINGS and len(current_chunk) > 1:
            current_chunk.pop()
        chunks.append(current_chunk)

    return chunks


def _estimate_word_timings(
    text: str,
    start_offset: float = 0.0,
) -> List[dict]:
    """
    Estimate per-word start/end times at a fixed pace.
    Replace with Whisper output when available for frame-perfect sync.
    """
    raw_words = [w for w in re.split(r"\s+", (text or "").strip()) if w]
    timings = []
    t = start_offset
    for word in raw_words:
        # Slightly longer pause after punctuation
        duration = _SECS_PER_WORD * (1.3 if word.rstrip()[-1:] in ".!?" else 1.0)
        timings.append({"word": word, "start": round(t, 3), "end": round(t + duration, 3), "estimated": True})
        t += duration
    return timings


def _estimate_word_timings_in_window(
    text: str,
    window_start: float,
    window_end: float,
) -> List[dict]:
    """Estimate timings that fill a full scene window to avoid dead caption zones."""
    raw_words = [w for w in re.split(r"\s+", (text or "").strip()) if w]
    if not raw_words:
        return []

    start = float(window_start)
    end = max(start + 0.3, float(window_end))
    available = max(0.3, end - start)

    # Keep punctuation words slightly longer while normalizing to scene duration.
    weights = [1.3 if w.rstrip()[-1:] in ".!?" else 1.0 for w in raw_words]
    total_weight = max(0.001, sum(weights))

    timings: List[dict] = []
    t = start
    for idx, word in enumerate(raw_words):
        duration = available * (weights[idx] / total_weight)
        next_t = min(end, t + duration)
        if idx == len(raw_words) - 1:
            next_t = end
        timings.append({"word": word, "start": round(t, 3), "end": round(next_t, 3), "estimated": True})
        t = next_t

    return timings


def _karaoke_line(chunk_timings: List[dict]) -> str:
    """
    Build a karaoke-tagged text sequence.
    {\kf<centiseconds>} sweeps the secondary (yellow) colour across the word.
    Text is UPPERCASED for TikTok style.
    """
    parts = []
    for item in chunk_timings:
        duration_cs = max(1, int(round((item["end"] - item["start"]) * 100)))
        word = item["word"].upper()
        parts.append(f"{{\\kf{duration_cs}}}{word}")
    return " ".join(parts)


def _normalize_emphasis_token(token: str) -> str:
    return "".join(re.findall(r"[a-z0-9']+", str(token or "").lower()))


def _choose_emphasis_phrases(text: str, role: str) -> list[str]:
    """
    Deterministic, sparse emphasis selection.

    Rules:
    - max one emphasized phrase per scene
    - hook/cta may use up to two only if very short
    - prefer phrase-level emphasis, not many individual word highlights
    """
    role = (role or "").strip().lower()
    raw_words = [w for w in re.split(r"\s+", (text or "").strip()) if w]
    if not raw_words:
        return []

    words = raw_words[:]

    # Identify "high-signal" anchor (numbers / money / %).
    num_idx = None
    for i, w in enumerate(words):
        if re.search(r"(\$?\d+[\d,]*%?|\d+x|\d+/\d+)", w.lower()):
            num_idx = i
            break

    def _span_around(index: int, *, before: int = 1, after: int = 2, max_len: int = 5) -> str:
        start = max(0, index - before)
        end = min(len(words), index + after + 1)
        span = words[start:end]
        return " ".join(span[:max_len]).strip()

    def _first_phrase(max_words: int = 5) -> str:
        return " ".join(words[:max_words]).strip()

    def _last_phrase(max_words: int = 5) -> str:
        return " ".join(words[max(0, len(words) - max_words):]).strip()

    phrases: list[str] = []

    if num_idx is not None:
        phrases.append(_span_around(num_idx, before=1, after=2, max_len=5))
    elif role in {"hook", "payoff_3"}:
        phrases.append(_first_phrase(5))
    elif role == "cta":
        phrases.append(_last_phrase(5))
    else:
        # Keep emphasis sparse on payoff_1/payoff_2 unless there's a number.
        phrases = []

    phrases = [p for p in phrases if p]
    phrases = phrases[:1]

    # Hook/CTA: allow a second phrase only if very short (<= 6 words),
    # and only if the second phrase is distinct.
    if role in {"hook", "cta"} and len(words) <= 6:
        if role == "hook":
            p2 = _last_phrase(2)
        else:
            p2 = _first_phrase(2)
        if p2 and (not phrases or p2.lower() not in phrases[0].lower()):
            phrases = (phrases + [p2])[:2]

    # Final clamp: keep phrase length reasonable.
    out: list[str] = []
    for p in phrases:
        toks = [w for w in re.split(r"\s+", p.strip()) if w]
        if len(toks) > 6:
            toks = toks[:6]
        if len(toks) >= 2:
            out.append(" ".join(toks))
    return out


def _karaoke_line_with_emphasis(
    chunk_timings: List[dict],
    emphasis_state: dict,
    keyword_colour: Optional[str] = None,
) -> str:
    """
    Karaoke line renderer that optionally emphasizes one phrase per scene (two for short hook/cta).

    Emphasis is applied as a single override span (font-size bump) and is deterministic.
    """
    parts = []
    phrases = emphasis_state.get("phrases") or []
    pos = int(emphasis_state.get("pos") or 0)
    # Keyword highlight: preset colour (gold) when given, else the legacy size bump only.
    open_tag = (
        r"{\fs68\1c" + keyword_colour + r"\2c" + keyword_colour + "}"
        if keyword_colour else r"{\fs68}"
    )

    for item in chunk_timings:
        duration_cs = max(1, int(round((item["end"] - item["start"]) * 100)))
        word_raw = str(item.get("word") or "")
        word = word_raw.upper()
        token_norm = _normalize_emphasis_token(word_raw)

        prefix = ""
        suffix = ""

        if phrases:
            phrase = phrases[0]
            if token_norm and token_norm == phrase[pos]:
                if pos == 0:
                    # Slight emphasis bump (sparse, readable).
                    prefix = open_tag
                pos += 1
                if pos >= len(phrase):
                    suffix = r"{\r}"
                    phrases.pop(0)
                    pos = 0
            else:
                # Reset partial match; allow immediate restart on current token.
                if pos > 0 and token_norm and token_norm == phrase[0]:
                    prefix = open_tag
                    pos = 1
                    if len(phrase) == 1:
                        suffix = r"{\r}"
                        phrases.pop(0)
                        pos = 0
                else:
                    pos = 0

        parts.append(f"{prefix}{{\\kf{duration_cs}}}{word}{suffix}")

    emphasis_state["phrases"] = phrases
    emphasis_state["pos"] = pos
    return " ".join(parts)


def generate_ass_captions(
    text: str,
    audio_path: Optional[str] = None,
    start_offset: float = 0.0,
    caption_style: Optional[str] = None,
) -> str:
    """
    Generate a complete .ass caption file from script text.

    - style: word-by-word yellow karaoke highlight (MrBeast / TikTok style)
    - Falls back to estimated timing when word_timestamps unavailable
    - audio_path: if Whisper is installed, precise alignment is used automatically

    Returns the full ASS file content as a string.
    """
    style_key = resolve_caption_style(caption_style)
    # ── 1. Get word timings ─────────────────────────────────────────────────
    word_timings = None

    if audio_path and Path(audio_path).exists():
        try:
            word_timings = _whisper_word_timings(audio_path, start_offset)
        except Exception as exc:
            print(f"[CAPTION] Whisper unavailable ({exc}), using estimated timing.")

    if not word_timings:
        word_timings = _estimate_word_timings(text, start_offset)

    if not word_timings:
        return ""

    # ── 2. Split into display chunks ─────────────────────────────────────────
    chunks = _chunk_word_timings_phrase_aware(word_timings, max_words=_CHUNK_SIZE)

    # ── 3. Build ASS content ─────────────────────────────────────────────────
    header = f"""[Script Info]
Title: Threadforge Dynamic Captions
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: 720
PlayResY: 1280

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
{CAPTION_STYLE_PRESETS[style_key]["ass_style"]}

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""

    lines = []
    for chunk in chunks:
        if not chunk:
            continue
        chunk_start = chunk[0]["start"]
        chunk_end   = chunk[-1]["end"]
        karaoke_text = _karaoke_line(chunk)
        line = (
            f"Dialogue: 0,"
            f"{_ass_time(chunk_start)},"
            f"{_ass_time(chunk_end)},"
            f"Default,,0,0,0,,"
            f"{karaoke_text}"
        )
        lines.append(line)

    return header + "\n".join(lines) + "\n"


def write_ass_file(text: str, path: Path, audio_path: Optional[str] = None, start_offset: float = 0.0) -> Path:
    """Write ASS captions to the given path and return the path."""
    content = generate_ass_captions(text, audio_path=audio_path, start_offset=start_offset)
    path.write_text(content, encoding="utf-8")
    return path


def generate_ass_from_scenes(
    scenes: list,
    audio_path: Optional[str] = None,
    caption_style: Optional[str] = None,
    timing_info: Optional[dict] = None,
) -> str:
    """
    Build an ASS file from a list of ScenePlan objects.
    Each scene's subtitle text is timed to the scene window.

    ``caption_style`` selects a preset from CAPTION_STYLE_PRESETS (None ->
    the default chair-stand preset). ``timing_info``, when a dict, is filled
    with ``words`` (every caption word with absolute start/end; words whose
    timing was ESTIMATED carry ``"estimated": True``), ``timing_source``
    ("whisper" | "estimated" | "mixed" | "none") and ``caption_style``.
    """
    style_key = resolve_caption_style(caption_style)
    keyword_colour = CAPTION_STYLE_PRESETS[style_key]["keyword_colour"]
    collected_words: list[dict] = []
    header = f"""[Script Info]
Title: Threadforge Dynamic Captions
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: 720
PlayResY: 1280

[V4+ Styles]
Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,Alignment,MarginL,MarginR,MarginV,Encoding
{CAPTION_STYLE_PRESETS[style_key]["ass_style"]}

[Events]
Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text
"""
    all_word_timings: Optional[List[dict]] = None
    next_word_index = 0
    whisper_used = False
    whisper_available = True
    fallback_reason = ""
    total_words_loaded = 0
    if audio_path and Path(audio_path).exists():
        try:
            all_word_timings = _whisper_word_timings(audio_path, 0.0)
            whisper_used = bool(all_word_timings)
            if not whisper_used:
                fallback_reason = "WHISPER_EMPTY"
            total_words_loaded = int(len(all_word_timings or []))
        except ModuleNotFoundError as exc:
            whisper_available = False
            fallback_reason = f"WHISPER_FAILED:{exc}"
            print("[CAPTION] whisper_available=false (fallback to estimation)")
            print(f"[CAPTION] Whisper unavailable ({exc}), using estimated scene timing.")
        except ImportError as exc:
            whisper_available = False
            fallback_reason = f"WHISPER_FAILED:{exc}"
            print("[CAPTION] whisper_available=false (fallback to estimation)")
            print(f"[CAPTION] Whisper unavailable ({exc}), using estimated scene timing.")
        except Exception as exc:
            fallback_reason = f"WHISPER_FAILED:{exc}"
            print(f"[CAPTION] Whisper unavailable ({exc}), using estimated scene timing.")
    else:
        fallback_reason = "AUDIO_MISSING"

    print(
        f"[CAPTION] whisper_used={'true' if whisper_used else 'false'} "
        f"total_words={total_words_loaded} "
        f"fallback_reason={fallback_reason or 'none'}"
    )

    lines = []
    scenes_with_text = 0
    fallback_scenes = 0
    confidence_values: list[float] = []
    global_caption_cursor = 0.0
    for scene in scenes:
        text = (getattr(scene, "subtitle", None) or getattr(scene, "source_text", None) or "").strip()
        # Gate 6: strip [HOOK]/[BODY]/[CTA] labels BEFORE caption
        # generation — the last gate before ASS output. (Lazy import:
        # utils.video_pipeline lazily imports this module, so a top-level
        # import here would be circular.)
        try:
            from utils.video_pipeline import strip_script_labels
        except Exception:
            from backend.utils.video_pipeline import strip_script_labels  # type: ignore
        text = strip_script_labels(text)
        # Encoding fix (approved): normalize mojibake em dash sequence before caption generation.
        text = text.replace("â€”", "—")
        if not text:
            continue
        scenes_with_text += 1
        scene_role = str(getattr(scene, "role_label", "") or "").strip().lower()
        scene_start = float(getattr(scene, "start", 0))
        scene_end   = float(getattr(scene, "end", scene_start + 1))
        word_timings = None
        used_fallback_timing = False
        aligned_words = 0
        confidence = 0.0
        scene_fallback_reason = ""

        if all_word_timings:
            try:
                matched, new_index, aligned_words, confidence, reason, match_mode = _match_scene_word_timings(
                    all_word_timings=all_word_timings,
                    start_index=next_word_index,
                    text=text,
                    scene_start=scene_start,
                    scene_end=scene_end,
                )
                expected_len = _word_count(text)
                accepted = bool(matched)
                print(
                    "[WHISPER_MATCH] "
                    f"scene={getattr(scene, 'idx', '?')} "
                    f"aligned={aligned_words} "
                    f"confidence={confidence:.2f} "
                    f"accepted={'true' if accepted else 'false'} "
                    f"mode={match_mode if accepted else 'none'}"
                )
                if matched:
                    word_timings = matched
                    next_word_index = new_index
                    confidence_values.append(float(confidence or 0.0))
                    print(
                        f"[CAPTION] scene={getattr(scene, 'idx', '?')} "
                        f"aligned_words={aligned_words} confidence={confidence:.2f}"
                    )
                else:
                    print(
                        f"[CAPTION] scene={getattr(scene, 'idx', '?')} "
                        f"aligned_words={aligned_words} confidence={confidence:.2f} "
                        f"fallback_reason={reason}"
                    )
                    used_fallback_timing = True
                    scene_fallback_reason = reason or "ALIGN_NO_MATCH"
            except Exception as exc:
                print(
                    f"[CAPTION] scene={getattr(scene, 'idx', '?')} "
                    f"fallback_reason=ALIGN_EXCEPTION error={exc}"
                )
                used_fallback_timing = True
                scene_fallback_reason = "ALIGN_EXCEPTION"

        if not word_timings:
            fallback_start = max(scene_start, global_caption_cursor)
            fallback_end = max(scene_end, fallback_start + 0.3)
            word_timings = _estimate_word_timings_in_window(text, fallback_start, fallback_end)
            used_fallback_timing = True
            aligned_words = 0
            confidence = 0.0
            if not scene_fallback_reason:
                scene_fallback_reason = "ESTIMATION"

        if used_fallback_timing:
            fallback_scenes += 1
            # Per-scene observability even when estimation was used.
            print(
                f"[CAPTION] scene={getattr(scene, 'idx', '?')} "
                f"aligned_words={aligned_words} confidence={confidence:.2f} "
                f"fallback_reason={scene_fallback_reason or 'ESTIMATION'}"
            )

        collected_words.extend(dict(w) for w in word_timings)

        # Emphasis selection is display-only and sparse (at most one phrase per scene,
        # hook/cta may use up to two only if very short).
        emphasis_phrases = _choose_emphasis_phrases(text, role=scene_role)
        emphasis_state = {"phrases": [], "pos": 0}
        if emphasis_phrases:
            # Normalize phrase tokens for matching against karaoke words.
            norm_phrases = []
            for phrase in emphasis_phrases:
                toks = [_normalize_emphasis_token(t) for t in re.split(r"\s+", phrase.strip()) if t]
                toks = [t for t in toks if t]
                if toks:
                    norm_phrases.append(toks)
                    print(
                        f"[CAPTION_EMPHASIS] scene={getattr(scene, 'idx', '?')} "
                        f"role={scene_role or 'unknown'} phrase=\"{phrase.strip()}\""
                    )
            emphasis_state = {"phrases": norm_phrases, "pos": 0}

        chunks = _chunk_word_timings_phrase_aware(word_timings, max_words=_CHUNK_SIZE)
        if used_fallback_timing:
            chunk_preview = [" ".join(str(item.get("word", "")).strip() for item in chunk) for chunk in chunks]
            print(
                f"[CAPTION] scene={getattr(scene, 'idx', '?')} "
                f"subtitle={text!r} chunks={chunk_preview}"
            )
        prev_chunk_end = max(scene_start, global_caption_cursor) if used_fallback_timing else global_caption_cursor
        for chunk in chunks:
            if not chunk:
                continue
            if used_fallback_timing:
                # Estimated timings still respect the planned scene window, but should
                # never move backwards relative to already-emitted captions.
                chunk_start = min(max(prev_chunk_end, chunk[0]["start"]), scene_end - 0.1)
                chunk_end = min(max(chunk_start + 0.2, chunk[-1]["end"]), scene_end)
            else:
                # For Whisper-aligned chunks, follow real audio timing.
                chunk_start = max(prev_chunk_end, float(chunk[0]["start"]))
                chunk_end = max(chunk_start + 0.2, float(chunk[-1]["end"]))
            if chunk_end <= chunk_start:
                chunk_end = chunk_start + 0.3
            karaoke_text = (
                _karaoke_line_with_emphasis(chunk, emphasis_state, keyword_colour)
                if (emphasis_state.get("phrases") or []) else _karaoke_line(chunk)
            )
            lines.append(
                f"Dialogue: 0,{_ass_time(chunk_start)},{_ass_time(chunk_end)},"
                f"Default,,0,0,0,,{karaoke_text}"
            )
            prev_chunk_end = chunk_end
            global_caption_cursor = chunk_end

    print(
        "[CAPTION_SUMMARY] "
        f"whisper_used={'true' if whisper_used else 'false'} "
        f"total_words={total_words_loaded} "
        f"scenes={scenes_with_text} "
        f"fallback_scenes={fallback_scenes} "
        f"avg_confidence={(sum(confidence_values) / max(1, len(confidence_values))):.2f}"
    )

    if timing_info is not None:
        n_est = sum(1 for w in collected_words if w.get("estimated"))
        timing_info["words"] = collected_words
        timing_info["caption_style"] = style_key
        timing_info["timing_source"] = (
            "none" if not collected_words
            else "estimated" if n_est == len(collected_words)
            else "mixed" if n_est
            else "whisper"
        )

    return header + "\n".join(lines) + "\n"


# ── Optional faster-whisper integration ──────────────────────────────────────
# Gate 3 (Phase 3) — faster-whisper GPU tier.
#
# Device resolution goes through gpu_capability.whisper_device() (one
# question, never re-probed here): "cuda" when CUDA is available AND
# LOCAL_GPU_ENABLED != "off", else "cpu". Model: GPU -> "small",
# CPU -> "base" (the pre-Gate-3 default, preserved); env
# FAST_WHISPER_MODEL still overrides the model name on BOTH paths.
# compute_type: float16 on GPU, int8 on CPU (unchanged).
#
# float16-vs-int8 on CUDA was NOT measured in-gate: this VM has no
# CUDA, so no measurement was possible. float16 is the plan's DEFAULT
# choice; the measurement is deferred to the laptop (Gate 9
# micro-benchmark). Never present float16 as measured here.
#
# Model cache dir: explicit env WHISPER_MODEL_DIR (laptop default
# C:\AI\models\whisper; this VM default ~/.cache/huggingface). NO
# silent first-use download: if the weights are absent, the loader
# REFUSES with a RuntimeError naming the approved download command.
# Every WhisperModel construction also passes local_files_only=True,
# so the library itself can never reach the network either.
_FW_MODEL = None
_FW_MODEL_KEY = None

_WHISPER_GPU_MODEL = "small"
_WHISPER_CPU_MODEL = "base"
_WHISPER_GPU_COMPUTE_TYPE = "float16"
_WHISPER_CPU_COMPUTE_TYPE = "int8"
# Approved download sizes (plan §5 M1/M2) for the refusal message.
_WHISPER_MODEL_SIZES_MB = {"small": 486, "base": 142}


def _whisper_model_dir() -> Path:
    """Where faster-whisper weights live.

    Explicit ``WHISPER_MODEL_DIR`` wins; otherwise the laptop default
    ``C:\\AI\\models\\whisper`` on Windows, ``~/.cache/huggingface``
    elsewhere (this VM; ``HF_HOME`` honoured when set). The dir is a
    model ROOT, not one model's folder: it may hold per-model subdirs
    (the manifest's ``--local-dir`` layout) and/or an HF hub cache.
    """
    raw = (os.getenv("WHISPER_MODEL_DIR", "") or "").strip()
    if raw:
        return Path(os.path.expanduser(raw))
    if os.name == "nt":
        return Path(r"C:\AI\models\whisper")
    hf_home = (os.getenv("HF_HOME", "") or "").strip()
    if hf_home:
        return Path(os.path.expanduser(hf_home))
    return Path.home() / ".cache" / "huggingface"


def _whisper_repo_id(model_name: str) -> str:
    """HF repo id for a model name (``base`` -> Systran/faster-whisper-base)."""
    name = (model_name or "").strip()
    if "/" in name:
        return name
    return f"Systran/faster-whisper-{name}"


def _find_whisper_model_files(model_name: str, model_dir: Path):
    """Locate installed weights for ``model_name`` under ``model_dir``.

    Three layouts are accepted (all produced by approved commands):
      1. direct: ``<model_dir>/<name>/model.bin`` — from the manifest's
         ``huggingface-cli download <repo> --local-dir <model_dir>/<name>``.
      2. HF hub cache: ``<hub>/models--Systran--faster-whisper-<name>/
         snapshots/*/model.bin`` where ``<hub>`` is ``<model_dir>/hub``
         or ``<model_dir>`` itself (``download_root`` is the hub dir).
      3. an explicit model path (``FAST_WHISPER_MODEL`` naming a dir
         that holds ``model.bin``).

    Returns ``(load_arg, download_root)`` for the ``WhisperModel``
    constructor — ``load_arg`` is the path or size name, ``download_root``
    the hub dir (``None`` for a direct path) — or ``(None, None)``
    when the weights are absent in every layout.
    """
    name = (model_name or "").strip()
    if not name:
        return None, None
    # Layout 3: an explicit directory path.
    as_path = Path(os.path.expanduser(name))
    if as_path.is_dir() and (as_path / "model.bin").is_file():
        return name, None
    # Layout 1: direct <model_dir>/<name>/model.bin.
    direct = model_dir / name / "model.bin"
    if direct.is_file():
        return str(model_dir / name), None
    # Layout 2: HF hub cache under <model_dir>/hub or <model_dir>.
    repo_dir = "models--" + _whisper_repo_id(name).replace("/", "--")
    for hub_root in (model_dir / "hub", model_dir):
        snapshots = hub_root / repo_dir / "snapshots"
        if not snapshots.is_dir():
            continue
        for snap in sorted(snapshots.iterdir()):
            if (snap / "model.bin").is_file():
                return name, str(hub_root)
    return None, None


def _whisper_missing_message(model_name: str, model_dir: Path) -> str:
    """Refusal message: names the approved download command, no download."""
    name = (model_name or "").strip()
    repo = _whisper_repo_id(name)
    short = name.rsplit("/", 1)[-1].replace("faster-whisper-", "") or name
    size = _WHISPER_MODEL_SIZES_MB.get(short)
    size_note = f" ({size} MB)" if size else ""
    return (
        f"faster-whisper model '{name}' is not installed under "
        f"{model_dir}. No download was attempted (models are never "
        f"downloaded silently). Download it with the approved command"
        f"{size_note}: huggingface-cli download {repo} "
        f"--local-dir {model_dir / short} "
        f"then retry. (Set WHISPER_MODEL_DIR if the weights live elsewhere.)"
    )


def _resolve_whisper_config() -> dict:
    """Device + model + compute_type for this machine (Gate 3).

    Device comes from ``gpu_capability.whisper_device()``. Model:
    ``FAST_WHISPER_MODEL`` wins when set; else ``"small"`` on CUDA,
    ``"base"`` on CPU. compute_type: ``float16`` on CUDA (plan default
    — measurement deferred to the laptop, Gate 9), ``int8`` on CPU.
    """
    info = whisper_device()
    device = info.get("device", "cpu")
    env_model = (os.getenv("FAST_WHISPER_MODEL", "") or "").strip()
    if env_model:
        model = env_model
    elif device == "cuda":
        model = _WHISPER_GPU_MODEL
    else:
        model = _WHISPER_CPU_MODEL
    compute_type = (
        _WHISPER_GPU_COMPUTE_TYPE if device == "cuda" else _WHISPER_CPU_COMPUTE_TYPE
    )
    return {
        "model": model,
        "device": device,
        "compute_type": compute_type,
        "reason": info.get("reason", ""),
    }


def _get_faster_whisper_model(
    model_name: str | None = None,
    device: str | None = None,
    compute_type: str | None = None,
):
    """Load and cache the faster-whisper model at module scope (never reload per call).

    With no arguments the device/model/compute_type are resolved via
    :func:`_resolve_whisper_config` (GPU -> small/float16, CPU ->
    base/int8, ``FAST_WHISPER_MODEL`` override wins). The cache is
    keyed on (model, device, compute_type, load target), so a CPU
    ``base`` and a CUDA ``base`` are different entries — the old
    name-only key could have returned a CPU-loaded model to a GPU
    caller.

    Raises ``RuntimeError`` naming the approved download command when
    the weights are absent — never a silent download. Callers
    (``generate_ass_captions`` / ``generate_ass_from_scenes``) keep
    their pre-existing contract: they catch this, log the message,
    and fall back to estimated timings.
    """
    global _FW_MODEL, _FW_MODEL_KEY
    config = _resolve_whisper_config()
    name = ((model_name or config["model"]) or "base").strip() or "base"
    use_device = (device or config["device"] or "cpu").strip() or "cpu"
    use_compute = (compute_type or config["compute_type"] or "int8").strip() or "int8"

    model_dir = _whisper_model_dir()
    load_arg, download_root = _find_whisper_model_files(name, model_dir)
    if load_arg is None:
        raise RuntimeError(_whisper_missing_message(name, model_dir))

    key = (name, use_device, use_compute, load_arg, download_root)
    if _FW_MODEL is not None and _FW_MODEL_KEY == key:
        return _FW_MODEL

    from faster_whisper import WhisperModel  # type: ignore

    print(
        f"[WHISPER] loading model={name} device={use_device} "
        f"compute_type={use_compute} dir={model_dir} "
        f"reason={config.get('reason', '')}"
    )
    kwargs: dict = {
        "device": use_device,
        "compute_type": use_compute,
        "local_files_only": True,
    }
    if download_root is not None:
        kwargs["download_root"] = download_root
    _FW_MODEL = WhisperModel(load_arg, **kwargs)
    _FW_MODEL_KEY = key
    return _FW_MODEL


def clamp_caption_words_to_duration(words, duration_s, *, min_len: float = 0.02) -> list:
    """Fit Whisper word timings to the FINAL video length (#148 / T6).

    Captions are timed against the full narration, but the render
    trims/pads the video to the planned duration afterwards
    (``normalize_output_duration``). A word that genuinely runs past
    the cut is truncated to the cut; a word that starts at/after the
    cut is not in the video at all and is dropped. Nothing is shifted
    earlier and no timestamp is invented — starts and in-range ends
    are untouched.
    """
    if duration_s is None:
        return [dict(w) for w in (words or [])]
    limit = float(duration_s)
    out = []
    for w in words or []:
        try:
            start, end = float(w["start"]), float(w["end"])
        except (KeyError, TypeError, ValueError):
            out.append(dict(w))  # malformed: leave for the QA validator to flag
            continue
        if start >= limit - min_len:
            continue
        item = dict(w)
        if end > limit:
            item["end"] = round(limit, 3)
        out.append(item)
    return out


def _whisper_word_timings(audio_path: str, start_offset: float = 0.0) -> List[dict]:
    """
    Use faster-whisper for word timestamps.
    Model is cached at module scope. Device/model/compute_type come
    from _resolve_whisper_config() (Gate 3): GPU -> small/float16,
    CPU -> base/int8, FAST_WHISPER_MODEL override wins on both paths.
    Timings come from the model, never estimated.
    """
    config = _resolve_whisper_config()
    model = _get_faster_whisper_model(
        config["model"], config["device"], config["compute_type"]
    )

    timings: List[dict] = []
    segments, _info = model.transcribe(
        str(audio_path),
        word_timestamps=True,
    )
    for segment in segments:
        for w in getattr(segment, "words", []) or []:
            word = getattr(w, "word", "") or ""
            start = getattr(w, "start", None)
            end = getattr(w, "end", None)
            if start is None or end is None:
                continue
            text = str(word).strip()
            # Whisper sometimes emits "60%." as ONE token while the
            # script has two ("sixty percent") — split digit+percent
            # so sequential alignment can match both words (live
            # Dec 11, 2026). Timing split at the midpoint.
            import re as _re

            m = _re.fullmatch(r"(\d+(?:\.\d+)?)%[.,!?]?", text)
            if m:
                mid = (float(start) + float(end)) / 2.0
                timings.append({
                    "word": m.group(1),
                    "start": round(float(start) + float(start_offset), 3),
                    "end": round(mid + float(start_offset), 3),
                })
                timings.append({
                    "word": "percent",
                    "start": round(mid + float(start_offset), 3),
                    "end": round(float(end) + float(start_offset), 3),
                })
                continue
            timings.append(
                {
                    "word": text,
                    "start": round(float(start) + float(start_offset), 3),
                    "end": round(float(end) + float(start_offset), 3),
                }
            )
    return timings
