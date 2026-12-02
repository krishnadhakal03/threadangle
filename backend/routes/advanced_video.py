import asyncio
import json
from fastapi import APIRouter, Depends, HTTPException, Body, BackgroundTasks, Header
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import List, Dict
from pathlib import Path
import os

from sqlalchemy import select, and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db, AsyncSessionLocal
from models import BatchJob, Generation, User
from utils.seo import generate_seo
from utils.thumbnail import generate_thumbnail
from utils.captions import build_word_timestamps, build_srt_from_words
from utils.pattern_interrupts import build_interrupt_schedule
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
    fetch_scene_clips,
    assemble_video,
    make_scene_response,
    resolve_duration_seconds,
)
from utils.optimization import ingest_metrics_csv, summarize_metrics
from utils.render_guard import (
    acquire_render_slot,
    assert_video_duration_allowed,
    release_render_slot,
    require_video_render_access,
    run_with_render_timeout,
)
from auth import require_full_access_user

router = APIRouter(prefix="/api/generate", tags=["ViralVideo"])


class SeoRequest(BaseModel):
    topic: str
    niche: str = "general"
    keywords: List[str] = []


class ThumbnailRequest(BaseModel):
    topic: str
    niche: str = "general"
    model: str | None = None


class CaptionsRequest(BaseModel):
    text: str
    duration_seconds: float
    style: str = "tiktok"


class InterruptRequest(BaseModel):
    duration_seconds: float
    min_gap: float = 3.0
    max_gap: float = 5.0


class BatchRequest(BaseModel):
    items: List[Dict[str, object]]


@router.post("/seo")
async def generate_seo_content(req: SeoRequest, _=Depends(require_full_access_user)):
    try:
        return generate_seo(req.topic, req.niche, req.keywords)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/thumbnail")
async def generate_thumbnail_image(req: ThumbnailRequest, _=Depends(require_full_access_user)):
    # Free Pillow composer is the default; pass model="gpt-image-1" for paid AI.
    model = req.model or os.getenv("THUMBNAIL_MODEL", "free")
    try:
        return generate_thumbnail(req.topic, req.niche, model=model)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/thumbnail/download/{filename}")
async def download_thumbnail(
    filename: str,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    # Ownership check, mirroring the video download endpoint in
    # routes/generate.py: a thumbnail that belongs to a generation may only
    # be served to that generation's owner. Generation thumbnails are stored
    # as run-relative paths (e.g. "<run>/<slug>.jpg"), so match the requested
    # file against the bare name or a path ending in it.
    # Escape LIKE wildcards in the filename so it matches literally.
    _like_filename = filename.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = await db.execute(
        select(Generation).where(
            and_(
                Generation.input_type == "video",
                Generation.status.in_(["success", "completed"]),
                or_(
                    Generation.video_thumbnail == filename,
                    Generation.video_thumbnail.like(f"%/{_like_filename}", escape="\\"),
                ),
            )
        )
    )
    owners = {g.user_id for g in rows.scalars().all()}
    if owners and current_user.id not in owners:
        raise HTTPException(status_code=403, detail="Thumbnail not found.")
    # No generation references this file: it is a standalone thumbnail from
    # POST /thumbnail (Pillow composer), which has no owning generation row.
    # It is served only to an authenticated full-access user; its content is
    # derived from topic/niche alone and carries no other user's data.
    thumb_dir = (Path(__file__).resolve().parents[1] / "generated_videos" / "thumbnails").resolve()
    try:
        file_path = (thumb_dir / filename).resolve()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    if thumb_dir not in file_path.parents:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="Thumbnail not found.")
    return FileResponse(path=str(file_path), media_type="image/png", filename=filename)


@router.post("/captions")
async def generate_captions(req: CaptionsRequest, _=Depends(require_video_render_access)):
    assert_video_duration_allowed(req.duration_seconds)
    words = build_word_timestamps(req.text, req.duration_seconds)
    srt = build_srt_from_words(words)
    return {
        "style": req.style,
        "words": words,
        "srt": srt,
    }


@router.post("/pattern-interrupts")
async def generate_interrupts(req: InterruptRequest, _=Depends(require_video_render_access)):
    assert_video_duration_allowed(req.duration_seconds)
    return {
        "interrupts": build_interrupt_schedule(req.duration_seconds, req.min_gap, req.max_gap)
    }


@router.post("/batch")
async def create_batch_job(
    req: BatchRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_video_render_access),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """Queue an advanced batch (one video per item: script/hook/body/cta).

    Gate 4: this endpoint used to keep jobs in the in-memory BATCH_JOBS
    dict (no user, no durability, partial results discarded on the first
    failure). It now writes a durable ``BatchJob`` row plus one
    ``Generation`` row per item — the same unified implementation as
    POST /api/batch/generate and POST /api/generate/video/batch. A repeat
    submit with the same Idempotency-Key returns the original batch.
    The per-item render is unchanged (stock clips, no TTS — as before).
    """
    if not req.items:
        raise HTTPException(status_code=400, detail="Batch items cannot be empty.")
    for item in req.items:
        assert_video_duration_allowed(item.get("duration_seconds"))

    if idempotency_key:
        existing = await find_batch_by_idempotency_key(db, current_user.id, idempotency_key)
        if existing is not None:
            return {"job_id": existing.id, "status": existing.status, "duplicate": True}

    token = await acquire_render_slot()
    try:
        batch = await create_batch_row(
            db,
            user_id=current_user.id,
            total=len(req.items),
            topics=[
                str(item.get("script") or item.get("hook") or "")[:255]
                for item in req.items
            ],
            idempotency_key=idempotency_key,
        )
    except IntegrityError:
        # Lost a race with an identical submit; return the original batch.
        await db.rollback()
        existing = await find_batch_by_idempotency_key(db, current_user.id, idempotency_key)
        await release_render_slot(token)
        if existing is not None:
            return {"job_id": existing.id, "status": existing.status, "duplicate": True}
        raise
    background_tasks.add_task(
        _run_job_with_slot, batch.id, req.items, token, current_user.id
    )
    return {"job_id": batch.id, "status": "queued", "duplicate": False}


async def _run_advanced_batch_items(job_id: str, items: list, user_id: int):
    """Render each item, persisting one Generation row per item.

    A failed item writes a "failed" row with its error and the batch
    continues with the next item — partial results are kept, never
    discarded (the old in-memory run_job dropped them all on the first
    failure). Counters + terminal status are recomputed from the rows
    after every item.
    """
    first = True
    for idx, item in enumerate(items):
        # A batch cancelled (DELETE /api/jobs/{id}) while queued stops
        # here — the remaining items are never attempted.
        async with AsyncSessionLocal() as session:
            if await batch_is_cancelled(session, job_id):
                break
        if first:
            async with AsyncSessionLocal() as session:
                await mark_batch_processing(session, job_id)
            first = False

        script = (item.get("script") or "").strip()
        topic = (script or f"item {idx + 1}")[:255]
        async with AsyncSessionLocal() as session:
            gen = Generation(
                user_id=user_id,
                input_type="video",
                input_content=script[:5000],
                status="processing",
                batch_id=job_id,
                topic=topic,
            )
            session.add(gen)
            await session.commit()
            gen_id = gen.id

        try:
            parts = parse_script(
                script,
                hook=item.get("hook"),
                body=item.get("body"),
                cta=item.get("cta"),
            )
            duration_seconds = resolve_duration_seconds(
                parts, int(item.get("duration_seconds") or 12)
            )
            assert_video_duration_allowed(duration_seconds)
            scenes = build_scene_plan(parts, duration_seconds=duration_seconds)
            scenes = await run_with_render_timeout(
                fetch_scene_clips(scenes, run_id=job_id)
            )
            render = await run_with_render_timeout(
                asyncio.to_thread(
                    assemble_video, scenes, run_id=f"{job_id}_{idx + 1}"
                )
            )
            async with AsyncSessionLocal() as session:
                row = await session.execute(
                    select(Generation).where(Generation.id == gen_id)
                )
                gen_row = row.scalar_one_or_none()
                if gen_row is not None:
                    gen_row.status = "success"
                    gen_row.video_run_id = f"{job_id}_{idx + 1}"
                    gen_row.video_file = render.get("video_path", "")
                    gen_row.video_duration_seconds = duration_seconds
                    gen_row.video_thumbnail = render.get("thumbnail_path")
                    gen_row.video_scenes_json = json.dumps(make_scene_response(scenes))
                    await session.commit()
        except Exception as exc:
            async with AsyncSessionLocal() as session:
                row = await session.execute(
                    select(Generation).where(Generation.id == gen_id)
                )
                gen_row = row.scalar_one_or_none()
                if gen_row is not None:
                    gen_row.status = "failed"
                    gen_row.error_message = str(exc)[:500]
                    await session.commit()

        async with AsyncSessionLocal() as session:
            await refresh_batch_progress(session, job_id)


async def _run_job_with_slot(job_id: str, items: list, token: object, user_id: int):
    try:
        try:
            await run_with_render_timeout(
                _run_advanced_batch_items(job_id, items, user_id)
            )
        except TimeoutError as exc:
            async with AsyncSessionLocal() as session:
                from sqlalchemy import update as sa_update

                # The global render timeout fired: any item still marked
                # processing was cut off mid-render — fail it honestly,
                # then fail the batch. Videos already rendered stay.
                await session.execute(
                    sa_update(Generation)
                    .where(
                        Generation.batch_id == job_id,
                        Generation.status == "processing",
                    )
                    .values(
                        status="failed",
                        error_message=f"Video render exceeded timeout: {exc}"[:500],
                    )
                )
                await session.commit()
                await mark_batch_failed(
                    session, job_id, f"Video render exceeded timeout: {exc}"
                )
                await refresh_batch_progress(session, job_id)
    finally:
        await release_render_slot(token)


@router.get("/batch/{job_id}")
async def get_batch_job(
    job_id: str,
    current_user: User = Depends(require_full_access_user),
    db: AsyncSession = Depends(get_db),
):
    """Poll an advanced batch job — state comes from the DB, never from
    the old in-memory BATCH_JOBS dict (Gate 4). ``total`` is the number
    of rows in the batch; completed/failed are counted from the
    Generation rows."""
    result = await db.execute(
        select(BatchJob).where(
            BatchJob.id == job_id, BatchJob.user_id == current_user.id
        )
    )
    batch = result.scalar_one_or_none()
    if not batch:
        raise HTTPException(status_code=404, detail="Job not found.")

    videos_result = await db.execute(
        select(Generation)
        .where(
            Generation.batch_id == job_id,
            Generation.user_id == current_user.id,
        )
        .order_by(Generation.created_at)
    )
    videos = videos_result.scalars().all()

    total = batch.total_videos or 0
    completed = sum(1 for v in videos if v.status == "success")
    failed = sum(1 for v in videos if v.status == "failed")
    return {
        "job_id": batch.id,
        "batch_id": batch.id,
        "status": batch.status,
        "total": total,
        "completed": completed,
        "failed": failed,
        "progress_pct": round((completed + failed) / total * 100, 1) if total else 0.0,
        "error": batch.error_message if batch.status == "failed" else None,
        "videos": [
            {
                "id": v.id,
                "topic": v.topic,
                "status": v.status,
                "video_path": v.video_file,
                "error": v.error_message if v.status == "failed" else None,
            }
            for v in videos
        ],
    }


@router.post("/metrics/upload")
async def upload_metrics(csv_text: str = Body(..., embed=True), _=Depends(require_full_access_user)):
    try:
        return ingest_metrics_csv(csv_text)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/metrics/summary")
async def get_metrics_summary(_=Depends(require_full_access_user)):
    return summarize_metrics()
