"""Gate 6 — end-to-end Phase 2 creative journey (ThreadAngle 2.0).

Topic: the chair-stand test (BodyTruth — the approved Part 10 topic).
Journey with mocked Claude (fixture hook / script / director
responses) + mocked stock search returning local fixture clips + REAL
ffmpeg assembly:

  hooks → pick → script → directors → shot plan → edit one scene →
  approve the fallback → approve the plan → render → wait for the
  worker → valid MP4.

Asserts:
  * valid MP4 (ffprobe: 1080x1920, audio stream present, duration
    within ±0.5s of planned);
  * captions present with real structure (the .ass file has Dialogue
    lines for every scene, carrying the scenes' own words);
  * cost ledger rows exist for the journey with actual spend 0 on the
    RENDER generation (TTS was a fixture file, no Runway scene) — and
    the 3 Anthropic rows from the mocked-Claude chain exist on the
    plan anchor;
  * the fallback flag is recorded where a fixture scene was unmatched
    (the CTA scene: stock search missed every query → exactly one
    motion-plate fallback proposed, approved, and its reason kept as
    history);
  * zero REAL provider calls — every provider entry point is a mock
    or a tripwire (the conftest network guard is the backstop).

The REAL unmocked journey (live Claude + live stock + real Edge TTS)
is laptop acceptance L3, not a VM test.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi import _rate_limit_exceeded_handler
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
    ShotScene,
    User,
)
from utils import render_guard, shot_plan_render  # noqa: E402
from utils.hook_engine import generate_dry_run_hooks  # noqa: E402
from utils.story_analyzer import generate_dry_run_story  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPIC = "chair-stand test"
HOOK = "Can you pass the chair-stand test?"
SOURCE = "Wu et al., JAMA Network Open 2026"
USAGE = {"input_tokens": 400, "output_tokens": 250}


@pytest.fixture
def scratch_db(tmp_path):
    """Scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate6_e2e.db"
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


def _make_audio(path: Path, duration: float) -> Path:
    """Fixture narration audio. Duration must cover the planned video
    length (the worker muxes it with ``-shortest``)."""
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


def _fixture_beats() -> list[dict]:
    """5 beats for the bodytruth_test format (hook / tension /
    tension / payoff / loop), in format order. The loop beat starts
    with the body noun "sleep": the CTA scene's stock queries all
    contain it (or the CTA treatment word "relieved"), so the mocked
    stock search misses every query for that scene and the router
    proposes exactly one motion-plate fallback for it."""
    return [
        {"role": "hook", "text": HOOK},
        {
            "role": "tension",
            "text": (
                "A 2026 study in JAMA Network Open of 13,423 adults "
                "found the top fifth had 45% lower mortality. "
                "You need a chair and thirty seconds."
            ),
        },
        {
            "role": "tension",
            "text": "Stand up, sit down, and keep going. Count every rep.",
        },
        {
            "role": "payoff",
            "text": (
                "One in five adults over 65 cannot stand up from a "
                "chair without help."
            ),
        },
        {
            "role": "loop",
            "text": (
                "Sleep well tonight, try again tomorrow, and comment "
                "your count below."
            ),
        },
    ]


def _stock_hit(query: str) -> bool:
    """Mocked stock search rule: a hit for every query EXCEPT the
    CTA scene's — its queries start with "sleep" (its first body
    noun) or carry the CTA treatment word "relieved"."""
    q = (query or "").strip().lower()
    if not q:
        return False
    if q.split()[0] == "sleep":
        return False
    if "relieved" in q:
        return False
    return True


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


def _rows(session_factory, model, **filters):
    async def _run():
        async with session_factory() as session:
            q = select(model)
            for key, value in filters.items():
                q = q.where(getattr(model, key) == value)
            return (await session.execute(q)).scalars().all()

    return asyncio.run(_run())


def _cleanup_run_files(video_path: str | None) -> None:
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


def test_phase2_e2e_chair_stand_renders_valid_mp4(
    scratch_db, tmp_path, monkeypatch
):
    """Full creative journey → real MP4 on this VM (B10)."""
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "0")
    override_get_db, session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "e2e-clip.mp4", duration=6.0)
    fixture_beats = _fixture_beats()
    fixture_story = generate_dry_run_story(
        TOPIC, HOOK, fixture_beats, [SOURCE]
    )

    async def _fake_search(query, min_duration=2.0, client=None):
        return str(clip) if _stock_hit(query) else None

    mock_hooks = AsyncMock(
        return_value=(generate_dry_run_hooks(TOPIC), USAGE)
    )
    mock_script = AsyncMock(return_value=(fixture_beats, USAGE))
    mock_story = AsyncMock(return_value=(fixture_story, USAGE))

    app = _make_app(override_get_db, owner_id)
    video_path = None
    try:
        with (
            patch(
                "routes.creative.generate_hooks_with_claude", mock_hooks
            ),
            patch(
                "routes.creative.generate_script_with_claude", mock_script
            ),
            patch(
                "routes.creative.analyze_story_with_claude", mock_story
            ),
            patch(
                "utils.asset_router._search_pexels_video",
                side_effect=_fake_search,
            ),
            patch(
                "utils.asset_router._search_pixabay_video",
                side_effect=_fake_search,
            ),
            # Runway must never be reached: a hero scene would fail
            # the render visibly before this, and no hero is approved.
            patch(
                "utils.video_pipeline.fetch_runwayml_clip",
                side_effect=RuntimeError("Runway must never be called"),
            ),
            patch.object(
                shot_plan_render, "AsyncSessionLocal", session_factory
            ),
            TestClient(app, raise_server_exceptions=False) as client,
        ):
            # ── 1. hooks → script → directors → shot plan ──────
            plan_resp = client.post(
                "/api/creative/plan",
                json={
                    "topic": TOPIC,
                    "target_seconds": 12,
                    "sources": [SOURCE],
                },
            )
            assert plan_resp.status_code == 200, plan_resp.text
            body = plan_resp.json()
            assert body["dry_run"] is False
            assert len(body["hooks"]) == 5
            assert body["hook_text"]
            assert len(body["script"]["beats"]) == 5
            # B5: every claim sourced or flagged, none fabricated.
            assert len(body["evidence"]) == len(body["story"]["claims"])
            assert body["evidence"], "story produced no claims"
            for entry in body["evidence"]:
                assert entry["verdict"] in (
                    "sourced",
                    "needs-source",
                    "unverifiable-cut-candidate",
                )
            plan_id = body["shot_plan_id"]
            assert plan_id

            plan = client.get(f"/api/creative/shot-plan/{plan_id}").json()
            scenes = plan["scenes"]
            assert len(scenes) >= 3
            planned = float(plan["planned_duration_s"])
            assert planned > 0
            # Exactly ONE fallback-proposed scene (the CTA): every
            # other scene matched the fixture clip.
            fallback_scenes = [
                s for s in scenes if s["asset_status"] == "fallback-proposed"
            ]
            assert len(fallback_scenes) == 1, scenes
            fallback_scene = fallback_scenes[0]
            assert fallback_scene["part"] == "cta"
            assert fallback_scene["asset_source"] == "motion-plate"
            assert fallback_scene["asset_ref"] is None
            assert fallback_scene["fallback_reason"]
            matched = [s for s in scenes if s["asset_status"] == "matched"]
            assert matched, scenes
            assert all(s["asset_ref"] == str(clip) for s in matched)
            assert all(s["asset_source"] == "stock" for s in matched)
            # The fallback proposal is in the audit trail.
            events = _rows(session_factory, JobEvents)
            assert any(
                e.stage == "asset-router"
                and e.status == "fallback-proposed"
                for e in events
            )

            # ── 2. edit one scene ───────────────────────────────
            hook_scene = next(s for s in scenes if s["part"] == "hook")
            edit = client.put(
                f"/api/creative/shot-plan/{plan_id}/scenes/{hook_scene['id']}",
                json={"on_screen_text": "CAN YOU PASS THE TEST?"},
            )
            assert edit.status_code == 200, edit.text
            edited = edit.json()
            assert edited["id"] == hook_scene["id"]
            assert edited["on_screen_text"] == "CAN YOU PASS THE TEST?"
            assert edited["user_edited"] is True

            # ── 3. approve the fallback, then the plan ──────────
            fb_ok = client.post(
                f"/api/creative/shot-plan/{plan_id}/scenes/"
                f"{fallback_scene['id']}/approve-fallback"
            )
            assert fb_ok.status_code == 200, fb_ok.text
            assert fb_ok.json()["asset_status"] == "fallback-approved"
            approved = client.post(
                f"/api/creative/shot-plan/{plan_id}/approve"
            )
            assert approved.status_code == 200, approved.text

            # ── 4. render (TTS = fixture audio) ─────────────────
            # The audio must cover the planned length: generate it
            # now that the plan's duration is known.
            audio = _make_audio(
                tmp_path / "e2e-audio.mp3",
                duration=int(round(planned)),
            )
            tts = MagicMock(
                return_value=SimpleNamespace(
                    audio_file=str(audio), provider="fixture", audio_url=""
                )
            )
            with patch.object(shot_plan_render, "generate_voice", tts):
                render_resp = client.post(
                    f"/api/creative/shot-plan/{plan_id}/render",
                    headers={"Idempotency-Key": "e2e-render-key"},
                )
            assert render_resp.status_code == 200, render_resp.text
            assert render_resp.json()["status"] == "rendering"
            render_gen_id = render_resp.json()["generation_id"]

            # The worker runs as a background task; TestClient awaits
            # it, but poll anyway so the test is robust to that.
            deadline = time.time() + 120
            status = client.get(
                f"/api/creative/shot-plan/{plan_id}/status"
            ).json()
            while status["status"] not in ("done", "failed") and time.time() < deadline:
                time.sleep(2)
                status = client.get(
                    f"/api/creative/shot-plan/{plan_id}/status"
                ).json()
            assert status["status"] == "done", status

            # ── 5. the video ────────────────────────────────────
            plan = client.get(f"/api/creative/shot-plan/{plan_id}").json()
            assert plan["status"] == "done"
            assert plan["generation_id"] == render_gen_id
            gen = _rows(
                session_factory, Generation, id=render_gen_id
            )[0]
            assert gen.status == "success"
            video_path = gen.video_file
            assert video_path and Path(video_path).exists()
            probe = _ffprobe(Path(video_path))
            video_stream = next(
                s for s in probe["streams"] if s["codec_type"] == "video"
            )
            assert (video_stream["width"], video_stream["height"]) == (
                1080,
                1920,
            )
            assert any(
                s["codec_type"] == "audio" for s in probe["streams"]
            ), "MP4 has no audio stream"
            actual_duration = float(probe["format"]["duration"])
            assert abs(actual_duration - planned) <= 0.5, (
                f"MP4 duration {actual_duration}s vs planned {planned}s"
            )

            # Captions present with real structure: one Dialogue
            # line per scene at least, carrying the scenes' words.
            run_id = Path(video_path).stem
            ass_path = (
                BACKEND_DIR / "generated_videos" / "temp" / f"{run_id}.ass"
            )
            assert ass_path.exists(), "no .ass captions file produced"
            ass_text = ass_path.read_text(encoding="utf-8")
            assert "[Events]" in ass_text
            dialogue = [
                line
                for line in ass_text.splitlines()
                if line.startswith("Dialogue:")
            ]
            assert len(dialogue) >= len(scenes), (
                f"only {len(dialogue)} Dialogue lines for "
                f"{len(scenes)} scenes"
            )
            joined_dialogue = " ".join(dialogue).lower()
            assert "chair" in joined_dialogue

            # ── 6. costs + fallback history ─────────────────────
            # The mocked-Claude chain ledgered 3 Anthropic rows on
            # the plan anchor (simulated usage — no real call).
            anchor = _rows(
                session_factory, Generation, id=body["generation_id"]
            )[0]
            anchor_rows = _rows(
                session_factory, CostLedger, generation_id=anchor.id
            )
            assert len(anchor_rows) == 3
            assert {r.provider for r in anchor_rows} == {"anthropic"}
            assert {r.resource for r in anchor_rows} == {
                "chain: hooks",
                "chain: script",
                "chain: story analysis",
            }
            # The RENDER generation: ledger rows exist, actual spend 0
            # (fixture TTS, no Runway scene — nothing real was bought).
            render_rows = _rows(
                session_factory, CostLedger, generation_id=render_gen_id
            )
            assert {r.provider for r in render_rows} == {
                "elevenlabs",
                "runway",
            }
            for row in render_rows:
                assert (row.credits_actual or 0) == 0
                assert (row.actual_cost_usd or 0) == 0
            assert (gen.runway_credits_used or 0) == 0
            assert (gen.elevenlabs_credits_used or 0) == 0
            assert (gen.total_cost_usd or 0) == 0
            # The fallback decision survives the render as history.
            final_scenes = _rows(
                session_factory, ShotScene, shot_plan_id=plan_id
            )
            final_fallback = next(
                s for s in final_scenes if s.idx == fallback_scene["idx"]
            )
            assert final_fallback.asset_status == "fallback-approved"
            assert final_fallback.fallback_reason
            # Batch is done, not stuck at queued.
            batches = _rows(session_factory, BatchJob, id=gen.batch_id)
            assert len(batches) == 1 and batches[0].status == "done"

            # ── 7. zero REAL provider calls ─────────────────────
            mock_hooks.assert_called_once()
            mock_script.assert_called_once()
            mock_story.assert_called_once()
            tts.assert_called_once()
            assert render_guard._active_renders == 0
    finally:
        _cleanup_run_files(video_path)
