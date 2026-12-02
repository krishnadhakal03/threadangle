"""Gate 4 — shadow render removed (Phase 1, task 1.4; acceptance A10).

POST /api/generate/ is a TEXT-generation endpoint. Before Gate 4 it also
synchronously fetched stock clips and ran ffmpeg (assemble_video) on
every call, and returned a video_file. After Gate 4 it returns text
output only: video_file/audio_file are null, and the stock-fetch and
ffmpeg-assemble functions are never called.

The test patches fetch_scene_clips / assemble_video with mocks that
RAISE if called, so any surviving render path fails loudly instead of
silently rendering. ai_generate and the hook-variation call are mocked
(no paid providers); nothing here touches the network.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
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
from models import Generation, User  # noqa: E402


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch DB with one pro user; yields the get_db override + factory."""
    import asyncio

    db_path = tmp_path / "gate4_shadow.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            user = User(
                email="owner@example.test", password_hash="hash", plan="pro",
                usage_count=0, custom_limit=None, voice_learned=False,
                voice_profile=None, niche_tags=None,
                successful_generations_count=0,
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id

    user_id = asyncio.run(_setup())

    async def override_get_db():
        async with session_factory() as session:
            yield session

    yield override_get_db, session_factory, user_id
    asyncio.run(engine.dispose())


def _fake_ai_output():
    return {
        "twitter": "Twitter post about the chair stand test.",
        "linkedin": "LinkedIn post about the chair stand test.",
        "tiktok": "TikTok script about the chair stand test.",
        "final_script": "Do the chair stand test. Stand up and sit down five times.",
        "reels_title": "Chair stand test",
        "reels_description": "Can you pass the test?",
        "reels_hashtags": "#fitness",
        "shorts_title": "Chair stand test",
        "shorts_description": "Can you pass the test?",
        "shorts_tags": "#fitness",
    }


def test_generate_returns_text_only_with_zero_render_calls(scratch_db):
    """POST /api/generate/ with a text input: text outputs returned,
    video_file/audio_file null, and fetch_scene_clips + assemble_video
    never called (they raise if called)."""
    from routes.generate import router as gen_router
    import routes.generate as gen_mod

    override_get_db, session_factory, user_id = scratch_db

    from auth import get_current_user

    app = FastAPI()
    app.include_router(gen_router, prefix="/api/generate")

    async def override_user():
        # The endpoint mutates usage counts on the user object; a stub
        # with the same attributes is enough (it is never added to the
        # request session).
        return SimpleNamespace(
            id=user_id,
            email="owner@example.test",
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

    def _boom_fetch(*args, **kwargs):
        raise AssertionError("shadow render: fetch_scene_clips must not be called")

    def _boom_assemble(*args, **kwargs):
        raise AssertionError("shadow render: assemble_video must not be called")

    with patch.object(gen_mod, "ai_generate", return_value=_fake_ai_output()), \
         patch.object(gen_mod, "generate_all_hook_variations", return_value={}), \
         patch.object(gen_mod, "should_trigger_voice_learning", return_value=False), \
         patch.object(gen_mod, "fetch_scene_clips", new_callable=AsyncMock, side_effect=_boom_fetch), \
         patch.object(gen_mod, "assemble_video", side_effect=_boom_assemble):
        with TestClient(app, raise_server_exceptions=False) as client:
            resp = client.post(
                "/api/generate/",
                json={
                    "input_type": "text",
                    "content": "The chair stand test measures lower-body strength. "
                    "Stand up from a chair five times as fast as you can.",
                    "platforms": ["twitter", "linkedin", "tiktok"],
                    "tone": "informative",
                },
            )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["success"] is True
    # Text output only.
    assert body["data"]["twitter"].startswith("Twitter post")
    assert body["data"]["linkedin"].startswith("LinkedIn post")
    assert body["data"]["tiktok"].startswith("TikTok script")
    assert body["reels_title"] == "Chair stand test"
    # No video produced by this endpoint any more.
    assert body["video_file"] is None
    assert body["audio_file"] is None
    assert "generation_id" in body

    # The saved row carries no video fields either.
    import asyncio

    async def _read_row():
        from sqlalchemy import select

        async with session_factory() as session:
            row = (
                await session.execute(
                    select(Generation).where(Generation.id == body["generation_id"])
                )
            ).scalar_one()
            return row.status, row.video_file, row.video_thumbnail

    status, video_file, thumbnail = asyncio.run(_read_row())
    assert status == "success"
    assert video_file is None
    assert thumbnail is None
