"""Gate 1 — mid-render cancel tests (Phase 3).

The shot-plan worker checks ``batch_is_cancelled()`` before EACH
heavy stage (TTS, per-scene asset prep, assembly), not just once
before the slot. On cancel: the render slot is released, GPU memory
is freed, the plan is marked ``failed`` with reason ``cancelled``
(on the plan object itself — migration 0005), and no partial spend
is recorded.

Cancellation is simulated by patching ``batch_is_cancelled`` with a
side-effect list: call 1 is the pre-slot check, call 2 is before
TTS, call 3 is before asset prep, call 4 is before assembly.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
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

from database import Base  # noqa: E402
from models import BatchJob, Generation, ShotPlan, ShotScene, User  # noqa: E402
from utils import render_guard, shot_plan_render  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPIC = "chair-stand test"


@pytest.fixture
def scratch_db(tmp_path):
    db_path = tmp_path / "gate1_cancel.db"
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
    yield session_factory, owner_id
    asyncio.run(engine.dispose())


@pytest.fixture(autouse=True)
def _reset_render_guard(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_VIDEO_RENDERS", "1")
    render_guard.reset_render_guard_for_tests()
    yield
    render_guard.reset_render_guard_for_tests()


def _make_clip(path: Path, duration: float = 6.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"color=c=0xE8E8E8:s=1080x1920:r=30:d={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(path),
        ],
        check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _make_audio(path: Path, duration: float = 6.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"sine=frequency=440:duration={duration}",
            "-ar", "44100", "-ac", "2", str(path),
        ],
        check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _seed_job(session_factory, owner_id, plan_id, clip_path, planned_duration_s=6.0):
    """Approved plan: matched stock scene (local clip) + motion-plate CTA."""
    batch_id = f"batch_{uuid.uuid4().hex[:12]}"
    scenes = [
        {
            "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
            "narration_text": "Can you pass the chair-stand test?",
            "on_screen_text": "CAN YOU PASS?",
            "visual_description": "Hero close-up mid-test",
            "keywords": ["chair", "stand", "test"],
            "energy": "urgency", "visual_score": 10,
            "asset_source": "stock", "asset_ref": str(clip_path),
            "asset_status": "matched",
        },
        {
            "idx": 1, "start_s": 3.0, "end_s": 6.0, "part": "cta",
            "narration_text": "Try it now and tell us your count.",
            "on_screen_text": "YOUR TURN",
            "visual_description": "Same subject, direct to camera",
            "keywords": ["chair", "stand"],
            "energy": "confidence", "visual_score": 8,
            "asset_source": "motion-plate", "asset_ref": None,
            "asset_status": "fallback-approved",
            "fallback_reason": "no stock clip matched 'chair stand'",
        },
    ]

    async def _run():
        async with session_factory() as session:
            batch = BatchJob(
                id=batch_id, user_id=owner_id, total_videos=1, status="queued",
            )
            session.add(batch)
            generation = Generation(
                user_id=owner_id, input_type="text",
                input_content=TOPIC, topic=TOPIC, status="processing",
                batch_id=batch_id,
            )
            session.add(generation)
            await session.flush()
            plan = ShotPlan(
                id=plan_id, generation_id=generation.id, user_id=owner_id,
                topic=TOPIC, format="bodytruth-test", status="approved",
                planned_duration_s=planned_duration_s,
            )
            session.add(plan)
            await session.flush()
            for spec in scenes:
                session.add(
                    ShotScene(
                        shot_plan_id=plan_id,
                        idx=spec["idx"],
                        start_s=spec["start_s"],
                        end_s=spec["end_s"],
                        part=spec["part"],
                        narration_text=spec["narration_text"],
                        on_screen_text=spec.get("on_screen_text"),
                        visual_description=spec.get("visual_description"),
                        keywords=json.dumps(spec.get("keywords") or []),
                        energy=spec.get("energy"),
                        asset_source=spec.get("asset_source"),
                        asset_ref=spec.get("asset_ref"),
                        asset_status=spec.get("asset_status", "unmatched"),
                        fallback_reason=spec.get("fallback_reason"),
                        visual_score=spec.get("visual_score"),
                        credits_cost=0.0,
                    )
                )
            await session.commit()
            return batch_id, generation.id

    batch_id, generation_id = asyncio.run(_run())
    return plan_id, batch_id, generation_id


def _rows(session_factory, plan_id, generation_id):
    async def _run():
        async with session_factory() as session:
            plan = (
                await session.execute(
                    select(ShotPlan).where(ShotPlan.id == plan_id)
                )
            ).scalar_one()
            generation = (
                await session.execute(
                    select(Generation).where(Generation.id == generation_id)
                )
            ).scalar_one()
            return plan.status, plan.error_message, generation.status, generation.video_file

    return asyncio.run(_run())


def test_cancel_before_tts_releases_slot_and_marks_plan_cancelled(
    scratch_db, tmp_path
):
    """Cancel lands after the slot, before TTS: no TTS burned, slot freed."""
    session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "clip.mp4")
    audio = _make_audio(tmp_path / "narr.mp3")
    plan_id = f"plan_{uuid.uuid4().hex[:12]}"
    _, _, generation_id = _seed_job(session_factory, owner_id, plan_id, clip)

    fake_voice = SimpleNamespace(audio_file=str(audio), provider="edge-tts")
    # Call 1 (pre-slot): not cancelled. Call 2 (before TTS): cancelled.
    with (
        patch.object(
            shot_plan_render, "batch_is_cancelled",
            AsyncMock(side_effect=[False, True]),
        ),
        patch.object(
            shot_plan_render, "generate_voice", return_value=fake_voice
        ) as mock_tts,
    ):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )

    assert result["status"] == "failed"
    assert result["error"] == "cancelled"
    mock_tts.assert_not_called()  # no TTS burned after the cancel
    status, error_message, gen_status, video_file = _rows(
        session_factory, plan_id, generation_id
    )
    assert status == "failed"
    assert error_message == "cancelled"  # on the plan object (0005)
    assert gen_status == "failed"
    assert video_file is None
    assert render_guard._active_renders == 0  # slot released


def test_cancel_mid_render_before_assembly_releases_slot(scratch_db, tmp_path):
    """Cancel lands after TTS + asset prep, before assembly: no video."""
    session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "clip.mp4")
    audio = _make_audio(tmp_path / "narr.mp3")
    plan_id = f"plan_{uuid.uuid4().hex[:12]}"
    _, _, generation_id = _seed_job(session_factory, owner_id, plan_id, clip)

    fake_voice = SimpleNamespace(audio_file=str(audio), provider="edge-tts")
    # Calls 1–3 pass; call 4 (before assembly) is cancelled.
    with (
        patch.object(
            shot_plan_render, "batch_is_cancelled",
            AsyncMock(side_effect=[False, False, False, True]),
        ),
        patch.object(
            shot_plan_render, "generate_voice", return_value=fake_voice
        ) as mock_tts,
    ):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )

    assert result["status"] == "failed"
    assert result["error"] == "cancelled"
    mock_tts.assert_called_once()  # TTS ran before the cancel landed
    status, error_message, gen_status, video_file = _rows(
        session_factory, plan_id, generation_id
    )
    assert status == "failed"
    assert error_message == "cancelled"
    assert gen_status == "failed"
    assert video_file is None  # assembly never ran
    assert render_guard._active_renders == 0  # slot released
