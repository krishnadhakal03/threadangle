"""Creative intelligence API (Phase 2).

Gate 1 endpoints — the hook engine:
  POST /api/creative/hooks            — generate 5 scored hooks
  GET  /api/creative/hooks/{id}       — fetch a stored hook set
  POST /api/creative/hooks/{id}/pick  — pick (or edit + pick) a hook

Gate 2 endpoints — the script + retention planner and TTS calibration:
  POST /api/creative/script            — plan a script (one Haiku call)
  GET  /api/creative/tts-calibration   — current calibration constants
  POST /api/creative/tts-calibration   — re-run the corpus, update constants

Gate 3+ endpoints (directors, shot plan) are added by their own gates.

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

from fastapi import APIRouter, Depends, HTTPException, Request
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth import require_full_access_user
from database import get_db
from models import Generation, HookSet, User
from utils.cost import is_dry_run_enabled, record_costs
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
from utils.tts_calibration import get_calibration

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
    the planner produces."""
    return get_calibration()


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
