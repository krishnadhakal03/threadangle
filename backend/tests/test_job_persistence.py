"""Gate 4 — durable job persistence + recovery (Phase 1, task 1.4;
acceptance A4 + the jobs-API parts of A9/A10-adjacent checks).

Covers:
  * 0002_job_persistence.sql applies to a snapshot copy (user_version
    1 -> 2), re-running is a no-op, and the new columns are usable
    through the ORM with zero "no such column";
  * progress written to the DB survives an app restart (seeded progress
    is still readable via GET /api/jobs/{id} after a real boot);
  * startup recovery: queued + processing Generation rows and
    non-terminal BatchJob rows become failed with an honest reason, while
    terminal rows and already-completed videos are untouched;
  * GET /api/jobs/{id} returns persisted state and never a fabricated
    percentage (a queued job with no progress reports percent null);
  * DELETE /api/jobs/{id} cancels a queued job, and returns 409 for an
    in-flight or already-terminal job, 404 for another user's job.

All tests use scratch DBs only. The live backend/threadangle.db is never
touched; the snapshot test copies the Phase 0 backup file, and the boot
test points DATABASE_URL at a scratch copy.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Gate 2: auth.py / utils/encryption.py fail fast at import when JWT_SECRET /
# ENCRYPTION_KEY are unset, so tests that import app modules set dummies.
# (Freshly generated test-only values; never real secrets.)
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from database import Base, get_db  # noqa: E402
from models import BatchJob, Generation, User  # noqa: E402

SNAPSHOT = (
    Path.home()
    / "workspace"
    / "threadangle-plan"
    / "phase1-backups"
    / "threadangle.db.baseline-20261201"
)
MIGRATIONS_DIR = BACKEND_DIR / "migrations"
ORPHANED = "Orphaned: server restarted during generation. Please re-submit."


# ── helpers ─────────────────────────────────────────────────────────────────

def _user_version(db_path: Path) -> int:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _row(db_path: Path, sql: str, args=()):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return conn.execute(sql, args).fetchone()
    finally:
        conn.close()


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all, so it has the Gate 4 columns) with
    two users. Yields the get_db override, the session factory, and the
    user ids. Mirrors the Gate 2 scratch_db fixture."""
    import asyncio

    db_path = tmp_path / "gate4.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            owner = User(email="owner@example.test", password_hash="hash", plan="pro")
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


def _jobs_app(override_get_db, user_id, email="owner@example.test"):
    from auth import get_current_user
    from routes.jobs import router as jobs_router

    app = FastAPI()
    app.include_router(jobs_router)

    async def override_user():
        return SimpleNamespace(id=user_id, email=email)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_get_db
    return app


async def _seed_job(session_factory, **kwargs):
    """Insert one Generation or BatchJob row; returns its id."""
    kind = kwargs.pop("kind", "generation")
    async with session_factory() as session:
        if kind == "batch":
            row = BatchJob(**kwargs)
        else:
            row = Generation(**kwargs)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return row.id


# ── 0002 migration ───────────────────────────────────────────────────────────

def test_0002_applies_to_snapshot_copy_version_1_to_2(tmp_path):
    """0002 + 0003 + 0004 + 0005 apply on top of 0001 (1 -> 5), re-run is a
    no-op, and the new columns/tables are usable through the ORM with
    zero 'no such column' / 'no such table'. (Gate 5: the chain gained
    0003_cost_ledger.sql, so the version after the real migrations
    dir runs was 3, not 2. Gate 1 (Phase 2) appended
    0004_phase2_creative.sql, so it was 4 then. Phase 3 Gate 1 appended
    0005_phase2_followups.sql, so it is 5 now.)"""
    from migrations.runner import run_migrations

    if not SNAPSHOT.exists():
        pytest.skip(f"baseline snapshot not present on this machine: {SNAPSHOT}")
    db_path = tmp_path / "snap.db"
    shutil.copyfile(SNAPSHOT, db_path)

    # Apply 0001 alone first (temp migrations dir with only 0001).
    mig_0001 = tmp_path / "mig1"
    mig_0001.mkdir()
    shutil.copyfile(MIGRATIONS_DIR / "0001_baseline.sql", mig_0001 / "0001_baseline.sql")
    first = run_migrations(db_path, mig_0001)
    assert first["current_version"] == 1
    assert _user_version(db_path) == 1

    # Now the real migrations dir: 0002–0008 apply.
    second = run_migrations(db_path)
    assert second["applied"] == [
        "0002_job_persistence.sql",
        "0003_cost_ledger.sql",
        "0004_phase2_creative.sql",
        "0005_phase2_followups.sql",
        "0006_benchmark_runs.sql",
        "0007_phase4_quality.sql",
        "0008_phase4_reliability.sql",
        "0009_phase4_quality.sql",
    ]
    assert second["previous_version"] == 1
    assert second["current_version"] == 9
    assert _user_version(db_path) == 9

    third = run_migrations(db_path)
    assert third["applied"] == []
    assert third["current_version"] == 9

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        gen_cols = {r[1] for r in conn.execute("PRAGMA table_info(generations)")}
        assert {"progress_json", "current_stage"} <= gen_cols
        job_cols = {r[1] for r in conn.execute("PRAGMA table_info(batch_jobs)")}
        assert "idempotency_key" in job_cols
        indexes = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        assert "ix_batch_jobs_user_idempotency" in indexes
    finally:
        conn.close()

    # ORM write + read through the new columns (zero "no such column").
    engine = create_engine(f"sqlite:///{db_path}")
    Session = sessionmaker(bind=engine)
    with Session() as session:
        user = User(email="gate4@example.com", password_hash="x", plan="free")
        session.add(user)
        session.flush()
        gen = Generation(
            user_id=user.id,
            input_type="video",
            input_content="chair stand test",
            status="processing",
            progress_json=json.dumps(
                {"percent": 35, "message": "Rendering scene 2 of 5...", "step": "runway"}
            ),
            current_stage="runway",
        )
        session.add(gen)
        job = BatchJob(
            id="batch_gate4",
            user_id=user.id,
            total_videos=2,
            status="queued",
            idempotency_key="key-1",
        )
        session.add(job)
        session.commit()
        assert (
            session.query(Generation)
            .filter_by(id=gen.id)
            .one()
            .progress_json
        ) == json.dumps(
            {"percent": 35, "message": "Rendering scene 2 of 5...", "step": "runway"}
        )
        assert (
            session.query(BatchJob).filter_by(id="batch_gate4").one().idempotency_key
            == "key-1"
        )
        # The unique index rejects a second row with the same
        # (user_id, idempotency_key) but allows two rows with no key.
        from sqlalchemy.exc import IntegrityError

        session.add(
            BatchJob(
                id="batch_gate4_dup",
                user_id=user.id,
                total_videos=1,
                status="queued",
                idempotency_key="key-1",
            )
        )
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
        session.add(
            BatchJob(id="batch_nokey_1", user_id=user.id, total_videos=1, status="queued")
        )
        session.add(
            BatchJob(id="batch_nokey_2", user_id=user.id, total_videos=1, status="queued")
        )
        session.commit()
    engine.dispose()


# ── startup recovery + progress survives a restart (real boot) ───────────────

def _seed_restart_db(db_path: Path) -> dict:
    """Seed a scratch DB with the jobs a restart must recover, plus the
    terminal rows it must NOT touch. Built with create_all (so it is at
    user_version 0, like the live DB before its first post-Gate-3 boot)."""
    from auth import get_password_hash

    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        user = User(
            email="gate4@example.com",
            password_hash=get_password_hash("test-password"),
            plan="pro",
        )
        session.add(user)
        session.flush()
        uid = user.id
        progress = json.dumps(
            {
                "percent": 35,
                "message": "Rendering scene 2 of 5...",
                "step": "runway",
                "updated_at": "2026-12-02T00:00:00",
            }
        )
        g_processing = Generation(
            user_id=uid, input_type="video", input_content="mid-render",
            status="processing", progress_json=progress, current_stage="runway",
        )
        g_queued = Generation(
            user_id=uid, input_type="video", input_content="never started",
            status="queued",
            progress_json=json.dumps(
                {"percent": 0, "message": "Queued — waiting to start.", "step": "queued"}
            ),
            current_stage="queued",
        )
        g_success = Generation(
            user_id=uid, input_type="video", input_content="done",
            status="success", video_file="run1/clip.mp4",
        )
        g_failed = Generation(
            user_id=uid, input_type="video", input_content="already failed",
            status="failed", error_message="boom",
        )
        session.add_all([g_processing, g_queued, g_success, g_failed])
        session.flush()
        # A batch killed mid-flight: 1 of 3 videos done, batch processing.
        b_processing = BatchJob(
            id="batch_midflight", user_id=uid, total_videos=3,
            completed_videos=1, failed_videos=0, status="processing",
            niche="fitness", topics_json='["a", "b", "c"]',
        )
        b_queued = BatchJob(
            id="batch_never_started", user_id=uid, total_videos=2,
            status="queued", niche="fitness", topics_json='["a", "b"]',
        )
        b_done = BatchJob(
            id="batch_done", user_id=uid, total_videos=1,
            completed_videos=1, status="done", niche="fitness",
            topics_json='["a"]',
        )
        session.add_all([b_processing, b_queued, b_done])
        session.flush()
        g_child = Generation(
            user_id=uid, input_type="video", input_content="a",
            status="success", video_file="run1/a.mp4",
            batch_id="batch_midflight", topic="a",
        )
        session.add(g_child)
        session.commit()
        ids = {
            "user_id": uid,
            "g_processing": g_processing.id,
            "g_queued": g_queued.id,
            "g_success": g_success.id,
            "g_failed": g_failed.id,
            "g_child": g_child.id,
        }
    engine.dispose()
    return ids


def _boot_env(db_path: Path) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"http_proxy", "https_proxy", "no_proxy", "NO_PROXY", "all_proxy", "ALL_PROXY"}
    }
    env["JWT_SECRET"] = "test-dummy-secret-for-local-only"
    env["ENCRYPTION_KEY"] = "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
    env["STRIPE_SECRET_KEY"] = ""
    env["STRIPE_WEBHOOK_SECRET"] = ""
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    env["ENVIRONMENT"] = "testing"
    return env


def test_progress_survives_restart_and_orphans_recovered(tmp_path):
    """A4: seed progress + orphaned rows, boot the real app (which runs
    the migrations and startup recovery), then read everything back —
    from the DB directly and through GET /api/jobs/{id}."""
    db_path = tmp_path / "restart.db"
    ids = _seed_restart_db(db_path)
    assert _user_version(db_path) == 0

    code = (
        "import json\n"
        "from fastapi.testclient import TestClient\n"
        "from auth import create_access_token\n"
        "from main import app\n"
        f"token = create_access_token({{'sub': 'gate4@example.com'}})\n"
        "h = {'Authorization': f'Bearer {token}'}\n"
        "with TestClient(app, raise_server_exceptions=False) as client:\n"
        "    r = client.get('/api/health')\n"
        "    print('HEALTH', r.status_code, r.json())\n"
        f"    g = client.get('/api/jobs/{ids['g_processing']}', headers=h)\n"
        "    print('JOB_GEN', g.status_code, json.dumps(g.json()))\n"
        "    b = client.get('/api/jobs/batch_midflight', headers=h)\n"
        "    print('JOB_BATCH', b.status_code, json.dumps(b.json()))\n"
        "    routes = sorted({getattr(r, 'path', '') for r in app.routes})\n"
        "    print('HAS_JOBS_GET', '/api/jobs/{job_id}' in routes)\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_DIR),
        env=_boot_env(db_path),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert "HEALTH 200 {'status': 'ok'}" in result.stdout, result.stdout
    assert "HAS_JOBS_GET True" in result.stdout
    # Migrations ran on boot (0 -> 9: 0001–0009).
    assert _user_version(db_path) == 9

    # Orphaned Generation rows are failed with the honest reason; the
    # persisted progress payload is intact.
    assert _row(
        db_path, "SELECT status, error_message FROM generations WHERE id=?",
        (ids["g_processing"],),
    ) == ("failed", ORPHANED)
    assert _row(
        db_path, "SELECT status, error_message FROM generations WHERE id=?",
        (ids["g_queued"],),
    ) == ("failed", ORPHANED)
    assert json.loads(
        _row(
            db_path, "SELECT progress_json FROM generations WHERE id=?",
            (ids["g_processing"],),
        )[0]
    )["percent"] == 35
    assert _row(
        db_path, "SELECT current_stage FROM generations WHERE id=?",
        (ids["g_processing"],),
    )[0] == "runway"
    # Terminal rows untouched.
    assert _row(
        db_path, "SELECT status FROM generations WHERE id=?", (ids["g_success"],)
    )[0] == "success"
    assert _row(
        db_path, "SELECT status, error_message FROM generations WHERE id=?",
        (ids["g_failed"],),
    ) == ("failed", "boom")
    # The completed child video of the killed batch is untouched.
    assert _row(
        db_path, "SELECT status, video_file FROM generations WHERE id=?",
        (ids["g_child"],),
    ) == ("success", "run1/a.mp4")
    # Orphaned batches are failed with the reason + completed_at stamped.
    for batch_id in ("batch_midflight", "batch_never_started"):
        status, error, completed_at, completed, total = _row(
            db_path,
            "SELECT status, error_message, completed_at, completed_videos, "
            "total_videos FROM batch_jobs WHERE id=?",
            (batch_id,),
        )
        assert status == "failed", batch_id
        assert error == ORPHANED, batch_id
        assert completed_at is not None, batch_id
    # The killed batch keeps its honest counts (1 of 3 done).
    assert _row(
        db_path,
        "SELECT completed_videos, total_videos FROM batch_jobs WHERE id='batch_midflight'",
    ) == (1, 3)
    assert _row(
        db_path, "SELECT status FROM batch_jobs WHERE id='batch_done'",
    )[0] == "done"

    # GET /api/jobs/{id} through the booted app: the recovered generation
    # reports failed + the persisted 35% progress (never a fabricated
    # number), and the killed batch reports total=3, completed=1.
    def _printed_json(prefix: str) -> tuple[int, dict]:
        line = next(
            line for line in result.stdout.splitlines()
            if line.startswith(prefix + " ")
        )
        _, status, payload = line.split(" ", 2)
        return int(status), json.loads(payload)

    gen_status, job_gen = _printed_json("JOB_GEN")
    assert gen_status == 200
    assert job_gen["status"] == "failed"
    assert job_gen["percent"] == 35
    assert job_gen["stage"] == "error"
    assert job_gen["error"] == ORPHANED
    batch_status, job_batch = _printed_json("JOB_BATCH")
    assert batch_status == 200
    assert job_batch["status"] == "failed"
    assert job_batch["total"] == 3
    assert job_batch["completed"] == 1
    assert job_batch["failed"] == 0
    assert job_batch["percent"] == 33.3


# ── GET /api/jobs/{id} ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_job_generation_returns_persisted_progress(scratch_db):
    override_get_db, session_factory, owner_id, _ = scratch_db
    gen_id = await _seed_job(
        session_factory,
        user_id=owner_id, input_type="video", input_content="x",
        status="processing",
        progress_json=json.dumps(
            {"percent": 42, "message": "Rendering scene 2 of 5...", "step": "runway"}
        ),
        current_stage="runway",
    )
    app = _jobs_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(f"/api/jobs/{gen_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "generation"
    assert body["status"] == "processing"
    assert body["percent"] == 42
    assert body["stage"] == "runway"
    assert body["message"] == "Rendering scene 2 of 5..."


@pytest.mark.asyncio
async def test_get_job_never_fabricates_a_percentage(scratch_db):
    """A queued job that never reported progress reports percent null —
    not a made-up 'Processing... 5%'."""
    override_get_db, session_factory, owner_id, _ = scratch_db
    gen_id = await _seed_job(
        session_factory,
        user_id=owner_id, input_type="video", input_content="x",
        status="queued",
    )
    app = _jobs_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(f"/api/jobs/{gen_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["percent"] is None
    assert body["status"] == "queued"
    assert "no progress reported yet" in body["message"]


@pytest.mark.asyncio
async def test_get_job_batch_derives_percent_from_rows(scratch_db):
    override_get_db, session_factory, owner_id, _ = scratch_db
    async with session_factory() as session:
        session.add(
            BatchJob(
                id="batch_x", user_id=owner_id, total_videos=4,
                completed_videos=1, failed_videos=1, status="processing",
                topics_json='["a", "b", "c", "d"]',
            )
        )
        session.add_all(
            [
                Generation(user_id=owner_id, input_type="video", input_content="a",
                           status="success", batch_id="batch_x", topic="a"),
                Generation(user_id=owner_id, input_type="video", input_content="b",
                           status="failed", batch_id="batch_x", topic="b",
                           error_message="boom"),
            ]
        )
        await session.commit()
    app = _jobs_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/jobs/batch_x")
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "batch"
    assert body["total"] == 4
    assert body["completed"] == 1
    assert body["failed"] == 1
    assert body["percent"] == 50.0


@pytest.mark.asyncio
async def test_get_job_other_users_job_is_404(scratch_db):
    override_get_db, session_factory, owner_id, other_id = scratch_db
    gen_id = await _seed_job(
        session_factory,
        user_id=other_id, input_type="video", input_content="x",
        status="processing",
    )
    app = _jobs_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.get(f"/api/jobs/{gen_id}").status_code == 404
        assert client.get("/api/jobs/does-not-exist").status_code == 404


# ── DELETE /api/jobs/{id} ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_delete_cancels_queued_generation(scratch_db):
    override_get_db, session_factory, owner_id, _ = scratch_db
    gen_id = await _seed_job(
        session_factory,
        user_id=owner_id, input_type="video", input_content="x",
        status="queued",
    )
    app = _jobs_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.delete(f"/api/jobs/{gen_id}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"
    async with session_factory() as session:
        row = (
            await session.execute(select(Generation).where(Generation.id == gen_id))
        ).scalar_one()
        assert row.status == "cancelled"
        assert "Cancelled by the user" in (row.error_message or "")


@pytest.mark.asyncio
async def test_delete_cancels_queued_batch(scratch_db):
    override_get_db, session_factory, owner_id, _ = scratch_db
    await _seed_job(
        session_factory, kind="batch", id="batch_q", user_id=owner_id,
        total_videos=3, status="queued", topics_json='["a", "b", "c"]',
    )
    app = _jobs_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.delete("/api/jobs/batch_q")
    assert resp.status_code == 200
    assert resp.json()["kind"] == "batch"
    async with session_factory() as session:
        row = (
            await session.execute(select(BatchJob).where(BatchJob.id == "batch_q"))
        ).scalar_one()
        assert row.status == "cancelled"
        assert row.completed_at is not None


@pytest.mark.asyncio
async def test_delete_in_flight_job_returns_409(scratch_db):
    override_get_db, session_factory, owner_id, _ = scratch_db
    gen_id = await _seed_job(
        session_factory,
        user_id=owner_id, input_type="video", input_content="x",
        status="processing",
    )
    await _seed_job(
        session_factory, kind="batch", id="batch_p", user_id=owner_id,
        total_videos=2, status="processing", topics_json='["a", "b"]',
    )
    app = _jobs_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.delete(f"/api/jobs/{gen_id}")
        assert resp.status_code == 409
        assert "processing" in resp.json()["detail"]
        resp = client.delete("/api/jobs/batch_p")
        assert resp.status_code == 409


@pytest.mark.asyncio
async def test_delete_terminal_job_returns_409(scratch_db):
    override_get_db, session_factory, owner_id, _ = scratch_db
    gen_id = await _seed_job(
        session_factory,
        user_id=owner_id, input_type="video", input_content="x",
        status="success",
    )
    app = _jobs_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.delete(f"/api/jobs/{gen_id}")
        assert resp.status_code == 409
        assert "success" in resp.json()["detail"]
