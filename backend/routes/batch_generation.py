"""
Batch video generation — queue multiple videos by topic list.

No credits are consumed during queuing.
Each video in the batch is generated via the existing pipeline when
the background task runs, exactly as if the user had submitted it manually.

Endpoints:
  POST /api/batch/generate       — queue a batch
  GET  /api/batch/{batch_id}     — poll status and results
  GET  /api/batch/               — list user's batches

Gate 4 (Phase 1, task 1.4): this is the ONE batch implementation. All
batch state lives in the DB-backed ``BatchJob`` table plus one
``Generation`` row per video (see utils/batch_queue.py for the shared
helpers). ``total`` is the number of rows in the batch, never the number
attempted so far, so a killed batch can never look complete; partial
results are kept, never discarded; a batch where every video failed
reports status ``failed``, not ``done``.
"""
from __future__ import annotations

import json
import asyncio
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Header
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from database import get_db, AsyncSessionLocal
from models import User, Generation, BatchJob
from auth import require_full_access_user

from utils.batch_queue import (
    batch_is_cancelled,
    create_batch_row,
    find_batch_by_idempotency_key,
    mark_batch_failed,
    mark_batch_processing,
    refresh_batch_progress,
)
from utils.video_pipeline import (
    parse_script,
    build_scene_plan,
    resolve_duration_seconds,
    fetch_scene_clips,
    assemble_video,
    make_scene_response,
    new_run_id,
)
from routes.voice_gen import generate_voice, VoiceGenRequest
from utils.cost import (
    elevenlabs_chars_for,
    elevenlabs_cost_usd,
    record_costs,
    runway_actual_credits,
    runway_cost_usd,
)
from utils.render_guard import (
    acquire_render_slot,
    assert_video_duration_allowed,
    release_render_slot,
    require_video_render_access,
    run_with_render_timeout,
)

router = APIRouter(prefix="/api/batch", tags=["Batch Generation"])


# ── Request / Response schemas ────────────────────────────────────────────────

class BatchRequest(BaseModel):
    topics: List[str]
    niche: str = "general"
    duration_seconds: int = 30
    scene_mode: str = "stock"          # stock | hybrid | ai
    runway_model: str = "gen4_turbo"   # default model for batch (budget-conscious)


class BatchStatusResponse(BaseModel):
    batch_id: str
    status: str
    total: int
    completed: int
    failed: int
    progress_pct: float
    estimated_minutes_remaining: Optional[float]
    videos: List[dict]


def _create_response(batch: BatchJob, duplicate: bool = False) -> dict:
    return {
        "batch_id": batch.id,
        "total_videos": batch.total_videos,
        "status": batch.status,
        "estimated_minutes": round((batch.total_videos or 0) * 2.5, 1),
        "poll_url": f"/api/batch/{batch.id}",
        "duplicate": duplicate,
    }


# ── Routes ────────────────────────────────────────────────────────────────────

@router.post("/generate")
async def create_batch(
    req: BatchRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_video_render_access),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """
    Queue a batch of videos. Returns immediately with batch_id.
    Poll GET /api/batch/{batch_id} for progress.

    No credits consumed at this point — generation happens per-video
    in background tasks.

    Idempotency (Gate 4): a repeat submit with the same Idempotency-Key
    header for the same user returns the original batch instead of
    creating a duplicate job. The check runs BEFORE the render slot is
    acquired, so a duplicate never burns (or blocks on) the slot.
    """
    if not req.topics:
        raise HTTPException(status_code=400, detail="topics list cannot be empty")
    if len(req.topics) > 30:
        raise HTTPException(status_code=400, detail="Maximum 30 topics per batch")
    assert_video_duration_allowed(req.duration_seconds)

    if idempotency_key:
        existing = await find_batch_by_idempotency_key(db, current_user.id, idempotency_key)
        if existing is not None:
            return _create_response(existing, duplicate=True)

    token = await acquire_render_slot()

    try:
        batch = await create_batch_row(
            db,
            user_id=current_user.id,
            total=len(req.topics),
            topics=req.topics,
            niche=req.niche,
            idempotency_key=idempotency_key,
        )
    except IntegrityError:
        # Lost a race with an identical submit: the unique index on
        # (user_id, idempotency_key) rejected the duplicate. Return the
        # original batch instead of failing the request.
        await db.rollback()
        existing = await find_batch_by_idempotency_key(db, current_user.id, idempotency_key)
        await release_render_slot(token)
        if existing is not None:
            return _create_response(existing, duplicate=True)
        raise

    background_tasks.add_task(
        _generate_batch_with_slot,
        token=token,
        batch_id=batch.id,
        topics=req.topics,
        niche=req.niche,
        duration_seconds=req.duration_seconds,
        scene_mode=req.scene_mode,
        runway_model=req.runway_model,
        user_id=current_user.id,
    )

    return _create_response(batch)


async def _generate_batch_with_slot(
    token: object,
    batch_id: str,
    topics: list[str],
    niche: str,
    duration_seconds: int,
    scene_mode: str,
    runway_model: str,
    user_id: int,
):
    try:
        for idx, topic in enumerate(topics):
            # A batch cancelled (DELETE /api/jobs/{id}) while queued stops
            # here — the remaining topics are never attempted.
            async with AsyncSessionLocal() as db:
                if await batch_is_cancelled(db, batch_id):
                    break
            try:
                await run_with_render_timeout(
                    _generate_one(
                        batch_id=batch_id,
                        topic=topic,
                        niche=niche,
                        duration_seconds=duration_seconds,
                        scene_mode=scene_mode,
                        runway_model=runway_model,
                        user_id=user_id,
                        position=idx,
                    )
                )
            except TimeoutError as exc:
                # One video wedged the render slot: fail the whole batch
                # honestly (remaining topics are never attempted) and stop.
                # Videos already rendered stay in the DB as partial results.
                async with AsyncSessionLocal() as db:
                    await mark_batch_failed(
                        db, batch_id, f"Video render exceeded timeout: {exc}"
                    )
                break
    finally:
        await release_render_slot(token)


@router.get("/")
async def list_batches(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """List all batch jobs for the current user."""
    result = await db.execute(
        select(BatchJob)
        .where(BatchJob.user_id == current_user.id)
        .order_by(BatchJob.created_at.desc())
        .limit(20)
    )
    batches = result.scalars().all()
    return [
        {
            "batch_id": b.id,
            "status": b.status,
            "total": b.total_videos,
            "completed": b.completed_videos,
            "failed": b.failed_videos,
            "niche": b.niche,
            "created_at": b.created_at.isoformat() if b.created_at else None,
        }
        for b in batches
    ]


@router.get("/{batch_id}")
async def get_batch_status(
    batch_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Poll batch progress. Returns per-video status and download URLs.

    ``total`` is the number of rows in the batch (BatchJob.total_videos),
    counted from the DB — never the number of videos attempted so far.
    completed/failed are counted from the Generation rows, the source of
    truth; the stored counters are only a cache.
    """
    result = await db.execute(
        select(BatchJob)
        .where(BatchJob.id == batch_id, BatchJob.user_id == current_user.id)
    )
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Batch not found")

    videos_result = await db.execute(
        select(Generation)
        .where(
            Generation.batch_id == batch_id,
            Generation.user_id == current_user.id,
        )
        .order_by(Generation.created_at)
    )
    videos = videos_result.scalars().all()

    total = batch.total_videos or 1
    completed = sum(1 for v in videos if v.status == "success")
    failed = sum(1 for v in videos if v.status == "failed")
    progress_pct = round((completed + failed) / total * 100, 1)
    remaining = total - completed - failed
    est_remaining = round(remaining * 2.5, 1) if remaining > 0 else 0.0

    return {
        "batch_id": batch.id,
        "status": batch.status,
        "total": total,
        "completed": completed,
        "failed": failed,
        "progress_pct": progress_pct,
        "estimated_minutes_remaining": est_remaining,
        "error": batch.error_message if batch.status == "failed" else None,
        "videos": [
            {
                "id": v.id,
                "topic": v.topic,
                "status": v.status,
                "download_url": f"/api/generate/video/download/{v.video_file}" if v.video_file else None,
                "thumbnail_url": f"/api/generate/video/download/{v.video_thumbnail}" if v.video_thumbnail else None,
                "seo_title": v.seo_title,
                "runway_credits_used": v.runway_credits_used,
                "error": v.error_message if v.status == "failed" else None,
            }
            for v in videos
        ],
    }


# ── Background worker ─────────────────────────────────────────────────────────

async def _generate_one(
    batch_id: str,
    topic: str,
    niche: str,
    duration_seconds: int,
    scene_mode: str,
    runway_model: str,
    user_id: int,
    position: int,
):
    """Background task: generate a single video and save the Generation record.

    Every outcome is persisted: a success writes a "success" Generation
    row, a failure writes a "failed" Generation row with the error. The
    batch counters + terminal status are recomputed from those rows by
    refresh_batch_progress, so partial results are never lost and the
    batch can never claim completion for videos that were never attempted.
    """
    async with AsyncSessionLocal() as db:
        try:
            print(f"[BATCH] {batch_id} [{position}] Starting: {topic}")

            # ── Update batch status to processing on first item ────────────
            if position == 0:
                await mark_batch_processing(db, batch_id)

            # ── Build script from topic ────────────────────────────────────
            script_text = topic   # Topic IS the hook text for batch mode
            parts = parse_script(script_text)
            duration = resolve_duration_seconds(parts, duration_seconds)
            assert_video_duration_allowed(duration)
            scenes = build_scene_plan(parts, duration)
            run_id = new_run_id()

            # ── Generate voiceover (ElevenLabs or pyttsx3 fallback) ────────
            # Gate 5: capture the ACTUAL TTS provider — generate_voice
            # tries ElevenLabs first and falls back to free voices, so
            # the delivered voice (not the attempt) decides the bill.
            audio_path = None
            tts_provider_actual = None
            try:
                tts = generate_voice(VoiceGenRequest(text=script_text))
                audio_path = tts.audio_file
                tts_provider_actual = getattr(tts, "provider", None)
            except Exception as tts_exc:
                print(f"[BATCH] TTS failed for '{topic}': {tts_exc}")

            # ── Fetch scene clips (stock-only by default, no credits risk) ─
            scenes = await run_with_render_timeout(
                fetch_scene_clips(
                    scenes,
                    run_id=run_id,
                    mode=scene_mode,
                    runway_model=runway_model,
                )
            )

            # ── Assemble video ─────────────────────────────────────────────
            render = await run_with_render_timeout(
                asyncio.to_thread(assemble_video, scenes, run_id=run_id, audio_path=audio_path)
            )

            # Gate 5 — cost integrity (all spend through record_costs()):
            # Runway actual is the credits of the scenes whose clip
            # really came from Runway, not the planned estimate; a scene
            # that fell back to stock cost 0. ElevenLabs bills ONLY when
            # the delivered voice actually came from ElevenLabs. The old
            # code billed the planned Runway figure AND len(script_text)
            # ElevenLabs chars for every video — including free-TTS ones
            # (this request tries ElevenLabs first, so the planned
            # ElevenLabs figure is the script length).
            runway_credits_planned = round(
                sum(float(getattr(s, "credits_cost", 0.0) or 0.0) for s in scenes), 2
            )
            runway_credits = runway_actual_credits(scenes)
            el_chars_planned = len(script_text)
            el_chars = elevenlabs_chars_for(
                text=script_text, actual_provider=tts_provider_actual
            )
            runway_cost = runway_cost_usd(runway_credits)
            el_cost = elevenlabs_cost_usd(el_chars)

            gen = Generation(
                user_id=user_id,
                input_type="video",
                input_content=topic[:5000],
                status="success",
                video_run_id=run_id,
                video_file=render.get("video_path", ""),
                video_duration_seconds=duration,
                video_thumbnail=render.get("thumbnail_path"),
                video_scenes_json=json.dumps(make_scene_response(scenes)),
                batch_id=batch_id,
                topic=topic[:255],
                runway_credits_used=runway_credits,
                elevenlabs_credits_used=el_chars,
                total_cost_usd=round(runway_cost + el_cost, 4),
            )
            db.add(gen)
            # Flush for the id, record both providers in the ledger
            # (planned + actual), then commit once. The Generation cost
            # fields above are the actuals; record_costs() re-syncs
            # them from the ledger as its rollup.
            await db.flush()
            await record_costs(
                db,
                generation=gen,
                provider="runway",
                resource=f"runway video generation ({len(scenes)} scenes, {runway_model or 'gen4.5'})",
                credits_planned=runway_credits_planned,
                cost_usd_planned=runway_cost_usd(runway_credits_planned),
                credits_actual=runway_credits,
                cost_usd_actual=runway_cost,
            )
            await record_costs(
                db,
                generation=gen,
                provider="elevenlabs",
                resource=f"elevenlabs tts ({el_chars_planned} chars)",
                credits_planned=el_chars_planned,
                cost_usd_planned=elevenlabs_cost_usd(el_chars_planned),
                credits_actual=el_chars,
                cost_usd_actual=el_cost,
            )
            await db.commit()
            await refresh_batch_progress(db, batch_id)
            print(f"[BATCH] {batch_id} [{position}] Done: {topic}")

        except Exception as exc:
            print(f"[BATCH] {batch_id} [{position}] FAILED: {topic} — {exc}")
            try:
                fail_gen = Generation(
                    user_id=user_id,
                    input_type="video",
                    input_content=topic[:5000],
                    status="failed",
                    error_message=str(exc)[:500],
                    batch_id=batch_id,
                    topic=topic[:255],
                )
                db.add(fail_gen)
                await db.commit()
                await refresh_batch_progress(db, batch_id)
            except Exception:
                pass
