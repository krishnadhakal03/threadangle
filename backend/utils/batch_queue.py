"""Batch queue — DB-backed helpers (Phase 1, Gate 4) + legacy in-memory queue.

Gate 4 unified the three batch systems on the DB-backed ``BatchJob`` table
(see routes/batch_generation.py). The helpers in the first half of this
module are the single shared implementation every batch route now uses:

* ``create_batch_row`` — insert one ``BatchJob`` row (the batch's durable
  record: intended total, topics, owner, idempotency key).
* ``find_batch_by_idempotency_key`` — double-submit lookup.
* ``refresh_batch_progress`` — recompute completed/failed from the
  ``Generation`` rows (the source of truth, never the counters) and set
  the terminal status. ``total`` is ALWAYS the number of rows in the
  batch (``BatchJob.total_videos``), never the number attempted so far —
  that is what keeps a killed batch from looking complete.
* ``mark_batch_processing`` / ``mark_batch_failed`` — status transitions.

Terminal-status rule (applied only by ``refresh_batch_progress``, once
every item has been attempted, i.e. completed + failed >= total):
``done`` when at least one video succeeded, ``failed`` when every video
failed (with an honest error summary). A batch killed mid-flight never
reaches this rule — it stays ``processing``/``queued`` until startup
recovery (main.startup) marks it ``failed``.

DEPRECATED — the in-memory implementation below (``BATCH_JOBS``,
``create_job``, ``run_job``) is the LOSING implementation from the
pre-Gate-4 era. It is no longer called by any route: it discards partial
results on the first failure, records no user, and vanishes on restart.
It is kept in this file ONLY until the separate Gate 4 deletion commit
removes it (per the readiness report: no deletion in the same commit as
the unification). Do not call it from new code.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Dict, List, Optional

from sqlalchemy import select

from utils.video_pipeline import (
    parse_script,
    build_scene_plan,
    fetch_scene_clips,
    assemble_video,
    make_scene_response,
    resolve_duration_seconds,
)


# ── DB-backed batch helpers (Gate 4 — the ONE batch implementation) ──────────

async def find_batch_by_idempotency_key(session, user_id: int, key: str):
    """Return the user's existing batch with this idempotency key, if any."""
    from models import BatchJob

    if not key:
        return None
    result = await session.execute(
        select(BatchJob).where(
            BatchJob.user_id == user_id,
            BatchJob.idempotency_key == key,
        )
    )
    return result.scalar_one_or_none()


async def create_batch_row(
    session,
    *,
    user_id: int,
    total: int,
    topics: list,
    batch_id: str | None = None,
    niche: str | None = None,
    idempotency_key: str | None = None,
):
    """Insert the durable BatchJob row for a new batch and return it.

    ``total`` is the number of rows in the batch (len(topics)); it never
    changes afterwards, so a killed batch can never report a smaller total.
    """
    from models import BatchJob

    batch = BatchJob(
        id=batch_id or f"batch_{uuid.uuid4().hex[:12]}",
        user_id=user_id,
        total_videos=total,
        status="queued",
        niche=niche,
        topics_json=json.dumps(list(topics)),
        idempotency_key=idempotency_key or None,
    )
    session.add(batch)
    await session.commit()
    await session.refresh(batch)
    return batch


async def mark_batch_processing(session, batch_id: str):
    """Flip a queued batch to processing (first item started)."""
    from models import BatchJob

    result = await session.execute(select(BatchJob).where(BatchJob.id == batch_id))
    batch = result.scalar_one_or_none()
    if batch is not None and batch.status == "queued":
        batch.status = "processing"
        await session.commit()
    return batch


async def mark_batch_failed(session, batch_id: str, error: str):
    """Mark a batch failed with an honest reason (batch-level failure)."""
    from models import BatchJob

    result = await session.execute(select(BatchJob).where(BatchJob.id == batch_id))
    batch = result.scalar_one_or_none()
    if batch is not None:
        batch.status = "failed"
        batch.error_message = str(error)[:500]
        if batch.completed_at is None:
            batch.completed_at = datetime.utcnow()
        await session.commit()
    return batch


async def batch_is_cancelled(session, batch_id: str) -> bool:
    """True when the batch was cancelled (DELETE /api/jobs/{id}).

    Workers check this before starting each item so a cancelled batch
    stops after the current item instead of rendering the rest.
    """
    from models import BatchJob

    result = await session.execute(select(BatchJob).where(BatchJob.id == batch_id))
    batch = result.scalar_one_or_none()
    return batch is not None and batch.status == "cancelled"


async def refresh_batch_progress(session, batch_id: str):
    """Recompute a batch's counters from its Generation rows and, when every
    item has been attempted, set the terminal status.

    The Generation rows are the source of truth: completed = rows with
    status "success", failed = rows with status "failed". The stored
    counters (completed_videos / failed_videos) are a cache kept in sync
    here, for the list endpoint. Terminal rule: all attempted and at least
    one success -> "done"; all attempted and zero successes -> "failed"
    with an error summary (an all-failed batch must not look complete).
    A batch with items still unattempted keeps its current status, and a
    batch that is already terminal (done/failed/cancelled) is never
    moved back to "done" by a later refresh — only its counters sync.
    """
    from models import BatchJob, Generation

    result = await session.execute(select(BatchJob).where(BatchJob.id == batch_id))
    batch = result.scalar_one_or_none()
    if batch is None:
        return None

    rows = await session.execute(
        select(Generation).where(Generation.batch_id == batch_id)
    )
    videos = rows.scalars().all()
    completed = sum(1 for v in videos if v.status == "success")
    failed = sum(1 for v in videos if v.status == "failed")
    batch.completed_videos = completed
    batch.failed_videos = failed

    total = batch.total_videos or 0
    # Only a live batch (queued/processing) may transition to a terminal
    # status here. A batch already failed (e.g. by a render timeout) or
    # cancelled (DELETE /api/jobs/{id}) keeps that status — a later
    # refresh must never overwrite it with "done", even if every item
    # was eventually attempted. Counters are still synced.
    if (
        total > 0
        and (completed + failed) >= total
        and batch.status in {"queued", "processing"}
    ):
        if completed > 0:
            batch.status = "done"
        else:
            batch.status = "failed"
            first_error = next(
                (v.error_message for v in videos if v.error_message), None
            )
            batch.error_message = (
                f"All {total} videos in this batch failed."
                + (f" First error: {first_error}" if first_error else "")
            )[:500]
        if batch.completed_at is None:
            batch.completed_at = datetime.utcnow()
    await session.commit()
    return batch


# ── DEPRECATED in-memory queue (pre-Gate-4 losing implementation) ─────────────
# Kept ONLY until the separate Gate 4 deletion commit removes it. No route
# calls this code any more; it is not the source of truth for any status.

BATCH_JOBS: Dict[str, Dict[str, object]] = {}


def create_job(items: List[Dict[str, object]]) -> str:
    job_id = f"batch_{uuid.uuid4().hex[:10]}"
    BATCH_JOBS[job_id] = {
        "status": "queued",
        "items": items,
        "results": [],
        "error": None,
    }
    return job_id


async def run_job(job_id: str) -> Dict[str, object]:
    job = BATCH_JOBS.get(job_id)
    if not job:
        return {"status": "missing"}

    job["status"] = "running"
    results = []
    try:
        for item in job["items"]:
            script = (item.get("script") or "").strip()
            hook = item.get("hook")
            body = item.get("body")
            cta = item.get("cta")
            duration = int(item.get("duration_seconds") or 12)

            parts = parse_script(script, hook=hook, body=body, cta=cta)
            duration_seconds = resolve_duration_seconds(parts, duration)
            scenes = build_scene_plan(parts, duration_seconds=duration_seconds)
            scenes = await fetch_scene_clips(scenes, run_id=job_id)
            render = assemble_video(scenes, run_id=f"{job_id}_{len(results)+1}")
            results.append({
                "success": True,
                "video_path": render.get("video_path"),
                "subtitle_path": render.get("subtitle_path"),
                "scenes": make_scene_response(scenes),
            })

        job["status"] = "done"
        job["results"] = results
    except Exception as exc:
        job["status"] = "failed"
        job["error"] = str(exc)

    return job
