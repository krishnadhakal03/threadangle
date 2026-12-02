"""Gate 6 — shot-plan-aware render worker tests (Phase 2).

Covers ``backend/utils/shot_plan_render.py`` directly (the worker is
a background task — calling it directly is the honest unit level;
the endpoint wiring is covered by ``test_render_endpoint_starts_
worker`` below) plus the render-endpoint wiring:

  * happy path: stock (local clip) + fallback-approved motion-plate
    scenes → real ffmpeg assembly → plan ``done``, Generation
    ``success`` with a real ``video_file``, ledger rows with actual
    spend 0, batch ``done``;
  * worker-level approval check: a draft plan fails VISIBLY (plan +
    Generation ``failed`` with a reason naming the status) and burns
    NO TTS and NO render slot;
  * hero rule: an approved RUNWAY hero scene fails VISIBLY, naming
    the hero scene — no silent downgrade to stock, no TTS burned;
  * defense in depth: an approved plan with an unapproved scene
    (fallback-proposed) fails before the slot / TTS;
  * slot release: an assembly failure still releases the slot;
  * remote stock URL: a stock scene whose ``asset_ref`` is an http
    URL goes through the REAL ``fetch_scene_clips`` download +
    validation path (the download transport is faked to copy a
    fixture clip — no network);
  * endpoint wiring: POST .../render starts the worker (the plan is
    ``done`` and the video exists after the call returns).

TTS is a fixture audio file (``generate_voice`` mocked — Edge TTS is
unreachable from this VM and ElevenLabs is paid). The worker itself
uses the production TTS chain in real runs. No paid provider is
called from any test here (the conftest network guard is the
backstop; Runway's clip fetcher is tripwired in the happy-path
test).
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
from models import (  # noqa: E402
    BatchJob,
    CostLedger,
    Generation,
    JobEvents,
    ShotPlan,
    ShotScene,
    User,
)
from utils import render_guard, shot_plan_render  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPIC = "chair-stand test"


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate6_render.db"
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
def _reset_render_guard(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_VIDEO_RENDERS", "1")
    render_guard.reset_render_guard_for_tests()
    yield
    render_guard.reset_render_guard_for_tests()


def _make_clip(path: Path, duration: float = 6.0) -> Path:
    """Bright 1080x1920 fixture clip (passes the stock luma check)."""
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
    """Fixture narration audio (a tone — content does not matter,
    duration does: it must cover the planned video length)."""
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


def _ffprobe(path: Path) -> dict:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height",
            "-show_entries", "format=duration",
            "-of", "json", str(path),
        ],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return json.loads(out.stdout)


def _seed_job(session_factory, owner_id, plan_id, status="approved",
              scenes=None, planned_duration_s=6.0):
    """Seed an approved ShotPlan + its BatchJob + Generation + scenes.

    Default: 2 scenes over 6s — a matched stock scene (local clip
    path, set by the caller via ``asset_ref``) and a fallback-approved
    motion-plate scene. Returns (plan_id, batch_id, generation_id,
    scene_ids).
    """
    if scenes is None:
        scenes = [
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock",
                "asset_ref": None,  # caller fills in the fixture clip
                "asset_status": "matched",
            },
            {
                "idx": 1, "start_s": 3.0, "end_s": 6.0, "part": "cta",
                "narration_text": "Try it now and tell us your count.",
                "on_screen_text": "YOUR TURN",
                "visual_description": "Same subject, direct to camera",
                "keywords": ["chair", "stand"],
                "energy": "confidence", "visual_score": 8,
                "asset_source": "motion-plate",
                "asset_ref": None,
                "asset_status": "fallback-approved",
                "fallback_reason": "no stock clip matched 'chair stand'",
            },
        ]
    batch_id = f"batch_{uuid.uuid4().hex[:12]}"

    async def _run():
        async with session_factory() as session:
            batch = BatchJob(
                id=batch_id, user_id=owner_id, total_videos=1,
                status="queued",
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
                topic=TOPIC, format="bodytruth-test", status=status,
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
            rows = (
                await session.execute(
                    select(ShotScene.id)
                    .where(ShotScene.shot_plan_id == plan_id)
                    .order_by(ShotScene.idx)
                )
            ).scalars().all()
            return batch_id, generation.id, rows

    batch_id, generation_id, scene_ids = asyncio.run(_run())
    return plan_id, batch_id, generation_id, scene_ids


def _rows(session_factory, model, **filters):
    async def _run():
        async with session_factory() as session:
            q = select(model)
            for key, value in filters.items():
                q = q.where(getattr(model, key) == value)
            return (await session.execute(q)).scalars().all()

    return asyncio.run(_run())


def _plan(session_factory, plan_id):
    return _rows(session_factory, ShotPlan, id=plan_id)[0]


def _generation(session_factory, generation_id):
    return _rows(session_factory, Generation, id=generation_id)[0]


def _cleanup_run_files(video_path: str | None) -> None:
    """Remove the run's outputs (video/ass/thumbnail/raw/temp) so
    the repo tree stays clean — outputs live under the gitignored
    backend/generated_videos/ either way."""
    if not video_path:
        return
    run_id = Path(video_path).stem
    base = BACKEND_DIR / "generated_videos"
    for sub in ("", "raw", "temp"):
        d = base / sub if sub else base
        if not d.exists():
            continue
        for p in d.glob(f"*{run_id}*"):
            try:
                p.unlink()
            except OSError:
                pass


# ── Happy path ──────────────────────────────────────────────────────────────

def test_worker_renders_stock_plus_motion_plate_plan(scratch_db, tmp_path):
    """Stock scene + fallback-approved motion-plate scene → real
    ffmpeg assembly, plan done, Generation success, ledger actuals 0."""
    _, session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=6.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _seed_job(session_factory, owner_id, plan_id, scenes=[
        {
            "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
            "narration_text": "Can you pass the chair-stand test?",
            "on_screen_text": "CAN YOU PASS?",
            "visual_description": "Hero close-up mid-test",
            "keywords": ["chair", "stand", "test"],
            "energy": "urgency", "visual_score": 10,
            "asset_source": "stock", "asset_ref": str(clip),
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
    ])
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    video_path = None
    try:
        with (
            patch.object(shot_plan_render, "generate_voice", tts),
            patch(
                "utils.video_pipeline.fetch_runwayml_clip",
                side_effect=RuntimeError("Runway must never be called"),
            ),
        ):
            result = asyncio.run(
                shot_plan_render.run_shot_plan_render(
                    plan_id, owner_id, session_factory=session_factory
                )
            )
        assert result["status"] == "done", result
        video_path = result["video_file"]
        assert Path(video_path).exists()

        probe = _ffprobe(Path(video_path))
        video_stream = next(
            s for s in probe["streams"] if s["codec_type"] == "video"
        )
        assert (video_stream["width"], video_stream["height"]) == (1080, 1920)
        assert any(s["codec_type"] == "audio" for s in probe["streams"])
        assert abs(float(probe["format"]["duration"]) - 6.0) <= 0.5

        plan = _plan(session_factory, plan_id)
        assert plan.status == "done"
        assert plan.measured_duration_s is not None
        assert abs(plan.measured_duration_s - 6.0) <= 0.5
        gen = _generation(
            session_factory,
            _rows(session_factory, Generation)[0].id,
        )
        assert gen.status == "success"
        assert gen.video_file == video_path
        assert (gen.runway_credits_used or 0) == 0
        assert (gen.elevenlabs_credits_used or 0) == 0
        assert (gen.total_cost_usd or 0) == 0
        rows = _rows(session_factory, CostLedger, generation_id=gen.id)
        assert {r.provider for r in rows} == {"elevenlabs", "runway"}
        for row in rows:
            assert (row.credits_actual or 0) == 0
            assert (row.actual_cost_usd or 0) == 0
        batches = _rows(session_factory, BatchJob)
        assert len(batches) == 1 and batches[0].status == "done"
        events = _rows(session_factory, JobEvents)
        assert any(
            e.stage == "shot-plan-render" and e.status == "render-done"
            for e in events
        )
        tts.assert_called_once()
        # The slot is released on the success path too.
        assert render_guard._active_renders == 0
    finally:
        _cleanup_run_files(video_path)


# ── Worker-level checks (before slot / TTS) ─────────────────────────────────

def test_worker_rejects_unapproved_plan_without_tts_or_slot(
    scratch_db, tmp_path
):
    """A draft plan fails VISIBLY at the worker level: plan +
    Generation failed with a reason naming the status, zero TTS
    calls, zero slot held."""
    _, session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=6.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, _, generation_id, _ = _seed_job(
        session_factory, owner_id, plan_id, status="draft",
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock", "asset_ref": str(clip),
                "asset_status": "matched",
            },
        ],
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    with patch.object(shot_plan_render, "generate_voice", tts):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "failed", result
    assert "approved" in result["error"]
    assert "draft" in result["error"]
    assert _plan(session_factory, plan_id).status == "failed"
    gen = _generation(session_factory, generation_id)
    assert gen.status == "failed"
    assert "approved" in (gen.error_message or "")
    assert _rows(session_factory, BatchJob)[0].status == "failed"
    tts.assert_not_called()
    assert render_guard._active_renders == 0


def test_worker_fails_visibly_on_approved_hero_scene(scratch_db, tmp_path):
    """Phase 3, Gate 2: a RUNWAY hero scene whose per-scene
    ``approved`` flag is NOT set cannot render — the worker fails
    VISIBLY, naming the hero scene — no silent downgrade to stock,
    no TTS burned, no Runway call, slot never acquired. (Phase 2
    failed every hero scene; Gate 2 generates approved heroes and
    keeps this failure for unapproved ones. The seed below leaves
    ``approved`` at its False default, as a plan that was never
    approved scene-by-scene would.)"""
    _, session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=6.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, _, generation_id, _ = _seed_job(
        session_factory, owner_id, plan_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "runway", "asset_ref": "runway:gen4.5",
                "asset_status": "matched", "credits_cost": 36.0,
            },
            {
                "idx": 1, "start_s": 3.0, "end_s": 6.0, "part": "body",
                "narration_text": "Stand up and sit down five times.",
                "on_screen_text": "5 TIMES",
                "visual_description": "Same subject, attempt in progress",
                "keywords": ["chair", "stand"],
                "energy": "curiosity", "visual_score": 7,
                "asset_source": "stock", "asset_ref": str(clip),
                "asset_status": "matched",
            },
        ],
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    with patch.object(shot_plan_render, "generate_voice", tts):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "failed", result
    assert "hero" in result["error"].lower()
    assert "scene 0" in result["error"]
    assert _plan(session_factory, plan_id).status == "failed"
    gen = _generation(session_factory, generation_id)
    assert gen.status == "failed"
    assert "hero" in (gen.error_message or "").lower()
    tts.assert_not_called()
    assert render_guard._active_renders == 0


def test_worker_fails_visibly_on_unapproved_scene(scratch_db, tmp_path):
    """Defense in depth: an approved plan with a still
    fallback-proposed scene fails before the slot / TTS, naming the
    scene — the endpoint's approve gate is not the only check."""
    _, session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=6.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, _, generation_id, _ = _seed_job(
        session_factory, owner_id, plan_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock", "asset_ref": str(clip),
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
                "asset_status": "fallback-proposed",
                "fallback_reason": "no stock clip matched 'chair stand'",
            },
        ],
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    with patch.object(shot_plan_render, "generate_voice", tts):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "failed", result
    assert "scene 1" in result["error"]
    assert "fallback-proposed" in result["error"]
    assert _plan(session_factory, plan_id).status == "failed"
    assert _generation(session_factory, generation_id).status == "failed"
    tts.assert_not_called()
    assert render_guard._active_renders == 0


def test_worker_releases_slot_when_assembly_fails(scratch_db, tmp_path):
    """An assembly failure still releases the render slot and marks
    the plan + Generation failed with the reason."""
    _, session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=6.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, _, generation_id, _ = _seed_job(
        session_factory, owner_id, plan_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 6.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock", "asset_ref": str(clip),
                "asset_status": "matched",
            },
        ],
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    with (
        patch.object(shot_plan_render, "generate_voice", tts),
        patch.object(
            shot_plan_render, "assemble_video",
            side_effect=RuntimeError("boom in assembly"),
        ),
    ):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "failed", result
    assert "boom in assembly" in result["error"]
    assert _plan(session_factory, plan_id).status == "failed"
    assert _generation(session_factory, generation_id).status == "failed"
    assert render_guard._active_renders == 0


def test_worker_fetches_remote_stock_url_via_fetch_scene_clips(
    scratch_db, tmp_path
):
    """A stock scene whose asset_ref is an http URL goes through the
    REAL fetch_scene_clips download + validation path (only the
    download transport is faked — it copies a fixture clip instead
    of hitting the network)."""
    _, session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=6.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, _, generation_id, _ = _seed_job(
        session_factory, owner_id, plan_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 6.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock",
                "asset_ref": "https://example.test/clip-hero.mp4",
                "asset_status": "matched",
            },
        ],
    )

    async def _fake_download(url, destination, client=None):
        import shutil

        shutil.copyfile(clip, destination)

    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    video_path = None
    try:
        with (
            patch.object(shot_plan_render, "generate_voice", tts),
            patch(
                "utils.video_pipeline._download_file",
                side_effect=_fake_download,
            ),
        ):
            result = asyncio.run(
                shot_plan_render.run_shot_plan_render(
                    plan_id, owner_id, session_factory=session_factory
                )
            )
        assert result["status"] == "done", result
        video_path = result["video_file"]
        assert Path(video_path).exists()
        assert _plan(session_factory, plan_id).status == "done"
        assert _generation(session_factory, generation_id).status == "success"
    finally:
        _cleanup_run_files(video_path)


# ── Endpoint wiring ─────────────────────────────────────────────────────────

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


def test_render_endpoint_starts_worker(scratch_db, tmp_path):
    """POST .../render starts the shot-plan-aware worker: after the
    call returns, the plan is done and the video exists. (TestClient
    awaits background tasks, so the worker has finished by the time
    the response is back.)"""
    override_get_db, session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=6.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, _, generation_id, _ = _seed_job(
        session_factory, owner_id, plan_id,
        scenes=[
            {
                "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
                "narration_text": "Can you pass the chair-stand test?",
                "on_screen_text": "CAN YOU PASS?",
                "visual_description": "Hero close-up mid-test",
                "keywords": ["chair", "stand", "test"],
                "energy": "urgency", "visual_score": 10,
                "asset_source": "stock", "asset_ref": str(clip),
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
        ],
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    app = _make_app(override_get_db, owner_id)
    video_path = None
    try:
        with (
            patch.object(shot_plan_render, "generate_voice", tts),
            patch.object(
                shot_plan_render, "AsyncSessionLocal", session_factory
            ),
            patch(
                "utils.video_pipeline.fetch_runwayml_clip",
                side_effect=RuntimeError("Runway must never be called"),
            ),
        ):
            with TestClient(app, raise_server_exceptions=False) as client:
                resp = client.post(
                    f"/api/creative/shot-plan/{plan_id}/render",
                    headers={"Idempotency-Key": "render-key-worker"},
                )
                assert resp.status_code == 200, resp.text
                assert resp.json()["status"] == "rendering"
        # The background worker has finished by now (TestClient
        # awaits background tasks before returning). NOTE: the render
        # endpoint creates its OWN Generation and re-points the plan
        # at it (Gate 4) — the seeded Generation is superseded, so
        # the assertions below follow plan.generation_id, not the
        # seeded id.
        plan = _plan(session_factory, plan_id)
        assert plan.status == "done", plan.status
        gen = _generation(session_factory, plan.generation_id)
        assert gen.status == "success"
        video_path = gen.video_file
        assert video_path and Path(video_path).exists()
        # The endpoint created a NEW batch for the render (like the
        # new Generation above) — follow gen.batch_id, not the seed.
        assert _rows(session_factory, BatchJob, id=gen.batch_id)[0].status == "done"
    finally:
        _cleanup_run_files(video_path)
