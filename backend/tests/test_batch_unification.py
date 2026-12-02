"""Gate 4 — batch unification (Phase 1, task 1.4).

Proves the three pre-Gate-4 batch systems are now ONE DB-backed
implementation (BatchJob row + one Generation row per video):
  * POST /api/batch/generate keeps partial results after a mid-batch
    failure and reports them honestly;
  * a batch where every video fails reports "failed", not "done";
  * double-submit with the same Idempotency-Key creates one job;
  * a killed batch (processing, 1 of 3 done) reports total=3, never
    looks complete, and startup recovery marks it failed;
  * POST /api/generate/batch (advanced, in-memory before Gate 4) and
    POST /api/generate/video/batch (Generation rows only, total =
    attempted before Gate 4) now write the same durable BatchJob rows,
    and the in-memory BATCH_JOBS dict is deleted outright (separate
    Gate 4 deletion commit);
  * /video/free acquires the render slot BEFORE burning TTS, and a
    second concurrent request gets 429 + Retry-After without any TTS.

All tests use scratch DBs and mocks only — no network, no paid calls.
The pipeline functions that would render real video (fetch_scene_clips,
assemble_video, generate_voice) are mocked; the pure planners
(parse_script / build_scene_plan) run for real.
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

# Gate 2: app modules fail fast without these dummy values.
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from database import Base, get_db  # noqa: E402
from models import BatchJob, Generation, User  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch DB + session factory + owner/other user ids (Gate 2 pattern)."""
    import asyncio

    db_path = tmp_path / "gate4_batch.db"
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
            other = User(email="other@example.test", password_hash="hash", plan="pro")
            session.add_all([owner, other])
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


@pytest.fixture(autouse=True)
def render_env(monkeypatch):
    monkeypatch.setenv("ENABLE_SERVER_VIDEO_RENDERING", "true")
    monkeypatch.setenv("VIDEO_RENDER_ALLOWED_USER_EMAIL", OWNER_EMAIL)
    monkeypatch.setenv("MAX_CONCURRENT_VIDEO_RENDERS", "1")
    monkeypatch.setenv("MAX_VIDEO_DURATION_SECONDS", "35")
    monkeypatch.setenv("MAX_VIDEO_RENDER_SECONDS", "30")
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    from utils.render_guard import reset_render_guard_for_tests

    reset_render_guard_for_tests()
    yield
    reset_render_guard_for_tests()


def _app_with_router(router, override_get_db, user_id, prefix=""):
    """Minimal app with one router + stub owner user + scratch DB."""
    from auth import get_current_user

    app = FastAPI()
    app.include_router(router, prefix=prefix)

    async def override_user():
        return SimpleNamespace(
            id=user_id,
            email=OWNER_EMAIL,
            plan="pro",
            usage_count=0,
            custom_limit=None,
            voice_learned=False,
            voice_profile=None,
            niche_tags=None,
            successful_generations_count=0,
        )

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_get_db
    return app


async def _batch_row(session_factory, batch_id):
    async with session_factory() as session:
        row = (
            await session.execute(select(BatchJob).where(BatchJob.id == batch_id))
        ).scalar_one_or_none()
        if row is None:
            return None
        return {
            "status": row.status,
            "total": row.total_videos,
            "completed": row.completed_videos,
            "failed": row.failed_videos,
            "error": row.error_message,
            "completed_at": row.completed_at,
        }


async def _generations_for_batch(session_factory, batch_id):
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(Generation)
                .where(Generation.batch_id == batch_id)
                .order_by(Generation.id)
            )
        ).scalars().all()
        return [
            {
                "status": r.status,
                "topic": r.topic,
                "video_file": r.video_file,
                "error": r.error_message,
            }
            for r in rows
        ]


# ── /api/batch/generate (the unified implementation) ──────────────────────────

@pytest.mark.asyncio
async def test_partial_results_kept_after_mid_batch_failure(
    scratch_db, monkeypatch
):
    """Topics 1 and 3 succeed, topic 2 fails: both successes stay in the
    DB, the failure is recorded honestly, batch ends 'done' 2/1."""
    from routes.batch_generation import router as batch_router
    import routes.batch_generation as batch_mod

    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setattr(batch_mod, "AsyncSessionLocal", session_factory)

    app = _app_with_router(batch_router, override_get_db, owner_id)
    fetch_calls = {"n": 0}

    async def fake_fetch(scenes, run_id, mode=None, runway_model=None):
        fetch_calls["n"] += 1
        if fetch_calls["n"] == 2:
            raise RuntimeError("clip fetch boom")
        return []

    with patch.object(batch_mod, "generate_voice", return_value=SimpleNamespace(audio_file=None)), \
         patch.object(batch_mod, "fetch_scene_clips", new_callable=AsyncMock) as mock_fetch, \
         patch.object(batch_mod, "assemble_video", return_value={"video_path": "run1/x.mp4", "thumbnail_path": "run1/t.jpg"}):
        mock_fetch.side_effect = fake_fetch
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/batch/generate",
                json={"topics": ["alpha test", "beta test", "gamma test"], "niche": "fitness"},
            )
        assert resp.status_code == 200, resp.text
        batch_id = resp.json()["batch_id"]

        resp = client.get(f"/api/batch/{batch_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "done"
    assert body["total"] == 3
    assert body["completed"] == 2
    assert body["failed"] == 1
    assert body["progress_pct"] == 100.0

    videos = await _generations_for_batch(session_factory, batch_id)
    assert len(videos) == 3
    assert videos[0]["status"] == "success" and videos[0]["video_file"] == "run1/x.mp4"
    assert videos[1]["status"] == "failed" and "clip fetch boom" in (videos[1]["error"] or "")
    assert videos[2]["status"] == "success" and videos[2]["video_file"] == "run1/x.mp4"

    batch = await _batch_row(session_factory, batch_id)
    assert batch["completed"] == 2 and batch["failed"] == 1
    assert batch["completed_at"] is not None


@pytest.mark.asyncio
async def test_all_failed_batch_reports_failed_not_done(scratch_db, monkeypatch):
    """A batch where every video fails must not look complete."""
    from routes.batch_generation import router as batch_router
    import routes.batch_generation as batch_mod

    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setattr(batch_mod, "AsyncSessionLocal", session_factory)

    app = _app_with_router(batch_router, override_get_db, owner_id)
    with patch.object(batch_mod, "generate_voice", return_value=SimpleNamespace(audio_file=None)), \
         patch.object(batch_mod, "fetch_scene_clips", new_callable=AsyncMock, side_effect=RuntimeError("no clips")), \
         patch.object(batch_mod, "assemble_video", return_value={"video_path": "run1/x.mp4"}):
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/batch/generate",
                json={"topics": ["one", "two"], "niche": "fitness"},
            )
        assert resp.status_code == 200, resp.text
        batch_id = resp.json()["batch_id"]
        resp = client.get(f"/api/batch/{batch_id}")
    body = resp.json()
    assert body["status"] == "failed"
    assert body["completed"] == 0
    assert body["failed"] == 2
    assert "All 2 videos in this batch failed" in (body["error"] or "")


@pytest.mark.asyncio
async def test_double_submit_with_same_idempotency_key_creates_one_job(
    scratch_db, monkeypatch
):
    from routes.batch_generation import router as batch_router
    import routes.batch_generation as batch_mod

    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setattr(batch_mod, "AsyncSessionLocal", session_factory)

    app = _app_with_router(batch_router, override_get_db, owner_id)
    payload = {"topics": ["alpha test", "beta test"], "niche": "fitness"}
    headers = {"Idempotency-Key": "gate4-dedup-key"}
    with patch.object(batch_mod, "generate_voice", return_value=SimpleNamespace(audio_file=None)), \
         patch.object(batch_mod, "fetch_scene_clips", new_callable=AsyncMock, return_value=[]), \
         patch.object(batch_mod, "assemble_video", return_value={"video_path": "run1/x.mp4"}):
        with TestClient(app, raise_server_exceptions=False) as client:
            first = client.post("/api/batch/generate", json=payload, headers=headers)
            second = client.post("/api/batch/generate", json=payload, headers=headers)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["batch_id"] == second.json()["batch_id"]
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is True

    async with session_factory() as session:
        count = len(
            (await session.execute(select(BatchJob))).scalars().all()
        )
    assert count == 1


@pytest.mark.asyncio
async def test_killed_batch_reports_honestly_then_recovery_fails_it(
    scratch_db, monkeypatch
):
    """Seed a batch killed mid-flight (processing, 1 of 3 done): GET shows
    total=3 / completed=1 — never 1/1 'complete' — and startup recovery
    then marks it failed while the completed video stays 'success'."""
    import database
    from main import recover_orphaned_jobs
    from routes.batch_generation import router as batch_router

    override_get_db, session_factory, owner_id, _ = scratch_db
    async with session_factory() as session:
        session.add(
            BatchJob(
                id="batch_killed", user_id=owner_id, total_videos=3,
                completed_videos=1, failed_videos=0, status="processing",
                topics_json='["a", "b", "c"]',
            )
        )
        session.add(
            Generation(
                user_id=owner_id, input_type="video", input_content="a",
                status="success", video_file="run1/a.mp4",
                batch_id="batch_killed", topic="a",
            )
        )
        await session.commit()

    app = _app_with_router(batch_router, override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/batch/batch_killed")
    body = resp.json()
    assert body["status"] == "processing"
    assert body["total"] == 3
    assert body["completed"] == 1
    assert body["failed"] == 0
    assert body["progress_pct"] == 33.3

    # Simulate the restart: run the real startup recovery against the
    # scratch DB (recover_orphaned_jobs reads database.AsyncSessionLocal
    # at call time, so monkeypatching it points recovery at scratch).
    monkeypatch.setattr(database, "AsyncSessionLocal", session_factory)
    result = await recover_orphaned_jobs()
    assert "batch_killed" in result["batch_jobs"]

    batch = await _batch_row(session_factory, "batch_killed")
    assert batch["status"] == "failed"
    assert "Orphaned: server restarted" in (batch["error"] or "")
    assert batch["completed_at"] is not None
    videos = await _generations_for_batch(session_factory, "batch_killed")
    assert videos == [
        {"status": "success", "topic": "a", "video_file": "run1/a.mp4", "error": None}
    ]

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/batch/batch_killed")
    body = resp.json()
    assert body["status"] == "failed"
    assert body["total"] == 3
    assert body["completed"] == 1


# ── /api/generate/batch (advanced — in-memory before Gate 4) ─────────────────

@pytest.mark.asyncio
async def test_advanced_batch_is_now_db_backed(scratch_db, monkeypatch):
    """The advanced batch endpoint writes a BatchJob row + Generation
    rows, keeps the partial success when item 2 fails, and the old
    in-memory BATCH_JOBS dict no longer exists."""
    from routes.advanced_video import router as adv_router
    import routes.advanced_video as adv_mod

    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setattr(adv_mod, "AsyncSessionLocal", session_factory)

    app = _app_with_router(adv_router, override_get_db, owner_id)
    calls = {"n": 0}

    async def fake_fetch(scenes, run_id):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("advanced clip boom")
        return []

    with patch.object(adv_mod, "fetch_scene_clips", new_callable=AsyncMock) as mock_fetch, \
         patch.object(adv_mod, "assemble_video", return_value={"video_path": "run1/adv.mp4", "thumbnail_path": None}):
        mock_fetch.side_effect = fake_fetch
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/generate/batch",
                json={"items": [
                    {"script": "First script with enough words to plan scenes here", "duration_seconds": 12},
                    {"script": "Second script with enough words to plan scenes here", "duration_seconds": 12},
                ]},
            )
        assert resp.status_code == 200, resp.text
        job_id = resp.json()["job_id"]
        resp = client.get(f"/api/generate/batch/{job_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "done"
    assert body["total"] == 2
    assert body["completed"] == 1
    assert body["failed"] == 1
    assert body["progress_pct"] == 100.0

    videos = await _generations_for_batch(session_factory, job_id)
    assert len(videos) == 2
    assert videos[0]["status"] == "success"
    assert videos[1]["status"] == "failed"
    assert "advanced clip boom" in (videos[1]["error"] or "")

    # The in-memory implementation is deleted (separate Gate 4 deletion
    # commit): there is no BATCH_JOBS dict left to contradict the DB.
    import utils.batch_queue as batch_queue_mod

    assert not hasattr(batch_queue_mod, "BATCH_JOBS")
    assert not hasattr(batch_queue_mod, "create_job")
    assert not hasattr(batch_queue_mod, "run_job")


# ── /api/generate/video/batch (Generation rows only before Gate 4) ───────────

@pytest.mark.asyncio
async def test_video_batch_total_is_rows_in_batch_not_attempted(
    scratch_db, monkeypatch
):
    """The Video Studio batch now records its intended total up front:
    even with one video failed mid-batch, GET reports total=2 (rows in
    the batch), not total=1 (rows attempted)."""
    from routes.generate import router as gen_router
    import routes.generate as gen_mod

    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setattr(gen_mod, "AsyncSessionLocal", session_factory)

    app = _app_with_router(gen_router, override_get_db, owner_id, prefix="/api/generate")
    calls = {"n": 0}

    async def fake_fetch(scenes, run_id, mode=None, available_credits=None, runway_model=None, max_scenes=None):
        calls["n"] += 1
        return []

    def fake_assemble(scenes, run_id, audio_path=None):
        # Fail the second video's assemble so the batch is partial.
        if calls["n"] == 2:
            raise RuntimeError("assemble boom")
        return {"video_path": "run1/v.mp4", "thumbnail_path": None}

    with patch.object(gen_mod, "fetch_scene_clips", new_callable=AsyncMock) as mock_fetch, \
         patch.object(gen_mod, "assemble_video") as mock_assemble, \
         patch.object(gen_mod, "generate_youtube_metadata", new_callable=AsyncMock, return_value={}):
        mock_fetch.side_effect = fake_fetch
        mock_assemble.side_effect = fake_assemble
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/generate/video/batch",
                json={"topics": ["alpha test", "beta test"], "duration": 12, "style": "stock"},
            )
        assert resp.status_code == 200, resp.text
        batch_id = resp.json()["batch_id"]
        assert resp.json()["total_videos"] == 2
        resp = client.get(f"/api/generate/video/batch/{batch_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2
    assert body["completed"] == 1
    assert body["failed"] == 1
    assert body["status"] == "done"

    batch = await _batch_row(session_factory, batch_id)
    assert batch is not None
    assert batch["total"] == 2 and batch["completed"] == 1 and batch["failed"] == 1


# ── render slot before TTS (Gate 4, task 5) ──────────────────────────────────

@pytest.mark.asyncio
async def test_second_concurrent_render_gets_429_with_retry_after():
    from fastapi import HTTPException
    from utils.render_guard import acquire_render_slot, release_render_slot

    token = await acquire_render_slot()
    try:
        with pytest.raises(HTTPException) as exc:
            await acquire_render_slot()
    finally:
        await release_render_slot(token)
    assert exc.value.status_code == 429
    assert exc.value.headers.get("Retry-After") == "60"
    assert "retry" in exc.value.detail.lower()


@pytest.mark.asyncio
async def test_video_free_acquires_slot_before_burning_tts(
    scratch_db, monkeypatch, tmp_path
):
    """Order proof: with the slot already held, POST /video/free must
    429 WITHOUT calling TTS at all (before Gate 4 it burned TTS first).

    Gate 5: the second half of this test needs a LIVE /video/free call
    (dry_run:false honored), which is only possible with the
    VIDEO_GENERATION_DRY_RUN env brake OFF — the brake is
    non-overridable, so with it on the request would stay a dry-run
    and TTS would never burn. The brake is therefore disabled for the
    whole test; the first half (429 while the slot is held) passes
    either way."""
    from routes.generate import router as gen_router
    import routes.generate as gen_mod
    from utils.render_guard import acquire_render_slot, release_render_slot

    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setattr(gen_mod, "AsyncSessionLocal", session_factory)

    audio = tmp_path / "voice.mp3"
    audio.write_bytes(b"\x00" * 2000)
    video = tmp_path / "v.mp4"
    video.write_bytes(b"fake mp4")
    order: list[str] = []

    async def fake_acquire():
        order.append("slot")
        return await acquire_render_slot()

    def fake_tts(req):
        order.append("tts")
        return SimpleNamespace(audio_file=str(audio), provider="free")

    import routes.voice_gen as voice_gen_mod
    app = _app_with_router(gen_router, override_get_db, owner_id, prefix="/api/generate")
    # Hold the slot, then call: the endpoint must 429 before any TTS.
    token = await acquire_render_slot()
    try:
        with patch.object(gen_mod, "acquire_render_slot", side_effect=fake_acquire), \
             patch.object(voice_gen_mod, "generate_voice", side_effect=fake_tts), \
             patch.object(gen_mod, "fetch_scene_clips", new_callable=AsyncMock, return_value=[]), \
             patch.object(gen_mod, "assemble_video", return_value={"video_path": "run1/v.mp4"}):
            with TestClient(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    "/api/generate/video/free",
                    json={"script": "Hook line here. " + "Body value here. " * 20 + "CTA follow now.",
                          "duration_seconds": 10, "dry_run": False, "tts_provider": "free"},
                )
    finally:
        await release_render_slot(token)
    assert resp.status_code == 429
    assert resp.headers.get("Retry-After") == "60"
    assert order == ["slot"], order  # slot attempted, TTS never burned

    # Slot free: the same request now burns TTS only AFTER taking the slot.
    order.clear()
    with patch.object(gen_mod, "acquire_render_slot", side_effect=fake_acquire), \
         patch.object(voice_gen_mod, "generate_voice", side_effect=fake_tts), \
         patch.object(gen_mod, "fetch_scene_clips", new_callable=AsyncMock, return_value=[]), \
         patch.object(gen_mod, "assemble_video", return_value={"video_path": str(video), "thumbnail_path": None, "ffmpeg_error": None}), \
         patch.object(gen_mod, "_organize_run_assets", return_value=("v.mp4", None)), \
         patch.object(gen_mod, "generate_youtube_metadata", new_callable=AsyncMock, return_value={"title": "T"}):
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/generate/video/free",
                json={"script": "Hook line here. " + "Body value here. " * 20 + "CTA follow now.",
                      "duration_seconds": 10, "dry_run": False, "tts_provider": "free"},
            )
    assert resp.status_code == 200, resp.text
    assert order[0] == "slot" and "tts" in order
    assert order.index("slot") < order.index("tts")
