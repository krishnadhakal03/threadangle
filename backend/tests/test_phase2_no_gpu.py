"""Gate 6 — R7 guard (plan §8 R7): no GPU / Remotion in Phase 2.

Phase 2 is CPU-only by design (stock → motion-plate → cloud-AI-hero;
local tiers are Phase 3, Remotion is Phase 4). This test greps every
new Phase 2 module for torch / Remotion / CUDA imports and fails if
any are present, so scope creep into Phase 3/4 cannot land silently.

The check is import-shaped on purpose: a comment that merely
mentions torch (e.g. "no torch here") is fine; an actual import is
not. The module list is the plan §5 inventory plus the Gate 6
worker and the creative router.

Phase 3, Gate 1 — NARROWED, not deleted: the ban stays on the 9
Phase 2 modules, and torch/diffusers imports are allowed ONLY in
the new Phase 3 modules (``PHASE3_GPU_ALLOWLIST``). A test below
asserts the allowlist is exactly those files — adding a module to
it is a deliberate, reviewed change, not a quiet widening.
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

# Phase 3, Gate 1 — the ONLY modules allowed to import torch /
# diffusers / CUDA (plan §4 Gate 1). Every other backend module must
# stay GPU-free, and the 9 Phase 2 modules above stay banned. The
# allowlist is asserted exactly (see the test below); Gate 1 creates
# the first three, Gates 3–5 and 7–8 create the rest.
PHASE3_GPU_ALLOWLIST = [
    "gpu_capability.py",
    "gpu_scheduler.py",
    "model_registry.py",
    "local_image.py",
    "local_video.py",
    "local_tts.py",
    "local_upscale.py",
    "video_encoder.py",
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


def test_phase3_gpu_allowlist_is_exactly_the_planned_files():
    """Gate 1 (R7 narrowed): the torch allowlist is exactly the 8
    Phase 3 modules from the plan — no more, no fewer, no renames.
    Widening it is a deliberate, reviewed change, not a quiet edit."""
    assert PHASE3_GPU_ALLOWLIST == [
        "gpu_capability.py",
        "gpu_scheduler.py",
        "model_registry.py",
        "local_image.py",
        "local_video.py",
        "local_tts.py",
        "local_upscale.py",
        "video_encoder.py",
    ]


def test_phase3_allowlist_does_not_overlap_phase2_modules():
    """No Phase 2 module may ever appear on the GPU allowlist."""
    phase2_names = {p.name for p in PHASE2_MODULES}
    assert not (phase2_names & set(PHASE3_GPU_ALLOWLIST))
    assert all(
        name.endswith(".py") and "/" not in name and "\\" not in name
        for name in PHASE3_GPU_ALLOWLIST
    )


def test_existing_allowlist_files_are_on_the_allowlist():
    """The Phase 3 modules that exist are all allowlisted — and
    none of them imports torch at module top level (lazy only), so
    the backend still boots with no torch installed. Gate 1 created
    the first three; Gate 4 creates video_encoder.py; Gate 5
    creates local_image.py; Gate 6 creates local_upscale.py;
    Gate 7 creates local_tts.py; Gate 8 creates local_video.py."""
    existing = [
        BACKEND_DIR / "utils" / name
        for name in PHASE3_GPU_ALLOWLIST
        if (BACKEND_DIR / "utils" / name).exists()
    ]
    assert {p.name for p in existing} == {
        "gpu_capability.py",
        "gpu_scheduler.py",
        "model_registry.py",
        "video_encoder.py",
        "local_image.py",
        "local_upscale.py",
        "local_tts.py",
        "local_video.py",
    }
    for path in existing:
        # A top-level import starts at column 0; the Gate 1 modules
        # import torch only inside functions (indented), never there.
        top_level_torch = [
            f"{path.name}:{lineno}: {line.strip()}"
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), start=1
            )
            if line
            and not line[0].isspace()
            and _FORBIDDEN_IMPORT.search(line)
        ]
        assert not top_level_torch, (
            "top-level torch/diffusers import in a Gate 1 module "
            "(torch must be imported lazily, inside functions):\n"
            + "\n".join(top_level_torch)
        )
