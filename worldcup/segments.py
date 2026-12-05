"""
worldcup/segments.py — segment timelines shared by build_wc, narration and capcut_builder.

Moved out of capcut_builder.py in Issue #122 so the MP4 path does not depend on
the CapCut pipeline (backend/capcut_pipeline).
"""
from __future__ import annotations

SEGMENTS: list[tuple[str, float]] = [
    ("hook",    3.0),
    ("history", 8.0),
    ("player",  5.0),   # player_0
    ("player",  5.0),   # player_1
    ("player",  5.0),   # player_2
    ("group",   6.0),
    ("cta",     5.0),
]  # total 37s — 1080×1920 portrait (Shorts)

SEGMENTS_LONG: list[tuple[str, float]] = [
    ("hook",     10.0),
    ("history",  25.0),
    ("player",   18.0),  # player_0
    ("player",   18.0),  # player_1
    ("player",   18.0),  # player_2
    ("group",    18.0),
    ("cta",      10.0),
]  # total 117s ≈ 2 min — 1920×1080 landscape (long-form)
