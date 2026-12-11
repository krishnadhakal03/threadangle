"""Task #140 — Remotion motion-plate embedding (ready-but-gated).

Nothing here renders Remotion: renders are mocked, the suite stays fast.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from models import Generation, ShotPlan  # noqa: E402
from routes.creative import _parse_form_options  # noqa: E402
from utils import remotion_render, shot_plan_render  # noqa: E402
from utils.remotion_render import (  # noqa: E402
    RemotionRenderError,
    RemotionUnavailable,
    build_scene_props,
    template_for_part,
)
from utils.reveal_sync import check_reveals  # noqa: E402

# Reuse the mocked-render harness from the stage-instrumentation tests.
from tests.test_render_stages import (  # noqa: E402,F401
    _make_audio,
    _make_clip,
    _reset_render_guard,
    _seed_job,
    _stage_rows,
    staged_db,
)


# ── build_scene_props ───────────────────────────────────────────────
def _w(word, start):
    return {"word": word, "start": start, "end": start + 0.3}


WORDS = [
    _w("In", 10.0), _w("this", 10.3), _w("test,", 10.6), _w("60%", 12.4),
    _w("of", 12.8), _w("people", 13.1), _w("fail", 13.6), _w("chairs.", 14.2),
]


def _scene(**kw):
    base = {
        "idx": 3, "part": "body", "start_s": 10.0, "end_s": 15.0,
        "on_screen_text": "60% fail\nChair stand\nBe honest",
        "narration_text": "In this test, 60% of people fail chairs.",
    }
    base.update(kw)
    return base


def test_stat_anchored_to_spoken_word_not_early():
    props, reveals = build_scene_props(_scene(), WORDS, "DataPage")
    assert props["stat"] == "60%"
    assert props["headline"] == "fail"
    assert props["durationInFrames"] == 150
    # word spoken at 12.4s -> scene-relative frame 72, never earlier.
    assert props["statRevealFrame"] == 72
    assert props["headlineRevealFrame"] == 0  # first narration word
    stat = next(r for r in reveals if r["id"].endswith(":stat"))
    assert stat["at_s"] >= 12.4 and stat["after_s"] <= 10.0
    assert check_reveals(reveals, WORDS) == []


def test_unanchored_stat_falls_back_to_last_word_never_early():
    props, reveals = build_scene_props(
        _scene(on_screen_text="159 deaths\nSecond row"), WORDS, "DataPage"
    )
    assert props["stat"] == "159"
    last = WORDS[-1]["start"]
    assert props["statRevealFrame"] == round((last - 10.0) * 30)
    stat = next(r for r in reveals if r["id"].endswith(":stat"))
    assert stat["phrase"] == "chairs."
    assert check_reveals(reveals, WORDS) == []


def test_stat_anchored_when_whisper_spells_the_number():
    # E2E Dec 11: whisper transcribed "159" as words, digit variants
    # never anchored and the stat only appeared at the scene's last
    # word (pause-test fail). Number-word variants must anchor it.
    words = [
        _w("One", 10.0), _w("hundred", 10.3), _w("fifty", 10.7),
        _w("nine", 11.0), _w("died", 11.4), _w("in", 11.8),
        _w("fires.", 12.1),
    ]
    props, reveals = build_scene_props(
        _scene(on_screen_text="159 died in NC fires in 2025."), words, "DataPage"
    )
    assert props["stat"] == "159"
    assert props["statRevealFrame"] == 0  # spoken at scene start
    stat = next(r for r in reveals if r["id"].endswith(":stat"))
    assert stat["at_s"] >= 10.0
    assert check_reveals(reveals, words) == []
    # Short spoken form anchors too.
    words2 = [_w("One", 10.0), _w("fifty", 10.3), _w("nine", 10.6),
              _w("died.", 11.0)]
    props2, _ = build_scene_props(
        _scene(on_screen_text="159 died"), words2, "DataPage"
    )
    assert props2["statRevealFrame"] == 0


def test_stat_spoken_before_scene_anchors_frame_zero():
    # E2E Dec 11: narration drifted ~3s ahead of planned boundaries;
    # "159" was spoken before its scene started, window-only search
    # never anchored and the stat never showed. Nearest occurrence
    # anchors, clamped to frame 0 (never early vs the voice).
    words = [
        _w("159", 14.2), _w("died", 15.06), _w("in", 15.46),
        _w("NC", 15.72), _w("fires", 16.06), _w("137", 18.88),
        _w("fatal", 19.52), _w("fires.", 19.98),
    ]
    props, reveals = build_scene_props(
        _scene(start_s=17.84, end_s=20.85,
               on_screen_text="159 died in NC fires in 2025."),
        words, "DataPage",
    )
    assert props["stat"] == "159"
    assert props["statRevealFrame"] == 0
    assert check_reveals(reveals, words) == []
    # The NEXT scene's stat spoken inside this window must not steal
    # the anchor: 137 anchors to its own occurrence at 18.88.
    props2, reveals2 = build_scene_props(
        _scene(start_s=20.85, end_s=23.86,
               on_screen_text="137 fatal fires, most in homes."),
        words, "DataPage",
    )
    assert props2["stat"] == "137"
    assert props2["statRevealFrame"] == 0  # spoken 18.88 < scene start
    assert check_reveals(reveals2, words) == []


def test_rows_capped_and_anchored_on_distinctive_word():
    props, reveals = build_scene_props(
        _scene(on_screen_text="60%\nPeople\nFail\nChairs\nExtra"), WORDS, "DataPage"
    )
    # "People" becomes the headline (the stat line had no text left);
    # the rows are Fail / Chairs / Extra, anchored on their own words.
    assert props["headline"] == "People"
    assert len(props["rows"]) == 3
    assert props["rows"][0]["label"] == "Fail"
    assert props["rows"][0]["revealFrame"] == round((13.6 - 10.0) * 30)
    assert check_reveals(reveals, WORDS) == []


def test_template_by_part():
    assert template_for_part("cta") == "EndCard"
    assert template_for_part("hook") == "HookFirst"
    assert template_for_part("body") == "DataPage"
    assert template_for_part(None) == "DataPage"
    props, reveals = build_scene_props(
        _scene(part="hook", on_screen_text="CAN YOU PASS?\nMost fail"),
        WORDS, "HookFirst",
    )
    assert props["headline"] == "CAN YOU PASS?" and props["subline"] == "Most fail"
    assert props["revealFrame"] == 0
    assert set(props) == {"headline", "subline", "revealFrame", "durationInFrames"}
    assert check_reveals(reveals, WORDS) == []
    with pytest.raises(ValueError):
        build_scene_props(_scene(), WORDS, "Nope")


def test_frames_clamped_to_scene():
    # 3 s scene (90 frames); the only matching word sits at the very end
    # and a word beyond the window must not push the frame past the end.
    words = [_w("hello", 10.0), _w("159", 12.99)]
    props, _ = build_scene_props(
        _scene(end_s=13.0, on_screen_text="159"), words, "DataPage"
    )
    assert props["durationInFrames"] == 90
    assert 0 <= props["statRevealFrame"] <= 89
    # no timed words: last frame, nothing recorded
    props, reveals = build_scene_props(_scene(), [], "DataPage")
    assert props["statRevealFrame"] == props["durationInFrames"] - 1
    assert reveals == []


# ── flag / toolchain / lock ─────────────────────────────────────────
def test_remotion_enabled_flag(monkeypatch):
    monkeypatch.delenv("REMOTION_ENABLED", raising=False)
    assert remotion_render.remotion_enabled() is False
    for v in ("1", "true", "YES"):
        monkeypatch.setenv("REMOTION_ENABLED", v)
        assert remotion_render.remotion_enabled() is True
    monkeypatch.setenv("REMOTION_ENABLED", "0")
    assert remotion_render.remotion_enabled() is False


def test_missing_toolchain_raises_with_fix(monkeypatch, tmp_path):
    monkeypatch.setattr(remotion_render, "REMOTION_DIR", tmp_path / "remotion")
    with pytest.raises(RemotionUnavailable) as ei:
        remotion_render.render_remotion_segment(
            {"durationInFrames": 30}, "DataPage", tmp_path / "o.mp4", "r1"
        )
    assert "npm install" in str(ei.value) and "browser ensure" in str(ei.value)


def test_fresh_foreign_lock_waits_then_fails_loudly(monkeypatch, tmp_path):
    lock = tmp_path / ".render_lock"
    lock.write_text(json.dumps({"pid": 1, "composition": "other"}))
    monkeypatch.setenv("REMOTION_RENDER_LOCK", str(lock))
    monkeypatch.setattr(remotion_render, "LOCK_POLL_S", 0.01)
    with pytest.raises(RemotionRenderError) as ei:
        remotion_render._acquire_lock("DataPage", 0.05, 0.01)
    assert "not stomping" in str(ei.value)
    assert lock.exists()  # the foreign lock is untouched


def test_foreign_lock_blocks_render_before_any_work(monkeypatch, tmp_path):
    lock = tmp_path / ".render_lock"
    lock.write_text("{}")
    monkeypatch.setenv("REMOTION_RENDER_LOCK", str(lock))
    monkeypatch.setenv("REMOTION_LOCK_WAIT_S", "0.05")
    monkeypatch.setenv("REMOTION_TMPDIR", str(tmp_path / "tmp"))
    monkeypatch.setattr(remotion_render, "LOCK_POLL_S", 0.01)
    monkeypatch.setattr(remotion_render, "check_toolchain", lambda: Path("remotion"))
    with patch.object(remotion_render.subprocess, "run") as run:
        with pytest.raises(RemotionRenderError):
            remotion_render.render_remotion_segment(
                {"durationInFrames": 30}, "DataPage", tmp_path / "o.mp4", "r1"
            )
        run.assert_not_called()
    assert lock.exists()


def test_stale_lock_replaced_and_released(monkeypatch, tmp_path):
    lock = tmp_path / ".render_lock"
    lock.write_text("{}")
    old = lock.stat().st_mtime - 2 * 3600
    os.utime(lock, (old, old))
    monkeypatch.setenv("REMOTION_RENDER_LOCK", str(lock))
    got = remotion_render._acquire_lock("DataPage", 0.05, 0.01)
    assert json.loads(got.read_text())["composition"] == "DataPage"


# ── _parse_form_options ─────────────────────────────────────────────
def test_form_option_motion_engine():
    assert _parse_form_options({"motion_engine": "remotion"})["motion_engine"] == "remotion"
    assert _parse_form_options({"motion_engine": "ffmpeg"})["motion_engine"] == "ffmpeg"
    assert "motion_engine" not in _parse_form_options({})
    for bad in ("after-effects", "", 1, True):
        with pytest.raises(HTTPException) as ei:
            _parse_form_options({"motion_engine": bad})
        assert ei.value.status_code == 400


# ── worker wiring (mocked render, real ffmpeg assembly like #147) ──
def _set_form_options(session_factory, plan_id, opts):
    async def _run():
        async with session_factory() as db:
            plan = (
                await db.execute(select(ShotPlan).where(ShotPlan.id == plan_id))
            ).scalar_one()
            plan.story_json = json.dumps({"form_options": opts})
            await db.commit()

    asyncio.run(_run())


def _run_worker(staged_db, tmp_path, opts):
    db_path, session_factory, owner_id = staged_db
    clip = _make_clip(tmp_path / "clip.mp4")
    audio = _make_audio(tmp_path / "narr.mp3")
    plan_id = f"plan_{uuid.uuid4().hex[:12]}"
    batch_id, generation_id = _seed_job(session_factory, owner_id, plan_id, clip)
    if opts is not None:
        _set_form_options(session_factory, plan_id, opts)

    def _tts(_req):
        return SimpleNamespace(audio_file=str(audio), provider="fixture", audio_url="")

    words = [_w("Try", 3.1), _w("it", 3.4), _w("now", 3.7)]
    render = MagicMock(side_effect=RemotionRenderError("boom: chunk 0 failed"))
    whisper = MagicMock(return_value=words)
    with patch.object(shot_plan_render, "generate_voice", _tts), patch.object(
        remotion_render, "render_remotion_segment", render
    ), patch("utils.caption_generator._whisper_word_timings", whisper):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "done", result

    async def _gen():
        async with session_factory() as db:
            g = (
                await db.execute(select(Generation).where(Generation.id == generation_id))
            ).scalar_one()
            return json.loads(g.video_plan_json or "{}")

    stages = {r["stage"]: r for r in _stage_rows(db_path, batch_id)}
    return render, stages, asyncio.run(_gen())


@pytest.mark.parametrize(
    "env,opts",
    [
        (None, None),  # flag off, nothing requested
        ("1", {"motion_engine": "ffmpeg"}),  # flag on, engine ffmpeg
        ("1", {}),  # flag on, engine absent
    ],
)
def test_remotion_path_not_invoked(monkeypatch, staged_db, tmp_path, env, opts):
    if env is None:
        monkeypatch.delenv("REMOTION_ENABLED", raising=False)
    else:
        monkeypatch.setenv("REMOTION_ENABLED", env)
    render, stages, plan_json = _run_worker(staged_db, tmp_path, opts)
    render.assert_not_called()
    assert "asset_prep.remotion" not in stages
    assert "remotion" not in plan_json


def test_engine_remotion_flag_off_records_and_uses_plates(monkeypatch, staged_db, tmp_path):
    monkeypatch.delenv("REMOTION_ENABLED", raising=False)
    render, stages, plan_json = _run_worker(
        staged_db, tmp_path, {"motion_engine": "remotion"}
    )
    render.assert_not_called()
    block = plan_json["remotion"]
    assert block["enabled"] is False and block["scenes_rendered"] == 0
    assert block["fallbacks"][0]["scene_idx"] == 1
    assert "REMOTION_ENABLED is off" in block["fallbacks"][0]["reason"]


def test_render_failure_falls_back_to_plate_and_records_reason(
    monkeypatch, staged_db, tmp_path
):
    monkeypatch.setenv("REMOTION_ENABLED", "1")
    render, stages, plan_json = _run_worker(
        staged_db, tmp_path, {"motion_engine": "remotion"}
    )
    render.assert_called_once()
    assert render.call_args.args[1] == "EndCard"  # cta part
    block = plan_json["remotion"]
    assert block["enabled"] is True and block["scenes_rendered"] == 0
    assert "boom: chunk 0 failed" in block["fallbacks"][0]["reason"]
    detail = json.loads(stages["asset_prep.remotion"]["detail"])
    assert detail["fallbacks"][0]["scene_idx"] == 1
