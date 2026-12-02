"""Phase 3, Gate 1 — GPU capability endpoint (read-only).

``GET /api/generate/video/gpu-status`` returns the live capability
snapshot from ``utils.gpu_capability`` plus the heavy job currently
holding the GPU slot (if any).

Capability reporting only: no spend, no job control, no auth change.
On a machine with no GPU it returns ``available: False`` with the
reason — that is the correct answer there, not an error.
"""
from __future__ import annotations

from fastapi import APIRouter

from utils.gpu_capability import get_gpu_capability
from utils.gpu_scheduler import get_current_job

router = APIRouter(prefix="/api/generate/video", tags=["GPU"])


@router.get("/gpu-status")
async def gpu_status() -> dict:
    """GPU model, VRAM total/free, driver, torch CUDA, NVENC, current job."""
    capability = get_gpu_capability()
    return {**capability, "current_job": get_current_job()}
