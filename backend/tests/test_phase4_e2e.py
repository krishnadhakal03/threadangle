"""Phase 4, Gate 6 — end-to-end BodyTruth Short (ffmpeg-only path).

The Gate 1 Remotion verdict is PENDING (laptop-only, see
``~/workspace/threadangle-plan/phase4-gates/gate1-report.md``), so
this E2E runs the ffmpeg-only path exactly as the plan directs for
the no-verdict case (plan §4, Gate 6): the Phase 2 chair-stand
journey with mocked Claude / mocked stock + REAL ffmpeg assembly,
and asserts:

  * a valid MP4 is produced (ffprobe: 1080x1920, audio stream
    present, duration within ±0.5s of planned);
  * the QA report exists on the Generation, every technical check
    T1–T8 passes, and export is NOT blocked;
  * the QA report is readable via ``GET /shot-plan/{id}/qa-report``
    and the ``qa-complete`` job event is recorded.

The fixture clip is a MOVING testsrc clip, not the static colour
clip the Phase 2 E2E uses — a static clip is a frozen frame and
T5 correctly flags it (see ``test_qa_report.py``), so the Phase 2
fixture would fail the technical checks this gate must assert
pass. The motion-plate fallback scene is a planned still by
design (T5 exempts it).

NOT covered here (laptop-only, recorded UNVERIFIED in the Gate 6
report): the Remotion half of the E2E (title card + kinetic
captions, phone-frame QA) and the deliberately-broken-Remotion →
ffmpeg-only fallback check — no Remotion segment exists to break
until Gate 1 lands and Gates 3–4 build one.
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
    """Moving 1080x1920 fixture clip (testsrc — not frozen, not black).

    A static colour clip would trip T5 (frozen frame); the Gate 6
    E2E must assert the technical checks PASS, so the stock fixture
    moves. Same fixture as test_qa_report.py.
    """
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"testsrc=size=1080x1920:rate=30:d={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(path),
        ],
        check=True, timeout=120,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _make_audio(path: Path, duration: float) -> Path:
    """Fixture narration audio. Duration must cover the planned video
    length (the worker muxes it with ``-shortest``). A sine tone at
    full volume measures ~-21.8 LUFS on this VM — inside the T3
    -23…-12 window (see test_quality_evaluator.py)."""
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


def _real_word_timings(text: str, total_s: float):
    """Whisper-shaped REAL timings for ``text``: irregular word
    durations and gaps, no ``estimated`` flag (same shape as the helper
    in test_qa_report.py). The #142 T6 rule fails ESTIMATED timings,
    including uniformly spaced ones."""
    words = text.split()
    weights = [1.0 + ((i * 7) % 5) * 0.35 for i in range(len(words))]
    unit = total_s / sum(w + 0.3 for w in weights)
    out, t = [], 0.0
    for w, wt in zip(words, weights):
        start = t + 0.3 * unit * ((len(out) * 3) % 4) / 3
        end = start + wt * unit
        out.append({"word": w, "start": round(start, 3), "end": round(end, 3)})
        t = end
    return out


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


def test_phase4_e2e_chair_stand_ffmpeg_only_with_qa_report(
    scratch_db, tmp_path, monkeypatch
):
    """Full creative journey → real MP4 + passing QA report (D10).

    Gate 1 verdict PENDING, so this is the ffmpeg-only path: no
    Remotion segment is rendered, requested, or expected.
    """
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
    # Filled once the plan exists (after the hook edit): the full,
    # in-order subtitle text of every scene. The Whisper mock below is
    # in the OUTER with-block because the render is async and runs
    # after the POST returns; it must FULLY match every scene's
    # subtitle tokens or the aligner falls back to estimated timings.
    whisper_state = {"text": "", "total_s": 0.0}

    def _fake_whisper(audio_path, start_offset=0.0):
        return _real_word_timings(
            whisper_state["text"], whisper_state["total_s"]
        )

    try:
        with (
            patch(
                "utils.caption_generator._whisper_word_timings",
                side_effect=_fake_whisper,
            ),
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
            # Exactly ONE fallback-proposed scene (the CTA).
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
            # No scene renders via Remotion: the ffmpeg-only path is
            # the only path while Gate 1 is PENDING.
            assert all(
                s["asset_source"] != "remotion" for s in scenes
            ), scenes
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

            # Whisper mock words = every scene's subtitle
            # (on_screen_text or narration_text), in scene order.
            final_scenes = client.get(
                f"/api/creative/shot-plan/{plan_id}"
            ).json()["scenes"]
            whisper_state["text"] = " ".join(
                str(s.get("on_screen_text") or s.get("narration_text") or "")
                .strip()
                for s in final_scenes
            )
            whisper_state["total_s"] = float(planned)

            # ── 4. render (TTS = fixture audio) ─────────────────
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
                    headers={"Idempotency-Key": "e2e-render-key-gate6"},
                )
            assert render_resp.status_code == 200, render_resp.text
            assert render_resp.json()["status"] == "rendering"
            render_gen_id = render_resp.json()["generation_id"]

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

            # Captions present with real structure.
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

            # ── 6. the QA report (Gate 5, asserted end to end) ──
            assert gen.qa_report_json, "render wrote no QA report"
            report = json.loads(gen.qa_report_json)
            assert report["version"] == 1
            assert report["video_path"] == video_path
            assert sorted(c["id"] for c in report["technical"]) == [
                "T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8",
            ]
            assert sorted(c["id"] for c in report["creative"]) == [
                "C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9",
            ]
            failed = [c for c in report["technical"] if c["status"] == "fail"]
            assert failed == [], failed
            assert report["export_blocked"] is False
            assert report["blocked_by"] == []
            assert "not a prediction" in report["disclaimer"]
            # Readable via the endpoint, and visible in job_events.
            qa_resp = client.get(
                f"/api/creative/shot-plan/{plan_id}/qa-report"
            )
            assert qa_resp.status_code == 200, qa_resp.text
            assert qa_resp.json()["qa_report"]["export_blocked"] is False
            events = _rows(session_factory, JobEvents)
            assert any(
                e.stage == "qa-report" and e.status == "qa-complete"
                for e in events
            )

            # ── 7. costs + fallback history ─────────────────────
            anchor = _rows(
                session_factory, Generation, id=body["generation_id"]
            )[0]
            anchor_rows = _rows(
                session_factory, CostLedger, generation_id=anchor.id
            )
            assert len(anchor_rows) == 3
            assert {r.provider for r in anchor_rows} == {"anthropic"}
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
            final_scenes = _rows(
                session_factory, ShotScene, shot_plan_id=plan_id
            )
            final_fallback = next(
                s for s in final_scenes if s.idx == fallback_scene["idx"]
            )
            assert final_fallback.asset_status == "fallback-approved"
            assert final_fallback.fallback_reason
            batches = _rows(session_factory, BatchJob, id=gen.batch_id)
            assert len(batches) == 1 and batches[0].status == "done"

            # ── 8. zero REAL provider calls ─────────────────────
            mock_hooks.assert_called_once()
            mock_script.assert_called_once()
            mock_story.assert_called_once()
            tts.assert_called_once()
            assert render_guard._active_renders == 0
    finally:
        _cleanup_run_files(video_path)
