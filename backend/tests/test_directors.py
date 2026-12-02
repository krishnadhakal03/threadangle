"""Gate 3 — Story Analyzer / Visual Director / Evidence Director tests
(ThreadAngle 2.0 Phase 2).

Unit coverage:
  * claim extraction — fixture script with 2 stats + 1 opinion →
    3 claims, 2 needs-source (1 sourced from a supplied source);
    test-result classification; procedural sentences produce no claim;
  * unverifiable flag — a claim with no source is flagged and never
    auto-cut (still present, with its flag);
  * no fabrication — a claim with no source never gains a source
    string, in the story object or the evidence output;
  * story-parse grounding — a model claim invented out of thin air is
    dropped and counted; malformed model output fails visibly;
  * visual-score reuse — the hook scene scores 10 via the existing
    heuristic; every scene has a treatment + score + allocation
    reason; continuity notes present on the plan.

API coverage (routes/creative.py — story / visual / evidence / plan):
  * dry-run chain spends $0 by test assertion (generation fns patched
    to raise; no CostLedger row, no Generation anchor);
  * mocked-Claude live chain ledgers 3 rows (hooks / script / story);
  * parse failure at any chain step → 400 with nothing written;
  * per-step endpoints (story dry-run + mocked live + parse failure;
    visual + evidence are pure).

No test here calls a paid provider: the Claude calls are mocked at
routes.creative.* (or patched to raise for dry-run). The shared
test-process rate limiter is respected — no test calls /hooks; the
/plan and /story budgets (30/hour each) are used a handful of times.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from database import Base, get_db  # noqa: E402
from models import CostLedger, Generation, User  # noqa: E402
from utils.evidence_director import (  # noqa: E402
    all_sourced_or_flagged,
    direct_evidence,
)
from utils.hook_engine import generate_dry_run_hooks  # noqa: E402
from utils.script_planner import ScriptParseError  # noqa: E402
from utils.story_analyzer import (  # noqa: E402
    StoryParseError,
    extract_claims,
    generate_dry_run_story,
    parse_story_response,
)
from utils.visual_director import build_shot_plan  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
OTHER_EMAIL = "someone.else@example.com"
TOPIC = "chair-stand test"
HOOK = "Can you pass the chair-stand test?"
SOURCE = "Wu et al., JAMA Network Open 2026"
USAGE = {"input_tokens": 400, "output_tokens": 250}


def _fixture_beats() -> list[dict]:
    """2 stats + 1 opinion, plus procedural sentences that must NOT
    become claims. One stat cites the supplied source; the other stat
    and the opinion have no source."""
    return [
        {"role": "hook", "text": HOOK},
        {
            "role": "tension",
            "text": (
                "A 2026 study in JAMA Network Open of 13,423 adults "
                "found the top fifth had 45% lower mortality. "
                "You need a chair and thirty seconds."
            ),
        },
        {
            "role": "tension",
            "text": "Stand up, sit down, and keep going. Count every rep.",
        },
        {
            "role": "payoff",
            "text": (
                "One in five adults over 65 cannot stand up from a "
                "chair without help."
            ),
        },
        {
            "role": "loop",
            "text": (
                "This is the most honest test of your legs. "
                "Try it now and comment below."
            ),
        },
    ]


def _fixture_story() -> dict:
    beats = _fixture_beats()
    return generate_dry_run_story(TOPIC, HOOK, beats, [SOURCE])


# ── Claim extraction ────────────────────────────────────────────────────────

def test_extract_two_stats_plus_opinion():
    """Fixture script: 2 stats + 1 opinion → 3 claims, 2 needs-source
    (the JAMA stat is sourced from the supplied source)."""
    claims = extract_claims(_fixture_beats(), [SOURCE])
    assert len(claims) == 3
    assert [c["type"] for c in claims] == ["stat", "stat", "opinion"]
    assert claims[0]["status"] == "sourced"
    assert claims[0]["source"] == SOURCE
    assert claims[1]["status"] == "needs-source"
    assert claims[1]["source"] is None
    assert claims[2]["status"] == "needs-source"
    assert claims[2]["source"] is None
    assert [c["status"] for c in claims].count("needs-source") == 2
    # The claim keeps its place in the script.
    assert claims[0]["beat_role"] == "tension"
    assert claims[2]["beat_role"] == "loop"


def test_extract_test_result_classification():
    beats = [
        {"role": "payoff", "text": "Twelve reps puts you in the top fifth of adults your age."},
        {"role": "loop", "text": "Try it now and comment below."},
    ]
    claims = extract_claims(beats, [])
    assert len(claims) == 1
    assert claims[0]["type"] == "test-result"
    assert claims[0]["status"] == "needs-source"


def test_extract_procedural_sentences_are_not_claims():
    """Directions and dares assert nothing checkable — they produce
    no claim, so the extractor cannot inflate the claim list."""
    beats = [
        {"role": "hook", "text": HOOK},
        {"role": "tension", "text": "You need a chair and thirty seconds."},
        {"role": "tension", "text": "Stand up, sit down, and keep going."},
        {"role": "loop", "text": "Try it now and comment below."},
    ]
    assert extract_claims(beats, []) == []


def test_extract_no_sources_means_all_needs_source():
    claims = extract_claims(_fixture_beats(), [])
    assert len(claims) == 3
    assert all(c["status"] == "needs-source" for c in claims)
    assert all(c["source"] is None for c in claims)


def test_extract_source_match_is_distinctive_token_only():
    """A source matches on a distinctive token (journal name), not
    on a generic word — "study" alone must not source a claim."""
    beats = [
        {"role": "tension", "text": "A study found 45% lower mortality."},
    ]
    claims = extract_claims(beats, ["Some Study Group 2026"])
    assert len(claims) == 1
    # "study" is generic; the year token 2026 does not appear in the
    # sentence, so nothing matches and the claim stays unsourced.
    assert claims[0]["source"] is None
    assert claims[0]["status"] == "needs-source"


# ── Story parsing: grounding + visible failure ─────────────────────────────

def test_parse_story_drops_invented_model_claims():
    """A claim the model invents (not in the script) is dropped and
    counted; the story's claims are the deterministic extraction."""
    model_json = json.dumps(
        {
            "audience": "Adults who want a quick strength check.",
            "core_claim": HOOK,
            "tone": "direct, encouraging, test-first",
            "claims": [
                {"text": "A 2026 study found 45% lower mortality.", "type": "stat"},
                {
                    "text": "Chair stands cure back pain in 9 out of 10 people.",
                    "type": "stat",
                },
            ],
        }
    )
    story = parse_story_response(model_json, _fixture_beats(), [SOURCE])
    assert story["claims_dropped_ungrounded"] == 1
    assert len(story["claims"]) == 3
    assert all("cure back pain" not in c["text"] for c in story["claims"])
    assert story["audience"].startswith("Adults")
    assert story["core_claim"] == HOOK
    assert story["duration_estimate"] > 0


def test_parse_story_invalid_json_fails_visibly():
    with pytest.raises(StoryParseError, match="invalid JSON"):
        parse_story_response("not json at all", _fixture_beats(), [])


def test_parse_story_missing_fields_fail_visibly():
    for missing in ("audience", "core_claim", "tone"):
        data = {
            "audience": "Adults.",
            "core_claim": HOOK,
            "tone": "direct",
        }
        del data[missing]
        with pytest.raises(StoryParseError, match=missing):
            parse_story_response(json.dumps(data), _fixture_beats(), [])


def test_dry_run_story_is_deterministic_and_complete():
    story = generate_dry_run_story(TOPIC, HOOK, _fixture_beats(), [SOURCE])
    assert story["audience"]
    assert story["core_claim"] == HOOK
    assert len(story["claims"]) == 3
    assert story["tone"] == "direct, encouraging, test-first"
    assert story["duration_estimate"] > 0
    assert story["claims_dropped_ungrounded"] == 0


# ── Evidence Director ───────────────────────────────────────────────────────

def test_unverifiable_flag_never_auto_cuts():
    """A claim with no source is flagged AND still present — the
    engine never cuts silently. The user decides its fate."""
    claims = extract_claims(_fixture_beats(), [])
    evidence = direct_evidence(claims, [])
    assert len(evidence) == len(claims) == 3
    # The unsourced opinion is the cut candidate; the unsourced stat
    # is needs-source. Both stay in the output, flagged.
    by_text = {e["claim_text"]: e for e in evidence}
    opinion = by_text["This is the most honest test of your legs."]
    assert opinion["verdict"] == "unverifiable-cut-candidate"
    assert opinion["flagged"] is True
    assert opinion["user_options"] == [
        "supply a source",
        "soften the wording",
        "cut the claim",
    ]
    stat = by_text[
        "One in five adults over 65 cannot stand up from a chair without help."
    ]
    assert stat["verdict"] == "needs-source"
    assert stat["flagged"] is True
    assert stat["evidence_required"].startswith("Supply a source")


def test_evidence_sourced_claim_requires_on_screen_source():
    claims = extract_claims(_fixture_beats(), [SOURCE])
    evidence = direct_evidence(claims, [SOURCE])
    sourced = evidence[0]
    assert sourced["verdict"] == "sourced"
    assert sourced["flagged"] is False
    assert sourced["on_screen_source"] is True
    assert SOURCE in sourced["evidence_required"]


def test_no_fabrication_claim_without_source_gains_none():
    """A claim with no source never gains a source string — in the
    story object or in the evidence output. A source string that was
    not supplied is a defect, not a feature."""
    claims = extract_claims(_fixture_beats(), [])
    story = generate_dry_run_story(TOPIC, HOOK, _fixture_beats(), [])
    assert all(c["source"] is None for c in story["claims"])
    evidence = direct_evidence(claims, [])
    assert all(e["source"] is None for e in evidence)
    blob = json.dumps({"story": story, "evidence": evidence})
    # "JAMA" legitimately appears in the script's own sentence; what
    # must never appear is the SUPPLIED source string itself.
    assert "Wu et al" not in blob


def test_all_sourced_or_flagged():
    claims = extract_claims(_fixture_beats(), [SOURCE])
    evidence = direct_evidence(claims, [SOURCE])
    assert all_sourced_or_flagged(evidence) is True
    assert all_sourced_or_flagged([{"verdict": "sourced", "flagged": False}]) is True
    assert (
        all_sourced_or_flagged([{"verdict": "needs-source", "flagged": False}])
        is False
    )


# ── Visual Director ─────────────────────────────────────────────────────────

def test_visual_score_reuse_hook_scene_scores_10():
    """The hook scene scores 10 via the EXISTING heuristic — the
    value is asserted, the heuristic is not reimplemented."""
    from utils.visual_scoring import score_scene_heuristic

    assert score_scene_heuristic(HOOK, "hook", 0).score == 10
    story = _fixture_story()
    plan = build_shot_plan(story, _fixture_beats(), 30, TOPIC)
    hero = plan["scenes"][0]
    assert hero["visual_score"] == 10
    assert hero["hero"] is True
    assert hero["part"] == "hook"
    assert plan["hero_scene_idx"] == 0
    assert all(s["hero"] is False for s in plan["scenes"][1:])


def test_every_scene_has_treatment_and_score():
    story = _fixture_story()
    plan = build_shot_plan(story, _fixture_beats(), 30, TOPIC)
    assert len(plan["scenes"]) >= 3
    for scene in plan["scenes"]:
        assert scene["visual_description"], scene
        assert scene["keywords"], scene
        assert scene["energy"], scene
        assert 1 <= scene["visual_score"] <= 10, scene
        assert scene["allocation_reason"], scene
        assert scene["start"] < scene["end"], scene


def test_continuity_notes_present_on_plan():
    story = _fixture_story()
    plan = build_shot_plan(story, _fixture_beats(), 30, TOPIC)
    notes = plan["continuity_notes"]
    assert notes["subject"] == TOPIC
    assert notes["palette"]
    assert notes["style"]
    assert len(notes["notes"]) >= 3
    blob = " ".join(notes["notes"]).lower()
    assert "same subject" in blob
    assert "same palette" in blob or "same framing" in blob


# ── API tests (scratch DB, same pattern as test_creative_script_api.py) ────

@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate3_directors.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            owner = User(email=OWNER_EMAIL, password_hash="hash", plan="pro")
            other = User(email=OTHER_EMAIL, password_hash="hash", plan="free")
            session.add(owner)
            session.add(other)
            await session.commit()
            await session.refresh(owner)
            await session.refresh(other)
            return owner.id, other.id

    owner_id, other_id = asyncio.run(_setup())

    async def override_get_db():
        async with session_factory() as session:
            yield session

    yield override_get_db, session_factory, owner_id, other_id
    asyncio.run(engine.dispose())


def _make_app(override_get_db, user_id, email=OWNER_EMAIL):
    from auth import get_current_user
    from routes.creative import limiter as creative_limiter
    from routes.creative import router as creative_router

    app = FastAPI()
    app.state.limiter = creative_limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(creative_router)

    async def override_user():
        return SimpleNamespace(id=user_id, email=email)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_get_db
    return app


def _make_unauthenticated_app(override_get_db):
    from routes.creative import limiter as creative_limiter
    from routes.creative import router as creative_router

    app = FastAPI()
    app.state.limiter = creative_limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(creative_router)
    app.dependency_overrides[get_db] = override_get_db
    return app


def _count(session_factory, model):
    async def _run():
        async with session_factory() as session:
            rows = (await session.execute(select(model))).scalars().all()
            return rows

    return asyncio.run(_run())


def _raising_claude_patches():
    """Patches that fail loudly if ANY Claude call is attempted."""
    return (
        patch(
            "routes.creative.generate_hooks_with_claude",
            new=AsyncMock(side_effect=AssertionError("Claude called: hooks")),
        ),
        patch(
            "routes.creative.generate_script_with_claude",
            new=AsyncMock(side_effect=AssertionError("Claude called: script")),
        ),
        patch(
            "routes.creative.analyze_story_with_claude",
            new=AsyncMock(side_effect=AssertionError("Claude called: story")),
        ),
        patch(
            "anthropic.AsyncAnthropic",
            side_effect=AssertionError("Anthropic client built"),
        ),
    )


# ── /plan: dry-run chain ────────────────────────────────────────────────────

def test_dry_run_plan_zero_provider_calls(scratch_db, monkeypatch):
    """Dry-run chain spends $0: all three generation fns patched to
    raise, the Anthropic client patched the same way, and the DB must
    show no ledger row and no Generation anchor."""
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)

    patches = _raising_claude_patches()
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        client = stack.enter_context(
            TestClient(app, raise_server_exceptions=False)
        )
        resp = client.post(
            "/api/creative/plan",
            json={
                "topic": TOPIC,
                "target_seconds": 30,
                "sources": [SOURCE],
                "dry_run": False,  # env brake must win
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is True
        assert body["generation_id"] is None
        assert body["topic"] == TOPIC
        # Hooks: 5 dry-run hooks, auto-pick is the highest total
        # (four tie at 10; the earliest wins deterministically).
        assert len(body["hooks"]) == 5
        assert body["picked_hook_idx"] == 0
        assert body["hook_text"] == body["hooks"][0]["text"]
        # Script: 5 beats, hook beat verbatim.
        assert len(body["script"]["beats"]) == 5
        assert body["script"]["beats"][0]["text"] == body["hook_text"]
        # Story: audience + core claim + tone + duration.
        assert body["story"]["audience"]
        assert body["story"]["core_claim"]
        assert body["story"]["duration_estimate"] > 0
        # Visuals: hook scene is the hero and scores 10.
        scenes = body["shot_plan"]["scenes"]
        assert scenes[0]["hero"] is True
        assert scenes[0]["visual_score"] == 10
        assert body["shot_plan"]["continuity_notes"]["subject"] == TOPIC
        # Evidence: one entry per claim, every claim sourced or flagged.
        assert len(body["evidence"]) == len(body["story"]["claims"])
        assert all_sourced_or_flagged(body["evidence"])
        # Shot Plan draft shape Gate 4 will store.
        assert body["shot_plan_draft"]["story_json"] == body["story"]
        assert body["shot_plan_draft"]["evidence_json"] == body["evidence"]

    assert _count(session_factory, CostLedger) == []
    assert _count(session_factory, Generation) == []


def test_live_plan_mocked_claude_ledgers_three_calls(scratch_db, monkeypatch):
    """Mocked-Claude live chain: 3 Haiku calls, 3 ledger rows
    (hooks / script / story) against one Generation anchor."""
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)
    fixture_beats = _fixture_beats()
    fixture_story = generate_dry_run_story(
        TOPIC, HOOK, fixture_beats, [SOURCE]
    )

    with (
        patch(
            "routes.creative.generate_hooks_with_claude",
            new=AsyncMock(
                return_value=(generate_dry_run_hooks(TOPIC), USAGE)
            ),
        ),
        patch(
            "routes.creative.generate_script_with_claude",
            new=AsyncMock(return_value=(fixture_beats, USAGE)),
        ),
        patch(
            "routes.creative.analyze_story_with_claude",
            new=AsyncMock(return_value=(fixture_story, USAGE)),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/plan",
            json={
                "topic": TOPIC,
                "target_seconds": 30,
                "sources": [SOURCE],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is False
        assert body["generation_id"] is not None
        assert len(body["hooks"]) == 5
        assert body["hook_text"] == body["hooks"][body["picked_hook_idx"]]["text"]
        assert len(body["story"]["claims"]) == 3
        assert body["shot_plan"]["scenes"][0]["visual_score"] == 10
        assert len(body["evidence"]) == 3

    generations = _count(session_factory, Generation)
    assert len(generations) == 1
    ledger = _count(session_factory, CostLedger)
    assert len(ledger) == 3
    assert {row.provider for row in ledger} == {"anthropic"}
    assert {row.resource for row in ledger} == {
        "chain: hooks",
        "chain: script",
        "chain: story analysis",
    }
    assert all(row.generation_id == generations[0].id for row in ledger)


def test_live_plan_parse_failure_writes_nothing(scratch_db, monkeypatch):
    """A parse failure at the script step → 400 with NOTHING written:
    no Generation anchor, no ledger row — even though the hooks call
    already succeeded."""
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "routes.creative.generate_hooks_with_claude",
            new=AsyncMock(
                return_value=(generate_dry_run_hooks(TOPIC), USAGE)
            ),
        ),
        patch(
            "routes.creative.generate_script_with_claude",
            new=AsyncMock(
                side_effect=ScriptParseError("boom: bad beats JSON")
            ),
        ),
        patch(
            "routes.creative.analyze_story_with_claude",
            new=AsyncMock(
                side_effect=AssertionError("story must not run after failure")
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/plan",
            json={"topic": TOPIC, "target_seconds": 30},
        )
        assert resp.status_code == 400, resp.text
        assert "bad beats" in resp.json()["detail"]

    assert _count(session_factory, CostLedger) == []
    assert _count(session_factory, Generation) == []


def test_plan_validation(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post("/api/creative/plan", json={"topic": ""})
        assert resp.status_code == 400
        resp = client.post(
            "/api/creative/plan",
            json={"topic": TOPIC, "target_seconds": 3},
        )
        assert resp.status_code == 400
        resp = client.post(
            "/api/creative/plan",
            json={"topic": TOPIC, "sources": "not a list"},
        )
        assert resp.status_code == 400


# ── /story: per-step endpoint ───────────────────────────────────────────────

def test_story_dry_run_zero_provider_calls(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)
    with (
        patch(
            "routes.creative.analyze_story_with_claude",
            new=AsyncMock(
                side_effect=AssertionError("Claude called in dry-run")
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/story",
            json={
                "topic": TOPIC,
                "hook_text": HOOK,
                "beats": _fixture_beats(),
                "sources": [SOURCE],
                "dry_run": False,  # env brake must win
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is True
        assert body["generation_id"] is None
        assert len(body["claims"]) == 3
        assert body["claims"][0]["status"] == "sourced"
    assert _count(session_factory, CostLedger) == []
    assert _count(session_factory, Generation) == []


def test_story_live_mocked_and_parse_failure(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)
    fixture_story = generate_dry_run_story(
        TOPIC, HOOK, _fixture_beats(), [SOURCE]
    )
    payload = {
        "topic": TOPIC,
        "hook_text": HOOK,
        "beats": _fixture_beats(),
        "sources": [SOURCE],
    }
    with (
        patch(
            "routes.creative.analyze_story_with_claude",
            new=AsyncMock(return_value=(fixture_story, USAGE)),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/story", json=payload)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is False
        assert body["generation_id"] is not None
        assert len(body["claims"]) == 3
    assert len(_count(session_factory, CostLedger)) == 1
    assert _count(session_factory, CostLedger)[0].resource == "story analyzer"

    # Parse failure → 400, nothing further written.
    with (
        patch(
            "routes.creative.analyze_story_with_claude",
            new=AsyncMock(
                side_effect=__import__(
                    "utils.story_analyzer", fromlist=["StoryParseError"]
                ).StoryParseError("bad story JSON")
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/story", json=payload)
        assert resp.status_code == 400, resp.text
    assert len(_count(session_factory, Generation)) == 1


# ── /visual + /evidence: pure per-step endpoints ────────────────────────────

def test_visual_endpoint_is_pure(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)
    with ExitStack() as stack:
        for p in _raising_claude_patches():
            stack.enter_context(p)
        client = stack.enter_context(
            TestClient(app, raise_server_exceptions=False)
        )
        resp = client.post(
            "/api/creative/visual",
            json={
                "topic": TOPIC,
                "story": _fixture_story(),
                "beats": _fixture_beats(),
                "total_seconds": 30,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["scenes"][0]["visual_score"] == 10
        assert body["scenes"][0]["hero"] is True
        assert body["continuity_notes"]["subject"] == TOPIC
        assert all(s["allocation_reason"] for s in body["scenes"])
    assert _count(session_factory, CostLedger) == []
    assert _count(session_factory, Generation) == []


def test_evidence_endpoint_never_fabricates(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)
    claims = extract_claims(_fixture_beats(), [])
    with ExitStack() as stack:
        for p in _raising_claude_patches():
            stack.enter_context(p)
        client = stack.enter_context(
            TestClient(app, raise_server_exceptions=False)
        )
        resp = client.post(
            "/api/creative/evidence",
            json={"claims": claims, "sources": []},
        )
        assert resp.status_code == 200, resp.text
        evidence = resp.json()["evidence"]
        assert len(evidence) == 3
        assert all(e["source"] is None for e in evidence)
        # The supplied source string must never appear anywhere in
        # the response ("JAMA" in the claim text itself is the
        # script's own words, not a fabricated citation).
        assert "Wu et al" not in resp.text
        assert all(e["flagged"] for e in evidence)
        resp = client.post(
            "/api/creative/evidence", json={"claims": "not a list"}
        )
        assert resp.status_code == 400


def test_directors_require_auth(scratch_db):
    override_get_db, _, _, _ = scratch_db
    app = _make_unauthenticated_app(override_get_db)
    with TestClient(app, raise_server_exceptions=False) as client:
        for path, payload in (
            ("/api/creative/story", {"topic": TOPIC}),
            ("/api/creative/visual", {"topic": TOPIC}),
            ("/api/creative/evidence", {"claims": []}),
            ("/api/creative/plan", {"topic": TOPIC}),
        ):
            resp = client.post(path, json=payload)
            assert resp.status_code == 401, (path, resp.status_code, resp.text)
