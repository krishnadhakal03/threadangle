"""Phase 4, Gate 5 — QA report tests (report written on render
success; blocked export; override recorded visibly).

Part A drives the real shot-plan worker (mirroring
test_shot_plan_render.py: mocked ``generate_voice`` — Edge TTS is
unreachable from this VM and ElevenLabs is paid — real ffmpeg
assembly). Part B drives the endpoints through the real app
(conftest ``auth_client`` + ``test_db`` share one isolated DB).

Note on fixtures: the stock clip here is a MOVING testsrc clip, not
the static colour clip test_shot_plan_render.py uses — a static
clip is a frozen frame, and T5 correctly flags it (see
test_static_clip_render_blocks_export).
"""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import subprocess
import sys
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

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

from database import Base, get_db  # noqa: E402
from models import BatchJob, Generation, JobEvents, ShotPlan, ShotScene, User  # noqa: E402
from utils import render_guard, shot_plan_render  # noqa: E402
import routes.generate as generate_module  # noqa: E402

OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPIC = "chair-stand test"


# ── Part A fixtures (scratch DB + worker, as in test_shot_plan_render.py) ───

@pytest.fixture
def scratch_db(tmp_path):
    db_path = tmp_path / "gate5_qa.db"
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


def _make_moving_clip(path: Path, duration: float = 6.0) -> Path:
    """Moving 1080x1920 fixture clip (testsrc — not frozen, not black)."""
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


def _make_static_clip(path: Path, duration: float = 6.0) -> Path:
    """Static bright clip (the test_shot_plan_render.py fixture) —
    a frozen frame by construction, so T5 must flag it."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"color=c=0xE8E8E8:s=1080x1920:r=30:d={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(path),
        ],
        check=True, timeout=120,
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
        check=True, timeout=120,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _seed_job(session_factory, owner_id, plan_id, clip, status="approved"):
    batch_id = f"batch_{uuid.uuid4().hex[:12]}"

    async def _run():
        async with session_factory() as session:
            session.add(BatchJob(id=batch_id, user_id=owner_id, total_videos=1, status="queued"))
            generation = Generation(
                user_id=owner_id, input_type="text",
                input_content=TOPIC, topic=TOPIC, status="processing",
                batch_id=batch_id,
            )
            session.add(generation)
            await session.flush()
            session.add(
                ShotPlan(
                    id=plan_id, generation_id=generation.id, user_id=owner_id,
                    topic=TOPIC, format="bodytruth-test", status=status,
                    planned_duration_s=6.0,
                    evidence_json=json.dumps(
                        [
                            {
                                "claim_text": "Top fifth 45% lower mortality",
                                "source": "Wu et al. JAMA 2026",
                                "status": "sourced",
                                "verdict": "sourced",
                                "flagged": False,
                            }
                        ]
                    ),
                )
            )
            await session.flush()
            for spec in [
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
            ]:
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

    return asyncio.run(_run())


def _rows(session_factory, model, **filters):
    async def _run():
        async with session_factory() as session:
            q = select(model)
            for key, value in filters.items():
                q = q.where(getattr(model, key) == value)
            return (await session.execute(q)).scalars().all()

    return asyncio.run(_run())


def _real_word_timings(text: str, total_s: float):
    """Whisper-shaped REAL timings for ``text``: irregular word
    durations and gaps, as real speech produces. The #142 T6 rule fails
    ESTIMATED timings (including uniformly spaced ones), so the
    happy-path render must supply genuinely-timed words."""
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


def _run_render(session_factory, owner_id, plan_id, audio, caption_text=None):
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    patches = [
        patch.object(shot_plan_render, "generate_voice", tts),
        patch(
            "utils.video_pipeline.fetch_runwayml_clip",
            side_effect=RuntimeError("Runway must never be called"),
        ),
    ]
    if caption_text is not None:
        patches.append(
            patch(
                "utils.caption_generator._whisper_word_timings",
                return_value=_real_word_timings(caption_text, 6.0),
            )
        )
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        return asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )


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


def _qa_report(session_factory, generation_id) -> dict:
    gen = _rows(session_factory, Generation, id=generation_id)[0]
    assert gen.qa_report_json, "render wrote no QA report"
    return json.loads(gen.qa_report_json)


# ── Part A: the worker writes the report ─────────────────────────────────────

def test_render_success_writes_qa_report(scratch_db, tmp_path):
    """Happy path: moving stock clip + motion-plate → plan done and
    the Generation carries a QA report with every technical check
    passing, so export is not blocked. The report write is also
    visible in job_events."""
    _, session_factory, owner_id = scratch_db
    clip = _make_moving_clip(tmp_path / "fixture-clip.mp4")
    audio = _make_audio(tmp_path / "fixture-audio.mp3")
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, generation_id = _seed_job(session_factory, owner_id, plan_id, clip)
    video_path = None
    try:
        result = _run_render(
            session_factory, owner_id, plan_id, audio,
            caption_text="CAN YOU PASS YOUR TURN",
        )
        assert result["status"] == "done", result
        video_path = result["video_file"]
        assert Path(video_path).exists()
        assert _rows(session_factory, ShotPlan, id=plan_id)[0].status == "done"
        report = _qa_report(session_factory, generation_id)
        assert report["version"] == 1
        assert report["video_path"] == video_path
        assert sorted(c["id"] for c in report["technical"]) == [
            "T1", "T2", "T3", "T4", "T5", "T6", "T7", "T8",
        ]
        assert sorted(c["id"] for c in report["creative"]) == [
            "C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9",
        ]
        # #144: C9 is present because the render writes a sibling thumbnail,
        # but it is skipped — the render thumbnail is portrait (1080x1920),
        # so the 16:9 Shorts-shelf crop does not apply.
        assert [c for c in report["creative"] if c["id"] == "C9"][0]["status"] == "skipped"
        failed = [c for c in report["technical"] if c["status"] == "fail"]
        assert failed == [], failed
        assert report["export_blocked"] is False
        assert report["blocked_by"] == []
        assert "not a prediction" in report["disclaimer"]
        events = _rows(session_factory, JobEvents)
        assert any(
            e.stage == "qa-report" and e.status == "qa-complete"
            for e in events
        )
    finally:
        _cleanup_run_files(video_path)


def test_static_clip_render_blocks_export(scratch_db, tmp_path):
    """The static-colour stock clip is a frozen frame: the render
    still completes (a failed check blocks EXPORT, never the
    render), but the stored report fails T5 and blocks export — and
    the block is visible in job_events."""
    _, session_factory, owner_id = scratch_db
    clip = _make_static_clip(tmp_path / "fixture-clip.mp4")
    audio = _make_audio(tmp_path / "fixture-audio.mp3")
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, generation_id = _seed_job(session_factory, owner_id, plan_id, clip)
    video_path = None
    try:
        result = _run_render(session_factory, owner_id, plan_id, audio)
        assert result["status"] == "done", result
        video_path = result["video_file"]
        report = _qa_report(session_factory, generation_id)
        tech = {c["id"]: c for c in report["technical"]}
        assert tech["T5"]["status"] == "fail"
        assert report["export_blocked"] is True
        assert "T5" in report["blocked_by"]
        events = _rows(session_factory, JobEvents)
        assert any(
            e.stage == "qa-report" and e.status == "qa-blocked"
            and "T5" in (e.detail or "")
            for e in events
        )
    finally:
        _cleanup_run_files(video_path)


def test_render_fails_fast_on_missing_local_asset(scratch_db, tmp_path):
    """QA T7 at render start: a local-image scene whose file is gone
    fails BEFORE the slot / TTS — no TTS burned, no render."""
    _, session_factory, owner_id = scratch_db
    clip = _make_moving_clip(tmp_path / "fixture-clip.mp4")
    audio = _make_audio(tmp_path / "fixture-audio.mp3")
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _, generation_id = _seed_job(session_factory, owner_id, plan_id, clip)

    async def _add_missing_scene():
        async with session_factory() as session:
            plan = (
                await session.execute(
                    select(ShotPlan).where(ShotPlan.id == plan_id)
                )
            ).scalar_one()
            # Stretch the plan so the new scene fits the timeline.
            plan.planned_duration_s = 9.0
            session.add(
                ShotScene(
                    shot_plan_id=plan_id,
                    idx=2, start_s=6.0, end_s=9.0, part="body",
                    narration_text="Stand up ten times.",
                    asset_source="local-image",
                    asset_ref="/nonexistent/sdxl.png",
                    asset_status="matched",
                    credits_cost=0.0,
                )
            )
            await session.commit()

    asyncio.run(_add_missing_scene())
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
    assert "T7" in result["error"]
    assert "local-image" in result["error"]
    tts.assert_not_called()
    assert _rows(session_factory, ShotPlan, id=plan_id)[0].status == "failed"


# ── Part B: endpoints (real app, conftest auth_client + test_db) ─────────────

@pytest.fixture
def generated_dir(tmp_path, monkeypatch):
    root = tmp_path / "generated_videos"
    root.mkdir()
    monkeypatch.setattr(generate_module, "generated_root", lambda: root)
    return root


async def _seed_plan_with_report(test_db, *, blocked: bool):
    """A ShotPlan + Generation carrying a stored QA report. Returns
    (plan_id, generation_id)."""
    async with test_db() as session:
        owner = (
            await session.execute(
                select(User).where(User.email == "test@example.com")
            )
        ).scalar_one()
        gen = Generation(
            user_id=owner.id, input_type="text", input_content=TOPIC,
            topic=TOPIC, status="success",
            video_file="vid_test.mp4", video_thumbnail="vid_test.jpg",
            video_duration_seconds=6, total_cost_usd=0.0,
        )
        session.add(gen)
        await session.flush()
        report = {
            "version": 1,
            "generated_at": "2026-12-02T00:00:00+00:00",
            "video_path": "vid_test.mp4",
            "planned_duration_s": 6.0,
            "duration_s": 6.0,
            "technical": [
                {
                    "id": "T5", "name": "gaps / frozen frames",
                    "kind": "technical",
                    "status": "fail" if blocked else "pass",
                    "score": 0.0 if blocked else 1.0,
                    "detail": "frozen frame" if blocked else "no frozen frame",
                    "evidence": {},
                }
            ],
            "creative": [],
            "technical_passed": 0 if blocked else 1,
            "technical_failed": ["T5"] if blocked else [],
            "technical_skipped": [],
            "creative_flags": [],
            "export_blocked": blocked,
            "blocked_by": ["T5"] if blocked else [],
            "overridden_by": None,
            "override_reason": None,
            "override_at": None,
            "disclaimer": "A QA score describes this video's technical and "
            "creative signals only. It is not a prediction of views, "
            "subscribers, or performance.",
        }
        gen.qa_report_json = json.dumps(report, sort_keys=True)
        plan = ShotPlan(
            id=f"plan-{uuid.uuid4().hex[:8]}",
            generation_id=gen.id, user_id=owner.id,
            topic=TOPIC, format="bodytruth-test", status="done",
            planned_duration_s=6.0,
        )
        session.add(plan)
        await session.commit()
        return plan.id, gen.id


async def test_qa_report_endpoint_returns_stored_report(auth_client, test_db):
    plan_id, gen_id = await _seed_plan_with_report(test_db, blocked=False)
    resp = await auth_client.get(f"/api/creative/shot-plan/{plan_id}/qa-report")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["plan_id"] == plan_id
    assert body["generation_id"] == gen_id
    assert body["qa_report"]["version"] == 1
    assert body["qa_report"]["export_blocked"] is False


async def test_qa_report_endpoint_404_without_report(auth_client, test_db):
    async with test_db() as session:
        owner = (
            await session.execute(
                select(User).where(User.email == "test@example.com")
            )
        ).scalar_one()
        plan = ShotPlan(
            id=f"plan-{uuid.uuid4().hex[:8]}",
            generation_id=None, user_id=owner.id,
            topic=TOPIC, format="bodytruth-test", status="draft",
        )
        session.add(plan)
        await session.commit()
        plan_id = plan.id
    resp = await auth_client.get(f"/api/creative/shot-plan/{plan_id}/qa-report")
    assert resp.status_code == 404, resp.text


async def test_qa_override_recorded_visibly(auth_client, test_db):
    """A blocked export is overridden with a reason: the stored
    report carries overridden_by / override_reason / override_at,
    export unblocks, and the override is in job_events."""
    plan_id, gen_id = await _seed_plan_with_report(test_db, blocked=True)
    resp = await auth_client.post(
        f"/api/creative/shot-plan/{plan_id}/qa-override",
        json={"override_reason": "Known frozen plate, still usable"},
    )
    assert resp.status_code == 200, resp.text
    report = resp.json()["qa_report"]
    assert report["export_blocked"] is False
    assert report["overridden_by"] == "test@example.com"
    assert report["override_reason"] == "Known frozen plate, still usable"
    assert report["override_at"]
    assert report["blocked_by"] == ["T5"]  # the failure stays visible
    # The stored report is the overridden one.
    resp = await auth_client.get(f"/api/creative/shot-plan/{plan_id}/qa-report")
    assert resp.json()["qa_report"]["overridden_by"] == "test@example.com"
    # And the override is in the job log.
    async with test_db() as session:
        events = (
            await session.execute(
                select(JobEvents).where(JobEvents.stage == "qa-override")
            )
        ).scalars().all()
    assert len(events) == 1
    assert events[0].status == "override-recorded"
    assert "Known frozen plate" in (events[0].detail or "")


async def test_qa_override_requires_reason_and_a_block(auth_client, test_db):
    plan_id, _ = await _seed_plan_with_report(test_db, blocked=True)
    resp = await auth_client.post(
        f"/api/creative/shot-plan/{plan_id}/qa-override",
        json={"override_reason": "   "},
    )
    assert resp.status_code == 400, resp.text
    # Nothing blocked → 409.
    clean_id, _ = await _seed_plan_with_report(test_db, blocked=False)
    resp = await auth_client.post(
        f"/api/creative/shot-plan/{clean_id}/qa-override",
        json={"override_reason": "no need"},
    )
    assert resp.status_code == 409, resp.text
    # Second override of the same report → 409 (no bulk / no repeat).
    resp = await auth_client.post(
        f"/api/creative/shot-plan/{plan_id}/qa-override",
        json={"override_reason": "first override"},
    )
    assert resp.status_code == 200, resp.text
    resp = await auth_client.post(
        f"/api/creative/shot-plan/{plan_id}/qa-override",
        json={"override_reason": "second override"},
    )
    assert resp.status_code == 409, resp.text


async def test_export_bundle_blocked_then_unblocked_by_override(
    auth_client, test_db, generated_dir
):
    """The export bundle refuses a blocked QA report with 409, and
    serves the zip once the same report carries an override. A
    generation with NO report (pre-Gate-5 render) is not blocked."""
    (generated_dir / "vid_test.mp4").write_bytes(b"fake-mp4-bytes")
    (generated_dir / "vid_test.jpg").write_bytes(b"fake-jpg-bytes")
    plan_id, gen_id = await _seed_plan_with_report(test_db, blocked=True)
    resp = await auth_client.get(f"/api/generate/video/{gen_id}/export-bundle")
    assert resp.status_code == 409, resp.text
    assert "T5" in resp.text
    resp = await auth_client.post(
        f"/api/creative/shot-plan/{plan_id}/qa-override",
        json={"override_reason": "Known frozen plate, still usable"},
    )
    assert resp.status_code == 200, resp.text
    resp = await auth_client.get(f"/api/generate/video/{gen_id}/export-bundle")
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert set(zf.namelist()) == {
            "vid_test.mp4", "vid_test.jpg", "metadata.json",
        }


async def test_export_bundle_without_qa_report_is_not_blocked(
    auth_client, test_db, generated_dir
):
    (generated_dir / "vid_test.mp4").write_bytes(b"fake-mp4-bytes")
    (generated_dir / "vid_test.jpg").write_bytes(b"fake-jpg-bytes")
    async with test_db() as session:
        owner = (
            await session.execute(
                select(User).where(User.email == "test@example.com")
            )
        ).scalar_one()
        gen = Generation(
            user_id=owner.id, input_type="text", input_content=TOPIC,
            topic=TOPIC, status="success",
            video_file="vid_test.mp4", video_thumbnail="vid_test.jpg",
            video_duration_seconds=6, total_cost_usd=0.0,
            qa_report_json=None,
        )
        session.add(gen)
        await session.commit()
        gen_id = gen.id
    resp = await auth_client.get(f"/api/generate/video/{gen_id}/export-bundle")
    assert resp.status_code == 200, resp.text
