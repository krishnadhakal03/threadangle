"""Gate 6 — R7 guard (plan §8 R7): no GPU / Remotion in Phase 2.

Phase 2 is CPU-only by design (stock → motion-plate → cloud-AI-hero;
local tiers are Phase 3, Remotion is Phase 4). This test greps every
new Phase 2 module for torch / Remotion / CUDA imports and fails if
any are present, so scope creep into Phase 3/4 cannot land silently.

The check is import-shaped on purpose: a comment that merely
mentions torch (e.g. "no torch here") is fine; an actual import is
not. The module list is the plan §5 inventory plus the Gate 6
worker and the creative router.
"""
from __future__ import annotations

import re
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]

# Plan §5 inventory + Gate 6 worker + the creative router.
PHASE2_MODULES = [
    BACKEND_DIR / "utils" / "hook_engine.py",
    BACKEND_DIR / "utils" / "tts_calibration.py",
    BACKEND_DIR / "utils" / "script_planner.py",
    BACKEND_DIR / "utils" / "story_analyzer.py",
    BACKEND_DIR / "utils" / "visual_director.py",
    BACKEND_DIR / "utils" / "evidence_director.py",
    BACKEND_DIR / "utils" / "asset_router.py",
    BACKEND_DIR / "utils" / "shot_plan_render.py",
    BACKEND_DIR / "routes" / "creative.py",
]

# An import statement that pulls in a GPU / Remotion dependency:
# `import torch`, `from torch import nn`, `import remotion`, ... —
# the forbidden name appears anywhere in the statement. Comments
# and string literals that merely mention the names do not match
# (the regex is anchored to an import statement, and the name must
# be a whole word — `torch_free` does not match).
_FORBIDDEN_IMPORT = re.compile(
    r"^\s*(?:import|from)\b.*\b(torch|remotion|cuda|diffusers)\b",
    re.IGNORECASE,
)


def test_phase2_modules_have_no_torch_or_remotion_imports():
    """R7: no torch / Remotion / CUDA import in any Phase 2 module."""
    offenders: list[str] = []
    for path in PHASE2_MODULES:
        assert path.exists(), f"Phase 2 module missing: {path}"
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if _FORBIDDEN_IMPORT.search(line):
                offenders.append(f"{path.name}:{lineno}: {line.strip()}")
    assert not offenders, (
        "R7 violation — GPU/Remotion imports in Phase 2 modules "
        "(local tiers are Phase 3, Remotion is Phase 4):\n"
        + "\n".join(offenders)
    )
