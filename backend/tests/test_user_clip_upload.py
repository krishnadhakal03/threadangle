"""Issue #138 — real-clip upload in the main video flow.

Covers: the upload endpoint (stores per scene, validates, trims, errors
clearly), per-scene approval gating, the ``user-upload`` tier in the
asset router, and the render path actually using the uploaded clip
(traced through ``run_shot_plan_render`` -> ``assemble_video``).
Local ffmpeg only; no provider call, no spend.
"""
from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests import test_shot_plan_api as api_t  # noqa: E402
from tests import test_shot_plan_render as render_t  # noqa: E402
from tests.test_shot_plan_api import scratch_db as api_scratch_db  # noqa: E402,F401
from tests.test_shot_plan_render import (  # noqa: E402,F401
    _reset_render_guard,
    scratch_db as render_scratch_db,
)
from utils import asset_router, shot_plan_render  # noqa: E402

PLAN = "plan-1"


def _clip(path: Path, duration: float = 4.0, color: str = "0xE8E8E8") -> Path:
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi",
         "-i", f"color=c={color}:s=640x360:r=24:d={duration}",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True, timeout=60, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


@pytest.fixture
def api(api_scratch_db, tmp_path, monkeypatch):  # noqa: F811
    override_get_db, session_factory, owner_id, _ = api_scratch_db
    monkeypatch.setenv("VIDEO_GENERATION_DRY_RUN", "1")
    monkeypatch.setattr("routes.creative.generated_root", lambda: tmp_path / "gen")
    scene_ids = api_t._seed_plan(session_factory, owner_id, plan_id=PLAN)
    app = api_t._make_app(override_get_db, owner_id)
    with TestClient(app, raise_server_exceptions=False) as client:
        yield client, session_factory, scene_ids, tmp_path


def _upload(client, scene_id, path, name=None, **form):
    with open(path, "rb") as fh:
        return client.post(
            f"/api/creative/shot-plan/{PLAN}/scenes/{scene_id}/upload-clip",
            files={"file": (name or path.name, fh, "video/mp4")},
            data=form,
        )


# ── Upload endpoint ─────────────────────────────────────────────────────────

def test_upload_stores_clip_per_scene_as_pending(api):
    client, sf, ids, tmp = api
    clip = _clip(tmp / "mine.mp4", 4.0)
    resp = _upload(client, ids[1], clip)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["asset_source"] == "user-upload"
    assert body["asset_status"] == "upload-pending"
    assert body["approved"] is False
    stored = Path(body["asset_ref"])
    assert stored.is_file() and "user-uploads" in stored.parts
    assert f"scene1_" in stored.name
    assert abs(body["clip_duration_s"] - 4.0) < 0.3
    # Other scenes untouched.
    scenes = api_t._scenes_of(sf, PLAN)
    assert scenes[0].asset_source == "stock"
    assert scenes[1].asset_ref == body["asset_ref"]


def test_upload_trim_is_applied(api):
    client, _, ids, tmp = api
    clip = _clip(tmp / "mine.mp4", 6.0)
    resp = _upload(client, ids[1], clip, trim_start="1", trim_end="3.5")
    assert resp.status_code == 200, resp.text
    assert abs(resp.json()["clip_duration_s"] - 2.5) < 0.4


@pytest.mark.parametrize(
    "make, name, form, msg",
    [
        ("garbage", "fake.mp4", {}, "not a readable video"),
        ("garbage", "clip.exe", {}, "MP4, MOV, or WebM"),
        ("empty", "clip.mp4", {}, "empty"),
        ("good", "clip.mp4", {"trim_start": "3", "trim_end": "2"}, "after trim start"),
        ("good", "clip.mp4", {"trim_start": "abc"}, "must be a number"),
        ("good", "clip.mp4", {"trim_start": "99"}, "past the end"),
    ],
)
def test_bad_upload_fails_clearly_and_changes_nothing(api, make, name, form, msg):
    client, sf, ids, tmp = api
    src = tmp / "src.bin"
    if make == "garbage":
        src.write_bytes(b"this is not a video" * 50)
    elif make == "empty":
        src.write_bytes(b"")
    else:
        src = _clip(tmp / "src.mp4", 4.0)
    resp = _upload(client, ids[1], src, name=name, **form)
    assert resp.status_code == 400, resp.text
    assert msg in resp.json()["detail"]
    scene = api_t._scenes_of(sf, PLAN)[1]
    assert scene.asset_source is None and scene.asset_status == "unmatched"


# ── Per-scene approval ──────────────────────────────────────────────────────

def test_upload_must_be_approved_per_scene_before_plan_approval(api):
    client, sf, ids, tmp = api
    # Make the other two scenes renderable so only the upload blocks.
    client.put(f"/api/creative/shot-plan/{PLAN}/scenes/{ids[2]}",
               json={"asset_source": "stock", "asset_ref": "https://example.test/c.mp4"})
    assert _upload(client, ids[1], _clip(tmp / "m.mp4")).status_code == 200

    blocked = client.post(f"/api/creative/shot-plan/{PLAN}/approve")
    assert blocked.status_code == 400
    assert [b["asset_status"] for b in blocked.json()["detail"]["blocking_scenes"]] == [
        "upload-pending"
    ]

    ok = client.post(f"/api/creative/shot-plan/{PLAN}/scenes/{ids[1]}/approve-upload")
    assert ok.status_code == 200, ok.text
    assert ok.json()["asset_status"] == "matched" and ok.json()["approved"] is True
    assert client.post(f"/api/creative/shot-plan/{PLAN}/approve").status_code == 200


def test_approve_upload_rejects_non_upload_scene(api):
    client, _, ids, _ = api
    r = client.post(f"/api/creative/shot-plan/{PLAN}/scenes/{ids[0]}/approve-upload")
    assert r.status_code == 400


def test_put_cannot_forge_or_edit_an_upload(api):
    client, _, ids, tmp = api
    forge = client.put(f"/api/creative/shot-plan/{PLAN}/scenes/{ids[1]}",
                       json={"asset_source": "user-upload", "asset_ref": "/etc/passwd"})
    assert forge.status_code == 400
    _upload(client, ids[1], _clip(tmp / "m.mp4"))
    edit = client.put(f"/api/creative/shot-plan/{PLAN}/scenes/{ids[1]}",
                      json={"asset_ref": "/etc/passwd"})
    assert edit.status_code == 400
    # Switching away drops the pending upload so it can't block forever.
    away = client.put(f"/api/creative/shot-plan/{PLAN}/scenes/{ids[1]}",
                      json={"asset_source": "stock"})
    assert away.status_code == 200
    assert away.json()["asset_status"] == "unmatched" and away.json()["asset_ref"] is None


def test_local_video_source_now_accepted_by_put(api):
    client, _, ids, _ = api
    r = client.put(f"/api/creative/shot-plan/{PLAN}/scenes/{ids[1]}",
                   json={"asset_source": "local-video"})
    assert r.status_code == 200, r.text


# ── Asset router tier ───────────────────────────────────────────────────────

def test_enum_includes_user_upload():
    assert asset_router.ALL_ASSET_SOURCES == (
        "stock", "local-image", "local-video", "motion-plate", "runway", "user-upload",
    )


@pytest.mark.parametrize("dry_run", [True, False])
def test_route_scene_preserves_user_upload(dry_run):
    scene = {"idx": 2, "asset_source": "user-upload", "asset_ref": "/x/clip.mp4",
             "asset_status": "upload-pending", "narration_text": "hi"}
    with patch.object(asset_router, "_try_stock_search",
                      side_effect=AssertionError("must not search stock")):
        res = asyncio.run(asset_router.route_scene(scene, 0.0, dry_run=dry_run))
    assert res["asset_source"] == "user-upload"
    assert res["asset_ref"] == "/x/clip.mp4"
    assert res["asset_status"] == "upload-pending"


# ── Render path uses the uploaded clip ──────────────────────────────────────

def _render(render_scratch_db, tmp_path, scene1_overrides, uploaded):
    _, sf, owner_id = render_scratch_db
    stock = render_t._make_clip(tmp_path / "stock.mp4", 6.0)
    audio = render_t._make_audio(tmp_path / "a.mp3", 6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    scenes = [
        {"idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
         "narration_text": "Hook line.", "on_screen_text": "HOOK",
         "asset_source": "stock", "asset_ref": str(stock), "asset_status": "matched"},
        {"idx": 1, "start_s": 3.0, "end_s": 6.0, "part": "cta",
         "narration_text": "Closing line.", "on_screen_text": "CTA",
         "asset_source": "user-upload", "asset_ref": str(uploaded),
         "asset_status": "matched", **scene1_overrides},
    ]
    render_t._seed_job(sf, owner_id, plan_id, scenes=scenes)
    tts = MagicMock(return_value=SimpleNamespace(
        audio_file=str(audio), provider="fixture", audio_url=""))
    captured = {}
    real_assemble = shot_plan_render.assemble_video

    def spy(plans, *a, **k):
        captured["plans"] = list(plans)
        return real_assemble(plans, *a, **k)

    with patch.object(shot_plan_render, "generate_voice", tts), \
         patch.object(shot_plan_render, "assemble_video", spy):
        result = asyncio.run(shot_plan_render.run_shot_plan_render(
            plan_id, owner_id, session_factory=sf))
    return result, captured, sf, plan_id


def _mark_scene_approved(sf, plan_id, idx, approved=True):
    async def _run():
        from sqlalchemy import select
        from models import ShotScene
        async with sf() as s:
            row = (await s.execute(select(ShotScene).where(
                ShotScene.shot_plan_id == plan_id, ShotScene.idx == idx))).scalar_one()
            row.approved = approved
            await s.commit()
    asyncio.run(_run())


def test_render_uses_the_uploaded_clip(render_scratch_db, tmp_path):
    uploaded = _clip(tmp_path / "uploaded_scene1.mp4", 5.0, color="0xFF0000")
    _, sf, owner_id = render_scratch_db
    video = None
    try:
        # _seed_job does not set approved; approve scene 1 as the endpoint would.
        orig_seed = render_t._seed_job

        def seed_and_approve(*a, **k):
            out = orig_seed(*a, **k)
            _mark_scene_approved(sf, out[0], 1)
            return out

        with patch.object(render_t, "_seed_job", seed_and_approve):
            result, captured, _, plan_id = _render(render_scratch_db, tmp_path, {}, uploaded)
        assert result["status"] == "done", result
        video = result["video_file"]
        plan1 = next(p for p in captured["plans"] if p.idx == 1)
        # The clip handed to assembly is derived from the upload (built
        # from its asset_ref), not a stock search result.
        assert plan1.asset_source == "user-upload"
        assert Path(plan1.clip_path).name == "upload_1.mp4"
        assert Path(plan1.clip_path).is_file()
        assert not getattr(plan1, "clip_url", None)
        # Pixel check: the built clip is the uploaded (red) clip, not stock (grey).
        frame = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", plan1.clip_path, "-frames:v", "1",
             "-vf", "scale=1:1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            capture_output=True, timeout=30).stdout
        assert frame[0] > 180 and frame[1] < 90 and frame[2] < 90, list(frame)
    finally:
        render_t._cleanup_run_files(video)


def test_render_fails_visibly_for_unapproved_or_missing_upload(render_scratch_db, tmp_path):
    uploaded = _clip(tmp_path / "u.mp4", 5.0)
    # Pending (not approved) upload: blocked before any render.
    result, _, _, _ = _render(
        render_scratch_db, tmp_path, {"asset_status": "upload-pending"}, uploaded)
    assert result["status"] == "failed" and "scene 1" in result["error"]
    # Matched but file gone: visible failure naming the scene, no stock fallback.
    result2, _, sf, plan_id = _render(
        render_scratch_db, tmp_path, {"asset_ref": str(tmp_path / "gone.mp4")}, uploaded)
    assert result2["status"] == "failed" and "scene 1" in result2["error"]
