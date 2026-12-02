"""Gate 6 — idempotency acceptance test (readiness §5
test_idempotency.py; acceptance A9, job side + cost side together).

Gate 4 proved the JOB side (double-submit with one Idempotency-Key
creates one BatchJob) and Gate 5 proved the COST side (record_costs()
upserts, so a retry never double-records). This file tests them
TOGETHER, the way A9 states it: submit the same generation twice and
prove there is ONE job AND one set of cost records.

All tests use scratch DBs and mocks only — no network, no paid calls.
The render itself is mocked (stock scenes + fake assembly + fake
voice); what is real is the submit path, the worker path, and the
ledger writes.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Gate 2: auth.py / utils/encryption.py fail fast at import when JWT_SECRET /
# ENCRYPTION_KEY are unset, so tests that import app modules set dummies.
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)
os.environ.setdefault("VIDEO_GENERATION_DRY_RUN", "0")

from database import Base, get_db  # noqa: E402
from models import BatchJob, CostLedger, Generation, User  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPICS = [
    "Stop scrolling. Do this chair test every day for a month and feel the difference in your legs.",
    "Most people sit too much. Here is the one-minute test that shows how strong your legs really are.",
]
KEY = "idem-key-gate6-001"


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user. Mirrors the
    Gate 4/5 scratch_db fixture."""
    db_path = tmp_path / "gate6_idem.db"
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


@pytest.fixture(autouse=True)
def render_env(monkeypatch):
    monkeypatch.setenv("ENABLE_SERVER_VIDEO_RENDERING", "true")
    monkeypatch.setenv("VIDEO_RENDER_ALLOWED_USER_EMAIL", OWNER_EMAIL)
    monkeypatch.setenv("MAX_CONCURRENT_VIDEO_RENDERS", "1")
    monkeypatch.setenv("MAX_VIDEO_DURATION_SECONDS", "35")
    monkeypatch.setenv("MAX_VIDEO_RENDER_SECONDS", "30")
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    from utils import render_guard

    render_guard.reset_render_guard_for_tests()
    yield
    render_guard.reset_render_guard_for_tests()


def _batch_app(override_get_db, user_id):
    from auth import get_current_user
    from routes.generate import router as generate_router

    app = FastAPI()
    app.include_router(generate_router, prefix="/api/generate")

    async def override_user():
        return SimpleNamespace(id=user_id, email=OWNER_EMAIL)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_get_db
    return app


def _payload():
    return {
        "topics": TOPICS,
        "duration": 15,
        "style": "stock",
        "niche": "fitness",
    }


async def _fake_fetch(scenes, run_id, mode=None, available_credits=None,
                      runway_model=None, max_scenes=None):
    """Gate 5 pattern: stamp stock clip paths onto the REAL ScenePlan
    objects build_scene_plan produced and return them."""
    for scene in scenes:
        scene.clip_path = f"/runs/{run_id}_scene_{scene.idx}_stock.mp4"
        scene.credits_cost = 0.0
    return scenes


@pytest.mark.asyncio
async def test_double_submit_creates_one_batch_job(scratch_db):
    """Job side (A9): two POSTs with the same Idempotency-Key create
    exactly ONE BatchJob; the second response is flagged duplicate and
    carries the original batch id. A different key creates a second job."""
    override_get_db, session_factory, owner_id = scratch_db
    app = _batch_app(override_get_db, owner_id)

    import routes.generate as gen_mod

    async def _noop_worker(render_token, *args, **kwargs):
        # The real worker releases the render slot in `finally`; the
        # no-op must do the same or the slot stays held for later tests.
        from utils.render_guard import release_render_slot

        await release_render_slot(render_token)

    with (
        patch.object(gen_mod, "_generate_batch_videos_with_slot", new=_noop_worker),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        first = client.post(
            "/api/generate/video/batch",
            json=_payload(),
            headers={"Idempotency-Key": KEY},
        )
        assert first.status_code == 200, first.text
        assert first.json()["duplicate"] is False
        batch_id = first.json()["batch_id"]

        second = client.post(
            "/api/generate/video/batch",
            json=_payload(),
            headers={"Idempotency-Key": KEY},
        )
        assert second.status_code == 200, second.text
        assert second.json()["duplicate"] is True
        assert second.json()["batch_id"] == batch_id

        third = client.post(
            "/api/generate/video/batch",
            json=_payload(),
            headers={"Idempotency-Key": "idem-key-gate6-002"},
        )
        assert third.status_code == 200, third.text
        assert third.json()["duplicate"] is False
        assert third.json()["batch_id"] != batch_id

    async with session_factory() as session:
        jobs = (
            await session.execute(
                select(BatchJob).where(BatchJob.user_id == owner_id)
            )
        ).scalars().all()
        assert len(jobs) == 2
        keyed = [j for j in jobs if j.idempotency_key == KEY]
        assert len(keyed) == 1
        assert keyed[0].id == batch_id
        assert keyed[0].total_videos == 2


@pytest.mark.asyncio
async def test_double_submit_yields_one_set_of_cost_records(scratch_db, tmp_path):
    """Job + cost side together (A9): double-submit, then run the ONE
    job's worker once (providers/render mocked). Exactly one set of
    Generation rows and one set of CostLedger rows exists — and
    re-recording the same costs (the retry path) adds no rows."""
    import routes.generate as gen_mod
    from utils.cost import record_costs
    from utils.render_guard import acquire_render_slot

    override_get_db, session_factory, owner_id = scratch_db
    app = _batch_app(override_get_db, owner_id)

    async def _noop_worker(render_token, *args, **kwargs):
        # The real worker releases the render slot in `finally`; the
        # no-op must do the same or the slot stays held for later tests.
        from utils.render_guard import release_render_slot

        await release_render_slot(render_token)

    with (
        patch.object(gen_mod, "_generate_batch_videos_with_slot", new=_noop_worker),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        first = client.post(
            "/api/generate/video/batch",
            json=_payload(),
            headers={"Idempotency-Key": KEY},
        )
        assert first.status_code == 200, first.text
        batch_id = first.json()["batch_id"]
        second = client.post(
            "/api/generate/video/batch",
            json=_payload(),
            headers={"Idempotency-Key": KEY},
        )
        assert second.json()["duplicate"] is True
        assert second.json()["batch_id"] == batch_id

    # Run the single job's real worker once, with the render + providers
    # mocked (free TTS, stock scenes, fake assembly). The worker path,
    # the Generation writes and the record_costs() calls are all real.
    fake_mp4 = tmp_path / "clip.mp4"
    fake_mp4.write_bytes(b"fake mp4")
    fake_voice = SimpleNamespace(provider="free", audio_file=None, warning=None)
    with (
        patch.object(gen_mod, "AsyncSessionLocal", session_factory),
        patch.object(gen_mod, "generate_voice", return_value=fake_voice),
        patch.object(
            gen_mod, "fetch_scene_clips", side_effect=_fake_fetch
        ),
        patch.object(
            gen_mod,
            "assemble_video",
            return_value={"video_path": str(fake_mp4), "thumbnail_path": None},
        ),
        patch.object(
            gen_mod, "_organize_run_assets", return_value=("run/clip.mp4", None)
        ),
        patch.object(
            gen_mod,
            "generate_youtube_metadata",
            new=AsyncMock(
                return_value={"title": "t", "description": "d", "tags": []}
            ),
        ),
    ):
        from routes.generate import (
            BatchVideoRequest,
            _generate_batch_videos_with_slot,
        )

        token = await acquire_render_slot()
        await _generate_batch_videos_with_slot(
            token, batch_id, BatchVideoRequest(**_payload()), owner_id
        )

    async with session_factory() as session:
        jobs = (
            await session.execute(
                select(BatchJob).where(BatchJob.user_id == owner_id)
            )
        ).scalars().all()
        assert len(jobs) == 1, "the duplicate submit must not create a second job"
        job = jobs[0]
        assert job.status == "done"
        assert job.completed_videos == 2

        gens = (
            await session.execute(
                select(Generation).where(Generation.batch_id == batch_id)
            )
        ).scalars().all()
        assert len(gens) == 2, "one Generation row per topic, not per submit"
        for gen in gens:
            assert (gen.elevenlabs_credits_used or 0) == 0  # free TTS
            assert (gen.runway_credits_used or 0) == 0  # stock scenes
            rows = (
                await session.execute(
                    select(CostLedger).where(CostLedger.generation_id == gen.id)
                )
            ).scalars().all()
            assert {r.provider for r in rows} == {"runway", "elevenlabs"}
            assert len(rows) == 2, "one ledger row per provider, not per submit"

        # Retry path: re-recording the same costs for the same generation
        # must upsert, never add rows (Gate 5 mechanism, asserted here
        # on the job's real rows).
        gen0 = gens[0]
        before = (
            await session.execute(
                select(CostLedger).where(CostLedger.generation_id == gen0.id)
            )
        ).scalars().all()
        assert len(before) == 2
        # Retry path: re-recording the SAME costs (same generation,
        # provider AND resource — the upsert key) must upsert, never
        # add rows (Gate 5 mechanism, asserted here on the job's real
        # rows). The resource string is read back from the worker's
        # own row, not guessed.
        runway_row = next(r for r in before if r.provider == "runway")
        await record_costs(
            session,
            generation=gen0,
            provider="runway",
            resource=runway_row.resource,
            credits_planned=0.0,
            cost_usd_planned=0.0,
            credits_actual=0.0,
            cost_usd_actual=0.0,
        )
        await session.commit()
        after = (
            await session.execute(
                select(CostLedger).where(CostLedger.generation_id == gen0.id)
            )
        ).scalars().all()
        assert len(after) == len(before) == 2
