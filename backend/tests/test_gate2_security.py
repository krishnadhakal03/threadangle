"""Gate 2 (Phase 1, task 1.2) security tests — P0 security repairs.

Covers, with dummy values only (no real secrets, no paid calls, no network):
  * auth.verify_password None guard (Google-only login path -> 401, not 500)
  * JWT_SECRET / ENCRYPTION_KEY fail-fast at import (subprocess boot tests)
  * /api/auth/instagram/debug-pages is gone (404)
  * admin auth uses constant-time comparison + 5-failures/10-min IP throttle
  * thumbnail download enforces generation ownership (403 for another user)

Run: backend/venv/bin/python -m pytest tests/test_gate2_security.py -v
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

# Gate 2: auth.py / utils/encryption.py fail fast at import when JWT_SECRET /
# ENCRYPTION_KEY are unset, so this file sets dummy values before importing
# any app module.
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ENCRYPTION_KEY", "oVh1jVPegT55NXD44C49ygRAInnGDy4N6jFDMUC68_o=")

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from auth import verify_password  # noqa: E402
from database import Base, get_db  # noqa: E402
from models import Generation, User  # noqa: E402

DUMMY_FERNET_KEY = "oVh1jVPegT55NXD44C49ygRAInnGDy4N6jFDMUC68_o="
DUMMY_JWT_SECRET = "gate2-dummy-jwt-secret"
DUMMY_ADMIN_PASSWORD = "gate2-dummy-admin-password"


# ── verify_password None guard ───────────────────────────────────────────────

def test_verify_password_none_plain_returns_false():
    assert verify_password(None, "some-hash") is False


def test_verify_password_none_hash_returns_false():
    assert verify_password("password", None) is False


def test_verify_password_both_none_returns_false():
    assert verify_password(None, None) is False


def test_verify_password_wrong_password_returns_false():
    from auth import get_password_hash

    assert verify_password("wrong", get_password_hash("right")) is False


def test_verify_password_correct_password_returns_true():
    from auth import get_password_hash

    assert verify_password("right", get_password_hash("right")) is True


# ── Google-only login path: 401, not 500 ─────────────────────────────────────

@pytest.mark.asyncio
async def test_login_google_only_user_returns_401_not_500():
    """A user with password_hash=None (Google-only signup) must get a 401
    from /api/auth/login, not the AttributeError -> 500 that
    verify_password(None) used to raise."""
    from routes.auth import UserAuth, login

    google_only = SimpleNamespace(email="google-only@example.com", password_hash=None)
    fake_result = MagicMock()
    fake_result.scalar_one_or_none = MagicMock(return_value=google_only)
    fake_db = AsyncMock()
    fake_db.execute = AsyncMock(return_value=fake_result)

    with pytest.raises(HTTPException) as excinfo:
        await login(UserAuth(email="google-only@example.com", password="anything"), db=fake_db)
    assert excinfo.value.status_code == 401


# ── Boot tests (subprocess, scratch DB, proxy vars unset) ────────────────────

def _boot_env(tmp_path, jwt_secret, encryption_key):
    env = {k: v for k, v in os.environ.items()
           if k not in {"http_proxy", "https_proxy", "no_proxy", "NO_PROXY", "all_proxy", "ALL_PROXY"}}
    env["JWT_SECRET"] = jwt_secret
    env["ENCRYPTION_KEY"] = encryption_key
    # No Stripe keys: the payments router must stay disabled (Gate 1).
    env["STRIPE_SECRET_KEY"] = ""
    env["STRIPE_WEBHOOK_SECRET"] = ""
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp_path}/gate2_boot.db"
    env["ENVIRONMENT"] = "testing"
    return env


def _run_boot(tmp_path, jwt_secret, encryption_key):
    code = (
        "from fastapi.testclient import TestClient\n"
        "from main import app\n"
        "with TestClient(app, raise_server_exceptions=False) as client:\n"
        "    r = client.get('/api/health')\n"
        "    print('HEALTH', r.status_code, r.json())\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_DIR),
        env=_boot_env(tmp_path, jwt_secret, encryption_key),
        capture_output=True, text=True, timeout=120,
    )


def test_boot_with_dummy_secrets_serves_health_and_prints_no_secrets(tmp_path):
    result = _run_boot(tmp_path, DUMMY_JWT_SECRET, DUMMY_FERNET_KEY)
    assert result.returncode == 0, result.stderr[-2000:]
    assert "HEALTH 200 {'status': 'ok'}" in result.stdout
    # Logs check (acceptance A6): neither dummy secret value may appear in
    # any boot output.
    assert DUMMY_JWT_SECRET not in result.stdout
    assert DUMMY_JWT_SECRET not in result.stderr
    assert DUMMY_FERNET_KEY not in result.stdout
    assert DUMMY_FERNET_KEY not in result.stderr


def test_boot_without_jwt_secret_fails_fast(tmp_path):
    result = _run_boot(tmp_path, "", DUMMY_FERNET_KEY)
    assert result.returncode != 0
    assert "JWT_SECRET" in result.stderr
    # No secret value is ever printed, even in the failure path.
    assert DUMMY_FERNET_KEY not in result.stderr


def test_boot_without_encryption_key_fails_fast(tmp_path):
    result = _run_boot(tmp_path, DUMMY_JWT_SECRET, "")
    assert result.returncode != 0
    assert "ENCRYPTION_KEY" in result.stderr
    assert DUMMY_JWT_SECRET not in result.stderr


# ── debug-pages route is gone ────────────────────────────────────────────────

def test_debug_pages_returns_404(tmp_path):
    # No TestClient context manager: lifespan/startup (DB migrations) is not
    # needed to prove the route is gone, and must not touch the real DB.
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{tmp_path}/gate2_debug.db"
    from main import app

    client = TestClient(app, raise_server_exceptions=False)
    resp = client.get("/api/auth/instagram/debug-pages?token=x")
    assert resp.status_code == 404


# ── Scratch-DB helpers for admin + thumbnail tests ───────────────────────────

@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB with two users + one generation owned by `other`.
    Sync fixture (setup runs via asyncio.run) returning the get_db override,
    the session factory, and both user ids."""
    import asyncio

    db_path = tmp_path / "gate2.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            owner = User(email="owner@example.test", password_hash="hash", plan="free")
            other = User(email="other@example.test", password_hash="hash", plan="free")
            session.add_all([owner, other])
            await session.commit()
            await session.refresh(owner)
            await session.refresh(other)
            gen = Generation(
                user_id=other.id, input_type="video", status="success",
                video_file="run1/clip.mp4", video_thumbnail="run1/thumb.png",
            )
            session.add(gen)
            await session.commit()
            return owner.id, other.id

    owner_id, other_id = asyncio.run(_setup())

    async def override_get_db():
        async with session_factory() as session:
            yield session

    yield override_get_db, session_factory, owner_id, other_id
    asyncio.run(engine.dispose())


# ── Admin: constant-time comparison + throttle ───────────────────────────────

def test_admin_wrong_password_throttled_after_five_failures(scratch_db, monkeypatch):
    from routes import admin as admin_module
    from routes.admin import router as admin_router

    override_get_db, _, _, _ = scratch_db
    monkeypatch.setenv("ADMIN_PASSWORD", DUMMY_ADMIN_PASSWORD)
    monkeypatch.setattr(admin_module, "_admin_failures", {})

    app = FastAPI()
    app.include_router(admin_router, prefix="/api/admin")
    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app, raise_server_exceptions=False) as client:
        for _ in range(5):
            resp = client.get("/api/admin/stats", headers={"X-Admin-Password": "wrong"})
            assert resp.status_code == 401
        # 6th attempt from the same IP is throttled.
        resp = client.get("/api/admin/stats", headers={"X-Admin-Password": "wrong"})
        assert resp.status_code == 429


def test_admin_correct_password_still_works(scratch_db, monkeypatch):
    from routes import admin as admin_module
    from routes.admin import router as admin_router

    override_get_db, _, _, _ = scratch_db
    monkeypatch.setenv("ADMIN_PASSWORD", DUMMY_ADMIN_PASSWORD)
    monkeypatch.setattr(admin_module, "_admin_failures", {})

    app = FastAPI()
    app.include_router(admin_router, prefix="/api/admin")
    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/admin/stats", headers={"X-Admin-Password": DUMMY_ADMIN_PASSWORD})
        assert resp.status_code == 200
        assert resp.json()["overview"]["total_users"] == 2


def test_admin_no_password_configured_fails_closed(scratch_db, monkeypatch):
    from routes import admin as admin_module
    from routes.admin import router as admin_router

    override_get_db, _, _, _ = scratch_db
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    monkeypatch.setattr(admin_module, "_admin_failures", {})

    app = FastAPI()
    app.include_router(admin_router, prefix="/api/admin")
    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/admin/stats", headers={"X-Admin-Password": "anything"})
        assert resp.status_code == 401


# ── Thumbnail ownership ──────────────────────────────────────────────────────

@pytest.fixture
def thumb_file(tmp_path):
    """A thumbnail file in the real generated_videos/thumbnails dir, removed
    afterwards. The endpoint resolves its path from its own __file__."""
    thumb_dir = BACKEND_DIR / "generated_videos" / "thumbnails"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    path = thumb_dir / "gate2_test_thumb.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    yield "gate2_test_thumb.png"
    path.unlink(missing_ok=True)


def _thumb_app(override_get_db, user):
    from auth import get_current_user
    from routes.advanced_video import router as adv_router

    app = FastAPI()
    app.include_router(adv_router)

    async def override_user():
        return SimpleNamespace(id=user, email=f"user{user}@example.test")

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_get_db
    return app


@pytest.mark.asyncio
async def test_thumbnail_of_another_users_generation_returns_403(scratch_db, thumb_file):
    override_get_db, session_factory, owner_id, other_id = scratch_db
    # Point the other user's generation row at this file (bare-name match).
    async with session_factory() as session:
        from sqlalchemy import select

        result = await session.execute(select(Generation).where(Generation.user_id == other_id))
        gen = result.scalar_one()
        gen.video_thumbnail = thumb_file
        await session.commit()

    app = _thumb_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(f"/api/generate/thumbnail/download/{thumb_file}")
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_thumbnail_of_own_generation_returns_200(scratch_db, thumb_file):
    override_get_db, session_factory, owner_id, other_id = scratch_db
    async with session_factory() as session:
        from sqlalchemy import select

        result = await session.execute(select(Generation).where(Generation.user_id == other_id))
        gen = result.scalar_one()
        gen.video_thumbnail = thumb_file
        await session.commit()

    app = _thumb_app(override_get_db, other_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(f"/api/generate/thumbnail/download/{thumb_file}")
    assert resp.status_code == 200


def test_thumbnail_with_no_generation_row_still_served(scratch_db, thumb_file):
    """Standalone thumbnails from POST /thumbnail have no Generation row;
    they stay downloadable by an authenticated full-access user."""
    override_get_db, _, owner_id, _ = scratch_db
    app = _thumb_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get(f"/api/generate/thumbnail/download/{thumb_file}")
    assert resp.status_code == 200


def test_thumbnail_missing_file_returns_404(scratch_db):
    override_get_db, _, owner_id, _ = scratch_db
    app = _thumb_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/generate/thumbnail/download/does-not-exist.png")
    assert resp.status_code == 404
