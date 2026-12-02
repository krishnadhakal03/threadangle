"""Hook Engine — Gate 1, ThreadAngle 2.0 Phase 2.

For one BodyTruth topic, generate 5 Shorts-first hooks (one Claude
Haiku call), score each with a deterministic rubric, and let the user
pick one. The picked hook flows into the script planner (Gate 2).

Why new, not reuse (plan F3): the existing ``hook_generator.py`` is
Twitter-shaped, unscored, and returns ``None`` silently on parse
failure; ``POST /generate-hooks`` is Twitter hooks with a 5/day limit.
Neither is Shorts-first. Both keep working untouched — this module
does not import either of them.

Design (plan §Gate 1, Appendix B):
  * Generation — ONE Claude Haiku call per topic
    (``claude-haiku-4-5-20251001``, ``max_tokens`` ~1500 — the same
    model and call shape as ``hook_generator.py``). Five archetypes,
    adapted to BodyTruth Shorts: (1) curiosity gap, (2) bold claim,
    (3) number/stat, (4) test dare ("Can you pass…?"), (5) myth-vs-fact.
    Each hook: ``text`` (target ≤12 words — speakable in ~3s;
    hard cap 20 words), ``type``, ``why_it_works`` (one sentence).
  * Scoring — deterministic rubric, NO model call (same pattern as
    ``score_scene_heuristic`` in ``visual_scoring.py``). Five
    dimensions × 0–2 = /10: clarity, curiosity gap, specificity,
    speakability, BodyTruth fit. Each score carries a per-dimension
    reasoning string. Scoring is a pure function, so it is
    unit-testable to exact expected values and stable across runs.
  * Dry-run — NO Claude call. Returns 5 deterministic template hooks
    filled from the topic, scored by the same rubric, marked
    ``dry_run: True``. Dry-run stays genuinely free (Phase 1 rule).
  * Cost — the one Haiku call is ledgered by the caller via
    ``utils.cost.record_costs()`` as ``provider="anthropic"`` (planned
    from ``max_tokens``, actual from the response ``usage``). The
    pricing constants live here so the ledger math has one home.
  * Parse failure — raises :class:`HookParseError`; the route turns
    it into HTTP 400 with a clear message. Never a silent ``None``.

Hook scores are measures of the plan's own properties (clarity,
specificity, sourcing) — never a prediction of YouTube performance.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

# ── Model + pricing (Haiku 4.5 standard rates, verified 2026-12-02
# against Anthropic's published pricing: $1 / $5 per million tokens) ──
HOOK_MODEL = "claude-haiku-4-5-20251001"
HOOK_MAX_TOKENS = 1500
HAIKU_USD_PER_MILLION_INPUT_TOKENS = 1.00
HAIKU_USD_PER_MILLION_OUTPUT_TOKENS = 5.00

#: Target ≤12 words, hard cap 20 (Appendix B speakability band).
HOOK_TARGET_WORDS = 12
HOOK_MAX_WORDS = 20

#: (key, display label) in the order the model must return them.
HOOK_TYPES: tuple[tuple[str, str], ...] = (
    ("curiosity_gap", "Curiosity Gap"),
    ("bold_claim", "Bold Claim"),
    ("number_stat", "Number / Stat"),
    ("test_dare", "Test Dare"),
    ("myth_vs_fact", "Myth vs Fact"),
)
_HOOK_TYPE_BY_LABEL = {label.lower(): key for key, label in HOOK_TYPES}
_HOOK_TYPE_KEYS = {key for key, _ in HOOK_TYPES}

MAX_TOPIC_LENGTH = 500  # same bound as routes/free.py


class HookParseError(ValueError):
    """The model returned output that is not a usable 5-hook JSON set."""


class HookGenerationError(RuntimeError):
    """The Claude call itself failed (auth, rate limit, network, …)."""


# ── Rubric word lists (Appendix B, made deterministic) ─────────────────────
# A "concrete body noun" is what lifts a hook from vague to specific.
_BODY_NOUNS = {
    "test", "grip", "strength", "chair", "stand", "walk", "walking",
    "speed", "leg", "legs", "heart", "muscle", "muscles", "brain",
    "body", "balance", "blood", "pressure", "bone", "bones", "sleep",
    "age", "ageing", "aging", "health", "live", "life", "longevity",
    "mortality", "fitness", "push-up", "pushup", "sit", "squat",
    "lung", "lungs", "knee", "knees", "hip", "hips", "shoulder",
    "arm", "arms", "hand", "hands", "finger", "foot", "feet",
    "stamina", "flexibility", "posture", "spine", "joint", "joints",
    "calorie", "weight", "fat", "energy", "breath", "breathing",
    "eyes", "hearing", "skin", "doctor", "doctors", "study",
    "research", "death", "disease",
}

# A "named test" is a specific test name, not the bare word "test".
# ("the test doctors use" is NOT a named test — see the 8/10 worked
# example in Appendix B, where it scores specificity 1, not 2.)
_NAMED_TESTS = (
    "chair-stand test", "chair stand test", "grip strength test",
    "wall-sit test", "wall sit test", "one-leg stand test",
    "one leg stand test", "balance test", "walking speed test",
    "push-up test", "pushup test", "sit-and-reach test",
    "plank test", "squat test", "step test", "timed up and go test",
    "sit-to-stand test",
)

_NUMBER_WORDS = {
    "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
    "sixteen", "seventeen", "eighteen", "nineteen", "twenty",
    "thirty", "forty", "fifty", "sixty", "seventy", "eighty",
    "ninety", "hundred", "thousand", "half", "third", "quarter",
    # "one" is deliberately NOT here: "no one" / "someone" / "anyone"
    # would false-positive as a number. A lone "one" is caught by the
    # named-test and body-noun rules instead.
}

_VAGUE_SUPERLATIVES = {
    "shocking", "shock", "amazing", "unbelievable", "incredible",
    "insane", "mind-blowing", "mindblowing", "jaw-dropping",
    "jawdropping", "you won't believe", "wont believe",
    "nobody tells you", "what nobody tells",
}

_TEASE_WORDS = {
    "shock", "shocking", "surprise", "surprises", "surprising",
    "secret", "secrets", "never", "nobody", "reveals", "revealed",
    "hidden", "truth", "what nobody", "you won't believe",
}

_QUESTION_OPENERS = (
    "can you", "could you", "do you", "are you", "have you",
    "will you", "why does", "why do", "why is", "how long",
    "how many", "how fast", "how far", "how often", "what happens",
    "what does", "what if", "which", "is your", "does your",
    "can i", "should you",
)

# Diagnosis / medical-directive language, or an unsourceable medical
# claim: BodyTruth fit 0. ("cures" / "cure" as a verb, a disease named
# as something the viewer has, a directive to take/stop medicine.)
_DIAGNOSIS_PATTERNS = (
    "you have ", "you've got ", "you suffer", "you're sick",
    "you are sick", "diagnosed", "cure ", "cures ", "miracle cure",
    "you must take", "you should take", "stop taking",
    "take this pill", "take this medicine", "you will die",
    "guaranteed to", "reverses aging", "reverses ageing",
    "doctors don't want", "doctors dont want",
)
_DISEASE_WORDS = {
    "diabetes", "cancer", "alzheimer", "alzheimer's", "arthritis",
    "dementia", "heart disease", "kidney disease", "liver disease",
}

# Borderline advice ("try this") — a body fact that is hard to source.
_ADVICE_PATTERNS = (
    "try this", "do this every", "start doing", "do it every",
    "every morning", "every single day",
)

_JARGON = {
    "sarcopenia", "sarcopenic", "mitochondria", "mitochondrial",
    "vo2", "hypertrophy", "cortisol", "telomere", "telomeres",
    "proprioception", "glycation", "autophagy",
}

_BRACKET_LABEL_RE = re.compile(r"\[[A-Z][A-Z0-9_ ]*\]")
_WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’\-][A-Za-z0-9]+)*")


def count_words(text: str) -> int:
    """Word count for the rubric: tokens containing at least one
    alphanumeric character. A standalone em-dash ("—") is NOT a word —
    Appendix B counts "Your grip strength predicts how long you will
    live — here's the test doctors use." as 14 words, not 15."""
    return len(_WORD_RE.findall(text or ""))


def _tokens(text: str) -> list[str]:
    return [t.lower() for t in _WORD_RE.findall(text or "")]


def _has_body_noun(text_lower: str) -> bool:
    tokens = set(_tokens(text_lower))
    return any(
        noun in tokens or noun in text_lower for noun in _BODY_NOUNS
    )


def _has_named_test(text_lower: str) -> bool:
    return any(named in text_lower for named in _NAMED_TESTS)


def _has_number(text_lower: str) -> bool:
    if re.search(r"\d", text_lower):
        return True
    cleaned = re.sub(
        r"\b(no one|someone|anyone|everyone)\b", " ", text_lower
    )
    return bool(set(_tokens(cleaned)) & _NUMBER_WORDS)


def _sentence_fragments(text: str) -> list[str]:
    """Non-empty fragments split on sentence-ending punctuation."""
    return [
        frag.strip()
        for frag in re.split(r"[.!?]+", text or "")
        if frag.strip()
    ]


# ── Scoring (pure function — Appendix B) ────────────────────────────────────

@dataclass
class HookScore:
    clarity: int
    curiosity_gap: int
    specificity: int
    speakability: int
    bodytruth_fit: int
    total: int
    reasoning: dict

    def as_dict(self) -> dict:
        return {
            "clarity": self.clarity,
            "curiosity_gap": self.curiosity_gap,
            "specificity": self.specificity,
            "speakability": self.speakability,
            "bodytruth_fit": self.bodytruth_fit,
            "total": self.total,
            "reasoning": dict(self.reasoning),
        }


def score_hook(text: str) -> HookScore:
    """Score one hook text 0–10 on the Appendix B rubric.

    Pure function — no model call, no I/O, deterministic. The worked
    examples in Appendix B are fixed test cases in test_hook_engine.py:
    "Can you pass the chair-stand test?" → 10/10, "This will shock
    you." → 4/10, the 14-word grip-strength hook → 8/10.
    """
    raw = text or ""
    text_lower = raw.lower().strip()
    words = count_words(raw)
    reasoning: dict[str, str] = {}

    # ── Clarity ─────────────────────────────────────────────────────
    if not text_lower:
        clarity = 0
        reasoning["clarity"] = "Empty hook — nothing to say."
    elif _BRACKET_LABEL_RE.search(raw):
        clarity = 0
        reasoning["clarity"] = (
            "Contains a bracketed label (e.g. [HOOK]) instead of "
            "speakable copy."
        )
    elif (
        len([f for f in _sentence_fragments(raw) if count_words(f) >= 3])
        >= 2
    ):
        clarity = 0
        reasoning["clarity"] = (
            "Two ideas at once — two full sentences in one hook; "
            "split into separate hooks."
        )
    else:
        parts = [
            p.strip()
            for p in re.split(r"\s+and\s+", text_lower, flags=re.IGNORECASE)
            if p.strip()
        ]
        two_ideas = False
        if len(parts) >= 2:
            noun_parts = sum(1 for p in parts if _has_body_noun(p))
            two_ideas = noun_parts >= 2
        if two_ideas:
            clarity = 0
            reasoning["clarity"] = (
                "Two ideas at once — 'and' joins two different body "
                "claims; split into separate hooks."
            )
        elif re.match(r"^(this|that|it)\b", text_lower) and not _has_body_noun(
            text_lower
        ):
            clarity = 1
            reasoning["clarity"] = (
                "Understandable, but relies on 'this' / 'that' with no "
                "concrete subject — a first-time viewer does not know "
                "what the video is about."
            )
        elif words > HOOK_MAX_WORDS:
            clarity = 1
            reasoning["clarity"] = (
                f"Understandable but wordy ({words} words) — trim to "
                "one idea."
            )
        elif set(_tokens(text_lower)) & _JARGON:
            clarity = 1
            reasoning["clarity"] = (
                "Understandable, but carries jargon a first-time "
                "viewer may not know."
            )
        else:
            clarity = 2
            reasoning["clarity"] = (
                "One idea, plain words, readable in one breath."
            )

    # ── Curiosity gap ───────────────────────────────────────────────
    asks_question = raw.strip().endswith("?") or any(
        text_lower.startswith(opener) or f" {opener}" in text_lower
        for opener in _QUESTION_OPENERS
    )
    promises_answer = any(
        phrase in text_lower
        for phrase in (
            "here's the test", "here is the test", "here's how",
            "here is how", "find out", "the test doctors use",
        )
    )
    if asks_question or promises_answer:
        gap = 2
        reasoning["curiosity_gap"] = (
            "Opens a specific question the video promises to answer."
        )
    elif any(tease in text_lower for tease in _TEASE_WORDS):
        gap = 1
        reasoning["curiosity_gap"] = (
            "A mild tease, but no clear question the video answers."
        )
    else:
        gap = 0
        reasoning["curiosity_gap"] = (
            "No question at all — a flat statement with nothing to "
            "resolve by watching."
        )

    # ── Specificity ─────────────────────────────────────────────────
    if _has_number(text_lower) or _has_named_test(text_lower):
        specificity = 2
        reasoning["specificity"] = (
            "Concrete number, named test, or named body part."
        )
    elif _has_body_noun(text_lower):
        specificity = 1
        reasoning["specificity"] = (
            "A concrete noun, but no number and no named test."
        )
    else:
        specificity = 0
        reasoning["specificity"] = (
            "Vague superlative with no concrete number, test, or "
            "body part."
        )

    # ── Speakability (0–3s) ─────────────────────────────────────────
    if not text_lower:
        speakability = 0
        reasoning["speakability"] = "Empty hook — nothing to speak."
    elif _BRACKET_LABEL_RE.search(raw):
        speakability = 0
        reasoning["speakability"] = (
            "Contains a bracketed label — not speakable copy."
        )
    elif words > HOOK_MAX_WORDS:
        speakability = 0
        reasoning["speakability"] = (
            f"{words} words — over the 20-word hard cap, not "
            "speakable in ~3s."
        )
    elif "http://" in text_lower or "https://" in text_lower or any(
        len(tok) >= 15 and not re.search(r"[aeiou]", tok)
        for tok in _tokens(text_lower)
    ):
        speakability = 0
        reasoning["speakability"] = (
            "Contains a URL or an unpronounceable token."
        )
    elif words > HOOK_TARGET_WORDS:
        speakability = 1
        reasoning["speakability"] = (
            f"{words} words — speakable, but over the 12-word target "
            "for a ~3s delivery."
        )
    else:
        speakability = 2
        reasoning["speakability"] = (
            f"{words} words — speakable in ~3s at the measured TTS rate."
        )

    # ── BodyTruth fit ───────────────────────────────────────────────
    has_diagnosis = any(p in text_lower for p in _DIAGNOSIS_PATTERNS)
    has_disease_claim = bool(
        set(_tokens(text_lower)) & _DISEASE_WORDS
    ) and any(
        verb in text_lower
        for verb in ("cure", "cures", "reverse", "reverses", "prevent",
                     "prevents", "fix", "fixes", "heal", "heals")
    )
    if has_diagnosis or has_disease_claim:
        fit = 0
        reasoning["bodytruth_fit"] = (
            "Diagnosis, medical directive, or unsourceable medical "
            "claim — not safe for BodyTruth."
        )
    elif not _has_body_noun(text_lower) and not _has_number(text_lower):
        fit = 0
        reasoning["bodytruth_fit"] = (
            "Not a body fact — no test, body part, or number to "
            "source."
        )
    elif any(p in text_lower for p in _ADVICE_PATTERNS):
        fit = 1
        reasoning["bodytruth_fit"] = (
            "A body fact, but borderline advice ('try this') that is "
            "hard to source."
        )
    elif _has_named_test(text_lower) or _has_number(text_lower) or (
        "test" in _tokens(text_lower) and _has_body_noun(text_lower)
    ):
        fit = 2
        reasoning["bodytruth_fit"] = (
            "A testable body fact with a sourceable claim."
        )
    else:
        fit = 1
        reasoning["bodytruth_fit"] = (
            "A body fact, but with no named test or number it is "
            "hard to source."
        )

    total = clarity + gap + specificity + speakability + fit
    return HookScore(
        clarity=clarity,
        curiosity_gap=gap,
        specificity=specificity,
        speakability=speakability,
        bodytruth_fit=fit,
        total=total,
        reasoning=reasoning,
    )


def score_hooks(hooks: list[dict]) -> list[dict]:
    """Attach the rubric score to each hook dict (in place, returned)."""
    for hook in hooks:
        hook["scores"] = score_hook(hook.get("text") or "").as_dict()
    return hooks


# ── Dry-run templates (no Claude call — genuinely free) ─────────────────────

def _topic_test_name(topic: str) -> str:
    """'grip strength' → 'grip strength test'; 'chair-stand test' →
    'chair-stand test' (no doubled 'test test')."""
    topic = (topic or "").strip()
    return topic if topic.lower().endswith("test") else f"{topic} test"


_DRY_RUN_TEMPLATES: tuple[tuple[str, str, str], ...] = (
    (
        "curiosity_gap",
        "What does the {test} reveal about your body?",
        "Opens a specific question the video promises to answer.",
    ),
    (
        "bold_claim",
        "Your {test} result says more than your age does.",
        "A bold, testable claim about the viewer's own body.",
    ),
    (
        "number_stat",
        "How many {test} reps can you do in 30 seconds?",
        "A number plus a challenge — the viewer counts along.",
    ),
    (
        "test_dare",
        "Can you pass the {test}?",
        "A direct dare — the viewer has to watch to find out.",
    ),
    (
        "myth_vs_fact",
        "The {test} is not just for athletes — can you pass it?",
        "Busts a myth, then dares the viewer to prove it.",
    ),
)


def generate_dry_run_hooks(topic: str) -> list[dict]:
    """5 deterministic template hooks filled from the topic, scored by
    the same rubric as the live path. No provider call is made."""
    test_name = _topic_test_name(topic)
    hooks = [
        {
            "type": hook_type,
            "text": template.format(test=test_name),
            "why_it_works": why,
        }
        for hook_type, template, why in _DRY_RUN_TEMPLATES
    ]
    return score_hooks(hooks)


# ── Claude generation (one Haiku call per topic) ────────────────────────────

def build_hook_prompt(topic: str) -> str:
    """The generation prompt: 5 BodyTruth archetypes, JSON only."""
    return f"""You are a YouTube Shorts hook writer for BodyTruth — a channel about real human-body tests and science. Write 5 scroll-stopping opening hooks for a Short about this topic:

TOPIC: {topic}

HOOK TYPES — generate in this exact order, one of each:
1. curiosity_gap — opens a specific question the video promises to answer ("Can you pass…?", "Why does…?")
2. bold_claim — a bold, testable claim about the viewer's own body
3. number_stat — a concrete number or stat (only use a number if it is a well-known fact about this topic; never invent a study or a percentage)
4. test_dare — a direct dare in the form "Can you pass…?"
5. myth_vs_fact — busts a common myth about this topic, then dares the viewer

RULES:
- Each hook targets 12 words or fewer — speakable in ~3 seconds. NEVER more than 20 words.
- Plain words, one idea per hook. No bracketed labels like [HOOK]. No hashtags, no emojis.
- Every hook must be a testable body fact: a named test, a body part, or a concrete number. No diagnosis, no medical advice ("you should…"), no "you have…" claims, no invented statistics.
- Make each hook distinctly different from the others.

Return ONLY valid JSON (no markdown fences, no explanation):
{{
  "hooks": [
    {{"type": "curiosity_gap", "text": "...", "why_it_works": "one sentence"}},
    {{"type": "bold_claim", "text": "...", "why_it_works": "one sentence"}},
    {{"type": "number_stat", "text": "...", "why_it_works": "one sentence"}},
    {{"type": "test_dare", "text": "...", "why_it_works": "one sentence"}},
    {{"type": "myth_vs_fact", "text": "...", "why_it_works": "one sentence"}}
  ]
}}"""


def parse_hook_response(text: str) -> list[dict]:
    """Parse the model's JSON into 5 validated hook dicts.

    Raises :class:`HookParseError` on anything unusable — malformed
    JSON, the wrong shape, fewer/more than 5 hooks, or a hook with no
    text. The caller turns this into HTTP 400; a parse failure is
    never a silent ``None`` (the ``hook_generator.py`` failure mode).
    """
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw)
        raw = re.sub(r"\n?```$", "", raw).strip()
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HookParseError(
            f"Hook generation returned invalid JSON: {exc}"
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("hooks"), list):
        raise HookParseError(
            "Hook generation returned JSON without a 'hooks' list."
        )
    raw_hooks = data["hooks"]
    if len(raw_hooks) != 5:
        raise HookParseError(
            f"Hook generation returned {len(raw_hooks)} hooks, expected 5."
        )
    hooks: list[dict] = []
    for idx, item in enumerate(raw_hooks):
        if not isinstance(item, dict):
            raise HookParseError(f"Hook {idx + 1} is not an object.")
        hook_text = str(item.get("text") or "").strip()
        if not hook_text:
            raise HookParseError(f"Hook {idx + 1} has no text.")
        raw_type = str(item.get("type") or "").strip().lower()
        hook_type = _HOOK_TYPE_BY_LABEL.get(raw_type, raw_type)
        if hook_type not in _HOOK_TYPE_KEYS:
            # Unknown type label from the model — fall back to the
            # positional archetype rather than failing the whole set.
            hook_type = HOOK_TYPES[idx][0]
        hooks.append(
            {
                "type": hook_type,
                "text": hook_text,
                "why_it_works": str(
                    item.get("why_it_works") or ""
                ).strip(),
            }
        )
    return hooks


def anthropic_cost_usd(input_tokens: int, output_tokens: int) -> float:
    """USD for a Haiku call at the published $1 / $5 per-million-token
    rates (standard API, no cache)."""
    return round(
        (float(input_tokens or 0)
         * HAIKU_USD_PER_MILLION_INPUT_TOKENS / 1_000_000)
        + (float(output_tokens or 0)
           * HAIKU_USD_PER_MILLION_OUTPUT_TOKENS / 1_000_000),
        6,
    )


def planned_cost_usd(prompt: str) -> tuple[int, float]:
    """Planned cost BEFORE the call: input tokens estimated at ~4
    chars/token (documented estimate, not a meter reading) plus the
    full ``max_tokens`` output budget as the worst case. Returns
    (planned_tokens, planned_usd)."""
    input_tokens = max(1, len(prompt) // 4)
    planned_tokens = input_tokens + HOOK_MAX_TOKENS
    return planned_tokens, anthropic_cost_usd(input_tokens, HOOK_MAX_TOKENS)


async def generate_hooks_with_claude(
    topic: str, client=None
) -> tuple[list[dict], dict]:
    """One Haiku call for a topic. Returns (scored hooks, usage).

    ``usage`` is ``{"input_tokens": int, "output_tokens": int}`` from
    the response, for the cost ledger. ``client`` is injectable for
    tests (an object with ``messages.create``); when omitted, an
    ``AsyncAnthropic`` client is built from ``ANTHROPIC_API_KEY``.

    Raises :class:`HookParseError` on malformed model JSON and
    :class:`HookGenerationError` when the provider call itself fails.
    """
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if client is None and not api_key:
        raise HookGenerationError(
            "ANTHROPIC_API_KEY is not configured — hook generation "
            "needs a Claude key (or use dry-run)."
        )
    prompt = build_hook_prompt(topic)
    if client is None:
        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(api_key=api_key)
    try:
        response = await client.messages.create(
            model=HOOK_MODEL,
            max_tokens=HOOK_MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:
        raise HookGenerationError(
            f"Claude hook generation failed: {exc}"
        ) from exc
    try:
        text = response.content[0].text.strip()
    except (AttributeError, IndexError, KeyError) as exc:
        raise HookParseError(
            "Claude hook generation returned an empty response."
        ) from exc
    hooks = parse_hook_response(text)
    usage = getattr(response, "usage", None)
    usage_dict = {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
    }
    return score_hooks(hooks), usage_dict
