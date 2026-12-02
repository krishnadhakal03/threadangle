"""Creative intelligence API (Phase 2).

Gate 1 endpoints — the hook engine:
  POST /api/creative/hooks            — generate 5 scored hooks
  GET  /api/creative/hooks/{id}       — fetch a stored hook set
  POST /api/creative/hooks/{id}/pick  — pick (or edit + pick) a hook

Gate 2+ endpoints (script, plan, shot plan, TTS calibration) are
added to this router by their own gates.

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

import json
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

router = APIRouter(prefix="/api/creative", tags=["Creative"])
limiter = Limiter(key_func=get_remote_address)

# The Claude-backed endpoint: generous for a human-paced creative flow,
# tight enough that a runaway client cannot burn the Haiku budget.
HOOKS_RATE_LIMIT = "10/hour"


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
