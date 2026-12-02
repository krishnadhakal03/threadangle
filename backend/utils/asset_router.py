"""Asset Router (Phase 2, Gate 5) — stock → motion-plate → cloud-AI hero.

Tier order (plan §Gate 5, §3 F8):
  1. **Stock** — reuse ``_search_pexels_video()`` /
     ``_search_pixabay_video()`` from ``utils.video_pipeline``
     (imported, not reimplemented). A match sets
     ``asset_source=stock``, ``asset_status=matched``.
  2. **Motion-plate** — the existing Pillow card builders (the
     non-stock path in ``video_pipeline.py``). A motion-plate is
     NEVER a silent match: it is proposed as exactly one fallback
     per unmatched scene (``asset_status=fallback-proposed``,
     ``asset_ref=None``) and must be approved by the user (Gate 4's
     ``approve-fallback`` endpoint) before the plan can render.
     The ``max_non_stock_scenes = 2`` cap (``video_pipeline.py:876``)
     is surfaced as a plan-level warning with the count, never
     applied silently.
  3. **Cloud-AI hero** — ``select_runway_model()``
     (``utils.visual_scoring``): hook scene or score >= 8, budget
     guardrail against the TRUE scene cost, approval-gated (the
     caller must mark hero scenes approved — see ``approvals``),
     ledgered via ``record_costs()`` by the endpoint layer (the
     router itself writes no ledger rows; it returns the planned
     ``credits_cost``). Hero only; never the default.

No local tiers in Phase 2. SDXL / Wan images and video are Phase 3
and do not appear in the router or in the ``asset_source`` enum
(``stock | motion-plate | runway`` only).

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

import logging
from typing import Any

from utils.cost import record_job_event
from utils.video_pipeline import _search_pexels_video, _search_pixabay_video
from utils.visual_scoring import MODEL_CREDITS, score_scene_heuristic, select_runway_model

logger = logging.getLogger(__name__)

# ── Constants ────────────────────────────────────────────────────────────────
#: Phase 2 asset sources only — no local tiers (Phase 3).
ASSET_SOURCES = ("stock", "motion-plate", "runway")
#: Mirrors the non-stock cap in video_pipeline.py:876
#: (``max_non_stock_scenes = 2`` inside ``_apply_scene_asset_strategy``).
#: The router SURFACES it as a warning; it never silently drops a fallback.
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


# ── The router ───────────────────────────────────────────────────────────────

async def route_scene(
    scene: Any,
    budget: float,
    approvals: Any = None,
    *,
    dry_run: bool = False,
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

    Tier order: stock → motion-plate fallback → cloud-AI hero (hero
    only when approved + budgeted + not dry-run; hero is checked
    BEFORE stock so an approved hero scene is never silently
    replaced by a stock clip).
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

    # ── Tier 2: exactly one fallback — the motion-plate ─────────────────
    result = _motion_plate_fallback(scene, f"{hero_note}{broader_note}")
    result["queries_tried"] = queries_tried
    result["fallback_query"] = broader_query
    return {**base, **result}


async def route_plan(
    scenes: list[Any],
    *,
    budget: float = 0.0,
    approvals: Any = None,
    dry_run: bool = False,
) -> tuple[list[dict], list[str]]:
    """Route every scene of a plan, in idx order.

    The Runway budget is shared: each hero scene's ``credits_cost``
    is subtracted from the remaining budget before the next scene is
    routed, so the plan can never commit more hero credits than it
    has. Returns ``(results, warnings)`` — ``results`` aligned with
    the input scene order, ``warnings`` the plan-level warnings
    (today: the motion-plate cap, surfaced with its count, never
    applied silently).
    """
    remaining = max(0.0, float(budget or 0.0))
    order = sorted(
        range(len(scenes)),
        key=lambda i: int(_field(scenes[i], "idx", default=i) or i),
    )
    results: list[dict | None] = [None] * len(scenes)
    for i in order:
        result = await route_scene(
            scenes[i], remaining, approvals, dry_run=dry_run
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
            f"the render path's cap of {MAX_NON_STOCK_SCENES} non-stock "
            "scenes (video_pipeline.py:876) — the fallbacks are still "
            "proposed (the cap is surfaced, not applied silently), but "
            "expect the render to need the cap raised or scenes "
            "re-cut to stock."
        )
    return [r for r in results if r is not None], warnings


def plan_routing_warnings(scenes: list[Any]) -> list[str]:
    """Plan-level routing warnings derived from STORED scene rows
    (dicts or ``ShotScene`` rows): the motion-plate cap, with its
    count. Pure — no provider calls, safe to call on every GET."""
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
            f"the render path's cap of {MAX_NON_STOCK_SCENES} non-stock "
            "scenes (video_pipeline.py:876) — the fallbacks are still "
            "proposed (the cap is surfaced, not applied silently)."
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
