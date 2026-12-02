"""Gate 4 — Shot Plan unit tests (ThreadAngle 2.0 Phase 2).

Covers the pure helpers in backend/routes/creative.py (no HTTP):
  * _blocking_scenes — the server-side approval rule: only
    "unmatched" and "fallback-proposed" block; "matched",
    "fallback-approved" and "failed" do not (the plan's literal
    rule: approve fails unless every scene is != unmatched AND !=
    fallback-proposed);
  * _persist_shot_plan — a Gate 3 chain run is stored as a draft
    plan + one ShotScene per directed scene, with the Gate 3
    story/evidence JSON on the row and scenes starting
    asset_status="unmatched";
  * _scene_response / _shot_plan_response — the public shapes
    (keywords JSON parsed to a list, booleans real booleans, scenes
    ordered by idx).

No HTTP, no provider calls, no network.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from database import Base  # noqa: E402
from models import ShotPlan, ShotScene, User  # noqa: E402
from routes.creative import (  # noqa: E402
    _blocking_scenes,
    _persist_shot_plan,
    _scene_response,
    _shot_plan_response,
)

TOPIC = "chair-stand test"


def _scene(**overrides) -> ShotScene:
    """A ShotScene with sensible defaults; overrides win."""
    base = {
        "shot_plan_id": "plan-1",
        "idx": 0,
        "start_s": 0.0,
        "end_s": 3.0,
        "part": "hook",
        "narration_text": "Can you pass the chair-stand test?",
        "on_screen_text": "CAN YOU PASS?",
        "visual_description": "Hero close-up mid-test",
        "keywords": '["chair", "stand"]',
        "energy": "urgency",
        "asset_source": None,
        "asset_ref": None,
        "asset_status": "unmatched",
        "fallback_reason": None,
        "visual_score": 10,
        "credits_cost": 0.0,
        "approved": False,
        "user_edited": False,
    }
    base.update(overrides)
    return ShotScene(**base)


# ── _blocking_scenes ────────────────────────────────────────────────────────

def test_blocking_scenes_only_unmatched_and_fallback_proposed():
    scenes = [
        _scene(idx=0, asset_status="unmatched"),
        _scene(idx=1, asset_status="fallback-proposed",
               fallback_reason="no stock match"),
        _scene(idx=2, asset_status="matched", asset_ref="https://x/clip.mp4"),
        _scene(idx=3, asset_status="fallback-approved", approved=True),
        _scene(idx=4, asset_status="failed"),
    ]
    blocking = _blocking_scenes(scenes)
    assert [b["idx"] for b in blocking] == [0, 1]
    assert blocking[0]["asset_status"] == "unmatched"
    assert blocking[1]["asset_status"] == "fallback-proposed"
    assert blocking[1]["fallback_reason"] == "no stock match"
    assert all("scene_id" in b for b in blocking)


def test_blocking_scenes_empty_when_all_resolved():
    scenes = [
        _scene(idx=0, asset_status="matched"),
        _scene(idx=1, asset_status="fallback-approved"),
    ]
    assert _blocking_scenes(scenes) == []


def test_blocking_scenes_empty_plan_has_nothing_blocking():
    assert _blocking_scenes([]) == []


# ── response shapes ─────────────────────────────────────────────────────────

def test_scene_response_parses_keywords_and_booleans():
    body = _scene_response(_scene())
    assert body["keywords"] == ["chair", "stand"]
    assert body["approved"] is False
    assert body["user_edited"] is False
    assert body["asset_status"] == "unmatched"
    assert body["asset_ref"] is None
    assert body["start_s"] == 0.0
    assert body["end_s"] == 3.0


def test_shot_plan_response_orders_scenes_by_idx():
    plan = ShotPlan(
        id="plan-1", user_id=1, topic=TOPIC, format="bodytruth-test",
        status="draft", story_json='{"core_claim": "c"}',
        evidence_json='[{"verdict": "sourced"}]',
        planned_duration_s=27.0,
    )
    scenes = [_scene(idx=2), _scene(idx=0), _scene(idx=1)]
    body = _shot_plan_response(plan, sorted(scenes, key=lambda s: s.idx))
    assert [s["idx"] for s in body["scenes"]] == [0, 1, 2]
    assert body["story_json"] == {"core_claim": "c"}
    assert body["evidence_json"] == [{"verdict": "sourced"}]
    assert body["status"] == "draft"
    assert body["generation_id"] is None
    assert body["measured_duration_s"] is None


# ── _persist_shot_plan ──────────────────────────────────────────────────────

@pytest.fixture
def scratch_db(tmp_path):
    db_path = tmp_path / "gate4_unit.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            user = User(email="gate4@example.com", password_hash="x", plan="pro")
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id

    owner_id = asyncio.run(_setup())
    yield session_factory, owner_id
    asyncio.run(engine.dispose())


def _directed_scenes():
    """The shape build_shot_plan returns (Gate 3)."""
    return [
        {
            "idx": 0, "start": 0.0, "end": 3.0, "part": "hook",
            "source_text": "Can you pass the chair-stand test?",
            "subtitle": "CAN YOU PASS?",
            "visual_description": "Hero close-up mid-test",
            "keywords": ["chair", "stand", "test"],
            "energy": "urgency", "visual_score": 10, "credits_cost": 0.0,
        },
        {
            "idx": 1, "start": 3.0, "end": 13.0, "part": "body",
            "source_text": "Stand up and sit down five times.",
            "subtitle": "5 TIMES",
            "visual_description": "Same subject, attempt in progress",
            "keywords": ["chair", "stand"],
            "energy": "curiosity", "visual_score": 7, "credits_cost": 0.0,
        },
    ]


def test_persist_shot_plan_stores_draft_and_scenes(scratch_db):
    session_factory, owner_id = scratch_db

    async def _run():
        async with session_factory() as session:
            plan = await _persist_shot_plan(
                session,
                user_id=owner_id,
                topic=TOPIC,
                format_name="bodytruth-test",
                hook_id="hookset-1",
                generation_id=None,
                story={"core_claim": "chair stands predict mortality"},
                evidence=[{"verdict": "needs-source"}],
                directed_scenes=_directed_scenes(),
                planned_duration_s=27.0,
            )
            await session.commit()
            return plan.id

    plan_id = asyncio.run(_run())

    async def _read():
        async with session_factory() as session:
            from sqlalchemy import select

            plan = (
                await session.execute(
                    select(ShotPlan).where(ShotPlan.id == plan_id)
                )
            ).scalar_one()
            scenes = (
                await session.execute(
                    select(ShotScene)
                    .where(ShotScene.shot_plan_id == plan_id)
                    .order_by(ShotScene.idx)
                )
            ).scalars().all()
            return plan, scenes

    plan, scenes = asyncio.run(_read())
    assert plan.status == "draft"
    assert plan.topic == TOPIC
    assert plan.format == "bodytruth-test"
    assert plan.hook_id == "hookset-1"
    assert plan.generation_id is None
    assert plan.planned_duration_s == 27.0
    assert plan.measured_duration_s is None
    assert json.loads(plan.story_json)["core_claim"] == (
        "chair stands predict mortality"
    )
    assert json.loads(plan.evidence_json) == [{"verdict": "needs-source"}]
    assert len(scenes) == 2
    hook, body = scenes
    assert hook.idx == 0 and hook.part == "hook"
    assert hook.narration_text == "Can you pass the chair-stand test?"
    assert hook.on_screen_text == "CAN YOU PASS?"
    assert hook.visual_description == "Hero close-up mid-test"
    assert json.loads(hook.keywords) == ["chair", "stand", "test"]
    assert hook.energy == "urgency"
    assert hook.visual_score == 10
    # Fresh scenes start unmatched, with no asset and no approvals.
    for scene in scenes:
        assert scene.asset_status == "unmatched"
        assert scene.asset_source is None
        assert scene.asset_ref is None
        assert scene.fallback_reason is None
        assert scene.approved is False
        assert scene.user_edited is False
    assert body.idx == 1 and body.start_s == 3.0 and body.end_s == 13.0


def test_persist_shot_plan_with_no_scenes(scratch_db):
    session_factory, owner_id = scratch_db

    async def _run():
        async with session_factory() as session:
            plan = await _persist_shot_plan(
                session,
                user_id=owner_id,
                topic=TOPIC,
                format_name="bodytruth-test",
                hook_id=None,
                generation_id=None,
                story={},
                evidence=[],
                directed_scenes=[],
                planned_duration_s=12.0,
            )
            await session.commit()
            return plan.id

    plan_id = asyncio.run(_run())

    async def _read():
        async with session_factory() as session:
            from sqlalchemy import select

            return (
                await session.execute(
                    select(ShotScene).where(
                        ShotScene.shot_plan_id == plan_id
                    )
                )
            ).scalars().all()

    assert asyncio.run(_read()) == []
