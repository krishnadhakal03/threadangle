"""Phase 4, Gate 2 — per-stage render instrumentation tests.

Covers ``backend/utils/render_stages.py`` (the ``render_stage_timings``
writer + reader), the ``_render()`` stage rows for a mocked render
(same happy-path shape as ``test_shot_plan_render.py``: stock local
clip + fallback-approved motion-plate, mocked ``generate_voice``,
real ffmpeg assembly), and the Phase 3 Gate 9 harness reading those
rows instead of attributing the whole ``render`` phase — plus the
logged fallback when no rows exist.

No paid provider is called here (the conftest network guard is the
backstop; TTS is a fixture file, the render slot is the test guard).
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
_BENCH_DIR = BACKEND_DIR / "scripts" / "bench"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from migrations.runner import run_migrations  # noqa: E402
from models import BatchJob, Generation, ShotPlan, ShotScene, User  # noqa: E402
from utils import render_guard, render_stages, shot_plan_render  # noqa: E402
from utils.render_stages import (  # noqa: E402
    db_path_from_session_url,
    format_stage_breakdown,
    stage_breakdown,
    read_stage_times,
    record_stage_timing,
    timed_stage,
    tts_stage_name,
)

import run_bench  # noqa: E402
from run_bench import classify_stage_times, run_benchmark_row  # noqa: E402

MIGRATIONS_DIR = BACKEND_DIR / "migrations"
OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPIC = "chair-stand test"


def _stage_rows(db_path: Path, job_id: str) -> list[dict]:
    conn = sqlite3.connect(str(db_path))
    try:
        conn.row_factory = sqlite3.Row
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM render_stage_timings WHERE job_id = ? "
                "ORDER BY id",
                (job_id,),
            ).fetchall()
        ]
    finally:
        conn.close()


# ── render_stages helpers ───────────────────────────────────────────────


def test_tts_stage_name_maps_known_providers(tmp_path):
    assert tts_stage_name("edge_tts") == "tts_edge"
    assert tts_stage_name("Edge") == "tts_edge"
    assert tts_stage_name("elevenlabs") == "tts_elevenlabs"
    assert tts_stage_name("kokoro") == "tts_kokoro"
    assert tts_stage_name("gtts") == "tts_gtts"
    assert tts_stage_name("fixture") == "tts"
    assert tts_stage_name(None) == "tts"


def test_db_path_from_session_url(tmp_path):
    db = tmp_path / "x.db"
    assert db_path_from_session_url(f"sqlite+aiosqlite:///{db}") == db
    assert db_path_from_session_url(f"sqlite:///{db}") == db
    assert db_path_from_session_url("sqlite+aiosqlite:///:memory:") is None
    assert db_path_from_session_url("postgresql://u:p@h/db") is None
    assert db_path_from_session_url(None) is None
    assert db_path_from_session_url("") is None


def test_record_stage_timing_writes_exact_row(tmp_path):
    db_path = tmp_path / "stages.db"
    run_migrations(db_path, MIGRATIONS_DIR)
    started = time.perf_counter()
    assert record_stage_timing(
        db_path,
        job_id="batch-1",
        stage="assemble",
        started_at=started,
        duration_ms=123.456,
        detail="ffmpeg fast path",
    )
    rows = _stage_rows(db_path, "batch-1")
    assert len(rows) == 1
    row = rows[0]
    assert row["job_id"] == "batch-1"
    assert row["stage"] == "assemble"
    assert row["started_at"] == started
    assert row["duration_ms"] == 123.456
    assert row["detail"] == "ffmpeg fast path"
    assert row["created_at"]


def test_record_stage_timing_computes_span_when_not_given(tmp_path):
    db_path = tmp_path / "stages.db"
    run_migrations(db_path, MIGRATIONS_DIR)
    started = time.perf_counter()
    time.sleep(0.02)
    assert record_stage_timing(
        db_path, job_id="batch-1", stage="tts_edge", started_at=started
    )
    rows = _stage_rows(db_path, "batch-1")
    assert len(rows) == 1
    assert rows[0]["duration_ms"] >= 20.0


def test_record_stage_timing_never_raises_without_table(tmp_path):
    """A DB from before migration 0008: recording is a miss, not a crash."""
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    conn.close()
    assert record_stage_timing(
        db_path, job_id="batch-1", stage="assemble",
        started_at=time.perf_counter(), duration_ms=1.0,
    ) is False


def test_record_stage_timing_never_raises_without_job_or_path(tmp_path):
    assert record_stage_timing(
        None, job_id="batch-1", stage="assemble",
        started_at=time.perf_counter(), duration_ms=1.0,
    ) is False
    assert record_stage_timing(
        tmp_path / "nope.db", job_id=None, stage="assemble",
        started_at=time.perf_counter(), duration_ms=1.0,
    ) is False


def test_timed_stage_records_on_success_and_on_failure(tmp_path):
    db_path = tmp_path / "stages.db"
    run_migrations(db_path, MIGRATIONS_DIR)
    with timed_stage(db_path, "batch-1", "plan_load"):
        time.sleep(0.01)
    with pytest.raises(RuntimeError, match="boom"):
        with timed_stage(db_path, "batch-1", "hero", detail="2 scenes"):
            raise RuntimeError("boom")
    rows = _stage_rows(db_path, "batch-1")
    assert [r["stage"] for r in rows] == ["plan_load", "hero"]
    assert rows[0]["duration_ms"] >= 10.0
    assert rows[1]["detail"].startswith("FAILED: RuntimeError: boom")
    assert "2 scenes" in rows[1]["detail"]


def test_read_stage_times_sums_per_stage_and_none_when_absent(tmp_path):
    db_path = tmp_path / "stages.db"
    run_migrations(db_path, MIGRATIONS_DIR)
    conn = sqlite3.connect(str(db_path))
    try:
        assert read_stage_times(conn, ["batch-1"]) is None
        assert read_stage_times(conn, []) is None
        for stage, ms in (
            ("assemble", 20000.0),
            ("assemble", 5000.0),  # retried attempt: sums
            ("hero", 10000.0),
            ("tts_edge", 5000.0),
        ):
            record_stage_timing(
                db_path, job_id="batch-1", stage=stage,
                started_at=1.0, duration_ms=ms,
            )
        record_stage_timing(
            db_path, job_id="other-job", stage="assemble",
            started_at=1.0, duration_ms=99999.0,
        )
        got = read_stage_times(conn, ["batch-1", "plan-missing"])
        assert got == {"assemble": 25.0, "hero": 10.0, "tts_edge": 5.0}
    finally:
        conn.close()


def test_read_stage_times_none_when_table_missing(tmp_path):
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE t (x INTEGER)")
    conn.commit()
    try:
        assert read_stage_times(conn, ["batch-1"]) is None
    finally:
        conn.close()


def test_classify_stage_times_buckets_gate2_stages():
    """The new worker stages land in the right bucket (P1 + P2 agree
    on the fixed ones; only whisper/encode/render resolve by pipeline)."""
    gpu, cpu, cloud = classify_stage_times(
        {
            "plan_load": 0.5,
            "worker_checks": 0.1,
            "slot_acquire": 0.05,
            "hero": 10.0,
            "tts_edge": 5.0,
            "asset_prep": 3.0,
            "assemble": 20.0,
            "validation": 0.8,
            "finalize": 0.2,
            "plan": 1.5,
            "validate": 0.5,
        },
        "P1",
    )
    assert gpu == 0.0
    assert cloud == 15.0
    assert cpu == 26.65


# ── Mocked render: _render() writes stage rows ──────────────────────────


@pytest.fixture
def staged_db(tmp_path):
    """File DB with migrations 0001–0009 (WAL, like the app engine),
    an owner user, and the async session factory for the worker."""
    db_path = tmp_path / "gate2_render.db"
    report = run_migrations(db_path, MIGRATIONS_DIR)
    assert report["current_version"] == 9
    # WAL, like the app engine (database.py): the worker records
    # stage rows on a separate sqlite3 connection while async
    # sessions are open — without WAL the writer would block on the
    # reader's transaction and the validation/finalize rows would
    # be lost.
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.commit()
    conn.close()
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _setup():
        async with session_factory() as session:
            owner = User(email=OWNER_EMAIL, password_hash="hash", plan="pro")
            session.add(owner)
            await session.commit()
            await session.refresh(owner)
            return owner.id

    owner_id = asyncio.run(_setup())
    yield db_path, session_factory, owner_id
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


def _seed_job(session_factory, owner_id, plan_id, clip_path):
    batch_id = f"batch_{uuid.uuid4().hex[:12]}"

    async def _run():
        async with session_factory() as session:
            batch = BatchJob(
                id=batch_id, user_id=owner_id, total_videos=1, status="queued"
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
                planned_duration_s=6.0,
            )
            session.add(plan)
            await session.flush()
            for spec in (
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
            ):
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
    return batch_id, generation_id


def test_mocked_render_writes_every_named_stage(staged_db, tmp_path):
    """Full mocked render: one row per named stage, attached to the
    BatchJob id, durations sane (all > 0 except hero, which has no
    hero scenes and records ~0 ms)."""
    db_path, session_factory, owner_id = staged_db
    clip = _make_clip(tmp_path / "clip.mp4")
    audio = _make_audio(tmp_path / "narr.mp3")
    plan_id = f"plan_{uuid.uuid4().hex[:12]}"
    batch_id, generation_id = _seed_job(session_factory, owner_id, plan_id, clip)

    def _tts(_req):
        return SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )

    with patch.object(shot_plan_render, "generate_voice", _tts):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "done", result
    assert Path(result["video_file"]).exists()

    rows = _stage_rows(db_path, batch_id)
    by_stage = {}
    for r in rows:
        by_stage.setdefault(r["stage"], []).append(r)
    # Every named stage present (tts is named for the provider that
    # delivered it — the fixture provider maps to the bare "tts").
    assert set(by_stage) == {
        "plan_load", "worker_checks", "slot_acquire", "hero", "tts",
        "asset_prep", "assemble", "validation", "qa", "finalize",
    } | {st for st in {r["stage"] for r in rows} if st.startswith("assemble.")}, [
        r["stage"] for r in rows
    ]
    assert "assemble.captions" in by_stage
    assert "assemble.stitch_encode" in by_stage
    # Exactly one row per stage — except "assemble", which writes one
    # row per attempt when the ffmpeg fast path fails and the worker
    # falls back to moviepy (on this VM the ASS burn exits 234, so
    # the mocked render takes the fallback and records two attempts;
    # the harness sums them — see test_read_stage_times_*).
    assert len(by_stage["assemble"]) in (1, 2), by_stage["assemble"]
    for stage, stage_rows in by_stage.items():
        for row in stage_rows:
            assert row["duration_ms"] >= 0.0, stage
            assert row["started_at"] > 0.0, stage
    hero = by_stage["hero"][0]
    assert hero["detail"] == "no hero scenes"
    assert by_stage["tts"][0]["detail"] == "provider=fixture"
    prep = json.loads(by_stage["asset_prep"][0]["detail"])
    assert prep["scenes"] == 2
    assert prep["by_source"] == {"motion-plate": 1, "stock": 1}
    # The assembly row(s) are real ffmpeg/moviepy time, not a stub.
    assert sum(r["duration_ms"] for r in by_stage["assemble"]) > 0.0
    # #147: the breakdown is patched into the stored QA report.
    async def _qa():
        async with session_factory() as session:
            gen = (
                await session.execute(
                    select(Generation).where(Generation.id == generation_id)
                )
            ).scalar_one()
            return json.loads(gen.qa_report_json)

    qa_json = asyncio.run(_qa())
    timings = qa_json["stage_timings"]
    assert timings["total_s"] > 0
    names = {st["stage"] for st in timings["stages"]}
    assert "assemble" in names and "finalize" in names
    # qa + validation run inside finalize: nested, not top-level,
    # so the total does not double-count them.
    fin = next(st for st in timings["stages"] if st["stage"] == "finalize")
    assert {c["stage"] for c in fin["children"]} == {"qa", "validation"}
    assert not any("." in n for n in names)
    asm = next(st for st in timings["stages"] if st["stage"] == "assemble")
    assert {c["stage"] for c in asm["children"]} >= {
        "assemble.captions", "assemble.stitch_encode",
    }
    # Rows attach to the batch job, not the plan or generation.
    assert _stage_rows(db_path, plan_id) == []
    assert _stage_rows(db_path, str(generation_id)) == []


# ── Harness reads stage rows / falls back with a log ────────────────────


class _FakeSampler:
    def start(self):
        return None

    def stop(self):
        return {"peak_vram_mb": 5120, "peak_ram_mb": 9100}


@pytest.fixture
def bench_db(tmp_path):
    db_path = tmp_path / "bench.db"
    report = run_migrations(db_path, MIGRATIONS_DIR)
    assert report["current_version"] == 9
    return db_path


def _insert_stage_rows(db_path, job_id):
    for stage, ms in (
        ("plan_load", 500.0),
        ("worker_checks", 100.0),
        ("slot_acquire", 50.0),
        ("hero", 10000.0),
        ("tts_edge", 5000.0),
        ("asset_prep", 3000.0),
        ("assemble", 20000.0),
        ("validation", 800.0),
        ("finalize", 200.0),
    ):
        record_stage_timing(
            db_path, job_id=job_id, stage=stage,
            started_at=1.0, duration_ms=ms,
        )


def _mock_render(output_path, *, job_id="batch-1", plan_id="plan-1"):
    def _render(pipeline, duration_s, *, user_id=None, plan_id=None, db_path=None):
        return {
            "status": "done",
            "stage_times": {"plan": 1.5, "render": 42.0, "validate": 0.5},
            "output_path": str(output_path),
            "generation_id": 7,
            "job_id": job_id,
            "plan_id": plan_id,
            "error": None,
        }

    return _render


def test_harness_reads_stage_rows_not_phase_attribution(
    bench_db, tmp_path, capsys
):
    """Stage rows exist: P1 gpu/cpu/cloud come from the rows (cloud =
    hero + tts_edge), render_s is the sum of the rows — the 42s
    'render' phase is NOT attributed anywhere."""
    output = tmp_path / "out.mp4"
    output.write_bytes(b"\x00" * 1024)
    _insert_stage_rows(bench_db, "batch-1")
    row = run_benchmark_row(
        pipeline="P1",
        duration_s=30,
        db_path=bench_db,
        render_fn=_mock_render(output),
        sampler=_FakeSampler(),
    )
    assert row["status"] == "done"
    assert row["gpu_s"] == 0.0
    assert row["cloud_s"] == 15.0
    assert row["cpu_s"] == 26.65
    assert row["render_s"] == 39.65
    out = capsys.readouterr().out
    assert "per-stage timings from render_stage_timings" in out
    assert "falling back" not in out


def test_harness_falls_back_and_logs_when_no_stage_rows(
    bench_db, tmp_path, capsys
):
    """No stage rows (a render from before migration 0008): the old
    phase-attributed path runs — and the fallback is LOGGED, never
    silent."""
    output = tmp_path / "out.mp4"
    output.write_bytes(b"\x00" * 1024)
    row = run_benchmark_row(
        pipeline="P1",
        duration_s=30,
        db_path=bench_db,
        render_fn=_mock_render(output),
        sampler=_FakeSampler(),
    )
    assert row["status"] == "done"
    assert row["gpu_s"] == 0.0
    assert row["cloud_s"] == 0.0
    assert row["cpu_s"] == 44.0  # plan 1.5 + render 42.0 + validate 0.5
    assert row["render_s"] == 42.0
    out = capsys.readouterr().out
    assert "no render_stage_timings rows" in out
    assert "falling back to phase-attributed" in out


# ── #147: assemble children, breakdown, failure rows ────────────────────


@pytest.fixture
def migrated_db(tmp_path):
    db_path = tmp_path / "t147.db"
    run_migrations(db_path, MIGRATIONS_DIR)
    return db_path


def _insert(db_path, job_id, stage, ms, detail=None):
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO render_stage_timings "
        "(job_id, stage, started_at, duration_ms, detail) VALUES (?,?,?,?,?)",
        (job_id, stage, 1.0, ms, detail),
    )
    conn.commit()
    conn.close()


def _run_fake_ffmpeg_assemble(tmp_path, **kwargs):
    from utils import video_pipeline as vp

    clip = tmp_path / "c.mp4"
    clip.write_bytes(b"x")
    scene = vp.ScenePlan(
        idx=0, start=0.0, end=3.0, part="hook", source_text="Hi",
        subtitle="Hi", visual_description="", keywords=[], energy="high",
        clip_path=str(clip),
    )

    def _ass(_scenes, _path, audio_path=None, caption_style=None, timing_info=None):
        timing_info["timing_source"] = "whisper"

    with patch.object(vp, "ASSETS_DIR", tmp_path), \
         patch.object(vp, "TEMP_DIR", tmp_path), \
         patch.object(vp, "_ffprobe_duration", return_value=5.0), \
         patch.object(vp, "_write_ass", side_effect=_ass), \
         patch("subprocess.run", return_value=None):
        return vp.assemble_video_ffmpeg([scene], "run147", **kwargs)


def test_assemble_ffmpeg_writes_child_rows_with_job_id(migrated_db, tmp_path):
    result = _run_fake_ffmpeg_assemble(
        tmp_path, job_id="job-1", stage_db_path=migrated_db
    )
    assert result["assembler"] == "ffmpeg"
    rows = {r["stage"]: r for r in _stage_rows(migrated_db, "job-1")}
    assert set(rows) == {
        "assemble", "assemble.captions", "assemble.stitch_encode",
        "assemble.thumbnail",
    }
    assert rows["assemble.captions"]["detail"] == "timing_source=whisper"
    detail = rows["assemble.stitch_encode"]["detail"]
    assert "scenes=1" in detail and "audio_mux=inside" in detail
    assert "codec=" in detail


def test_assemble_ffmpeg_no_child_rows_without_job_id(migrated_db, tmp_path):
    _run_fake_ffmpeg_assemble(tmp_path, stage_db_path=migrated_db)
    conn = sqlite3.connect(str(migrated_db))
    assert conn.execute("SELECT COUNT(*) FROM render_stage_timings").fetchone()[0] == 0
    conn.close()


def test_timed_assemble_failure_detail(migrated_db):
    from utils import video_pipeline as vp

    @vp._timed_assemble
    def boom(*, job_id=None, stage_db_path=None):
        raise ValueError("kaput")

    with pytest.raises(ValueError):
        boom(job_id="job-f", stage_db_path=migrated_db)
    (row,) = _stage_rows(migrated_db, "job-f")
    assert row["stage"] == "assemble"
    assert row["detail"] == "FAILED: ValueError: kaput"


def test_read_stage_times_excludes_assemble_children(migrated_db):
    _insert(migrated_db, "j", "assemble", 100000)
    _insert(migrated_db, "j", "assemble.stitch_encode", 90000)
    _insert(migrated_db, "j", "asset_prep", 10000)
    conn = sqlite3.connect(str(migrated_db))
    assert read_stage_times(conn, ["j"]) == {"assemble": 100.0, "asset_prep": 10.0}
    conn.close()


def test_stage_breakdown_shape_and_shares(migrated_db):
    _insert(migrated_db, "j", "assemble", 100000)
    _insert(migrated_db, "j", "assemble.stitch_encode", 90000)
    _insert(migrated_db, "j", "assemble.captions", 5000)
    _insert(migrated_db, "j", "asset_prep", 10000)
    _insert(migrated_db, "other", "hero", 999000)
    conn = sqlite3.connect(str(migrated_db))
    bd = stage_breakdown(conn, ["j", None])
    conn.close()
    assert bd["total_s"] == 110.0
    assert [s["stage"] for s in bd["stages"]] == ["assemble", "asset_prep"]
    asm = bd["stages"][0]
    assert asm["share_pct"] == 90.9
    assert asm["children"][0] == {
        "stage": "assemble.stitch_encode", "seconds": 90.0,
        "share_pct": 81.8, "share_of_parent_pct": 90.0,
    }
    assert "children" not in bd["stages"][1]
    json.dumps(bd)
    line = format_stage_breakdown(bd)
    assert "assemble=100.0s (91%)" in line and line.endswith("total=110.0s")


def test_stage_breakdown_nests_validation_and_qa_under_finalize(migrated_db):
    # validation + qa are timed INSIDE finalize in _render; counting
    # them at top level would double-count and exceed wall clock.
    _insert(migrated_db, "j", "assemble", 100000)
    _insert(migrated_db, "j", "finalize", 20000)
    _insert(migrated_db, "j", "validation", 2000)
    _insert(migrated_db, "j", "qa", 15000)
    conn = sqlite3.connect(str(migrated_db))
    bd = stage_breakdown(conn, ["j"])
    conn.close()
    assert bd["total_s"] == 120.0
    assert [s["stage"] for s in bd["stages"]] == ["assemble", "finalize"]
    fin = bd["stages"][1]
    assert [c["stage"] for c in fin["children"]] == ["qa", "validation"]
    assert fin["children"][0]["share_of_parent_pct"] == 75.0


def test_stage_breakdown_none_cases(migrated_db, tmp_path):
    conn = sqlite3.connect(str(migrated_db))
    assert stage_breakdown(conn, ["nope"]) is None
    assert stage_breakdown(conn, []) is None
    conn.close()
    bare = sqlite3.connect(str(tmp_path / "bare.db"))
    assert stage_breakdown(bare, ["j"]) is None
    bare.close()
    assert format_stage_breakdown(None) == "no stage timings"


def test_export_stage_timings_reads_batch_and_generation_ids(migrated_db):
    from routes.generate import _export_stage_timings

    _insert(migrated_db, "batch-9", "assemble", 4000)
    _insert(migrated_db, "42", "qa", 1000)
    db = SimpleNamespace(
        sync_session=SimpleNamespace(
            bind=SimpleNamespace(url=f"sqlite+aiosqlite:///{migrated_db}")
        )
    )
    gen = SimpleNamespace(batch_id="batch-9", id=42)
    bd = _export_stage_timings(db, gen)
    assert bd["total_s"] == 5.0
    assert _export_stage_timings(db, SimpleNamespace(batch_id=None, id=7)) is None


def test_failed_stage_records_failed_row(staged_db, tmp_path):
    db_path, session_factory, owner_id = staged_db
    clip = _make_clip(tmp_path / "clip.mp4")
    plan_id = f"plan_{uuid.uuid4().hex[:12]}"
    batch_id, _gen = _seed_job(session_factory, owner_id, plan_id, clip)

    def _tts(_req):
        raise RuntimeError("voice down")

    with patch.object(shot_plan_render, "generate_voice", _tts):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "failed"
    rows = _stage_rows(db_path, batch_id)
    tts_rows = [r for r in rows if r["stage"] == "tts"]
    assert len(tts_rows) == 1
    assert tts_rows[0]["detail"].startswith("FAILED: RuntimeError")
    assert "voice down" in tts_rows[0]["detail"]
    assert [r["stage"] for r in rows].count("hero") == 1


def test_worker_checks_failure_records_failed_row(staged_db, tmp_path):
    """Early-return failures (T7 missing asset) still record their stage.

    Regression: the Dec 11 e2e forced-failure render (deleted uploaded
    clip) wrote only a plan_load row — worker_checks returned early
    without recording.
    """
    db_path, session_factory, owner_id = staged_db
    clip = _make_clip(tmp_path / "clip.mp4")
    plan_id = f"plan_{uuid.uuid4().hex[:12]}"
    batch_id, _gen = _seed_job(session_factory, owner_id, plan_id, clip)
    clip.unlink()  # T7: asset_ref no longer resolves
    result = asyncio.run(
        shot_plan_render.run_shot_plan_render(
            plan_id, owner_id, session_factory=session_factory
        )
    )
    assert result["status"] == "failed"
    rows = _stage_rows(db_path, batch_id)
    wc = [r for r in rows if r["stage"] == "worker_checks"]
    assert len(wc) == 1
    assert wc[0]["detail"].startswith("FAILED:")
    assert "T7" in wc[0]["detail"]
