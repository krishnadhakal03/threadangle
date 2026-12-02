"""Durable job status API (Phase 1, Gate 4).

GET /api/jobs/{id}    — persisted progress for one job, from the DB only.
DELETE /api/jobs/{id} — cancel a QUEUED job; in-flight jobs cannot be
                         cancelled in Phase 1 (409).

A "job" is either a BatchJob (string id, e.g. "batch_...") or a single
Generation row (integer id). Both are looked up for the requesting user
only; a job owned by someone else (or not existing) is a 404, so job
existence is never leaked across users.

Progress is NEVER fabricated here: percent/stage/message come from the
row's persisted columns (Generation.progress_json / current_stage, or a
batch's counters). When a job has reported no progress yet, percent is
null and the message says so — not a made-up "Processing... 5%".
"""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import require_full_access_user
from database import get_db
from models import BatchJob, Generation, User

router = APIRouter(prefix="/api/jobs", tags=["Jobs"])

ORPHANED_MESSAGE = "Orphaned: server restarted during generation. Please re-submit."


def _batch_progress(batch: BatchJob, completed: int, failed: int) -> dict:
    total = batch.total_videos or 0
    attempted = completed + failed
    percent = round(attempted / total * 100, 1) if total else None
    return {
        "job_id": batch.id,
        "kind": "batch",
        "status": batch.status,
        "percent": percent,
        "stage": batch.status,
        "message": batch.error_message if batch.status in {"failed", "cancelled"} else None,
        "error": batch.error_message,
        "total": total,
        "completed": completed,
        "failed": failed,
    }


def _generation_progress(gen: Generation) -> dict:
    stored = None
    if gen.progress_json:
        try:
            stored = json.loads(gen.progress_json)
        except Exception:
            stored = None
    if gen.status == "success":
        percent, stage, message = 100, "done", "Video generation complete!"
    elif gen.status == "failed":
        # The last persisted progress (if any) is still the truth about
        # how far the job got before it failed — e.g. 35% when the server
        # died mid-render and startup recovery marked it failed. When the
        # worker itself reported the failure it already wrote percent 0.
        percent = stored.get("percent") if stored is not None else 0
        stage, message = "error", gen.error_message or "Generation failed."
    elif gen.status == "cancelled":
        percent = stored.get("percent") if stored is not None else 0
        stage, message = "cancelled", "Job cancelled before it started."
    elif stored is not None:
        percent = stored.get("percent")
        stage = stored.get("step") or gen.current_stage
        message = stored.get("message")
    else:
        # Honest unknown: the job was queued but never reported progress.
        percent, stage, message = None, gen.current_stage or "queued", "Queued — no progress reported yet."
    return {
        "job_id": gen.id,
        "kind": "generation",
        "status": gen.status,
        "percent": percent,
        "stage": stage,
        "message": message,
        "error": gen.error_message,
        "total": None,
        "completed": None,
        "failed": None,
    }


async def _load_job(db: AsyncSession, job_id: str, user_id: int):
    """Return (kind, row) for a job id owned by user_id, or (None, None).

    BatchJob ids are strings ("batch_..." or uuid); Generation ids are
    integers. A numeric-looking id is tried as a Generation first only
    when no BatchJob matches, so the two namespaces never collide.
    """
    batch_result = await db.execute(
        select(BatchJob).where(BatchJob.id == job_id, BatchJob.user_id == user_id)
    )
    batch = batch_result.scalar_one_or_none()
    if batch is not None:
        return "batch", batch
    try:
        gen_id = int(job_id)
    except (TypeError, ValueError):
        return None, None
    gen_result = await db.execute(
        select(Generation).where(
            Generation.id == gen_id, Generation.user_id == user_id
        )
    )
    gen = gen_result.scalar_one_or_none()
    if gen is not None:
        return "generation", gen
    return None, None


@router.get("/{job_id}")
async def get_job(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Persisted progress for one job — stage, percent, error, from the DB.

    Batch percent is (completed + failed) / total from the Generation
    rows; generation percent is the last persisted progress_json entry.
    """
    kind, row = await _load_job(db, job_id, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if kind == "batch":
        videos_result = await db.execute(
            select(Generation).where(Generation.batch_id == row.id)
        )
        videos = videos_result.scalars().all()
        completed = sum(1 for v in videos if v.status == "success")
        failed = sum(1 for v in videos if v.status == "failed")
        return _batch_progress(row, completed, failed)
    return _generation_progress(row)


@router.delete("/{job_id}")
async def cancel_job(
    job_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Cancel a QUEUED job (marks it cancelled).

    Phase 1 cancels queued work only. An in-flight job ("processing")
    returns 409 — in-flight cancel is a later phase — matching the
    existing DELETE behaviour for in-flight videos
    (routes/generate.py: 409 "Cannot delete a video that is currently
    processing"). A job that is already terminal (done/failed/cancelled)
    also returns 409 with its status named. Cancelling a batch cancels
    the batch row; the worker checks the row before starting each item
    (utils.batch_queue.batch_is_cancelled) and stops, so not-yet-started
    videos never run. An item already rendering when the cancel lands
    finishes and its row is kept — the batch itself stays cancelled.
    """
    kind, row = await _load_job(db, job_id, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="Job not found")
    if row.status != "queued":
        if row.status == "processing":
            detail = (
                "Cannot cancel a job that is currently processing. "
                "In-flight cancel is not available yet — wait for it to "
                "finish or fail."
            )
        else:
            detail = f"Cannot cancel a job that is already {row.status}."
        raise HTTPException(status_code=409, detail=detail)

    row.status = "cancelled"
    if kind == "batch":
        if row.completed_at is None:
            row.completed_at = datetime.utcnow()
        if not row.error_message:
            row.error_message = "Cancelled by the user before it started."
    else:
        if not row.error_message:
            row.error_message = "Cancelled by the user before it started."
    # Gate 5: a user cancel is a durable job event (JobEvents).
    from utils.cost import record_job_event

    await record_job_event(
        session=db,
        job_id=row.id,
        stage=kind,
        status="cancelled",
        detail="Cancelled by the user before it started.",
    )
    await db.commit()
    return {
        "job_id": row.id,
        "kind": kind,
        "status": "cancelled",
        "message": "Job cancelled.",
    }
