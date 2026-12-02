"""Cost integrity — the SINGLE place cost is recorded (Phase 1, Gate 5).

Every write of Runway / ElevenLabs spend goes through
:func:`record_costs`. It writes one :class:`models.CostLedger` row per
(generation, provider) with BOTH the planned estimate and the actual
(post-call) figure, then syncs the ``Generation`` cost columns
(``runway_credits_used`` / ``elevenlabs_credits_used`` /
``total_cost_usd``) as a rollup of the ledger — those columns are a
cache of the ledger, never written directly any more. Readers that
already sum the ``Generation`` columns (``routes/analytics.py``) keep
working unchanged, and now see actuals instead of estimates.

Planned vs actual, per call site:
  * Runway planned = the pre-call estimate (scene ``credits_cost``,
    from ``runway_credits_for`` at the REAL per-model rate — gen4.5
    12 cr/s, gen4_turbo 5 cr/s). Runway actual = what the provider
    really burned: client-reported credits on the approved-preview
    path, or — on the ``fetch_scene_clips`` paths, where the pipeline
    never reports spend back — the credits of the scenes whose clip
    actually came from Runway (see :func:`runway_actual_credits`).
    A scene that fell back to stock cost 0 even though its planned
    figure is nonzero.
  * ElevenLabs planned = the script length when ElevenLabs TTS was
    requested, else 0. ElevenLabs actual = the script length ONLY when
    the voice that was actually delivered came from ElevenLabs
    (``generate_voice`` returns its provider). Free TTS (Edge / gTTS /
    pyttsx3 / silent) records 0 — see :func:`elevenlabs_chars_for`.
    Billing by requested provider instead of actual provider was the
    free-TTS overbilling bug: an ElevenLabs failure that fell back to
    Edge still billed full ElevenLabs chars.

Idempotency (cost side of readiness A9): :func:`record_costs` upserts
on (generation_id, provider, resource) — the same key-and-unique-index
mechanism Gate 4 built for ``BatchJob.idempotency_key`` — so a
retried/duplicate submission updates the one ledger row instead of
creating a second. The unique index
``ix_cost_ledger_generation_provider_resource`` (migration 0003) is the
DB-level guard; a retry that supplies no new actuals never clobbers
an already-recorded actual with NULL.

Dry-run: :func:`is_dry_run_enabled` is the same predicate as
``routes.generate.is_video_dry_run_enabled`` (``VIDEO_GENERATION_DRY_RUN
== "1"``), factored here so ``utils/`` modules that cannot import the
routes package can gate provider calls behind the same env brake
without duplicating the literal.
"""
from __future__ import annotations

import os

from sqlalchemy import select

from models import CostLedger, Generation, JobEvents

#: Runway credits are billed at $0.01 per credit (the rate every cost
#: computation in the codebase already used).
RUNWAY_USD_PER_CREDIT = 0.01
#: ElevenLabs is billed at $0.30 per 1,000 characters (same rate as before).
ELEVENLABS_USD_PER_1000_CHARS = 0.30

#: Providers returned by routes.voice_gen.generate_voice that cost
#: zero ElevenLabs credits.
FREE_TTS_PROVIDERS = frozenset({"free", "silent", "edge_tts", "gtts", "pyttsx3", "kokoro"})


def is_dry_run_enabled() -> bool:
    """True when the VIDEO_GENERATION_DRY_RUN env brake is on.

    Same predicate as routes.generate.is_video_dry_run_enabled(); kept
    here for utils/ modules that cannot import the routes package.
    """
    return os.getenv("VIDEO_GENERATION_DRY_RUN", "1") == "1"


def elevenlabs_chars_for(
    *,
    text: str | None,
    requested_provider: str | None = None,
    actual_provider: str | None = None,
    dry_run: bool = False,
) -> int:
    """Honest ElevenLabs character count for one TTS call.

    Returns 0 unless the voice was actually delivered by ElevenLabs:
    in dry-run nothing is spent; when the actual provider is known
    (``generate_voice`` returns it) only ``"elevenlabs"`` bills; when
    only the requested provider is known, ``"free"`` / ``"silent"``
    bill 0 and anything else bills the script length. Billing free
    TTS — or an ElevenLabs attempt that fell back to a free voice —
    is the overbilling bug this helper exists to prevent.
    """
    if dry_run:
        return 0
    if actual_provider is not None:
        return len(text or "") if actual_provider == "elevenlabs" else 0
    if (requested_provider or "free").strip().lower() in ("free", "silent"):
        return 0
    return len(text or "")


def runway_actual_credits(scenes) -> float:
    """Actual Runway credits burned by a ``fetch_scene_clips`` run.

    ``fetch_scene_clips`` only ever reports the PLANNED estimate
    (``scene.credits_cost``) — it never reports what Runway really
    charged, and a scene that fell back to stock keeps its planned
    figure. The ground truth is the clip that was actually produced:
    Runway clips are written to ``<run_id>_scene_<idx>_ai.mp4`` and
    stock clips to ``..._stock.mp4``, so a scene only burned Runway
    credits when its ``clip_path`` is an ``_ai.mp4`` file.
    """
    total = 0.0
    for scene in scenes or []:
        clip_path = getattr(scene, "clip_path", "") or ""
        if "_ai.mp4" in clip_path:
            total += float(getattr(scene, "credits_cost", 0.0) or 0.0)
    return round(total, 2)


def runway_cost_usd(credits: float) -> float:
    """USD for a Runway credit figure at the standard $0.01/credit rate."""
    return round(float(credits or 0.0) * RUNWAY_USD_PER_CREDIT, 4)


def elevenlabs_cost_usd(chars: int) -> float:
    """USD for an ElevenLabs character count at $0.30 / 1,000 chars."""
    return round((float(chars or 0) / 1000.0) * ELEVENLABS_USD_PER_1000_CHARS, 4)


async def _sync_generation_rollup(session, generation: Generation) -> None:
    """Recompute a Generation's cost columns from its ledger rows.

    The rollup uses the ACTUAL figure when one is recorded, falling
    back to the planned estimate while the call has not happened yet
    (actual NULL = "not yet known", never "zero"). This is what makes
    the Generation columns — and everything that reads them, e.g. the
    analytics endpoints — show real spend instead of estimates.
    """
    result = await session.execute(
        select(CostLedger).where(CostLedger.generation_id == generation.id)
    )
    rows = result.scalars().all()
    runway_credits = 0.0
    elevenlabs_chars = 0.0
    total_usd = 0.0
    for row in rows:
        credits = row.credits_actual if row.credits_actual is not None else row.credits_planned
        cost = row.actual_cost_usd if row.actual_cost_usd is not None else row.planned_cost_usd
        if row.provider == "runway":
            runway_credits += float(credits or 0.0)
        elif row.provider == "elevenlabs":
            elevenlabs_chars += float(credits or 0.0)
        total_usd += float(cost or 0.0)
    generation.runway_credits_used = round(runway_credits, 2)
    generation.elevenlabs_credits_used = int(elevenlabs_chars)
    generation.total_cost_usd = round(total_usd, 4)


async def record_costs(
    session,
    *,
    generation: Generation,
    provider: str,
    resource: str,
    credits_planned: float,
    cost_usd_planned: float,
    credits_actual: float | None = None,
    cost_usd_actual: float | None = None,
):
    """Record (or re-record, on retry) one provider charge for a generation.

    Upserts the :class:`CostLedger` row keyed by
    (generation_id, provider, resource): a retried submission updates
    the same row instead of double-recording. A retry that supplies no
    new actuals keeps the already-recorded actuals — they are never
    clobbered with NULL. The caller's transaction is NOT committed
    here; the caller commits (the Generation rollup sync above is part
    of the same transaction).

    Returns the ledger row, or None when the generation has no id yet
    and the session cannot flush one (e.g. a test with a mocked DB) —
    a ledger row cannot be keyed without a generation id, so in that
    case nothing is written rather than a dangling row.
    """
    gen_id = getattr(generation, "id", None)
    if gen_id is None:
        try:
            await session.flush()
        except Exception:
            return None
        gen_id = getattr(generation, "id", None)
        if gen_id is None:
            return None

    result = await session.execute(
        select(CostLedger).where(
            CostLedger.generation_id == gen_id,
            CostLedger.provider == provider,
            CostLedger.resource == resource,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        row = CostLedger(
            generation_id=gen_id,
            provider=provider,
            resource=resource,
            planned_cost_usd=round(float(cost_usd_planned or 0.0), 4),
            actual_cost_usd=(
                round(float(cost_usd_actual), 4) if cost_usd_actual is not None else None
            ),
            credits_planned=round(float(credits_planned or 0.0), 2),
            credits_actual=(
                round(float(credits_actual), 2) if credits_actual is not None else None
            ),
        )
        session.add(row)
    else:
        row.planned_cost_usd = round(float(cost_usd_planned or 0.0), 4)
        row.credits_planned = round(float(credits_planned or 0.0), 2)
        if credits_actual is not None:
            row.credits_actual = round(float(credits_actual), 2)
        if cost_usd_actual is not None:
            row.actual_cost_usd = round(float(cost_usd_actual), 4)
    await session.flush()
    await _sync_generation_rollup(session, generation)
    return row


async def record_job_event(
    session,
    *,
    job_id,
    stage: str,
    status: str,
    detail: str | None = None,
):
    """Append one durable row to the JobEvents log for a job.

    ``job_id`` is stored as text so it can name a BatchJob (uuid
    string) or a Generation (integer id). The caller's transaction is
    NOT committed here; the caller commits.
    """
    event = JobEvents(
        job_id=str(job_id),
        stage=stage,
        status=status,
        detail=(str(detail)[:500] if detail else None),
    )
    session.add(event)
    await session.flush()
    return event
