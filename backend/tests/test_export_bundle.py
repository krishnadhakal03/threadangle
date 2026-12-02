"""Phase 4, Gate 2 — export bundle endpoint tests.

``GET /api/generate/video/{generation_id}/export-bundle`` did NOT
exist before Gate 2 (verified by grep: only the three separate
downloads existed — MP4, thumbnail, metadata in history). These
tests drive the endpoint through the real app (conftest
``auth_client`` + ``test_db`` share one isolated DB) with the
generated-files root pointed at a tmp dir.
"""
from __future__ import annotations

import io
import json
import os
import sys
import zipfile
from pathlib import Path

import pytest
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

import routes.generate as generate_module  # noqa: E402
from models import Generation, User  # noqa: E402


@pytest.fixture
def generated_dir(tmp_path, monkeypatch):
    """Point the generated-files root at a tmp dir for one test."""
    root = tmp_path / "generated_videos"
    root.mkdir()
    monkeypatch.setattr(generate_module, "generated_root", lambda: root)
    return root


async def _owner_id(test_db):
    async with test_db() as session:
        owner = (
            await session.execute(
                select(User).where(User.email == "test@example.com")
            )
        ).scalar_one()
        return owner.id


async def _seed_generation(
    test_db, owner_id, *, video_file="vid_test.mp4",
    video_thumbnail="vid_test.jpg", status="success", topic="chair-stand test",
):
    async with test_db() as session:
        gen = Generation(
            user_id=owner_id,
            input_type="text",
            input_content=topic,
            topic=topic,
            status=status,
            video_file=video_file,
            video_thumbnail=video_thumbnail,
            video_duration_seconds=6,
            total_cost_usd=0.0,
        )
        session.add(gen)
        await session.commit()
        await session.refresh(gen)
        return gen.id


def _zip_members(resp):
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        return {name: zf.read(name) for name in zf.namelist()}


async def test_export_bundle_zip_contains_mp4_thumbnail_metadata(
    auth_client, test_db, generated_dir
):
    """Happy path: zip has the MP4 bytes, the thumbnail bytes, and a
    metadata.json naming the generation."""
    video_bytes = b"fake-mp4-bytes"
    thumb_bytes = b"fake-jpg-bytes"
    (generated_dir / "vid_test.mp4").write_bytes(video_bytes)
    (generated_dir / "vid_test.jpg").write_bytes(thumb_bytes)
    owner_id = await _owner_id(test_db)
    gen_id = await _seed_generation(test_db, owner_id)

    resp = await auth_client.get(f"/api/generate/video/{gen_id}/export-bundle")
    members = _zip_members(resp)
    assert set(members) == {"vid_test.mp4", "vid_test.jpg", "metadata.json"}
    assert members["vid_test.mp4"] == video_bytes
    assert members["vid_test.jpg"] == thumb_bytes
    metadata = json.loads(members["metadata.json"])
    assert metadata["generation_id"] == gen_id
    assert metadata["topic"] == "chair-stand test"
    assert metadata["status"] == "success"
    assert metadata["video_duration_seconds"] == 6
    assert metadata["thumbnail_included"] is True
    assert metadata["total_cost_usd"] == 0.0
    assert "bundle.zip" in resp.headers["content-disposition"]


async def test_export_bundle_missing_generation_404(auth_client, test_db):
    resp = await auth_client.get("/api/generate/video/999999/export-bundle")
    assert resp.status_code == 404


async def test_export_bundle_other_users_generation_404(
    auth_client, test_db, generated_dir
):
    """A generation owned by someone else is a 404, not a leak."""
    (generated_dir / "vid_test.mp4").write_bytes(b"fake-mp4-bytes")
    async with test_db() as session:
        other = User(email="other@example.com", password_hash="x", plan="free")
        session.add(other)
        await session.commit()
        await session.refresh(other)
        gen = Generation(
            user_id=other.id, input_type="text", input_content="x",
            topic="x", status="success", video_file="vid_test.mp4",
        )
        session.add(gen)
        await session.commit()
        await session.refresh(gen)
        gen_id = gen.id

    resp = await auth_client.get(f"/api/generate/video/{gen_id}/export-bundle")
    assert resp.status_code == 404


async def test_export_bundle_video_file_missing_on_disk_404(
    auth_client, test_db, generated_dir
):
    """A generation whose video file is gone is a 404, not an empty zip."""
    owner_id = await _owner_id(test_db)
    gen_id = await _seed_generation(test_db, owner_id)
    resp = await auth_client.get(f"/api/generate/video/{gen_id}/export-bundle")
    assert resp.status_code == 404


async def test_export_bundle_without_thumbnail_still_returns_zip(
    auth_client, test_db, generated_dir
):
    """A missing thumbnail is omitted (and noted), not a failure."""
    (generated_dir / "vid_test.mp4").write_bytes(b"fake-mp4-bytes")
    owner_id = await _owner_id(test_db)
    gen_id = await _seed_generation(
        test_db, owner_id, video_thumbnail="gone.jpg"
    )
    resp = await auth_client.get(f"/api/generate/video/{gen_id}/export-bundle")
    members = _zip_members(resp)
    assert set(members) == {"vid_test.mp4", "metadata.json"}
    metadata = json.loads(members["metadata.json"])
    assert metadata["thumbnail_included"] is False


async def test_export_bundle_failed_generation_404(
    auth_client, test_db, generated_dir
):
    (generated_dir / "vid_test.mp4").write_bytes(b"fake-mp4-bytes")
    owner_id = await _owner_id(test_db)
    gen_id = await _seed_generation(test_db, owner_id, status="failed")
    resp = await auth_client.get(f"/api/generate/video/{gen_id}/export-bundle")
    assert resp.status_code == 404


def test_export_bundle_registered_on_main_app():
    """The real app serves the endpoint at its exact path."""
    import main as app_main

    paths = {getattr(route, "path", None) for route in app_main.app.routes}
    assert "/api/generate/video/{generation_id}/export-bundle" in paths
