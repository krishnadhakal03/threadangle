"""Gate 1 — hook engine tests (ThreadAngle 2.0 Phase 2).

Covers backend/utils/hook_engine.py:
  * the Appendix B rubric as a pure function — the three worked
    examples are fixed test cases with exact per-dimension breakdowns
    (not just totals), plus the plan's edge cases;
  * dry-run template generation (5 hooks, scored, dry-run marked —
    no provider call);
  * model-response parsing (valid fixture → 5 hooks; malformed JSON
    → HookParseError, never a silent None);
  * the mocked-Claude generation path (fixture response → scored
    hooks + usage for the ledger) and the Haiku cost math.

No test here calls a paid provider: the Claude client is always a
fake injected into generate_hooks_with_claude(). The API-level tests
(mocked Claude, pick persistence, parse-failure 400, dry-run zero
spend) live in test_creative_hooks_api.py.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils.hook_engine import (  # noqa: E402
    HOOK_MAX_TOKENS,
    HOOK_TYPES,
    HookParseError,
    anthropic_cost_usd,
    count_words,
    generate_dry_run_hooks,
    generate_hooks_with_claude,
    parse_hook_response,
    planned_cost_usd,
    score_hook,
)

# ── Appendix B worked examples (fixed — exact per-dimension breakdowns) ─────

CHAIR_STAND = "Can you pass the chair-stand test?"
SHOCK = "This will shock you."
GRIP = (
    "Your grip strength predicts how long you will live — "
    "here's the test doctors use."
)


def test_worked_example_chair_stand_is_10_of_10():
    score = score_hook(CHAIR_STAND)
    assert score.as_dict() == {
        "clarity": 2,
        "curiosity_gap": 2,
        "specificity": 2,
        "speakability": 2,
        "bodytruth_fit": 2,
        "total": 10,
        "reasoning": {
            "clarity": "One idea, plain words, readable in one breath.",
            "curiosity_gap": (
                "Opens a specific question the video promises to answer."
            ),
            "specificity": (
                "Concrete number, named test, or named body part."
            ),
            "speakability": (
                "6 words — speakable in ~3s at the measured TTS rate."
            ),
            "bodytruth_fit": (
                "A testable body fact with a sourceable claim."
            ),
        },
    }


def test_worked_example_shock_is_4_of_10():
    score = score_hook(SHOCK)
    assert score.as_dict() == {
        "clarity": 1,
        "curiosity_gap": 1,
        "specificity": 0,
        "speakability": 2,
        "bodytruth_fit": 0,
        "total": 4,
        "reasoning": {
            "clarity": (
                "Understandable, but relies on 'this' / 'that' with no "
                "concrete subject — a first-time viewer does not know "
                "what the video is about."
            ),
            "curiosity_gap": (
                "A mild tease, but no clear question the video answers."
            ),
            "specificity": (
                "Vague superlative with no concrete number, test, or "
                "body part."
            ),
            "speakability": (
                "4 words — speakable in ~3s at the measured TTS rate."
            ),
            "bodytruth_fit": (
                "Not a body fact — no test, body part, or number to "
                "source."
            ),
        },
    }


def test_worked_example_grip_is_8_of_10():
    # Appendix B: 14 words (the standalone em-dash is NOT a word).
    assert count_words(GRIP) == 14
    score = score_hook(GRIP)
    assert score.as_dict() == {
        "clarity": 2,
        "curiosity_gap": 2,
        "specificity": 1,
        "speakability": 1,
        "bodytruth_fit": 2,
        "total": 8,
        "reasoning": {
            "clarity": "One idea, plain words, readable in one breath.",
            "curiosity_gap": (
                "Opens a specific question the video promises to answer."
            ),
            "specificity": (
                "A concrete noun, but no number and no named test."
            ),
            "speakability": (
                "14 words — speakable, but over the 12-word target "
                "for a ~3s delivery."
            ),
            "bodytruth_fit": (
                "A testable body fact with a sourceable claim."
            ),
        },
    }


# ── Edge cases from the plan ────────────────────────────────────────────────

def test_25_word_hook_fails_speakability():
    hook = (
        "Stand up from a chair ten times in thirty seconds while "
        "keeping your arms crossed over your chest and breathing "
        "steadily throughout the whole test today"
    )
    assert count_words(hook) == 26
    score = score_hook(hook)
    assert score.speakability == 0
    assert score.total <= 8


def test_vague_hook_scores_zero_on_specificity():
    assert score_hook("This will shock you.").specificity == 0
    assert score_hook("You won't believe what happens next.").specificity == 0
    assert score_hook("Amazing! Watch till the end.").specificity == 0


def test_unsourced_medical_claim_scores_zero_on_fit():
    assert score_hook("This herb cures diabetes in 7 days.").bodytruth_fit == 0
    assert score_hook(
        "This drink reverses aging — doctors don't want you to know."
    ).bodytruth_fit == 0
    assert score_hook("You have weak bones and must take this pill.").bodytruth_fit == 0


def test_bracket_label_fails_speakability_and_clarity():
    score = score_hook("[HOOK] Can you pass the chair-stand test?")
    assert score.speakability == 0
    assert score.clarity == 0


def test_two_ideas_at_once_fails_clarity():
    score = score_hook(
        "Your grip strength predicts longevity. Your walking speed "
        "reveals your brain age."
    )
    assert score.clarity == 0


def test_empty_hook_scores_zero_everywhere():
    score = score_hook("")
    assert score.total == 0
    assert score.clarity == 0
    assert score.speakability == 0
    assert score.bodytruth_fit == 0


def test_number_and_named_test_lift_specificity_to_two():
    assert score_hook("45% lower mortality in the top fifth.").specificity == 2
    assert score_hook(
        "How long can you hold a wall sit for sixty seconds?"
    ).specificity == 2


def test_flat_statement_has_no_curiosity_gap():
    assert score_hook(
        "The chair-stand test measures leg strength."
    ).curiosity_gap == 0


def test_borderline_advice_scores_one_on_fit():
    assert score_hook(
        "Try this stretch every morning for stronger legs."
    ).bodytruth_fit == 1


def test_scoring_is_deterministic():
    first = score_hook(GRIP).as_dict()
    second = score_hook(GRIP).as_dict()
    assert first == second


# ── Dry-run templates ───────────────────────────────────────────────────────

def test_dry_run_returns_five_scored_hooks_for_any_topic():
    hooks = generate_dry_run_hooks("chair-stand test")
    assert len(hooks) == 5
    assert [h["type"] for h in hooks] == [key for key, _ in HOOK_TYPES]
    for hook in hooks:
        assert hook["text"]
        assert hook["why_it_works"]
        assert 0 <= hook["scores"]["total"] <= 10
        assert set(hook["scores"]["reasoning"]) == {
            "clarity", "curiosity_gap", "specificity",
            "speakability", "bodytruth_fit",
        }


def test_dry_run_test_dare_is_the_10_of_10_worked_example():
    hooks = generate_dry_run_hooks("chair-stand test")
    dare = hooks[3]
    assert dare["type"] == "test_dare"
    assert dare["text"] == CHAIR_STAND
    assert dare["scores"]["total"] == 10


def test_dry_run_topic_without_test_gets_test_appended_once():
    hooks = generate_dry_run_hooks("grip strength")
    assert hooks[3]["text"] == "Can you pass the grip strength test?"
    assert "test test" not in " ".join(h["text"] for h in hooks)


def test_dry_run_is_deterministic():
    assert generate_dry_run_hooks("wall sit") == generate_dry_run_hooks(
        "wall sit"
    )


# ── Model-response parsing ──────────────────────────────────────────────────

VALID_MODEL_JSON = """{
  "hooks": [
    {"type": "curiosity_gap", "text": "What does the chair-stand test reveal about your body?", "why_it_works": "Opens a question."},
    {"type": "bold_claim", "text": "Your chair-stand result says more than your age does.", "why_it_works": "Bold claim."},
    {"type": "number_stat", "text": "How many chair stands can you do in 30 seconds?", "why_it_works": "Number plus challenge."},
    {"type": "test_dare", "text": "Can you pass the chair-stand test?", "why_it_works": "Direct dare."},
    {"type": "myth_vs_fact", "text": "The chair-stand test is not just for athletes — can you pass it?", "why_it_works": "Myth bust."}
  ]
}"""


def test_parse_valid_model_json_returns_five_hooks():
    hooks = parse_hook_response(VALID_MODEL_JSON)
    assert len(hooks) == 5
    assert hooks[0]["type"] == "curiosity_gap"
    assert hooks[3]["text"] == CHAIR_STAND
    assert all(h["why_it_works"] for h in hooks)


def test_parse_strips_markdown_fences():
    hooks = parse_hook_response(f"```json\n{VALID_MODEL_JSON}\n```")
    assert len(hooks) == 5


def test_parse_malformed_json_raises_never_none():
    with pytest.raises(HookParseError, match="invalid JSON"):
        parse_hook_response("this is not json {")
    with pytest.raises(HookParseError, match="invalid JSON"):
        parse_hook_response("")


def test_parse_wrong_shape_raises():
    with pytest.raises(HookParseError, match="'hooks' list"):
        parse_hook_response('{"something_else": []}')
    with pytest.raises(HookParseError, match="expected 5"):
        parse_hook_response('{"hooks": [{"type": "test_dare", "text": "x"}]}')
    with pytest.raises(HookParseError, match="no text"):
        parse_hook_response(
            '{"hooks": ['
            '{"type": "curiosity_gap", "text": "a"},'
            '{"type": "bold_claim", "text": "b"},'
            '{"type": "number_stat", "text": "c"},'
            '{"type": "test_dare", "text": ""},'
            '{"type": "myth_vs_fact", "text": "e"}]}'
        )


def test_parse_unknown_type_falls_back_to_positional_archetype():
    hooks = parse_hook_response(
        '{"hooks": ['
        '{"type": "weird", "text": "Can you pass the chair-stand test?", "why_it_works": "x"},'
        '{"type": "bold_claim", "text": "b", "why_it_works": "x"},'
        '{"type": "number_stat", "text": "c", "why_it_works": "x"},'
        '{"type": "test_dare", "text": "d", "why_it_works": "x"},'
        '{"type": "myth_vs_fact", "text": "e", "why_it_works": "x"}]}'
    )
    assert hooks[0]["type"] == "curiosity_gap"


# ── Mocked-Claude generation + cost math ────────────────────────────────────

class _FakeMessages:
    def __init__(self, text, usage):
        self._text = text
        self._usage = usage

    async def create(self, **kwargs):
        assert kwargs["model"] == "claude-haiku-4-5-20251001"
        assert kwargs["max_tokens"] == HOOK_MAX_TOKENS
        return SimpleNamespace(
            content=[SimpleNamespace(text=self._text)],
            usage=SimpleNamespace(**self._usage),
        )


class _FakeClient:
    def __init__(self, text, usage):
        self.messages = _FakeMessages(text, usage)


@pytest.mark.asyncio
async def test_mocked_claude_returns_scored_hooks_and_usage():
    client = _FakeClient(
        VALID_MODEL_JSON,
        {"input_tokens": 400, "output_tokens": 250},
    )
    hooks, usage = await generate_hooks_with_claude(
        "chair-stand test", client=client
    )
    assert len(hooks) == 5
    assert hooks[3]["scores"]["total"] == 10
    assert usage == {"input_tokens": 400, "output_tokens": 250}


@pytest.mark.asyncio
async def test_mocked_claude_malformed_json_raises_parse_error():
    client = _FakeClient("not json at all", {"input_tokens": 1, "output_tokens": 1})
    with pytest.raises(HookParseError):
        await generate_hooks_with_claude("chair-stand test", client=client)


@pytest.mark.asyncio
async def test_generation_without_key_and_without_client_raises(
    monkeypatch,
):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(Exception, match="ANTHROPIC_API_KEY"):
        await generate_hooks_with_claude("chair-stand test")


def test_haiku_cost_math_uses_published_rates():
    # $1 / $5 per million tokens: 400 in + 250 out = $0.0004 + $0.00125.
    assert anthropic_cost_usd(400, 250) == 0.00165
    assert anthropic_cost_usd(0, 0) == 0.0
    # Planned cost budgets the full max_tokens output (worst case).
    tokens, usd = planned_cost_usd("x" * 400)
    assert tokens == 100 + HOOK_MAX_TOKENS
    assert usd == anthropic_cost_usd(100, HOOK_MAX_TOKENS)
