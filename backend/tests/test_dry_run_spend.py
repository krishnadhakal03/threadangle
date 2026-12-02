"""Gate 6 — dry-run spend acceptance test (readiness §5
test_dry_run_spend.py; acceptance A5).

How this differs from Gate 5's test_cost_integrity.py: Gate 5 proved
the MECHANISM (each endpoint with its provider clients mocked to
raise). This file is the END-TO-END ACCEPTANCE version: one user
journey — plan -> preview -> free video (with dry_run:false in the
payload, which the env brake must override) -> credits — with ALL
provider entry points recording into ONE shared ledger, asserting the
journey completes AND the ledger stays empty AND the ledger rows the
journey wrote record zero actual spend.

All tests use scratch DBs and mocks only — no network, no paid calls.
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
os.environ.setdefault("VIDEO_GENERATION_DRY_RUN", "1")

from database import Base, get_db  # noqa: E402
from models import CostLedger, Generation, User  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
LONG_SCRIPT = (
    "Hook line that grabs attention fast. Body content explaining the value "
    "in clear simple words for everyone watching today. CTA follow now."
)
# The provider names the ledger tracks — A5 names all six.
PROVIDERS = ("claude", "openai", "gemini", "runway", "elevenlabs", "huggingface")


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user. Mirrors the
    Gate 4/5 scratch_db fixture."""
    db_path = tmp_path / "gate6_spend.db"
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
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    from utils import render_guard

    render_guard.reset_render_guard_for_tests()
    yield
    render_guard.reset_render_guard_for_tests()


def _generate_app(override_get_db, user_id):
    from auth import get_current_user
    from routes.generate import router as generate_router

    app = FastAPI()
    app.include_router(generate_router, prefix="/api/generate")

    async def override_user():
        return SimpleNamespace(id=user_id, email=OWNER_EMAIL)

    app.dependency_overrides[get_current_user] = override_user
    app.dependency_overrides[get_db] = override_get_db
    return app


class _ProviderLedger:
    """One shared ledger: every provider entry point appends its name
    here and then raises, so ANY paid call is both recorded and fatal
    to the request that attempted it."""

    def __init__(self):
        self.calls = []

    def recorder(self, name):
        def _record(*args, **kwargs):
            self.calls.append(name)
            raise RuntimeError(f"paid provider called in dry-run: {name}")

        return _record

    def async_recorder(self, name):
        async def _record(*args, **kwargs):
            self.calls.append(name)
            raise RuntimeError(f"paid provider called in dry-run: {name}")

        return _record


@pytest.fixture
def provider_ledger():
    return _ProviderLedger()


def _install_provider_mocks(ledger):
    """Patch every paid-provider entry point to record + raise. Returns
    the list of patchers (started/stopped by the caller via the
    context manager protocol — used with `with` in the tests)."""
    from utils.character_manager import CharacterManager

    return [
        patch(
            "routes.generate.anthropic_client",
            MagicMock(
                messages=MagicMock(
                    create=MagicMock(side_effect=ledger.recorder("claude"))
                )
            ),
        ),
        patch(
            "utils.ai.client",
            MagicMock(
                messages=MagicMock(
                    create=MagicMock(side_effect=ledger.recorder("claude"))
                )
            ),
        ),
        patch(
            "utils.youtube_seo.client",
            MagicMock(
                messages=MagicMock(
                    create=MagicMock(side_effect=ledger.recorder("claude"))
                )
            ),
        ),
        patch("utils.seo.chat_complete", side_effect=ledger.recorder("openai")),
        patch.object(
            CharacterManager,
            "get_character_image_result",
            new=AsyncMock(side_effect=ledger.async_recorder("gemini")),
        ),
        patch(
            "routes.voice_gen.generate_voice",
            side_effect=ledger.recorder("elevenlabs"),
        ),
        patch(
            "utils.video_pipeline.fetch_runwayml_clip",
            side_effect=ledger.recorder("runway"),
        ),
        patch(
            "utils.video_pipeline._generate_hf_thumbnail_background",
            side_effect=ledger.recorder("huggingface"),
        ),
        patch(
            "httpx.AsyncClient",
            side_effect=ledger.recorder("huggingface"),
        ),
    ]


async def _fake_fetch(scenes, run_id, mode=None, available_credits=None,
                      runway_model=None, max_scenes=None):
    """Gate 5 pattern: stamp stock clip paths onto the REAL ScenePlan
    objects build_scene_plan produced (dicts break make_scene_response,
    which reads scene.idx) and return them."""
    for scene in scenes:
        scene.clip_path = f"/runs/{run_id}_scene_{scene.idx}_stock.mp4"
        scene.credits_cost = 0.0
    return scenes


def test_dry_run_journey_makes_zero_paid_calls(
    scratch_db, provider_ledger, tmp_path
):
    """A5, end to end: plan -> preview -> free video (payload says
    dry_run:false — the env brake must win) -> credits, with every
    provider client recording into one ledger. The journey completes
    and the ledger is empty."""
    from contextlib import ExitStack

    override_get_db, session_factory, owner_id = scratch_db
    app = _generate_app(override_get_db, owner_id)

    with ExitStack() as stack:
        for p in _install_provider_mocks(provider_ledger):
            stack.enter_context(p)
        # The free-video path still needs its local collaborators mocked
        # (they are free/local, not paid providers): stock clips,
        # assembly, asset organizing, and the stock thumbnail.
        stack.enter_context(
            patch(
                "routes.generate.fetch_scene_clips",
                side_effect=_fake_fetch,
            )
        )
        stack.enter_context(
            patch(
                "routes.generate.assemble_video",
                return_value={"video_path": str(tmp_path / "clip.mp4")},
            )
        )
        stack.enter_context(
            patch(
                "routes.generate._organize_run_assets",
                return_value=("run/clip.mp4", None),
            )
        )
        stack.enter_context(
            patch(
                "routes.generate._get_stock_thumbnail",
                new=AsyncMock(return_value="thumb.jpg"),
            )
        )
        stack.enter_context(
            patch(
                "routes.generate.generate_youtube_metadata",
                new=AsyncMock(
                    return_value={"title": "t", "description": "d", "tags": []}
                ),
            )
        )
        # The preview's plan + character image are provider calls in
        # live mode; in dry-run they are skipped, but the plan mock must
        # still answer if the code path asks (it must not reach Claude).
        stack.enter_context(
            patch(
                "routes.generate.generate_video_plan",
                return_value={
                    "final_script": LONG_SCRIPT,
                    "hook": "Hook line that grabs attention fast.",
                    "body": "Body content explaining the value.",
                    "cta": "CTA follow now.",
                    "scenes": [
                        {
                            "scene": 1,
                            "start": 0.0,
                            "end": 5.0,
                            "part": "hook",
                            "visual_description": "person doing a chair stand test",
                            "keywords": ["chair"],
                            "on_screen_text": "Can you pass the test?",
                            "energy": "urgency",
                        }
                    ],
                },
            )
        )

        with TestClient(app, raise_server_exceptions=False) as client:
            plan = client.post(
                "/api/generate/video/plan",
                json={
                    "script": LONG_SCRIPT,
                    "duration_seconds": 15,
                    "niche": "fitness",
                },
            )
            assert plan.status_code == 200, plan.text

            preview = client.post(
                "/api/generate/video/preview",
                json={
                    "script": LONG_SCRIPT,
                    "full_script": LONG_SCRIPT,
                    "hook": "Hook line that grabs attention fast.",
                    "body": "Body content explaining the value.",
                    "cta": "CTA follow now.",
                    "duration_seconds": 15,
                    "niche": "fitness",
                    "scene_mode": "stock",
                    "character_source": "preset",
                },
            )
            assert preview.status_code == 200, preview.text

            free = client.post(
                "/api/generate/video/free",
                json={
                    "script": LONG_SCRIPT,
                    "full_script": LONG_SCRIPT,
                    "hook": "Hook line that grabs attention fast.",
                    "body": "Body content explaining the value.",
                    "cta": "CTA follow now.",
                    "duration_seconds": 15,
                    "niche": "fitness",
                    "scene_mode": "stock",
                    "tts_provider": "free",
                    "dry_run": False,  # env brake must override this
                },
            )
            assert free.status_code == 200, free.text
            assert free.json()["dry_run"] is True

            credits = client.get("/api/generate/video/credits")
            assert credits.status_code == 200, credits.text

    assert provider_ledger.calls == [], provider_ledger.calls


@pytest.mark.asyncio
async def test_dry_run_journey_records_zero_actual_spend(scratch_db):
    """After the dry-run journey, the generation row and every CostLedger
    row for it record zero actual spend — a dry run that silently
    booked planned spend as actual would fail here."""
    from contextlib import ExitStack

    override_get_db, session_factory, owner_id = scratch_db
    app = _generate_app(override_get_db, owner_id)
    ledger = _ProviderLedger()

    with ExitStack() as stack:
        for p in _install_provider_mocks(ledger):
            stack.enter_context(p)
        stack.enter_context(
            patch("routes.generate.fetch_scene_clips", side_effect=_fake_fetch)
        )
        stack.enter_context(
            patch(
                "routes.generate.assemble_video",
                return_value={"video_path": "/tmp/clip.mp4"},
            )
        )
        stack.enter_context(
            patch(
                "routes.generate._organize_run_assets",
                return_value=("run/clip.mp4", None),
            )
        )
        stack.enter_context(
            patch(
                "routes.generate._get_stock_thumbnail",
                new=AsyncMock(return_value="thumb.jpg"),
            )
        )
        stack.enter_context(
            patch(
                "routes.generate.generate_youtube_metadata",
                new=AsyncMock(
                    return_value={"title": "t", "description": "d", "tags": []}
                ),
            )
        )
        with TestClient(app, raise_server_exceptions=False) as client:
            free = client.post(
                "/api/generate/video/free",
                json={
                    "script": LONG_SCRIPT,
                    "full_script": LONG_SCRIPT,
                    "hook": "Hook line that grabs attention fast.",
                    "body": "Body content explaining the value.",
                    "cta": "CTA follow now.",
                    "duration_seconds": 15,
                    "niche": "fitness",
                    "scene_mode": "stock",
                    "tts_provider": "free",
                    "dry_run": False,
                },
            )
            assert free.status_code == 200, free.text

    assert ledger.calls == [], ledger.calls
    async with session_factory() as session:
        gens = (
            await session.execute(
                select(Generation).where(Generation.user_id == owner_id)
            )
        ).scalars().all()
        assert len(gens) == 1
        gen = gens[0]
        assert (gen.runway_credits_used or 0) == 0
        assert (gen.elevenlabs_credits_used or 0) == 0
        assert (gen.total_cost_usd or 0) == 0
        rows = (
            await session.execute(
                select(CostLedger).where(CostLedger.generation_id == gen.id)
            )
        ).scalars().all()
        assert rows, "dry-run must still write ledger rows (planned + actual 0)"
        for row in rows:
            assert (row.credits_actual or 0) == 0
            assert (row.actual_cost_usd or 0) == 0
