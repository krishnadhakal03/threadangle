"""Style presets for the video form (issue #145).

A preset bundles the script format and caption style that make up one
look. The approved chair-stand "Myth vs Data" preset is FIRST and the
default. Only values the pipeline really consumes are wired
(``format``, ``caption_style``); the rest (``narration_wpm``,
``beat_pause_s``, ``safe_zones``) are documented targets that the
script planner / QA already measure against. ``music_bed`` is ``None``
on purpose: the repo has no music-bed engine or licensed bed, so none
is claimed.
"""
from __future__ import annotations

from typing import Optional

MUSIC_BED_NOTE = (
    "No music bed: the repo has no music-bed engine or licensed track "
    "yet, so the render has narration only."
)

STYLE_PRESETS: dict[str, dict] = {
    "chair_stand_myth_vs_data": {
        "label": "Chair-stand · Myth vs Data",
        "description": (
            "4-beat arc: claim → basics → twist/counterfactual → "
            "verdict + dare. Gold/amber captions, safe zones ≥220px "
            "top / ≥500px bottom, 150–165 WPM, ~0.65s beat pauses."
        ),
        "format": "myth_vs_data",
        "caption_style": "chair_stand",
        "narration_wpm": [150, 165],
        "beat_pause_s": 0.65,
        "safe_zones": {"top_px": 220, "bottom_px": 500},
        "music_bed": None,
        "music_bed_note": MUSIC_BED_NOTE,
    },
    "bodytruth_test": {
        "label": "BodyTruth Test",
        "description": (
            "Hook → test setup → attempt/struggle → result reveal → "
            "loop dare (the original format)."
        ),
        "format": "bodytruth_test",
        "caption_style": "chair_stand",
        "narration_wpm": None,
        "beat_pause_s": None,
        "safe_zones": {"top_px": 220, "bottom_px": 500},
        "music_bed": None,
        "music_bed_note": MUSIC_BED_NOTE,
    },
}

DEFAULT_STYLE_PRESET = next(iter(STYLE_PRESETS))


def list_style_presets() -> list[dict]:
    """Presets in display order (chair-stand FIRST)."""
    return [{"key": k, **v} for k, v in STYLE_PRESETS.items()]


def resolve_style_preset(key: Optional[str]) -> dict:
    """Return the preset dict (with ``key``). Unknown -> ValueError."""
    name = str(key or "").strip().lower().replace("-", "_")
    if name not in STYLE_PRESETS:
        raise ValueError(
            f"unknown style preset {key!r}; choose one of "
            f"{', '.join(STYLE_PRESETS)}"
        )
    return {"key": name, **STYLE_PRESETS[name]}
