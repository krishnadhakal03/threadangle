"""Gate 1 — GPU status endpoint tests (Phase 3).

The endpoint returns the real capability JSON: on this VM
``available: False`` with a reason. The router is also asserted to
be registered on the real app under its exact path.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from routes.gpu import router as gpu_router  # noqa: E402
from utils import gpu_capability  # noqa: E402


@pytest.fixture
def client():
    gpu_capability.clear_capability_cache()
    app = FastAPI()
    app.include_router(gpu_router)
    with TestClient(app) as test_client:
        yield test_client
    gpu_capability.clear_capability_cache()


def test_gpu_status_returns_real_capability_on_this_vm(client):
    """On this VM: available False + reason, NVENC/RAM fields present."""
    resp = client.get("/api/generate/video/gpu-status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is False
    assert body["reason"], "no-GPU response must name the reason"
    assert body["health"] == "no-gpu"
    assert body["torch_cuda_available"] is False
    assert body["gpu_model"] is None
    assert "nvenc_available" in body
    assert "ram_total_mb" in body
    assert body["current_job"] is None
    assert body["gpu_max_vram_mb"] == 7168


def test_gpu_status_is_read_only(client):
    """POST to the read-only endpoint is not allowed (no job control)."""
    resp = client.post("/api/generate/video/gpu-status", json={})
    assert resp.status_code == 405


def test_gpu_status_registered_on_main_app():
    """The real app serves the endpoint at its exact path."""
    import main as app_main

    paths = {
        getattr(route, "path", None) for route in app_main.app.routes
    }
    assert "/api/generate/video/gpu-status" in paths
