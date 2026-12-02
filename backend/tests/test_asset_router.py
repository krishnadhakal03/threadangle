"""Gate 5 — Asset Router tests (ThreadAngle 2.0 Phase 2).

Covers backend/utils/asset_router.py + the Gate 5 wiring in
backend/routes/creative.py (POST /plan routing, POST
.../shot-plan/{id}/route):
  * stock tier — Pexels, then Pixabay; a match is matched;
  * exactly one fallback per unmatched scene — one broader stock
    query attempted once (recorded either way), then a single
    motion-plate carrying the on-screen text, asset_ref None;
  * hero tier — approval-gated, budget-guarded, never under dry-run,
    ledgered via record_costs() when a Generation anchor exists;
  * dry-run routing spends $0 and makes no provider call;
  * the motion-plate cap (2) is a plan-level warning, not silent;
  * no local tiers (SDXL/Wan are Phase 3);
  * render blocked (400) while a scene is unmatched /
    fallback-proposed, with zero TTS burned and no job created;
  * approve fallback -> render proceeds, fallback flagged in the
    output metadata + a job_events row;
  * the video_pipeline.py:3098 guard is never reached on the router
    path (a routed plan has no "missing" scene for it).

No test calls a paid provider: stock search and the Claude
generators are mocked; Runway is never called (hero selection is a
pure function of score + budget + approval — select_runway_model).
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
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
from models import (  # noqa: E402
    BatchJob,
    CostLedger,
    Generation,
    JobEvents,
    ShotPlan,
    ShotScene,
    User,
)
from utils.asset_router import route_plan, route_scene  # noqa: E402
from utils.hook_engine import generate_dry_run_hooks  # noqa: E402
from utils.script_planner import generate_dry_run_script  # noqa: E402
from utils.story_analyzer import generate_dry_run_story  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPIC = "chair-stand test"
HOOK = "Can you pass the chair-stand test?"
SOURCE = "Wu et al., JAMA Network Open 2026"
USAGE = {"input_tokens": 400, "output_tokens": 250}
STOCK_URL = "https://example.test/stock-clip.mp4"

# ── Scene dicts (the build_shot_plan shape) ──────────────────────────────────


def _scene(
    idx=0,
    part="body",
    keywords=None,
    visual="person standing up from a chair",
    narration="Stand up and sit down five times.",
    on_screen="5 TIMES",
    score=None,
    start=0.0,
    end=3.0,
):
    return {
        "idx": idx,
        "part": part,
        "source_text": narration,
        "subtitle": on_screen,
        "visual_description": visual,
        "keywords": keywords or ["chair", "stand"],
        "energy": "curiosity",
        "visual_score": score,
        "start": start,
        "end": end,
    }


def _run(coro):
    return asyncio.run(coro)


# ── Unit: stock tier ─────────────────────────────────────────────────────────


def test_stock_match_pexels_sets_matched(monkeypatch):
    """Pexels hit -> matched, asset_ref is the clip URL, $0."""
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(side_effect=AssertionError("pixabay must not run")),
        ),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "stock"
    assert result["asset_ref"] == STOCK_URL
    assert result["asset_status"] == "matched"
    assert result["credits_cost"] == 0.0
    assert "pexels" in result["reason"]
    assert "chair stand" in result["reason"]


def test_pixabay_used_when_pexels_misses():
    """Pexels miss -> Pixabay tried; a hit there is still matched."""
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "stock"
    assert result["asset_ref"] == STOCK_URL
    assert result["asset_status"] == "matched"
    assert "pixabay" in result["reason"]


def test_no_stock_proposes_exactly_one_motion_plate_fallback():
    """Both providers miss -> EXACTLY ONE fallback: a motion-plate
    carrying the on-screen text, asset_ref None (no silent
    substitution), reason recorded."""
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    ):
        results, warnings = _run(route_plan([_scene()], budget=0.0))
    assert len(results) == 1
    result = results[0]
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert result["asset_ref"] is None
    assert "5 TIMES" in result["reason"]  # the plate carries this text
    assert "motion-plate" in result["reason"]
    assert warnings == []  # one plate is inside the cap


def test_broader_query_attempted_once_and_recorded():
    """The broader query is attempted exactly once per provider after
    the primaries miss, and its result is recorded either way — a
    hit matches, a miss is named in the fallback reason."""
    calls: list[tuple[str, str]] = []

    async def _pexels(query):
        calls.append(("pexels", query))
        return STOCK_URL if query == "chair" else None

    async def _pixabay(query):
        calls.append(("pixabay", query))
        return None

    with (
        patch("utils.asset_router._search_pexels_video", new=_pexels),
        patch("utils.asset_router._search_pixabay_video", new=_pixabay),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    # Primary "chair stand" + the visual-description query are tried
    # on both providers, then the broader "chair" once on Pexels
    # (hit) — Pixabay never sees the broader query.
    assert calls == [
        ("pexels", "chair stand"),
        ("pixabay", "chair stand"),
        ("pexels", "person standing up from a chair"),
        ("pixabay", "person standing up from a chair"),
        ("pexels", "chair"),
    ]
    assert result["asset_status"] == "matched"
    assert result["asset_ref"] == STOCK_URL
    assert result["fallback_query"] == "chair"
    assert "broader" in result["reason"]

    calls.clear()
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_status"] == "fallback-proposed"
    assert result["fallback_query"] == "chair"
    assert "broader query 'chair' also returned no clips" in result["reason"]
    tried = [t["query"] for t in result["queries_tried"]]
    assert tried.count("chair") == 2  # once per provider, never more


# ── Unit: hero tier ──────────────────────────────────────────────────────────


def test_hero_selected_when_approved_and_budgeted():
    """Hook scene (score 10), approved, budget covers the true scene
    cost -> Runway gen4.5, credits = duration x rate, ref recorded."""
    scene = _scene(idx=0, part="hook", score=10, start=0.0, end=3.0)
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(side_effect=AssertionError("stock must not run")),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(side_effect=AssertionError("stock must not run")),
        ),
    ):
        result = _run(route_scene(scene, budget=500.0, approvals={0}))
    assert result["asset_source"] == "runway"
    assert result["asset_status"] == "matched"
    assert result["asset_ref"] == "runway:gen4.5"
    assert result["runway_model"] == "gen4.5"
    assert result["credits_cost"] == 36.0  # 3.0s x 12 cr/s
    assert "Score 10/10" in result["reason"]


def test_hero_needs_explicit_approval():
    """Same hook scene, no approval -> hero NOT selected; stock is
    used instead and the reason says approval was the blocker."""
    scene = _scene(idx=0, part="hook", score=10, start=0.0, end=3.0)
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = _run(route_scene(scene, budget=500.0, approvals=None))
    assert result["asset_source"] == "stock"
    assert result["asset_status"] == "matched"
    assert "NOT selected" in result["reason"]
    assert "explicit user approval" in result["reason"]


def test_hero_never_selected_under_dry_run():
    """Approved + budgeted, but dry-run -> hero never selected, no
    stock search is even attempted, $0 spent."""
    scene = _scene(idx=0, part="hook", score=10, start=0.0, end=3.0)
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(side_effect=AssertionError("no search in dry-run")),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(side_effect=AssertionError("no search in dry-run")),
        ),
    ):
        result = _run(
            route_scene(scene, budget=500.0, approvals={0}, dry_run=True)
        )
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert result["asset_ref"] is None
    assert "dry-run" in result["reason"]


def test_budget_guardrail_downgrades_hero_to_stock():
    """Hook scene, approved, but 5 cr cannot cover even the cheapest
    model for a 3s scene (15 cr) -> stock, recorded, not silent."""
    scene = _scene(idx=0, part="hook", score=10, start=0.0, end=3.0)
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    ):
        result = _run(route_scene(scene, budget=5.0, approvals={0}))
    assert result["asset_source"] == "stock"
    assert result["asset_status"] == "matched"
    assert "budget guardrail" in result["reason"]
    assert "downgraded to stock" in result["reason"]
    assert "15.0 cr" in result["reason"]  # the true cost it could not cover


def test_budget_guardrail_downgrades_gen45_to_turbo():
    """Budget covers gen4_turbo (15 cr) but not gen4.5 (36 cr) for a
    3s hook -> turbo is selected and the downgrade is recorded."""
    scene = _scene(idx=0, part="hook", score=10, start=0.0, end=3.0)
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(side_effect=AssertionError("stock must not run")),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(side_effect=AssertionError("stock must not run")),
        ),
    ):
        result = _run(route_scene(scene, budget=20.0, approvals={0}))
    assert result["asset_source"] == "runway"
    assert result["runway_model"] == "gen4_turbo"
    assert result["credits_cost"] == 15.0  # 3.0s x 5 cr/s
    assert "downgraded" in result["reason"]
    assert "gen4_turbo" in result["reason"]


# ── Unit: plan-level behaviour ───────────────────────────────────────────────


def test_motion_plate_cap_is_a_warning_not_silent():
    """3 unmatched scenes -> 3 fallbacks proposed (nothing dropped)
    + ONE plan-level warning naming the count and the cap of 2."""
    scenes = [
        _scene(idx=i, start=float(i * 3), end=float(i * 3 + 3))
        for i in range(3)
    ]
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    ):
        results, warnings = _run(route_plan(scenes, budget=0.0))
    assert len(results) == 3
    assert all(r["asset_status"] == "fallback-proposed" for r in results)
    assert len(warnings) == 1
    assert "3 scenes" in warnings[0]
    assert "cap of 2" in warnings[0]
    assert "not applied silently" in warnings[0]

    # Two plates is inside the cap: no warning.
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    ):
        _, warnings = _run(route_plan(scenes[:2], budget=0.0))
    assert warnings == []


def test_no_local_tiers_in_phase_2():
    """Every routing outcome is stock | motion-plate | runway —
    SDXL / Wan never appear (Phase 3)."""
    scenes = [
        _scene(idx=0, part="hook", score=10, start=0.0, end=3.0),
        _scene(idx=1, part="body", score=3, start=3.0, end=13.0),
        _scene(idx=2, part="body", score=8, start=13.0, end=18.0),
        _scene(idx=3, part="cta", score=7, start=18.0, end=27.0),
    ]
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    ):
        results, _ = _run(
            route_plan(scenes, budget=1000.0, approvals={0, 2, 3})
        )
    assert {r["asset_source"] for r in results} <= {
        "stock",
        "motion-plate",
        "runway",
    }
    assert all("sdxl" not in r["asset_source"] for r in results)
    assert all("wan" not in r["asset_source"] for r in results)


def test_shared_budget_is_spent_in_idx_order():
    """Two approved hook scenes, budget for one gen4.5 (36 cr) only:
    the first takes the hero slot, the second is downgraded to stock
    (recorded) — the plan never commits more than it has."""
    scenes = [
        _scene(idx=0, part="hook", score=10, start=0.0, end=3.0),
        _scene(idx=1, part="hook", score=10, start=3.0, end=6.0),
    ]
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    ):
        results, _ = _run(
            route_plan(scenes, budget=40.0, approvals={0, 1})
        )
    assert results[0]["asset_source"] == "runway"
    assert results[0]["credits_cost"] == 36.0
    assert results[1]["asset_source"] == "stock"
    assert "budget guardrail" in results[1]["reason"]


# ── API fixtures (the Gate 4 pattern) ────────────────────────────────────────


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate5_router.db"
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
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            return owner.id

    owner_id = asyncio.run(_setup())

    async def override_get_db():
        async with session_factory() as session:
            yield session

    yield override_get_db, session_factory, owner_id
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


def _seed_plan(session_factory, owner_id, plan_id="plan-1", status="draft",
               scenes=None, generation_id=None):
    """Insert a ShotPlan + scenes directly (no chain call). Default:
    hook matched, body unmatched, cta fallback-proposed."""
    if scenes is None:
        scenes = [
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock",
                "asset_ref": "https://example.test/clip-hero.mp4",
                "asset_status": "matched",
            },
            {
                "idx": 1, "start_s": 3.0, "end_s": 13.0, "part": "body",
                "narration_text": "Stand up and sit down five times.",
                "on_screen_text": "5 TIMES",
                "visual_description": "Same subject, attempt in progress",
                "keywords": ["chair", "stand"],
                "energy": "curiosity", "visual_score": 7,
                "asset_status": "unmatched",
            },
            {
                "idx": 2, "start_s": 13.0, "end_s": 27.0, "part": "cta",
                "narration_text": "Try it now and tell us your count.",
                "on_screen_text": "YOUR TURN",
                "visual_description": "Same subject, direct to camera",
                "keywords": ["chair", "stand"],
                "energy": "confidence", "visual_score": 8,
                "asset_source": "motion-plate",
                "asset_status": "fallback-proposed",
                "fallback_reason": "no stock clip matched 'chair stand'",
            },
        ]

    async def _run():
        async with session_factory() as session:
            plan = ShotPlan(
                id=plan_id,
                generation_id=generation_id,
                user_id=owner_id,
                topic=TOPIC,
                format="bodytruth-test",
                status=status,
                story_json=json.dumps({"core_claim": "chair stands matter"}),
                evidence_json=json.dumps([{"verdict": "needs-source"}]),
                planned_duration_s=27.0,
            )
            session.add(plan)
            await session.flush()
            for spec in scenes:
                session.add(
                    ShotScene(
                        shot_plan_id=plan_id,
                        idx=spec["idx"],
                        start_s=spec["start_s"],
                        end_s=spec["end_s"],
                        part=spec["part"],
                        narration_text=spec["narration_text"],
                        on_screen_text=spec.get("on_screen_text"),
                        visual_description=spec.get("visual_description"),
                        keywords=json.dumps(spec.get("keywords") or []),
                        energy=spec.get("energy"),
                        asset_source=spec.get("asset_source"),
                        asset_ref=spec.get("asset_ref"),
                        asset_status=spec.get("asset_status", "unmatched"),
                        fallback_reason=spec.get("fallback_reason"),
                        visual_score=spec.get("visual_score"),
                        credits_cost=0.0,
                    )
                )
            await session.commit()
            rows = (
                await session.execute(
                    select(ShotScene.id)
                    .where(ShotScene.shot_plan_id == plan_id)
                    .order_by(ShotScene.idx)
                )
            ).scalars().all()
            return rows

    return asyncio.run(_run())


def _count(session_factory, model):
    async def _run():
        async with session_factory() as session:
            return (await session.execute(select(model))).scalars().all()

    return asyncio.run(_run())


def _fixture_beats():
    return [
        {"role": "hook", "text": HOOK},
        {
            "role": "tension",
            "text": (
                "A 2026 study in JAMA Network Open of 13,423 adults "
                "found the top fifth had 45% lower mortality."
            ),
        },
        {"role": "tension", "text": "Stand up, sit down, and keep going."},
        {
            "role": "payoff",
            "text": "One in five adults over 65 cannot stand up without help.",
        },
        {"role": "loop", "text": "Try it now and comment below."},
    ]


# ── API: plan-time wiring ────────────────────────────────────────────────────


def test_plan_wiring_live_mocked_claude_and_stock(scratch_db, monkeypatch):
    """POST /plan (live, mocked Claude + mocked stock search) persists
    ROUTED scenes: every scene matched with a real asset_ref, no
    fallback rows, no Runway ledger rows (no hero approval given)."""
    override_get_db, session_factory, owner_id = scratch_db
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
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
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
        plan_id = body["shot_plan_id"]
        assert body["routing_warnings"] == []

        got = client.get(f"/api/creative/shot-plan/{plan_id}")
        assert got.status_code == 200, got.text
        stored = got.json()
        assert stored["scenes"], "plan has no scenes"
        assert all(
            s["asset_status"] == "matched" for s in stored["scenes"]
        )
        assert all(
            s["asset_source"] == "stock" for s in stored["scenes"]
        )
        assert all(s["asset_ref"] == STOCK_URL for s in stored["scenes"])
        assert all(s["fallback_reason"] is None for s in stored["scenes"])

    # Ledger: the 3 Anthropic rows only — routing added no Runway row
    # (no hero was approved) and no fallback job_events rows.
    ledger = _count(session_factory, CostLedger)
    assert len(ledger) == 3
    assert {row.provider for row in ledger} == {"anthropic"}
    events = _count(session_factory, JobEvents)
    assert events == []


def test_plan_wiring_dry_run_proposes_fallbacks(scratch_db, monkeypatch):
    """POST /plan in dry-run routes without any provider call: every
    scene is fallback-proposed with its reason, asset_ref None, and
    a job_events row records each proposal."""
    override_get_db, session_factory, owner_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(
                side_effect=AssertionError("no search in dry-run")
            ),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(
                side_effect=AssertionError("no search in dry-run")
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/plan",
            json={
                "topic": TOPIC,
                "hook_text": HOOK,
                "dry_run": True,
            },
        )
        assert resp.status_code == 200, resp.text
        plan_id = resp.json()["shot_plan_id"]
        stored = client.get(f"/api/creative/shot-plan/{plan_id}").json()

    assert all(
        s["asset_status"] == "fallback-proposed" for s in stored["scenes"]
    )
    assert all(s["asset_ref"] is None for s in stored["scenes"])
    assert all(s["fallback_reason"] for s in stored["scenes"])
    events = _count(session_factory, JobEvents)
    assert len(events) == len(stored["scenes"])
    assert all(e.stage == "asset-router" for e in events)
    assert all(e.status == "fallback-proposed" for e in events)
    # Dry-run wrote no ledger row and no Generation anchor.
    assert _count(session_factory, CostLedger) == []
    assert _count(session_factory, Generation) == []


# ── API: /route ─────────────────────────────────────────────────────────────


def test_route_reruns_after_edit_and_keeps_user_assets(scratch_db, monkeypatch):
    """POST .../route re-routes the unsettled scenes (body + cta match
    stock now), SKIPS the user's matched hook scene, keeps the cta's
    fallback_reason as history, and re-proposes a fallback after the
    user clears the asset."""
    override_get_db, session_factory, owner_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)
    scene_ids = _seed_plan(session_factory, owner_id)

    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/shot-plan/plan-1/route", json={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["routing"]["routed_scene_ids"] == scene_ids[1:]
        assert body["routing"]["skipped_scene_ids"] == [scene_ids[0]]
        scenes = {s["idx"]: s for s in body["scenes"]}
        # Hook: the user's asset stands, untouched.
        assert scenes[0]["asset_ref"] == "https://example.test/clip-hero.mp4"
        assert scenes[0]["asset_status"] == "matched"
        # Body + cta: now matched via stock.
        assert scenes[1]["asset_status"] == "matched"
        assert scenes[1]["asset_ref"] == STOCK_URL
        assert scenes[2]["asset_status"] == "matched"
        assert scenes[2]["asset_ref"] == STOCK_URL
        # The cta's discarded fallback reason is kept as history.
        assert scenes[2]["fallback_reason"] == (
            "no stock clip matched 'chair stand'"
        )

        # User clears the body's asset -> unmatched again.
        cleared = client.put(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}",
            json={"asset_ref": ""},
        )
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["asset_status"] == "unmatched"

    # Re-route with no stock anywhere -> exactly one fallback, ref None.
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/shot-plan/plan-1/route", json={})
        assert resp.status_code == 200, resp.text
        scenes = {s["idx"]: s for s in resp.json()["scenes"]}
        assert scenes[1]["asset_status"] == "fallback-proposed"
        assert scenes[1]["asset_source"] == "motion-plate"
        assert scenes[1]["asset_ref"] is None
        assert "5 TIMES" in scenes[1]["fallback_reason"]
        # The other two scenes were settled and skipped again.
        assert resp.json()["routing"]["skipped_scene_ids"] == [
            scene_ids[0],
            scene_ids[2],
        ]


def test_route_hero_approved_and_ledgered(scratch_db, monkeypatch):
    """POST .../route with a budget + hero approval selects the hero
    WITHOUT calling stock search, and ledgers the planned Runway
    cost against the plan's Generation anchor."""
    override_get_db, session_factory, owner_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")

    async def _seed_generation():
        async with session_factory() as session:
            gen = Generation(
                user_id=owner_id,
                input_type="text",
                input_content=TOPIC,
                topic=TOPIC,
                status="success",
            )
            session.add(gen)
            await session.commit()
            await session.refresh(gen)
            return gen.id

    generation_id = asyncio.run(_seed_generation())
    scene_ids = _seed_plan(
        session_factory, owner_id, generation_id=generation_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_status": "unmatched",
            },
        ],
    )
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(side_effect=AssertionError("stock must not run")),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(side_effect=AssertionError("stock must not run")),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/shot-plan/plan-1/route",
            json={"budget_credits": 500, "hero_scenes": [0]},
        )
        assert resp.status_code == 200, resp.text
        scene = resp.json()["scenes"][0]
        assert scene["asset_source"] == "runway"
        assert scene["asset_status"] == "matched"
        assert scene["asset_ref"] == "runway:gen4.5"
        assert scene["credits_cost"] == 36.0

    ledger = _count(session_factory, CostLedger)
    assert len(ledger) == 1
    row = ledger[0]
    assert row.provider == "runway"
    assert row.generation_id == generation_id
    assert row.credits_planned == 36.0
    assert "hero scene 0" in row.resource
    assert row.credits_actual is None  # planned only — not yet spent


def test_route_validation_errors(scratch_db, monkeypatch):
    """Bad budget / hero list -> 400; unknown plan -> 404; a
    rendering plan cannot be re-routed."""
    override_get_db, session_factory, owner_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    _seed_plan(session_factory, owner_id, status="rendering")
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(
            "/api/creative/shot-plan/nope/route", json={}
        ).status_code == 404
        assert client.post(
            "/api/creative/shot-plan/plan-1/route",
            json={"budget_credits": -5},
        ).status_code == 400
        assert client.post(
            "/api/creative/shot-plan/plan-1/route",
            json={"hero_scenes": "0"},
        ).status_code == 400
        assert client.post(
            "/api/creative/shot-plan/plan-1/route", json={}
        ).status_code == 400  # rendering


# ── API: the enforced rule end to end ────────────────────────────────────────


def test_unmatched_render_blocked_zero_tts(scratch_db, monkeypatch):
    """One unmatched scene -> routed to a fallback proposal, approve
    400s with the blocking scene, render 400s with NO job created
    and ZERO TTS burned (the TTS + job-creation entry points are
    tripwired to fail the test if called — the render endpoint
    starts no worker, so neither can fire)."""
    override_get_db, session_factory, owner_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    scene_ids = _seed_plan(
        session_factory, owner_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock",
                "asset_ref": "https://example.test/clip-hero.mp4",
                "asset_status": "matched",
            },
            {
                "idx": 1, "start_s": 3.0, "end_s": 13.0, "part": "body",
                "narration_text": "Stand up and sit down five times.",
                "on_screen_text": "5 TIMES",
                "visual_description": "Same subject, attempt in progress",
                "keywords": ["chair", "stand"],
                "energy": "curiosity", "visual_score": 7,
                "asset_status": "unmatched",
            },
        ],
    )
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "routes.creative.create_batch_row",
            new=AsyncMock(
                side_effect=AssertionError("no job may be created")
            ),
        ),
        patch(
            "routes.batch_generation.generate_voice",
            new=MagicMock(
                side_effect=AssertionError("no TTS may be burned")
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        routed = client.post("/api/creative/shot-plan/plan-1/route", json={})
        assert routed.status_code == 200, routed.text
        body_scene = routed.json()["scenes"][1]
        assert body_scene["asset_status"] == "fallback-proposed"
        assert body_scene["asset_ref"] is None

        approve = client.post("/api/creative/shot-plan/plan-1/approve")
        assert approve.status_code == 400, approve.text
        blocked = approve.json()["detail"]["blocking_scenes"]
        assert len(blocked) == 1
        assert blocked[0]["scene_id"] == scene_ids[1]
        assert blocked[0]["asset_status"] == "fallback-proposed"

        render = client.post(
            "/api/creative/shot-plan/plan-1/render",
            headers={"Idempotency-Key": "gate5-blocked-key"},
        )
        assert render.status_code == 400, render.text

    # Nothing was created: no job, no generation, no ledger row.
    assert _count(session_factory, BatchJob) == []
    assert _count(session_factory, Generation) == []
    assert _count(session_factory, CostLedger) == []


def test_approve_fallback_then_render_proceeds(scratch_db, monkeypatch):
    """Approve the proposed fallback -> plan approves -> render
    creates the job; the fallback is flagged in the mirrored output
    metadata and the decision is in job_events."""
    override_get_db, session_factory, owner_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    scene_ids = _seed_plan(
        session_factory, owner_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock",
                "asset_ref": "https://example.test/clip-hero.mp4",
                "asset_status": "matched",
            },
            {
                "idx": 1, "start_s": 3.0, "end_s": 13.0, "part": "body",
                "narration_text": "Stand up and sit down five times.",
                "on_screen_text": "5 TIMES",
                "visual_description": "Same subject, attempt in progress",
                "keywords": ["chair", "stand"],
                "energy": "curiosity", "visual_score": 7,
                "asset_status": "unmatched",
            },
        ],
    )
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        routed = client.post("/api/creative/shot-plan/plan-1/route", json={})
        assert routed.status_code == 200, routed.text

        approved = client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}/approve-fallback"
        )
        assert approved.status_code == 200, approved.text
        assert approved.json()["asset_status"] == "fallback-approved"
        assert approved.json()["approved"] is True

        plan = client.post("/api/creative/shot-plan/plan-1/approve")
        assert plan.status_code == 200, plan.text
        assert plan.json()["status"] == "approved"

        render = client.post(
            "/api/creative/shot-plan/plan-1/render",
            headers={"Idempotency-Key": "gate5-render-key"},
        )
        assert render.status_code == 200, render.text
        assert render.json()["duplicate"] is False
        assert render.json()["batch_id"]
        assert render.json()["generation_id"]

    jobs = _count(session_factory, BatchJob)
    assert len(jobs) == 1
    generations = _count(session_factory, Generation)
    assert len(generations) == 1
    # The fallback is flagged in the mirrored output metadata.
    mirrored = json.loads(generations[0].video_scenes_json)
    assert len(mirrored) == 2
    fallback_scene = [s for s in mirrored if s["idx"] == 1][0]
    assert fallback_scene["asset_status"] == "fallback-approved"
    assert fallback_scene["asset_source"] == "motion-plate"
    assert fallback_scene["fallback_reason"]
    # The decision is recorded: proposal + approval + render-queued.
    events = _count(session_factory, JobEvents)
    by_status = {e.status for e in events}
    assert "fallback-proposed" in by_status
    assert "fallback-approved" in by_status
    assert "render-queued" in by_status


def test_routed_plan_never_reaches_3098_guard(scratch_db, monkeypatch):
    """The video_pipeline.py:3098 guard stays in the code (defense in
    depth, untouched) — but a full plan with an unmatched scene,
    routed end to end, never presents it a 'missing' scene: after
    routing + approval every scene is either matched with a real
    asset_ref or fallback-approved with on-screen text a
    motion-plate can be built from, so fetch_scene_clips' missing
    list would be empty. (Gate 5 creates no worker — the guard is
    only reachable inside fetch_scene_clips, which this path never
    calls; Gate 6 wires the worker.)"""
    pipeline_src = (BACKEND_DIR / "utils" / "video_pipeline.py").read_text()
    assert (
        "No matching stock clips found for any scene" in pipeline_src
    ), "the :3098 last-resort guard must stay in the code"

    override_get_db, session_factory, owner_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    scene_ids = _seed_plan(
        session_factory, owner_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_status": "unmatched",
            },
            {
                "idx": 1, "start_s": 3.0, "end_s": 13.0, "part": "body",
                "narration_text": "Stand up and sit down five times.",
                "on_screen_text": "5 TIMES",
                "visual_description": "Same subject, attempt in progress",
                "keywords": ["chair", "stand"],
                "energy": "curiosity", "visual_score": 7,
                "asset_status": "unmatched",
            },
        ],
    )
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        routed = client.post("/api/creative/shot-plan/plan-1/route", json={})
        assert routed.status_code == 200, routed.text
        # No scene is left "missing": each is matched or proposed.
        for scene in routed.json()["scenes"]:
            assert scene["asset_status"] in ("matched", "fallback-proposed")
            assert scene["asset_ref"] is not None or (
                scene["asset_status"] == "fallback-proposed"
                and scene["on_screen_text"]
            )

        for scene_id in scene_ids:
            ok = client.post(
                f"/api/creative/shot-plan/plan-1/scenes/{scene_id}/approve-fallback"
            )
            assert ok.status_code == 200, ok.text
        assert client.post("/api/creative/shot-plan/plan-1/approve").status_code == 200
        render = client.post(
            "/api/creative/shot-plan/plan-1/render",
            headers={"Idempotency-Key": "gate5-guard-key"},
        )
        assert render.status_code == 200, render.text

    generations = _count(session_factory, Generation)
    assert len(generations) == 1
    mirrored = json.loads(generations[0].video_scenes_json)
    missing = [
        s for s in mirrored
        if not s["asset_ref"]
        and not (
            s["asset_status"] == "fallback-approved"
            and s["on_screen_text"]
        )
    ]
    assert missing == [], "a routed+approved plan has no missing scene"
