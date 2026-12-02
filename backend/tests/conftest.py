"""Gate 6 — shared test fixtures for the ThreadAngle backend suite.

Why this file exists (readiness report §4 task 1.6, §5):
the suite had NO conftest.py, so every test file set its own dummy
secrets (Gate 1/2 precedent), `tests/test_features.py` errored on a
missing `client` fixture (7 errors), and two files reached for the live
DB / the real network.

What it provides:
  * Dummy JWT_SECRET / ENCRYPTION_KEY (and dummy provider keys) set at
    import time, BEFORE any app module is imported, so the Gate 2
    fail-fast never blocks the suite. Dummy values only — never real
    secrets, never read from the real backend/.env. (STRIPE keys are
    deliberately NOT set here: Gate 1 made the payments router load
    only when STRIPE_SECRET_KEY is configured, and the files that need
    the live payments path set their own dummy key, e.g. test_all.py.)
  * `test_db` / `client` / `auth_client` fixtures for
    tests/test_features.py: an isolated temp SQLite DB per test (never
    the live backend/threadangle.db), seeded with the test@example.com
    user the tests expect, with the app's get_db dependency overridden
    to that DB for the duration of the test (previous override, if any,
    is restored afterwards).
  * An autouse network guard: any test that attempts a real TCP
    connection to a non-loopback host FAILS loudly instead of calling
    a paid provider (or the public internet) for real. Tests must mock
    the provider (or mark the test with @pytest.mark.allow_network
    and record why). Loopback is allowed: TestClient/ASGITransport
    and local subprocess boots do not use real sockets.

No test in this suite needs the live DB, a real provider, or the
public internet. If a future test genuinely does, it must be marked
allow_network AND reported as such — never silently skipped.
"""

from __future__ import annotations

import os
import socket
from datetime import datetime, timedelta

import pytest

# ── Dummy secrets / provider keys (setdefault: a real .env still wins
# for values the suite does not fake, but the suite never needs real
# ones). Set BEFORE any app import — auth.py / utils/encryption.py
# raise at import when JWT_SECRET / ENCRYPTION_KEY are unset (Gate 2).
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "oVh1jVPegT55NXD44C49ygRAInnGDy4N6jFDMUC68_o="
)
os.environ.setdefault("ANTHROPIC_API_KEY", "test-key")
os.environ.setdefault("OPENAI_API_KEY", "test-key")
os.environ.setdefault("HF_TOKEN", "test-token")
os.environ.setdefault("RUNWAYML_API_KEY", "test-key")
os.environ.setdefault("ELEVENLABS_API_KEY", "test-key")
os.environ.setdefault("PEXELS_API_KEY", "test-key")
os.environ.setdefault("PIXABAY_API_KEY", "test-key")
os.environ.setdefault("GEMINI_API_KEY", "test-key")

_TEST_FERNET_KEY = "oVh1jVPegT55NXD44C49ygRAInnGDy4N6jFDMUC68_o="

_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


# ── Autouse network guard ─────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _gate6_no_real_network(request, monkeypatch):
    """Fail any test that opens a real TCP connection off this machine.

    Paid-provider calls (Claude / OpenAI / Runway / ElevenLabs / HF /
    Gemini / Pexels / Pixabay) and public-internet fetches must be
    mocked. A test that hits this guard is a test that would have spent
    money or depended on the network — fix it with a mock, do not
    weaken the guard. Opt out only with an explicit
    @pytest.mark.allow_network and a comment saying why.
    """
    if request.node.get_closest_marker("allow_network"):
        yield
        return

    real_connect = socket.socket.connect

    def guarded_connect(self, address, *args, **kwargs):
        host = address[0] if isinstance(address, tuple) else str(address)
        if str(host) in _LOOPBACK_HOSTS:
            return real_connect(self, address, *args, **kwargs)
        raise RuntimeError(
            "Gate 6 network guard: blocked a real network connection to "
            f"{host!r} — mock the provider call instead of calling it live."
        )

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    yield


# ── Isolated test DB + HTTP fixtures (for tests/test_features.py) ─────────

@pytest.fixture
def _features_db(tmp_path):
    """Fresh temp SQLite DB per test, with the user test_features.py
    expects. Returns (session_factory, owner_id). Never the live DB."""
    import asyncio
    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
    from sqlalchemy.orm import sessionmaker

    from auth import get_password_hash
    from database import Base
    from models import User

    db_path = tmp_path / "features.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            user = User(
                email="test@example.com",
                password_hash=get_password_hash("password123"),
                plan="free",
                # Seeded reset token so the verify/reset tests also work
                # standalone (not only when forgot-password ran first).
                reset_token="seeded-reset-token-gate6",
                reset_token_expiry=datetime.utcnow() + timedelta(hours=1),
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id

    owner_id = asyncio.run(_setup())
    yield session_factory, owner_id
    asyncio.run(engine.dispose())


@pytest.fixture
def test_db(_features_db):
    """Async session factory for the isolated test DB.

    Usage (as in tests/test_features.py):
        async with test_db() as session:
            result = await session.execute(select(User)...)
    """
    session_factory, _owner_id = _features_db
    return session_factory


@pytest.fixture
def _features_db_override(_features_db):
    """Point the app's get_db dependency at the isolated test DB for
    one test, restoring whatever override was there before (test_all.py
    installs its own override at import time)."""
    from database import get_db
    from main import app

    session_factory, _owner_id = _features_db

    async def override_get_db():
        async with session_factory() as session:
            yield session

    had_previous = get_db in app.dependency_overrides
    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_get_db
    yield
    if had_previous:
        app.dependency_overrides[get_db] = previous
    else:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture
async def client(_features_db_override):
    """httpx AsyncClient against the app with the isolated test DB."""
    from httpx import ASGITransport, AsyncClient

    from main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.fixture
async def auth_client(_features_db_override):
    """Like `client`, but authenticated as test@example.com (the seeded
    user), for the tests that need a logged-in user."""
    from httpx import ASGITransport, AsyncClient

    from auth import create_access_token
    from main import app

    token = create_access_token({"sub": "test@example.com"})
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {token}"},
    ) as ac:
        yield ac
