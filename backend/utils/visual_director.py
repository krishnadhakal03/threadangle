"""Visual Director — Gate 3, ThreadAngle 2.0 Phase 2.

Input: a story object (from :mod:`utils.story_analyzer`) + the script
plan beats. Output: ``ScenePlan`` rows as plain dicts, plus
continuity notes stored on the plan.

This module makes NO provider call. It reuses the existing layout —
:class:`utils.video_pipeline.ScenePlan` (imported, not redefined)
and :func:`utils.video_pipeline.build_scene_plan` — then enriches
each row with a BodyTruth treatment (``visual_description``,
``keywords``, ``energy``), a ``visual_score`` from the existing
:func:`utils.visual_scoring.score_scene_heuristic` (not rebuilt —
the hook scene already scores 10 on position via that heuristic),
an ``allocation_reason``, and a ``hero`` flag on the hook scene.

Continuity notes (same subject / palette / style across scenes) are
stored on the plan so Gate 4's Shot Plan can show them per scene and
the Asset Router (Gate 5) can keep the look consistent.
"""
from __future__ import annotations

import re

from utils.video_pipeline import ScenePlan, ScriptParts, build_scene_plan
from utils.visual_scoring import score_scene_heuristic

# The look every scene shares: one subject, one palette, one style.
CONTINUITY_PALETTE = "teal and white, high contrast, same across all scenes"
CONTINUITY_STYLE = (
    "real-person demo, vertical 9:16, same subject on camera throughout, "
    "on-screen text minimal and never over the speaker"
)

#: Energy per scene part — the pacing the retention curve needs.
_ENERGY_BY_PART = {
    "hook": "urgency",
    "body": "curiosity",
    "cta": "confidence",
}

#: Deterministic visual treatment per part. The hook scene is the
#: hero: the viewer must see the test happening in the first frame.
_TREATMENT_BY_PART = {
    "hook": (
        "Hero close-up: the subject mid-test, struggling, same framing "
        "as every later scene — the viewer sees the test, not a title card"
    ),
    "body": (
        "Same subject, same room, same framing: the attempt in progress, "
        "effort visible, no cutaway to a different person or place"
    ),
    "cta": (
        "Same subject, same framing, relieved and direct to camera: "
        "the loop dare, delivered as a challenge, not a card"
    ),
}

#: Why this scene gets its treatment — shown in the Shot Plan so the
#: user can judge the allocation instead of trusting it blindly.
_ALLOCATION_BY_PART = {
    "hook": (
        "Hero scene: the first 3 seconds decide whether the Short is "
        "watched, so this scene gets the strongest visual — the test "
        "itself, mid-attempt."
    ),
    "body": (
        "Supporting scene: carries the attempt and the evidence; the "
        "visual stays on the same subject so the viewer never re-orients."
    ),
    "cta": (
        "Loop scene: the dare that makes the video loop; the visual is "
        "the subject inviting the viewer in, not a generic end card."
    ),
}

_BODY_NOUNS = {
    "test", "grip", "strength", "chair", "stand", "walk", "walking",
    "speed", "leg", "legs", "heart", "muscle", "muscles", "brain",
    "body", "balance", "blood", "pressure", "bone", "bones", "sleep",
    "age", "health", "fitness", "push-up", "pushup", "sit", "squat",
    "lung", "lungs", "knee", "knees", "hip", "hips", "shoulder",
    "arm", "arms", "hand", "hands", "stamina", "flexibility",
    "posture", "spine", "joint", "joints", "breath", "breathing",
}


def _scene_type(part: str) -> str:
    """Heuristic scene type for ``score_scene_heuristic``: hook /
    body / cta — the same vocabulary the scorer already uses."""
    return part if part in ("hook", "cta") else "body"


def _keywords_for(text: str, topic: str) -> list[str]:
    """Deterministic keywords: body nouns present in the scene text,
    plus the topic's words — the Asset Router (Gate 5) searches on
    these, so they must come from the script, not a model."""
    words = re.findall(r"[a-z][a-z\-']+", (text or "").lower())
    found = [w for w in dict.fromkeys(words) if w in _BODY_NOUNS]
    for word in re.findall(r"[a-z][a-z\-']+", (topic or "").lower()):
        if word not in found and len(word) > 2:
            found.append(word)
    return found[:8] or ["body", "test"]


def _parts_from_beats(beats: list[dict]) -> ScriptParts:
    """Map planner beats onto the ScriptParts layout input: the hook
    beat is the hook, the loop beat is the CTA, everything between is
    the body. ``build_scene_plan`` owns the timing."""
    hook = ""
    body_bits: list[str] = []
    cta = ""
    for beat in beats or []:
        text = str((beat or {}).get("text") or "").strip()
        role = str((beat or {}).get("role") or "")
        if role == "hook" and not hook:
            hook = text
        elif role == "loop":
            cta = text
        elif text:
            body_bits.append(text)
    if not cta and body_bits:
        cta = body_bits.pop()
    return ScriptParts(
        hook=hook or "Watch this!",
        body=" ".join(body_bits),
        cta=cta or "Follow for more!",
    )


def scene_to_dict(scene: ScenePlan, *, hero: bool = False) -> dict:
    """Public shape of one directed scene: the dataclass fields plus
    the Gate 3 enrichment (``hero``, ``scene_type``,
    ``allocation_reason``) and the layout role label."""
    return {
        "idx": scene.idx,
        "start": scene.start,
        "end": scene.end,
        "part": scene.part,
        "role_label": getattr(scene, "role_label", scene.part),
        "source_text": scene.source_text,
        "subtitle": scene.subtitle,
        "visual_description": scene.visual_description,
        "keywords": list(scene.keywords or []),
        "energy": scene.energy,
        "visual_score": scene.visual_score,
        "allocation_reason": scene.allocation_reason,
        "hero": hero,
        "scene_type": _scene_type(scene.part),
        "clip_url": scene.clip_url,
        "clip_path": scene.clip_path,
        "use_runway": scene.use_runway,
        "credits_cost": scene.credits_cost,
        "runway_model": scene.runway_model,
    }


def build_shot_plan(
    story: dict, beats: list[dict], total_seconds: float, topic: str
) -> dict:
    """Direct the visuals for one story: layout via the existing
    ``build_scene_plan``, then enrich every row.

    Returns ``{"scenes": [...], "continuity_notes": {...},
    "hero_scene_idx": int}``. The hook scene (index 0) is flagged
    hero and scores 10 via the existing heuristic — asserted by test,
    not reimplemented here.
    """
    parts = _parts_from_beats(beats)
    duration = int(round(float(total_seconds or 0) or 12))
    scenes = build_scene_plan(parts, duration_seconds=duration)

    directed: list[dict] = []
    for position, scene in enumerate(scenes):
        scene_type = _scene_type(scene.part)
        scored = score_scene_heuristic(
            scene.source_text, scene_type, scene_index=position
        )
        # Treatment: the part template, grounded in this scene's own
        # words (first clause) so the description is about THIS beat,
        # not a generic card.
        first_clause = (scene.source_text or "").split(".")[0].strip()
        scene.visual_description = (
            f"{_TREATMENT_BY_PART.get(scene.part, _TREATMENT_BY_PART['body'])} "
            f"— beat: {first_clause[:120]}"
        )
        scene.keywords = _keywords_for(scene.source_text, topic)
        scene.energy = _ENERGY_BY_PART.get(scene.part, "curiosity")
        scene.visual_score = scored.score
        scene.allocation_reason = _ALLOCATION_BY_PART.get(
            scene.part, _ALLOCATION_BY_PART["body"]
        )
        directed.append(
            scene_to_dict(scene, hero=(position == 0))
        )

    core_claim = str((story or {}).get("core_claim") or "")
    continuity_notes = {
        "subject": topic.strip(),
        "palette": CONTINUITY_PALETTE,
        "style": CONTINUITY_STYLE,
        "core_claim": core_claim,
        "notes": [
            f"Same subject on camera in every scene — the {topic.strip()} "
            "is demonstrated by one person, not stock strangers.",
            "Same palette and style across scenes: " + CONTINUITY_PALETTE + ".",
            "Same framing throughout: vertical 9:16, subject centred, "
            "no scene cuts to a different room or person.",
            "Hero scene (scene 1) opens mid-test — the payoff number is "
            "held until the payoff scene, never shown in the hero.",
        ],
    }
    return {
        "scenes": directed,
        "continuity_notes": continuity_notes,
        "hero_scene_idx": 0 if directed else None,
    }
