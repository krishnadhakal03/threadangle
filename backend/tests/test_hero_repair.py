"""Gate 2 (Phase 3) — Runway hero repair tests.

Covers ``backend/utils/shot_plan_render.py``'s hero generation: an
approved Runway hero scene now renders instead of failing visibly
(Phase 2 behaviour, preserved for UNAPPROVED heroes).

  * mocked Runway client returning a fixture MP4 → render succeeds,
    the hero clip is present in the assembled output (distinct clip
    colour at the hero scene's timestamps, ffprobe: scene duration
    covered), the ledger shows Runway actuals > 0 matching the mocked
    credits, and a ``hero-clip`` job_event names the downloaded file;
  * mocked Runway failure (quota) → render fails VISIBLY naming the
    scene, ledger shows 0 actuals, no stock clip substituted, no TTS
    burned, ``ShotPlan.error_message`` records the reason;
  * unapproved hero → visible failure (existing Phase 2 behaviour
    preserved), no Runway call, no TTS;
  * retry → one ledger row (``record_costs`` upsert, never
    double-records);
  * image-to-video: a scene whose asset_ref names a local plate image
    goes through ``RunwayMLClient.image_to_video`` and the returned
    URL is downloaded to the hero path;
  * helper units: duration bucketing, model resolution, plate
    detection.

The Runway client is mocked in every test (no paid provider is
called; the conftest network guard is the backstop). ffmpeg is real.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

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
from utils.runwayml_client import RunwayMLQuotaError  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPIC = "chair-stand test"

#: Mocked Runway actuals: a 5s gen4.5 clip at 12 cr/s.
MOCKED_CREDITS = 60.0
#: Hero fixture colour (red) vs stock fixture colour (light grey):
#: the assembled output must show red during the hero scene and
#: grey during the stock scene — proof the hero clip is really in it.
HERO_COLOR = "0xE84040"
STOCK_COLOR = "0xE8E8E8"


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate2_hero.db"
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


def _make_clip(path: Path, duration: float = 5.0, color: str = HERO_COLOR) -> Path:
    """Bright 1080x1920 fixture clip (passes the stock luma check)."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"color=c={color}:s=1080x1920:r=30:d={duration}",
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


def _make_plate(path: Path) -> Path:
    """Fixture plate image for the image-to-video path."""
    from PIL import Image

    Image.new("RGB", (720, 1280), (200, 40, 40)).save(path)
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


def _mean_color(video: Path, at_s: float) -> tuple[int, int, int]:
    """Mean RGB of one frame of ``video`` at ``at_s`` seconds."""
    from PIL import Image

    frame = video.parent / f"_probe_{video.stem}_{at_s}.png"
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-ss", str(at_s), "-i", str(video),
            "-frames:v", "1", str(frame),
        ],
        check=True, timeout=30,
    )
    try:
        img = Image.open(frame).convert("RGB")
        # Downscale to 1x1: the mean colour (solid fixture clips stay
        # solid; the burned-in caption text is a small fraction).
        return img.resize((1, 1)).getpixel((0, 0))
    finally:
        frame.unlink(missing_ok=True)


def _seed_job(session_factory, owner_id, plan_id, scenes, planned_duration_s=6.0):
    """Seed an approved ShotPlan + its BatchJob + Generation + scenes.

    Unlike the Gate 6 helper, this one honours per-scene
    ``approved`` and ``credits_cost`` from the spec — the hero gate
    turns on the per-scene approval flag.
    """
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
                        asset_status=spec.get("asset_status", "matched"),
                        fallback_reason=spec.get("fallback_reason"),
                        visual_score=spec.get("visual_score"),
                        credits_cost=float(spec.get("credits_cost") or 0.0),
                        approved=bool(spec.get("approved", False)),
                    )
                )
            await session.commit()
            return batch_id, generation.id

    return asyncio.run(_run())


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


def _reset_for_retry(session_factory, plan_id, generation_id):
    """Put a done plan + successful Generation back to approved /
    processing so the worker can run again on the SAME rows (the
    retry case — a new Generation is NOT created)."""
    async def _run():
        async with session_factory() as session:
            plan = (
                await session.execute(
                    select(ShotPlan).where(ShotPlan.id == plan_id)
                )
            ).scalar_one()
            plan.status = "approved"
            generation = (
                await session.execute(
                    select(Generation).where(Generation.id == generation_id)
                )
            ).scalar_one()
            generation.status = "processing"
            await session.commit()

    asyncio.run(_run())


def _cleanup_run_files(video_path: str | None) -> None:
    """Remove the run's outputs, INCLUDING the hero-clip subdir
    (backend/generated_videos/<run_id>/hero_<idx>.mp4)."""
    if not video_path:
        return
    run_id = Path(video_path).stem
    run_dir = BACKEND_DIR / "generated_videos" / run_id
    shutil.rmtree(run_dir, ignore_errors=True)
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


def _hero_scenes(hero_ref="runway:gen4.5", approved=True, stock_clip=None):
    return [
        {
            "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
            "narration_text": "Can you pass the chair-stand test?",
            "on_screen_text": "CAN YOU PASS?",
            "visual_description": "Hero close-up mid-test",
            "keywords": ["chair", "stand", "test"],
            "energy": "urgency", "visual_score": 10,
            "asset_source": "runway", "asset_ref": hero_ref,
            "asset_status": "matched", "credits_cost": 36.0,
            "approved": approved,
        },
        {
            "idx": 1, "start_s": 3.0, "end_s": 6.0, "part": "body",
            "narration_text": "Stand up and sit down five times.",
            "on_screen_text": "5 TIMES",
            "visual_description": "Same subject, attempt in progress",
            "keywords": ["chair", "stand"],
            "energy": "curiosity", "visual_score": 7,
            "asset_source": "stock", "asset_ref": stock_clip,
            "asset_status": "matched",
        },
    ]


def _mock_runway_text(hero_clip: Path):
    """Mock RunwayMLClient class (credits) + fetch_runwayml_clip
    (copies the fixture to the hero path). Returns (client mock,
    fetch mock) as context managers to nest with ``patch``."""
    mock_client_cls = MagicMock()
    mock_client_cls.return_value._calculate_credits.return_value = MOCKED_CREDITS

    def _fake_fetch(prompt, out_path, *args, **kwargs):
        assert "Hero close-up" in prompt, (
            "text-to-video must use the scene's visual description, "
            f"got prompt {prompt!r}"
        )
        assert str(out_path).endswith("hero_0.mp4"), (
            f"hero clip must land at hero_0.mp4, got {out_path}"
        )
        shutil.copyfile(hero_clip, out_path)
        return str(out_path)

    fetch_mock = MagicMock(side_effect=_fake_fetch)
    return (
        patch.object(shot_plan_render, "RunwayMLClient", mock_client_cls),
        patch.object(shot_plan_render, "fetch_runwayml_clip", fetch_mock),
        mock_client_cls,
        fetch_mock,
    )


def _run_worker(session_factory, plan_id, owner_id):
    return asyncio.run(
        shot_plan_render.run_shot_plan_render(
            plan_id, owner_id, session_factory=session_factory
        )
    )


# ── Happy path: mocked Runway → real ffmpeg assembly ────────────────────────

def test_approved_hero_renders_with_mocked_runway(scratch_db, tmp_path):
    """Approved hero scene + mocked Runway returning a fixture MP4 →
    render succeeds, the hero clip is IN the assembled output (red
    during the hero scene, grey during the stock scene), the ledger
    shows Runway actuals matching the mocked credits, and a
    hero-clip job_event names the downloaded file."""
    session_factory, owner_id = scratch_db
    hero_clip = _make_clip(tmp_path / "fixture-hero.mp4", duration=5.0, color=HERO_COLOR)
    stock_clip = _make_clip(tmp_path / "fixture-stock.mp4", duration=6.0, color=STOCK_COLOR)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, generation_id = _seed_job(
        session_factory, owner_id, plan_id,
        _hero_scenes(stock_clip=str(stock_clip)),
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    video_path = None
    try:
        client_patch, fetch_patch, _cls, fetch_mock = _mock_runway_text(hero_clip)
        with (
            patch.object(shot_plan_render, "generate_voice", tts),
            client_patch,
            fetch_patch,
        ):
            result = _run_worker(session_factory, plan_id, owner_id)
        assert result["status"] == "done", result
        video_path = result["video_file"]
        assert Path(video_path).exists()

        probe = _ffprobe(Path(video_path))
        video_stream = next(
            s for s in probe["streams"] if s["codec_type"] == "video"
        )
        assert (video_stream["width"], video_stream["height"]) == (1080, 1920)
        assert any(s["codec_type"] == "audio" for s in probe["streams"])
        # Scene duration covered: hero 0–3s + stock 3–6s.
        assert abs(float(probe["format"]["duration"]) - 6.0) <= 0.5

        # The hero clip file itself, at the Gate 2 path.
        run_id = Path(video_path).stem
        hero_path = BACKEND_DIR / "generated_videos" / run_id / "hero_0.mp4"
        assert hero_path.exists()
        assert abs(float(_ffprobe(hero_path)["format"]["duration"]) - 5.0) <= 0.5

        # The hero clip is really in the output, at the right place:
        # red during the hero scene, grey during the stock scene.
        r, g, b = _mean_color(Path(video_path), 1.0)
        assert r > 150 and r - g > 50, f"hero scene not red at t=1s: {(r, g, b)}"
        r, g, b = _mean_color(Path(video_path), 4.0)
        assert r > 200 and abs(r - g) < 15, f"stock scene not grey at t=4s: {(r, g, b)}"

        plan = _plan(session_factory, plan_id)
        assert plan.status == "done"
        gen = _generation(session_factory, generation_id)
        assert gen.status == "success"
        assert gen.video_file == video_path
        assert (gen.runway_credits_used or 0) == MOCKED_CREDITS
        assert (gen.total_cost_usd or 0) == round(MOCKED_CREDITS * 0.01, 4)
        rows = _rows(session_factory, CostLedger, generation_id=gen.id)
        runway_rows = [r for r in rows if r.provider == "runway"]
        assert len(runway_rows) == 1
        assert runway_rows[0].credits_planned == 36.0
        assert runway_rows[0].credits_actual == MOCKED_CREDITS
        assert runway_rows[0].actual_cost_usd == round(MOCKED_CREDITS * 0.01, 4)
        events = _rows(session_factory, JobEvents)
        hero_events = [e for e in events if e.status == "hero-clip"]
        assert len(hero_events) == 1
        assert "hero_0.mp4" in (hero_events[0].detail or "")
        assert "scene 0" in (hero_events[0].detail or "")
        fetch_mock.assert_called_once()
        tts.assert_called_once()
        assert render_guard._active_renders == 0
    finally:
        _cleanup_run_files(video_path)


# ── Failure modes: visible, never silent ────────────────────────────────────

def test_mocked_runway_failure_fails_visibly(scratch_db, tmp_path):
    """Mocked Runway quota failure → render fails VISIBLY naming the
    hero scene, ledger shows 0 actuals, no stock clip substituted,
    no TTS burned, reason recorded on ShotPlan.error_message."""
    session_factory, owner_id = scratch_db
    stock_clip = _make_clip(tmp_path / "fixture-stock.mp4", duration=6.0, color=STOCK_COLOR)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, generation_id = _seed_job(
        session_factory, owner_id, plan_id,
        _hero_scenes(stock_clip=str(stock_clip)),
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    with (
        patch.object(shot_plan_render, "generate_voice", tts),
        patch.object(
            shot_plan_render, "fetch_runwayml_clip",
            side_effect=RunwayMLQuotaError(
                "RunwayML quota exceeded or payment required."
            ),
        ),
        patch.object(
            shot_plan_render, "fetch_scene_clips",
            side_effect=AssertionError(
                "stock must never be fetched when the hero fails"
            ),
        ),
    ):
        result = _run_worker(session_factory, plan_id, owner_id)
    assert result["status"] == "failed", result
    assert "hero" in result["error"].lower()
    assert "scene 0" in result["error"]
    assert "quota" in result["error"].lower()
    plan = _plan(session_factory, plan_id)
    assert plan.status == "failed"
    assert "hero" in (plan.error_message or "").lower()
    assert "scene 0" in (plan.error_message or "")
    gen = _generation(session_factory, generation_id)
    assert gen.status == "failed"
    assert not gen.video_file
    rows = _rows(session_factory, CostLedger, generation_id=gen.id)
    assert all((r.credits_actual or 0) == 0 for r in rows)
    assert (gen.runway_credits_used or 0) == 0
    events = _rows(session_factory, JobEvents)
    assert not [e for e in events if e.status == "hero-clip"]
    assert not [e for e in events if e.status == "render-done"]
    tts.assert_not_called()
    assert render_guard._active_renders == 0


def test_unapproved_hero_fails_visibly_without_runway_call(
    scratch_db, tmp_path
):
    """Unapproved hero scene → visible failure (existing Phase 2
    behaviour preserved): names the scene, no Runway call, no TTS,
    slot never acquired."""
    session_factory, owner_id = scratch_db
    stock_clip = _make_clip(tmp_path / "fixture-stock.mp4", duration=6.0, color=STOCK_COLOR)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, generation_id = _seed_job(
        session_factory, owner_id, plan_id,
        _hero_scenes(approved=False, stock_clip=str(stock_clip)),
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    with (
        patch.object(shot_plan_render, "generate_voice", tts),
        patch.object(
            shot_plan_render, "fetch_runwayml_clip",
            side_effect=AssertionError("Runway must never be called"),
        ),
        patch.object(
            shot_plan_render, "RunwayMLClient",
            side_effect=AssertionError("Runway must never be called"),
        ),
    ):
        result = _run_worker(session_factory, plan_id, owner_id)
    assert result["status"] == "failed", result
    assert "hero" in result["error"].lower()
    assert "scene 0" in result["error"]
    assert "not approved" in result["error"].lower()
    plan = _plan(session_factory, plan_id)
    assert plan.status == "failed"
    assert "hero" in (plan.error_message or "").lower()
    gen = _generation(session_factory, generation_id)
    assert gen.status == "failed"
    tts.assert_not_called()
    assert render_guard._active_renders == 0


# ── Retry: one ledger row ───────────────────────────────────────────────────

def test_retry_upserts_one_ledger_row(scratch_db, tmp_path):
    """The same plan rendered twice (same Generation) → exactly ONE
    runway ledger row, actuals still the mocked credits — a retried
    render upserts, never double-records."""
    session_factory, owner_id = scratch_db
    hero_clip = _make_clip(tmp_path / "fixture-hero.mp4", duration=5.0, color=HERO_COLOR)
    stock_clip = _make_clip(tmp_path / "fixture-stock.mp4", duration=6.0, color=STOCK_COLOR)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, generation_id = _seed_job(
        session_factory, owner_id, plan_id,
        _hero_scenes(stock_clip=str(stock_clip)),
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    video_paths: list[str] = []
    try:
        for _ in range(2):
            client_patch, fetch_patch, _, _ = _mock_runway_text(hero_clip)
            with (
                patch.object(shot_plan_render, "generate_voice", tts),
                client_patch,
                fetch_patch,
            ):
                result = _run_worker(session_factory, plan_id, owner_id)
            assert result["status"] == "done", result
            video_paths.append(result["video_file"])
            _reset_for_retry(session_factory, plan_id, generation_id)
        rows = _rows(session_factory, CostLedger, generation_id=generation_id)
        runway_rows = [r for r in rows if r.provider == "runway"]
        assert len(runway_rows) == 1
        assert runway_rows[0].credits_actual == MOCKED_CREDITS
        elevenlabs_rows = [r for r in rows if r.provider == "elevenlabs"]
        assert len(elevenlabs_rows) == 1
        gen = _generation(session_factory, generation_id)
        assert (gen.runway_credits_used or 0) == MOCKED_CREDITS
    finally:
        for vp in video_paths:
            _cleanup_run_files(vp)


# ── Image-to-video: scene plate ─────────────────────────────────────────────

def test_hero_with_plate_uses_image_to_video(scratch_db, tmp_path):
    """A hero scene whose asset_ref names an existing local plate
    image goes through RunwayMLClient.image_to_video; the returned
    URL is downloaded to the hero path and the ledger records the
    client-reported credits."""
    session_factory, owner_id = scratch_db
    hero_clip = _make_clip(tmp_path / "fixture-hero.mp4", duration=5.0, color=HERO_COLOR)
    stock_clip = _make_clip(tmp_path / "fixture-stock.mp4", duration=6.0, color=STOCK_COLOR)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plate = _make_plate(tmp_path / "plate.png")
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, generation_id = _seed_job(
        session_factory, owner_id, plan_id,
        _hero_scenes(hero_ref=str(plate), stock_clip=str(stock_clip)),
    )
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    mock_client_cls = MagicMock()
    mock_client = mock_client_cls.return_value
    mock_client.image_to_video = AsyncMock(
        return_value={
            "video_url": "https://example.test/hero.mp4",
            "credits_used": MOCKED_CREDITS,
            "duration": 5,
            "method": "image_to_video",
        }
    )
    fake_dl = SimpleNamespace(
        status_code=200, content=hero_clip.read_bytes()
    )
    video_path = None
    try:
        with (
            patch.object(shot_plan_render, "generate_voice", tts),
            patch.object(
                shot_plan_render, "RunwayMLClient", mock_client_cls
            ),
            patch.object(
                shot_plan_render, "fetch_runwayml_clip",
                side_effect=AssertionError(
                    "text-to-video must not run when a plate exists"
                ),
            ),
            patch.object(
                shot_plan_render.requests, "get", return_value=fake_dl
            ) as dl_mock,
        ):
            result = _run_worker(session_factory, plan_id, owner_id)
        assert result["status"] == "done", result
        video_path = result["video_file"]
        mock_client.image_to_video.assert_awaited_once()
        call = mock_client.image_to_video.await_args
        assert call.kwargs["duration"] == 5
        assert call.kwargs["model"] == "gen4.5"
        # image (args[0]) + prompt (args[1], positional): the prompt
        # is the scene's visual description.
        assert "Hero close-up" in call.args[1]
        dl_mock.assert_called_once_with(
            "https://example.test/hero.mp4", timeout=120
        )
        run_id = Path(video_path).stem
        hero_path = BACKEND_DIR / "generated_videos" / run_id / "hero_0.mp4"
        assert hero_path.exists()
        assert hero_path.read_bytes() == hero_clip.read_bytes()
        rows = _rows(session_factory, CostLedger, generation_id=generation_id)
        runway_rows = [r for r in rows if r.provider == "runway"]
        assert len(runway_rows) == 1
        assert runway_rows[0].credits_actual == MOCKED_CREDITS
    finally:
        _cleanup_run_files(video_path)


# ── Helper units ────────────────────────────────────────────────────────────

def test_hero_helpers():
    """Duration bucketing (5s ≤ 6s scenes, 10s above), model
    resolution from asset_ref, plate detection."""
    from utils.shot_plan_render import (
        _hero_duration_bucket,
        _hero_model_name,
        _hero_plate_image,
    )

    assert _hero_duration_bucket(3.0) == 5
    assert _hero_duration_bucket(6.0) == 5
    assert _hero_duration_bucket(6.1) == 10
    assert _hero_duration_bucket(12.0) == 10

    assert _hero_model_name(SimpleNamespace(asset_ref="runway:gen4_turbo")) == "gen4_turbo"
    assert _hero_model_name(SimpleNamespace(asset_ref="runway:gen4.5")) == "gen4.5"
    assert _hero_model_name(SimpleNamespace(asset_ref=None)) == "gen4.5"
    assert _hero_model_name(SimpleNamespace(asset_ref="")) == "gen4.5"

    assert _hero_plate_image(SimpleNamespace(asset_ref="runway:gen4.5")) is None
    assert (
        _hero_plate_image(
            SimpleNamespace(asset_ref="https://example.test/x.png")
        )
        is None
    )
    assert (
        _hero_plate_image(SimpleNamespace(asset_ref="/nonexistent/plate.png"))
        is None
    )
