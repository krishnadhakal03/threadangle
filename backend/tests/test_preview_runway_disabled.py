"""Phase 2 — the Runway generate-from-preview path is DISABLED (quarantined).

The Runway branch charged Runway credits and marked generations "success"
while returning no watchable video (a JSON list of clip URLs in
video_file — no stitching, no audio, no captions). The route rejects any
request with a non-stock scene with HTTP 410 before any DB row, log line,
or spend; the worker fails fast with the same message if it is ever
reached with non-stock scenes. Stock-only previews still render (that
path demonstrably works — it produces a real MP4).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks, HTTPException

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Gate 2: auth.py / utils/encryption.py fail fast at import when JWT_SECRET /
# ENCRYPTION_KEY are unset, so tests that import app modules set dummies.
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault("ENCRYPTION_KEY", "oVh1jVPegT55NXD44C49ygRAInnGDy4N6jFDMUC68_o=")


def _owner():
    return SimpleNamespace(id=1, email="krishna.dhakal03@gmail.com")


def _db():
    db = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    return db


def _request(scenes, dry_run=False):
    from routes.generate import GenerateFromPreviewRequest

    return GenerateFromPreviewRequest(
        preview_id="preview_test",
        approved_scenes=scenes,
        dry_run=dry_run,
        script="This is the test line for a short free footage render with enough detail to pass the live render quality guard.",
        tts_provider="free",
    )


def _scene(method):
    scene = {
        "duration": 5,
        "subtitle": "This is the test line.",
        "description": "person working at laptop",
    }
    if method is not None:
        scene["method"] = method
    return scene


@pytest.fixture(autouse=True)
def render_env(monkeypatch):
    monkeypatch.setenv("ENABLE_SERVER_VIDEO_RENDERING", "true")
    monkeypatch.setenv("VIDEO_RENDER_ALLOWED_USER_EMAIL", "krishna.dhakal03@gmail.com")
    monkeypatch.setenv("ENABLE_BETA_WAITLIST_MODE", "true")
    monkeypatch.setenv("BETA_FULL_ACCESS_EMAILS", "krishna.dhakal03@gmail.com")
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["generate", "extend", None])
async def test_non_stock_scene_returns_410_before_any_db_work(method):
    import routes.generate as generate

    db = _db()
    tasks = BackgroundTasks()
    with pytest.raises(HTTPException) as exc:
        await generate.generate_video_from_preview(
            request=_request([_scene(method)]),
            background_tasks=tasks,
            current_user=_owner(),
            db=db,
        )
    assert exc.value.status_code == 410
    assert "disabled" in exc.value.detail.lower()
    assert "Runway" in exc.value.detail
    # Nothing was persisted, queued, or spent: the rejection happens
    # before the Generation row, the background task, and the slot.
    db.add.assert_not_called()
    db.commit.assert_not_awaited()
    assert tasks.tasks == []


@pytest.mark.asyncio
async def test_mixed_stock_and_runway_scene_returns_410():
    import routes.generate as generate

    with pytest.raises(HTTPException) as exc:
        await generate.generate_video_from_preview(
            request=_request([_scene("stock"), _scene("generate")]),
            background_tasks=BackgroundTasks(),
            current_user=_owner(),
            db=_db(),
        )
    assert exc.value.status_code == 410


@pytest.mark.asyncio
async def test_stock_only_scene_still_passes_the_gate(monkeypatch):
    import routes.generate as generate

    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    monkeypatch.setattr(
        generate, "acquire_render_slot", AsyncMock(return_value=object())
    )
    db = _db()

    async def refresh(obj):
        obj.id = 123

    db.refresh = AsyncMock(side_effect=refresh)
    response = await generate.generate_video_from_preview(
        request=_request([_scene("stock")], dry_run=True),
        background_tasks=BackgroundTasks(),
        current_user=_owner(),
        db=db,
    )
    assert response["status"] == "queued"
    assert response["effective_dry_run"] is True
    db.add.assert_called_once()


@pytest.mark.asyncio
async def test_worker_never_reaches_runway_for_non_stock_scenes(monkeypatch):
    """Defense in depth: even a direct call to the background worker with
    non-stock scenes must fail fast without instantiating the Runway
    client (no credits spent)."""
    import routes.generate as generate

    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")

    generation = SimpleNamespace(
        id=7,
        status="queued",
        error_message=None,
        progress_json=None,
        current_stage=None,
        video_plan_json=None,
    )
    user = SimpleNamespace(id=1, email="krishna.dhakal03@gmail.com")

    class _Result:
        def __init__(self, value):
            self._value = value

        def scalar_one_or_none(self):
            return self._value

    session = AsyncMock()
    session.commit = AsyncMock()
    # First execute loads the Generation row, second loads the User.
    session.execute = AsyncMock(
        side_effect=[_Result(generation), _Result(user)]
    )

    class _SessionCM:
        async def __aenter__(self):
            return session

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(generate, "AsyncSessionLocal", lambda: _SessionCM())
    runway_client = MagicMock()
    monkeypatch.setattr(generate, "RunwayMLClient", runway_client)

    await generate.generate_video_from_approved_preview(
        generation_id=7,
        preview_id="preview_test",
        scenes=[_scene("generate")],
        user_id=1,
        dry_run=False,
        script="test script",
        tts_provider="free",
    )

    runway_client.assert_not_called()
    assert generation.status == "failed"
    assert "disabled" in (generation.error_message or "").lower()
