"""Batch queue — DB-backed helpers (Phase 1, Gate 4).

Gate 4 unified the three batch systems on the DB-backed ``BatchJob`` table
(see routes/batch_generation.py). The helpers in this module are the
single shared implementation every batch route now uses:

* ``create_batch_row`` — insert one ``BatchJob`` row (the batch's durable
  record: intended total, topics, owner, idempotency key).
* ``find_batch_by_idempotency_key`` — double-submit lookup.
* ``refresh_batch_progress`` — recompute completed/failed from the
  ``Generation`` rows (the source of truth, never the counters) and set
  the terminal status. ``total`` is ALWAYS the number of rows in the
  batch (``BatchJob.total_videos``), never the number attempted so far —
  that is what keeps a killed batch from looking complete.
* ``mark_batch_processing`` / ``mark_batch_failed`` — status transitions.
* ``batch_is_cancelled`` — workers check this before each item so a
  cancelled batch stops instead of rendering the rest.

Terminal-status rule (applied only by ``refresh_batch_progress``, once
every item has been attempted, i.e. completed + failed >= total):
``done`` when at least one video succeeded, ``failed`` when every video
failed (with an honest error summary). A batch killed mid-flight never
reaches this rule — it stays ``processing``/``queued`` until startup
recovery (main.startup) marks it ``failed``.

The pre-Gate-4 in-memory implementation (``BATCH_JOBS``, ``create_job``,
``run_job``) was deleted in the separate Gate 4 deletion commit: it
discarded partial results on the first failure, recorded no user, and
vanished on restart. No route called it any more.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime

from sqlalchemy import select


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
    previous_status = batch.status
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
    # Gate 5: a genuine terminal transition is a durable job event
    # (JobEvents), so the batch's end state is in the event log as well
    # as on the row. A refresh that changes nothing records nothing.
    if batch.status != previous_status and batch.status in {"done", "failed"}:
        from utils.cost import record_job_event

        await record_job_event(
            session,
            job_id=batch.id,
            stage="batch",
            status=batch.status,
            detail=(
                f"{completed}/{total} videos succeeded, {failed} failed."
                + (f" {batch.error_message}" if batch.error_message else "")
            ),
        )
    await session.commit()
    return batch
