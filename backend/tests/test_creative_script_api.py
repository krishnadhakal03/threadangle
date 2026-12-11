"""Gate 2 — creative script + TTS calibration API tests (ThreadAngle 2.0 Phase 2).

Covers backend/routes/creative.py (script + calibration endpoints):
  * dry-run POST /script: template script, 5 beats, hook beat verbatim,
    beat durations sum to the total, ZERO Anthropic calls asserted,
    no CostLedger row, no Generation anchor;
  * dry-run with hook_set_id: the picked hook flows into the script;
  * mocked-Claude POST /script: fixture beats planned, trim reported,
    cost ledgered as provider="anthropic";
  * parse failure: malformed model output → 400, no partial write;
  * validation + ownership + auth;
  * GET /tts-calibration: current constants, measured with provenance;
  * POST /tts-calibration: re-measurement (patched) returns old vs new;
    failure → 502 with the constants untouched.

No test here calls a paid provider or the real Edge TTS voice: the
Claude call is mocked at routes.creative.generate_script_with_claude
and re-measurement is mocked at routes.creative._remeasure_calibration.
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
from utils.script_planner import ScriptParseError  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
OTHER_EMAIL = "someone.else@example.com"
TOPIC = "chair-stand test"
HOOK = "Can you pass the chair-stand test?"


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate2_script.db"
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


def _fixture_beats():
    return [
        {"role": "hook", "text": HOOK},
        {
            "role": "tension",
            "text": "Here is the test. You need a chair and thirty seconds.",
        },
        {
            "role": "tension",
            "text": "Stand up, sit down, and keep going. Count every rep.",
        },
        {
            "role": "payoff",
            "text": "Twelve reps puts you in the top fifth of adults your age.",
        },
        {"role": "loop", "text": "Try it now and comment your number below."},
    ]


def _count(session_factory, model):
    async def _run():
        async with session_factory() as session:
            rows = (await session.execute(select(model))).scalars().all()
            return rows

    return asyncio.run(_run())


def _insert_hook_set(session_factory, owner_id, picked_idx):
    """Insert a HookSet row directly (no /hooks API call — the shared
    test-process rate limiter is already at its 10/hour budget from
    the hooks API tests; the hooks flow itself is covered there)."""
    import uuid as _uuid

    from utils.hook_engine import generate_dry_run_hooks

    hooks_json = json.dumps(generate_dry_run_hooks(TOPIC))
    hook_set_id = str(_uuid.uuid4())

    async def _run():
        async with session_factory() as session:
            row = HookSet(
                id=hook_set_id,
                user_id=owner_id,
                generation_id=None,
                topic=TOPIC,
                hooks_json=hooks_json,
                picked_hook_idx=picked_idx,
            )
            session.add(row)
            await session.commit()
            return row.id

    return asyncio.run(_run())


# ── Dry-run ─────────────────────────────────────────────────────────────────

def test_dry_run_script_zero_provider_calls(scratch_db, monkeypatch):
    """Dry-run spends $0: the generation function is patched to raise
    if called, the engine's Anthropic client is patched the same way,
    and the DB must show no ledger row and no Generation anchor."""
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "routes.creative.generate_script_with_claude",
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
            "/api/creative/script",
            json={
                "topic": TOPIC,
                "hook_text": HOOK,
                "target_seconds": 30,
                "dry_run": False,  # env brake must win
            },
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is True
        assert body["generation_id"] is None
        assert body["topic"] == TOPIC
        assert body["hook_text"] == HOOK
        assert body["format"] == "bodytruth_test"
        assert len(body["beats"]) == 5
        assert body["beats"][0]["text"] == HOOK
        assert body["beats"][0]["role"] == "hook"
        # Beat-sum invariant holds in the API response.
        assert body["total_seconds"] == pytest.approx(
            sum(b["measured_seconds_estimate"] for b in body["beats"]),
            abs=0.01,
        )
        # Retention checkpoints are present.
        names = {c["name"] for c in body["retention_checkpoints"]}
        assert names == {
            "hook_lands",
            "tension_mid",
            "result_reveal_last_3s",
            "loop_dare_ending",
        }
        # Calibration provenance is honest: measured Dec 11, 2026.
        assert body["calibration"]["measured"] is True
        assert body["calibration"]["provenance"].startswith("MEASURED ")

    assert _count(session_factory, CostLedger) == []
    assert _count(session_factory, Generation) == []


def test_dry_run_script_uses_picked_hook_from_hook_set(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)
    # Dry-run template hook #3 is the test dare: "Can you pass the
    # chair-stand test?" (score 10/10) — same hook the hooks API test
    # asserts.
    hook_set_id = _insert_hook_set(session_factory, owner_id, 3)
    unpicked_id = _insert_hook_set(session_factory, owner_id, None)

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_set_id": hook_set_id},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["hook_text"] == HOOK
        assert resp.json()["beats"][0]["text"] == HOOK

        # No hook picked in the set → 400.
        resp2 = client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_set_id": unpicked_id},
        )
        assert resp2.status_code == 400, resp2.text
        assert "pick a hook" in resp2.json()["detail"].lower()


# ── Live (mocked Claude) ────────────────────────────────────────────────────

def test_live_mocked_claude_plans_script_and_ledgers(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)
    usage = {"input_tokens": 300, "output_tokens": 180}

    with (
        patch(
            "routes.creative.generate_script_with_claude",
            new=AsyncMock(return_value=(_fixture_beats(), usage)),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_text": HOOK, "target_seconds": 30},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is False
        assert body["generation_id"] is not None
        assert len(body["beats"]) == 5
        assert body["beats"][0]["text"] == HOOK
        assert body["total_seconds"] == pytest.approx(
            sum(b["measured_seconds_estimate"] for b in body["beats"]),
            abs=0.01,
        )

    gens = _count(session_factory, Generation)
    assert len(gens) == 1
    assert gens[0].id == body["generation_id"]
    rows = _count(session_factory, CostLedger)
    assert len(rows) == 1
    row = rows[0]
    assert row.provider == "anthropic"
    assert row.resource == "script planner: bodytruth_test"
    assert row.generation_id == gens[0].id
    assert row.credits_actual == 480.0  # 300 in + 180 out
    assert row.actual_cost_usd == pytest.approx(0.0012, abs=0.0001)
    assert row.credits_planned is not None and row.credits_planned > 0


def test_live_over_long_draft_reports_trim(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)
    long_attempt = (
        "Stand up, sit down, and keep going. Count every rep out loud. "
        "Your legs start to burn after the fifth rep. Keep your chest up "
        "and your feet flat on the floor. Breathe steadily and do not "
        "rush. The tenth rep feels twice as hard as the first. Most "
        "people slow down here and that is the point. Push through the "
        "burn and finish strong."
    )
    beats = _fixture_beats()
    beats[2] = {"role": "tension", "text": long_attempt}

    with (
        patch(
            "routes.creative.generate_script_with_claude",
            new=AsyncMock(
                return_value=(beats, {"input_tokens": 300, "output_tokens": 400})
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_text": HOOK, "target_seconds": 30},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["adjustments"], "over-long draft must report an adjustment"
        trim = body["adjustments"][0]
        assert trim["type"] == "trimmed"
        assert trim["beat_role"] == "tension"
        assert trim["words_removed"] > 0
        assert abs(body["total_seconds"] - 30) / 30 <= 0.10


def test_parse_failure_returns_400_and_writes_nothing(
    scratch_db, monkeypatch
):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "routes.creative.generate_script_with_claude",
            new=AsyncMock(
                side_effect=ScriptParseError(
                    "Script generation returned invalid JSON: nope"
                )
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_text": HOOK},
        )
        assert resp.status_code == 400, resp.text
        assert "invalid JSON" in resp.json()["detail"]

    assert _count(session_factory, Generation) == []
    assert _count(session_factory, CostLedger) == []


# ── Validation, ownership, auth ─────────────────────────────────────────────

def test_script_validation_errors(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(
            "/api/creative/script", json={"topic": "   ", "hook_text": HOOK}
        ).status_code == 400
        assert client.post(
            "/api/creative/script", json={"topic": TOPIC}
        ).status_code == 400  # no hook at all
        assert client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_text": HOOK, "target_seconds": 3},
        ).status_code == 400
        assert client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_text": HOOK, "target_seconds": "long"},
        ).status_code == 400
        assert client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_text": HOOK, "format": "nope"},
        ).status_code == 400
        assert client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_set_id": "nope"},
        ).status_code == 404


def test_other_users_hook_set_is_404(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, other_id = scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    other_app = _make_app(override_get_db, other_id, email=OTHER_EMAIL)
    hook_set_id = _insert_hook_set(session_factory, owner_id, 3)

    with TestClient(other_app, raise_server_exceptions=False) as client:
        assert client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_set_id": hook_set_id},
        ).status_code == 404


def test_script_unauthenticated_is_401(scratch_db):
    override_get_db, _, _, _ = scratch_db
    app = FastAPI()
    from routes.creative import limiter as creative_limiter
    from routes.creative import router as creative_router

    app.state.limiter = creative_limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
    app.include_router(creative_router)
    app.dependency_overrides[get_db] = override_get_db

    with TestClient(app, raise_server_exceptions=False) as client:
        assert client.post(
            "/api/creative/script",
            json={"topic": TOPIC, "hook_text": HOOK},
        ).status_code == 401
        assert client.get("/api/creative/tts-calibration").status_code == 401


# ── TTS calibration endpoints ───────────────────────────────────────────────

def test_get_tts_calibration_reports_measured(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        resp = client.get("/api/creative/tts-calibration")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["measured"] is True
        assert body["provenance"].startswith("MEASURED ")
        assert body["voice"] == "en-US-GuyNeural"
        assert body["corpus_sha"] == (
            "bf49445c6a59c8f5ee8bbd3ec5f3e4bffe8b6dbf78cc61612333fa25a1988463"
        )


def test_get_tts_calibration_reports_every_provider(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    app = _make_app(override_get_db, owner_id)

    with TestClient(app, raise_server_exceptions=False) as client:
        body = client.get("/api/creative/tts-calibration").json()
    prov = body["providers"]
    assert set(prov) == {"edge", "gtts", "pyttsx3", "kokoro", "elevenlabs"}
    assert prov["gtts"]["measured"] is True
    assert prov["pyttsx3"]["measured"] is True
    assert "MEASURED" in prov["pyttsx3"]["provenance"]
    assert prov["edge"]["measured"] is True
    # Gated providers are never presented as measured.
    assert prov["kokoro"]["measured"] is False
    assert prov["elevenlabs"]["measured"] is False
    assert "wpm_median" not in prov["elevenlabs"]
    # Backward-compatible top-level fields are still the Edge set.
    assert body["measured"] is prov["edge"]["measured"] is True


def test_post_tts_calibration_returns_old_vs_new(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    app = _make_app(override_get_db, owner_id)
    fake_outcome = {
        "old": {"measured": False, "wpm_median": 157.89, "voice": "en-US-GuyNeural"},
        "new": {
            "measured": True,
            "wpm_median": 146.67,
            "voice": "en-US-GuyNeural",
            "measured_at": "2026-12-02",
        },
    }

    with (
        patch(
            "routes.creative._remeasure_calibration",
            new=MagicMock(return_value=fake_outcome),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/tts-calibration", json={})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["old"]["measured"] is False
        assert body["new"]["measured"] is True
        assert body["new"]["wpm_median"] == 146.67


def test_post_tts_calibration_failure_is_502(scratch_db, monkeypatch):
    override_get_db, session_factory, owner_id, _ = scratch_db
    app = _make_app(override_get_db, owner_id)

    with (
        patch(
            "routes.creative._remeasure_calibration",
            new=MagicMock(
                side_effect=RuntimeError("edge-tts unreachable")
            ),
        ),
        TestClient(app, raise_server_exceptions=False) as client,
    ):
        resp = client.post("/api/creative/tts-calibration", json={})
        assert resp.status_code == 502, resp.text
        assert "unchanged" in resp.json()["detail"]
