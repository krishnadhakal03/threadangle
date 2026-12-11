"""Creative intelligence API (Phase 2).

Gate 1 endpoints — the hook engine:
  POST /api/creative/hooks            — generate 5 scored hooks
  GET  /api/creative/hooks/{id}       — fetch a stored hook set
  POST /api/creative/hooks/{id}/pick  — pick (or edit + pick) a hook

Gate 2 endpoints — the script + retention planner and TTS calibration:
  POST /api/creative/script            — plan a script (one Haiku call)
  GET  /api/creative/tts-calibration   — current calibration constants
  POST /api/creative/tts-calibration   — re-run the corpus, update constants

Gate 3 endpoints — the three directors + the chain:
  POST /api/creative/story            — story analysis (one Haiku call)
  POST /api/creative/visual           — visual direction (pure, no call)
  POST /api/creative/evidence         — evidence direction (pure, no call)
  POST /api/creative/plan             — the full chain (3 Haiku calls);
                                        Gate 4 persists the Shot Plan draft

Gate 4 endpoints — the editable Shot Plan (tables + API):
  GET  /api/creative/shot-plan/{id}   — fetch the plan + its scenes
  PUT  /api/creative/shot-plan/{id}   — edit plan metadata
  PUT  /api/creative/shot-plan/{id}/scenes/{scene_id}
                                       — edit one scene (sets user_edited)
  POST /api/creative/shot-plan/{id}/scenes/{scene_id}/move
                                       — reorder by idx swap
  POST /api/creative/shot-plan/{id}/scenes/{scene_id}/approve-fallback
  POST /api/creative/shot-plan/{id}/approve
                                       — plan-level approval (server-enforced)
  POST /api/creative/shot-plan/{id}/render
                                       — approved plan → BatchJob (idempotent)
  GET  /api/creative/shot-plan/{id}/status — plan + render-job status

Gate 5 endpoints — the Asset Router (explicit-fallback rule, enforced):
  POST /api/creative/shot-plan/{id}/route
                                       — re-run routing over a plan's scenes
                                        after edits (stock → motion-plate
                                        fallback → approval-gated Runway hero)
  POST /api/creative/plan also routes every directed scene when the
  Shot Plan draft is persisted (Gate 5 wiring): scenes are created
  already routed (matched / fallback-proposed), never left
  "unmatched" with a silent substitution. A fallback-proposed scene
  has asset_ref None until the user approves it or edits in a real
  asset; render stays blocked until then.

All endpoints sit behind ``require_full_access_user`` (the same beta
gate ``routes/generate.py`` uses). The Claude-backed endpoint carries
a slowapi rate limit, following the ``routes/free.py`` limiter
pattern. The dry-run brake is the same env predicate as the rest of
the product (``VIDEO_GENERATION_DRY_RUN == "1"``, non-overridable):
when it is on, POST /hooks returns template hooks and makes ZERO
Claude calls — a dry run stays genuinely free.

Cost: one live Haiku call per topic, ledgered via
``utils.cost.record_costs()`` as ``provider="anthropic"`` (planned
from ``max_tokens``, actual from the response ``usage``). The ledger
needs a Generation row, so a live call creates a minimal Generation
as its cost anchor and the HookSet points at it; a dry-run set has
``generation_id`` NULL and writes no ledger row — so ``dry_run`` in
the response is exactly ``generation_id is None``.

A parse failure from the model returns HTTP 400 with a clear
message and writes NOTHING (no HookSet, no Generation, no ledger
row) — never a silent ``None``.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import logging
import uuid
from typing import Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
)
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from auth import require_full_access_user
from database import get_db
from models import BatchJob, Generation, HookSet, ShotPlan, ShotScene, User
from utils.asset_router import (
    ALL_ASSET_SOURCES as _ALL_ASSET_SOURCES,
    UPLOAD_PENDING_STATUS as _UPLOAD_PENDING,
    USER_UPLOAD_SOURCE as _USER_UPLOAD,
)
from utils.user_clip_upload import ClipUploadError, store_scene_clip
from utils.video_artifacts import generated_root
from utils.batch_queue import create_batch_row, find_batch_by_idempotency_key
from utils.asset_router import (
    apply_routing,
    plan_routing_warnings,
    record_local_image_event,
    record_local_video_event,
    route_plan,
)
from utils.cost import (
    is_dry_run_enabled,
    record_costs,
    record_job_event,
    runway_cost_usd,
)
from utils.hook_engine import (
    MAX_TOPIC_LENGTH,
    HookGenerationError,
    HookParseError,
    anthropic_cost_usd,
    build_hook_prompt,
    generate_dry_run_hooks,
    generate_hooks_with_claude,
    planned_cost_usd,
    score_hook,
)

from utils.script_planner import (
    DEFAULT_FORMAT,
    DEFAULT_TARGET_SECONDS,
    ScriptGenerationError,
    ScriptParseError,
    build_plan,
    build_script_prompt,
    generate_dry_run_script,
    generate_script_with_claude,
    load_format,
    planned_cost_usd as script_planned_cost_usd,
)
from utils.story_analyzer import (
    StoryGenerationError,
    StoryParseError,
    analyze_story_with_claude,
    build_story_prompt,
    generate_dry_run_story,
    planned_cost_usd as story_planned_cost_usd,
)
from utils.tts_calibration import get_all_calibrations, get_calibration
from utils.shot_plan_render import run_shot_plan_render
from utils.voice_presets import list_voice_presets, resolve_voice_preset
from utils.style_presets import (
    DEFAULT_STYLE_PRESET,
    list_style_presets,
    resolve_style_preset,
)
from utils.caption_generator import (
    DEFAULT_CAPTION_STYLE,
    list_caption_styles,
    resolve_caption_style,
)
from utils.visual_director import build_shot_plan
from utils.evidence_director import direct_evidence
from utils.quality_evaluator import apply_override, report_from_json

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/creative", tags=["Creative"])
limiter = Limiter(key_func=get_remote_address)

# The Claude-backed endpoints: generous for a human-paced creative flow,
# tight enough that a runaway client cannot burn the Haiku budget.
HOOKS_RATE_LIMIT = "10/hour"
SCRIPT_RATE_LIMIT = "30/hour"
# Re-measurement synthesizes 10 sentences and rewrites a source file —
# deliberately tight.
TTS_CALIBRATION_RATE_LIMIT = "5/hour"
# The chain makes up to 3 Haiku calls (hooks + script + story); the
# story endpoint makes 1. Same human-paced budget as the script
# endpoint — tight enough that a runaway client cannot burn it.
PLAN_RATE_LIMIT = "30/hour"
STORY_RATE_LIMIT = "30/hour"


def _hook_set_response(hook_set: HookSet) -> dict:
    """Public shape of a HookSet row. ``dry_run`` is derived, not
    stored: a dry-run set has no Generation anchor (``generation_id``
    NULL) and wrote no ledger row, so ``generation_id is None`` is
    exactly the dry-run marker."""
    hooks = json.loads(hook_set.hooks_json or "[]")
    picked = hook_set.picked_hook_idx
    return {
        "id": hook_set.id,
        "topic": hook_set.topic,
        "hooks": hooks,
        "picked_hook_idx": picked,
        "picked_hook": (
            hooks[picked]
            if picked is not None and 0 <= picked < len(hooks)
            else None
        ),
        "generation_id": hook_set.generation_id,
        "dry_run": hook_set.generation_id is None,
        "created_at": (
            hook_set.created_at.isoformat()
            if hook_set.created_at is not None
            else None
        ),
    }


async def _load_hook_set(
    db: AsyncSession, hook_set_id: str, user_id: int
) -> HookSet:
    """A hook set owned by this user, or 404 (existence is never
    leaked across users — same pattern as routes/jobs.py)."""
    result = await db.execute(
        select(HookSet).where(
            HookSet.id == hook_set_id, HookSet.user_id == user_id
        )
    )
    hook_set = result.scalar_one_or_none()
    if hook_set is None:
        raise HTTPException(status_code=404, detail="Hook set not found")
    return hook_set


@router.post("/hooks")
@limiter.limit(HOOKS_RATE_LIMIT)
async def create_hooks(
    request: Request,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Generate 5 scored BodyTruth hooks for one topic.

    Body: ``{"topic": str, "dry_run": bool}``. ``dry_run`` is honoured
    only when the env brake is off — when ``VIDEO_GENERATION_DRY_RUN``
    is on (the default), the request is a dry run regardless of what
    the payload asks for.
    """
    topic = str(payload.get("topic") or "").strip()
    if not topic:
        raise HTTPException(status_code=400, detail="Topic cannot be empty")
    if len(topic) > MAX_TOPIC_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Topic must be {MAX_TOPIC_LENGTH} characters or less.",
        )

    dry_run = bool(payload.get("dry_run")) or is_dry_run_enabled()
    if dry_run:
        hooks = generate_dry_run_hooks(topic)
        hook_set = HookSet(
            id=str(uuid.uuid4()),
            user_id=current_user.id,
            generation_id=None,
            topic=topic,
            hooks_json=json.dumps(hooks),
        )
        db.add(hook_set)
        await db.commit()
        await db.refresh(hook_set)
        return _hook_set_response(hook_set)

    # Live path: ONE Haiku call. Parse BEFORE any DB write, so a
    # malformed model response fails visibly (400) with no partial
    # write — no HookSet, no Generation anchor, no ledger row.
    prompt = build_hook_prompt(topic)
    planned_tokens, planned_usd = planned_cost_usd(prompt)
    try:
        hooks, usage = await generate_hooks_with_claude(topic)
    except HookParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except HookGenerationError as exc:
        if "not configured" in str(exc):
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    actual_usd = anthropic_cost_usd(
        usage["input_tokens"], usage["output_tokens"]
    )
    generation = Generation(
        user_id=current_user.id,
        input_type="text",
        input_content=topic,
        topic=topic,
        status="success",
    )
    db.add(generation)
    await db.flush()  # id needed for the ledger row + the HookSet FK
    await record_costs(
        db,
        generation=generation,
        provider="anthropic",
        resource="hook engine: 5 hooks",
        credits_planned=float(planned_tokens),
        cost_usd_planned=planned_usd,
        credits_actual=float(
            usage["input_tokens"] + usage["output_tokens"]
        ),
        cost_usd_actual=actual_usd,
    )
    hook_set = HookSet(
        id=str(uuid.uuid4()),
        user_id=current_user.id,
        generation_id=generation.id,
        topic=topic,
        hooks_json=json.dumps(hooks),
    )
    db.add(hook_set)
    await db.commit()
    await db.refresh(hook_set)
    return _hook_set_response(hook_set)


@router.get("/hooks/{hook_set_id}")
async def get_hooks(
    hook_set_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Fetch a stored hook set, including its picked hook (if any)."""
    hook_set = await _load_hook_set(db, hook_set_id, current_user.id)
    return _hook_set_response(hook_set)


@router.post("/hooks/{hook_set_id}/pick")
async def pick_hook(
    hook_set_id: str,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Pick a hook — and optionally edit its text first.

    Body: ``{"picked_hook_idx": int, "edited_text": str | null}``.
    An edit replaces that hook's text, re-scores it with the same
    rubric, and marks ``why_it_works`` as a user edit; the pick is
    then recorded. The picked hook flows into the script planner
    (Gate 2).
    """
    hook_set = await _load_hook_set(db, hook_set_id, current_user.id)
    hooks = json.loads(hook_set.hooks_json or "[]")
    try:
        idx = int(payload.get("picked_hook_idx"))
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="picked_hook_idx must be an integer"
        ) from None
    if not 0 <= idx < len(hooks):
        raise HTTPException(
            status_code=400,
            detail=f"picked_hook_idx must be between 0 and {len(hooks) - 1}",
        )

    edited_text = payload.get("edited_text")
    if edited_text is not None:
        edited_text = str(edited_text).strip()
        if not edited_text:
            raise HTTPException(
                status_code=400, detail="edited_text cannot be empty"
            )
        hooks[idx]["text"] = edited_text
        hooks[idx]["why_it_works"] = "Edited by the user."
        hooks[idx]["scores"] = score_hook(edited_text).as_dict()
        hook_set.hooks_json = json.dumps(hooks)

    hook_set.picked_hook_idx = idx
    await db.commit()
    await db.refresh(hook_set)
    return _hook_set_response(hook_set)


# ── Gate 2 — script + retention planner ─────────────────────────────────────

def _script_response(
    plan: dict, *, dry_run: bool, generation_id: int | None
) -> dict:
    """Public shape of a script plan. ``dry_run`` is derived, not
    stored: a dry-run plan has no Generation anchor and wrote no
    ledger row — same convention as the hooks endpoints."""
    return {**plan, "dry_run": dry_run, "generation_id": generation_id}


async def _resolve_hook_text(
    payload: dict, db: AsyncSession, user_id: int
) -> str:
    """The hook the script opens with: an explicit ``hook_text`` wins;
    otherwise the picked hook of ``hook_set_id`` (a payload
    ``picked_hook_idx`` overrides the set's stored pick)."""
    hook_text = str(payload.get("hook_text") or "").strip()
    if hook_text:
        return hook_text
    hook_set_id = payload.get("hook_set_id")
    if not hook_set_id:
        raise HTTPException(
            status_code=400,
            detail="hook_text or hook_set_id is required — pick a hook first",
        )
    hook_set = await _load_hook_set(db, str(hook_set_id), user_id)
    hooks = json.loads(hook_set.hooks_json or "[]")
    idx = payload.get("picked_hook_idx", hook_set.picked_hook_idx)
    if idx is None:
        raise HTTPException(
            status_code=400,
            detail="No hook picked in this hook set — pick a hook first",
        )
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="picked_hook_idx must be an integer"
        ) from None
    if not 0 <= idx < len(hooks):
        raise HTTPException(
            status_code=400,
            detail=f"picked_hook_idx must be between 0 and {len(hooks) - 1}",
        )
    return str(hooks[idx].get("text") or "").strip()


@router.post("/script")
@limiter.limit(SCRIPT_RATE_LIMIT)
async def create_script(
    request: Request,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Plan a script for one topic + picked hook.

    Body: ``{"topic": str, "hook_text": str | null,
    "hook_set_id": str | null, "picked_hook_idx": int | null,
    "script_seed": str | null, "target_seconds": int,
    "format": str, "dry_run": bool}``. ``dry_run`` is honoured only
    when the env brake is off — when ``VIDEO_GENERATION_DRY_RUN`` is
    on (the default), the request is a dry run regardless.

    Dry-run returns the local template script with ZERO Claude calls.
    Live makes ONE Haiku call, ledgered as provider="anthropic", and
    the plan reports every trim/extend adjustment it made.
    """
    topic = str(payload.get("topic") or "").strip()
    if not topic:
        raise HTTPException(status_code=400, detail="Topic cannot be empty")
    if len(topic) > MAX_TOPIC_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Topic must be {MAX_TOPIC_LENGTH} characters or less.",
        )
    format_name = str(payload.get("format") or DEFAULT_FORMAT).strip()
    try:
        format_cfg = load_format(format_name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        target_seconds = int(
            payload.get("target_seconds", DEFAULT_TARGET_SECONDS)
        )
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="target_seconds must be an integer"
        ) from None
    if not 5 <= target_seconds <= 180:
        raise HTTPException(
            status_code=400,
            detail="target_seconds must be between 5 and 180",
        )
    script_seed = payload.get("script_seed")
    if script_seed is not None:
        script_seed = str(script_seed)
    hook_text = await _resolve_hook_text(payload, db, current_user.id)

    dry_run = bool(payload.get("dry_run")) or is_dry_run_enabled()
    if dry_run:
        beats = generate_dry_run_script(topic, hook_text, format_cfg)
        plan = build_plan(topic, hook_text, beats, format_cfg, target_seconds)
        return _script_response(plan, dry_run=True, generation_id=None)

    # Live path: ONE Haiku call. Parse BEFORE any DB write, so a
    # malformed model response fails visibly (400) with no partial
    # write — no Generation anchor, no ledger row.
    prompt = build_script_prompt(
        topic, hook_text, format_cfg, script_seed, target_seconds
    )
    planned_tokens, planned_usd = script_planned_cost_usd(prompt)
    try:
        beats, usage = await generate_script_with_claude(
            topic, hook_text, format_cfg, script_seed, target_seconds
        )
    except ScriptParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ScriptGenerationError as exc:
        if "not configured" in str(exc):
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    actual_usd = anthropic_cost_usd(
        usage["input_tokens"], usage["output_tokens"]
    )
    generation = Generation(
        user_id=current_user.id,
        input_type="text",
        input_content=topic,
        topic=topic,
        status="success",
    )
    db.add(generation)
    await db.flush()  # id needed for the ledger row
    await record_costs(
        db,
        generation=generation,
        provider="anthropic",
        resource=f"script planner: {format_cfg.get('name', format_name)}",
        credits_planned=float(planned_tokens),
        cost_usd_planned=planned_usd,
        credits_actual=float(
            usage["input_tokens"] + usage["output_tokens"]
        ),
        cost_usd_actual=actual_usd,
    )
    plan = build_plan(topic, hook_text, beats, format_cfg, target_seconds)
    await db.commit()
    return _script_response(
        plan, dry_run=False, generation_id=generation.id
    )


# ── Gate 2 — TTS calibration ────────────────────────────────────────────────

@router.get("/tts-calibration")
async def get_tts_calibration(
    current_user: User = Depends(require_full_access_user),
):
    """Current TTS calibration constants + provenance, including the
    ``measured`` flag — the honesty marker for every duration estimate
    the planner produces. Top-level fields are the Edge set (backward
    compatible); ``providers`` carries every provider's set."""
    return {**get_calibration(), "providers": get_all_calibrations()}


def _remeasure_calibration(voice: str | None) -> dict:
    """Run the corpus end to end (sync: Edge TTS + ffprobe + file
    write) and reload the constants module so the running process
    uses the new values. Returns {"old": ..., "new": ...}. Raises on
    the first failure — the constants file is untouched in that case.
    Separated from the route so tests can patch it without touching
    the real constants file."""
    import scripts.calibrate_tts as calibrate_tts
    from utils import tts_calibration

    old = get_calibration()
    result = calibrate_tts.run_calibration(voice=voice)
    calibrate_tts.write_constants(result)
    importlib.reload(tts_calibration)
    new = get_calibration()
    logger.info(
        "TTS calibration re-measured: old=%s new=%s",
        {k: old[k] for k in ("wpm_median", "chars_per_sec", "voice", "measured_at")},
        {k: new[k] for k in ("wpm_median", "chars_per_sec", "voice", "measured_at")},
    )
    return {"old": old, "new": new}


@router.post("/tts-calibration")
@limiter.limit(TTS_CALIBRATION_RATE_LIMIT)
async def remeasure_tts_calibration(
    request: Request,
    payload: dict,
    current_user: User = Depends(require_full_access_user),
):
    """Re-run the Appendix C corpus against the Edge TTS voice and
    update the constants (plan Appendix C step 6). Body:
    ``{"voice": str | null}`` (default: EDGE_TTS_VOICE or
    en-US-GuyNeural). Logs old vs new and returns both.

    The synthesis runs in a worker thread (blocking Edge TTS +
    ffprobe). If the voice is unreachable, this returns 502 and the
    constants are left exactly as they were — never edited by hand,
    never half-updated.
    """
    voice = payload.get("voice")
    voice = str(voice).strip() if voice else None
    try:
        outcome = await asyncio.to_thread(_remeasure_calibration, voice)
    except Exception as exc:  # noqa: BLE001 — fail visibly, change nothing
        logger.warning("TTS calibration re-measurement failed: %s", exc)
        raise HTTPException(
            status_code=502,
            detail=f"TTS calibration failed (constants unchanged): {exc}",
        ) from exc
    return outcome


# ── Gate 3 — Story Analyzer / Visual Director / Evidence Director ──────────
# Composition order (plan §Gate 3): topic → hooks (Gate 1) → script
# planner (Gate 2) → Story Analyzer → Visual Director → Evidence
# Director → Shot Plan draft (Gate 4). The ShotPlan/ShotScene tables
# do NOT exist yet (Gate 4 creates them), so this gate returns
# story_json / evidence_json in the API responses and creates NO
# persistence layer — the draft is returned, not stored.

def _validate_sources(payload: dict) -> list[str]:
    """Supplied sources: an optional list of short strings. Anything
    else is a 400 — a source is a citation the user supplied, and a
    malformed one must fail visibly rather than be silently dropped."""
    sources = payload.get("sources")
    if sources is None:
        return []
    if not isinstance(sources, list) or any(
        not isinstance(s, str) or not s.strip() for s in sources
    ):
        raise HTTPException(
            status_code=400,
            detail="sources must be a list of non-empty strings",
        )
    if len(sources) > 10:
        raise HTTPException(
            status_code=400, detail="At most 10 sources may be supplied"
        )
    cleaned = [str(s).strip() for s in sources]
    if any(len(s) > 500 for s in cleaned):
        raise HTTPException(
            status_code=400,
            detail="Each source must be 500 characters or less",
        )
    return cleaned


def _validate_beats(payload: dict) -> list[dict]:
    """Beats for the per-step story endpoint: a non-empty list of
    ``{"role": str, "text": str}`` with non-empty text. A beat with no
    text is a 400 — the analyzer extracts claims from script text,
    and empty text would silently produce an empty story."""
    beats = payload.get("beats")
    if not isinstance(beats, list) or not beats:
        raise HTTPException(
            status_code=400, detail="beats must be a non-empty list"
        )
    cleaned: list[dict] = []
    for idx, beat in enumerate(beats):
        if not isinstance(beat, dict):
            raise HTTPException(
                status_code=400, detail=f"Beat {idx + 1} is not an object"
            )
        text = str(beat.get("text") or "").strip()
        if not text:
            raise HTTPException(
                status_code=400, detail=f"Beat {idx + 1} has no text"
            )
        cleaned.append(
            {"role": str(beat.get("role") or ""), "text": text}
        )
    return cleaned


def _validate_topic(payload: dict) -> str:
    topic = str(payload.get("topic") or "").strip()
    if not topic:
        raise HTTPException(status_code=400, detail="Topic cannot be empty")
    if len(topic) > MAX_TOPIC_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Topic must be {MAX_TOPIC_LENGTH} characters or less.",
        )
    return topic


def _pick_best_hook(hooks: list[dict]) -> tuple[int, dict]:
    """Auto-pick for the chain: the highest rubric total; ties go to
    the earliest hook (deterministic). The user can still pick a
    different hook via /hooks/{id}/pick and re-run the chain with
    hook_set_id."""
    best_idx, best_total = 0, -1
    for idx, hook in enumerate(hooks or []):
        total = int((hook.get("scores") or {}).get("total", 0) or 0)
        if total > best_total:
            best_idx, best_total = idx, total
    return best_idx, hooks[best_idx]


@router.post("/story")
@limiter.limit(STORY_RATE_LIMIT)
async def create_story(
    request: Request,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Analyse one script into a story object (per-step debugging
    endpoint for the chain).

    Body: ``{"topic": str, "hook_text": str, "beats": [{role, text}],
    "sources": [str], "dry_run": bool}``. Dry-run returns the template
    story with ZERO Claude calls. Live makes ONE Haiku call, ledgered
    as provider="anthropic"; a parse failure is a 400 with nothing
    written.
    """
    topic = _validate_topic(payload)
    hook_text = str(payload.get("hook_text") or "").strip()
    if not hook_text:
        raise HTTPException(status_code=400, detail="hook_text is required")
    beats = _validate_beats(payload)
    sources = _validate_sources(payload)

    dry_run = bool(payload.get("dry_run")) or is_dry_run_enabled()
    if dry_run:
        story = generate_dry_run_story(topic, hook_text, beats, sources)
        return {**story, "dry_run": True, "generation_id": None}

    # Live path: ONE Haiku call. Parse BEFORE any DB write, so a
    # malformed model response fails visibly (400) with no partial
    # write — no Generation anchor, no ledger row.
    prompt = build_story_prompt(topic, hook_text, beats, sources)
    planned_tokens, planned_usd = story_planned_cost_usd(prompt)
    try:
        story, usage = await analyze_story_with_claude(
            topic, hook_text, beats, sources
        )
    except StoryParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except StoryGenerationError as exc:
        if "not configured" in str(exc):
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    actual_usd = anthropic_cost_usd(
        usage["input_tokens"], usage["output_tokens"]
    )
    generation = Generation(
        user_id=current_user.id,
        input_type="text",
        input_content=topic,
        topic=topic,
        status="success",
    )
    db.add(generation)
    await db.flush()  # id needed for the ledger row
    await record_costs(
        db,
        generation=generation,
        provider="anthropic",
        resource="story analyzer",
        credits_planned=float(planned_tokens),
        cost_usd_planned=planned_usd,
        credits_actual=float(
            usage["input_tokens"] + usage["output_tokens"]
        ),
        cost_usd_actual=actual_usd,
    )
    await db.commit()
    return {**story, "dry_run": False, "generation_id": generation.id}


@router.post("/visual")
async def create_visual(
    payload: dict,
    current_user: User = Depends(require_full_access_user),
):
    """Direct the visuals for a story (per-step debugging endpoint).

    Body: ``{"story": {...}, "beats": [{role, text}],
    "total_seconds": float, "topic": str}``. Pure function — no
    Claude call, no ledger row, no rate limit. Returns the directed
    scenes + continuity notes (the Shot Plan draft's visual layer).
    """
    topic = _validate_topic(payload)
    story = payload.get("story")
    if not isinstance(story, dict) or not story:
        raise HTTPException(
            status_code=400, detail="story must be a non-empty object"
        )
    beats = _validate_beats(payload)
    try:
        total_seconds = float(payload.get("total_seconds", 0) or 0)
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="total_seconds must be a number"
        ) from None
    if total_seconds <= 0:
        total_seconds = float(
            story.get("duration_estimate")
            or sum(
                float(b.get("measured_seconds_estimate", 0) or 0)
                for b in beats
            )
            or DEFAULT_TARGET_SECONDS
        )
    return build_shot_plan(story, beats, total_seconds, topic)


@router.post("/evidence")
async def create_evidence(
    payload: dict,
    current_user: User = Depends(require_full_access_user),
):
    """Direct the evidence for a claim list (per-step debugging
    endpoint).

    Body: ``{"claims": [{text, type, source, status, ...}],
    "sources": [str]}``. Pure function — no Claude call, no web
    browsing, no ledger row, no rate limit. Every claim is returned
    with its verdict; none is ever cut, and none ever gains a source
    it did not arrive with.
    """
    claims = payload.get("claims")
    if not isinstance(claims, list):
        raise HTTPException(
            status_code=400, detail="claims must be a list"
        )
    sources = _validate_sources(payload)
    return {"evidence": direct_evidence(claims, sources)}


def _parse_routing_options(payload: dict) -> tuple[float, Any]:
    """Validate the Asset Router options on a /plan or /route body.

    ``budget_credits`` (float >= 0, default 0.0) is the Runway credit
    budget the router may commit to hero scenes; ``hero_scenes``
    (list of scene idx, default none) / ``hero`` (true = all scenes)
    marks the scenes the user approved for Runway-hero use. Hero is
    never selected without BOTH a budget and an approval — a missing
    option is a 400 only when it is present but malformed, never a
    silent default to hero.
    """
    budget_raw = payload.get("budget_credits", 0.0)
    if isinstance(budget_raw, bool) or not isinstance(
        budget_raw, (int, float)
    ):
        raise HTTPException(
            status_code=400,
            detail="budget_credits must be a number",
        )
    budget = float(budget_raw)
    if budget < 0:
        raise HTTPException(
            status_code=400, detail="budget_credits cannot be negative"
        )
    if payload.get("hero") is True:
        return budget, {"hero": True}
    hero_scenes = payload.get("hero_scenes")
    if hero_scenes is None:
        return budget, None
    if not isinstance(hero_scenes, list) or any(
        isinstance(i, bool) or not isinstance(i, int) for i in hero_scenes
    ):
        raise HTTPException(
            status_code=400,
            detail="hero_scenes must be a list of scene indexes",
        )
    return budget, set(hero_scenes)


MAX_THUMBNAIL_TEXT_LENGTH = 80
TTS_PROVIDERS = ("free", "elevenlabs")
MOTION_ENGINES = ("ffmpeg", "remotion")  # task #140


def _parse_form_options(payload: dict) -> dict:
    """Validate the optional form options on POST /plan (issue #145).

    Runs BEFORE any Claude spend: a malformed option is a 400 and
    nothing is persisted. Returns the resolved options (only the keys
    the caller sent, plus the preset's resolved ``style_preset`` key).
    """
    opts: dict = {}
    for key in ("niche", "thumbnail_text", "voice_id"):
        raw = payload.get(key)
        if raw is None:
            continue
        if not isinstance(raw, str):
            raise HTTPException(
                status_code=400, detail=f"{key} must be a string"
            )
        raw = raw.strip()
        if key == "thumbnail_text" and len(raw) > MAX_THUMBNAIL_TEXT_LENGTH:
            raise HTTPException(
                status_code=400,
                detail=(
                    "thumbnail_text must be "
                    f"{MAX_THUMBNAIL_TEXT_LENGTH} characters or less"
                ),
            )
        if key == "voice_id" and len(raw) > 100:
            raise HTTPException(
                status_code=400,
                detail="voice_id must be 100 characters or less",
            )
        if raw:
            opts[key] = raw
    provider = payload.get("tts_provider")
    if provider is not None and provider != "":
        if provider not in TTS_PROVIDERS:
            raise HTTPException(
                status_code=400,
                detail=(
                    "tts_provider must be one of "
                    f"{', '.join(TTS_PROVIDERS)}"
                ),
            )
        opts["tts_provider"] = provider
    if payload.get("style_preset") not in (None, ""):
        try:
            opts["style_preset"] = resolve_style_preset(
                payload.get("style_preset")
            )["key"]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if payload.get("voice_preset") not in (None, ""):
        try:
            opts["voice_preset"] = resolve_voice_preset(
                payload.get("voice_preset")
            )["key"]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    hook_clip = payload.get("ai_hook_clip")
    if hook_clip is not None:
        if not isinstance(hook_clip, bool):
            raise HTTPException(
                status_code=400, detail="ai_hook_clip must be a boolean"
            )
        opts["ai_hook_clip"] = hook_clip
    motion_engine = payload.get("motion_engine")
    if motion_engine is not None:
        if motion_engine not in MOTION_ENGINES:
            raise HTTPException(
                status_code=400,
                detail=f"motion_engine must be one of {', '.join(MOTION_ENGINES)}",
            )
        opts["motion_engine"] = motion_engine
    return opts


def _plan_form_options(plan) -> dict:
    """Form options stored with a plan ({} for plans without any)."""
    try:
        story = json.loads(plan.story_json or "null")
    except (TypeError, ValueError):
        return {}
    opts = story.get("form_options") if isinstance(story, dict) else None
    return opts if isinstance(opts, dict) else {}


_HOOK_SATISFIED_SOURCES = ("user-upload", "runway")


def compute_hook_status(
    form_options: dict | None, scene0_source, scene0_idx: int = 0
) -> dict:
    """Issue #143: is the requested AI hook clip actually on the hook
    scene (the first scene)?

    ``satisfied`` only when the first scene is a supplied clip
    (``user-upload``) or a Runway clip. Pure — callers pass the stored
    form options and the first scene's ``asset_source`` / ``idx``.
    Note real plans number scenes from 1 (build_scene_plan), so the
    hook scene is the first by idx order, not literally ``idx == 0``.
    """
    requested = bool((form_options or {}).get("ai_hook_clip"))
    return {
        "requested": requested,
        "scene_idx": scene0_idx,
        "scene_source": scene0_source,
        "satisfied": scene0_source in _HOOK_SATISFIED_SOURCES,
    }


def _plan_hook_status(plan, scenes) -> dict:
    first = min(scenes, key=lambda s: s.idx, default=None)
    return compute_hook_status(
        _plan_form_options(plan),
        first.asset_source if first else None,
        first.idx if first else 0,
    )


def _plan_caption_style(plan) -> str:
    """The caption style stored with a plan (default preset for plans
    created before #142)."""
    try:
        story = json.loads(plan.story_json or "null")
    except (TypeError, ValueError):
        story = None
    raw = story.get("caption_style") if isinstance(story, dict) else None
    try:
        return resolve_caption_style(raw)
    except ValueError:
        return DEFAULT_CAPTION_STYLE


@router.get("/caption-styles")
async def get_caption_styles(
    current_user: User = Depends(require_full_access_user),
):
    """Caption style presets for the form selector (chair-stand first)."""
    return {"default": DEFAULT_CAPTION_STYLE, "styles": list_caption_styles()}


@router.get("/style-presets")
async def get_style_presets(
    current_user: User = Depends(require_full_access_user),
):
    """Style presets for the form selector (chair-stand first)."""
    return {
        "default": DEFAULT_STYLE_PRESET,
        "presets": list_style_presets(),
    }


@router.get("/voice-presets")
async def get_voice_presets(
    current_user: User = Depends(require_full_access_user),
):
    """Voice-style presets for the form selector (#152). There is no
    default preset: picking none keeps the Voiceover settings."""
    return {"default": None, "presets": list_voice_presets()}


@router.post("/plan")
@limiter.limit(PLAN_RATE_LIMIT)
async def create_plan(
    request: Request,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Run the full Gate 3 chain for one topic.

    Body: ``{"topic": str, "hook_text": str | null,
    "hook_set_id": str | null, "picked_hook_idx": int | null,
    "script_seed": str | null, "target_seconds": int,
    "format": str, "sources": [str], "dry_run": bool}``.

    Dry-run runs the chain on the local template script with ZERO
    Claude calls (hooks + script + story all templated). Live makes
    THREE Haiku calls (hooks, script, story), each ledgered as
    provider="anthropic" against one shared Generation anchor, and
    the visual + evidence steps are pure. A parse failure at ANY step
    is a 400 with NOTHING written — no Generation, no ledger row.

    Response: hooks + picked hook, script plan, story, directed
    scenes + continuity notes, evidence, and the Shot Plan draft
    (``story_json`` / ``evidence_json`` — Gate 4 PERSISTS the draft
    to the shot_plans / shot_scenes tables, so GET /shot-plan/{id}
    returns it; ``shot_plan_id`` is in the response). Gate 5 routes
    every directed scene before persisting (``routing_warnings`` in
    the response): scenes are stored matched or fallback-proposed,
    never silently substituted.
    """
    topic = _validate_topic(payload)
    # Issue #145: optional form options, validated BEFORE any Claude
    # spend. A preset supplies format / caption style only when the
    # caller did not send them explicitly.
    form_options = _parse_form_options(payload)
    preset = (
        resolve_style_preset(form_options["style_preset"])
        if "style_preset" in form_options else None
    )
    format_name = str(
        payload.get("format")
        or (preset["format"] if preset else DEFAULT_FORMAT)
    ).strip()
    try:
        format_cfg = load_format(format_name)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        target_seconds = int(
            payload.get("target_seconds", DEFAULT_TARGET_SECONDS)
        )
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=400, detail="target_seconds must be an integer"
        ) from None
    if not 5 <= target_seconds <= 180:
        raise HTTPException(
            status_code=400,
            detail="target_seconds must be between 5 and 180",
        )
    script_seed = payload.get("script_seed")
    if script_seed is not None:
        script_seed = str(script_seed)
    sources = _validate_sources(payload)
    # Issue #142: caption style preset chosen on the form. Validated
    # here (400 on an unknown key, before any Claude spend); stored on
    # the plan and read by the render worker, so it reaches the burned
    # captions.
    try:
        caption_style = resolve_caption_style(
            payload.get("caption_style")
            or (preset["caption_style"] if preset else None)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Gate 5: validate the router options BEFORE any Claude call is
    # spent — a malformed budget / hero list is a 400, not a wasted
    # chain run.
    # Issue #145: the AI hook clip marks the hook scene as the hero
    # candidate when no hero option was sent. Budget is untouched
    # (default 0), so the router still needs a budget + approval
    # before any spend. Issue #143: real plans number scenes from 1,
    # so the approval is re-pointed at the actual first scene idx
    # once the shot plan exists (below, before routing).
    routing_payload = payload
    hook_checkbox_approval = (
        bool(form_options.get("ai_hook_clip"))
        and payload.get("hero") is not True
        and payload.get("hero_scenes") is None
    )
    if hook_checkbox_approval:
        routing_payload = {**payload, "hero_scenes": [0]}
    routing_budget, routing_approvals = _parse_routing_options(
        routing_payload
    )

    dry_run = bool(payload.get("dry_run")) or is_dry_run_enabled()

    # ── Step 1: the hook (explicit text > stored pick > generate) ───
    hook_text = str(payload.get("hook_text") or "").strip()
    hooks: list[dict] | None = None
    picked_hook_idx: int | None = None
    ledger: list[dict] = []  # (resource, planned tokens/usd, usage)
    if hook_text:
        picked_hook_idx = None
    elif payload.get("hook_set_id"):
        hook_text = await _resolve_hook_text(payload, db, current_user.id)
    elif dry_run:
        hooks = generate_dry_run_hooks(topic)
        picked_hook_idx, picked = _pick_best_hook(hooks)
        hook_text = str(picked.get("text") or "").strip()
    else:
        prompt = build_hook_prompt(topic)
        planned_tokens, planned_usd = planned_cost_usd(prompt)
        try:
            hooks, usage = await generate_hooks_with_claude(topic)
        except HookParseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except HookGenerationError as exc:
            if "not configured" in str(exc):
                raise HTTPException(
                    status_code=500, detail=str(exc)
                ) from exc
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        ledger.append(
            {
                "resource": "chain: hooks",
                "planned_tokens": planned_tokens,
                "planned_usd": planned_usd,
                "usage": usage,
            }
        )
        picked_hook_idx, picked = _pick_best_hook(hooks)
        hook_text = str(picked.get("text") or "").strip()

    # ── Step 2: the script ──────────────────────────────────────────
    if dry_run:
        raw_beats = generate_dry_run_script(topic, hook_text, format_cfg)
    else:
        prompt = build_script_prompt(
            topic, hook_text, format_cfg, script_seed, target_seconds
        )
        planned_tokens, planned_usd = script_planned_cost_usd(prompt)
        try:
            raw_beats, usage = await generate_script_with_claude(
                topic, hook_text, format_cfg, script_seed, target_seconds
            )
        except ScriptParseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ScriptGenerationError as exc:
            if "not configured" in str(exc):
                raise HTTPException(
                    status_code=500, detail=str(exc)
                ) from exc
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        ledger.append(
            {
                "resource": "chain: script",
                "planned_tokens": planned_tokens,
                "planned_usd": planned_usd,
                "usage": usage,
            }
        )
    script_plan = build_plan(
        topic, hook_text, raw_beats, format_cfg, target_seconds
    )
    plan_beats = script_plan["beats"]

    # ── Step 3: the story ───────────────────────────────────────────
    if dry_run:
        story = generate_dry_run_story(
            topic, hook_text, plan_beats, sources
        )
    else:
        prompt = build_story_prompt(topic, hook_text, plan_beats, sources)
        planned_tokens, planned_usd = story_planned_cost_usd(prompt)
        try:
            story, usage = await analyze_story_with_claude(
                topic, hook_text, plan_beats, sources
            )
        except StoryParseError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except StoryGenerationError as exc:
            if "not configured" in str(exc):
                raise HTTPException(
                    status_code=500, detail=str(exc)
                ) from exc
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        ledger.append(
            {
                "resource": "chain: story analysis",
                "planned_tokens": planned_tokens,
                "planned_usd": planned_usd,
                "usage": usage,
            }
        )

    # ── Steps 4–5: visuals + evidence (pure — no provider calls) ────
    shot_plan = build_shot_plan(
        story, plan_beats, script_plan["total_seconds"], topic
    )
    evidence = direct_evidence(story.get("claims") or [], sources)

    # ── Gate 5: route every directed scene ───────────────────────────
    # Routing runs BEFORE the draft is persisted, so scenes are
    # created already routed (matched / fallback-proposed) — never
    # left "unmatched" with a silent substitution. Dry-run routing
    # spends $0 and makes no provider call (no stock search, no
    # hero); live routing searches stock and may select an approved
    # hero scene within the stated budget.
    # Gate 5, Phase 3: the plan id is generated BEFORE routing so
    # route-time SDXL plates land in generated_videos/<plan_id>/
    # (the run_id the plan names) instead of an anonymous staging
    # directory.
    plan_id = str(uuid.uuid4())
    if hook_checkbox_approval and shot_plan["scenes"]:
        # #143: approve the real first scene (idx is 1-based in real
        # plans), not a literal 0 that matches nothing.
        routing_approvals = {int(shot_plan["scenes"][0].get("idx", 0))}
    routing_results, routing_warnings = await route_plan(
        shot_plan["scenes"],
        budget=routing_budget,
        approvals=routing_approvals,
        dry_run=dry_run,
        run_id=plan_id,
    )
    routing_by_idx = {
        int(scene.get("idx", 0)): result
        for scene, result in zip(shot_plan["scenes"], routing_results)
    }

    # ── Ledger (live only): one Generation anchor, one row per call ──
    generation_id: int | None = None
    if not dry_run:
        generation = Generation(
            user_id=current_user.id,
            input_type="text",
            input_content=topic,
            topic=topic,
            status="success",
        )
        db.add(generation)
        await db.flush()  # id needed for the ledger rows
        for entry in ledger:
            usage = entry["usage"]
            await record_costs(
                db,
                generation=generation,
                provider="anthropic",
                resource=entry["resource"],
                credits_planned=float(entry["planned_tokens"]),
                cost_usd_planned=entry["planned_usd"],
                credits_actual=float(
                    usage["input_tokens"] + usage["output_tokens"]
                ),
                cost_usd_actual=anthropic_cost_usd(
                    usage["input_tokens"], usage["output_tokens"]
                ),
            )
        generation_id = generation.id
    # ── Gate 4: persist the Shot Plan draft ───────────────────────
    # The draft is stored (story_json / evidence_json on the row, one
    # ShotScene per directed scene) in the SAME commit as the ledger
    # rows, so a chain run never returns a plan id it did not store.
    # Gate 5: the scenes are created already routed (``routing``) —
    # matched with a real asset_ref, or fallback-proposed with its
    # reason and asset_ref None. Nothing is left "unmatched" with a
    # silent substitution.
    shot_plan_row = await _persist_shot_plan(
        db,
        user_id=current_user.id,
        topic=topic,
        format_name=format_cfg.get("name", format_name),
        hook_id=(
            str(payload.get("hook_set_id"))
            if payload.get("hook_set_id")
            else None
        ),
        generation_id=generation_id,
        story=(
            {
                **story,
                "caption_style": caption_style,
                **({"form_options": form_options} if form_options else {}),
            }
            if isinstance(story, dict) else story
        ),
        evidence=evidence,
        directed_scenes=shot_plan["scenes"],
        planned_duration_s=float(script_plan["total_seconds"]),
        routing=routing_by_idx,
        plan_id=plan_id,
    )
    # ── Gate 5: record the routing decisions ──────────────────────
    # Every fallback proposal gets a job_events row (the audit trail
    # for the explicit-fallback rule); every hero selection is
    # ledgered as a planned Runway cost against the Generation anchor
    # (actuals land at render, Gate 6 — the cost.py rollup treats a
    # planned-only row as "not yet known", never as spent). Dry-run
    # plans have no Generation anchor, so there is nothing to ledger.
    persisted_scenes = await _load_plan_scenes(db, shot_plan_row.id)
    for scene_row in persisted_scenes:
        result = routing_by_idx.get(int(scene_row.idx))
        if result is None:
            continue
        if result["asset_status"] == "fallback-proposed":
            await record_job_event(
                db,
                job_id=shot_plan_row.id,
                stage="asset-router",
                status="fallback-proposed",
                detail=(
                    f"scene {scene_row.id} (idx {scene_row.idx}) "
                    f"fallback proposed: {result['reason']}"
                ),
            )
        elif result["asset_source"] == "local-image" and not dry_run:
            # Gate 5, Phase 3: the seed is in the filename AND in
            # job_events, so the plate can be regenerated exactly.
            await record_local_image_event(
                db,
                job_id=shot_plan_row.id,
                scene_idx=int(scene_row.idx),
                image_path=str(result["asset_ref"]),
                seed=result.get("seed"),
            )
        elif result["asset_source"] == "local-video" and not dry_run:
            # Gate 8, Phase 3: the seed is in the filename AND in
            # job_events, so the clip can be regenerated exactly.
            await record_local_video_event(
                db,
                job_id=shot_plan_row.id,
                scene_idx=int(scene_row.idx),
                clip_path=str(result["asset_ref"]),
                seed=result.get("seed"),
            )
        elif result["asset_source"] == "runway" and not dry_run:
            await record_costs(
                db,
                generation=generation,
                provider="runway",
                resource=(
                    f"asset-router: hero scene {scene_row.idx} "
                    f"({result['runway_model']})"
                ),
                credits_planned=float(result["credits_cost"] or 0.0),
                cost_usd_planned=runway_cost_usd(
                    float(result["credits_cost"] or 0.0)
                ),
            )
    await db.commit()

    return {
        "topic": topic,
        "hook_text": hook_text,
        "format": format_cfg.get("name", format_name),
        "caption_style": caption_style,
        "form_options": form_options,
        "target_seconds": target_seconds,
        "hooks": hooks,
        "picked_hook_idx": picked_hook_idx,
        "script": script_plan,
        "story": story,
        "shot_plan": shot_plan,
        "evidence": evidence,
        "shot_plan_draft": {
            "story_json": story,
            "evidence_json": evidence,
        },
        "shot_plan_id": shot_plan_row.id,
        "dry_run": dry_run,
        "generation_id": generation_id,
        "routing_warnings": routing_warnings,
    }


# ── Gate 4 — Editable Shot Plan (tables + API) ───────────────────────────────
# The plan becomes a durable, editable object: ShotPlan + ShotScene
# rows, a GET/PUT API, and per-scene edit / reorder / fallback
# approval. This is the human approval gate for the creative layer —
# nothing renders from a Shot Plan the user has not approved.
#
# Approval rule (server-enforced, never a UI convention): approve
# returns 400 listing the blocking scenes unless EVERY scene has
# asset_status != "unmatched" AND != "fallback-proposed" — i.e. every
# fallback is approved or the scene was edited to a matched asset.
# The Asset Router that PROPOSES fallbacks is Gate 5 (utils/
# asset_router.py, wired into POST /plan and POST .../route); this
# gate implements the approval endpoint and the state transition, and
# a scene can reach "fallback-proposed" via a direct write for now.
#
# Render (closes the Phase 1 idempotency gap for the new flow): the
# plan must be status "approved" AND the request must carry an
# Idempotency-Key header. A double-submit with the same key returns
# the original job — one BatchJob, one set of cost records. The job
# is created through the existing batch path (create_batch_row, the
# POST /api/video/batch internals), not a parallel worker. The
# approval check runs BEFORE any job is created (the Phase 1
# slot-before-TTS rule — no TTS or stock spend has happened by then).
# Gate 4 creates the durable job (BatchJob + Generation, plan
# mirrored into the Generation's legacy JSON columns, plan status
# "rendering"); Gate 6 wires the shot-plan-aware worker
# (utils/shot_plan_render.py) that ASSEMBLES the video from these
# scenes — it runs as a FastAPI BackgroundTasks task after this
# endpoint returns, so no render slot is acquired or held here.

# Full enum, incl. local-image / local-video (the UI already offers
# them) and the user-upload tier (issue #138).
ASSET_SOURCES = _ALL_ASSET_SOURCES
# asset_status values that BLOCK plan-level approval. An uploaded clip
# stays "upload-pending" until the user approves it per scene.
BLOCKING_ASSET_STATUSES = ("unmatched", "fallback-proposed", _UPLOAD_PENDING)
# A plan in flight cannot be edited or re-approved.
EDITABLE_PLAN_STATUSES = ("draft", "approved", "failed", "done")


def _scene_response(scene: ShotScene) -> dict:
    """Public shape of one ShotScene row."""
    return {
        "id": scene.id,
        "shot_plan_id": scene.shot_plan_id,
        "idx": scene.idx,
        "start_s": scene.start_s,
        "end_s": scene.end_s,
        "part": scene.part,
        "narration_text": scene.narration_text,
        "on_screen_text": scene.on_screen_text,
        "visual_description": scene.visual_description,
        "keywords": json.loads(scene.keywords or "[]"),
        "energy": scene.energy,
        "asset_source": scene.asset_source,
        "asset_ref": scene.asset_ref,
        "asset_status": scene.asset_status,
        "fallback_reason": scene.fallback_reason,
        "visual_score": scene.visual_score,
        "credits_cost": scene.credits_cost,
        "approved": bool(scene.approved),
        "user_edited": bool(scene.user_edited),
    }


def _shot_plan_response(plan: ShotPlan, scenes: list[ShotScene]) -> dict:
    """Public shape of a ShotPlan row + its scenes (ordered by idx).

    ``routing_warnings`` is derived from the stored scenes (the
    motion-plate cap, Gate 5) — pure, no provider calls.
    """
    return {
        "id": plan.id,
        "generation_id": plan.generation_id,
        "user_id": plan.user_id,
        "topic": plan.topic,
        "format": plan.format,
        "status": plan.status,
        "hook_id": plan.hook_id,
        "story_json": json.loads(plan.story_json or "null"),
        "evidence_json": json.loads(plan.evidence_json or "null"),
        "planned_duration_s": plan.planned_duration_s,
        "measured_duration_s": plan.measured_duration_s,
        "routing_warnings": plan_routing_warnings(scenes),
        "hook_status": _plan_hook_status(plan, scenes),
        "created_at": (
            plan.created_at.isoformat()
            if plan.created_at is not None
            else None
        ),
        "updated_at": (
            plan.updated_at.isoformat()
            if plan.updated_at is not None
            else None
        ),
        "scenes": [_scene_response(s) for s in scenes],
    }


async def _load_shot_plan(
    db: AsyncSession, plan_id: str, user_id: int
) -> ShotPlan:
    """A shot plan owned by this user, or 404 (existence is never
    leaked across users — same pattern as _load_hook_set)."""
    result = await db.execute(
        select(ShotPlan).where(
            ShotPlan.id == plan_id, ShotPlan.user_id == user_id
        )
    )
    plan = result.scalar_one_or_none()
    if plan is None:
        raise HTTPException(status_code=404, detail="Shot plan not found")
    return plan


async def _load_plan_scenes(
    db: AsyncSession, plan_id: str
) -> list[ShotScene]:
    """The plan's scenes, ordered by idx (the display + render order)."""
    result = await db.execute(
        select(ShotScene)
        .where(ShotScene.shot_plan_id == plan_id)
        .order_by(ShotScene.idx)
    )
    return list(result.scalars().all())


async def _load_scene(
    db: AsyncSession, plan: ShotPlan, scene_id: int
) -> ShotScene:
    """One scene of this plan, or 404 (a scene id from another plan
    is a 404 here, never a cross-plan edit)."""
    result = await db.execute(
        select(ShotScene).where(
            ShotScene.id == scene_id,
            ShotScene.shot_plan_id == plan.id,
        )
    )
    scene = result.scalar_one_or_none()
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    return scene


def _blocking_scenes(scenes: list[ShotScene]) -> list[dict]:
    """Scenes that block plan-level approval: unmatched, or a
    fallback proposed but not yet approved. The list is the 400's
    payload — the user sees exactly which scenes block and why."""
    return [
        {
            "scene_id": s.id,
            "idx": s.idx,
            "asset_status": s.asset_status,
            "fallback_reason": s.fallback_reason,
        }
        for s in scenes
        if s.asset_status in BLOCKING_ASSET_STATUSES
    ]


async def _persist_shot_plan(
    db: AsyncSession,
    *,
    user_id: int,
    topic: str,
    format_name: str,
    hook_id: str | None,
    generation_id: int | None,
    story: dict,
    evidence: list,
    directed_scenes: list[dict],
    planned_duration_s: float,
    routing: dict[int, dict] | None = None,
    plan_id: str | None = None,
) -> ShotPlan:
    """Store a Gate 3 chain run as a draft Shot Plan + its scenes.
    Adds the rows and flushes; the caller commits (the /plan endpoint
    commits ledger rows + plan rows together, so a chain run never
    returns a plan id it did not store). When ``routing`` is given
    (Gate 5: ``{scene idx: route_scene() result}``), scenes are
    created already routed — matched with a real ``asset_ref``, or
    fallback-proposed with its reason and ``asset_ref`` None. Without
    it (the Gate 4 unit tests), scenes start ``asset_status=
    "unmatched"`` as before. ``plan_id`` (Gate 5, Phase 3) lets the
    caller fix the id before routing, so route-time SDXL plates can
    land in ``generated_videos/<plan_id>/``; when omitted the id is
    generated here, as before."""
    plan = ShotPlan(
        id=plan_id or str(uuid.uuid4()),
        generation_id=generation_id,
        user_id=user_id,
        topic=topic,
        format=format_name,
        status="draft",
        hook_id=hook_id,
        story_json=json.dumps(story),
        evidence_json=json.dumps(evidence),
        planned_duration_s=planned_duration_s,
        measured_duration_s=None,
    )
    db.add(plan)
    await db.flush()  # id needed for the scene FKs
    for scene in directed_scenes or []:
        routed = (routing or {}).get(int(scene.get("idx", 0)))
        db.add(
            ShotScene(
                shot_plan_id=plan.id,
                idx=int(scene.get("idx", 0)),
                start_s=float(scene.get("start", 0) or 0),
                end_s=float(scene.get("end", 0) or 0),
                part=str(scene.get("part") or "body"),
                narration_text=str(scene.get("source_text") or ""),
                on_screen_text=scene.get("subtitle"),
                visual_description=scene.get("visual_description"),
                keywords=json.dumps(list(scene.get("keywords") or [])),
                energy=scene.get("energy"),
                asset_source=routed["asset_source"] if routed else None,
                asset_ref=routed["asset_ref"] if routed else None,
                asset_status=(
                    routed["asset_status"] if routed else "unmatched"
                ),
                fallback_reason=(
                    routed["reason"]
                    if routed
                    and routed["asset_status"] == "fallback-proposed"
                    else None
                ),
                visual_score=(
                    routed["visual_score"]
                    if routed
                    else scene.get("visual_score")
                ),
                credits_cost=(
                    float(routed["credits_cost"])
                    if routed
                    else float(scene.get("credits_cost") or 0.0)
                ),
                approved=False,
                user_edited=False,
            )
        )
    await db.flush()
    return plan


@router.get("/shot-plan/{plan_id}")
async def get_shot_plan(
    plan_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Fetch a stored Shot Plan with its scenes (ordered by idx)."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    scenes = await _load_plan_scenes(db, plan.id)
    return _shot_plan_response(plan, scenes)


@router.post("/shot-plan/{plan_id}/route")
async def route_shot_plan(
    plan_id: str,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Re-run the Asset Router (Gate 5) over a plan's scenes — the
    re-route after an edit.

    Body: ``{"budget_credits": float, "hero_scenes": [idx, ...],
    "hero": bool, "dry_run": bool}`` — the same router options as
    POST /plan. Dry-run (explicit, or the ``VIDEO_GENERATION_DRY_RUN``
    env brake) spends $0: no stock search, no hero selection.

    Scenes the user has already settled are NEVER re-routed: a scene
    that is ``matched`` with a real ``asset_ref`` keeps the user's
    asset, and a ``fallback-approved`` scene keeps the user's approved
    fallback. Everything else (``unmatched``, ``fallback-proposed``,
    ``failed``) is routed again — a previously proposed fallback can
    now match stock (its ``fallback_reason`` is kept as history), or
    be proposed again. A plan mid-render cannot be re-routed.

    Every NEW fallback proposal is recorded in ``job_events``
    (stage ``asset-router``); every hero selection is ledgered as a
    planned Runway cost via ``record_costs()`` against the plan's
    Generation anchor when one exists (dry-run plans have none, so
    there is nothing to ledger). Response: the plan + a ``routing``
    summary (routed / skipped scene ids, warnings).
    """
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    if plan.status == "rendering":
        raise HTTPException(
            status_code=400,
            detail="Shot plan is rendering — wait for the render to finish",
        )
    budget, approvals = _parse_routing_options(payload)
    dry_run = bool(payload.get("dry_run")) or is_dry_run_enabled()
    scenes = await _load_plan_scenes(db, plan.id)

    def _settled(scene: ShotScene) -> bool:
        # The user's asset stands; an approved fallback stands.
        if scene.asset_status == "fallback-approved":
            return True
        return scene.asset_status == "matched" and bool(scene.asset_ref)

    routable = [s for s in scenes if not _settled(s)]
    skipped_ids = [s.id for s in scenes if _settled(s)]
    before = {s.id: (s.asset_status, s.fallback_reason) for s in routable}
    results, _ = await route_plan(
        routable, budget=budget, approvals=approvals, dry_run=dry_run,
        run_id=plan.id,
    )
    generation = None
    if plan.generation_id is not None:
        gen_result = await db.execute(
            select(Generation).where(Generation.id == plan.generation_id)
        )
        generation = gen_result.scalar_one_or_none()
    routed_ids: list[int] = []
    for scene_row, result in zip(routable, results):
        apply_routing(scene_row, result)
        routed_ids.append(scene_row.id)
        if result["asset_status"] == "fallback-proposed" and (
            before[scene_row.id][0] != "fallback-proposed"
            or before[scene_row.id][1] != result["reason"]
        ):
            await record_job_event(
                db,
                job_id=plan.id,
                stage="asset-router",
                status="fallback-proposed",
                detail=(
                    f"scene {scene_row.id} (idx {scene_row.idx}) "
                    f"fallback proposed: {result['reason']}"
                ),
            )
        elif (
            result["asset_source"] == "local-image"
            and not dry_run
        ):
            # Gate 5, Phase 3: seed in the filename AND job_events.
            await record_local_image_event(
                db,
                job_id=plan.id,
                scene_idx=int(scene_row.idx),
                image_path=str(result["asset_ref"]),
                seed=result.get("seed"),
            )
        elif (
            result["asset_source"] == "local-video"
            and not dry_run
        ):
            # Gate 8, Phase 3: seed in the filename AND job_events.
            await record_local_video_event(
                db,
                job_id=plan.id,
                scene_idx=int(scene_row.idx),
                clip_path=str(result["asset_ref"]),
                seed=result.get("seed"),
            )
        elif (
            result["asset_source"] == "runway"
            and generation is not None
            and not dry_run
        ):
            await record_costs(
                db,
                generation=generation,
                provider="runway",
                resource=(
                    f"asset-router: hero scene {scene_row.idx} "
                    f"({result['runway_model']})"
                ),
                credits_planned=float(result["credits_cost"] or 0.0),
                cost_usd_planned=runway_cost_usd(
                    float(result["credits_cost"] or 0.0)
                ),
            )
    await db.commit()
    scenes = await _load_plan_scenes(db, plan.id)
    response = _shot_plan_response(plan, scenes)
    response["routing"] = {
        "routed_scene_ids": routed_ids,
        "skipped_scene_ids": skipped_ids,
        "warnings": response["routing_warnings"],
    }
    return response


@router.put("/shot-plan/{plan_id}")
async def update_shot_plan(
    plan_id: str,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Edit plan-level metadata: ``topic``, ``format``,
    ``planned_duration_s``, ``measured_duration_s``. Status is NOT
    editable here — it moves only through approve / render. A plan
    mid-render (status "rendering") cannot be edited."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    if plan.status == "rendering":
        raise HTTPException(
            status_code=400,
            detail="Shot plan is rendering — wait for the render to finish",
        )
    if "topic" in payload:
        topic = str(payload.get("topic") or "").strip()
        if not topic:
            raise HTTPException(status_code=400, detail="topic cannot be empty")
        plan.topic = topic
    if "format" in payload:
        fmt = str(payload.get("format") or "").strip()
        if not fmt:
            raise HTTPException(status_code=400, detail="format cannot be empty")
        plan.format = fmt
    for field in ("planned_duration_s", "measured_duration_s"):
        if field in payload:
            value = payload.get(field)
            if value is None:
                setattr(plan, field, None)
                continue
            try:
                number = float(value)
            except (TypeError, ValueError):
                raise HTTPException(
                    status_code=400, detail=f"{field} must be a number"
                ) from None
            if number < 0:
                raise HTTPException(
                    status_code=400, detail=f"{field} cannot be negative"
                )
            setattr(plan, field, number)
    await db.commit()
    await db.refresh(plan)
    scenes = await _load_plan_scenes(db, plan.id)
    return _shot_plan_response(plan, scenes)


@router.put("/shot-plan/{plan_id}/scenes/{scene_id}")
async def update_shot_plan_scene(
    plan_id: str,
    scene_id: int,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Edit one scene's text / visual / keywords. Sets
    ``user_edited``. Supplying a non-empty ``asset_ref`` marks the
    scene ``matched`` (the user pointed it at a real asset — a
    proposed fallback is discarded, its reason kept as history);
    clearing ``asset_ref`` returns the scene to ``unmatched``.
    A plan mid-render cannot be edited."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    if plan.status == "rendering":
        raise HTTPException(
            status_code=400,
            detail="Shot plan is rendering — wait for the render to finish",
        )
    scene = await _load_scene(db, plan, scene_id)
    for field in ("narration_text", "on_screen_text", "visual_description", "energy"):
        if field in payload:
            value = payload.get(field)
            setattr(scene, field, str(value) if value is not None else None)
    if "keywords" in payload:
        keywords = payload.get("keywords")
        if not isinstance(keywords, list) or any(
            not isinstance(k, str) for k in keywords
        ):
            raise HTTPException(
                status_code=400,
                detail="keywords must be a list of strings",
            )
        scene.keywords = json.dumps(keywords)
    was_upload = scene.asset_source == _USER_UPLOAD
    if "asset_source" in payload:
        source = payload.get("asset_source")
        if source is not None and source not in ASSET_SOURCES:
            raise HTTPException(
                status_code=400,
                detail=f"asset_source must be one of {', '.join(ASSET_SOURCES)}",
            )
        if source == _USER_UPLOAD and not was_upload:
            raise HTTPException(
                status_code=400,
                detail=(
                    "user-upload scenes are set by uploading a clip "
                    "(POST .../upload-clip), not by editing the source"
                ),
            )
        scene.asset_source = source
        if was_upload and source != _USER_UPLOAD and "asset_ref" not in payload:
            # Switching away from an uploaded clip drops it.
            scene.asset_ref = None
            scene.asset_status = "unmatched"
            scene.approved = False
    if "asset_ref" in payload and scene.asset_source == _USER_UPLOAD:
        raise HTTPException(
            status_code=400,
            detail="An uploaded clip's asset_ref cannot be edited; upload a new clip",
        )
    if "asset_ref" in payload:
        ref = payload.get("asset_ref")
        ref = str(ref).strip() if ref else None
        scene.asset_ref = ref
        # A real asset reference resolves the scene; clearing it
        # un-resolves it. The fallback_reason is kept either way.
        scene.asset_status = "matched" if ref else "unmatched"
    scene.user_edited = True
    await db.commit()
    await db.refresh(scene)
    return _scene_response(scene)


@router.post("/shot-plan/{plan_id}/scenes/{scene_id}/move")
async def move_shot_plan_scene(
    plan_id: str,
    scene_id: int,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Reorder one scene by swapping its ``idx`` with its neighbour:
    body ``{"direction": "up" | "down"}``. The swap is reflected on
    re-GET (scenes are ordered by idx). Moving the first scene up or
    the last scene down is a 400. A plan mid-render cannot be
    reordered."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    if plan.status == "rendering":
        raise HTTPException(
            status_code=400,
            detail="Shot plan is rendering — wait for the render to finish",
        )
    direction = str(payload.get("direction") or "").strip().lower()
    if direction not in ("up", "down"):
        raise HTTPException(
            status_code=400, detail='direction must be "up" or "down"'
        )
    scenes = await _load_plan_scenes(db, plan.id)
    scene = next((s for s in scenes if s.id == scene_id), None)
    if scene is None:
        raise HTTPException(status_code=404, detail="Scene not found")
    pos = scenes.index(scene)
    neighbour = pos - 1 if direction == "up" else pos + 1
    if neighbour < 0 or neighbour >= len(scenes):
        raise HTTPException(
            status_code=400,
            detail=f"Scene is already at the {'top' if direction == 'up' else 'bottom'}",
        )
    other = scenes[neighbour]
    scene.idx, other.idx = other.idx, scene.idx
    await db.commit()
    scenes = await _load_plan_scenes(db, plan.id)
    return _shot_plan_response(plan, scenes)


@router.post("/shot-plan/{plan_id}/scenes/{scene_id}/approve-fallback")
async def approve_scene_fallback(
    plan_id: str,
    scene_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Approve a proposed fallback for one scene: only a scene whose
    ``asset_status`` is ``fallback-proposed`` can be approved this
    way (anything else is a 400). Sets ``fallback-approved`` +
    ``approved`` and records the decision in ``job_events`` (the
    Phase 1 record_job_event() pattern) — the audit trail Gate 5's
    router will rely on."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    scene = await _load_scene(db, plan, scene_id)
    if scene.asset_status != "fallback-proposed":
        raise HTTPException(
            status_code=400,
            detail=(
                "Only a scene with a proposed fallback can be approved "
                f"(scene {scene_id} is {scene.asset_status})"
            ),
        )
    scene.asset_status = "fallback-approved"
    scene.approved = True
    await record_job_event(
        db,
        job_id=plan.id,
        stage="shot-plan",
        status="fallback-approved",
        detail=(
            f"scene {scene.id} (idx {scene.idx}) fallback approved"
            + (
                f": {scene.fallback_reason}"
                if scene.fallback_reason
                else ""
            )
        ),
    )
    await db.commit()
    await db.refresh(scene)
    return _scene_response(scene)


def _parse_trim(raw: str | None, name: str) -> float | None:
    if raw is None or str(raw).strip() == "":
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"{name} must be a number") from None
    if value != value or value in (float("inf"), float("-inf")):
        raise HTTPException(status_code=400, detail=f"{name} must be a number")
    return value


@router.post("/shot-plan/{plan_id}/scenes/{scene_id}/upload-clip")
async def upload_scene_clip(
    plan_id: str,
    scene_id: int,
    file: UploadFile = File(...),
    trim_start: str | None = Form(None),
    trim_end: str | None = Form(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Upload the user's own clip for one scene (issue #138).

    The clip is validated (readable video, sane duration), optionally
    trimmed (``trim_start`` / ``trim_end`` seconds), stored under the
    generated root, and assigned to the scene as ``user-upload`` with
    ``asset_status = upload-pending`` — it must be approved per scene
    (``approve-upload``) before the plan can be approved or rendered.
    A bad upload is a 400 with the reason; nothing is substituted.
    Local only: no render is triggered, nothing is spent (dry-run safe).
    """
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    if plan.status == "rendering":
        raise HTTPException(
            status_code=400,
            detail="Shot plan is rendering — wait for the render to finish",
        )
    scene = await _load_scene(db, plan, scene_id)
    start = _parse_trim(trim_start, "trim_start")
    end = _parse_trim(trim_end, "trim_end")
    data = await file.read()
    try:
        path, duration = await asyncio.to_thread(
            store_scene_clip,
            root=generated_root(),
            plan_id=plan.id,
            scene_idx=int(scene.idx),
            filename=file.filename or "",
            data=data,
            trim_start=start,
            trim_end=end,
        )
    except ClipUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    scene.asset_source = _USER_UPLOAD
    scene.asset_ref = str(path)
    scene.asset_status = _UPLOAD_PENDING
    scene.approved = False
    scene.user_edited = True
    await record_job_event(
        db,
        job_id=plan.id,
        stage="shot-plan",
        status="clip-uploaded",
        detail=(
            f"scene {scene.id} (idx {scene.idx}) clip uploaded "
            f"({duration:.1f}s) — awaiting approval"
        ),
    )
    if plan.status in ("approved", "done", "failed"):
        # Changing a scene invalidates a prior plan approval.
        plan.status = "draft"
    await db.commit()
    await db.refresh(scene)
    return {**_scene_response(scene), "clip_duration_s": round(duration, 2)}


@router.post("/shot-plan/{plan_id}/scenes/{scene_id}/approve-upload")
async def approve_scene_upload(
    plan_id: str,
    scene_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Per-scene approval of an uploaded clip (same pattern as
    ``approve-fallback``): only an ``upload-pending`` user-upload
    scene qualifies; sets ``matched`` + ``approved``."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    scene = await _load_scene(db, plan, scene_id)
    if (
        scene.asset_source != _USER_UPLOAD
        or scene.asset_status != _UPLOAD_PENDING
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "Only a scene with an uploaded clip awaiting approval can be "
                f"approved (scene {scene_id} is {scene.asset_source}/"
                f"{scene.asset_status})"
            ),
        )
    scene.asset_status = "matched"
    scene.approved = True
    await record_job_event(
        db,
        job_id=plan.id,
        stage="shot-plan",
        status="upload-approved",
        detail=f"scene {scene.id} (idx {scene.idx}) uploaded clip approved",
    )
    await db.commit()
    await db.refresh(scene)
    return _scene_response(scene)


@router.post("/shot-plan/{plan_id}/approve")
async def approve_shot_plan(
    plan_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
    payload: dict | None = Body(default=None),
):
    """Approve the plan for render — enforced server-side. Returns
    400 listing the blocking scenes unless every scene has
    ``asset_status`` != "unmatched" AND != "fallback-proposed" (every
    fallback approved, or the scene edited to a matched asset).
    On success the plan is status "approved" and every scene is
    marked approved; the decision is recorded in ``job_events``."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    if plan.status == "rendering":
        raise HTTPException(
            status_code=400,
            detail="Shot plan is rendering — wait for the render to finish",
        )
    scenes = await _load_plan_scenes(db, plan.id)
    blocking = _blocking_scenes(scenes)
    if blocking:
        raise HTTPException(
            status_code=400,
            detail={
                "message": (
                    "Shot plan cannot be approved: "
                    f"{len(blocking)} scene(s) still need an asset"
                ),
                "blocking_scenes": blocking,
            },
        )
    # Issue #143: a requested AI hook clip must not silently go missing.
    hook = _plan_hook_status(plan, scenes)
    acknowledged = False
    if hook["requested"] and not hook["satisfied"]:
        if not (isinstance(payload, dict) and payload.get("acknowledge_no_hook") is True):
            raise HTTPException(
                status_code=409,
                detail=(
                    "An AI hook clip was requested but scene 1 has none. "
                    "Upload the AI hook clip to scene 1, or approve with "
                    "acknowledge_no_hook=true to render without it."
                ),
            )
        acknowledged = True
        try:
            story = json.loads(plan.story_json or "null")
        except (TypeError, ValueError):
            story = None
        if not isinstance(story, dict):
            story = {}
        opts = story.get("form_options")
        opts = dict(opts) if isinstance(opts, dict) else {}
        opts["no_hook_acknowledged"] = True
        story["form_options"] = opts
        plan.story_json = json.dumps(story)
    plan.status = "approved"
    for scene in scenes:
        scene.approved = True
    await record_job_event(
        db,
        job_id=plan.id,
        stage="shot-plan",
        status="approved",
        detail=(
            f"shot plan {plan.id} approved ({len(scenes)} scenes)"
            + (" — rendering without requested AI hook clip (acknowledged)" if acknowledged else "")
        ),
    )
    await db.commit()
    await db.refresh(plan)
    scenes = await _load_plan_scenes(db, plan.id)
    return _shot_plan_response(plan, scenes)


@router.post("/shot-plan/{plan_id}/render")
async def render_shot_plan(
    plan_id: str,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
):
    """Render an approved Shot Plan.

    Order of checks (the Phase 1 slot-before-TTS rule, applied to the
    new flow): the Idempotency-Key header is required; a repeat submit
    with the same key returns the ORIGINAL job (one BatchJob, one set
    of cost records); only then is approval checked, and only an
    approved plan creates a job — an unapproved plan is a 400 and NO
    job is created. The job is created through the existing batch
    path (``create_batch_row``, the POST /api/video/batch internals),
    not a parallel worker; the approved plan is mirrored into the new
    Generation's legacy ``video_plan_json`` / ``video_scenes_json``
    for backward compatibility, and the plan moves to "rendering".

    Gate 6: the shot-plan-aware worker (``utils.shot_plan_render``)
    starts here as a background task. It re-checks approval at the
    worker level, acquires the render slot BEFORE any TTS, assembles
    the video from the APPROVED ShotScene rows, and marks the plan
    ``done`` / ``failed`` with the Generation's ``video_file`` /
    ``error_message``. The old batch worker (``_generate_one``) is
    never started on a shot-plan batch — it would re-plan from the
    topic instead of rendering the approved scenes.
    """
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key header is required to render a shot plan",
        )
    idempotency_key = idempotency_key.strip()
    plan = await _load_shot_plan(db, plan_id, current_user.id)

    # Double-submit with the same key → the original job, even if the
    # plan has since moved to "rendering" (the retry is the same
    # submission, not a new render).
    existing = await find_batch_by_idempotency_key(
        db, current_user.id, idempotency_key
    )
    if existing is not None:
        gen_result = await db.execute(
            select(Generation).where(Generation.batch_id == existing.id)
        )
        gen = gen_result.scalar_one_or_none()
        return {
            "shot_plan_id": plan.id,
            "batch_id": existing.id,
            "generation_id": gen.id if gen is not None else None,
            "status": existing.status,
            "duplicate": True,
        }

    # Approval check BEFORE any job is created: no slot, no TTS, no
    # stock spend, no cost record for an unapproved plan.
    if plan.status != "approved":
        raise HTTPException(
            status_code=400,
            detail=(
                "Shot plan must be approved before it can render "
                f"(current status: {plan.status})"
            ),
        )

    batch_id = str(uuid.uuid4())
    try:
        batch = await create_batch_row(
            db,
            batch_id=batch_id,
            user_id=current_user.id,
            total=1,
            topics=[plan.topic],
            idempotency_key=idempotency_key,
        )
    except IntegrityError:
        # Lost a race with an identical submit; return the original.
        await db.rollback()
        existing = await find_batch_by_idempotency_key(
            db, current_user.id, idempotency_key
        )
        if existing is not None:
            gen_result = await db.execute(
                select(Generation).where(Generation.batch_id == existing.id)
            )
            gen = gen_result.scalar_one_or_none()
            return {
                "shot_plan_id": plan.id,
                "batch_id": existing.id,
                "generation_id": gen.id if gen is not None else None,
                "status": existing.status,
                "duplicate": True,
            }
        raise

    scenes = await _load_plan_scenes(db, plan.id)
    scene_dicts = [_scene_response(s) for s in scenes]
    generation = Generation(
        user_id=current_user.id,
        input_type="text",
        input_content=plan.topic,
        topic=plan.topic,
        status="processing",
        batch_id=batch.id,
        video_plan_json=json.dumps(
            {
                "shot_plan_id": plan.id,
                "topic": plan.topic,
                "format": plan.format,
                "story": json.loads(plan.story_json or "null"),
                "evidence": json.loads(plan.evidence_json or "null"),
                "caption_style": _plan_caption_style(plan),
                "form_options": _plan_form_options(plan),
                "planned_duration_s": plan.planned_duration_s,
                "scenes": scene_dicts,
            }
        ),
        video_scenes_json=json.dumps(scene_dicts),
    )
    db.add(generation)
    await db.flush()
    plan.generation_id = generation.id
    plan.status = "rendering"
    await record_job_event(
        db,
        job_id=batch.id,
        stage="shot-plan",
        status="render-queued",
        detail=f"shot plan {plan.id} queued for render (batch {batch.id})",
    )
    await db.commit()
    # Gate 6: start the shot-plan-aware worker. It runs after this
    # response is sent (FastAPI BackgroundTasks); it re-checks
    # approval, acquires the render slot before any TTS, and assembles
    # the video from the APPROVED ShotScene rows.
    background_tasks.add_task(run_shot_plan_render, plan.id, current_user.id)
    return {
        "shot_plan_id": plan.id,
        "batch_id": batch.id,
        "generation_id": generation.id,
        "status": "rendering",
        "duplicate": False,
    }


@router.get("/shot-plan/{plan_id}/status")
async def get_shot_plan_status(
    plan_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Plan status + render-job status, for polling. ``batch_status``
    / ``generation_stage`` / ``progress`` are None until a render
    exists — never fabricated."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    batch_id = None
    batch_status = None
    generation_stage = None
    progress = None
    if plan.generation_id is not None:
        gen_result = await db.execute(
            select(Generation).where(Generation.id == plan.generation_id)
        )
        gen = gen_result.scalar_one_or_none()
        if gen is not None:
            generation_stage = gen.current_stage
            progress = (
                json.loads(gen.progress_json)
                if gen.progress_json
                else None
            )
            if gen.batch_id:
                batch_id = gen.batch_id
                batch_result = await db.execute(
                    select(BatchJob).where(BatchJob.id == gen.batch_id)
                )
                batch = batch_result.scalar_one_or_none()
                if batch is not None:
                    batch_status = batch.status
    return {
        "id": plan.id,
        "status": plan.status,
        "generation_id": plan.generation_id,
        "batch_id": batch_id,
        "batch_status": batch_status,
        "generation_stage": generation_stage,
        "progress": progress,
    }


@router.get("/shot-plan/{plan_id}/qa-report")
async def get_shot_plan_qa_report(
    plan_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Phase 4, Gate 5 — the stored QA report for a plan's render
    (read-only). 404 when the plan has no render yet, or when the
    render wrote no report — a report is never fabricated here."""
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    if plan.generation_id is None:
        raise HTTPException(
            status_code=404, detail="Shot plan has no render yet"
        )
    gen_result = await db.execute(
        select(Generation).where(Generation.id == plan.generation_id)
    )
    gen = gen_result.scalar_one_or_none()
    if gen is None:
        raise HTTPException(
            status_code=404, detail="Shot plan has no render yet"
        )
    report = report_from_json(gen.qa_report_json)
    if report is None:
        raise HTTPException(
            status_code=404,
            detail="No QA report stored for this render yet",
        )
    return {
        "plan_id": plan.id,
        "generation_id": gen.id,
        "qa_report": report,
    }


@router.post("/shot-plan/{plan_id}/qa-override")
async def override_shot_plan_qa(
    plan_id: str,
    payload: dict,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_full_access_user),
):
    """Phase 4, Gate 5 — record a ONE-TIME override of a blocked
    export (the override rule: explicit, never silent, no bulk, no
    second override). The reason is required; the override is
    stamped onto the stored report (``overridden_by`` /
    ``override_reason`` / ``override_at``) and recorded in
    ``job_events``. 409 when nothing is blocked or the report is
    already overridden; 400 when the reason is missing."""
    reason = str(
        payload.get("override_reason") or payload.get("reason") or ""
    ).strip()
    if not reason:
        raise HTTPException(
            status_code=400, detail="override_reason is required"
        )
    plan = await _load_shot_plan(db, plan_id, current_user.id)
    if plan.generation_id is None:
        raise HTTPException(
            status_code=404, detail="Shot plan has no render yet"
        )
    gen_result = await db.execute(
        select(Generation).where(Generation.id == plan.generation_id)
    )
    gen = gen_result.scalar_one_or_none()
    if gen is None:
        raise HTTPException(
            status_code=404, detail="Shot plan has no render yet"
        )
    report = report_from_json(gen.qa_report_json)
    if report is None:
        raise HTTPException(
            status_code=404,
            detail="No QA report stored for this render yet",
        )
    try:
        updated = apply_override(
            report,
            overridden_by=current_user.email,
            override_reason=reason,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    gen.qa_report_json = json.dumps(updated, sort_keys=True)
    await record_job_event(
        db,
        job_id=gen.batch_id or plan.id,
        stage="qa-override",
        status="override-recorded",
        detail=f"QA override by {current_user.email}: {reason}",
    )
    await db.commit()
    return {
        "plan_id": plan.id,
        "generation_id": gen.id,
        "qa_report": updated,
    }
