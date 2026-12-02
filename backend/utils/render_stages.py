"""Per-stage render instrumentation (Phase 4, Gate 2).

One row per render stage per job in ``render_stage_timings``
(migration 0008, plan Appendix C part 2):

* ``job_id`` — a BatchJob uuid or a Generation id, the same
  polymorphic convention as ``job_events`` (see
  ``utils/cost.py record_job_event``).
* ``stage`` — the worker stage name (see :data:`STAGE_NAMES`).
* ``started_at`` — a ``time.perf_counter()`` value: a monotonic span
  start, NOT a wall-clock timestamp. It is only meaningful paired
  with ``duration_ms`` from the same process.
* ``duration_ms`` — the stage wall time in milliseconds.
* ``detail`` — free-form (per-source scene counts for ``asset_prep``,
  the delivered provider for ``tts_*``, credits for ``hero``).

Design rules (the render must never fail because instrumentation
failed):

* Plain ``sqlite3`` writes on an explicit DB path — the worker's
  assembly step runs in a thread (``asyncio.to_thread``) where no
  async session exists, so one sync path serves both the async
  worker and the sync assembler. The caller resolves the path once
  (see :func:`db_path_from_session_url`); when it cannot be
  resolved, recording is skipped with a warning, never an error.
* Recording NEVER raises: a missing table (a DB from before
  migration 0008), a locked DB, or a bad path all log a warning
  and return ``False``. A render that cannot record its timings
  still renders.
* No ORM model for the table (same as ``remotion_benchmark_runs``):
  the table is migration-only by design, read/written with plain
  SQL here and by the Phase 3 Gate 9 bench harness
  (:func:`read_stage_times`).
"""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

logger = logging.getLogger("render_stages")

#: Stage names recorded by ``utils.shot_plan_render._render`` (plan
#: Gate 2 list) and the two assembly sites in
#: ``utils.video_pipeline``. One row per stage per render, except
#: ``hero`` (one row, ~0 ms with detail "no hero scenes" when the
#: plan has none), ``tts_*`` (exactly one row, named for the
#: provider that actually delivered the audio), and ``assemble``
#: (one row per attempt when the ffmpeg path falls back to moviepy
#: — the harness sums durations per stage).
STAGE_NAMES = frozenset(
    {
        "plan_load",
        "worker_checks",
        "slot_acquire",
        "hero",
        "asset_prep",
        "assemble",
        "validation",
        "finalize",
    }
)

#: TTS stage names, by the provider that actually delivered the
#: audio (``generate_voice`` returns it). These are the stage names
#: the bench harness classifies (``tts_edge`` / ``tts_elevenlabs``
#: are cloud, ``tts_kokoro`` is GPU/CPU-local — see
#: ``scripts/bench/run_bench.py _FIXED_STAGE_BUCKETS``). A provider
#: the map does not know falls back to the bare ``"tts"`` stage,
#: which the harness counts as CPU with a loud warning — never a
#: silent misattribution.
_TTS_STAGE_BY_PROVIDER = {
    "edge_tts": "tts_edge",
    "edge": "tts_edge",
    "elevenlabs": "tts_elevenlabs",
    "kokoro": "tts_kokoro",
    "gtts": "tts_gtts",
    "pyttsx3": "tts_pyttsx3",
    "free": "tts_free",
    "silent": "tts_silent",
}


def tts_stage_name(provider: str | None) -> str:
    """Stage name for the TTS call that delivered ``provider``."""
    return _TTS_STAGE_BY_PROVIDER.get(
        (provider or "").strip().lower(), "tts"
    )


def db_path_from_session_url(url: str | None) -> Path | None:
    """Resolve a SQLAlchemy SQLite URL to a filesystem path.

    Accepts ``sqlite:///path`` and ``sqlite+aiosqlite:///path``;
    relative paths resolve against ``backend/`` exactly like
    ``database.py``'s ``_normalize_database_url``. Returns ``None``
    for ``:memory:`` (no file to write to), non-SQLite URLs, and
    anything unparseable — the caller then skips recording.
    """
    raw = (url or "").strip()
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if raw.startswith(prefix):
            path_part = raw[len(prefix):]
            break
    else:
        return None
    if not path_part or path_part == ":memory:":
        return None
    path = Path(path_part)
    if not path.is_absolute():
        backend_dir = Path(__file__).resolve().parent.parent
        path = (backend_dir / path).resolve()
    return path


def resolve_db_path(db_url: str | None = None) -> Path | None:
    """Resolve the app DB path from an explicit URL or ``DATABASE_URL``.

    ``db_url`` wins when given; otherwise the ``DATABASE_URL`` env
    var (same default as ``database.py``). Returns ``None`` when no
    usable file path can be resolved.
    """
    import os

    url = db_url or os.getenv(
        "DATABASE_URL", "sqlite+aiosqlite:///threadangle.db"
    )
    return db_path_from_session_url(url)


def record_stage_timing(
    db_path: str | Path | None,
    *,
    job_id: str | int | None,
    stage: str,
    started_at: float,
    duration_ms: float | None = None,
    finished_at: float | None = None,
    detail: str | None = None,
) -> bool:
    """Write one ``render_stage_timings`` row. Never raises.

    ``duration_ms`` wins when given; otherwise it is computed from
    the ``perf_counter`` span (``finished_at - started_at``), with
    ``finished_at`` defaulting to now. Returns ``True`` when the row
    was written, ``False`` when recording was skipped (no DB path,
    no job id, missing table, locked DB, ...) — the caller logs
    nothing more; the warning here is the record.
    """
    if db_path is None or job_id is None or str(job_id) == "":
        logger.warning(
            "[render_stages] skipping stage %r: no db path / job id",
            stage,
        )
        return False
    if duration_ms is None:
        end = finished_at if finished_at is not None else time.perf_counter()
        duration_ms = max(0.0, (end - float(started_at)) * 1000.0)
    try:
        conn = sqlite3.connect(str(db_path), timeout=10.0)
        try:
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute(
                "INSERT INTO render_stage_timings "
                "(job_id, stage, started_at, duration_ms, detail) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    str(job_id),
                    str(stage),
                    float(started_at),
                    round(float(duration_ms), 3),
                    (str(detail)[:500] if detail else None),
                ),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        # Missing table (pre-0008 DB), locked DB, bad path — the
        # render goes on; the missing timings are the loss, not
        # the video.
        logger.warning(
            "[render_stages] could not record stage %r for job %s: %s",
            stage,
            job_id,
            exc,
        )
        return False
    return True


@contextmanager
def timed_stage(
    db_path: str | Path | None,
    job_id: str | int | None,
    stage: str,
    detail: str | None = None,
) -> Iterator[None]:
    """Time a ``perf_counter`` span and record it as one stage row.

    Records on exit even when the block raises (the row's detail
    then notes the failure) — a failed stage's duration is still
    a measurement, and the exception propagates unchanged.
    """
    started_at = time.perf_counter()
    failure: str | None = None
    try:
        yield
    except Exception as exc:  # noqa: BLE001 — recorded, then re-raised
        failure = f"{type(exc).__name__}: {exc}"[:200]
        raise
    finally:
        note = detail
        if failure is not None:
            note = f"FAILED: {failure}" + (f" | {detail}" if detail else "")
        record_stage_timing(
            db_path,
            job_id=job_id,
            stage=stage,
            started_at=started_at,
            detail=note,
        )


def read_stage_times(
    conn: sqlite3.Connection, job_ids: list[str | int | None]
) -> dict[str, float] | None:
    """Per-stage seconds for a job, from ``render_stage_timings``.

    Used by the Phase 3 Gate 9 bench harness
    (``scripts/bench/run_bench.py``): when a render wrote stage
    rows, the harness attributes time per operation instead of
    attributing the whole ``render`` phase to one pipeline's
    dominant compute.

    Returns ``{stage: seconds}`` (durations summed per stage, so a
    retried stage contributes both attempts), or ``None`` when
    there is nothing to read — the table does not exist (a render
    from before migration 0008) or no rows match the job ids. The
    caller treats ``None`` as "use the old phase-attributed path"
    and LOGS that fallback, never silently.
    """
    ids = [str(job_id) for job_id in (job_ids or []) if job_id is not None]
    if not ids:
        return None
    try:
        rows = conn.execute(
            "SELECT stage, SUM(duration_ms) / 1000.0 FROM "
            "render_stage_timings WHERE job_id IN (%s) "
            "GROUP BY stage" % ",".join("?" * len(ids)),
            ids,
        ).fetchall()
    except sqlite3.Error as exc:
        logger.warning(
            "[render_stages] cannot read stage timings (%s) — "
            "caller falls back to phase attribution",
            exc,
        )
        return None
    if not rows:
        return None
    return {str(stage): round(float(seconds or 0.0), 3) for stage, seconds in rows}
