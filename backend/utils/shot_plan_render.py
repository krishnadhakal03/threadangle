"""Shot-plan-aware render worker (Phase 2, Gate 6).

The render endpoint (``POST /api/creative/shot-plan/{id}/render``)
creates the durable ``BatchJob`` + ``Generation`` and mirrors the
approved plan — but it starts NO worker here. The existing batch
worker (``_generate_one`` in ``routes/batch_generation.py``) re-plans
from the topic (``parse_script(topic)`` → ``build_scene_plan``) and
would render a video from the topic, not from the approved scenes,
so it must NEVER be started on a shot-plan batch. This module is the
minimal worker that renders FROM the approved ``ShotScene`` rows,
using the EXISTING pieces only:

* stock search / clip fetch — ``fetch_scene_clips`` (``mode="stock"``)
  from ``utils/video_pipeline.py`` (it downloads a scene's stored
  ``clip_url`` and validates it; the :3098 guard stays as last resort);
* motion plates — the existing Pillow card builders
  (``_render_info_card`` / ``_render_cta_card``);
* TTS — the production chain (``routes.voice_gen.generate_voice``);
* assembly — the existing ``assemble_video`` (ffmpeg fast path,
  moviepy fallback);
* costs — ``record_costs()`` (ElevenLabs actuals from the delivered
  provider; Runway actuals 0 — see the hero rule below).

Order of checks (the Phase 1 slot-before-TTS rule, applied here):
plan status must be ``approved`` (or ``rendering`` — the endpoint
already moved it there) BEFORE the render slot is acquired; the
render slot is acquired BEFORE any TTS; the slot is released in a
``finally`` on every path.

Hero rule (Phase 2 limitation, explicit): an approved RUNWAY hero
scene CANNOT render in Phase 2 — the Runway clip path is the disabled
preview path (no stitching exists; its repair is a 2–3d Phase 3+
decision, out of scope). If a plan contains an approved hero scene
(``asset_source == "runway"``), the worker fails the render VISIBLY
(plan → ``failed``, Generation → ``failed``) with a reason naming
the hero scene — no silent downgrade to stock, no silent
substitution. The same visible failure applies to any scene that is
not ``matched`` / ``fallback-approved`` at render time (defense in
depth behind the endpoint's approval gate).

Failure recording: ``ShotPlan`` has no ``error_message`` column (no
schema change in Gate 6), so a failure's clear reason lives on
``Generation.error_message`` + ``BatchJob.error_message`` (via the
batch progress refresh) + a ``job_events`` row
(stage ``shot-plan-render``, status ``failed``).

Phase 3, Gate 1: migration 0005 ADDS ``ShotPlan.error_message``, so
``_fail`` now records the reason on the plan object too.

Mid-render cancel (Phase 3, Gate 1): ``batch_is_cancelled()`` is
checked before EACH heavy stage (TTS, per-scene asset prep,
assembly), not just once before the slot. On cancel the slot is
released (``finally``), GPU memory is freed, and the plan is marked
``failed`` with reason ``cancelled`` — no partial spend recorded.

``run_shot_plan_render`` NEVER raises — a background task that raises
is a lost render with no durable record. Every path returns a
``{"status": ...}`` dict and persists the outcome first.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select

from database import AsyncSessionLocal
from models import Generation, ShotPlan, ShotScene
from routes.voice_gen import VoiceGenRequest, generate_voice
from utils.batch_queue import (
    batch_is_cancelled,
    refresh_batch_progress,
)
from utils.cost import (
    elevenlabs_chars_for,
    elevenlabs_cost_usd,
    record_costs,
    record_job_event,
    runway_cost_usd,
)
from utils.gpu_scheduler import release_gpu_memory
from utils.render_guard import (
    acquire_render_slot,
    release_render_slot,
    run_with_render_timeout,
)
from utils.video_pipeline import (
    ScenePlan,
    _ffprobe_duration,
    _render_cta_card,
    _render_info_card,
    assemble_video,
    fetch_scene_clips,
    new_run_id,
    strip_script_labels,
)

# Scene asset states the worker will render from. Anything else is a
# visible failure (the endpoint's approve gate should have caught it).
RENDERABLE_ASSET_STATUSES = ("matched", "fallback-approved")


class _RenderCancelled(Exception):
    """Raised when a mid-render cancel check fires. The message is
    exactly "cancelled" — that is the failure reason recorded on the
    plan (Phase 3, Gate 1)."""


async def _check_not_cancelled(db, batch_id: str | None) -> None:
    """Raise _RenderCancelled when the batch was cancelled.

    Called before EACH heavy stage (TTS, per-scene asset prep,
    assembly) — a cancel that lands mid-render stops the render at
    the next stage boundary instead of running to completion.
    """
    if batch_id and await batch_is_cancelled(db, batch_id):
        raise _RenderCancelled("cancelled")


async def _fail(
    session_factory,
    plan_id: str,
    user_id: int,
    error: str,
) -> None:
    """Mark the plan + its Generation failed with a clear reason.

    Loads fresh rows (the caller may have just rolled back), so this
    is safe to call from any failure path. Never raises — a failure
    to record the failure is logged, not propagated.
    """
    error = str(error or "unknown render failure")[:500]
    try:
        async with session_factory() as db:
            plan = (
                await db.execute(
                    select(ShotPlan).where(
                        ShotPlan.id == plan_id, ShotPlan.user_id == user_id
                    )
                )
            ).scalar_one_or_none()
            if plan is None:
                print(f"[SHOTPLAN_RENDER] cannot mark failed: plan {plan_id} not found")
                return
            generation = None
            if plan.generation_id is not None:
                generation = (
                    await db.execute(
                        select(Generation).where(
                            Generation.id == plan.generation_id
                        )
                    )
                ).scalar_one_or_none()
            plan.status = "failed"
            # Phase 3, Gate 1 (migration 0005): the reason lives on the
            # plan object itself, so the UI can show it without joining
            # Generation / BatchJob / job_events.
            plan.error_message = error
            batch_id = None
            if generation is not None:
                generation.status = "failed"
                generation.error_message = error
                batch_id = generation.batch_id
            await record_job_event(
                db,
                job_id=batch_id or plan.id,
                stage="shot-plan-render",
                status="failed",
                detail=f"shot plan {plan.id} render failed: {error}",
            )
            await db.commit()
            if batch_id:
                await refresh_batch_progress(db, batch_id)
    except Exception as exc:  # noqa: BLE001 — recording must not raise
        print(f"[SHOTPLAN_RENDER] failed to record failure for {plan_id}: {exc}")


async def run_shot_plan_render(
    plan_id: str,
    user_id: int,
    *,
    session_factory=None,
) -> dict:
    """Render one approved Shot Plan into its Generation's video.

    ``session_factory`` is injectable for tests (the scratch DB); in
    production it defaults to ``AsyncSessionLocal``. Never raises.
    """
    factory = session_factory or AsyncSessionLocal
    try:
        return await _render(plan_id, user_id, factory)
    except Exception as exc:  # noqa: BLE001 — background task: never raise
        error = str(exc)[:500]
        print(f"[SHOTPLAN_RENDER] {plan_id} FAILED (unhandled): {error}")
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}


async def _render(plan_id: str, user_id: int, factory) -> dict:
    # ── Load the plan + scenes + render Generation (own session) ──
    async with factory() as db:
        plan = (
            await db.execute(
                select(ShotPlan).where(
                    ShotPlan.id == plan_id, ShotPlan.user_id == user_id
                )
            )
        ).scalar_one_or_none()
        if plan is None:
            # Nothing durable to mark — the endpoint always creates the
            # job first, so this means a stale / wrong invocation.
            print(
                f"[SHOTPLAN_RENDER] plan {plan_id} not found for user "
                f"{user_id} — nothing to render"
            )
            return {"status": "failed", "error": "shot plan not found"}
        scenes = (
            await db.execute(
                select(ShotScene)
                .where(ShotScene.shot_plan_id == plan.id)
                .order_by(ShotScene.idx)
            )
        ).scalars().all()
        generation = None
        if plan.generation_id is not None:
            generation = (
                await db.execute(
                    select(Generation).where(Generation.id == plan.generation_id)
                )
            ).scalar_one_or_none()
        # Keep the ids (not the ORM objects) — the session below is
        # re-opened per phase and objects expire on commit.
        generation_id = generation.id if generation is not None else None
        batch_id = generation.batch_id if generation is not None else None

    # ── Worker-level checks, ALL before the slot is acquired ──────
    # 1. The plan must have been approved. The endpoint moves an
    # approved plan to "rendering" before queueing this worker, so
    # both states mean "approved and queued"; anything else (draft /
    # failed / done) is a visible failure, never a render.
    if plan.status not in ("approved", "rendering"):
        error = (
            "Shot plan must be approved before it can render "
            f"(current status: {plan.status})"
        )
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}
    if generation is None:
        error = "Shot plan has no render job (Generation) to render into"
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}
    if not scenes:
        error = "Shot plan has no scenes to render"
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}

    # 2. Hero rule: a Runway hero scene cannot render in Phase 2.
    # Fail VISIBLY, naming the scene — never downgrade to stock.
    hero_scenes = [
        s for s in scenes if (s.asset_source or "") == "runway"
    ]
    if hero_scenes:
        hero_list = ", ".join(
            f"scene {s.idx} (asset_source=runway)" for s in hero_scenes
        )
        error = (
            "Shot plan contains approved Runway hero scene(s) that "
            "cannot render in Phase 2 (the Runway clip path is the "
            "disabled preview path — no clip stitching exists; repair "
            f"is a Phase 3+ decision): {hero_list}. Remove the hero "
            "scene or replace it with a stock / motion-plate asset."
        )
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}

    # 3. Defense in depth behind the endpoint's approve gate: every
    # scene must be matched or fallback-approved at render time.
    blocked = [
        s
        for s in scenes
        if s.asset_status not in RENDERABLE_ASSET_STATUSES
    ]
    if blocked:
        blocked_list = ", ".join(
            f"scene {s.idx} (asset_status={s.asset_status})" for s in blocked
        )
        error = (
            "Shot plan has scene(s) that are not renderable "
            f"(matched / fallback-approved): {blocked_list}. Approve "
            "the fallback or edit in a real asset first."
        )
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}

    # 4. A cancelled batch stops here — no slot, no TTS, no spend.
    async with factory() as db:
        if batch_id and await batch_is_cancelled(db, batch_id):
            error = "Render was cancelled before it started"
            await _fail(factory, plan_id, user_id, error)
            return {"status": "failed", "error": error}

    # ── Acquire the render slot BEFORE any TTS ─────────────────────
    try:
        token = await acquire_render_slot()
    except HTTPException as exc:
        error = f"Render slot unavailable: {exc.detail}"
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}

    try:
        async with factory() as db:
            plan = (
                await db.execute(
                    select(ShotPlan).where(
                        ShotPlan.id == plan_id, ShotPlan.user_id == user_id
                    )
                )
            ).scalar_one()
            generation = (
                await db.execute(
                    select(Generation).where(Generation.id == generation_id)
                )
            ).scalar_one()
            if plan.status == "approved":
                plan.status = "rendering"
            await db.commit()

        run_id = new_run_id()

        # ── Cancel check 1: before TTS ──────────────────────────
        # A cancel that lands after the slot was acquired stops here —
        # no TTS burned, no spend.
        async with factory() as db:
            await _check_not_cancelled(db, batch_id)

        # ── TTS (production chain) ────────────────────────────────
        script_text = strip_script_labels(
            " ".join(
                (s.narration_text or "").strip()
                for s in scenes
                if (s.narration_text or "").strip()
            )
        )
        if not script_text:
            raise RuntimeError("Shot plan has no narration text to speak")
        tts = generate_voice(VoiceGenRequest(text=script_text))
        audio_path = str(getattr(tts, "audio_file", "") or "")
        tts_provider = getattr(tts, "provider", None)
        if not audio_path or not Path(audio_path).exists():
            raise RuntimeError(
                "Voice generation produced no audio file "
                f"(provider={tts_provider})"
            )
        measured_s = _ffprobe_duration(audio_path)
        print(
            f"[SHOTPLAN_RENDER] {plan_id} TTS provider={tts_provider} "
            f"audio={audio_path} measured_s={measured_s:.2f}"
        )

        # ── Cancel check 2: before per-scene asset prep ─────────
        async with factory() as db:
            await _check_not_cancelled(db, batch_id)

        # ── Build ScenePlan rows + resolve clips ──────────────────
        scene_plans: list[ScenePlan] = []
        for s in scenes:
            scene_plans.append(
                ScenePlan(
                    idx=int(s.idx),
                    start=float(s.start_s),
                    end=float(s.end_s),
                    part=str(s.part or "body"),
                    source_text=str(s.narration_text or ""),
                    subtitle=str(s.on_screen_text or s.narration_text or ""),
                    visual_description=str(s.visual_description or ""),
                    keywords=json.loads(s.keywords or "[]"),
                    energy=str(s.energy or "curiosity"),
                    credits_cost=float(s.credits_cost or 0.0),
                    visual_score=int(s.visual_score or 5),
                )
            )
        for scene_plan, s in zip(scene_plans, scenes):
            source = (s.asset_source or "").strip()
            if source == "motion-plate":
                # The plate does not exist until render: build it now
                # from the scene's on-screen text (the fallback the
                # user approved). CTA gets the CTA card, the rest the
                # info card — the existing Pillow builders.
                builder = (
                    _render_cta_card if s.part == "cta" else _render_info_card
                )
                clip_path, _meta = await asyncio.to_thread(
                    builder, scene_plan, run_id
                )
                scene_plan.clip_path = str(clip_path)
            elif source == "stock":
                ref = (s.asset_ref or "").strip()
                if ref and not ref.startswith(("http://", "https://")):
                    # A local asset (e.g. a previously downloaded
                    # clip): use it directly, no download, no search.
                    if Path(ref).exists():
                        scene_plan.clip_path = ref
                    else:
                        # A local path that is gone is a visible
                        # failure, not a silent re-search.
                        raise RuntimeError(
                            f"Stock asset for scene {s.idx} is missing: "
                            f"{ref}"
                        )
                elif ref:
                    # Remote clip URL: fetch_scene_clips downloads +
                    # validates it below.
                    scene_plan.clip_url = ref
                # No ref: fetch_scene_clips searches stock below (and
                # its :3098 guard fails visibly if nothing matches).

        to_fetch = [sp for sp in scene_plans if sp.clip_path is None]
        if to_fetch:
            await run_with_render_timeout(
                fetch_scene_clips(to_fetch, run_id=run_id, mode="stock")
            )

        # ── Cancel check 3: before assembly ─────────────────────
        async with factory() as db:
            await _check_not_cancelled(db, batch_id)

        # ── Assemble (existing helper, ffmpeg fast path) ──────────
        render = await run_with_render_timeout(
            asyncio.to_thread(
                assemble_video,
                scene_plans,
                run_id=run_id,
                audio_path=audio_path,
            )
        )
        video_path = str(render.get("video_path", "") or "")
        if not video_path or not Path(video_path).exists():
            raise RuntimeError("Video assembly produced no file")
        video_dur = _ffprobe_duration(video_path)
        print(
            f"[SHOTPLAN_RENDER] {plan_id} assembled {video_path} "
            f"({video_dur:.2f}s)"
        )

        # ── Success: Generation + plan + costs ────────────────────
        async with factory() as db:
            plan = (
                await db.execute(
                    select(ShotPlan).where(
                        ShotPlan.id == plan_id, ShotPlan.user_id == user_id
                    )
                )
            ).scalar_one()
            generation = (
                await db.execute(
                    select(Generation).where(Generation.id == generation_id)
                )
            ).scalar_one()
            generation.status = "success"
            generation.video_file = video_path
            generation.video_thumbnail = render.get("thumbnail_path")
            generation.video_duration_seconds = (
                int(round(video_dur))
                if video_dur > 0
                else int(round(plan.planned_duration_s or 0))
            )
            if measured_s > 0:
                plan.measured_duration_s = round(measured_s, 3)
            plan.status = "done"
            # Costs (mirror _generate_one): ElevenLabs bills ONLY
            # when the delivered voice actually came from ElevenLabs;
            # Runway actuals are 0 — no hero scene can reach here.
            el_chars = elevenlabs_chars_for(
                text=script_text, actual_provider=tts_provider
            )
            el_cost = elevenlabs_cost_usd(el_chars)
            await record_costs(
                db,
                generation=generation,
                provider="elevenlabs",
                resource=f"elevenlabs tts ({len(script_text)} chars)",
                credits_planned=len(script_text),
                cost_usd_planned=elevenlabs_cost_usd(len(script_text)),
                credits_actual=el_chars,
                cost_usd_actual=el_cost,
            )
            runway_planned = round(
                sum(float(s.credits_cost or 0.0) for s in scenes), 2
            )
            await record_costs(
                db,
                generation=generation,
                provider="runway",
                resource=(
                    f"runway video generation ({len(scenes)} scenes, "
                    "shot-plan render)"
                ),
                credits_planned=runway_planned,
                cost_usd_planned=runway_cost_usd(runway_planned),
                credits_actual=0.0,
                cost_usd_actual=0.0,
            )
            await record_job_event(
                db,
                job_id=batch_id or plan.id,
                stage="shot-plan-render",
                status="render-done",
                detail=f"shot plan {plan.id} rendered → {video_path}",
            )
            await db.commit()
            if batch_id:
                await refresh_batch_progress(db, batch_id)
        return {
            "status": "done",
            "video_file": video_path,
            "video_duration_s": video_dur,
            "measured_duration_s": measured_s,
        }
    except _RenderCancelled:
        # Mid-render cancel: release GPU memory, mark the plan failed
        # with reason "cancelled", no partial spend recorded. The slot
        # is released by the finally below.
        release_gpu_memory()
        print(f"[SHOTPLAN_RENDER] {plan_id} CANCELLED mid-render")
        await _fail(factory, plan_id, user_id, "cancelled")
        return {"status": "failed", "error": "cancelled"}
    except Exception as exc:
        # Any failure after the slot was acquired: record it visibly,
        # then release the slot (finally). Roll back first — the
        # session may hold a failed transaction.
        error = str(exc)[:500]
        print(f"[SHOTPLAN_RENDER] {plan_id} FAILED: {error}")
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}
    finally:
        await release_render_slot(token)
