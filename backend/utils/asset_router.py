"""Asset Router (Phase 2, Gate 5) — stock → local-image → motion-plate
→ cloud-AI hero.

Tier order (plan §Gate 5, §3 F8; Gate 5 adds the local-image tier):
  1. **Stock** — reuse ``_search_pexels_video()`` /
     ``_search_pixabay_video()`` from ``utils.video_pipeline``
     (imported, not reimplemented). A match sets
     ``asset_source=stock``, ``asset_status=matched``.
  2. **Local-image** (Phase 3, Gate 5) — SDXL generation on the
     laptop (``utils.local_image``), attempted only when the GPU is
     available, the model is installed (registry says so), and the
     scene is not dry-run. A generated plate sets
     ``asset_source=local-image``, ``asset_status=matched`` with
     ``asset_ref`` the PNG path and the seed recorded in the
     result (and in ``job_events`` by the caller). A failed
     generation — or a refused one (model absent) — falls back to
     the motion-plate proposal below, with the reason recorded:
     the fallback is still proposed and approved, never
     substituted silently.
  3. **Local-video** (Phase 3, Gate 8) — Wan 2.1 1.3B generation
     on the laptop (``utils.local_video``), attempted only when
     the tier is adopted (env ``WAN_ENABLED=1`` AND the registry
     record ``adopted: true`` — both default off, decision
     PENDING until the laptop micro-benchmark passes), the GPU is
     available, the model is installed, the scene is short
     (≤ 5 s), and the run is not dry-run. A generated clip sets
     ``asset_source=local-video``, ``asset_status=matched`` with
     ``asset_ref`` the MP4 path and the seed recorded in the
     result (and in ``job_events`` by the caller). A failed
     generation — or a refused one (model absent, tier not
     adopted, scene too long) — falls back to the motion-plate
     proposal below, with the reason recorded. A generation that
     trips the kill condition (one 5 s clip > 10 min, or an OOM
     offload cannot fix) disables the tier in-process and the
     scene falls back the same way — a re-scope is a decision,
     not a failure.
  4. **Motion-plate** — the existing Pillow card builders (the
     non-stock path in ``video_pipeline.py``). A motion-plate is
     NEVER a silent match: it is proposed as exactly one fallback
     per unmatched scene (``asset_status=fallback-proposed``,
     ``asset_ref=None``) and must be approved by the user (Gate 4's
     ``approve-fallback`` endpoint) before the plan can render.
     The ``max_non_stock_scenes = 2`` cap (``video_pipeline.py:876``)
     counts motion-plate scenes (plates) ONLY — a generated visual
     (local-image / local-video) is a real visual, not filler, and
     does NOT count against the cap (Gate 5 cap-rule change; see
     ``plan_routing_warnings``). The cap is surfaced as a
     plan-level warning with the count, never applied silently.
  5. **Cloud-AI hero** — ``select_runway_model()``
     (``utils.visual_scoring``): hook scene or score >= 8, budget
     guardrail against the TRUE scene cost, approval-gated (the
     caller must mark hero scenes approved — see ``approvals``),
     ledgered via ``record_costs()`` by the endpoint layer (the
     router itself writes no ledger rows; it returns the planned
     ``credits_cost``). Hero only; never the default.

Gate 8 (DORMANT): the Wan local-video tier exists in the enum
(``stock | local-image | local-video | motion-plate | runway``)
and in the router below, but it is NOT adopted — the registry
record ``wan-2.1-t2v-1.3b`` has ``adopted: false`` and the env
flag ``WAN_ENABLED`` defaults to ``0``. The tier attempts
nothing until the laptop micro-benchmark passes and both keys
turn. The kill condition can disable it in-process at any time.

THE RULE, ENFORCED (not a convention):
  * The router NEVER writes an ``asset_ref`` for an unmatched scene
    and NEVER substitutes silently. A scene with no stock match gets
    ``asset_status=fallback-proposed`` with ``fallback_reason`` set
    and ``asset_ref=None`` — the render stays blocked (Gate 4's
    ``approve`` endpoint enforces it server-side) until the user
    approves the fallback or edits the scene to a matched asset.
  * EXACTLY ONE fallback is proposed per unmatched scene: one
    broader stock query attempted once at plan time (its result
    recorded either way in ``queries_tried`` / the reason), and if
    that also misses, a single motion-plate carrying the scene's
    on-screen text.
  * Dry-run routing spends $0 and makes no provider call at all:
    no stock search, no Runway selection — the motion-plate fallback
    is proposed directly with the reason saying so. (Stock search
    itself is free, but dry-run in this codebase means zero external
    calls; the live path is the one that searches.)

The ``RuntimeError`` at ``video_pipeline.py:3098-3099`` stays as a
last-resort guard (defense in depth). The router path never feeds
it a missing scene: after routing, every scene is either matched
(``asset_ref`` set) or fallback-proposed / fallback-approved with
on-screen text a plate can be built from — see
``tests/test_asset_router.py::test_routed_plan_never_reaches_3098_guard``.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from utils import local_image, local_video
from utils.cost import record_job_event
from utils.model_registry import ModelNotInstalledError
from utils.video_pipeline import _search_pexels_video, _search_pixabay_video
from utils.visual_scoring import MODEL_CREDITS, score_scene_heuristic, select_runway_model

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────
#: Phase 3, Gate 8: the local-video tier joins the enum. Final
#: tier order: stock → local-image → local-video → motion-plate
#: → cloud-hero. The tier is DORMANT until the laptop
#: micro-benchmark passes (registry ``adopted: false`` +
#: ``WAN_ENABLED`` default ``0``).
ASSET_SOURCES = ("stock", "local-image", "local-video", "motion-plate", "runway")
#: Issue #138: the user's own clip, uploaded per scene and approved
#: per scene. It is NEVER auto-routed (``route_scene`` only preserves
#: it) — so it is not in ``ASSET_SOURCES`` (the auto-routed tier
#: order, which existing tests pin) but it IS part of the full enum
#: below: stock | local-image | local-video | motion-plate | runway |
#: user-upload.
USER_UPLOAD_SOURCE = "user-upload"
ALL_ASSET_SOURCES = ASSET_SOURCES + (USER_UPLOAD_SOURCE,)
#: asset_status of an uploaded clip awaiting the user's per-scene
#: approval. Blocks plan approval and render until approved.
UPLOAD_PENDING_STATUS = "upload-pending"
#: Scenes that are real generated visuals, not filler plates — they do
#: NOT count against the motion-plate cap (Gate 5 cap-rule change).
GENERATED_VISUAL_SOURCES = ("local-image", "local-video")
#: Mirrors the non-stock cap in video_pipeline.py:876
#: (``max_non_stock_scenes = 2`` inside ``_apply_scene_asset_strategy``).
#: The router SURFACES it as a warning; it never silently drops a fallback.
#: The cap counts motion-plate scenes ONLY (Gate 5) — see
#: ``plan_routing_warnings``.
MAX_NON_STOCK_SCENES = 2
#: How many primary stock queries are tried before the one broader attempt.
MAX_PRIMARY_QUERIES = 2


# ── Scene normalisation (dicts from build_shot_plan, ShotScene rows) ─────────

def _field(scene: Any, *names: str, default: Any = None) -> Any:
    """First present value across dict keys / attributes ``names``."""
    for name in names:
        if isinstance(scene, dict):
            value = scene.get(name)
        else:
            value = getattr(scene, name, None)
        if value is not None:
            return value
    return default


def _scene_text(scene: Any) -> str:
    """The text the visual score is computed from."""
    return str(
        _field(scene, "source_text", "narration_text", default="")
        or _field(scene, "subtitle", "on_screen_text", default="")
        or ""
    )


def _scene_duration_s(scene: Any) -> float:
    """Scene length in seconds (floor 1.0 — the Runway cost floor)."""
    duration = _field(scene, "duration_s", "duration", default=None)
    if duration is None:
        start = _field(scene, "start", "start_s", default=0.0) or 0.0
        end = _field(scene, "end", "end_s", default=0.0) or 0.0
        try:
            duration = float(end) - float(start)
        except (TypeError, ValueError):
            duration = 0.0
    try:
        return max(1.0, float(duration))
    except (TypeError, ValueError):
        return 1.0


def _scene_keywords(scene: Any) -> list[str]:
    keywords = _field(scene, "keywords", default=[]) or []
    if isinstance(keywords, str):
        import json

        try:
            keywords = json.loads(keywords)
        except ValueError:
            keywords = [keywords]
    cleaned: list[str] = []
    for keyword in keywords or []:
        word = str(keyword).strip().lower()
        if word and word not in cleaned:
            cleaned.append(word)
    return cleaned


def _hero_approved(idx: int, approvals: Any) -> bool:
    """Whether the caller approved Runway-hero use for scene ``idx``.

    ``approvals`` is a set/list of scene idx, or a dict with
    ``{"hero": True}`` (all scenes) or ``{"hero_scenes": [idx, ...]}``.
    Anything else (including None) means no hero approval.
    """
    if approvals is None:
        return False
    if isinstance(approvals, dict):
        if approvals.get("hero") is True:
            return True
        hero_scenes = approvals.get("hero_scenes") or []
        try:
            return int(idx) in {int(i) for i in hero_scenes}
        except (TypeError, ValueError):
            return False
    try:
        return int(idx) in {int(i) for i in approvals}
    except (TypeError, ValueError):
        return False


# ── Stock queries ────────────────────────────────────────────────────────────

def _stock_queries(scene: Any) -> tuple[list[str], str | None]:
    """Primary queries (max 2) + the ONE broader query for a scene.

    Primary: the scene keywords joined, then the visual description /
    narration (first words). Broader: the single most generic keyword
    — or the first content word of the visual text when there are no
    keywords. The broader query is attempted at most once, and only
    after every primary query has missed.
    """
    keywords = _scene_keywords(scene)
    visual = str(
        _field(scene, "visual_description", default="")
        or _field(scene, "source_text", "narration_text", default="")
        or ""
    ).strip()
    primary: list[str] = []
    if keywords:
        joined = " ".join(keywords[:3])
        if joined:
            primary.append(joined)
    if visual:
        words = " ".join(visual.split()[:8])
        if words and words.lower() not in [p.lower() for p in primary]:
            primary.append(words)
    broader: str | None = None
    if keywords:
        broader = keywords[0]
    else:
        for word in visual.split():
            clean = word.strip(".,;:!?()\"'").lower()
            if len(clean) >= 4 and clean.isalpha():
                broader = clean
                break
    return primary[:MAX_PRIMARY_QUERIES], broader


async def _try_stock_search(
    query: str, queries_tried: list[dict]
) -> tuple[str | None, str | None]:
    """Try one query on Pexels, then Pixabay. Returns (url, provider).

    A search that raises (no key, network error, provider error) is a
    MISS, never a crash — the router must always reach a decision for
    the scene (a fallback), not fail the plan. Every attempt is
    recorded in ``queries_tried`` either way.
    """
    for provider, search_fn in (
        ("pexels", _search_pexels_video),
        ("pixabay", _search_pixabay_video),
    ):
        try:
            url = await search_fn(query)
        except Exception as exc:  # noqa: BLE001 — a failed search is a miss
            logger.warning("[ASSET_ROUTER] %s search failed for %r: %s", provider, query, exc)
            queries_tried.append(
                {"query": query, "provider": provider, "hit": False, "error": str(exc)}
            )
            continue
        hit = bool(url)
        queries_tried.append({"query": query, "provider": provider, "hit": hit})
        if hit:
            return url, provider
    return None, None


def _motion_plate_fallback(scene: Any, reason_prefix: str) -> dict:
    """The exactly-one fallback: a motion-plate carrying the scene's
    on-screen text. ``asset_ref`` stays None — no asset has been
    substituted; the plate does not exist until the user approves the
    fallback and Gate 6's worker builds it from this text."""
    on_screen = str(
        _field(scene, "subtitle", "on_screen_text", default="")
        or _field(scene, "source_text", "narration_text", default="")
        or ""
    ).strip()
    reason = (
        f"{reason_prefix} Proposing one fallback: a motion-plate "
        f"carrying the on-screen text {on_screen!r} — needs user "
        "approval before the plan can render."
    )
    return {
        "asset_source": "motion-plate",
        "asset_ref": None,
        "asset_status": "fallback-proposed",
        "reason": reason,
        "allocation_reason": reason,
        "credits_cost": 0.0,
        "runway_model": None,
        "fallback_query": None,
    }


# ── Local-image tier (Phase 3, Gate 5) ────────────────────────────────────

def _local_image_prompt(scene: Any) -> tuple[str, str | None]:
    """(prompt, negative prompt) for an SDXL generation, from the
    Visual Director's scene record: the visual description first,
    narration as the fallback. A scene may carry its own
    ``negative_prompt``; otherwise ``local_image`` applies its
    standing default."""
    prompt = str(
        _field(scene, "visual_description", default="")
        or _field(scene, "source_text", "narration_text", default="")
        or ""
    ).strip()
    negative = _field(scene, "negative_prompt", default=None)
    return prompt, (str(negative).strip() if negative else None)


async def _try_local_image(
    scene: Any, run_id: str | None
) -> tuple[str | None, int | None, str]:
    """Attempt one SDXL generation for a stock-missed scene.

    Returns ``(image_path, seed, note)``. ``image_path`` is set only
    on success; ``note`` always explains what happened — a success
    names the seed, a skip/refusal names the reason (a refused
    model names the approved download command), a failure names
    the error. The caller falls back to the motion-plate proposal
    whenever ``image_path`` is ``None``; nothing here raises.
    Generation runs in a thread (diffusers blocks the event loop).
    """
    avail = local_image.availability()
    if not avail["gpu_available"]:
        return None, None, (
            "Local-image skipped: no GPU available "
            f"({avail['reason']}). "
        )
    if not avail["model_installed"]:
        # Refused, loudly: the message names the approved download
        # command (the model file is absent — never a silent
        # download, never a silent fallback).
        try:
            local_image.require_model()
        except ModelNotInstalledError as exc:
            return None, None, f"Local-image refused: {exc}. "
        return None, None, "Local-image refused: SDXL model not installed. "
    prompt, negative = _local_image_prompt(scene)
    if not prompt:
        return None, None, (
            "Local-image skipped: the scene has no visual description "
            "or narration to prompt from. "
        )
    idx = int(_field(scene, "idx", default=0) or 0)
    try:
        path = await asyncio.to_thread(
            local_image.generate_image,
            prompt,
            negative,
            scene_idx=idx,
            run_id=run_id,
        )
    except Exception as exc:  # noqa: BLE001 — a failed generation falls back
        logger.warning("[ASSET_ROUTER] local-image generation failed: %s", exc)
        return None, None, f"Local-image generation failed ({exc}); "
    seed = local_image.parse_sdxl_seed(path)
    return path, seed, (
        f"Local image generated (SDXL, seed {seed}) at {path}. "
    )


# ── Local-video tier (Phase 3, Gate 8) ────────────────────────────────────

def _local_video_prompt(scene: Any) -> str:
    """Prompt for a Wan generation, from the Visual Director's
    scene record: the visual description first, narration as the
    fallback. (Wan takes no negative prompt in this tier.)"""
    return str(
        _field(scene, "visual_description", default="")
        or _field(scene, "source_text", "narration_text", default="")
        or ""
    ).strip()


async def _try_local_video(
    scene: Any, run_id: str | None
) -> tuple[str | None, int | None, str]:
    """Attempt one Wan generation for a stock- and image-missed scene.

    Returns ``(clip_path, seed, note)``. ``clip_path`` is set only
    on success; ``note`` always explains what happened — a success
    names the seed, a skip/refusal names the reason (a refused
    model names the approved download command), a failure names
    the error, and a kill-condition trip names the kill. The
    caller falls back to the motion-plate proposal whenever
    ``clip_path`` is ``None``; nothing here raises. Generation
    runs in a thread (diffusers blocks the event loop).

    Gates, in order: kill flag → tier adopted (env + registry)
    → scene short (≤ 5 s) → GPU available → model installed →
    prompt present. A long scene is never split here — it stays
    stock / motion-plate; splitting is a render-time decision.
    """
    if local_video.is_killed():
        return None, None, (
            "Local-video skipped: kill condition tripped "
            f"({local_video.kill_reason()}) — tier disabled. "
        )
    if not local_video.tier_enabled():
        return None, None, (
            "Local-video skipped: tier not adopted "
            "(WAN_ENABLED=1 and registry adopted: true both "
            "required; decision PENDING — laptop-only "
            "micro-benchmark). "
        )
    duration = _scene_duration_s(scene)
    if duration > local_video.MAX_SCENE_DURATION_S:
        return None, None, (
            f"Local-video skipped: scene is {duration:.1f}s — over "
            f"the {local_video.MAX_SCENE_DURATION_S:.0f}s local-video "
            "cap (longer scenes are split or stay stock). "
        )
    avail = local_video.availability()
    if not avail["gpu_available"]:
        return None, None, (
            "Local-video skipped: no GPU available "
            f"({avail['reason']}). "
        )
    if not avail["model_installed"]:
        # Refused, loudly: the message names the approved download
        # command (the model files are absent — never a silent
        # download, never a silent fallback).
        try:
            local_video.require_model()
        except ModelNotInstalledError as exc:
            return None, None, f"Local-video refused: {exc}. "
        return None, None, "Local-video refused: Wan model not installed. "
    prompt = _local_video_prompt(scene)
    if not prompt:
        return None, None, (
            "Local-video skipped: the scene has no visual description "
            "or narration to prompt from. "
        )
    idx = int(_field(scene, "idx", default=0) or 0)
    try:
        path = await asyncio.to_thread(
            local_video.generate_video,
            prompt,
            scene_idx=idx,
            run_id=run_id,
        )
    except local_video.KillConditionTriggered as exc:
        logger.error("[ASSET_ROUTER] local-video kill condition: %s", exc)
        return None, None, f"Local-video KILL CONDITION: {exc}. "
    except Exception as exc:  # noqa: BLE001 — a failed generation falls back
        logger.warning("[ASSET_ROUTER] local-video generation failed: %s", exc)
        return None, None, f"Local-video generation failed ({exc}); "
    seed = local_video.parse_wan_seed(path)
    return path, seed, (
        f"Local video generated (Wan 2.1 1.3B, seed {seed}) at {path}. "
    )


# ── The router ───────────────────────────────────────────────────────────────

async def route_scene(
    scene: Any,
    budget: float,
    approvals: Any = None,
    *,
    dry_run: bool = False,
    run_id: str | None = None,
) -> dict:
    """Route ONE scene to its asset tier.

    ``scene`` is a directed-scene dict (``build_shot_plan`` shape) or
    a ``ShotScene`` row — fields are read duck-typed. ``budget`` is
    the Runway credits REMAINING for the plan (the caller decrements
    it per hero scene; see :func:`route_plan`). ``approvals`` marks
    the scenes the user approved for Runway-hero use (see
    :func:`_hero_approved`). Returns ``{asset_source, asset_ref,
    asset_status, reason}`` plus ``allocation_reason``,
    ``credits_cost``, ``visual_score``, ``runway_model``,
    ``queries_tried`` and ``fallback_query``.

    Tier order: stock → local-image → local-video → motion-plate
    fallback → cloud-AI hero (hero only when approved + budgeted
    + not dry-run; hero is checked BEFORE stock so an approved
    hero scene is never silently replaced by a stock clip). ``run_id`` scopes
    the generated-image output directory
    (``generated_videos/<run_id>/``); when omitted, the image goes
    to the ``sdxl`` staging directory.
    """
    idx = int(_field(scene, "idx", default=0) or 0)
    part = str(_field(scene, "part", default="body") or "body").strip().lower()
    duration = _scene_duration_s(scene)
    text = _scene_text(scene)
    provided_score = _field(scene, "visual_score", default=None)
    if provided_score is not None:
        try:
            score = int(provided_score)
        except (TypeError, ValueError):
            score = score_scene_heuristic(text, part, idx).score
    else:
        score = score_scene_heuristic(text, part, idx).score

    base: dict = {
        "visual_score": score,
        "credits_cost": 0.0,
        "runway_model": None,
        "queries_tried": [],
        "fallback_query": None,
    }

    # ── user-upload: the user's own clip is never re-routed ──────────────
    # A scene the user assigned an uploaded clip to keeps it (and its
    # pending/approved status) — no stock search, no generation, no
    # substitution, in dry-run or live.
    if (
        str(_field(scene, "asset_source", default="") or "") == USER_UPLOAD_SOURCE
        and _field(scene, "asset_ref", default=None)
        and str(_field(scene, "asset_status", default="") or "")
        in (UPLOAD_PENDING_STATUS, "matched")
    ):
        reason = "User-uploaded clip kept as assigned (never re-routed)."
        return {
            **base,
            "asset_source": USER_UPLOAD_SOURCE,
            "asset_ref": str(_field(scene, "asset_ref")),
            "asset_status": str(_field(scene, "asset_status")),
            "reason": reason,
            "allocation_reason": reason,
        }

    # ── Dry-run: no provider call at all ─────────────────────────────────
    # Dry-run spends $0 and makes zero external calls (the Phase 1
    # dry-run contract): no stock search, no hero selection. The
    # motion-plate fallback is proposed directly, with the reason
    # saying so — the user still decides it explicitly.
    if dry_run:
        result = _motion_plate_fallback(
            scene,
            "dry-run: no live stock search attempted and no hero "
            "selection (dry-run routing spends $0).",
        )
        return {**base, **result}

    # ── Tier 3 first (hero) — only when approved + budgeted ────────────
    # select_runway_model() already enforces the budget guardrail
    # against the TRUE scene cost (duration x rate): it downgrades
    # gen4.5 → gen4_turbo, then to stock, when credits run short.
    hero_eligible = part == "hook" or score >= 5
    hero_note = ""
    if hero_eligible:
        model, rate = select_runway_model(
            scene_type=part,
            visual_score=score,
            budget_remaining=max(0.0, float(budget or 0.0)),
            duration=duration,
        )
        if model is not None:
            if not _hero_approved(idx, approvals):
                hero_note = (
                    f"Hero {model} was available (score {score}/10) but "
                    "was NOT selected: hero scenes need explicit user "
                    "approval — falling back to stock. "
                )
            else:
                if (part == "hook" or score >= 8) and model == "gen4_turbo":
                    hero_note = (
                        "Budget guardrail downgraded the hero from "
                        "gen4.5 to gen4_turbo. "
                    )
                credits_cost = round(duration * rate, 2)
                reason = (
                    f"{hero_note}Score {score}/10 → {model} "
                    f"({rate} cr/s x {duration:.1f}s = {credits_cost} cr)."
                )
                return {
                    **base,
                    "asset_source": "runway",
                    "asset_ref": f"runway:{model}",
                    "asset_status": "matched",
                    "reason": reason,
                    "allocation_reason": reason,
                    "credits_cost": credits_cost,
                    "runway_model": model,
                }
        elif _hero_approved(idx, approvals):
            # Eligible + approved, but select_runway_model() returned
            # stock — the budget guardrail fired (not even the cheapest
            # model fits the true scene cost). Recorded, not silent.
            cheapest = min(MODEL_CREDITS.values())
            needed = round(duration * cheapest, 2)
            hero_note = (
                f"Hero downgraded to stock by the budget guardrail: "
                f"even the cheapest model needs {needed} cr for this "
                f"{duration:.1f}s scene, {float(budget or 0.0):.1f} cr "
                "remaining. "
            )

    # ── Tier 1: stock ────────────────────────────────────────────────────
    primary_queries, broader_query = _stock_queries(scene)
    queries_tried: list[dict] = []
    for query in primary_queries:
        url, provider = await _try_stock_search(query, queries_tried)
        if url:
            reason = (
                f"{hero_note}Stock match via {provider} for query "
                f"{query!r}."
            )
            return {
                **base,
                "asset_source": "stock",
                "asset_ref": url,
                "asset_status": "matched",
                "reason": reason,
                "allocation_reason": reason,
                "queries_tried": queries_tried,
            }

    # ── One broader stock query, attempted once, result recorded ─────────
    if broader_query and broader_query.lower() not in [
        q.lower() for q in primary_queries
    ]:
        url, provider = await _try_stock_search(broader_query, queries_tried)
        if url:
            reason = (
                f"{hero_note}Stock match via {provider} for the broader "
                f"query {broader_query!r} (primary queries missed)."
            )
            return {
                **base,
                "asset_source": "stock",
                "asset_ref": url,
                "asset_status": "matched",
                "reason": reason,
                "allocation_reason": reason,
                "queries_tried": queries_tried,
                "fallback_query": broader_query,
            }
        broader_note = (
            f"No stock clip matched the primary queries "
            f"{primary_queries!r}; the one broader query "
            f"{broader_query!r} also returned no clips. "
        )
    else:
        broader_note = (
            f"No stock clip matched the primary queries "
            f"{primary_queries!r}; no broader query could be formed. "
        )

    # ── Tier 2: local-image (Phase 3, Gate 5) ─────────────────────
    # Stock missed. Before the motion-plate fallback, try a real
    # generated visual — only when the GPU is available, the model
    # is installed, and this is not a dry-run (dry-run returns
    # above, before any provider call). A failed or refused
    # generation falls back to the motion-plate proposal below,
    # with the reason recorded — never a silent substitution.
    image_path, seed, local_note = await _try_local_image(scene, run_id)
    if image_path:
        reason = (
            f"{hero_note}{broader_note}{local_note}Seed {seed} "
            "recorded in the filename and in job_events, so the "
            "plate can be regenerated exactly."
        )
        return {
            **base,
            "asset_source": "local-image",
            "asset_ref": image_path,
            "asset_status": "matched",
            "reason": reason,
            "allocation_reason": reason,
            "seed": seed,
        }

    # ── Tier 3: local-video (Phase 3, Gate 8, DORMANT) ─────────────
    # Stock missed AND no local image. Try a real generated clip —
    # only when the tier is adopted, the GPU is available, the
    # model is installed, the scene is short (≤ 5 s), and this is
    # not a dry-run. A failed, refused, or kill-tripped generation
    # falls back to the motion-plate proposal below, with the
    # reason recorded — never a silent substitution. A kill trip
    # disables the tier in-process (the note names it).
    video_path, video_seed, video_note = await _try_local_video(scene, run_id)
    if video_path:
        reason = (
            f"{hero_note}{broader_note}{local_note}{video_note}"
            f"Seed {video_seed} recorded in the filename and in "
            "job_events, so the clip can be regenerated exactly."
        )
        return {
            **base,
            "asset_source": "local-video",
            "asset_ref": video_path,
            "asset_status": "matched",
            "reason": reason,
            "allocation_reason": reason,
            "seed": video_seed,
        }
    local_note = f"{local_note}{video_note}"

    # ── Tier 4: exactly one fallback — the motion-plate ─────────────
    result = _motion_plate_fallback(
        scene, f"{hero_note}{broader_note}{local_note}"
    )
    result["queries_tried"] = queries_tried
    result["fallback_query"] = broader_query
    return {**base, **result}


async def route_plan(
    scenes: list[Any],
    *,
    budget: float = 0.0,
    approvals: Any = None,
    dry_run: bool = False,
    run_id: str | None = None,
) -> tuple[list[dict], list[str]]:
    """Route every scene of a plan, in idx order.

    The Runway budget is shared: each hero scene's ``credits_cost``
    is subtracted from the remaining budget before the next scene is
    routed, so the plan can never commit more hero credits than it
    has. ``run_id`` scopes generated-image output (see
    :func:`route_scene`). Returns ``(results, warnings)`` —
    ``results`` aligned with the input scene order, ``warnings``
    the plan-level warnings (today: the motion-plate cap, surfaced
    with its count, never applied silently).
    """
    remaining = max(0.0, float(budget or 0.0))
    order = sorted(
        range(len(scenes)),
        key=lambda i: int(_field(scenes[i], "idx", default=i) or i),
    )
    results: list[dict | None] = [None] * len(scenes)
    for i in order:
        result = await route_scene(
            scenes[i], remaining, approvals, dry_run=dry_run, run_id=run_id
        )
        if result["asset_source"] == "runway":
            remaining -= float(result["credits_cost"] or 0.0)
            remaining = max(0.0, remaining)
        results[i] = result
    plate_count = sum(
        1
        for r in results
        if r is not None
        and r["asset_source"] == "motion-plate"
        and r["asset_status"] == "fallback-proposed"
    )
    warnings: list[str] = []
    if plate_count > MAX_NON_STOCK_SCENES:
        warnings.append(
            f"{plate_count} scenes need motion-plate fallbacks, above "
            f"the render path's cap of {MAX_NON_STOCK_SCENES} "
            "motion-plate scenes (video_pipeline.py:876) — the cap "
            "counts plates only, not generated visuals (local-image "
            "/ local-video scenes are real visuals and do not count "
            "against it). The fallbacks are still proposed (the cap "
            "is surfaced, not applied silently), but expect the "
            "render to need the cap raised or scenes re-cut to stock."
        )
    return [r for r in results if r is not None], warnings


def plan_routing_warnings(scenes: list[Any]) -> list[str]:
    """Plan-level routing warnings derived from STORED scene rows
    (dicts or ``ShotScene`` rows): the motion-plate cap, with its
    count. Pure — no provider calls, safe to call on every GET.

    Gate 5 cap-rule change: the cap counts motion-plate scenes
    (plates) ONLY. A generated visual (``local-image`` /
    ``local-video``) is a real visual, not filler, and does NOT
    count against the 2-scene cap."""
    plate_count = sum(
        1
        for s in scenes
        if str(_field(s, "asset_source", default="") or "")
        == "motion-plate"
        and str(_field(s, "asset_status", default="") or "")
        == "fallback-proposed"
    )
    if plate_count > MAX_NON_STOCK_SCENES:
        return [
            f"{plate_count} scenes need motion-plate fallbacks, above "
            f"the render path's cap of {MAX_NON_STOCK_SCENES} "
            "motion-plate scenes (video_pipeline.py:876) — the cap "
            "counts plates only, not generated visuals (local-image "
            "/ local-video scenes do not count against it). The "
            "fallbacks are still proposed (the cap is surfaced, not "
            "applied silently)."
        ]
    return []


def apply_routing(scene_row: Any, result: dict) -> None:
    """Apply one router result to a ``ShotScene`` row (in place, no
    commit — the caller commits).

    ``fallback_reason`` is set when a fallback is proposed; when a
    scene routes to matched, an existing ``fallback_reason`` is KEPT
    as the scene's history (Gate 4 rule — a discarded fallback keeps
    its reason). Routing never touches ``approved``: only the user
    (approve / approve-fallback) approves a scene.
    """
    scene_row.asset_source = result["asset_source"]
    scene_row.asset_ref = result["asset_ref"]
    scene_row.asset_status = result["asset_status"]
    if result["credits_cost"] is not None:
        scene_row.credits_cost = float(result["credits_cost"])
    if result.get("visual_score") is not None:
        scene_row.visual_score = int(result["visual_score"])
    if result["asset_status"] == "fallback-proposed":
        scene_row.fallback_reason = result["reason"]
    elif result["asset_status"] == "unmatched":
        scene_row.fallback_reason = result["reason"]


async def record_local_image_event(
    session,
    *,
    job_id,
    scene_idx: int,
    image_path: str,
    seed: int | None,
) -> None:
    """Append the audit-trail row for a generated SDXL plate.

    Phase 3, Gate 5: the seed is recorded in the filename AND here,
    so a plate can be regenerated exactly. The caller's transaction
    is NOT committed here; the caller commits.
    """
    await record_job_event(
        session,
        job_id=job_id,
        stage="asset-router",
        status="local-image",
        detail=(
            f"scene {scene_idx} local image (SDXL): {image_path} "
            f"(seed {seed if seed is not None else 'unknown'})"
        ),
    )


async def record_local_video_event(
    session,
    *,
    job_id,
    scene_idx: int,
    clip_path: str,
    seed: int | None,
) -> None:
    """Append the audit-trail row for a generated Wan clip.

    Phase 3, Gate 8: the seed is recorded in the filename AND here,
    so a clip can be regenerated exactly. The caller's transaction
    is NOT committed here; the caller commits.
    """
    await record_job_event(
        session,
        job_id=job_id,
        stage="asset-router",
        status="local-video",
        detail=(
            f"scene {scene_idx} local video (Wan 2.1 1.3B): {clip_path} "
            f"(seed {seed if seed is not None else 'unknown'})"
        ),
    )


async def record_hero_clip_event(
    session,
    *,
    job_id,
    scene_idx: int,
    clip_path: str,
    credits: float,
) -> None:
    """Append the audit-trail row for a downloaded Runway hero clip.

    Phase 3, Gate 2: the hero clip is generated at render time (the
    router never sees the downloaded file — it only decides the tier),
    so the render worker calls this right after each download. The
    event names the scene, the file that came from Runway, and the
    credits it burned, so the audit trail shows which clip is a
    Runway clip. The caller's transaction is NOT committed here; the
    caller commits. No tier-order change: the hero path stays
    approval-gated and budget-checked by :func:`route_scene` /
    :func:`route_plan` above.
    """
    await record_job_event(
        session,
        job_id=job_id,
        stage="shot-plan-render",
        status="hero-clip",
        detail=(
            f"scene {scene_idx} hero clip from Runway: {clip_path} "
            f"({float(credits or 0.0):.2f} credits)"
        ),
    )
