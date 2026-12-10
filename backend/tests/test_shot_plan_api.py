"""Gate 4 — Shot Plan API tests (ThreadAngle 2.0 Phase 2).

Covers backend/routes/creative.py (shot-plan endpoints only):
  * GET /shot-plan/{id} — plan + scenes, ownership, 401;
  * PUT /shot-plan/{id} — metadata edits + validation;
  * PUT .../scenes/{scene_id} — text/visual/keyword edits, sets
    user_edited; asset_ref set → matched, cleared → unmatched;
  * POST .../scenes/{scene_id}/move — idx swap, reflected on re-GET;
  * POST .../approve — blocked with unmatched / fallback-proposed
    scenes (400 + the blocking scene list); succeeds when resolved,
    marks every scene approved, records a job_events row;
  * POST .../scenes/{scene_id}/approve-fallback — proposed →
    fallback-approved + the decision in job_events; anything else 400;
  * POST .../render — requires approval (unapproved → 400, NO job
    created) and an Idempotency-Key (missing → 400); double-submit
    with the same key → one BatchJob, one Generation, duplicate True;
    the approved plan is mirrored into Generation.video_plan_json /
    video_scenes_json and the plan moves to "rendering";
  * GET .../status — before/after render;
  * POST /plan (dry-run) persists the draft — GET returns the stored
    story_json / evidence_json.

Plans are seeded directly in the scratch DB (the Gate 2 pattern) so
the tests do not pile POSTs onto the shared rate limiter; only the
single /plan persistence test calls the chain, in dry-run (zero
Claude calls). No test here calls a paid provider.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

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
from models import BatchJob, Generation, JobEvents, ShotPlan, ShotScene, User  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
OTHER_EMAIL = "someone.else@example.com"
TOPIC = "chair-stand test"


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner + another user."""
    db_path = tmp_path / "gate4_shotplan.db"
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


def _seed_plan(session_factory, owner_id, plan_id="plan-1", status="draft",
               scenes=None):
    """Insert a ShotPlan + scenes directly (no chain call). Default:
    3 scenes — hook matched, body unmatched, cta fallback-proposed —
    so the approve-blocked test has both blocking kinds."""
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
            # Return the scene ids (autoincrement) in idx order.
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


def _scenes_of(session_factory, plan_id):
    async def _run():
        async with session_factory() as session:
            return (
                await session.execute(
                    select(ShotScene)
                    .where(ShotScene.shot_plan_id == plan_id)
                    .order_by(ShotScene.idx)
                )
            ).scalars().all()

    return asyncio.run(_run())


def _plan_of(session_factory, plan_id):
    async def _run():
        async with session_factory() as session:
            return (
                await session.execute(
                    select(ShotPlan).where(ShotPlan.id == plan_id)
                )
            ).scalar_one()

    return asyncio.run(_run())


# ── GET / PUT plan ──────────────────────────────────────────────────────────

def test_get_shot_plan_returns_plan_and_scenes(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/creative/shot-plan/plan-1")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["id"] == "plan-1"
        assert body["topic"] == TOPIC
        assert body["format"] == "bodytruth-test"
        assert body["status"] == "draft"
        assert body["story_json"] == {"core_claim": "chair stands matter"}
        assert body["evidence_json"] == [{"verdict": "needs-source"}]
        assert body["planned_duration_s"] == 27.0
        assert body["generation_id"] is None
        assert [s["idx"] for s in body["scenes"]] == [0, 1, 2]
        assert body["scenes"][0]["asset_status"] == "matched"
        assert body["scenes"][1]["asset_status"] == "unmatched"
        assert body["scenes"][2]["asset_status"] == "fallback-proposed"
        assert body["scenes"][2]["fallback_reason"] == (
            "no stock clip matched 'chair stand'"
        )
        assert body["scenes"][0]["keywords"] == ["chair", "stand", "test"]
        assert body["scenes"][0]["user_edited"] is False


def test_get_shot_plan_404_and_ownership(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, other_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    _seed_plan(session_factory, owner_id)
    owner_app = _make_app(override_get_db, owner_id)
    other_app = _make_app(override_get_db, other_id, email=OTHER_EMAIL)

    with TestClient(owner_app, raise_server_exceptions=False) as client:
        assert client.get("/api/creative/shot-plan/nope").status_code == 404
    with TestClient(other_app, raise_server_exceptions=False) as client:
        assert client.get("/api/creative/shot-plan/plan-1").status_code == 404
        assert client.put(
            "/api/creative/shot-plan/plan-1", json={"topic": "hijack"}
        ).status_code == 404


def test_put_shot_plan_edits_metadata(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.put(
            "/api/creative/shot-plan/plan-1",
            json={
                "topic": "wall sit test",
                "planned_duration_s": 30.0,
                "measured_duration_s": 29.4,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["topic"] == "wall sit test"
        assert body["planned_duration_s"] == 30.0
        assert body["measured_duration_s"] == 29.4
        assert body["status"] == "draft"
        assert len(body["scenes"]) == 3

        assert client.put(
            "/api/creative/shot-plan/plan-1", json={"topic": "   "}
        ).status_code == 400
        assert client.put(
            "/api/creative/shot-plan/plan-1",
            json={"planned_duration_s": "soon"},
        ).status_code == 400
        assert client.put(
            "/api/creative/shot-plan/plan-1",
            json={"planned_duration_s": -5},
        ).status_code == 400


def test_put_shot_plan_blocked_while_rendering(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    _seed_plan(session_factory, owner_id, status="rendering")
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.put(
            "/api/creative/shot-plan/plan-1", json={"topic": "too late"}
        ).status_code == 400


# ── PUT scene (edit) ────────────────────────────────────────────────────────

def test_put_scene_edits_text_and_sets_user_edited(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    scene_ids = _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.put(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}",
            json={
                "narration_text": "Stand up, sit down — five times, no hands.",
                "visual_description": "Same subject, hands clearly off the chair",
                "keywords": ["chair", "stand", "no-hands"],
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["narration_text"] == "Stand up, sit down — five times, no hands."
        assert body["visual_description"] == (
            "Same subject, hands clearly off the chair"
        )
        assert body["keywords"] == ["chair", "stand", "no-hands"]
        assert body["user_edited"] is True
        # Unedited fields are untouched.
        assert body["on_screen_text"] == "5 TIMES"
        assert body["asset_status"] == "unmatched"

        # Re-GET shows the edit persisted.
        plan = client.get("/api/creative/shot-plan/plan-1").json()
        assert plan["scenes"][1]["user_edited"] is True
        assert plan["scenes"][1]["narration_text"].startswith("Stand up, sit down")

        # Validation: keywords must be a list of strings; asset_source
        # must be in the Phase 2 enum.
        assert client.put(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}",
            json={"keywords": "chair, stand"},
        ).status_code == 400
        assert client.put(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}",
            json={"asset_source": "sdxl-local"},
        ).status_code == 400
        # A scene id from another plan is a 404, never a cross-plan edit.
        assert client.put(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1] + 999}",
            json={"narration_text": "x"},
        ).status_code == 404


def test_put_scene_asset_ref_marks_matched_and_clearing_unmatches(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    scene_ids = _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        # The unmatched body scene gets a real asset → matched.
        resp = client.put(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}",
            json={
                "asset_source": "stock",
                "asset_ref": "https://example.test/clip-body.mp4",
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["asset_status"] == "matched"
        assert resp.json()["asset_ref"] == "https://example.test/clip-body.mp4"

        # Clearing the asset returns it to unmatched.
        resp = client.put(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}",
            json={"asset_ref": None},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["asset_status"] == "unmatched"
        assert resp.json()["asset_ref"] is None


# ── POST move (reorder) ─────────────────────────────────────────────────────

def test_move_swaps_idx_and_persists(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    scene_ids = _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        # Move the body scene (idx 1) up: it becomes idx 0, the hook
        # scene becomes idx 1 — the swap is reflected on re-GET.
        resp = client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}/move",
            json={"direction": "up"},
        )
        assert resp.status_code == 200, resp.text
        assert [s["idx"] for s in resp.json()["scenes"]] == [0, 1, 2]
        assert resp.json()["scenes"][0]["part"] == "body"
        assert resp.json()["scenes"][1]["part"] == "hook"

        again = client.get("/api/creative/shot-plan/plan-1").json()
        assert again["scenes"][0]["part"] == "body"
        assert again["scenes"][1]["part"] == "hook"
        rows = _scenes_of(session_factory, "plan-1")
        assert [r.idx for r in rows] == [0, 1, 2]
        assert [r.part for r in rows] == ["body", "hook", "cta"]

        # Edge moves are 400s; a bad direction is a 400.
        assert client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}/move",
            json={"direction": "up"},
        ).status_code == 400  # body scene is already at the top
        assert client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[2]}/move",
            json={"direction": "down"},
        ).status_code == 400
        assert client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[2]}/move",
            json={"direction": "sideways"},
        ).status_code == 400
        assert client.post(
            "/api/creative/shot-plan/plan-1/scenes/999999/move",
            json={"direction": "up"},
        ).status_code == 404


# ── approve-fallback ────────────────────────────────────────────────────────

def test_approve_fallback_records_decision_in_job_events(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    scene_ids = _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        # The cta scene has a proposed fallback → approve it.
        resp = client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[2]}/approve-fallback"
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["asset_status"] == "fallback-approved"
        assert resp.json()["approved"] is True
        assert resp.json()["fallback_reason"] == (
            "no stock clip matched 'chair stand'"
        )

    events = _count(session_factory, JobEvents)
    assert len(events) == 1
    assert events[0].job_id == "plan-1"
    assert events[0].stage == "shot-plan"
    assert events[0].status == "fallback-approved"
    assert str(scene_ids[2]) in (events[0].detail or "")
    assert "no stock clip matched" in (events[0].detail or "")

    # A scene with no proposed fallback cannot be approved this way.
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[0]}/approve-fallback"
        ).status_code == 400  # matched, not fallback-proposed
        assert client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}/approve-fallback"
        ).status_code == 400  # unmatched, not fallback-proposed


# ── approve (plan-level) ────────────────────────────────────────────────────

def test_approve_blocked_with_unmatched_and_proposed_scenes(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    scene_ids = _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post("/api/creative/shot-plan/plan-1/approve")
        assert resp.status_code == 400, resp.text
        detail = resp.json()["detail"]
        assert isinstance(detail, dict)
        assert len(detail["blocking_scenes"]) == 2
        blocked_ids = {b["scene_id"] for b in detail["blocking_scenes"]}
        assert blocked_ids == {scene_ids[1], scene_ids[2]}
        blocked = {b["idx"]: b for b in detail["blocking_scenes"]}
        assert blocked[1]["asset_status"] == "unmatched"
        assert blocked[2]["asset_status"] == "fallback-proposed"
        assert blocked[2]["fallback_reason"] == (
            "no stock clip matched 'chair stand'"
        )
        # Nothing changed: still a draft, no job event.
        assert _plan_of(session_factory, "plan-1").status == "draft"
    assert _count(session_factory, JobEvents) == []


def test_approve_succeeds_once_every_scene_resolved(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    scene_ids = _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        # Resolve the two blocking scenes the two supported ways:
        # the body scene gets a matched asset by edit; the cta scene's
        # fallback is approved.
        assert client.put(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[1]}",
            json={
                "asset_source": "stock",
                "asset_ref": "https://example.test/clip-body.mp4",
            },
        ).status_code == 200
        assert client.post(
            f"/api/creative/shot-plan/plan-1/scenes/{scene_ids[2]}/approve-fallback"
        ).status_code == 200

        resp = client.post("/api/creative/shot-plan/plan-1/approve")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["status"] == "approved"
        assert all(s["approved"] is True for s in body["scenes"])
        assert all(
            s["asset_status"] in ("matched", "fallback-approved")
            for s in body["scenes"]
        )

    events = _count(session_factory, JobEvents)
    assert [e.status for e in events] == ["fallback-approved", "approved"]
    assert events[-1].job_id == "plan-1"


# ── render ──────────────────────────────────────────────────────────────────

def test_render_requires_approval_and_creates_no_job(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        # No Idempotency-Key at all → 400.
        resp = client.post("/api/creative/shot-plan/plan-1/render")
        assert resp.status_code == 400, resp.text
        assert "Idempotency-Key" in resp.json()["detail"]
        # Draft plan, key present → 400, and NO job was created.
        resp = client.post(
            "/api/creative/shot-plan/plan-1/render",
            headers={"Idempotency-Key": "render-key-1"},
        )
        assert resp.status_code == 400, resp.text
        assert "approved" in resp.json()["detail"]

    assert _count(session_factory, BatchJob) == []
    assert _count(session_factory, Generation) == []
    assert _plan_of(session_factory, "plan-1").status == "draft"


def _approve_plan(client):
    """Resolve every scene, then approve — the shared render setup."""
    plan = client.get("/api/creative/shot-plan/plan-1").json()
    for scene in plan["scenes"]:
        if scene["asset_status"] == "unmatched":
            client.put(
                f"/api/creative/shot-plan/plan-1/scenes/{scene['id']}",
                json={
                    "asset_source": "stock",
                    "asset_ref": "https://example.test/clip.mp4",
                },
            )
        elif scene["asset_status"] == "fallback-proposed":
            client.post(
                f"/api/creative/shot-plan/plan-1/scenes/{scene['id']}/approve-fallback"
            )
    resp = client.post("/api/creative/shot-plan/plan-1/approve")
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_render_idempotent_double_submit_creates_one_job(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        _approve_plan(client)
        headers = {"Idempotency-Key": "render-key-abc"}
        first = client.post("/api/creative/shot-plan/plan-1/render", headers=headers)
        assert first.status_code == 200, first.text
        first_body = first.json()
        assert first_body["duplicate"] is False
        assert first_body["status"] == "rendering"
        assert first_body["batch_id"]
        assert first_body["generation_id"]

        # Double-submit with the same key → the ORIGINAL job.
        second = client.post("/api/creative/shot-plan/plan-1/render", headers=headers)
        assert second.status_code == 200, second.text
        second_body = second.json()
        assert second_body["duplicate"] is True
        assert second_body["batch_id"] == first_body["batch_id"]
        assert second_body["generation_id"] == first_body["generation_id"]

        # A NEW key on the now-rendering plan is a 400, not a second job.
        third = client.post(
            "/api/creative/shot-plan/plan-1/render",
            headers={"Idempotency-Key": "render-key-different"},
        )
        assert third.status_code == 400, third.text

    jobs = _count(session_factory, BatchJob)
    assert len(jobs) == 1
    assert jobs[0].id == first_body["batch_id"]
    assert jobs[0].status == "queued"
    assert jobs[0].idempotency_key == "render-key-abc"
    assert jobs[0].total_videos == 1
    gens = _count(session_factory, Generation)
    assert len(gens) == 1
    gen = gens[0]
    assert gen.id == first_body["generation_id"]
    assert gen.batch_id == jobs[0].id
    assert gen.status == "processing"
    # The approved plan is mirrored into the legacy snapshot columns.
    plan_mirror = json.loads(gen.video_plan_json)
    assert plan_mirror["shot_plan_id"] == "plan-1"
    assert plan_mirror["topic"] == TOPIC
    assert plan_mirror["story"] == {"core_claim": "chair stands matter"}
    assert len(plan_mirror["scenes"]) == 3
    scenes_mirror = json.loads(gen.video_scenes_json)
    assert len(scenes_mirror) == 3
    assert scenes_mirror[0]["narration_text"] == (
        "Can you pass the chair-stand test?"
    )
    assert scenes_mirror[2]["asset_status"] == "fallback-approved"
    assert _plan_of(session_factory, "plan-1").status == "rendering"
    assert _plan_of(session_factory, "plan-1").generation_id == gen.id


def test_status_endpoint_before_and_after_render(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    _seed_plan(session_factory, owner_id)
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        before = client.get("/api/creative/shot-plan/plan-1/status")
        assert before.status_code == 200, before.text
        assert before.json() == {
            "id": "plan-1",
            "status": "draft",
            "generation_id": None,
            "batch_id": None,
            "batch_status": None,
            "generation_stage": None,
            "progress": None,
        }
        _approve_plan(client)
        rendered = client.post(
            "/api/creative/shot-plan/plan-1/render",
            headers={"Idempotency-Key": "status-key"},
        )
        assert rendered.status_code == 200, rendered.text
        after = client.get("/api/creative/shot-plan/plan-1/status").json()
        assert after["status"] == "rendering"
        assert after["batch_id"] == rendered.json()["batch_id"]
        assert after["batch_status"] == "queued"
        assert after["generation_id"] == rendered.json()["generation_id"]
        assert after["generation_stage"] is None
        assert after["progress"] is None


def test_unauthenticated_is_401(scratch_db):
    from slowapi import _rate_limit_exceeded_handler
    from slowapi.errors import RateLimitExceeded

    from routes.creative import limiter as creative_limiter
    from routes.creative import router as creative_router

    override_get_db, _, _, _ = scratch_db
    app = FastAPI()
    app.state.limiter = creative_limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(creative_router)
    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get("/api/creative/shot-plan/plan-1").status_code == 401
        assert client.post(
            "/api/creative/shot-plan/plan-1/approve"
        ).status_code == 401


# ── POST /plan persists the draft ────────────────────────────────────────────

def test_plan_persists_draft_to_shot_plan_tables(scratch_db, monkeypatch):
    """Gate 3 returned the draft in the response only; Gate 4 stores
    it — GET shot-plan/{id} returns the stored story_json /
    evidence_json and the directed scenes. Gate 5 routes the scenes
    at creation: a dry-run plan makes no provider call, so every
    scene is fallback-proposed (motion-plate, asset_ref None, reason
    recorded) — never left "unmatched" with a silent substitution."""
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post(
            "/api/creative/plan",
            json={
                "topic": TOPIC,
                "hook_text": "Can you pass the chair-stand test?",
                "dry_run": True,
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is True
        assert body["generation_id"] is None
        plan_id = body.get("shot_plan_id")
        assert plan_id, body

        got = client.get(f"/api/creative/shot-plan/{plan_id}")
        assert got.status_code == 200, got.text
        stored = got.json()
        assert stored["topic"] == TOPIC
        assert stored["format"] == body["format"]  # config name from the format file
        assert stored["status"] == "draft"
        # #142: the selected caption style is persisted in the story dict.
        assert stored["story_json"] == {
            **body["story"],
            "caption_style": "chair_stand",
        }
        assert stored["evidence_json"] == body["evidence"]
        assert stored["planned_duration_s"] == body["script"]["total_seconds"]
        assert stored["measured_duration_s"] is None
        assert len(stored["scenes"]) == len(body["shot_plan"]["scenes"])
        assert stored["scenes"][0]["part"] == "hook"
        assert stored["scenes"][0]["narration_text"] == (
            body["shot_plan"]["scenes"][0]["source_text"]
        )
        assert stored["scenes"][0]["visual_score"] == 10
        # Gate 5: dry-run routing proposes exactly one fallback per
        # scene (motion-plate, no ref until the user approves it).
        assert all(
            s["asset_status"] == "fallback-proposed"
            for s in stored["scenes"]
        )
        assert all(
            s["asset_source"] == "motion-plate" for s in stored["scenes"]
        )
        assert all(s["asset_ref"] is None for s in stored["scenes"])
        assert all(s["fallback_reason"] for s in stored["scenes"])
        assert all(
            "dry-run" in s["fallback_reason"] for s in stored["scenes"]
        )
        assert all(s["approved"] is False for s in stored["scenes"])
