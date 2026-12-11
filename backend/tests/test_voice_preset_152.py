"""Issue #152 — voice-style preset (Edge RogerNeural, recorded delivery)."""
from __future__ import annotations

import io
import json
import os
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

import routes.generate as generate_module  # noqa: E402
from models import Generation, User  # noqa: E402
from routes.creative import _parse_form_options  # noqa: E402
from sqlalchemy import select  # noqa: E402
from utils import voice_presets  # noqa: E402
from utils.shot_plan_render import (  # noqa: E402
    build_voice_delivery,
    build_voice_request,
)
from utils.voice_presets import (  # noqa: E402
    list_voice_presets,
    resolve_voice_preset,
)

KEY = "american_sports_broadcast"


# ── Registry ────────────────────────────────────────────────────────
def test_registry_preset_resolves_with_delivery_settings():
    p = resolve_voice_preset(KEY)
    assert p["key"] == KEY
    assert p["provider"] == "edge_tts"
    assert p["edge_voice"] == "en-US-RogerNeural"
    assert p["edge_rate"]
    assert p["narration_wpm"] == [150, 165]
    assert p["beat_pause_s"] == 0.65
    assert p["paid"] is False
    assert p["availability_note"]
    assert resolve_voice_preset("American-Sports-Broadcast")["key"] == KEY
    assert [x["key"] for x in list_voice_presets()] == [KEY]


def test_registry_unknown_raises():
    with pytest.raises(ValueError):
        resolve_voice_preset("nope")
    with pytest.raises(ValueError):
        resolve_voice_preset("")


def test_registry_has_no_invented_voice():
    blob = json.dumps(voice_presets.VOICE_PRESETS).lower()
    assert "avocado" not in blob and "miles" not in blob


# ── _parse_form_options ─────────────────────────────────────────────
def test_parse_form_options_valid_preset_stored_resolved():
    assert _parse_form_options({"voice_preset": " American-Sports-Broadcast "})[
        "voice_preset"
    ] == KEY


def test_parse_form_options_unknown_preset_400():
    with pytest.raises(HTTPException) as exc:
        _parse_form_options({"voice_preset": "nope"})
    assert exc.value.status_code == 400


@pytest.mark.parametrize("payload", [{}, {"voice_preset": ""}, {"voice_preset": None}])
def test_parse_form_options_absent_no_key(payload):
    assert "voice_preset" not in _parse_form_options(payload)


# ── build_voice_request ─────────────────────────────────────────────
def test_build_voice_request_preset_wins_and_forces_free():
    req = build_voice_request(
        "hi", {"voice_preset": KEY, "tts_provider": "elevenlabs", "voice_id": "abc"}
    )
    assert req.edge_voice == "en-US-RogerNeural"
    assert req.edge_rate == "+8%"
    assert req.force_free is True
    assert req.voice_id == "abc"


def test_build_voice_request_no_preset_unchanged():
    req = build_voice_request("hi", {"voice_id": "abc", "tts_provider": "free"})
    assert req.voice_id == "abc" and req.force_free is True
    assert req.edge_voice is None and req.edge_rate is None
    req = build_voice_request("hi", {"voice_id": "abc", "tts_provider": "elevenlabs"})
    assert req.force_free is False


@pytest.mark.parametrize("opts", [None, {}])
def test_build_voice_request_defaults(opts):
    req = build_voice_request("hi", opts)
    assert req.voice_id == "pNInz6obpgDQGcFmaJgB"
    assert req.force_free is False
    assert req.edge_voice is None and req.edge_rate is None


def test_build_voice_request_unresolvable_preset_fails_loudly():
    with pytest.raises(ValueError):
        build_voice_request("hi", {"voice_preset": "gone"})


# ── generate_voice Edge routing ─────────────────────────────────────
@pytest.fixture
def tts_env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VOICE_POSTPROCESS", "0")
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.delenv("EDGE_TTS_VOICE", raising=False)

    def fake_run(cmd, **_kw):
        Path(cmd[-1]).write_bytes(b"0" * 4096)
        return MagicMock(returncode=0)

    monkeypatch.setattr("subprocess.run", fake_run)


def test_edge_routing_passes_voice_and_rate(tts_env, monkeypatch):
    from routes.voice_gen import VoiceGenRequest, generate_voice

    calls = []

    def fake_edge(text, out_path, voice=None, rate=None):
        calls.append((voice, rate))
        Path(out_path).write_bytes(b"mp3")
        return out_path

    monkeypatch.setattr("utils.edge_tts.generate_edge_tts_sync", fake_edge)
    req = build_voice_request("Free narration", {"voice_preset": KEY})
    res = generate_voice(req)
    assert calls == [("en-US-RogerNeural", "+8%")]
    assert res.provider == "edge_tts"
    assert res.voice == "en-US-RogerNeural"
    assert "RogerNeural" in res.audio_file
    # Second call is a cache hit and still reports the voice.
    res2 = generate_voice(req)
    assert len(calls) == 1
    assert res2.provider == "edge_tts" and res2.voice == "en-US-RogerNeural"


def test_edge_cache_filename_differs_by_rate_and_keeps_old_shape(tts_env, monkeypatch):
    from routes.voice_gen import VoiceGenRequest, generate_voice

    def fake_edge(text, out_path, voice=None, rate=None):
        Path(out_path).write_bytes(b"mp3")
        return out_path

    monkeypatch.setattr("utils.edge_tts.generate_edge_tts_sync", fake_edge)
    a = generate_voice(VoiceGenRequest(text="t", force_free=True, edge_voice="en-US-RogerNeural", edge_rate="+8%"))
    b = generate_voice(VoiceGenRequest(text="t", force_free=True, edge_voice="en-US-RogerNeural", edge_rate="+12%"))
    c = generate_voice(VoiceGenRequest(text="t", force_free=True, edge_voice="en-US-RogerNeural"))
    assert len({a.audio_file, b.audio_file, c.audio_file}) == 3
    assert Path(c.audio_file).name.startswith("voice_edge_tts_en-US-RogerNeural_")
    d = generate_voice(VoiceGenRequest(text="t", force_free=True))
    assert d.voice == "en-US-GuyNeural"


def test_edge_failure_falls_back_to_gtts_with_no_voice(tts_env, monkeypatch):
    from routes.voice_gen import generate_voice

    def boom(*_a, **_k):
        raise RuntimeError("edge unreachable")

    monkeypatch.setattr("utils.edge_tts.generate_edge_tts_sync", boom)

    class FakeGTTS:
        def __init__(self, text, lang="en"):
            pass

        def save(self, path):
            Path(path).write_bytes(b"mp3")

    fake = SimpleNamespace(gTTS=FakeGTTS)
    monkeypatch.setitem(sys.modules, "gtts", fake)
    res = generate_voice(build_voice_request("Fallback narration", {"voice_preset": KEY}))
    assert res.provider == "gtts"
    assert res.voice is None


# ── Delivery record ─────────────────────────────────────────────────
def test_voice_delivery_preset_in_and_out_of_band():
    tts = SimpleNamespace(provider="gtts", voice=None)
    text = " ".join(["w"] * 100)
    d = build_voice_delivery({"voice_preset": KEY}, tts, text, 40.0)  # 150 wpm
    assert d["preset"] == KEY
    assert d["requested_provider"] == "edge_tts"
    assert d["requested_voice"] == "en-US-RogerNeural"
    assert d["actual_provider"] == "gtts" and d["actual_voice"] is None
    assert d["words"] == 100 and d["wpm"] == 150.0
    assert d["target_wpm"] == [150, 165] and d["in_band"] is True
    assert build_voice_delivery({"voice_preset": KEY}, tts, text, 50.0)["in_band"] is False


def test_voice_delivery_no_preset_has_no_target():
    tts = SimpleNamespace(provider="edge_tts", voice="en-US-GuyNeural")
    d = build_voice_delivery({"voice_id": "abc", "tts_provider": "free"}, tts, "a b c", 2.0)
    assert d["preset"] is None and d["target_wpm"] is None and d["in_band"] is None
    assert d["requested_voice"] == "abc" and d["actual_voice"] == "en-US-GuyNeural"


# ── Export metadata + endpoint ──────────────────────────────────────
async def test_voice_presets_endpoint(auth_client):
    resp = await auth_client.get("/api/creative/voice-presets")
    assert resp.status_code == 200
    body = resp.json()
    assert body["default"] is None
    assert [p["key"] for p in body["presets"]] == [KEY]
    for f in ("label", "edge_voice", "edge_rate", "narration_wpm", "beat_pause_s", "paid"):
        assert f in body["presets"][0]


async def _export_metadata(auth_client, test_db, tmp_path, monkeypatch, plan_json):
    root = tmp_path / "generated_videos"
    root.mkdir()
    monkeypatch.setattr(generate_module, "generated_root", lambda: root)
    (root / "v.mp4").write_bytes(b"mp4")
    async with test_db() as s:
        owner = (await s.execute(select(User).where(User.email == "test@example.com"))).scalar_one()
        gen = Generation(
            user_id=owner.id, input_type="text", input_content="t", topic="t",
            status="success", video_file="v.mp4", video_duration_seconds=6,
            total_cost_usd=0.0,
            video_plan_json=json.dumps(plan_json) if plan_json is not None else None,
        )
        s.add(gen)
        await s.commit()
        await s.refresh(gen)
        gid = gen.id
    resp = await auth_client.get(f"/api/generate/video/{gid}/export-bundle")
    assert resp.status_code == 200, resp.text
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        return json.loads(zf.read("metadata.json"))


async def test_export_metadata_voice_block(auth_client, test_db, tmp_path, monkeypatch):
    delivery = {
        "preset": KEY, "requested_provider": "edge_tts",
        "requested_voice": "en-US-RogerNeural", "actual_provider": "gtts",
        "actual_voice": None, "measured_s": 40.0, "words": 100, "wpm": 150.0,
        "target_wpm": [150, 165], "in_band": True,
    }
    md = await _export_metadata(
        auth_client, test_db, tmp_path, monkeypatch,
        {"form_options": {"voice_preset": KEY}, "voice_delivery": delivery},
    )
    v = md["voice"]
    assert v["preset"] == KEY and v["actual_provider"] == "gtts"
    assert v["requested_voice"] == "en-US-RogerNeural"
    assert v["wpm"] == 150.0 and v["target_wpm"] == [150, 165] and v["in_band"] is True
    assert "actual_voice" not in v  # None is omitted, never invented


async def test_export_metadata_old_render_has_no_voice(auth_client, test_db, tmp_path, monkeypatch):
    md = await _export_metadata(auth_client, test_db, tmp_path, monkeypatch, {"form_options": {}})
    assert "voice" not in md
