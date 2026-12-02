"""Gate 1 — GPU-aware render guard tests (Phase 3).

The slot becomes GPU-aware: a GPU job reserves the GPU as well as
the render slot, and a second job (GPU or CPU) still gets 429 +
``Retry-After: 60``. Default stays 1 concurrent render; the 429
contract is unchanged.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils import gpu_scheduler, render_guard  # noqa: E402


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_VIDEO_RENDERS", "1")
    render_guard.reset_render_guard_for_tests()
    yield
    render_guard.reset_render_guard_for_tests()


def test_cpu_job_still_gets_429_when_slot_busy():
    """Unchanged contract: a second CPU job gets 429 + Retry-After: 60."""
    async def _run():
        token = await render_guard.acquire_render_slot()
        try:
            with pytest.raises(HTTPException) as excinfo:
                await render_guard.acquire_render_slot()
            assert excinfo.value.status_code == 429
            assert excinfo.value.headers.get("Retry-After") == "60"
        finally:
            await render_guard.release_render_slot(token)

    asyncio.run(_run())


def test_gpu_job_reserves_gpu_slot_too():
    """A GPU render holds the GPU slot; releasing frees both."""
    async def _run():
        token = await render_guard.acquire_render_slot(
            use_gpu=True, gpu_vram_mb=1024
        )
        try:
            assert gpu_scheduler.get_current_job() is not None
            # A second GPU job is refused (GPU busy) with the same 429.
            with pytest.raises(HTTPException) as excinfo:
                await render_guard.acquire_render_slot(
                    use_gpu=True, gpu_vram_mb=1024
                )
            assert excinfo.value.status_code == 429
            assert excinfo.value.headers.get("Retry-After") == "60"
        finally:
            await render_guard.release_render_slot(token)
        assert gpu_scheduler.get_current_job() is None
        # After release, a new GPU job can acquire again.
        token2 = await render_guard.acquire_render_slot(
            use_gpu=True, gpu_vram_mb=1024
        )
        await render_guard.release_render_slot(token2)

    asyncio.run(_run())


def test_gpu_job_does_not_block_cpu_job_after_release():
    """GPU release frees the render slot for a plain CPU job."""
    async def _run():
        token = await render_guard.acquire_render_slot(
            use_gpu=True, gpu_vram_mb=1024
        )
        await render_guard.release_render_slot(token)
        cpu_token = await render_guard.acquire_render_slot()
        await render_guard.release_render_slot(cpu_token)

    asyncio.run(_run())


def test_gpu_request_over_budget_gets_429_and_frees_render_slot():
    """A GPU request over the VRAM budget is refused — and the render
    slot is given back, not leaked (a CPU job can take it right after)."""
    async def _run():
        with pytest.raises(HTTPException) as excinfo:
            await render_guard.acquire_render_slot(
                use_gpu=True, gpu_vram_mb=7168  # + 800 headroom > 7168 budget
            )
        assert excinfo.value.status_code == 429
        # The render slot was released again: a CPU job acquires cleanly.
        token = await render_guard.acquire_render_slot()
        await render_guard.release_render_slot(token)

    asyncio.run(_run())


def test_render_slot_context_manager_releases_gpu():
    """The render_slot() helper releases the GPU slot on exit."""
    async def _run():
        async with render_guard.render_slot(use_gpu=True, gpu_vram_mb=1024):
            assert gpu_scheduler.get_current_job() is not None
        assert gpu_scheduler.get_current_job() is None

    asyncio.run(_run())
