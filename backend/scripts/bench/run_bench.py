"""Phase 3, Gate 9 — benchmark runner (one benchmark row per invocation).

Runs one of the 10 benchmark runs (plan §6): builds the benchmark
Shot Plan from the fixed script, renders it through the named
pipeline, and records every metric to the ``benchmark_runs`` table
(migration 0006). Supports ``--resume`` — the 10 runs span sessions,
so a second invocation with the same pipeline/duration skips the
row instead of duplicating it (the repeat run uses ``--occurrence 2``).

The 10 runs
------------
3 pipelines x 3 durations, same script per duration across all three
pipelines (same words, same hook, same beats — the only variable is
the pipeline), + 1 repeat of the 30s local-only run:

* P1 — existing hybrid: stock + Edge TTS + CPU Whisper + libx264
  (today's path, the baseline). No GPU needed.
* P2 — local-only: local images + local TTS + GPU Whisper + NVENC,
  zero cloud spend. Needs a GPU.
* P3 — hybrid-with-Runway-hook: P2 plus one Runway hero shot, hook
  scene only, approved spend. Needs a GPU.

GPU refusal
-----------
A GPU pipeline (P2/P3) on a machine with no GPU FAILS LOUDLY
(:class:`NoGpuError` naming the missing hardware) — never a silent
CPU run mislabelled as a GPU run. ``LOCAL_GPU_ENABLED=on`` semantics
apply to benchmark runs: the capability probe must report a usable
CUDA GPU, or the run does not start.

How the numbers are measured (plan §6.4 — never estimated)
-----------------------------------------------------------
* Wall time: ``time.perf_counter()`` around the whole run.
* Render time: ``perf_counter()`` around the shot-plan worker call.
* GPU/CPU/cloud time: the render function returns ``stage_times``
  (stage name -> timed seconds); :func:`classify_stage_times` buckets
  them (GPU: whisper/sdxl/wan/realesrgan/nvenc-encode on P2/P3;
  CPU: plan/validate/assemble/local-TTS/CPU-whisper/libx264-encode;
  cloud: Edge/ElevenLabs TTS, Runway hero). Phase 4, Gate 2: the
  worker now writes per-stage rows to ``render_stage_timings``
  (migration 0008 — plan_load, worker_checks, slot_acquire, hero,
  tts_<provider>, asset_prep, assemble, validation, finalize), and
  this harness reads them (:func:`read_stage_times`) instead of
  attributing the whole ``render`` phase to one pipeline's dominant
  compute. The old phase-attributed path is kept as a fallback when
  no stage rows exist (a render from before migration 0008), and
  the fallback is LOGGED, never silent. Cloud time inside the
  render phase (Edge TTS, the Runway hero poll) is therefore
  measured per stage when rows exist; on the fallback path it is
  included in the attributed bucket, and ``cloud_s`` is 0.0 unless
  the render function reports a cloud stage separately.
  Nothing here is estimated after the fact.
* Peak VRAM / RAM: :class:`sample_vram.Sampler` (nvidia-smi +
  psutil, every 2 s, max recorded).
* Failures / retries: counted from ``job_events`` for the run's
  batch/plan/generation ids (``status='failed'`` counts as a
  failure; a ``retry`` stage — or ``retry`` in the detail — counts
  as a retry).
* Cost: read from the ``cost_ledger`` for the run's generation
  (actuals only, never estimates): 0.0 when the generation has no
  ledger rows at all (zero cloud spend), NULL when ledger rows
  exist but no actuals have been recorded yet.
* Output size: the rendered file's bytes on disk.
* Visual score / manual correction time: NULL until the review;
  record them afterwards with ``--review-only``.

A failed render records NO benchmark row (a failed run is not a
completed row — ``--resume`` only skips completed rows). The
failure is visible in the plan's ``error_message`` + ``job_events``
and on stdout/stderr; re-run the same command to retry it.

Laptop-only note: the GPU pipelines and the real render path run
on the OMEN only. On this VM (no GPU) P2/P3 refuse, and P1 runs
only with a mocked render (the tests) — the real P1 render needs
stock + Edge TTS, which are laptop-only in practice.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
# The bench package itself (for `sample_vram` when this file is run
# directly as `python scripts/bench/run_bench.py`).
_BENCH_DIR = Path(__file__).resolve().parent
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

from sample_vram import NoNvidiaSmiError, Sampler  # noqa: E402
from utils.render_stages import read_stage_times  # noqa: E402

# ── Pipelines (plan §6.3) ───────────────────────────────────────────────────

PIPELINES: dict[str, dict] = {
    "P1": {
        "label": "existing hybrid (stock + Edge TTS + CPU Whisper + libx264)",
        "needs_gpu": False,
        "local_gpu_enabled": "off",
        "video_encoder": "cpu",
    },
    "P2": {
        "label": "local-only (local images + local TTS + GPU Whisper + NVENC)",
        "needs_gpu": True,
        "local_gpu_enabled": "on",
        "video_encoder": "auto",
    },
    "P3": {
        "label": "hybrid-with-Runway-hook (P2 + one Runway hero shot, hook only)",
        "needs_gpu": True,
        "local_gpu_enabled": "on",
        "video_encoder": "auto",
    },
}

DURATIONS = (30, 60, 90)

# The 10 expected rows: (pipeline, duration_s, occurrence). The 10th
# run is the repeat of the 30s local-only run (occurrence 2).
EXPECTED_RUNS: list[tuple[str, int, int]] = [
    (pipeline, duration, 1)
    for pipeline in ("P1", "P2", "P3")
    for duration in DURATIONS
] + [("P2", 30, 2)]

# ── Fixed benchmark scripts (plan §6.3) ─────────────────────────────────────
#
# Same script per duration across all three pipelines — same words,
# same hook, same beats; the only variable is the pipeline. Chair-
# stand test (BodyTruth Part 10 topic, Wu et al. JAMA Network Open
# 2026). Word counts are approximate at the ~157 wpm planner pace;
# the render measures the real TTS duration — the duration_s bucket
# is the target, not a claim.

BENCH_SCRIPTS: dict[int, str] = {
    30: (
        "Can you pass this test? Stand up from a chair ten times in "
        "thirty seconds — no hands, never stopping. People in the top "
        "fifth lived forty-five percent longer in a study of thirteen "
        "thousand adults. Sit tall, feet flat, arms crossed. Stand all "
        "the way up, sit all the way down. Try it now, count each rep, "
        "and comment your number below. No gym, no equipment. Start "
        "with one a day. If you wobble, hold the chair — safety first."
    ),
    60: (
        "Can you pass this test? Stand up from a chair ten times in "
        "thirty seconds — no hands, never stopping. People in the top "
        "fifth lived forty-five percent longer in a study of thirteen "
        "thousand adults. That is not a gym test. It is a "
        "chair, a timer, and you. Sit tall, feet flat on the floor, "
        "arms crossed over your chest. Stand all the way up, then sit "
        "all the way down — that is one rep. No hands on your knees, "
        "no rocking forward for momentum. Ten reps, thirty seconds. "
        "If you finish all ten, you are in the top group. If you "
        "stop at five, that is your number — and your starting point. "
        "Try it now, count each rep, and comment your number below. "
        "One set a day, same chair, same time. No gym, no equipment."
    ),
    90: (
        "Can you pass this test? Stand up from a chair ten times in "
        "thirty seconds — no hands, never stopping. People in the top "
        "fifth lived forty-five percent longer in a study of thirteen "
        "thousand adults. That is not a gym test. It is a chair, a "
        "timer, and you — and it measures the exact strength you need "
        "to get out of bed, off the sofa, and up from the floor. Sit "
        "tall, feet flat on the floor, arms crossed over your chest. "
        "Stand all the way up, then sit all the way down — that is one "
        "rep. No hands on your knees, no rocking forward for momentum. "
        "Ten reps, thirty seconds. If you finish all ten, you are in "
        "the top group. If you stop at five, that is your number — and "
        "your starting point, not a verdict. Practice one set a day, "
        "same chair, same time, and retest every Sunday. Most people "
        "add two or three reps in the first month. If you feel dizzy "
        "or your knees hurt, stop and hold the chair — safety first. "
        "Try it now, count each rep, and comment your number below."
    ),
}

BENCH_TOPIC = "chair-stand test"


def script_hash(duration_s: int) -> str:
    """sha256 of the fixed script for a duration (reproducible)."""
    return hashlib.sha256(BENCH_SCRIPTS[int(duration_s)].encode("utf-8")).hexdigest()


def script_words(duration_s: int) -> int:
    return len(BENCH_SCRIPTS[int(duration_s)].split())


# ── Stage classification (GPU / CPU / cloud) ───────────────────────────────

# Stages whose bucket is fixed whatever the pipeline.
_FIXED_STAGE_BUCKETS: dict[str, str] = {
    "plan": "cpu",
    "validate": "cpu",
    "assemble": "cpu",
    "tts_kokoro": "cpu",
    "tts_edge": "cloud",
    "tts_elevenlabs": "cloud",
    "hero": "cloud",
    "sdxl": "gpu",
    "wan": "gpu",
    "realesrgan": "gpu",
    "encode_nvenc": "gpu",
    "encode_libx264": "cpu",
    # Phase 4, Gate 2 — per-stage rows from render_stage_timings
    # (migration 0008). The worker stages are all CPU-side
    # orchestration except hero (cloud) and the TTS provider stages
    # above; a free/local TTS is CPU, a Google TTS call is cloud.
    "plan_load": "cpu",
    "worker_checks": "cpu",
    "slot_acquire": "cpu",
    "asset_prep": "cpu",
    "validation": "cpu",
    "finalize": "cpu",
    "tts_gtts": "cloud",
    "tts_pyttsx3": "cpu",
    "tts_free": "cpu",
    "tts_silent": "cpu",
}


def classify_stage_times(
    stage_times: dict[str, float], pipeline: str
) -> tuple[float, float, float]:
    """Split timed stages into (gpu_s, cpu_s, cloud_s).

    ``whisper`` and ``encode`` resolve by pipeline: GPU Whisper /
    NVENC on P2/P3, CPU Whisper / libx264 on P1. The bare ``render``
    phase (the default render function's single timed worker call)
    is attributed to the pipeline's dominant compute (P1 -> CPU,
    P2/P3 -> GPU) — see the module docstring. Phase 4, Gate 2:
    when the render wrote ``render_stage_timings`` rows, the caller
    (``run_benchmark_row``) replaces the ``render`` phase with those
    per-stage rows before calling this function, so the attribution
    here is per operation, not per phase; this function's ``render``
    rule is then only the fallback for renders from before
    migration 0008. An unknown stage is counted as CPU and named on
    stdout (never silently dropped).
    """
    gpu = cpu = cloud = 0.0
    for stage, seconds in (stage_times or {}).items():
        seconds = float(seconds or 0.0)
        if stage in ("whisper", "encode"):
            bucket = "gpu" if pipeline in ("P2", "P3") else "cpu"
        elif stage == "render":
            bucket = "gpu" if pipeline in ("P2", "P3") else "cpu"
        else:
            bucket = _FIXED_STAGE_BUCKETS.get(stage)
            if bucket is None:
                print(
                    f"[run_bench] WARNING: unknown stage {stage!r} "
                    "counted as CPU time"
                )
                bucket = "cpu"
        if bucket == "gpu":
            gpu += seconds
        elif bucket == "cloud":
            cloud += seconds
        else:
            cpu += seconds
    return round(gpu, 3), round(cpu, 3), round(cloud, 3)


# ── Errors ─────────────────────────────────────────────────────────────────


class NoGpuError(RuntimeError):
    """A GPU pipeline was requested on a machine with no usable GPU."""


class BenchmarkError(RuntimeError):
    """The benchmark run itself failed (render, validation, DB)."""


# ── GPU gate ───────────────────────────────────────────────────────────────


def require_gpu_for_pipeline(pipeline: str, *, capability: dict | None = None) -> dict:
    """Fail loudly when a GPU pipeline has no GPU (plan Appendix C:
    ``LOCAL_GPU_ENABLED=on`` semantics for benchmark runs).

    Returns the capability snapshot for P2/P3; P1 needs no GPU and
    returns an empty dict. Raises :class:`NoGpuError` naming the
    missing hardware — never a silent CPU run mislabelled as GPU.
    ``capability`` is a test seam (a pre-built snapshot dict); when
    omitted the real probe runs with ``force_refresh=True``.
    """
    if pipeline not in PIPELINES:
        raise BenchmarkError(f"unknown pipeline {pipeline!r} (want P1/P2/P3)")
    if not PIPELINES[pipeline]["needs_gpu"]:
        return {}
    if capability is None:
        from utils.gpu_capability import get_gpu_capability

        capability = get_gpu_capability(force_refresh=True)
    cap = capability
    if not cap.get("available"):
        reason = cap.get("reason") or "no GPU detected"
        raise NoGpuError(
            f"pipeline {pipeline} needs a GPU but this machine has "
            f"none usable: {reason}. GPU benchmarks (P2/P3) run on "
            "the laptop only (Gate 0 smoke test S1 must pass there); "
            "run P1 here, or fix the GPU first."
        )
    return cap


# ── DB helpers (sqlite3; the app DB is SQLite) ──────────────────────────────


def resolve_db_path(db_arg: str | None) -> Path:
    """Explicit --db, else DATABASE_URL (sqlite), else backend/threadangle.db."""
    if db_arg:
        return Path(db_arg)
    url = (os.getenv("DATABASE_URL") or "").strip()
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if url.startswith(prefix):
            raw = url[len(prefix):]
            path = Path(raw)
            if not path.is_absolute():
                path = (BACKEND_DIR / path).resolve()
            return path
    return BACKEND_DIR / "threadangle.db"


def ensure_benchmark_table(conn: sqlite3.Connection) -> None:
    """CREATE TABLE IF NOT EXISTS for benchmark_runs (safety net —
    the laptop flow runs migration 0006 first; this only covers a DB
    the migrations have not touched yet)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS benchmark_runs ("
        "id INTEGER NOT NULL, pipeline VARCHAR NOT NULL, "
        "duration_s INTEGER NOT NULL, script_hash VARCHAR NOT NULL, "
        "wall_s FLOAT, gpu_s FLOAT, cpu_s FLOAT, cloud_s FLOAT, "
        "peak_vram_mb INTEGER, peak_ram_mb INTEGER, render_s FLOAT, "
        "failures INTEGER, retries INTEGER, cost_usd_actual FLOAT, "
        "manual_correction_min FLOAT, output_mb FLOAT, "
        "visual_score INTEGER, "
        "created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), "
        "PRIMARY KEY (id))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS "
        "\"ix_benchmark_runs_pipeline_duration\" "
        "ON \"benchmark_runs\" (\"pipeline\", \"duration_s\")"
    )
    conn.commit()


def count_completed(
    conn: sqlite3.Connection, pipeline: str, duration_s: int
) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM benchmark_runs "
        "WHERE pipeline = ? AND duration_s = ?",
        (pipeline, duration_s),
    ).fetchone()
    return int(row[0]) if row else 0


def insert_row(conn: sqlite3.Connection, row: dict) -> int:
    columns = [
        "pipeline", "duration_s", "script_hash", "wall_s", "gpu_s",
        "cpu_s", "cloud_s", "peak_vram_mb", "peak_ram_mb", "render_s",
        "failures", "retries", "cost_usd_actual",
        "manual_correction_min", "output_mb", "visual_score",
    ]
    values = [row.get(c) for c in columns]
    cur = conn.execute(
        f"INSERT INTO benchmark_runs ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})",
        values,
    )
    conn.commit()
    return int(cur.lastrowid)


def fetch_rows(conn: sqlite3.Connection) -> list[dict]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM benchmark_runs ORDER BY pipeline, duration_s, id"
    ).fetchall()
    return [dict(r) for r in rows]


def count_job_events(
    conn: sqlite3.Connection, job_ids: list[str]
) -> tuple[int, int]:
    """(failures, retries) from job_events for the run's job ids.

    Failures: ``status='failed'``. Retries: a ``retry`` stage, or
    ``retry`` in the detail text. Only the run's own batch / plan /
    generation ids are counted — never the whole table.
    """
    ids = [str(i) for i in job_ids if i is not None]
    if not ids:
        return 0, 0
    placeholders = ", ".join("?" for _ in ids)
    failures = conn.execute(
        f"SELECT COUNT(*) FROM job_events WHERE job_id IN ({placeholders}) "
        "AND status = 'failed'",
        ids,
    ).fetchone()[0]
    retries = conn.execute(
        f"SELECT COUNT(*) FROM job_events WHERE job_id IN ({placeholders}) "
        "AND (stage = 'retry' OR lower(detail) LIKE '%retry%')",
        ids,
    ).fetchone()[0]
    return int(failures), int(retries)


def read_cost_actual(
    conn: sqlite3.Connection, generation_id: int | None
) -> float | None:
    """Ledger actuals for one generation (actuals only, never estimates).

    0.0 when the generation has no ledger rows at all (zero cloud
    spend — the P2 shape); NULL when ledger rows exist but no actuals
    have been recorded yet (planned-only rows are not spend).
    """
    if generation_id is None:
        return 0.0
    rows = conn.execute(
        "SELECT actual_cost_usd FROM cost_ledger WHERE generation_id = ?",
        (generation_id,),
    ).fetchall()
    if not rows:
        return 0.0
    actuals = [float(r[0]) for r in rows if r[0] is not None]
    if not actuals:
        return None
    return round(sum(actuals), 4)


def record_review(
    conn: sqlite3.Connection,
    *,
    pipeline: str,
    duration_s: int,
    occurrence: int = 1,
    visual_score: int | None = None,
    manual_correction_min: float | None = None,
) -> dict:
    """Record the phone review on an existing row (visual score 1–5,
    manual correction minutes). Picks the Nth row for the pipeline /
    duration (occurrence 1 = first run, 2 = the repeat). Raises
    BenchmarkError when the row does not exist yet."""
    if visual_score is not None and visual_score not in (1, 2, 3, 4, 5):
        raise BenchmarkError(
            f"visual_score must be 1–5, got {visual_score!r}"
        )
    rows = conn.execute(
        "SELECT id FROM benchmark_runs WHERE pipeline = ? AND duration_s = ? "
        "ORDER BY id",
        (pipeline, duration_s),
    ).fetchall()
    if len(rows) < occurrence:
        raise BenchmarkError(
            f"no benchmark row for {pipeline}/{duration_s}s occurrence "
            f"{occurrence} yet — run it first, then record the review"
        )
    row_id = rows[occurrence - 1][0]
    updates: list[str] = []
    params: list = []
    if visual_score is not None:
        updates.append("visual_score = ?")
        params.append(int(visual_score))
    if manual_correction_min is not None:
        updates.append("manual_correction_min = ?")
        params.append(float(manual_correction_min))
    if not updates:
        raise BenchmarkError("nothing to record: pass --visual-score and/or --manual-correction-min")
    params.append(row_id)
    conn.execute(
        f"UPDATE benchmark_runs SET {', '.join(updates)} WHERE id = ?",
        params,
    )
    conn.commit()
    return {"id": row_id, "visual_score": visual_score,
            "manual_correction_min": manual_correction_min}


# ── Default render (real worker, laptop-only) ──────────────────────────────
#
# Builds the benchmark Shot Plan from the fixed script (beats split by
# sentence: hook / body / CTA), routes it with the production Asset
# Router (P3: hook scene approved as the Runway hero), approves it,
# creates the BatchJob + Generation exactly as the render endpoint
# does, and calls the production shot-plan worker. All imports are
# lazy — importing this module never needs the app, torch, or a GPU.


def _split_beats(script: str, duration_s: int) -> list[dict]:
    """Split the script into hook/body/CTA scenes with start/end times
    proportional to word count (the plan's beats, not a new plan)."""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", script.strip()) if s.strip()]
    if len(sentences) < 3:
        sentences = [script.strip()]
    hook = [sentences[0]]
    cta = [sentences[-1]]
    body = sentences[1:-1] or sentences[1:]
    groups = [("hook", hook), ("body", body), ("cta", cta)]
    total_words = max(1, len(script.split()))
    scenes: list[dict] = []
    cursor = 0.0
    for idx, (part, lines) in enumerate(groups):
        text = " ".join(lines)
        words = max(1, len(text.split()))
        span = duration_s * words / total_words
        scenes.append(
            {
                "idx": idx,
                "part": part,
                "start_s": round(cursor, 2),
                "end_s": round(cursor + span, 2),
                "narration_text": text,
                "on_screen_text": text[:80],
                "visual_description": (
                    "older adult mid-stand from a chair, struggling "
                    "slightly, bright living room, photorealistic"
                    if part == "hook"
                    else "older adult standing up from a chair in a "
                    "bright living room, natural light, photorealistic, "
                    "full body"
                    if part == "body"
                    else "older adult smiling after finishing the "
                    "chair-stand test, bright living room, photorealistic"
                ),
                "keywords": ["chair stand test", "older adult", "living room"],
                "energy": "high" if part == "hook" else "medium",
            }
        )
        cursor += span
    scenes[-1]["end_s"] = float(duration_s)
    return scenes


def default_render(
    pipeline: str,
    duration_s: int,
    *,
    user_id: int | None = None,
    plan_id: str | None = None,
    db_path: Path | None = None,
) -> dict:
    """Render one benchmark row through the real shot-plan worker.

    Returns ``{"status": "done"|"failed", "stage_times": {...},
    "output_path": str|None, "generation_id": int|None,
    "job_id": str|None (batch id), "plan_id": str, "error": str|None}``.
    ``stage_times`` holds the three phases this function directly
    times (see the module docstring): plan / render / validate.

    NOTE: the worker runs against the app's DATABASE_URL (via
    ``AsyncSessionLocal``), not the ``--db`` path the benchmark row
    is written to — on the laptop both must name the same DB file
    (the runbook's commands do; ``--db`` defaults to the same
    resolution).
    """
    import uuid

    from database import AsyncSessionLocal
    from models import Generation, ShotPlan, ShotScene, User
    from sqlalchemy import select
    from utils import asset_router
    from utils.batch_queue import create_batch_row
    from utils.shot_plan_render import run_shot_plan_render
    from utils.video_encoder import validate_output

    script = BENCH_SCRIPTS[duration_s]
    stages: dict[str, float] = {}
    t0 = time.perf_counter()

    async def _build_and_render() -> dict:
        # ── Resolve the owner user ──────────────────────────────────
        async with AsyncSessionLocal() as db:
            owner = (
                await db.execute(
                    select(User).where(User.email == "krishna.dhakal03@gmail.com")
                )
            ).scalar_one_or_none()
            if owner is None and user_id is None:
                first = (
                    await db.execute(select(User).order_by(User.id))
                ).scalars().first()
                owner_id = first.id if first is not None else None
            else:
                owner_id = user_id if user_id is not None else owner.id
            if owner_id is None:
                raise BenchmarkError("no user in the DB to own the benchmark plan")

        # ── Build the plan + scenes from the fixed script ──────────
        plan_uuid = plan_id or str(uuid.uuid4())
        beats = _split_beats(script, duration_s)
        async with AsyncSessionLocal() as db:
            plan = ShotPlan(
                id=plan_uuid,
                user_id=owner_id,
                topic=BENCH_TOPIC,
                format="bodytruth-test",
                status="draft",
                planned_duration_s=float(duration_s),
            )
            db.add(plan)
            scene_rows: list[ShotScene] = []
            for b in beats:
                scene = ShotScene(
                    shot_plan_id=plan_uuid,
                    idx=b["idx"],
                    start_s=b["start_s"],
                    end_s=b["end_s"],
                    part=b["part"],
                    narration_text=b["narration_text"],
                    on_screen_text=b["on_screen_text"],
                    visual_description=b["visual_description"],
                    keywords=json.dumps(b["keywords"]),
                    energy=b["energy"],
                    asset_status="unmatched",
                )
                db.add(scene)
                scene_rows.append(scene)
            await db.commit()

        # ── Route with the production Asset Router ──────────────────
        # P3: the hook scene (idx 0) is the approved Runway hero —
        # the one approved cloud spend in the benchmark (plan §6.3).
        approvals = {"hero_scenes": [0]} if pipeline == "P3" else None
        results, warnings = await asset_router.route_plan(
            scene_rows,
            budget=0.0,
            approvals=approvals,
            dry_run=False,
            run_id=plan_uuid,
        )
        for warn in warnings:
            print(f"[run_bench] routing warning: {warn}")
        async with AsyncSessionLocal() as db:
            stored = (
                await db.execute(
                    select(ShotScene)
                    .where(ShotScene.shot_plan_id == plan_uuid)
                    .order_by(ShotScene.idx)
                )
            ).scalars().all()
            by_idx = {r["idx"]: r for r in results}
            for scene in stored:
                r = by_idx.get(scene.idx)
                if r is None:
                    continue
                scene.asset_source = r.get("asset_source")
                scene.asset_ref = r.get("asset_ref")
                scene.asset_status = r.get("asset_status")
                scene.fallback_reason = r.get("reason")
                scene.credits_cost = r.get("credits_cost") or 0.0
                # P3 hero: the router returns runway only when the
                # hero is approved; force the hook scene to runway
                # when routing did not (e.g. budget 0) — the spend
                # is approved for this benchmark by the runbook.
                if pipeline == "P3" and scene.idx == 0:
                    scene.asset_source = "runway"
                    scene.asset_status = "matched"
                scene.approved = scene.asset_status in (
                    "matched",
                    "fallback-approved",
                )
            blocked = [s for s in stored if s.asset_status not in (
                "matched", "fallback-approved")]
            if blocked:
                names = ", ".join(
                    f"scene {s.idx} ({s.asset_status})" for s in blocked
                )
                raise BenchmarkError(
                    "benchmark plan has unrenderable scenes after "
                    f"routing: {names} — fix routing before benchmarking"
                )
            plan = (
                await db.execute(
                    select(ShotPlan).where(ShotPlan.id == plan_uuid)
                )
            ).scalar_one()
            plan.status = "approved"
            await db.commit()
        stages["plan"] = time.perf_counter() - t0

        # ── Create the job exactly as the render endpoint does ─────
        batch_id = f"bench_{uuid.uuid4().hex[:12]}"
        t_render = time.perf_counter()
        async with AsyncSessionLocal() as db:
            batch = await create_batch_row(
                db,
                batch_id=batch_id,
                user_id=owner_id,
                total=1,
                topics=[BENCH_TOPIC],
                idempotency_key=f"bench-{pipeline}-{duration_s}-{plan_uuid[:8]}",
            )
            scene_dicts = [
                {
                    "idx": s.idx, "part": s.part,
                    "narration_text": s.narration_text,
                    "asset_source": s.asset_source,
                    "asset_ref": s.asset_ref,
                }
                for s in stored
            ]
            generation = Generation(
                user_id=owner_id,
                input_type="text",
                input_content=BENCH_TOPIC,
                topic=BENCH_TOPIC,
                status="processing",
                batch_id=batch.id,
                video_plan_json=json.dumps(
                    {"shot_plan_id": plan_uuid, "scenes": scene_dicts}
                ),
                video_scenes_json=json.dumps(scene_dicts),
            )
            db.add(generation)
            await db.flush()
            plan = (
                await db.execute(
                    select(ShotPlan).where(ShotPlan.id == plan_uuid)
                )
            ).scalar_one()
            plan.generation_id = generation.id
            plan.status = "rendering"
            await db.commit()
            generation_id = generation.id

        result = await run_shot_plan_render(
            plan_uuid, owner_id, session_factory=AsyncSessionLocal
        )
        stages["render"] = time.perf_counter() - t_render
        if result.get("status") != "done":
            return {
                "status": "failed",
                "stage_times": stages,
                "output_path": None,
                "generation_id": generation_id,
                "job_id": batch_id,
                "plan_id": plan_uuid,
                "error": result.get("error") or "render worker failed",
            }

        # ── Validate the output (Gate 4 contract) ──────────────────
        output_path = result.get("video_file")
        t_validate = time.perf_counter()
        check = validate_output(output_path, expected_duration_s=float(duration_s))
        stages["validate"] = time.perf_counter() - t_validate
        if not check.get("ok"):
            return {
                "status": "failed",
                "stage_times": stages,
                "output_path": output_path,
                "generation_id": generation_id,
                "job_id": batch_id,
                "plan_id": plan_uuid,
                "error": f"output failed validation: {check.get('reason')}",
            }
        return {
            "status": "done",
            "stage_times": stages,
            "output_path": output_path,
            "generation_id": generation_id,
            "job_id": batch_id,
            "plan_id": plan_uuid,
            "error": None,
        }

    return asyncio.run(_build_and_render())


# ── One benchmark row ────────────────────────────────────────────────────────


def run_benchmark_row(
    *,
    pipeline: str,
    duration_s: int,
    db_path: Path | str | None = None,
    occurrence: int = 1,
    resume: bool = False,
    render_fn=None,
    sampler=None,
    user_id: int | None = None,
    plan_id: str | None = None,
) -> dict:
    """Run (or resume-skip) one benchmark row and record it.

    Returns the row dict (with ``status`` "done" or "skipped").
    Raises :class:`NoGpuError` for a GPU pipeline on a GPU-less
    machine, :class:`BenchmarkError` for a failed render or a
    duplicate row without ``--resume``. A failed render records NO
    row — re-run the command to retry it.
    """
    if pipeline not in PIPELINES:
        raise BenchmarkError(f"unknown pipeline {pipeline!r} (want P1/P2/P3)")
    if duration_s not in DURATIONS:
        raise BenchmarkError(f"unknown duration {duration_s!r} (want 30/60/90)")
    if occurrence not in (1, 2):
        raise BenchmarkError(f"occurrence must be 1 or 2, got {occurrence!r}")
    if occurrence == 2 and not (pipeline == "P2" and duration_s == 30):
        raise BenchmarkError(
            "occurrence 2 exists only for the P2/30s repeat run — "
            f"{pipeline}/{duration_s}s has no repeat"
        )

    db = Path(db_path) if db_path is not None else resolve_db_path(None)
    # GPU gate BEFORE any work (and before the DB is touched): a
    # refused run leaves nothing behind.
    require_gpu_for_pipeline(pipeline)

    conn = sqlite3.connect(str(db))
    try:
        ensure_benchmark_table(conn)
        done = count_completed(conn, pipeline, duration_s)
        if done >= occurrence:
            if resume:
                print(
                    f"[run_bench] {pipeline}/{duration_s}s occurrence "
                    f"{occurrence} already recorded ({done} row(s)) — "
                    "skipping (--resume)"
                )
                return {
                    "status": "skipped",
                    "pipeline": pipeline,
                    "duration_s": duration_s,
                    "occurrence": occurrence,
                }
            raise BenchmarkError(
                f"{pipeline}/{duration_s}s occurrence {occurrence} is "
                f"already recorded ({done} row(s)). Pass --resume to "
                "skip it, or --occurrence 2 for the P2/30s repeat run."
            )

        profile = PIPELINES[pipeline]
        print(
            f"[run_bench] {pipeline} ({profile['label']}) — "
            f"{duration_s}s, occurrence {occurrence}, "
            f"script {script_words(duration_s)} words, "
            f"hash {script_hash(duration_s)[:12]}"
        )
        print(
            "[run_bench] effective tier flags: "
            f"LOCAL_GPU_ENABLED={os.getenv('LOCAL_GPU_ENABLED', '(unset)')} "
            f"VIDEO_ENCODER={os.getenv('VIDEO_ENCODER', '(unset)')} "
            f"KOKORO_ENABLED={os.getenv('KOKORO_ENABLED', '(unset)')} "
            f"WAN_ENABLED={os.getenv('WAN_ENABLED', '(unset)')} "
            f"REALESRGAN_ENABLED={os.getenv('REALESRGAN_ENABLED', '(unset)')}"
        )

        # Pipeline env profile for the render (restored afterwards).
        saved_env = {
            k: os.environ.get(k)
            for k in ("LOCAL_GPU_ENABLED", "VIDEO_ENCODER")
        }
        os.environ["LOCAL_GPU_ENABLED"] = profile["local_gpu_enabled"]
        os.environ["VIDEO_ENCODER"] = profile["video_encoder"]

        wall_t0 = time.perf_counter()
        sampler = sampler or Sampler(
            interval_s=2.0, require_vram=profile["needs_gpu"]
        )
        try:
            sampler.start()
        except NoNvidiaSmiError as exc:
            raise BenchmarkError(str(exc)) from exc
        try:
            fn = render_fn or default_render
            result = fn(
                pipeline,
                duration_s,
                user_id=user_id,
                plan_id=plan_id,
                db_path=db,
            )
        finally:
            peaks = sampler.stop()
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        wall_s = round(time.perf_counter() - wall_t0, 3)

        if result.get("status") != "done":
            raise BenchmarkError(
                "render failed — no benchmark row recorded "
                f"(plan {result.get('plan_id')}, "
                f"error: {result.get('error') or 'unknown'})"
            )

        job_ids = [
            result.get("job_id"),
            result.get("plan_id"),
            str(result["generation_id"])
            if result.get("generation_id") is not None
            else None,
        ]

        # Phase 4, Gate 2 — per-stage attribution when the render
        # wrote render_stage_timings rows (migration 0008). The
        # worker stages replace the single "render" phase; the
        # "plan" and "validate" phases timed by the render function
        # stay (they are outside the worker call). When no rows
        # exist (a render from before migration 0008), fall back to
        # the old phase-attributed path — and LOG it, never silently.
        result_stage_times = result.get("stage_times") or {}
        stage_rows = read_stage_times(conn, job_ids)
        if stage_rows is not None:
            stage_times = {
                "plan": result_stage_times.get("plan", 0.0),
                "validate": result_stage_times.get("validate", 0.0),
                **stage_rows,
            }
            render_s = round(sum(stage_rows.values()), 3)
            print(
                "[run_bench] per-stage timings from render_stage_timings "
                f"({len(stage_rows)} stages, render={render_s}s) — "
                "not phase-attributed"
            )
        else:
            print(
                "[run_bench] WARNING: no render_stage_timings rows for "
                f"job {job_ids} — falling back to phase-attributed "
                "render time (pre-Phase-4-Gate-2 render)"
            )
            stage_times = result_stage_times
            render_s = round(float(stage_times.get("render", wall_s)), 3)
        gpu_s, cpu_s, cloud_s = classify_stage_times(stage_times, pipeline)

        output_path = result.get("output_path")
        output_mb = None
        if output_path:
            try:
                output_mb = round(
                    Path(output_path).stat().st_size / (1024 * 1024), 3
                )
            except OSError:
                output_mb = None

        failures, retries = count_job_events(conn, job_ids)
        cost = read_cost_actual(conn, result.get("generation_id"))

        row = {
            "pipeline": pipeline,
            "duration_s": duration_s,
            "script_hash": script_hash(duration_s),
            "wall_s": wall_s,
            "gpu_s": gpu_s,
            "cpu_s": cpu_s,
            "cloud_s": cloud_s,
            "peak_vram_mb": peaks.get("peak_vram_mb"),
            "peak_ram_mb": peaks.get("peak_ram_mb"),
            "render_s": render_s,
            "failures": failures,
            "retries": retries,
            "cost_usd_actual": cost,
            "manual_correction_min": None,
            "output_mb": output_mb,
            "visual_score": None,
        }
        row_id = insert_row(conn, row)
        row["id"] = row_id
        row["status"] = "done"
        print(
            f"[run_bench] recorded row {row_id}: {pipeline}/{duration_s}s "
            f"wall={wall_s}s render={render_s}s gpu={gpu_s}s cpu={cpu_s}s "
            f"cloud={cloud_s}s peak_vram={peaks.get('peak_vram_mb')}MB "
            f"peak_ram={peaks.get('peak_ram_mb')}MB "
            f"cost=${cost} output={output_mb}MB "
            f"failures={failures} retries={retries}"
        )
        return row
    finally:
        conn.close()


# ── CLI ────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run one ThreadAngle GPU benchmark row (Gate 9)."
    )
    parser.add_argument("--pipeline", required=True, choices=["P1", "P2", "P3"])
    parser.add_argument("--duration", required=True, type=int, choices=[30, 60, 90])
    parser.add_argument(
        "--occurrence",
        type=int,
        default=1,
        choices=[1, 2],
        help="1 = the run, 2 = the P2/30s repeat run",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="skip the row when it is already recorded (no duplicate)",
    )
    parser.add_argument("--db", default=None, help="SQLite DB path")
    parser.add_argument("--plan-id", default=None, help="reuse this plan id")
    parser.add_argument("--user-id", type=int, default=None)
    parser.add_argument(
        "--review-only",
        action="store_true",
        help="do not render: record the phone review on an existing row",
    )
    parser.add_argument("--visual-score", type=int, default=None, choices=[1, 2, 3, 4, 5])
    parser.add_argument(
        "--manual-correction-min",
        type=float,
        default=None,
        help="minutes spent fixing the video by hand (review)",
    )
    args = parser.parse_args(argv)

    db = resolve_db_path(args.db)
    if args.review_only:
        conn = sqlite3.connect(str(db))
        try:
            ensure_benchmark_table(conn)
            updated = record_review(
                conn,
                pipeline=args.pipeline,
                duration_s=args.duration,
                occurrence=args.occurrence,
                visual_score=args.visual_score,
                manual_correction_min=args.manual_correction_min,
            )
        except BenchmarkError as exc:
            print(f"[run_bench] ERROR: {exc}", file=sys.stderr)
            return 1
        finally:
            conn.close()
        print(f"[run_bench] review recorded on row {updated['id']}: {updated}")
        return 0

    try:
        run_benchmark_row(
            pipeline=args.pipeline,
            duration_s=args.duration,
            db_path=db,
            occurrence=args.occurrence,
            resume=args.resume,
            user_id=args.user_id,
            plan_id=args.plan_id,
        )
    except NoGpuError as exc:
        print(f"[run_bench] ERROR: {exc}", file=sys.stderr)
        return 2
    except (BenchmarkError, NoNvidiaSmiError) as exc:
        print(f"[run_bench] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
