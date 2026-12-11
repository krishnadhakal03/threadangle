"""Issue #145 — form → plan options, style presets, render wiring."""
from __future__ import annotations

import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from models import ShotPlan  # noqa: E402
from utils import shot_plan_render as spr  # noqa: E402
from utils.style_presets import (  # noqa: E402
    DEFAULT_STYLE_PRESET,
    list_style_presets,
    resolve_style_preset,
)

TOPIC = "Chair stand test"


def _claude_raises():
    return (
        patch("routes.creative.generate_hooks_with_claude",
              new=AsyncMock(side_effect=AssertionError("Claude: hooks"))),
        patch("routes.creative.generate_script_with_claude",
              new=AsyncMock(side_effect=AssertionError("Claude: script"))),
        patch("routes.creative.analyze_story_with_claude",
              new=AsyncMock(side_effect=AssertionError("Claude: story"))),
        patch("anthropic.AsyncAnthropic",
              side_effect=AssertionError("Anthropic client built")),
    )


async def _plan_count(test_db) -> int:
    async with test_db() as s:
        return len((await s.execute(select(ShotPlan))).scalars().all())


FULL = {
    "topic": TOPIC,
    "dry_run": True,
    "target_seconds": 45,
    "niche": "senior fitness",
    "thumbnail_text": "  Can you do it?  ",
    "tts_provider": "free",
    "voice_id": "voice-abc",
    "style_preset": "chair_stand_myth_vs_data",
    "ai_hook_clip": True,
}


def test_registry_chair_stand_first():
    presets = list_style_presets()
    assert presets[0]["key"] == DEFAULT_STYLE_PRESET == "chair_stand_myth_vs_data"
    p = presets[0]
    assert p["format"] == "myth_vs_data"
    assert p["caption_style"] == "chair_stand"
    assert p["narration_wpm"] == [150, 165]
    assert p["beat_pause_s"] == 0.65
    assert p["safe_zones"] == {"top_px": 220, "bottom_px": 500}
    assert p["music_bed"] is None and p["music_bed_note"]
    assert any(x["key"] == "bodytruth_test" for x in presets)
    with pytest.raises(ValueError):
        resolve_style_preset("nope")


async def test_style_presets_endpoint(auth_client):
    resp = await auth_client.get("/api/creative/style-presets")
    assert resp.status_code == 200
    body = resp.json()
    assert body["default"] == body["presets"][0]["key"] == "chair_stand_myth_vs_data"
    for field in ("label", "format", "caption_style", "narration_wpm",
                  "beat_pause_s", "safe_zones", "music_bed"):
        assert field in body["presets"][0]


async def test_dry_run_plan_full_form_options(auth_client, test_db):
    with ExitStack() as stack:
        for p in _claude_raises():
            stack.enter_context(p)
        resp = await auth_client.post("/api/creative/plan", json=FULL)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["format"] == "myth_vs_data"
        assert body["caption_style"] == "chair_stand"
        assert body["dry_run"] is True
        assert body["generation_id"] is None
        assert body["form_options"] == {
            "niche": "senior fitness",
            "thumbnail_text": "Can you do it?",
            "tts_provider": "free",
            "voice_id": "voice-abc",
            "style_preset": "chair_stand_myth_vs_data",
            "ai_hook_clip": True,
        }
        assert len(body["script"]["beats"]) == 4
        # target honored: echoed and passed to the planner (dry-run
        # templates are short, so the planner reports its adjustment).
        assert body["target_seconds"] == 45
        assert body["script"]["target_seconds"] == 45
        got = await auth_client.get(f"/api/creative/shot-plan/{body['shot_plan_id']}")
        assert got.status_code == 200
        assert got.json()["story_json"]["form_options"]["ai_hook_clip"] is True
        # AI hook clip marks scene 0 hero but dry-run spends $0 / no hero.
        assert all(s["asset_source"] != "runway" for s in got.json()["scenes"])


async def test_explicit_format_beats_preset(auth_client):
    resp = await auth_client.post(
        "/api/creative/plan",
        json={**FULL, "format": "bodytruth_test", "caption_style": "chair_stand"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["format"] == "bodytruth_test"


@pytest.mark.parametrize(
    "bad",
    [
        {"style_preset": "nope"},
        {"tts_provider": "azure"},
        {"thumbnail_text": "x" * 81},
        {"ai_hook_clip": "yes"},
        {"voice_id": 7},
    ],
)
async def test_validation_400_nothing_persisted(auth_client, test_db, bad):
    before = await _plan_count(test_db)
    with ExitStack() as stack:
        for p in _claude_raises():
            stack.enter_context(p)
        resp = await auth_client.post(
            "/api/creative/plan", json={"topic": TOPIC, "dry_run": True, **bad}
        )
    assert resp.status_code == 400, resp.text
    assert await _plan_count(test_db) == before


async def test_plan_without_form_options_backcompat(auth_client):
    resp = await auth_client.post(
        "/api/creative/plan", json={"topic": TOPIC, "dry_run": True}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["format"] == "bodytruth_test"
    assert body["form_options"] == {}
    got = await auth_client.get(f"/api/creative/shot-plan/{body['shot_plan_id']}")
    assert "form_options" not in got.json()["story_json"]


# ── render wiring ───────────────────────────────────────────────────────────

def test_voice_request_from_form_options():
    req = spr.build_voice_request("hi", {"tts_provider": "free", "voice_id": "v1"})
    assert req.force_free is True and req.voice_id == "v1"
    el = spr.build_voice_request("hi", {"tts_provider": "elevenlabs"})
    assert el.force_free is False
    default = spr.build_voice_request("hi", None)
    assert default.force_free is False
    assert default.voice_id == "pNInz6obpgDQGcFmaJgB"


def test_plan_form_options_reader():
    plan = SimpleNamespace(story_json='{"form_options": {"voice_id": "x"}}')
    assert spr._plan_form_options(plan) == {"voice_id": "x"}
    assert spr._plan_form_options(SimpleNamespace(story_json=None)) == {}
    assert spr._plan_form_options(SimpleNamespace(story_json="{bad")) == {}


def test_thumbnail_text_reaches_title_helper(tmp_path):
    thumb = tmp_path / "v.jpg"
    thumb.write_bytes(b"x")
    calls = []

    def fake(video, text, out):
        calls.append((video, text, out))
        return out

    with patch("utils.video_pipeline.render_thumbnail", new=fake):
        out = spr.apply_thumbnail_text("v.mp4", str(thumb), " Big Title ")
        assert out == str(thumb)
        assert calls == [("v.mp4", "Big Title", str(thumb))]
        # no text → helper untouched
        spr.apply_thumbnail_text("v.mp4", str(thumb), "")
        assert len(calls) == 1
    with patch("utils.video_pipeline.render_thumbnail",
               side_effect=RuntimeError("boom")):
        assert spr.apply_thumbnail_text("v.mp4", str(thumb), "T") == str(thumb)


def test_column_thumbnail_text_truncates():
    assert len(spr.column_thumbnail_text("y" * 80)) == 50
    assert spr.column_thumbnail_text("  ") is None


def test_render_thumbnail_text_is_readable_size_on_linux(tmp_path):
    """Regression (#145 e2e): Windows-only font paths meant the VM
    fell back to Pillow's tiny default font — thumbnail text was a
    small pill. The overlay must paint large white letterforms."""
    from PIL import Image

    from utils.video_pipeline import render_thumbnail

    thumb = tmp_path / "vid.jpg"
    Image.new("RGB", (1080, 1920), (120, 120, 120)).save(thumb)
    out = render_thumbnail(str(tmp_path / "vid.mp4"), "FIRE DRILL PLAN",
                           str(thumb))
    img = Image.open(out).convert("L")
    # Count near-white pixels in the lower text band: real bold
    # letterforms at ~108px paint thousands; the tiny default font
    # painted a few hundred.
    band = img.crop((0, 1300, 1080, 1750))
    white = sum(1 for px in band.getdata() if px > 240)
    assert white > 5000, f"only {white} white pixels — font too small"
