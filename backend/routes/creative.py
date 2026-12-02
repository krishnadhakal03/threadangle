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
  POST /api/creative/plan             — the full chain (3 Haiku calls)

Gate 4+ endpoints (shot plan) are added by their own gates.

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
from utils.story_analyzer import (
    StoryGenerationError,
    StoryParseError,
    analyze_story_with_claude,
    build_story_prompt,
    generate_dry_run_story,
    planned_cost_usd as story_planned_cost_usd,
)
from utils.tts_calibration import get_calibration
from utils.visual_director import build_shot_plan
from utils.evidence_director import direct_evidence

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
    (``story_json`` / ``evidence_json`` — the shape Gate 4 will store;
    this gate stores nothing).
    """
    topic = _validate_topic(payload)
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
    sources = _validate_sources(payload)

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
    await db.commit()

    return {
        "topic": topic,
        "hook_text": hook_text,
        "format": format_cfg.get("name", format_name),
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
        "dry_run": dry_run,
        "generation_id": generation_id,
    }
