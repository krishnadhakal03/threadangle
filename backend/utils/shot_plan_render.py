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
* local-image plates (Phase 3, Gate 5) — a scene routed to
  ``local-image`` carries the SDXL PNG in ``asset_ref``; the
  worker upscales it 1024×1024 → 1080×1920 and builds the clip
  with the existing ``_image_to_mp4`` Pillow/ffmpeg plate path,
  not a new renderer. The upscale is ffmpeg lanczos by default
  (Phase 3, Gate 6 — Real-ESRGAN is CONDITIONAL and DORMANT: it
  runs only when ``REALESRGAN_ENABLED=1`` AND the registry record
  is ``adopted: true``; the bar is laptop-only and PENDING, so
  lanczos is the live path — see ``utils/local_upscale.py``).
  A missing image file is a visible failure, never a silent
  re-search.
* TTS — the production chain (``routes.voice_gen.generate_voice``);
* assembly — the existing ``assemble_video`` (ffmpeg fast path,
  moviepy fallback);
* costs — ``record_costs()`` (ElevenLabs actuals from the delivered
  provider; Runway actuals from the hero generation, Gate 2).

Order of checks (the Phase 1 slot-before-TTS rule, applied here):
plan status must be ``approved`` (or ``rendering`` — the endpoint
already moved it there) BEFORE the render slot is acquired; the
render slot is acquired BEFORE any TTS; the slot is released in a
``finally`` on every path.

Hero rule (Phase 3, Gate 2 — the Runway hero repair): an approved
RUNWAY hero scene now RENDERS by generation. For each scene with
``asset_source == "runway"`` AND ``approved`` (the per-scene flag
the plan approve endpoint sets), the worker calls the Runway client
before any TTS — text-to-video from the scene's visual description
(``fetch_runwayml_clip``, the existing wrapper), or image-to-video
from the scene's plate when ``asset_ref`` names an existing local
image — polls + downloads to
``backend/generated_videos/<run_id>/hero_<idx>.mp4`` (gitignored),
records the clip in ``job_events``, sets ``ScenePlan.clip_path`` to
the downloaded file with ``use_runway=False``, and assembles it as
a normal scene. If generation fails (quota, timeout, API error, no
API key): the render fails VISIBLY naming the hero scene — no
silent downgrade to stock, no silent substitution. An UNAPPROVED
hero scene still fails visibly, as in Phase 2. The same visible
failure applies to any scene that is not ``matched`` /
``fallback-approved`` at render time (defense in depth behind the
endpoint's approval gate).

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
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from fastapi import HTTPException
from sqlalchemy import select

from database import AsyncSessionLocal
from models import Generation, ShotPlan, ShotScene
from routes.voice_gen import VoiceGenRequest, generate_voice
from utils.ai_video import fetch_runwayml_clip
from utils.asset_router import (
    _try_stock_search,
    record_hero_clip_event,
    record_local_image_event,
    record_local_video_event,
)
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
from utils import remotion_render
from utils.render_stages import (
    db_path_from_session_url,
    format_stage_breakdown,
    record_stage_timing,
    stage_breakdown,
    resolve_db_path,
    tts_stage_name,
)
from utils.quality_evaluator import (
    DISCLAIMER as QA_DISCLAIMER,
    check_missing_assets,
    evaluate_video,
    report_to_json,
)
from utils.runwayml_client import RunwayMLClient
from utils.voice_presets import resolve_voice_preset
from utils.video_encoder import normalize_output_duration, validate_output
from utils.local_image import parse_sdxl_seed
from utils.local_upscale import upscale_plate
from utils.local_video import parse_wan_seed
from utils.video_pipeline import (
    RAW_DIR,
    ScenePlan,
    _download_file,
    _stock_http_client,
    _ffprobe_duration,
    _image_to_mp4,
    _render_cta_card,
    _render_info_card,
    _sample_video_luma,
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


# ── Runway hero generation (Phase 3, Gate 2) ─────────────────────────────

def _hero_model_name(scene) -> str:
    """Runway model for a hero scene: ``runway:<model>`` in asset_ref,
    else the configured default (gen4.5)."""
    ref = (getattr(scene, "asset_ref", None) or "").strip()
    if ref.startswith("runway:"):
        model = ref.split(":", 1)[1].strip()
        if model:
            return model
    return os.getenv("RUNWAYML_MODEL", "gen4.5")


def _hero_duration_bucket(duration_s: float) -> int:
    """Runway bills 5s or 10s clips; assembly trims (or loops) the
    clip to the scene length, so a bucketed clip always covers the
    scene."""
    return 5 if float(duration_s or 0.0) <= 6.0 else 10


def _hero_plate_image(scene):
    """The scene's plate for image-to-video, when one exists: a local
    image file named by asset_ref. Anything else — a ``runway:<model>``
    ref, a URL — means text-to-video. Returns a Path or None."""
    ref = (getattr(scene, "asset_ref", None) or "").strip()
    if not ref or ref.startswith(("http://", "https://", "runway:")):
        return None
    path = Path(ref)
    if path.is_file() and path.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp"):
        return path
    return None


def _build_local_image_clip(scene_plan, image_path: Path, run_id: str) -> str:
    """Build a scene clip from a generated SDXL plate (sync — the
    caller runs it in a thread): upscale to 1080×1920, then the
    existing ``_image_to_mp4`` Pillow/ffmpeg plate path. The upscale
    step is ``utils.local_upscale.upscale_plate`` — ffmpeg lanczos
    by default; Real-ESRGAN only when the tier is adopted (Gate 6,
    dormant until the laptop bar passes). Returns the clip path.
    Raises ``RuntimeError`` (visible failure) when the plate cannot
    be turned into a clip."""
    duration = max(1.2, float(scene_plan.end - scene_plan.start))
    backend_dir = Path(__file__).resolve().parents[1]
    out_dir = backend_dir / "generated_videos" / run_id
    upscaled = out_dir / f"sdxl_{int(scene_plan.idx)}_upscaled.png"
    clip_path = out_dir / f"sdxl_{int(scene_plan.idx)}.mp4"
    _, method = upscale_plate(image_path, upscaled)
    print(
        f"[SHOTPLAN_RENDER] local-image scene {scene_plan.idx} "
        f"upscale={method} ({image_path} -> {upscaled})"
    )
    _image_to_mp4(upscaled, clip_path, duration)
    if not clip_path.is_file():
        raise RuntimeError(
            f"local-image plate for scene {scene_plan.idx} produced "
            f"no clip from {image_path}"
        )
    return str(clip_path)


def _build_local_video_clip(scene_plan, clip_path: Path, run_id: str) -> str:
    """Build a scene clip from a generated Wan clip (sync — the
    caller runs it in a thread): upscale the 480p clip to
    1080×1920, then return the upscaled clip path. The upscale is
    ``utils.local_video.upscale_clip_lanczos`` — ffmpeg lanczos,
    the video analogue of the Gate 6 plate seam (per-frame
    Real-ESRGAN would itself trip the kill condition — see the
    §Wan-decision note). The clip is already an MP4, so no plate
    renderer runs. Returns the clip path. Raises ``RuntimeError``
    (visible failure) when the clip cannot be turned into a
    1080×1920 clip."""
    from utils.local_video import upscale_clip_lanczos

    backend_dir = Path(__file__).resolve().parents[1]
    out_dir = backend_dir / "generated_videos" / run_id
    upscaled = out_dir / f"wan_{int(scene_plan.idx)}_upscaled.mp4"
    upscale_clip_lanczos(clip_path, upscaled)
    print(
        f"[SHOTPLAN_RENDER] local-video scene {scene_plan.idx} "
        f"upscale=lanczos ({clip_path} -> {upscaled})"
    )
    if not upscaled.is_file():
        raise RuntimeError(
            f"local-video clip for scene {scene_plan.idx} produced "
            f"no clip from {clip_path}"
        )
    return str(upscaled)


def _build_user_upload_clip(scene_plan, clip_path: Path, run_id: str) -> str:
    """Build a scene clip from the user's approved upload (sync — the
    caller runs it in a thread): crop-to-fill 1080x1920 and cap at the
    scene length. Raises ``RuntimeError`` (visible failure) when the
    clip cannot be turned into a scene clip — never a stock fallback."""
    import subprocess

    backend_dir = Path(__file__).resolve().parents[1]
    out_dir = backend_dir / "generated_videos" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"upload_{int(scene_plan.idx)}.mp4"
    duration = max(1.2, float(scene_plan.end - scene_plan.start))
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(clip_path), "-t", f"{duration:.3f}",
            "-vf",
            "scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920",
            "-an", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out),
        ],
        capture_output=True, text=True, timeout=300,
    )
    if proc.returncode != 0 or not out.is_file():
        raise RuntimeError(
            f"user-upload clip for scene {scene_plan.idx} could not be "
            f"prepared from {clip_path}"
        )
    print(
        f"[SHOTPLAN_RENDER] user-upload scene {scene_plan.idx} "
        f"({clip_path} -> {out})"
    )
    return str(out)


def _generate_hero_clip(scene, run_id: str) -> tuple[str, float, str]:
    """Generate one approved hero scene's clip via Runway (sync — the
    caller runs it in a thread).

    Text-to-video from the scene's visual description (via
    ``fetch_runwayml_clip``, the existing wrapper — it polls and
    moves the clip to the target path); image-to-video from the
    scene's plate when one exists (``RunwayMLClient.image_to_video``
    + a download of the returned URL). Returns ``(clip_path,
    credits_actual, model)``; credits come from
    ``RunwayMLClient._calculate_credits`` on the generated duration.
    Raises on ANY failure (quota, timeout, API error, no API key,
    unreadable clip) — the caller turns it into a visible render
    failure naming the scene. No silent downgrade, ever.
    """
    backend_dir = Path(__file__).resolve().parents[1]
    out_dir = backend_dir / "generated_videos" / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"hero_{int(scene.idx)}.mp4"
    duration_s = max(1.2, float(scene.end_s) - float(scene.start_s))
    bucket = _hero_duration_bucket(duration_s)
    model = _hero_model_name(scene)
    prompt = (
        (getattr(scene, "visual_description", None) or "").strip()
        or (getattr(scene, "narration_text", None) or "").strip()
        or "cinematic video"
    )
    plate = _hero_plate_image(scene)
    if plate is not None:
        from PIL import Image

        client = RunwayMLClient(model=model)
        result = asyncio.run(
            client.image_to_video(
                Image.open(plate), prompt, duration=bucket, model=model
            )
        )
        video_url = (result or {}).get("video_url")
        if not video_url:
            raise RuntimeError(
                f"Runway image-to-video for scene {scene.idx} returned "
                f"no video URL: {result}"
            )
        resp = requests.get(video_url, timeout=120)
        if resp.status_code != 200:
            raise RuntimeError(
                "Runway hero clip download failed for scene "
                f"{scene.idx}: HTTP {resp.status_code}"
            )
        out_path.write_bytes(resp.content)
        credits = float(
            (result or {}).get("credits_used")
            or client._calculate_credits(
                duration=bucket, model=model, method="image_to_video"
            )
        )
    else:
        fetch_runwayml_clip(
            prompt,
            out_path,
            num_frames=int(bucket * 12),
            seed=None,
            motion="cinematic",
            model=model,
        )
        credits = float(
            RunwayMLClient(model=model)._calculate_credits(
                duration=bucket, model=model, method="text_to_video"
            )
        )
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError(
            f"Runway hero generation for scene {scene.idx} produced no file"
        )
    if _ffprobe_duration(str(out_path)) <= 0:
        raise RuntimeError(
            f"Runway hero clip for scene {scene.idx} is not a readable "
            f"video: {out_path}"
        )
    return str(out_path), round(credits, 2), model


async def _record_local_image(factory, batch_id, plan_id, scene_idx, image_path) -> None:
    """Record a rendered local-image plate in ``job_events`` (audit
    trail: which file was used, and its seed — parsed from the
    filename, where the router recorded it). Never raises — a lost
    audit row must not fail the render."""
    try:
        async with factory() as db:
            await record_local_image_event(
                db,
                job_id=batch_id or plan_id,
                scene_idx=int(scene_idx),
                image_path=str(image_path),
                seed=parse_sdxl_seed(image_path),
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — audit must not fail render
        print(
            f"[SHOTPLAN_RENDER] local-image audit event failed for "
            f"scene {scene_idx}: {exc}"
        )


async def _record_local_video(factory, batch_id, plan_id, scene_idx, clip_path) -> None:
    """Record a rendered local-video clip in ``job_events`` (audit
    trail: which file was used, and its seed — parsed from the
    filename, where the router recorded it). Never raises — a lost
    audit row must not fail the render."""
    try:
        async with factory() as db:
            await record_local_video_event(
                db,
                job_id=batch_id or plan_id,
                scene_idx=int(scene_idx),
                clip_path=str(clip_path),
                seed=parse_wan_seed(clip_path),
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — audit must not fail render
        print(
            f"[SHOTPLAN_RENDER] local-video audit event failed for "
            f"scene {scene_idx}: {exc}"
        )


async def _record_hero_clip(factory, batch_id, plan_id, scene_idx, clip_path, credits) -> None:
    """Record a downloaded hero clip in ``job_events`` (audit trail:
    which file came from Runway, and what it cost). Never raises —
    a lost audit row must not fail the render."""
    try:
        async with factory() as db:
            await record_hero_clip_event(
                db,
                job_id=batch_id or plan_id,
                scene_idx=int(scene_idx),
                clip_path=str(clip_path),
                credits=float(credits or 0.0),
            )
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — audit must not fail render
        print(
            f"[SHOTPLAN_RENDER] hero-clip audit event failed for "
            f"scene {scene_idx}: {exc}"
        )


async def _try_stock_retry_for_plate(
    factory, batch_id, plan_id, scene_row, scene_plan, run_id
) -> str | None:
    """One render-time stock attempt for a fallback-approved motion-plate
    scene (L2 fix).

    Route-time search may have failed transiently, or stock keys may
    have been added after routing — either way the plate is the last
    resort, not the first try. Returns a local clip path on success
    (and updates the scene row to stock so the QA report says so),
    else ``None`` and the caller builds the designed plate. Never
    raises — any failure here is a quiet fall-through to the plate.
    """
    if not (os.getenv("PEXELS_API_KEY") or os.getenv("PIXABAY_API_KEY")):
        return None
    try:
        from utils.asset_router import _stock_queries

        primary, broader = _stock_queries(scene_plan)
        queries = [
            q for q in list(primary) + ([broader] if broader else []) if q
        ][:2]
        dest = RAW_DIR / f"{run_id}_scene_{scene_plan.idx}_stock_retry.mp4"
        async with _stock_http_client(
            timeout=60.0, follow_redirects=True
        ) as client:
            for query in queries:
                url, provider = await _try_stock_search(query, [])
                if not url:
                    continue
                try:
                    await _download_file(url, dest, client=client)
                except Exception as exc:  # noqa: BLE001 — try next query
                    print(
                        "[SHOTPLAN_RENDER] stock retry download failed "
                        f"for scene {scene_plan.idx} ({provider}): {exc}"
                    )
                    continue
                if _ffprobe_duration(str(dest)) <= 0:
                    continue
                min_luma = (
                    32.0
                    if str(scene_plan.part or "").lower() in {"hook", "cta"}
                    else 26.0
                )
                if _sample_video_luma(dest) < min_luma:
                    print(
                        "[SHOTPLAN_RENDER] stock retry clip for scene "
                        f"{scene_plan.idx} rejected as too dark"
                    )
                    continue
                print(
                    "[SHOTPLAN_RENDER] stock retry found a clip for "
                    f"scene {scene_plan.idx} ({provider}): {url}"
                )
                try:
                    async with factory() as db:
                        row = (
                            await db.execute(
                                select(ShotScene).where(
                                    ShotScene.id == scene_row.id
                                )
                            )
                        ).scalar_one_or_none()
                        if row is not None:
                            row.asset_source = "stock"
                            row.asset_ref = url
                            await db.commit()
                except Exception as exc:  # noqa: BLE001 — audit must not fail render
                    print(
                        "[SHOTPLAN_RENDER] stock retry row update failed "
                        f"for scene {scene_plan.idx}: {exc}"
                    )
                # The in-memory scene objects feed QA (C5 visual
                # variety) and the source counts; without this they
                # still say motion-plate after a successful retry
                # (issue #175, live Dec 11 2026).
                scene_row.asset_source = "stock"
                scene_row.asset_ref = url
                scene_plan.asset_source = "stock"
                return str(dest)
    except Exception as exc:  # noqa: BLE001 — fall through to the plate
        print(
            "[SHOTPLAN_RENDER] stock retry failed for scene "
            f"{scene_plan.idx}: {exc} — building the plate"
        )
    return None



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


def _plan_caption_style(plan) -> str:
    """Caption style stored on the plan (story_json); default preset
    for plans that predate #142."""
    from utils.caption_generator import DEFAULT_CAPTION_STYLE, resolve_caption_style

    try:
        story = json.loads(plan.story_json or "null")
    except (TypeError, ValueError):
        story = None
    raw = story.get("caption_style") if isinstance(story, dict) else None
    try:
        return resolve_caption_style(raw)
    except ValueError:
        return DEFAULT_CAPTION_STYLE


def _plan_form_options(plan) -> dict:
    """Form options stored on the plan (story_json ``form_options``,
    issue #145); {} for plans without any — they render as before."""
    try:
        story = json.loads(plan.story_json or "null")
    except (TypeError, ValueError):
        return {}
    opts = story.get("form_options") if isinstance(story, dict) else None
    return opts if isinstance(opts, dict) else {}


def build_voice_request(text: str, form_options: dict | None) -> VoiceGenRequest:
    """TTS request from the form's voice options. No options -> the
    exact defaults used before #145."""
    opts = form_options or {}
    kwargs: dict = {}
    voice_id = str(opts.get("voice_id") or "").strip()
    if voice_id:
        kwargs["voice_id"] = voice_id
    if opts.get("tts_provider") == "free":
        kwargs["force_free"] = True
    if opts.get("voice_preset"):
        # #152: a free Edge voice. Resolution errors propagate (fail
        # loudly — never silently render the default voice). The preset
        # takes precedence over the raw voice_id and never spends
        # ElevenLabs credits.
        preset = resolve_voice_preset(opts["voice_preset"])
        kwargs["edge_voice"] = preset["edge_voice"]
        kwargs["edge_rate"] = preset["edge_rate"]
        kwargs["force_free"] = True
    return VoiceGenRequest(text=text, **kwargs)


def build_voice_delivery(
    form_options: dict | None,
    tts,
    script_text: str,
    measured_s: float,
) -> dict:
    """What was requested vs what was actually delivered (#152).
    Recorded for every render so the actual voice is always on record."""
    opts = form_options or {}
    preset_key = opts.get("voice_preset") or None
    preset = resolve_voice_preset(preset_key) if preset_key else None
    requested_provider = (
        preset["provider"] if preset else opts.get("tts_provider")
    )
    requested_voice = (
        preset["edge_voice"] if preset else (opts.get("voice_id") or None)
    )
    words = len((script_text or "").split())
    wpm = round(words / measured_s * 60, 1) if measured_s and measured_s > 0 else None
    band = preset["narration_wpm"] if preset else None
    in_band = (
        band[0] <= wpm <= band[1] if (band and wpm is not None) else None
    )
    return {
        "preset": preset_key,
        "requested_provider": requested_provider,
        "requested_voice": requested_voice,
        "actual_provider": getattr(tts, "provider", None),
        "actual_voice": getattr(tts, "voice", None),
        "measured_s": round(measured_s, 3) if measured_s else measured_s,
        "words": words,
        "wpm": wpm,
        "target_wpm": list(band) if band else None,
        "in_band": in_band,
    }


async def _attach_voice_delivery(
    factory, plan_id, generation_id, delivery: dict
) -> None:
    """Merge ``voice_delivery`` into ``generation.video_plan_json``.
    Non-fatal: a finished render is never failed by this."""
    try:
        async with factory() as db:
            generation = (
                await db.execute(
                    select(Generation).where(Generation.id == generation_id)
                )
            ).scalar_one()
            plan_json = json.loads(generation.video_plan_json or "null")
            if not isinstance(plan_json, dict):
                plan_json = {}
            plan_json["voice_delivery"] = delivery
            generation.video_plan_json = json.dumps(plan_json)
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        print(
            f"[SHOTPLAN_RENDER] {plan_id} could not record voice "
            f"delivery: {exc}"
        )


async def _attach_remotion_report(
    factory, plan_id, generation_id, report: dict
) -> None:
    """Merge the ``remotion`` block into ``generation.video_plan_json``
    (read back by the export metadata). Non-fatal, like voice delivery."""
    try:
        async with factory() as db:
            generation = (
                await db.execute(
                    select(Generation).where(Generation.id == generation_id)
                )
            ).scalar_one()
            plan_json = json.loads(generation.video_plan_json or "null")
            if not isinstance(plan_json, dict):
                plan_json = {}
            plan_json["remotion"] = report
            generation.video_plan_json = json.dumps(plan_json)
            await db.commit()
    except Exception as exc:  # noqa: BLE001
        print(
            f"[SHOTPLAN_RENDER] {plan_id} could not record Remotion "
            f"report: {exc}"
        )


#: Generation.thumbnail_text is String(50).
_THUMBNAIL_TEXT_COLUMN_MAX = 50


def column_thumbnail_text(text: str | None) -> str | None:
    """Thumbnail text safe for the String(50) column (truncated)."""
    text = (text or "").strip()
    return text[:_THUMBNAIL_TEXT_COLUMN_MAX] or None


def apply_thumbnail_text(
    video_path: str, thumbnail_path: str | None, text: str | None
) -> str | None:
    """Overlay the form's thumbnail text on the thumbnail via the
    existing ``render_thumbnail`` title helper. Returns the thumbnail
    path; a missing text/thumbnail or an overlay failure keeps the
    plain thumbnail (non-fatal, logged)."""
    text = (text or "").strip()
    if not text or not thumbnail_path or not Path(thumbnail_path).exists():
        return thumbnail_path
    try:
        from utils.video_pipeline import render_thumbnail

        return render_thumbnail(video_path, text, thumbnail_path) or thumbnail_path
    except Exception as exc:  # noqa: BLE001
        print(f"[SHOTPLAN_RENDER] thumbnail text overlay failed (non-fatal): {exc}")
        return thumbnail_path


async def _attach_stage_timings(
    factory, plan_id, generation_id, stage_db_path, job_ids
) -> None:
    """Log the stage breakdown and patch it into ``qa_report_json``.

    Non-fatal by contract: a completed render is never failed because
    the breakdown could not be read or stored.
    """
    try:
        breakdown = await asyncio.to_thread(
            _read_breakdown, stage_db_path, job_ids
        )
        if breakdown is None:
            return
        print(
            f"[SHOTPLAN_RENDER] {plan_id} stage timings: "
            f"{format_stage_breakdown(breakdown)}"
        )
        async with factory() as db:
            generation = (
                await db.execute(
                    select(Generation).where(Generation.id == generation_id)
                )
            ).scalar_one()
            report = json.loads(generation.qa_report_json or "{}")
            report["stage_timings"] = breakdown
            generation.qa_report_json = report_to_json(report)
            await db.commit()
    except Exception as exc:  # noqa: BLE001 — never fail a finished render
        print(
            f"[SHOTPLAN_RENDER] {plan_id} could not attach stage "
            f"timings to the QA report: {exc}"
        )


def _read_breakdown(stage_db_path, job_ids):
    import sqlite3

    if stage_db_path is None:
        return None
    conn = sqlite3.connect(str(stage_db_path), timeout=10.0)
    try:
        return stage_breakdown(conn, job_ids)
    finally:
        conn.close()


async def _render(plan_id: str, user_id: int, factory) -> dict:
    # ── Per-stage instrumentation (Phase 4, Gate 2) ───────────────
    # Every stage below records one row in render_stage_timings
    # (migration 0008) via utils.render_stages.record_stage_timing().
    # The DB path is resolved once from the worker's own session
    # (the factory may point at a scratch DB in tests, so the env
    # DATABASE_URL is only a fallback). Recording never raises and
    # never changes the render outcome — a stage that cannot be
    # recorded is a missing measurement, not a failed video.
    # job_id follows the job_events convention: the BatchJob uuid
    # when there is one, else the Generation id (Appendix C).
    stage_db_path = resolve_db_path()
    stage_job_id: str | int | None = None

    # In-flight stage (name, perf_counter start): set by _begin(), cleared
    # by _record(). If a stage raises before it records, the except
    # handlers below write a FAILED row for it via _record_inflight_failure.
    _inflight: dict = {"stage": None, "t": 0.0}

    def _begin(stage: str, started_at: float) -> None:
        _inflight["stage"] = stage
        _inflight["t"] = started_at

    def _record_inflight_failure(detail: str) -> None:
        stage = _inflight["stage"]
        if not stage:
            return
        _inflight["stage"] = None
        try:
            _record(stage, _inflight["t"], detail=f"FAILED: {detail}"[:500])
        except Exception:  # noqa: BLE001 — instrumentation only
            pass

    def _record(stage: str, started_at: float, detail: str | None = None) -> None:
        _inflight["stage"] = None
        record_stage_timing(
            stage_db_path,
            job_id=stage_job_id,
            stage=stage,
            started_at=started_at,
            detail=detail,
        )

    # ── Load the plan + scenes + render Generation (own session) ──
    _t_plan_load = time.perf_counter()
    async with factory() as db:
        try:
            stage_db_path = (
                db_path_from_session_url(str(db.sync_session.bind.url))
                or stage_db_path
            )
        except Exception:
            pass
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

    stage_job_id = batch_id if batch_id else generation_id
    _record("plan_load", _t_plan_load)

    # ── Worker-level checks, ALL before the slot is acquired ──────
    _t_worker_checks = time.perf_counter()
    _begin("worker_checks", _t_worker_checks)
    # 1. The plan must have been approved. The endpoint moves an
    # approved plan to "rendering" before queueing this worker, so
    # both states mean "approved and queued"; anything else (draft /
    # failed / done) is a visible failure, never a render.
    if plan.status not in ("approved", "rendering"):
        error = (
            "Shot plan must be approved before it can render "
            f"(current status: {plan.status})"
        )
        _record_inflight_failure(error)
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}
    if generation is None:
        error = "Shot plan has no render job (Generation) to render into"
        _record_inflight_failure(error)
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}
    if not scenes:
        error = "Shot plan has no scenes to render"
        _record_inflight_failure(error)
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}

    # 2. Hero rule (Phase 3, Gate 2): a Runway hero scene renders by
    # GENERATION — but only when the scene itself is approved
    # (``ShotScene.approved``, set by the plan approve endpoint for
    # every scene). An unapproved hero scene still fails VISIBLY,
    # naming the scene — never a silent downgrade to stock.
    hero_scenes = [
        s for s in scenes if (s.asset_source or "") == "runway"
    ]
    unapproved_heroes = [s for s in hero_scenes if not bool(s.approved)]
    if unapproved_heroes:
        hero_list = ", ".join(
            f"scene {s.idx} (asset_source=runway, approved=False)"
            for s in unapproved_heroes
        )
        error = (
            "Runway hero scene(s) not approved for generation: "
            f"{hero_list}. A hero scene renders only after it is "
            "approved (the plan approve endpoint marks every scene "
            "approved) — the render will not substitute a stock clip. "
            "Approve the hero scene or replace it with a stock / "
            "motion-plate asset."
        )
        _record_inflight_failure(error)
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
        _record_inflight_failure(error)
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}

    # 4. A cancelled batch stops here — no slot, no TTS, no spend.
    async with factory() as db:
        if batch_id and await batch_is_cancelled(db, batch_id):
            error = "Render was cancelled before it started"
            _record_inflight_failure(error)
            await _fail(factory, plan_id, user_id, error)
            return {"status": "failed", "error": error}

    # 5. QA T7 (Phase 4, Gate 5): every scene's asset_ref resolves
    # to a real file on disk BEFORE the slot is acquired — fail
    # fast, naming the scene, before any TTS or render spend. (The
    # asset-prep stage still re-checks local files after TTS; this
    # check moves the failure earlier, it does not replace it.)
    t7 = check_missing_assets(
        [
            {
                "idx": s.idx,
                "asset_source": s.asset_source,
                "asset_ref": s.asset_ref,
            }
            for s in scenes
        ]
    )
    if t7["status"] == "fail":
        error = f"QA T7 — missing assets before render: {t7['detail']}"
        _record_inflight_failure(error)
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}

    _record("worker_checks", _t_worker_checks)

    # ── Acquire the render slot BEFORE any TTS ─────────────────────
    _t_slot_acquire = time.perf_counter()
    _begin("slot_acquire", _t_slot_acquire)
    try:
        token = await acquire_render_slot()
    except HTTPException as exc:
        error = f"Render slot unavailable: {exc.detail}"
        _record_inflight_failure(error)
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}
    _record("slot_acquire", _t_slot_acquire)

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

        # ── Hero generation (Phase 3, Gate 2) ───────────────────
        # Approved Runway hero scenes generate BEFORE any TTS, so a
        # Runway failure burns no voice spend. Each clip downloads
        # to backend/generated_videos/<run_id>/hero_<idx>.mp4 and is
        # recorded in job_events; any failure raises and fails the
        # render VISIBLY naming the scene (the except below) — no
        # silent downgrade to stock, no silent substitution.
        hero_clips: dict[int, str] = {}
        hero_credits: dict[int, float] = {}
        _t_hero = time.perf_counter()
        _begin("hero", _t_hero)
        for hero in hero_scenes:
            async with factory() as db:
                await _check_not_cancelled(db, batch_id)
            try:
                clip_path, credits, _model = await asyncio.to_thread(
                    _generate_hero_clip, hero, run_id
                )
            except Exception as exc:  # noqa: BLE001 — wrapped, then visible
                raise RuntimeError(
                    "Runway hero generation failed for scene "
                    f"{hero.idx} (asset_source=runway, "
                    f"model={_hero_model_name(hero)}): {exc}"
                ) from exc
            hero_clips[int(hero.idx)] = clip_path
            hero_credits[int(hero.idx)] = credits
            await _record_hero_clip(
                factory, batch_id, plan_id, hero.idx, clip_path, credits
            )
            print(
                f"[SHOTPLAN_RENDER] {plan_id} hero scene {hero.idx} "
                f"clip {clip_path} ({credits} credits)"
            )
        if hero_scenes:
            # A cancel that landed during a (slow) hero poll stops
            # the render here, before any TTS.
            async with factory() as db:
                await _check_not_cancelled(db, batch_id)
            _record(
                "hero",
                _t_hero,
                detail=(
                    f"{len(hero_scenes)} hero scene(s), "
                    f"{round(sum(hero_credits.values()), 2)} credits"
                ),
            )
        else:
            # No hero scenes: the stage still records (~0 ms) so a
            # full render always carries every named stage.
            _record("hero", _t_hero, detail="no hero scenes")

        # ── TTS (production chain) ────────────────────────────────
        _t_tts = time.perf_counter()
        _begin("tts", _t_tts)
        script_text = strip_script_labels(
            " ".join(
                (s.narration_text or "").strip()
                for s in scenes
                if (s.narration_text or "").strip()
            )
        )
        if not script_text:
            raise RuntimeError("Shot plan has no narration text to speak")
        tts = generate_voice(
            build_voice_request(script_text, _plan_form_options(plan))
        )
        audio_path = str(getattr(tts, "audio_file", "") or "")
        tts_provider = getattr(tts, "provider", None)
        if not audio_path or not Path(audio_path).exists():
            raise RuntimeError(
                "Voice generation produced no audio file "
                f"(provider={tts_provider})"
            )
        measured_s = _ffprobe_duration(audio_path)
        _record(
            tts_stage_name(tts_provider),
            _t_tts,
            detail=f"provider={tts_provider}",
        )
        voice_delivery = build_voice_delivery(
            _plan_form_options(plan), tts, script_text, measured_s
        )
        print(
            f"[SHOTPLAN_RENDER] {plan_id} TTS provider={tts_provider} "
            f"preset={voice_delivery['preset']} "
            f"voice={voice_delivery['actual_voice']} "
            f"wpm={voice_delivery['wpm']} "
            f"audio={audio_path} measured_s={measured_s:.2f}"
        )

        # ── Cancel check 2: before per-scene asset prep ─────────
        async with factory() as db:
            await _check_not_cancelled(db, batch_id)

        # ── Build ScenePlan rows + resolve clips ──────────────────
        _t_asset_prep = time.perf_counter()
        _begin("asset_prep", _t_asset_prep)
        # Task #140 (Gate 1 ADOPT-PARTIAL): Remotion replaces motion-plate
        # scenes ONLY when the flag is on AND the form opted in. Anything
        # else is the unchanged plate path — no Remotion code runs and no
        # whisper pass is paid for.
        _engine_requested = (
            _plan_form_options(plan).get("motion_engine") == "remotion"
        )
        use_remotion = remotion_render.remotion_enabled() and _engine_requested
        _has_plates = any(
            (x.asset_source or "").strip() == "motion-plate" for x in scenes
        )
        remotion_skip_reason: str | None = None
        remotion_words: list[dict] = []
        remotion_reveals: list[dict] = []
        remotion_rendered = 0
        remotion_fallbacks: list[dict] = []
        remotion_render_s = 0.0
        if _engine_requested and not use_remotion:
            remotion_skip_reason = (
                "REMOTION_ENABLED is off on this server — Remotion was "
                "requested but plates are used"
            )
            print(
                f"[SHOTPLAN_RENDER] {plan_id} WARNING: motion_engine="
                f"remotion requested but {remotion_skip_reason}"
            )
        elif use_remotion and _has_plates:
            try:
                # Reveals need word timings BEFORE asset_prep; same
                # timing source captions use (whisper on the narration).
                from utils.caption_generator import _whisper_word_timings

                remotion_words = await asyncio.to_thread(
                    _whisper_word_timings, audio_path
                )
                if not remotion_words:
                    raise RuntimeError("whisper returned no word timings")
            except Exception as exc:  # noqa: BLE001 — loud, then plates
                use_remotion = False
                remotion_skip_reason = (
                    f"word timings unavailable ({type(exc).__name__}: {exc})"
                )[:300]
                print(
                    f"[SHOTPLAN_RENDER] {plan_id} WARNING: Remotion "
                    f"skipped — {remotion_skip_reason}; plates are used"
                )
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
                    asset_source=str(s.asset_source or ""),
                )
            )
        for scene_plan, s in zip(scene_plans, scenes):
            source = (s.asset_source or "").strip()
            if source == "motion-plate":
                # L2 fix: the plate is the last resort, not the first
                # try — one render-time stock attempt first (keys may
                # have been added after routing, or the route-time
                # search failed transiently). Any failure falls through
                # to the designed plate below. EXCEPT when Remotion was
                # opted in: the user asked for designed stats cards, and
                # stock retry hijacked every card scene with the same
                # clip (live Dec 11, 2026 fire-drill render).
                retry_clip = None
                if not use_remotion:
                    retry_clip = await _try_stock_retry_for_plate(
                        factory, batch_id, plan_id, s, scene_plan, run_id
                    )
                if retry_clip:
                    scene_plan.clip_path = retry_clip
                else:
                    if use_remotion:
                        # Opt-in Remotion segment; ANY failure falls
                        # back to the Pillow plate below, loudly.
                        _template = remotion_render.template_for_part(s.part)
                        try:
                            _props, _reveals = remotion_render.build_scene_props(
                                {
                                    "idx": s.idx,
                                    "part": s.part,
                                    "on_screen_text": s.on_screen_text,
                                    "narration_text": s.narration_text,
                                    "start_s": s.start_s,
                                    "end_s": s.end_s,
                                },
                                remotion_words,
                                _template,
                            )
                            _seg = await asyncio.to_thread(
                                remotion_render.render_remotion_segment,
                                _props,
                                _template,
                                RAW_DIR / f"{run_id}_scene_{scene_plan.idx}_remotion.mp4",
                                run_id,
                            )
                            scene_plan.clip_path = str(_seg["path"])
                            remotion_reveals.extend(_reveals)
                            remotion_rendered += 1
                            remotion_render_s += float(_seg.get("render_s") or 0.0)
                        except Exception as exc:  # noqa: BLE001
                            _reason = f"{type(exc).__name__}: {exc}"[:300]
                            remotion_fallbacks.append(
                                {"scene_idx": int(s.idx), "reason": _reason}
                            )
                            print(
                                f"[SHOTPLAN_RENDER] {plan_id} WARNING: Remotion "
                                f"failed for scene {s.idx} ({_template}): "
                                f"{_reason} — falling back to the plate"
                            )
                    elif remotion_skip_reason:
                        remotion_fallbacks.append(
                            {"scene_idx": int(s.idx), "reason": remotion_skip_reason}
                        )
                if not scene_plan.clip_path:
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
            elif source == "local-image":
                # Gate 5: the SDXL PNG was generated at route time
                # and named by asset_ref. Upscale 1024x1024 ->
                # 1080x1920 via utils.local_upscale.upscale_plate
                # (ffmpeg lanczos by default; Real-ESRGAN only when
                # adopted — Gate 6, dormant) and build the clip on
                # the existing plate path. A missing image file is
                # a visible failure, never a silent re-search or a
                # substitution.
                ref = (s.asset_ref or "").strip()
                if not ref or not Path(ref).is_file():
                    raise RuntimeError(
                        f"Local image for scene {s.idx} is missing: "
                        f"{ref or '(no asset_ref)'}"
                    )
                scene_plan.clip_path = await asyncio.to_thread(
                    _build_local_image_clip, scene_plan, Path(ref), run_id
                )
                await _record_local_image(
                    factory, batch_id, plan_id, int(s.idx), ref
                )
            elif source == "local-video":
                # Gate 8: the Wan MP4 was generated at route time
                # and named by asset_ref. Upscale 480p -> 1080x1920
                # via utils.local_video.upscale_clip_lanczos
                # (ffmpeg lanczos; per-frame Real-ESRGAN is out of
                # scope — see the §Wan-decision note) and stitch
                # the upscaled clip as a normal scene clip. A
                # missing clip file is a visible failure, never a
                # silent re-search or a substitution.
                ref = (s.asset_ref or "").strip()
                if not ref or not Path(ref).is_file():
                    raise RuntimeError(
                        f"Local video for scene {s.idx} is missing: "
                        f"{ref or '(no asset_ref)'}"
                    )
                scene_plan.clip_path = await asyncio.to_thread(
                    _build_local_video_clip, scene_plan, Path(ref), run_id
                )
                await _record_local_video(
                    factory, batch_id, plan_id, int(s.idx), ref
                )
            elif source == "user-upload":
                # Issue #138: the user's own approved clip. It must
                # be approved per scene and exist on disk; any problem
                # is a visible failure naming the scene — never a
                # silent fall back to stock.
                ref = (s.asset_ref or "").strip()
                if not bool(s.approved) or s.asset_status != "matched":
                    raise RuntimeError(
                        f"Uploaded clip for scene {s.idx} is not approved"
                    )
                if not ref or not Path(ref).is_file():
                    raise RuntimeError(
                        f"Uploaded clip for scene {s.idx} is missing: "
                        f"{ref or '(no asset_ref)'}"
                    )
                scene_plan.clip_path = await asyncio.to_thread(
                    _build_user_upload_clip, scene_plan, Path(ref), run_id
                )
            elif source == "runway":
                # Gate 2: the clip was generated (and downloaded)
                # before TTS; stitch it as a normal scene clip.
                # use_runway=False — it is a local file now, and the
                # stock fetcher must never re-search it.
                clip = hero_clips.get(int(s.idx))
                if clip is None:
                    raise RuntimeError(
                        f"Runway hero clip for scene {s.idx} was not "
                        "generated — the render cannot substitute stock"
                    )
                scene_plan.clip_path = clip
                scene_plan.use_runway = False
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
        _source_counts: dict[str, int] = {}
        for s in scenes:
            _source_counts[(s.asset_source or "").strip() or "unknown"] = (
                _source_counts.get((s.asset_source or "").strip() or "unknown", 0)
                + 1
            )
        if _engine_requested:
            # Child row (dotted names nest under the parent): total
            # Remotion render seconds + what happened per scene.
            record_stage_timing(
                stage_db_path,
                job_id=stage_job_id,
                stage="asset_prep.remotion",
                started_at=_t_asset_prep,
                duration_ms=remotion_render_s * 1000.0,
                detail=json.dumps(
                    {
                        "scenes_rendered": remotion_rendered,
                        "fallbacks": remotion_fallbacks,
                    },
                    sort_keys=True,
                )[:500],
            )
        _record(
            "asset_prep",
            _t_asset_prep,
            detail=json.dumps(
                {"scenes": len(scenes), "by_source": _source_counts},
                sort_keys=True,
            ),
        )

        # ── Cancel check 3: before assembly ─────────────────────
        async with factory() as db:
            await _check_not_cancelled(db, batch_id)

        # ── Assemble (existing helper, ffmpeg fast path) ──────────
        # The "assemble" stage row is recorded inside assemble_video
        # (video_pipeline.py) via job_id/stage_db_path — not here —
        # so one assembly writes exactly one row.
        render = await run_with_render_timeout(
            asyncio.to_thread(
                assemble_video,
                scene_plans,
                run_id=run_id,
                audio_path=audio_path,
                job_id=stage_job_id,
                stage_db_path=stage_db_path,
                caption_style=_plan_caption_style(plan),
            )
        )
        video_path = str(render.get("video_path", "") or "")
        if not video_path or not Path(video_path).exists():
            raise RuntimeError("Video assembly produced no file")
        # Issue #145: the form's thumbnail text goes through the
        # existing title overlay before QA / export see the thumbnail.
        _thumb_text = _plan_form_options(plan).get("thumbnail_text")
        if _thumb_text:
            render["thumbnail_path"] = await asyncio.to_thread(
                apply_thumbnail_text,
                video_path,
                render.get("thumbnail_path"),
                _thumb_text,
            )
        video_dur = _ffprobe_duration(video_path)
        print(
            f"[SHOTPLAN_RENDER] {plan_id} assembled {video_path} "
            f"({video_dur:.2f}s)"
        )

        # ── Success: Generation + plan + costs ────────────────────
        _t_finalize = time.perf_counter()
        _begin("finalize", _t_finalize)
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
            # ── Gate 4: validate the assembled file BEFORE marking
            # the plan done. A failure raises here — before any
            # success is recorded — so the except below marks the
            # plan failed with the ffprobe reason (via _fail, onto
            # ShotPlan.error_message) — never a silently broken MP4
            # marked done.
            planned_s = plan.planned_duration_s or measured_s
            _t_validation = time.perf_counter()
            _begin("validation", _t_validation)
            # L2 fix: assembly drift is normal (narration runs a little
            # long), so trim/pad the file to planned BEFORE validating
            # — a good render must not fail on sub-second drift. A
            # gross mismatch is left untouched and still fails below.
            normalization = await asyncio.to_thread(
                normalize_output_duration, video_path, planned_s
            )
            if normalization.get("adjusted"):
                video_dur = float(
                    normalization.get("duration_s") or video_dur
                )
                print(
                    f"[SHOTPLAN_RENDER] {plan_id} duration normalized: "
                    f"{normalization.get('reason')}"
                )
            # #148 (T6): caption words were timed against the full
            # narration; fit them to the video as finally trimmed.
            if render.get("caption_words"):
                from utils.caption_generator import (
                    clamp_caption_words_to_duration,
                )

                render["caption_words"] = clamp_caption_words_to_duration(
                    render["caption_words"], video_dur
                )
            validation = await asyncio.to_thread(
                validate_output, video_path, planned_s
            )
            if not validation["ok"]:
                raise RuntimeError(
                    "Assembled video failed validation: "
                    f"{validation['reason']}"
                )
            _record(
                "validation",
                _t_validation,
                detail=(
                    f"duration_s={validation['details'].get('duration_s', 0):.2f}, "
                    "1080x1920, audio present"
                ),
            )
            _begin("finalize", _t_finalize)
            print(
                f"[SHOTPLAN_RENDER] {plan_id} output validated "
                f"({validation['details'].get('duration_s', 0):.2f}s, "
                "1080x1920, audio present)"
            )
            # ── Gate 5: QA report, written BEFORE the plan is
            # marked done. Technical failures block EXPORT (the
            # export-bundle endpoint enforces it), never the render
            # itself — a render that assembled and validated still
            # completes with its report attached. The evaluation
            # itself must never fail the render: an evaluator error
            # stores an error report and logs loudly instead.
            _t_qa = time.perf_counter()
            _qa_failure: str | None = None
            try:
                qa_report = await asyncio.to_thread(
                    evaluate_video,
                    video_path,
                    planned_duration_s=planned_s,
                    scenes=[
                        {
                            "idx": s.idx,
                            "start_s": s.start_s,
                            "end_s": s.end_s,
                            "part": s.part,
                            "narration_text": s.narration_text,
                            "on_screen_text": s.on_screen_text,
                            "visual_description": s.visual_description,
                            "asset_source": s.asset_source,
                            "asset_ref": s.asset_ref,
                        }
                        for s in scenes
                    ],
                    evidence=plan.evidence_json,
                    caption_ass_path=render.get("subtitle_path"),
                    # Issue #142: the word-timing list reaches T6, not
                    # just the ASS file. None (no list) stays skipped.
                    caption_words=render.get("caption_words") or None,
                    # Task #140: C4 checks Remotion reveals against the
                    # word timings; unchanged (None) otherwise.
                    reveals=remotion_reveals if remotion_rendered else None,
                    word_timings=remotion_words if remotion_rendered else None,
                    thumbnail_path=(
                        str(Path(video_path).with_suffix(".jpg"))
                        if Path(video_path).with_suffix(".jpg").exists() else None
                    ),
                )
            except Exception as exc:  # noqa: BLE001 — report, don't fail
                _qa_failure = f"FAILED: {type(exc).__name__}: {exc}"[:200]
                print(
                    f"[SHOTPLAN_RENDER] {plan_id} QA evaluation "
                    f"failed: {exc} — storing an error report"
                )
                qa_report = {
                    "version": 1,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "video_path": video_path,
                    "planned_duration_s": planned_s,
                    "duration_s": video_dur,
                    "technical": [],
                    "creative": [],
                    "technical_passed": 0,
                    "technical_failed": [],
                    "technical_skipped": [],
                    "creative_flags": [],
                    "export_blocked": False,
                    "blocked_by": [],
                    "overridden_by": None,
                    "override_reason": None,
                    "override_at": None,
                    "evaluation_error": str(exc)[:500],
                    "disclaimer": QA_DISCLAIMER,
                }
            _record("qa", _t_qa, detail=_qa_failure)
            _begin("finalize", _t_finalize)
            generation.qa_report_json = report_to_json(qa_report)
            print(
                f"[SHOTPLAN_RENDER] {plan_id} QA report: "
                f"{qa_report['technical_passed']}/8 technical passed, "
                f"blocked={qa_report['export_blocked']}, "
                f"creative flags={qa_report['creative_flags']}"
            )
            generation.status = "success"
            generation.video_file = video_path
            generation.video_thumbnail = render.get("thumbnail_path")
            _form_thumb = column_thumbnail_text(
                _plan_form_options(plan).get("thumbnail_text")
            )
            if _form_thumb:
                generation.thumbnail_text = _form_thumb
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
            # Runway actuals are the credits the hero generation
            # really burned (Gate 2 — _calculate_credits on the
            # generated duration); 0 when the plan has no hero scene.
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
            # Gate 2: a retried render upserts this same row
            # (record_costs keys on generation+provider+resource) —
            # never double-records.
            runway_actual = round(sum(hero_credits.values()), 2)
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
                credits_actual=runway_actual,
                cost_usd_actual=runway_cost_usd(runway_actual),
            )
            await record_job_event(
                db,
                job_id=batch_id or plan.id,
                stage="shot-plan-render",
                status="render-done",
                detail=f"shot plan {plan.id} rendered → {video_path}",
            )
            # Gate 5: the QA report is visible in job_events too —
            # a blocked export names its failed checks here.
            await record_job_event(
                db,
                job_id=batch_id or plan.id,
                stage="qa-report",
                status=(
                    "qa-blocked"
                    if qa_report["export_blocked"]
                    else "qa-complete"
                ),
                detail=(
                    "QA report: "
                    f"{qa_report['technical_passed']}/8 technical passed"
                    + (
                        f"; blocked by "
                        f"{','.join(qa_report['blocked_by'])}"
                        if qa_report["export_blocked"]
                        else ""
                    )
                    + (
                        "; creative flags: "
                        f"{','.join(qa_report['creative_flags'])}"
                        if qa_report["creative_flags"]
                        else ""
                    )
                ),
            )
            await db.commit()
            if batch_id:
                await refresh_batch_progress(db, batch_id)
            _record("finalize", _t_finalize)
        await _attach_voice_delivery(
            factory, plan_id, generation_id, voice_delivery
        )
        if _engine_requested:
            await _attach_remotion_report(
                factory, plan_id, generation_id,
                {
                    "enabled": remotion_render.remotion_enabled(),
                    "scenes_rendered": remotion_rendered,
                    "fallbacks": remotion_fallbacks,
                },
            )
        await _attach_stage_timings(
            factory, plan_id, generation_id, stage_db_path,
            [batch_id, generation_id],
        )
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
        _record_inflight_failure("cancelled")
        await _fail(factory, plan_id, user_id, "cancelled")
        return {"status": "failed", "error": "cancelled"}
    except Exception as exc:
        # Any failure after the slot was acquired: record it visibly,
        # then release the slot (finally). Roll back first — the
        # session may hold a failed transaction.
        error = str(exc)[:500]
        print(f"[SHOTPLAN_RENDER] {plan_id} FAILED: {error}")
        _record_inflight_failure(f"{type(exc).__name__}: {error}")
        await _fail(factory, plan_id, user_id, error)
        return {"status": "failed", "error": error}
    finally:
        await release_render_slot(token)
