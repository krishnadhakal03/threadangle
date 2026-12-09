"""Gate 5 — cost integrity + genuine zero-spend dry-run (Phase 1, task 1.5;
acceptance A5, A9-cost-side, A11-cost-parts).

Covers:
  * record_costs() writes planned + actual to the CostLedger and syncs
    the Generation cost columns as its rollup (actuals, falling back
    to planned while unknown); a retried submission updates the same
    row instead of double-recording (unique index on
    (generation_id, provider, resource));
  * preview rates are REAL: gen4_turbo 5 cr/s, gen4.5 12 cr/s (the old
    code hardcoded 12 for everything, overstating turbo 2.4x);
    can_afford() compares credits to credits (the old formula
    subtracted usage_count — a generation count — from a credit
    balance);
  * dry-run is genuinely free: with VIDEO_GENERATION_DRY_RUN=1 and
    every provider client mocked to raise if called, a dry-run
    preview / plan / SEO / credits / free-video round trips zero
    calls to Claude, OpenAI, Gemini, Runway, ElevenLabs, HuggingFace;
    a /video/free request with dry_run:false in the payload still
    spends $0 while the env brake is on;
  * free TTS records 0 ElevenLabs credits in the ledger in every
    billing path (and paid TTS records the real char count);
  * 0003_cost_ledger.sql applies to a snapshot copy (user_version
    2 -> 3), re-running is a no-op, and CostLedger + JobEvents are
    usable through the ORM with zero "no such column" / "no such table";
  * JobEvents rows are written on a batch terminal transition and on
    a user cancel (DELETE /api/jobs/{id}).

All tests use scratch DBs and mocks only — no network, no paid calls.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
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
# Dry-run is the default posture for this file; live-mode tests override
# it per-test with monkeypatch.
os.environ.setdefault("VIDEO_GENERATION_DRY_RUN", "1")

from database import Base, get_db  # noqa: E402
from models import BatchJob, CostLedger, Generation, JobEvents, User  # noqa: E402
from utils.cost import (  # noqa: E402
    elevenlabs_chars_for,
    record_costs,
    runway_actual_credits,
)

SNAPSHOT = (
    Path.home()
    / "workspace"
    / "threadangle-plan"
    / "phase1-backups"
    / "threadangle.db.baseline-20261201"
)
MIGRATIONS_DIR = BACKEND_DIR / "migrations"

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
LONG_SCRIPT = (
    "Hook line that grabs attention fast. Body content explaining the value "
    "in clear simple words for everyone watching today. CTA follow now."
)


# ── helpers ─────────────────────────────────────────────────────────────────

@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all, so it has the Gate 5 tables) with
    two users. Mirrors the Gate 4 scratch_db fixture."""
    db_path = tmp_path / "gate5.db"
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


def _app_with_routers(routers, override_get_db, user_id, usage_count=0):
    """Minimal app with the given (router, prefix) pairs + stub owner
    user + scratch DB. (The generate router carries no prefix of its
    own — main.py mounts it at /api/generate — so callers pass it.)"""
    from auth import get_current_user

    app = FastAPI()
    for router, prefix in routers:
        app.include_router(router, prefix=prefix)

    async def override_user():
        return SimpleNamespace(
            id=user_id,
            email=OWNER_EMAIL,
            plan="pro",
            usage_count=usage_count,
            custom_limit=None,
            voice_learned=False,
            voice_profile=None,
            niche_tags=None,
            successful_generations_count=0,
        )

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_get_db
    return app


async def _ledger_rows(session_factory, generation_id):
    async with session_factory() as session:
        rows = (
            await session.execute(
                select(CostLedger)
                .where(CostLedger.generation_id == generation_id)
                .order_by(CostLedger.provider)
            )
        ).scalars().all()
        return [
            {
                "provider": r.provider,
                "resource": r.resource,
                "planned_cost_usd": r.planned_cost_usd,
                "actual_cost_usd": r.actual_cost_usd,
                "credits_planned": r.credits_planned,
                "credits_actual": r.credits_actual,
            }
            for r in rows
        ]


async def _generation_costs(session_factory, generation_id):
    async with session_factory() as session:
        row = (
            await session.execute(
                select(Generation).where(Generation.id == generation_id)
            )
        ).scalar_one()
        return {
            "runway": row.runway_credits_used,
            "elevenlabs": row.elevenlabs_credits_used,
            "total": row.total_cost_usd,
        }


def _user_version(db_path: Path) -> int:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _four_scenes():
    """Four 5-second preview scenes (the rate test's exact arithmetic:
    4 x 5s at 5 cr/s = 100 credits; at 12 cr/s = 240 credits)."""
    return [
        {
            "start": i * 5,
            "end": (i + 1) * 5,
            "part": "hook" if i == 0 else ("cta" if i == 3 else "body"),
            "subtitle": f"Scene {i} spoken line here.",
            "source_text": f"Scene {i} spoken line here.",
            "visual_description": f"Presenter scene {i}",
        }
        for i in range(4)
    ]


# ── record_costs() — ledger + rollup + idempotency ───────────────────────────

@pytest.mark.asyncio
async def test_record_costs_writes_planned_and_actual(scratch_db):
    _, session_factory, owner_id, _ = scratch_db
    async with session_factory() as session:
        gen = Generation(
            user_id=owner_id, input_type="video",
            input_content="x", status="success",
        )
        session.add(gen)
        await session.commit()
        await session.refresh(gen)

        row = await record_costs(
            session,
            generation=gen,
            provider="runway",
            resource="runway video generation (4 scenes, gen4_turbo)",
            credits_planned=100.0,
            cost_usd_planned=1.0,
            credits_actual=60.0,
            cost_usd_actual=0.6,
        )
        await session.commit()

        assert row.credits_planned == 100.0
        assert row.credits_actual == 60.0
        assert row.planned_cost_usd == 1.0
        assert row.actual_cost_usd == 0.6
        # Rollup uses the ACTUAL, not the planned estimate.
        assert gen.runway_credits_used == 60.0
        assert gen.total_cost_usd == 0.6


@pytest.mark.asyncio
async def test_record_costs_retry_does_not_double_record(scratch_db):
    _, session_factory, owner_id, _ = scratch_db
    async with session_factory() as session:
        gen = Generation(
            user_id=owner_id, input_type="video",
            input_content="x", status="success",
        )
        session.add(gen)
        await session.commit()
        await session.refresh(gen)

        first = await record_costs(
            session,
            generation=gen,
            provider="elevenlabs",
            resource="elevenlabs tts (120 chars)",
            credits_planned=120,
            cost_usd_planned=0.036,
            credits_actual=120,
            cost_usd_actual=0.036,
        )
        await session.commit()

        # A retried submission re-records the same (generation,
        # provider, resource): same row, no second row.
        second = await record_costs(
            session,
            generation=gen,
            provider="elevenlabs",
            resource="elevenlabs tts (120 chars)",
            credits_planned=120,
            cost_usd_planned=0.036,
            credits_actual=120,
            cost_usd_actual=0.036,
        )
        await session.commit()
        assert second.id == first.id
        count = (
            await session.execute(
                select(func.count())
                .select_from(CostLedger)
                .where(CostLedger.generation_id == gen.id)
            )
        ).scalar()
        assert count == 1

        # A retry that supplies no new actuals must NOT clobber the
        # recorded actuals with NULL.
        third = await record_costs(
            session,
            generation=gen,
            provider="elevenlabs",
            resource="elevenlabs tts (120 chars)",
            credits_planned=120,
            cost_usd_planned=0.036,
        )
        await session.commit()
        assert third.id == first.id
        assert third.credits_actual == 120
        assert third.actual_cost_usd == 0.036


@pytest.mark.asyncio
async def test_record_costs_rollup_prefers_actual_across_providers(scratch_db):
    _, session_factory, owner_id, _ = scratch_db
    async with session_factory() as session:
        gen = Generation(
            user_id=owner_id, input_type="video",
            input_content="x", status="success",
        )
        session.add(gen)
        await session.commit()
        await session.refresh(gen)

        # Runway: planned 100, actually burned 40 (3 scenes fell back
        # to stock). ElevenLabs: planned 500 chars, actually 0 (the
        # voice came from free TTS).
        await record_costs(
            session, generation=gen, provider="runway",
            resource="runway video generation (4 scenes)",
            credits_planned=100.0, cost_usd_planned=1.0,
            credits_actual=40.0, cost_usd_actual=0.4,
        )
        await record_costs(
            session, generation=gen, provider="elevenlabs",
            resource="elevenlabs tts (500 chars)",
            credits_planned=500, cost_usd_planned=0.15,
            credits_actual=0, cost_usd_actual=0.0,
        )
        await session.commit()

        assert gen.runway_credits_used == 40.0
        assert gen.elevenlabs_credits_used == 0
        assert gen.total_cost_usd == 0.4


@pytest.mark.asyncio
async def test_record_costs_actual_null_falls_back_to_planned(scratch_db):
    """Actual NULL means 'not yet known', never 'zero': until the call
    happens the rollup shows the planned estimate."""
    _, session_factory, owner_id, _ = scratch_db
    async with session_factory() as session:
        gen = Generation(
            user_id=owner_id, input_type="video",
            input_content="x", status="success",
        )
        session.add(gen)
        await session.commit()
        await session.refresh(gen)

        await record_costs(
            session, generation=gen, provider="runway",
            resource="runway video generation (4 scenes)",
            credits_planned=100.0, cost_usd_planned=1.0,
        )
        await session.commit()
        assert gen.runway_credits_used == 100.0
        assert gen.total_cost_usd == 1.0


def test_elevenlabs_chars_for_bills_only_real_elevenlabs():
    text = "Hello world, this is a test script."
    n = len(text)
    # The delivered provider decides — free voices bill 0.
    for provider in ("edge_tts", "gtts", "pyttsx3", "silent", "free"):
        assert elevenlabs_chars_for(text=text, actual_provider=provider) == 0
    assert elevenlabs_chars_for(text=text, actual_provider="elevenlabs") == n
    # Dry-run bills 0 even for ElevenLabs.
    assert (
        elevenlabs_chars_for(text=text, actual_provider="elevenlabs", dry_run=True)
        == 0
    )
    # Without an actual provider, the REQUESTED provider decides.
    assert elevenlabs_chars_for(text=text, requested_provider="free") == 0
    assert elevenlabs_chars_for(text=text, requested_provider="silent") == 0
    assert elevenlabs_chars_for(text=text, requested_provider="elevenlabs") == n
    # A failed TTS (no provider at all) bills 0.
    assert elevenlabs_chars_for(text=text, actual_provider=None) == 0


def test_runway_actual_credits_only_ai_clips():
    scenes = [
        SimpleNamespace(clip_path="/runs/r1_scene_0_ai.mp4", credits_cost=60.0),
        SimpleNamespace(clip_path="/runs/r1_scene_1_stock.mp4", credits_cost=60.0),
        SimpleNamespace(clip_path="/runs/r1_scene_2_ai.mp4", credits_cost=25.0),
        SimpleNamespace(clip_path="", credits_cost=60.0),
    ]
    # Only the two _ai.mp4 scenes burned Runway credits (60 + 25);
    # the stock fallback and the clip-less scene cost 0 despite
    # carrying planned figures.
    assert runway_actual_credits(scenes) == 85.0


# ── preview rates + can_afford ───────────────────────────────────────────────

def _preview_app(scratch_db, usage_count=0):
    from routes.generate import router as gen_router

    override_get_db, _, owner_id, _ = scratch_db
    return _app_with_routers([(gen_router, "/api/generate")], override_get_db, owner_id, usage_count)


@pytest.mark.asyncio
async def test_preview_turbo_uses_5_credits_per_second(scratch_db, monkeypatch):
    """4 x 5s at the REAL turbo rate (5 cr/s) = 100 credits — not the
    240 the old hardcoded 12 cr/s produced (2.4x overstatement)."""
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _preview_app(scratch_db)
    with patch(
        "routes.generate.generate_video_plan",
        return_value={"scenes": _four_scenes()},
    ), patch(
        "utils.character_manager.CharacterManager.get_character_image_result",
        new_callable=AsyncMock,
        return_value={
            "image_url": "https://example.test/x.jpg",
            "provider": "pollinations",
            "credits_used": 0,
        },
    ):
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/generate/video/preview",
            json={
                "script": LONG_SCRIPT,
                "duration": 20,
                "scene_mode": "ai",
                "character_source": "preset",
                "runway_model": "gen4_turbo",
            },
            headers={"Authorization": "Bearer test"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Exact arithmetic: 4 scenes x 5s x 5 cr/s = 100 credits = $1.00.
    assert body["estimated_cost"]["credits"] == 100.0
    assert body["estimated_cost"]["usd"] == 1.0
    assert all(s["credits_cost"] == 25.0 for s in body["scenes"])


@pytest.mark.asyncio
async def test_preview_gen45_uses_12_credits_per_second(scratch_db, monkeypatch):
    """Same 4 x 5s at the REAL gen4.5 rate (12 cr/s) = 240 credits."""
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    app = _preview_app(scratch_db)
    with patch(
        "routes.generate.generate_video_plan",
        return_value={"scenes": _four_scenes()},
    ), patch(
        "utils.character_manager.CharacterManager.get_character_image_result",
        new_callable=AsyncMock,
        return_value={
            "image_url": "https://example.test/x.jpg",
            "provider": "pollinations",
            "credits_used": 0,
        },
    ):
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/generate/video/preview",
            json={
                "script": LONG_SCRIPT,
                "duration": 20,
                "scene_mode": "ai",
                "character_source": "preset",
                "runway_model": "gen4.5",
            },
            headers={"Authorization": "Bearer test"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Exact arithmetic: 4 scenes x 5s x 12 cr/s = 240 credits = $2.40.
    assert body["estimated_cost"]["credits"] == 240.0
    assert body["estimated_cost"]["usd"] == 2.4
    assert all(s["credits_cost"] == 60.0 for s in body["scenes"])


@pytest.mark.asyncio
async def test_can_afford_compares_credits_to_credits(scratch_db, monkeypatch):
    """The old formula subtracted usage_count (a GENERATION count)
    from 750 (a credit balance). A user with 700 past generations
    could 'afford' nothing under it (750 - 700 = 50 < 100 credits)
    despite holding 750 credits. The fixed formula compares the 100
    credits needed against the 750-credit budget."""
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    monkeypatch.setenv("RUNWAYML_AVAILABLE_CREDITS", "750")
    app = _preview_app(scratch_db, usage_count=700)
    with patch(
        "routes.generate.generate_video_plan",
        return_value={"scenes": _four_scenes()},
    ), patch(
        "utils.character_manager.CharacterManager.get_character_image_result",
        new_callable=AsyncMock,
        return_value={
            "image_url": "https://example.test/x.jpg",
            "provider": "pollinations",
            "credits_used": 0,
        },
    ):
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/generate/video/preview",
            json={
                "script": LONG_SCRIPT,
                "duration": 20,
                "scene_mode": "ai",
                "character_source": "preset",
                "runway_model": "gen4_turbo",
            },
            headers={"Authorization": "Bearer test"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["estimated_cost"]["credits"] == 100.0
    assert body["estimated_cost"]["credits_available"] == 750.0
    assert body["can_afford"] is True  # 100 credits <= 750 credits

    # And a genuinely unaffordable preview is still refused: shrink
    # the budget below the 100 credits needed.
    monkeypatch.setenv("RUNWAYML_AVAILABLE_CREDITS", "50")
    with patch(
        "routes.generate.generate_video_plan",
        return_value={"scenes": _four_scenes()},
    ), patch(
        "utils.character_manager.CharacterManager.get_character_image_result",
        new_callable=AsyncMock,
        return_value={
            "image_url": "https://example.test/x.jpg",
            "provider": "pollinations",
            "credits_used": 0,
        },
    ):
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/generate/video/preview",
            json={
                "script": LONG_SCRIPT,
                "duration": 20,
                "scene_mode": "ai",
                "character_source": "preset",
                "runway_model": "gen4_turbo",
            },
            headers={"Authorization": "Bearer test"},
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["can_afford"] is False  # 100 credits > 50 credits


# ── dry-run: zero provider calls, env brake non-overridable ─────────────────

@pytest.mark.asyncio
async def test_dry_run_makes_zero_provider_calls(scratch_db, monkeypatch):
    """Acceptance A5 (Gate 5's half): with dry-run on, a preview, a
    plan, an SEO request, a credits check and a /video/free call with
    dry_run:false in the payload make ZERO calls to Claude, OpenAI,
    Gemini, Runway, ElevenLabs or HuggingFace. Every provider entry
    point is mocked to record (not raise) so a single stray call is
    caught by the assertions."""
    from routes.advanced_video import router as adv_router
    from routes.generate import router as gen_router

    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    override_get_db, session_factory, owner_id, _ = scratch_db
    app = _app_with_routers([(gen_router, "/api/generate"), (adv_router, "")], override_get_db, owner_id)

    def _claude_mock(name):
        """A mock Anthropic client that raises if messages.create is ever
        called — attribute access alone must not raise, the CALL must."""
        mock = MagicMock()
        mock.messages.create.side_effect = AssertionError(
            f"{name} must never be called in dry-run"
        )
        return mock

    async def fake_fetch(scenes, run_id, mode=None, available_credits=None,
                         runway_model=None, max_scenes=None):
        for scene in scenes:
            scene.clip_path = f"/runs/{run_id}_scene_{scene.idx}_stock.mp4"
            scene.credits_cost = 0.0
        return scenes

    with patch(
        "routes.generate.anthropic_client",
        _claude_mock("Claude (generate_character_profile)"),
    ), patch(
        "utils.ai.client", _claude_mock("Claude (generate_video_plan)")
    ), patch(
        "utils.youtube_seo.client",
        _claude_mock("Claude (generate_youtube_metadata)"),
    ), patch(
        "utils.seo.chat_complete",
        side_effect=AssertionError("OpenAI (generate_seo) must never be called in dry-run"),
    ), patch(
        "utils.character_manager.CharacterManager.get_character_image_result",
        new_callable=AsyncMock,
        side_effect=AssertionError("Gemini/HF image must never be called in dry-run"),
    ), patch(
        "routes.voice_gen.generate_voice",
        side_effect=AssertionError("ElevenLabs/free TTS must never be called in dry-run"),
    ), patch(
        "utils.video_pipeline.fetch_runwayml_clip",
        side_effect=AssertionError("Runway must never be called in dry-run"),
    ), patch(
        "utils.video_pipeline._generate_hf_thumbnail_background",
        side_effect=AssertionError("HF thumbnail probe must never be called in dry-run"),
    ), patch(
        "routes.generate._get_stock_thumbnail",
        new_callable=AsyncMock,
        return_value="https://example.test/stock.jpg",
    ), patch(
        "routes.generate.fetch_scene_clips", side_effect=fake_fetch
    ), patch(
        "routes.generate.assemble_video",
        return_value={
            "video_path": "/tmp/gate5_dryrun_test.mp4",
            "thumbnail_path": None,
            "ffmpeg_error": None,
        },
    ), patch(
        "routes.generate._organize_run_assets",
        return_value=("run/test.mp4", None),
    ), patch(
        "routes.generate.generate_youtube_metadata",
        new_callable=AsyncMock,
        return_value={"title": "Test Video"},
    ), patch(
        "httpx.AsyncClient",
        side_effect=AssertionError("no live HTTP client in dry-run"),
    ):
        client = TestClient(app, raise_server_exceptions=False)

        # Preview (ai mode, character generate): no Claude plan, no
        # Claude profile, no Gemini/HF image — stock branch forced.
        resp = client.post(
            "/api/generate/video/preview",
            json={
                "script": LONG_SCRIPT,
                "duration": 20,
                "scene_mode": "ai",
                "character_source": "generate",
                "runway_model": "gen4_turbo",
            },
            headers={"Authorization": "Bearer test"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["estimated_cost"]["credits"] == 0

        # Plan: no Claude plan call; local fallback builds the scenes.
        resp = client.post(
            "/api/generate/video/plan",
            json={
                "full_script": LONG_SCRIPT,
                "hook": "Hook line that grabs attention fast.",
                "body": "Body content explaining the value in clear words.",
                "cta": "CTA follow now.",
            },
            headers={"Authorization": "Bearer test"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["success"] is True

        # SEO: no OpenAI call; deterministic fallback titles.
        resp = client.post(
            "/api/generate/seo",
            json={"topic": "morning routine", "niche": "health", "keywords": []},
            headers={"Authorization": "Bearer test"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["titles"]

        # Credits: no Runway / ElevenLabs / HuggingFace probe (the
        # httpx mock would raise); every provider reports skipped.
        resp = client.get(
            "/api/generate/video/credits",
            headers={"Authorization": "Bearer test"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["runway"]["ok"] is False
        assert "Dry run" in (body["runway"]["error"] or "")
        assert body["huggingface"]["ok"] is False
        assert "Dry run" in (body["huggingface"]["error"] or "")

        # /video/free with dry_run:false in the payload: the env brake
        # wins, TTS and Runway are never called, the response reports
        # dry_run True and $0 cost.
        resp = client.post(
            "/api/generate/video/free",
            json={
                "script": LONG_SCRIPT,
                "dry_run": False,
                "scene_mode": "stock",
                "tts_provider": "free",
                "duration_seconds": 15,
            },
            headers={"Authorization": "Bearer test"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["dry_run"] is True
        assert body["costs"]["runway_credits_used"] == 0
        assert body["costs"]["elevenlabs_chars_used"] == 0
        assert body["costs"]["total_cost_usd"] == 0


@pytest.mark.asyncio
async def test_video_free_dry_run_false_blocked_by_env_brake(scratch_db):
    """Focused brake test (same setup as the dry-run suite's /video/free
    test, but the payload asks for live): dry_run:false must not
    override VIDEO_GENERATION_DRY_RUN=1."""
    from routes.generate import router as gen_router

    override_get_db, _, owner_id, _ = scratch_db
    app = _app_with_routers([(gen_router, "/api/generate")], override_get_db, owner_id)

    async def fake_fetch(scenes, run_id, mode=None, available_credits=None,
                         runway_model=None, max_scenes=None):
        for scene in scenes:
            scene.clip_path = f"/runs/{run_id}_scene_{scene.idx}_stock.mp4"
            scene.credits_cost = 0.0
        return scenes

    with patch(
        "routes.voice_gen.requests.post"
    ) as el_mock, patch(
        "utils.ai_video.fetch_runwayml_clip"
    ) as runway_mock, patch(
        "routes.generate.fetch_scene_clips", side_effect=fake_fetch
    ), patch(
        "routes.generate.assemble_video",
        return_value={
            "video_path": "/tmp/test.mp4",
            "thumbnail_path": None,
            "ffmpeg_error": None,
            "subtitle_path": "/tmp/test.ass",
        },
    ), patch(
        "routes.generate._organize_run_assets",
        return_value=("run/test.mp4", None),
    ), patch(
        "routes.generate.generate_youtube_metadata",
        new_callable=AsyncMock,
        return_value={"title": "Test Video"},
    ):
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/generate/video/free",
            json={
                "script": LONG_SCRIPT,
                "dry_run": False,
                "scene_mode": "stock",
                "tts_provider": "free",
                "duration_seconds": 15,
            },
            headers={"Authorization": "Bearer test"},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["dry_run"] is True
        el_mock.assert_not_called()
        runway_mock.assert_not_called()


def test_render_thumbnail_skips_hf_background_in_dry_run(tmp_path, monkeypatch):
    """render_thumbnail calls HuggingFace inference for a dark frame.
    In dry-run that probe must not fire; the local enhancement is used
    instead. (Live mode still calls it.)"""
    from PIL import Image

    from utils.video_pipeline import render_thumbnail

    dark = Image.new("RGB", (1080, 1920), (0, 0, 0))
    dark_path = tmp_path / "dark.jpg"
    dark.save(str(dark_path))

    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    with patch(
        "utils.video_pipeline._generate_hf_thumbnail_background",
        side_effect=AssertionError("HF probe must not fire in dry-run"),
    ) as hf_mock:
        out = render_thumbnail(str(tmp_path / "fake.mp4"), "Test title", str(dark_path))
    assert out
    hf_mock.assert_not_called()

    bright = Image.new("RGB", (1080, 1920), (255, 255, 255))
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    with patch(
        "utils.video_pipeline._generate_hf_thumbnail_background",
        return_value=bright,
    ) as hf_mock:
        out = render_thumbnail(str(tmp_path / "fake.mp4"), "Test title", str(dark_path))
    assert out
    hf_mock.assert_called_once()


# ── free TTS bills 0 in every billing path ───────────────────────────────────

@pytest.mark.asyncio
async def test_free_tts_records_zero_in_video_free(scratch_db, tmp_path, monkeypatch):
    """Live mode, free TTS: the ledger's ElevenLabs row for the
    generation records 0 actual chars (the old code billed the full
    script length), and the Generation rollup agrees."""
    from routes.generate import router as gen_router

    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    override_get_db, session_factory, owner_id, _ = scratch_db
    app = _app_with_routers([(gen_router, "/api/generate")], override_get_db, owner_id)

    voice_path = tmp_path / "voice.wav"
    voice_path.write_bytes(b"\x00" * 2000)

    async def fake_fetch(scenes, run_id, mode=None, available_credits=None,
                         runway_model=None, max_scenes=None):
        for scene in scenes:
            scene.clip_path = f"/runs/{run_id}_scene_{scene.idx}_stock.mp4"
            scene.credits_cost = 0.0
        return scenes

    with patch(
        "routes.generate.fetch_scene_clips", side_effect=fake_fetch
    ), patch(
        "routes.generate.assemble_video",
        return_value={
            "video_path": "/tmp/gate5_free.mp4",
            "thumbnail_path": None,
            "ffmpeg_error": None,
        },
    ), patch(
        "routes.generate._organize_run_assets",
        return_value=("run/test.mp4", None),
    ), patch(
        "routes.generate.generate_youtube_metadata",
        new_callable=AsyncMock,
        return_value={"title": "Test Video"},
    ), patch(
        "routes.voice_gen.generate_voice",
        return_value=SimpleNamespace(
            audio_file=str(voice_path), provider="edge_tts"
        ),
    ):
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/generate/video/free",
            json={
                "script": LONG_SCRIPT,
                "dry_run": False,
                "scene_mode": "stock",
                "tts_provider": "free",
                "duration_seconds": 15,
            },
            headers={"Authorization": "Bearer test"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["costs"]["elevenlabs_chars_used"] == 0
    assert body["costs"]["total_cost_usd"] == 0

    rows = await _ledger_rows(session_factory, body["generation_id"])
    el_rows = [r for r in rows if r["provider"] == "elevenlabs"]
    assert len(el_rows) == 1
    assert el_rows[0]["credits_planned"] == 0
    assert el_rows[0]["credits_actual"] == 0
    costs = await _generation_costs(session_factory, body["generation_id"])
    assert costs["elevenlabs"] == 0
    assert costs["total"] == 0


@pytest.mark.asyncio
async def test_paid_tts_records_real_chars_in_video_free(scratch_db, tmp_path, monkeypatch):
    """Live mode, ElevenLabs TTS: the ledger records the real script
    length (the control case — the free-TTS test above must differ
    from this one only in the provider)."""
    from routes.generate import router as gen_router

    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    monkeypatch.setenv("FREE_VIDEO_ALLOW_PAID_PROVIDERS", "1")
    override_get_db, session_factory, owner_id, _ = scratch_db
    app = _app_with_routers([(gen_router, "/api/generate")], override_get_db, owner_id)

    voice_path = tmp_path / "voice.wav"
    voice_path.write_bytes(b"\x00" * 2000)
    # script_text is hook + body + cta joined with single spaces.
    script_text = (
        "Hook line that grabs attention fast. "
        "Body content explaining the value in clear simple words for "
        "everyone watching today. CTA follow now."
    )

    async def fake_fetch(scenes, run_id, mode=None, available_credits=None,
                         runway_model=None, max_scenes=None):
        for scene in scenes:
            scene.clip_path = f"/runs/{run_id}_scene_{scene.idx}_stock.mp4"
            scene.credits_cost = 0.0
        return scenes

    with patch(
        "routes.generate.fetch_scene_clips", side_effect=fake_fetch
    ), patch(
        "routes.generate.assemble_video",
        return_value={
            "video_path": "/tmp/gate5_paid.mp4",
            "thumbnail_path": None,
            "ffmpeg_error": None,
        },
    ), patch(
        "routes.generate._organize_run_assets",
        return_value=("run/test.mp4", None),
    ), patch(
        "routes.generate.generate_youtube_metadata",
        new_callable=AsyncMock,
        return_value={"title": "Test Video"},
    ), patch(
        "routes.voice_gen.generate_voice",
        return_value=SimpleNamespace(
            audio_file=str(voice_path), provider="elevenlabs"
        ),
    ):
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            "/api/generate/video/free",
            json={
                "script": LONG_SCRIPT,
                "dry_run": False,
                "scene_mode": "stock",
                "tts_provider": "elevenlabs",
                "duration_seconds": 15,
            },
            headers={"Authorization": "Bearer test"},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["costs"]["elevenlabs_chars_used"] == len(script_text)
    assert body["costs"]["total_cost_usd"] == round(len(script_text) / 1000.0 * 0.30, 4)

    rows = await _ledger_rows(session_factory, body["generation_id"])
    el_rows = [r for r in rows if r["provider"] == "elevenlabs"]
    assert len(el_rows) == 1
    assert el_rows[0]["credits_planned"] == len(script_text)
    assert el_rows[0]["credits_actual"] == len(script_text)


# ── 0003 migration + JobEvents ───────────────────────────────────────────────

def test_0003_applies_to_snapshot_copy_and_tables_usable(tmp_path):
    """0003 applies to a copy of the Phase 0 snapshot (user_version
    0 -> 9 via the full chain — Gate 1 appended 0004 after 0003,
    Phase 3 Gate 1 appended 0005 after 0004, Phase 4 Gates 0–2
    appended 0006–0008),
    re-running is a no-op, and CostLedger + JobEvents are usable
    through the ORM with zero 'no such column' / 'no such table' —
    including the unique index rejecting a duplicate (generation,
    provider, resource) row."""
    from migrations.runner import run_migrations

    if not SNAPSHOT.exists():
        pytest.skip(f"baseline snapshot not present on this machine: {SNAPSHOT}")
    db_path = tmp_path / "snap.db"
    shutil.copyfile(SNAPSHOT, db_path)
    assert _user_version(db_path) == 0

    report = run_migrations(db_path)
    assert report["applied"] == [
        "0001_baseline.sql",
        "0002_job_persistence.sql",
        "0003_cost_ledger.sql",
        "0004_phase2_creative.sql",
        "0005_phase2_followups.sql",
        "0006_benchmark_runs.sql",
        "0007_phase4_quality.sql",
        "0008_phase4_reliability.sql",
        "0009_phase4_quality.sql",
    ]
    assert _user_version(db_path) == 9
    assert run_migrations(db_path)["applied"] == []
    assert _user_version(db_path) == 9

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker as sync_sessionmaker

    engine = create_engine(f"sqlite:///{db_path}")
    Session = sync_sessionmaker(bind=engine)
    with Session() as session:
        user = User(email="gate5mig@example.test", password_hash="h", plan="pro")
        session.add(user)
        session.commit()
        gen = Generation(
            user_id=user.id, input_type="video",
            input_content="x", status="success",
        )
        session.add(gen)
        session.commit()
        ledger = CostLedger(
            generation_id=gen.id,
            provider="runway",
            resource="runway video generation (1 scenes)",
            planned_cost_usd=1.0,
            actual_cost_usd=0.6,
            credits_planned=100.0,
            credits_actual=60.0,
        )
        session.add(ledger)
        event = JobEvents(
            job_id="batch_test", stage="batch",
            status="done", detail="1/1 succeeded",
        )
        session.add(event)
        session.commit()
        assert session.query(CostLedger).count() == 1
        assert session.query(JobEvents).count() == 1
        assert (
            session.query(CostLedger)
            .filter_by(generation_id=gen.id, provider="runway")
            .one()
            .credits_actual
            == 60.0
        )
        # The unique index rejects a second row for the same
        # (generation, provider, resource).
        dup = CostLedger(
            generation_id=gen.id,
            provider="runway",
            resource="runway video generation (1 scenes)",
            planned_cost_usd=1.0,
            credits_planned=100.0,
        )
        session.add(dup)
        with pytest.raises(IntegrityError):
            session.commit()


@pytest.mark.asyncio
async def test_job_event_on_batch_terminal_transition(scratch_db):
    """refresh_batch_progress records a JobEvents row when a batch
    reaches its terminal status — and only then."""
    from utils.batch_queue import refresh_batch_progress

    _, session_factory, owner_id, _ = scratch_db
    async with session_factory() as session:
        batch = BatchJob(
            id="batch_gate5", user_id=owner_id, total_videos=2, status="processing"
        )
        session.add(batch)
        for i in range(2):
            session.add(
                Generation(
                    user_id=owner_id, input_type="video",
                    input_content=f"topic {i}", status="success",
                    batch_id="batch_gate5", topic=f"topic {i}",
                )
            )
        await session.commit()

        await refresh_batch_progress(session, "batch_gate5")

        events = (
            await session.execute(
                select(JobEvents).where(JobEvents.job_id == "batch_gate5")
            )
        ).scalars().all()
        assert len(events) == 1
        assert events[0].stage == "batch"
        assert events[0].status == "done"

        # A second refresh changes nothing and records nothing new.
        await refresh_batch_progress(session, "batch_gate5")
        count = (
            await session.execute(
                select(func.count())
                .select_from(JobEvents)
                .where(JobEvents.job_id == "batch_gate5")
            )
        ).scalar()
        assert count == 1


@pytest.mark.asyncio
async def test_job_event_on_user_cancel(scratch_db):
    """DELETE /api/jobs/{id} on a queued batch records a JobEvents
    row with status cancelled."""
    from routes.jobs import router as jobs_router

    override_get_db, session_factory, owner_id, _ = scratch_db
    async with session_factory() as session:
        batch = BatchJob(
            id="batch_gate5_cancel", user_id=owner_id,
            total_videos=1, status="queued",
        )
        session.add(batch)
        await session.commit()

    app = _app_with_routers([(jobs_router, "")], override_get_db, owner_id)
    client = TestClient(app, raise_server_exceptions=False)
    resp = client.delete(
        "/api/jobs/batch_gate5_cancel",
        headers={"Authorization": "Bearer test"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "cancelled"

    async with session_factory() as session:
        events = (
            await session.execute(
                select(JobEvents).where(JobEvents.job_id == "batch_gate5_cancel")
            )
        ).scalars().all()
        assert len(events) == 1
        assert events[0].status == "cancelled"
