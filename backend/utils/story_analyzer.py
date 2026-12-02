"""Story Analyzer — Gate 3, ThreadAngle 2.0 Phase 2.

Input: topic, picked hook, script beats (+ optional supplied sources).
Output: a story object ``{audience, core_claim, claims, beats, tone,
duration_estimate}``.

One Claude Haiku call (prompt in this module) supplies the editorial
judgement — audience, core claim, tone. The claim list is NOT the
model's invention: claims are EXTRACTED from the script by the
deterministic :func:`extract_claims` below, and any claim the model
proposes that does not match a sentence in the script is dropped and
counted (``claims_dropped_ungrounded``). Every stat in the script must
appear as a claim; a claim with no source in the input gets status
``needs-source`` and ``source: None`` — a source string is only ever
copied from the caller's supplied sources, never written by the
model. The duration estimate is computed deterministically from the
calibrated TTS rate (``utils.tts_calibration``), never taken from the
model — numbers are measured, not guessed (plan §Gate 2 ethos).

Claim types: ``fact`` | ``stat`` | ``test-result`` | ``opinion``.
Claim statuses: ``sourced`` | ``needs-source`` | ``unverifiable``.
The analyzer itself only ever assigns ``sourced`` or
``needs-source``; ``unverifiable`` is the Evidence Director's verdict
(plan §Gate 3) for a claim no supplied source can support.

Parse failure raises :class:`StoryParseError`; the route turns it
into HTTP 400. Never a silent ``None``.
"""
from __future__ import annotations

import json
import logging
import os
import re

from utils.hook_engine import anthropic_cost_usd
from utils.tts_calibration import estimate_seconds

logger = logging.getLogger(__name__)

# Same model + call shape as hook_engine.py / script_planner.py.
STORY_MODEL = "claude-haiku-4-5-20251001"
STORY_MAX_TOKENS = 1500

CLAIM_TYPES: tuple[str, ...] = ("fact", "stat", "test-result", "opinion")
CLAIM_STATUSES: tuple[str, ...] = ("sourced", "needs-source", "unverifiable")


class StoryParseError(ValueError):
    """The model returned output that is not a usable story object."""


class StoryGenerationError(RuntimeError):
    """The Claude call itself failed (auth, rate limit, network, …)."""


# ── Deterministic claim extraction ─────────────────────────────────────────
# A sentence becomes a claim only when it carries a claim signal:
#   * stat        — a number that asserts a measurement (%, counts of
#                   people/studies, "1 in 5", "top fifth" with a number)
#   * test-result — a personal outcome ("reps", "score", "puts you in")
#   * opinion     — a judgement marker (superlative, "should", "I think")
# Procedural / instructional sentences ("Stand up, sit down…",
# "Try it now…") carry no claim signal and produce no claim — they
# are directions, not assertions. This keeps the extractor exact:
# every stat in the script appears as a claim, and no instruction is
# mistaken for one.

_NUMBER_WORDS = (
    "one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    "thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|"
    "twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred"
)

_STAT_RE = re.compile(
    r"(\d+\s*%|\d[\d,]*\s*(adults|people|participants|studies|patients)"
    r"|\b\d+\s+in\s+\d+\b"
    r"|\b(?:" + _NUMBER_WORDS + r")\s+in\s+(?:five|ten|twenty|hundred)\b"
    r"|\b(?:" + _NUMBER_WORDS + r")\b[^.]{0,50}\b(percent|%)"
    r"|\btop\s+(fifth|third|quarter|half)\b[^.]{0,40}\d)"
    r"|(\d+\s*%[^.]*\b(lower|higher|more|less)\b)",
    re.IGNORECASE,
)

_TEST_RESULT_RE = re.compile(
    r"(\breps\b|\bscore\b|\bputs you in\b)",
    re.IGNORECASE,
)

_OPINION_RE = re.compile(
    r"(\b(most|best|worst|greatest|easiest|hardest|honest|amazing|"
    r"incredible|unbelievable|shocking|perfect|useless)\b"
    r"|\b(should|must|ought to)\b|\bi think\b|\bin my opinion\b"
    r"|\beveryone knows\b)",
    re.IGNORECASE,
)

_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+")

# Tokens too generic to identify a source ("study", "journal", …) are
# never used as match keys — a source only matches a sentence on a
# distinctive token (author surname, journal name, year).
_GENERIC_SOURCE_TOKENS = {
    "study", "studies", "journal", "network", "open", "research",
    "paper", "report", "data", "results", "authors", "al", "et",
    "the", "and", "for", "with", "from", "published", "press",
}


def _split_sentences(text: str) -> list[str]:
    """Split beat text into sentences; keep the text verbatim."""
    return [
        s.strip()
        for s in _SENTENCE_RE.split((text or "").strip())
        if s.strip()
    ]


def _match_source(sentence: str, sources: list[str]) -> str | None:
    """The supplied source a sentence cites, or None.

    A source matches when the sentence contains the source string
    itself, or a distinctive token from it (author surname, journal
    name, 4-digit year). Nothing else counts — the model is never
    asked to invent a citation, and no citation is ever synthesized
    here.
    """
    lowered = sentence.lower()
    for source in sources or []:
        src = (source or "").strip()
        if not src:
            continue
        if src.lower() in lowered:
            return src
        tokens = re.findall(r"[A-Za-z]{4,}|\b\d{4}\b", src)
        for token in tokens:
            if token.lower() in _GENERIC_SOURCE_TOKENS:
                continue
            if token.lower() in lowered:
                return src
    return None


def _classify_sentence(sentence: str) -> str | None:
    """Claim type for one sentence, or None when it asserts nothing
    checkable (a direction, a dare, a setup line)."""
    if _TEST_RESULT_RE.search(sentence):
        return "test-result"
    if _STAT_RE.search(sentence):
        return "stat"
    if _OPINION_RE.search(sentence):
        return "opinion"
    return None


def extract_claims(
    beats: list[dict], sources: list[str] | None = None
) -> list[dict]:
    """Deterministically extract the claim list from script beats.

    Every sentence carrying a claim signal becomes exactly one claim,
    in script order, with ``type``, the matched supplied ``source``
    (or ``None``), ``status`` (``sourced`` when a source matched,
    otherwise ``needs-source``), and its beat location. No claim is
    invented: a sentence with no signal produces no claim, and a
    claim with no supplied source keeps ``source: None``.
    """
    sources = list(sources or [])
    claims: list[dict] = []
    for beat_idx, beat in enumerate(beats or []):
        role = str((beat or {}).get("role") or "")
        for sentence in _split_sentences(str((beat or {}).get("text") or "")):
            claim_type = _classify_sentence(sentence)
            if claim_type is None:
                continue
            source = _match_source(sentence, sources)
            claims.append(
                {
                    "text": sentence,
                    "type": claim_type,
                    "source": source,
                    "status": "sourced" if source else "needs-source",
                    "beat_role": role,
                    "beat_idx": beat_idx,
                }
            )
    return claims


def estimate_duration_seconds(beats: list[dict]) -> float:
    """Deterministic duration estimate: the calibrated TTS rate
    applied to every beat's words, summed. Never the model's number."""
    total = 0.0
    for beat in beats or []:
        total += estimate_seconds(str((beat or {}).get("text") or "")).seconds
    return round(total, 3)


# ── Claude story analysis (one Haiku call) ──────────────────────────────────

def build_story_prompt(
    topic: str,
    hook_text: str,
    beats: list[dict],
    sources: list[str] | None = None,
) -> str:
    """The story-analysis prompt: editorial judgement only. The model
    is told the claims come from the script — it must not invent
    studies, percentages, or citations, and must only cite sources
    from the supplied list."""
    beat_lines = "\n".join(
        f"- [{beat.get('role', '')}] {beat.get('text', '')}"
        for beat in beats
    )
    source_block = ""
    if sources:
        source_lines = "\n".join(f"- {src}" for src in sources)
        source_block = (
            "\nSUPPLIED SOURCES (the ONLY sources you may cite — a claim "
            "with no source here is unsourced, say so):\n" + source_lines + "\n"
        )
    else:
        source_block = (
            "\nSUPPLIED SOURCES: none. Every claim in this script is "
            "unsourced — say so, do not invent a citation.\n"
        )
    return f"""You are the story analyst for BodyTruth — a YouTube Shorts channel about real human-body tests and science. Analyse this script draft into a story object.

TOPIC: {topic}
PICKED HOOK: {hook_text}
SCRIPT BEATS:
{beat_lines}
{source_block}
RULES:
- Return ONLY valid JSON (no markdown fences, no explanation):
{{"audience": "...", "core_claim": "...", "tone": "...", "claims": [{{"text": "...", "type": "fact|stat|test-result|opinion"}}]}}
- "audience": one sentence — who this Short is for.
- "core_claim": one sentence — the single idea the video proves.
- "tone": a few words (e.g. "direct, encouraging, test-first").
- "claims": extract the checkable claims FROM THE SCRIPT ONLY, one per claim, copying the script's wording. Every number/stat in the script must appear as a claim. Never invent a study, a percentage, or a medical claim that is not in the script. Never write a "source" field — sourcing is decided separately from the supplied list.
- Plain words only. No hashtags, no emojis."""


def parse_story_response(
    text: str,
    beats: list[dict],
    sources: list[str] | None = None,
) -> dict:
    """Parse the model's JSON into a story object.

    The model's audience / core_claim / tone are kept; its claim list
    is cross-checked against the script and replaced by the
    deterministic extraction — a model claim whose text does not match
    a script sentence is dropped and counted, so the story can never
    carry an invented claim. ``duration_estimate`` is computed
    deterministically, never taken from the model.

    Raises :class:`StoryParseError` on malformed JSON or a missing
    audience / core_claim / tone. Never a silent partial story.
    """
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise StoryParseError(
            f"Story analysis returned invalid JSON: {exc}"
        ) from exc
    if not isinstance(data, dict):
        raise StoryParseError("Story analysis returned JSON that is not an object.")
    audience = str(data.get("audience") or "").strip()
    core_claim = str(data.get("core_claim") or "").strip()
    tone = str(data.get("tone") or "").strip()
    if not audience:
        raise StoryParseError("Story analysis returned no 'audience'.")
    if not core_claim:
        raise StoryParseError("Story analysis returned no 'core_claim'.")
    if not tone:
        raise StoryParseError("Story analysis returned no 'tone'.")

    # Grounding check: a model claim only survives if its words match
    # a sentence in the script. Anything else is an invented claim.
    script_sentences = []
    for beat in beats or []:
        script_sentences.extend(
            _split_sentences(str((beat or {}).get("text") or ""))
        )
    normalized_script = " ".join(script_sentences).lower()

    def _grounded(claim_text: str) -> bool:
        words = [
            w for w in re.findall(r"[a-z0-9]+", claim_text.lower()) if len(w) > 3
        ]
        if not words:
            return False
        hits = sum(1 for w in words if w in normalized_script)
        return hits >= max(1, len(words) // 2)

    model_claims = data.get("claims") or []
    if not isinstance(model_claims, list):
        raise StoryParseError("Story analysis 'claims' is not a list.")
    dropped = 0
    for item in model_claims:
        if not isinstance(item, dict):
            dropped += 1
            continue
        if not _grounded(str(item.get("text") or "")):
            dropped += 1

    claims = extract_claims(beats, sources)
    return {
        "audience": audience,
        "core_claim": core_claim,
        "claims": claims,
        "beats": beats,
        "tone": tone,
        "duration_estimate": estimate_duration_seconds(beats),
        "claims_dropped_ungrounded": dropped,
    }


def planned_cost_usd(
    prompt: str, max_tokens: int = STORY_MAX_TOKENS
) -> tuple[int, float]:
    """Planned cost BEFORE the call: input tokens estimated at ~4
    chars/token (documented estimate) plus the full ``max_tokens``
    output budget as the worst case."""
    input_tokens = max(1, len(prompt) // 4)
    planned_tokens = input_tokens + max_tokens
    return planned_tokens, anthropic_cost_usd(input_tokens, max_tokens)


async def analyze_story_with_claude(
    topic: str,
    hook_text: str,
    beats: list[dict],
    sources: list[str] | None = None,
    client=None,
) -> tuple[dict, dict]:
    """One Haiku call for a story object. Returns (story, usage).

    ``usage`` is ``{"input_tokens": int, "output_tokens": int}`` from
    the response, for the cost ledger. ``client`` is injectable for
    tests; when omitted, an ``AsyncAnthropic`` client is built from
    ``ANTHROPIC_API_KEY``.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if client is None and not api_key:
        raise StoryGenerationError(
            "ANTHROPIC_API_KEY is not configured — story analysis "
            "needs a Claude key (or use dry-run)."
        )
    prompt = build_story_prompt(topic, hook_text, beats, sources)
    if client is None:
        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(api_key=api_key)
    try:
        response = await client.messages.create(
            model=STORY_MODEL,
            max_tokens=STORY_MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:
        raise StoryGenerationError(
            f"Claude story analysis failed: {exc}"
        ) from exc
    try:
        text = response.content[0].text.strip()
    except (AttributeError, IndexError, KeyError) as exc:
        raise StoryParseError(
            "Claude story analysis returned an empty response."
        ) from exc
    story = parse_story_response(text, beats, sources)
    usage = getattr(response, "usage", None)
    usage_dict = {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
    }
    return story, usage_dict


# ── Dry-run (no Claude call — genuinely free) ───────────────────────────────

def generate_dry_run_story(
    topic: str,
    hook_text: str,
    beats: list[dict],
    sources: list[str] | None = None,
) -> dict:
    """Deterministic template story: the same deterministic claim
    extraction as the live path, with template editorial fields. No
    provider call is made — the dry-run chain spends $0."""
    return {
        "audience": (
            f"Adults curious whether they can pass the {topic.strip()}."
        ),
        "core_claim": hook_text.strip(),
        "claims": extract_claims(beats, sources),
        "beats": beats,
        "tone": "direct, encouraging, test-first",
        "duration_estimate": estimate_duration_seconds(beats),
        "claims_dropped_ungrounded": 0,
    }
