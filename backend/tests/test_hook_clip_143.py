"""Issue #143 — AI hook clip: hook_status, approve gate, export metadata.

No provider calls, no spend.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from models import ShotPlan, ShotScene  # noqa: E402
from routes.creative import compute_hook_status  # noqa: E402
from tests import test_shot_plan_api as api_t  # noqa: E402
from tests.test_shot_plan_api import scratch_db as api_scratch_db  # noqa: E402,F401

PLAN = "plan-hook"


def _scene(source, status="matched"):
    return [{
        "idx": 1, "start_s": 0.0, "end_s": 3.0, "part": "hook",
        "narration_text": "hook", "asset_source": source,
        "asset_ref": "x", "asset_status": status,
    }]


@pytest.fixture
def make(api_scratch_db):  # noqa: F811
    override_get_db, sf, owner_id, _ = api_scratch_db
    app = api_t._make_app(override_get_db, owner_id)

    def _make(source, requested):
        api_t._seed_plan(sf, owner_id, plan_id=PLAN, scenes=_scene(source))
        async def _set():
            async with sf() as s:
                plan = (await s.execute(select(ShotPlan))).scalar_one()
                story = {"core_claim": "x"}
                if requested is not None:
                    story["form_options"] = {"ai_hook_clip": requested}
                plan.story_json = json.dumps(story)
                await s.commit()
        asyncio.run(_set())
        return TestClient(app, raise_server_exceptions=False), sf

    return _make


# ── hook_status computation ─────────────────────────────────────────────────

def test_status_not_requested():
    # Real plans number scenes from 1; scene_idx echoes the first idx.
    st = compute_hook_status({}, "stock", 1)
    assert st == {"requested": False, "scene_idx": 1,
                  "scene_source": "stock", "satisfied": False}


def test_status_requested_plate_unsatisfied():
    st = compute_hook_status({"ai_hook_clip": True}, "motion-plate")
    assert st["requested"] and not st["satisfied"]
    assert st["scene_source"] == "motion-plate"


@pytest.mark.parametrize("src", ["user-upload", "runway"])
def test_status_requested_satisfied(src):
    st = compute_hook_status({"ai_hook_clip": True}, src)
    assert st["requested"] and st["satisfied"]


def test_plan_detail_exposes_hook_status(make):
    client, _ = make("motion-plate", True)
    body = client.get(f"/api/creative/shot-plan/{PLAN}").json()
    assert body["hook_status"] == {
        "requested": True, "scene_idx": 1,
        "scene_source": "motion-plate", "satisfied": False,
    }


# ── approve gate ────────────────────────────────────────────────────────────

def test_approve_409_when_requested_and_unsatisfied(make):
    client, sf = make("motion-plate", True)
    resp = client.post(f"/api/creative/shot-plan/{PLAN}/approve")
    assert resp.status_code == 409, resp.text
    assert "scene 1" in resp.json()["detail"]
    assert api_t._plan_of(sf, PLAN).status == "draft"


def test_approve_with_acknowledgement_records_it(make):
    client, sf = make("motion-plate", True)
    resp = client.post(
        f"/api/creative/shot-plan/{PLAN}/approve",
        json={"acknowledge_no_hook": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "approved"
    story = json.loads(api_t._plan_of(sf, PLAN).story_json)
    assert story["form_options"]["no_hook_acknowledged"] is True
    assert story["form_options"]["ai_hook_clip"] is True


def test_approve_requested_and_satisfied(make):
    client, sf = make("user-upload", True)
    resp = client.post(f"/api/creative/shot-plan/{PLAN}/approve")
    assert resp.status_code == 200, resp.text
    story = json.loads(api_t._plan_of(sf, PLAN).story_json)
    assert "no_hook_acknowledged" not in story["form_options"]


def test_approve_not_requested_unchanged(make):
    client, _ = make("stock", None)
    resp = client.post(f"/api/creative/shot-plan/{PLAN}/approve")
    assert resp.status_code == 200, resp.text


# ── export metadata ─────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "requested, src, expected",
    [
        (True, "user-upload", "user-upload"),
        (True, "runway", "runway"),
        (True, "motion-plate", "none"),
        (False, "stock", "none"),
    ],
)
async def test_export_metadata_hook_clip(
    auth_client, test_db, tmp_path, monkeypatch, requested, src, expected
):
    import io
    import zipfile

    import routes.generate as gen_mod
    from models import Generation
    from tests.test_export_bundle import _owner_id

    root = tmp_path / "generated_videos"
    root.mkdir()
    monkeypatch.setattr(gen_mod, "generated_root", lambda: root)
    (root / "v.mp4").write_bytes(b"mp4")
    owner = await _owner_id(test_db)
    plan = {
        "form_options": {"ai_hook_clip": requested},
        "scenes": [{"idx": 1, "asset_source": src}],
    }
    async with test_db() as session:
        g = Generation(
            user_id=owner, input_type="text", input_content="t", topic="t",
            status="success", video_file="v.mp4", video_duration_seconds=3,
            total_cost_usd=0.0, video_plan_json=json.dumps(plan),
        )
        session.add(g)
        await session.commit()
        await session.refresh(g)
        gid = g.id
    resp = await auth_client.get(f"/api/generate/video/{gid}/export-bundle")
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        meta = json.loads(zf.read("metadata.json"))
    assert meta["hook_clip"] == {
        "requested": requested, "source": expected, "scene_idx": 1,
    }
