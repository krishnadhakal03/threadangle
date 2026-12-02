"""Gate 1 — creative hooks API tests (ThreadAngle 2.0 Phase 2).

Covers backend/routes/creative.py (hooks endpoints only):
  * dry-run POST: 5 hooks, dry_run True, ZERO Anthropic calls
    asserted (the generation function is patched to raise if called),
    no CostLedger row, no Generation anchor;
  * mocked-Claude POST: fixture hooks stored with scores, pick
    persists, picked hook returned by GET, cost ledgered as
    provider="anthropic" with actuals from the response usage;
  * parse failure: malformed model output → 400, no partial write
    (no HookSet, no Generation, no ledger row);
  * validation + ownership: empty topic 400, bad pick index 400,
    unknown id 404, another user's set 404, unauthenticated 401.

No test here calls a paid provider: the Claude call is mocked at
routes.creative.generate_hooks_with_claude, and the dry-run test
additionally patches anthropic.AsyncAnthropic so even an accidental
client construction would explode.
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
from models import CostLedger, Generation, HookSet, User  # noqa: E402
from utils.hook_engine import (  # noqa: E402
    HookParseError,
    generate_dry_run_hooks,
)

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
OTHER_EMAIL = "someone.else@example.com"
TOPIC = "chair-stand test"


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate1_hooks.db"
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


def _mocked_live_hooks():
    """Fixture live generation: dry-run templates re-used as the
    model's hooks (already scored) + a usage dict for the ledger."""
    hooks = generate_dry_run_hooks(TOPIC)
    return hooks, {"input_tokens": 400, "output_tokens": 250}


def _count(session_factory, model):
    async def _run():
        async with session_factory() as session:
            rows = (await session.execute(select(model))).scalars().all()
            return rows

    return asyncio.run(_run())


# ── Dry-run ─────────────────────────────────────────────────────────────────

def test_dry_run_returns_five_hooks_and_makes_zero_provider_calls(
    scratch_db, monkeypatch
):
    """Dry-run spends $0: the generation function is patched to raise
    if called, the engine's Anthropic client is patched the same way,
    and the DB must show no ledger row and no Generation anchor."""
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "routes.creative.generate_hooks_with_claude",
            new=AsyncMock(
                side_effect=AssertionError("Claude called in dry-run")
            ),
        ),
        patch(
            "anthropic.AsyncAnthropic",
            side_effect=AssertionError("Anthropic client built in dry-run"),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/hooks",
            json={"topic": TOPIC, "dry_run": False},  # env brake must win
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is True
        assert body["topic"] == TOPIC
        assert body["generation_id"] is None
        assert body["picked_hook_idx"] is None
        assert len(body["hooks"]) == 5
        assert body["hooks"][3]["text"] == "Can you pass the chair-stand test?"
        assert body["hooks"][3]["scores"]["total"] == 10
        # The set is stored (dry-run sets are still retrievable).
        get = client.get(f"/api/creative/hooks/{body['id']}")
        assert get.status_code == 200
        assert get.json()["dry_run"] is True

    assert _count(session_factory, CostLedger) == []
    assert _count(session_factory, Generation) == []
    sets = _count(session_factory, HookSet)
    assert len(sets) == 1
    assert sets[0].generation_id is None


# ── Live (mocked Claude) ────────────────────────────────────────────────────

def test_live_mocked_claude_stores_hooks_scores_and_ledger(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)
    hooks, usage = _mocked_live_hooks()

    with (
        patch(
            "routes.creative.generate_hooks_with_claude",
            new=AsyncMock(return_value=(hooks, usage)),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/hooks", json={"topic": TOPIC})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is False
        assert body["generation_id"] is not None
        assert len(body["hooks"]) == 5
        assert body["hooks"][3]["scores"]["total"] == 10

        get = client.get(f"/api/creative/hooks/{body['id']}")
        assert get.status_code == 200
        assert get.json()["hooks"] == body["hooks"]

    gens = _count(session_factory, Generation)
    assert len(gens) == 1
    assert gens[0].topic == TOPIC
    assert gens[0].id == body["generation_id"]
    rows = _count(session_factory, CostLedger)
    assert len(rows) == 1
    row = rows[0]
    assert row.provider == "anthropic"
    assert row.resource == "hook engine: 5 hooks"
    assert row.generation_id == gens[0].id
    assert row.credits_actual == 650.0  # 400 in + 250 out
    # record_costs() rounds USD to 4dp: 400×$1 + 250×$5 per million
    # = $0.00165 → $0.0016 in the ledger.
    assert row.actual_cost_usd == pytest.approx(0.00165, abs=0.0001)
    assert row.credits_planned is not None and row.credits_planned > 0
    sets = _count(session_factory, HookSet)
    assert len(sets) == 1
    assert json.loads(sets[0].hooks_json)[3]["scores"]["total"] == 10


def test_pick_persists_and_is_returned_by_get(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)
    hooks, usage = _mocked_live_hooks()

    with (
        patch(
            "routes.creative.generate_hooks_with_claude",
            new=AsyncMock(return_value=(hooks, usage)),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        created = client.post("/api/creative/hooks", json={"topic": TOPIC})
        hook_set_id = created.json()["id"]

        pick = client.post(
            f"/api/creative/hooks/{hook_set_id}/pick",
            json={"picked_hook_idx": 2},
        )
        assert pick.status_code == 200, pick.text
        assert pick.json()["picked_hook_idx"] == 2
        assert (
            pick.json()["picked_hook"]
            == pick.json()["hooks"][2]
        )

        get = client.get(f"/api/creative/hooks/{hook_set_id}")
        assert get.status_code == 200
        assert get.json()["picked_hook_idx"] == 2
        assert get.json()["picked_hook"]["type"] == "number_stat"

        # Edit + pick: text replaced, re-scored, pick recorded.
        edited = client.post(
            f"/api/creative/hooks/{hook_set_id}/pick",
            json={
                "picked_hook_idx": 4,
                "edited_text": "Can you pass the wall sit test?",
            },
        )
        assert edited.status_code == 200, edited.text
        body = edited.json()
        assert body["picked_hook_idx"] == 4
        assert body["picked_hook"]["text"] == "Can you pass the wall sit test?"
        assert body["picked_hook"]["scores"]["total"] == 10
        assert body["picked_hook"]["why_it_works"] == "Edited by the user."

        again = client.get(f"/api/creative/hooks/{hook_set_id}")
        assert again.json()["picked_hook_idx"] == 4
        assert (
            again.json()["picked_hook"]["text"]
            == "Can you pass the wall sit test?"
        )


# ── Parse failure — visible 400, no partial write ───────────────────────────

def test_parse_failure_returns_400_and_writes_nothing(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "routes.creative.generate_hooks_with_claude",
            new=AsyncMock(
                side_effect=HookParseError(
                    "Hook generation returned invalid JSON: nope"
                )
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/hooks", json={"topic": TOPIC})
        assert resp.status_code == 400, resp.text
        assert "invalid JSON" in resp.json()["detail"]

    assert _count(session_factory, HookSet) == []
    assert _count(session_factory, Generation) == []
    assert _count(session_factory, CostLedger) == []


def test_provider_failure_returns_502_and_writes_nothing(
    scratch_db, monkeypatch
):
    from utils.hook_engine import HookGenerationError

    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "routes.creative.generate_hooks_with_claude",
            new=AsyncMock(
                side_effect=HookGenerationError("Claude hook generation failed: 429")
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/hooks", json={"topic": TOPIC})
        assert resp.status_code == 502, resp.text

    assert _count(session_factory, HookSet) == []
    assert _count(session_factory, Generation) == []


# ── Validation, ownership, auth ─────────────────────────────────────────────

def test_validation_errors(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(
            "/api/creative/hooks", json={"topic": "   "}
        ).status_code == 400
        assert client.post(
            "/api/creative/hooks", json={"topic": "x" * 501}
        ).status_code == 400
        assert client.get("/api/creative/hooks/nope").status_code == 404

        created = client.post("/api/creative/hooks", json={"topic": TOPIC})
        hook_set_id = created.json()["id"]
        assert client.post(
            f"/api/creative/hooks/{hook_set_id}/pick",
            json={"picked_hook_idx": 9},
        ).status_code == 400
        assert client.post(
            f"/api/creative/hooks/{hook_set_id}/pick",
            json={"picked_hook_idx": "two"},
        ).status_code == 400
        assert client.post(
            f"/api/creative/hooks/{hook_set_id}/pick",
            json={"picked_hook_idx": 0, "edited_text": "   "},
        ).status_code == 400


def test_other_users_hook_set_is_404(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, other_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    owner_app = _make_app(override_get_db, owner_id)
    other_app = _make_app(override_get_db, other_id, email=OTHER_EMAIL)

    with TestClient(owner_app, raise_server_exceptions=False) as client:
        created = client.post("/api/creative/hooks", json={"topic": TOPIC})
        hook_set_id = created.json()["id"]
    with TestClient(other_app, raise_server_exceptions=False) as client:
        assert client.get(f"/api/creative/hooks/{hook_set_id}").status_code == 404
        assert client.post(
            f"/api/creative/hooks/{hook_set_id}/pick",
            json={"picked_hook_idx": 0},
        ).status_code == 404


def test_unauthenticated_is_401(scratch_db):
    """No auth override at all: the real get_current_user runs and
    rejects the request without a bearer token."""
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
        assert client.post(
            "/api/creative/hooks", json={"topic": TOPIC}
        ).status_code == 401
        assert client.get("/api/creative/hooks/anything").status_code == 401
