"""Gate 8 (Phase 3) — Wan 2.1 1.3B local-video tier tests.

Covers ``backend/utils/local_video.py`` + the Gate 8 wiring in
``backend/utils/asset_router.py`` (tier order, duration cap,
kill condition, dormant-by-default) + the render worker's
local-video clip path + the ``fetch_scene_clips``
``mode="local_video"`` hook:

  * wrapper: deterministic seed, output-path shape, seed parsing,
    fake-pipeline generation writes a real MP4 at the expected
    path, absent-model refusal names the approved download
    command, lazy import (no torch/diffusers at module top),
    overlong clips refused;
  * kill condition: pure evaluation (slow gen / unfixable OOM
    kill, plain failures do not), a mocked > 10 min generation
    disables the tier and routes the scene to the next tier
    (logged), a mocked unfixable OOM does the same;
  * router tier order: stock hit -> stock; stock miss +
    local-image miss + GPU + installed + adopted -> local-video;
    long scene (> 5s) never routed to local-video; dormant by
    default (adopted: false) -> no scene routes to local-video
    even when GPU + model are mocked present; dry-run -> no
    generation call; model absent -> refusal naming the download
    command; failed generation -> motion-plate;
  * clip validity: fixture MP4 built with real ffmpeg: ffprobe
    832x480, 5s, has frames; wrong-size fixture rejected;
  * seed recorded in the filename + ``job_events``;
  * render worker: a matched local-video scene (real 832x480
    fixture clip) upscales via ffmpeg lanczos and assembles into
    a real 1080x1920 MP4.

The Wan pipeline is MOCKED throughout (it is not installed on
this VM) — no test claims a real Wan generation here. The
micro-benchmark (one 5s clip <= 10 min, VRAM) is a laptop-only
measurement, recorded in the Gate 8 report — not a VM unit test.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from database import Base  # noqa: E402
from models import BatchJob, Generation, JobEvents, ShotPlan, ShotScene, User  # noqa: E402
from utils import local_video, render_guard, shot_plan_render  # noqa: E402
from utils.asset_router import (  # noqa: E402
    ASSET_SOURCES,
    plan_routing_warnings,
    record_local_video_event,
    route_plan,
    route_scene,
)
from utils.model_registry import ModelNotInstalledError  # noqa: E402
from utils.video_pipeline import ScenePlan, fetch_scene_clips  # noqa: E402

STOCK_URL = "https://example.test/stock-clip.mp4"
OWNER_EMAIL = "krishna.dhakal03@gmail.com"
TOPIC = "chair-stand test"


def _scene(idx=0, part="body", keywords=None, visual="person standing up from a chair",
           narration="Stand up and sit down five times.", on_screen="5 TIMES",
           score=3, start=0.0, end=3.0):
    return {
        "idx": idx,
        "part": part,
        "source_text": narration,
        "subtitle": on_screen,
        "visual_description": visual,
        "keywords": keywords or ["chair", "stand"],
        "energy": "curiosity",
        "visual_score": score,
        "start": start,
        "end": end,
    }


def _run(coro):
    return asyncio.run(coro)


def _no_stock():
    """Both stock providers miss (context manager)."""
    return (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.asset_router._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
    )


@pytest.fixture(autouse=True)
def _reset_kill_flag():
    local_video.reset_kill_for_tests()
    yield
    local_video.reset_kill_for_tests()


# ── Fixtures (real ffmpeg files) ────────────────────────────────────────────


def _make_wan_fixture(path: Path, duration: float = 5.0) -> Path:
    """A real 832x480 MP4 shaped like a Wan clip (testsrc, 16 fps)."""
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"testsrc=size=832x480:rate=16:duration={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(path),
        ],
        check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _make_wrong_size_fixture(path: Path) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", "testsrc=size=640x480:rate=16:duration=5",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _fake_video_export(frames, out_path: Path, fps: int) -> Path:
    """Test-only stand-in for diffusers' ``export_to_video``: write
    the frames as a PNG sequence and encode a real MP4 with ffmpeg."""
    import tempfile

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        for i, frame in enumerate(frames):
            frame.save(str(tmpdir / f"frame_{i:03d}.png"), format="PNG")
        subprocess.run(
            [
                "ffmpeg", "-y", "-framerate", str(int(fps)),
                "-i", str(tmpdir / "frame_%03d.png"),
                "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-movflags", "+faststart", str(out_path),
            ],
            check=True, timeout=60,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    return out_path


class _FakePipeline:
    """Stand-in for the diffusers pipeline: records the call and
    returns 33 PIL frames at 832x480."""

    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        frames = [
            Image.new("RGB", (832, 480), (30 + i, 120, 200))
            for i in range(33)
        ]
        return SimpleNamespace(frames=frames)


def _adopted_registry():
    """A fake registry whose Wan record is adopted (laptop state)."""
    return SimpleNamespace(
        get_model=lambda model_id: (
            SimpleNamespace(adopted=True, installed=True)
            if model_id == local_video.MODEL_ID
            else None
        )
    )


# ── local_video: seeds, paths, lazy import ──────────────────────────────────


def test_derive_seed_is_deterministic_and_scene_scoped():
    assert local_video.derive_seed("person standing", 1) == local_video.derive_seed(
        "person standing", 1
    )
    assert local_video.derive_seed("person standing", 1) != local_video.derive_seed(
        "person standing", 2
    )
    assert local_video.derive_seed("person standing", 1) != local_video.derive_seed(
        "person sitting", 1
    )


def test_output_path_shape_and_run_id_sanitised():
    path = local_video.output_path("plan-abc", 2, 12345)
    assert path.name == "wan_2_12345.mp4"
    assert path.parent.name == "plan-abc"
    assert path.parent.parent.name == "generated_videos"
    # A hostile run_id is a directory name, never a path.
    assert ".." not in local_video.output_path("../../etc", 0, 1).parts
    assert local_video.output_path(None, 0, 1).parent.name == "wan"


def test_parse_wan_seed_round_trip():
    assert local_video.parse_wan_seed("wan_2_12345.mp4") == 12345
    assert local_video.parse_wan_seed("/x/y/wan_0_987.mp4") == 987
    assert local_video.parse_wan_seed("sdxl_2_12345.png") is None
    assert local_video.parse_wan_seed("wan_2_notanumber.mp4") is None


def test_module_imports_without_torch_or_diffusers():
    """Lazy load: importing the wrapper must not pull in torch or
    diffusers (neither is installed on this VM; the backend must
    boot without them)."""
    assert "torch" not in sys.modules
    assert "diffusers" not in sys.modules
    import utils.local_video  # noqa: F401 — already imported above

    assert "torch" not in sys.modules
    assert "diffusers" not in sys.modules


def test_availability_on_this_vm_is_false_with_reasons():
    avail = local_video.availability()
    assert avail["available"] is False
    assert avail["tier_enabled"] is False
    assert avail["gpu_available"] is False
    assert avail["model_installed"] is False
    assert avail["killed"] is False
    assert "not adopted" in avail["reason"]
    assert "no GPU" in avail["reason"]
    assert "not installed" in avail["reason"]


def test_wan_enabled_default_off(monkeypatch):
    monkeypatch.delenv("WAN_ENABLED", raising=False)
    assert local_video.wan_enabled() is False
    monkeypatch.setenv("WAN_ENABLED", "1")
    assert local_video.wan_enabled() is True


def test_tier_enabled_needs_both_keys(monkeypatch):
    """Env alone cannot adopt; registry alone cannot either."""
    monkeypatch.delenv("WAN_ENABLED", raising=False)
    assert local_video.tier_enabled(registry=_adopted_registry()) is False
    monkeypatch.setenv("WAN_ENABLED", "1")
    assert local_video.tier_enabled(registry=_adopted_registry()) is True
    not_adopted = SimpleNamespace(
        get_model=lambda model_id: SimpleNamespace(adopted=False, installed=True)
    )
    assert local_video.tier_enabled(registry=not_adopted) is False


def test_require_model_refuses_naming_the_download_command():
    with pytest.raises(ModelNotInstalledError) as excinfo:
        local_video.require_model()
    msg = str(excinfo.value)
    assert "wan-2.1-t2v-1.3b" in msg
    assert (
        "huggingface-cli download Wan-AI/Wan2.1-T2V-1.3B-Diffusers "
        "--local-dir C:\\AI\\models\\wan\\Wan2.1-T2V-1.3B-Diffusers" in msg
    )
    assert "18022 MB" in msg


def test_generate_video_refuses_without_a_model():
    """No injected pipeline + absent model file -> refusal naming
    the approved download (never a silent download)."""
    with pytest.raises(ModelNotInstalledError) as excinfo:
        local_video.generate_video("a person standing from a chair")
    assert (
        "huggingface-cli download Wan-AI/Wan2.1-T2V-1.3B-Diffusers"
        in str(excinfo.value)
    )


def test_generate_video_rejects_empty_prompt():
    with pytest.raises(ValueError, match="non-empty prompt"):
        local_video.generate_video("   ", pipeline=_FakePipeline())


def test_generate_video_rejects_overlong_clip():
    """A > 5s clip is refused at the seam — long scenes are split
    or stay stock, never generated whole."""
    with pytest.raises(ValueError, match="over the 5s local-video cap"):
        local_video.generate_video(
            "a person standing", num_frames=200, pipeline=_FakePipeline()
        )


def test_generate_video_with_fake_pipeline_writes_mp4(tmp_path, monkeypatch):
    """Injected pipeline + injected exporter: a real MP4 lands at
    the expected path, the filename carries the seed, and the
    pipeline got the seam arguments (prompt, 832x480, 33 frames,
    16 fps, 50 steps)."""
    fake = _FakePipeline()
    monkeypatch.setattr(
        local_video,
        "output_path",
        lambda run_id, scene_idx, seed: (
            tmp_path / f"wan_{scene_idx}_{seed}.mp4"
        ),
    )
    out = local_video.generate_video(
        "person standing up from a chair",
        scene_idx=2,
        run_id="run-test",
        pipeline=fake,
        video_export=_fake_video_export,
    )
    path = Path(out)
    assert path.name.startswith("wan_2_")
    assert path.suffix == ".mp4"
    assert path.is_file()
    info = local_video.ffprobe_clip(path)
    assert (info["width"], info["height"]) == (832, 480)
    assert info["nb_frames"] == 33
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["prompt"] == "person standing up from a chair"
    assert (call["width"], call["height"]) == (832, 480)
    assert call["num_frames"] == 33
    assert call["num_inference_steps"] == 50
    # The seed in the filename is the derived seed for this prompt.
    seed = local_video.parse_wan_seed(path)
    assert seed == local_video.derive_seed(
        "person standing up from a chair", 2
    )


def test_generate_video_uses_explicit_seed(tmp_path, monkeypatch):
    monkeypatch.setattr(
        local_video,
        "output_path",
        lambda run_id, scene_idx, seed: (
            tmp_path / f"wan_{scene_idx}_{seed}.mp4"
        ),
    )
    fake = _FakePipeline()
    out = local_video.generate_video(
        "a bright living room",
        seed=424242,
        scene_idx=0,
        run_id="run-test",
        pipeline=fake,
        video_export=_fake_video_export,
    )
    assert Path(out).name == "wan_0_424242.mp4"


def test_generate_video_pipeline_error_propagates_unchanged():
    """A fake-pipeline failure that is NOT an OOM is not swallowed
    and does NOT trip the kill — it propagates so the router can
    fall back to the motion-plate with the tier still enabled."""
    failing = MagicMock(side_effect=RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        local_video.generate_video("x", pipeline=failing)
    assert local_video.is_killed() is False


# ── Kill condition ──────────────────────────────────────────────────────────


def test_kill_condition_fixture_is_pending():
    fixture = local_video.GATE8_KILL_CONDITION
    assert fixture["decision"] == "PENDING"
    assert fixture["kill_seconds"] == 600.0
    assert "RE-SCOPE" in fixture["bar"]
    assert fixture["evidence"]["gen_seconds"] is None
    assert fixture["evidence"]["path_tried"] is None


def test_evaluate_kill_condition_slow_generation():
    kill, reason = local_video.evaluate_kill_condition(gen_seconds=601.0)
    assert kill is True
    assert "601.0s" in reason
    assert "600s" in reason
    assert local_video.evaluate_kill_condition(gen_seconds=600.0)[0] is False
    assert local_video.evaluate_kill_condition(gen_seconds=300.0)[0] is False
    assert local_video.evaluate_kill_condition()[0] is False


def test_evaluate_kill_condition_oom_vs_plain_failure():
    kill, _ = local_video.evaluate_kill_condition(
        error=RuntimeError("CUDA out of memory")
    )
    assert kill is True
    kill, _ = local_video.evaluate_kill_condition(error=RuntimeError("boom"))
    assert kill is False


def test_slow_generation_trips_kill_and_disables_tier(tmp_path, monkeypatch):
    """A mocked > 10 min generation (kill_seconds=0 forces the trip
    without waiting) disables the tier in-process."""
    monkeypatch.setattr(
        local_video,
        "output_path",
        lambda run_id, scene_idx, seed: (
            tmp_path / f"wan_{scene_idx}_{seed}.mp4"
        ),
    )
    with pytest.raises(local_video.KillConditionTriggered, match="kill"):
        local_video.generate_video(
            "person standing up from a chair",
            scene_idx=0,
            run_id="run-test",
            pipeline=_FakePipeline(),
            video_export=_fake_video_export,
            kill_seconds=0.0,
        )
    assert local_video.is_killed() is True
    assert "kill bar" in local_video.kill_reason()
    # The tier now refuses outright, even with a working pipeline.
    with pytest.raises(local_video.KillConditionTriggered):
        local_video.generate_video(
            "person standing up from a chair",
            pipeline=_FakePipeline(),
            video_export=_fake_video_export,
        )
    assert local_video.availability()["available"] is False
    assert local_video.availability()["killed"] is True


def test_unfixable_oom_trips_kill(tmp_path, monkeypatch):
    """A mocked unfixable OOM (injected pipeline — no offload to
    retry) trips the kill condition and disables the tier."""
    failing = MagicMock(side_effect=RuntimeError("CUDA out of memory"))
    with pytest.raises(local_video.KillConditionTriggered, match="OOM"):
        local_video.generate_video("x", pipeline=failing)
    assert local_video.is_killed() is True


# ── Clip validity (real ffmpeg fixtures) ────────────────────────────────────


def test_clip_validity_fixture_mp4(tmp_path):
    """Fixture MP4, built with real ffmpeg on this VM: ffprobe
    832x480, 5s, has frames — and validate_clip passes it."""
    clip = _make_wan_fixture(tmp_path / "wan_fixture.mp4", duration=5.0)
    info = local_video.ffprobe_clip(clip)
    assert (info["width"], info["height"]) == (832, 480)
    assert abs(info["duration_s"] - 5.0) <= 0.5
    assert info["nb_frames"] is not None and info["nb_frames"] > 0
    assert local_video.validate_clip(clip, duration_s=5.0)["width"] == 832


def test_validate_clip_rejects_wrong_size(tmp_path):
    clip = _make_wrong_size_fixture(tmp_path / "wrong.mp4")
    with pytest.raises(RuntimeError, match="640x480"):
        local_video.validate_clip(clip, duration_s=5.0)


def test_upscale_clip_lanczos(tmp_path):
    """480p clip -> 1080x1920 via ffmpeg lanczos (real ffmpeg)."""
    src = _make_wan_fixture(tmp_path / "src.mp4", duration=5.0)
    dst = tmp_path / "upscaled.mp4"
    out = local_video.upscale_clip_lanczos(src, dst)
    assert Path(out).is_file()
    info = local_video.ffprobe_clip(out)
    assert (info["width"], info["height"]) == (1080, 1920)
    assert info["nb_frames"] is not None and info["nb_frames"] > 0


def test_upscale_clip_lanczos_refuses_missing_source(tmp_path):
    with pytest.raises(FileNotFoundError, match="upscale source missing"):
        local_video.upscale_clip_lanczos(
            tmp_path / "nope.mp4", tmp_path / "out.mp4"
        )


# ── Router: tier order ──────────────────────────────────────────────────────


def test_asset_sources_enum_order():
    # Gate 8: final tier order — local-video after local-image,
    # before motion-plate.
    assert ASSET_SOURCES == (
        "stock",
        "local-image",
        "local-video",
        "motion-plate",
        "runway",
    )


def _adopted(monkeypatch):
    """Adopt the tier for one test: env flag + registry record."""
    monkeypatch.setenv("WAN_ENABLED", "1")
    monkeypatch.setattr(
        local_video, "is_adopted", lambda registry=None: True
    )


def test_stock_hit_never_calls_video_generation(monkeypatch):
    """Stock hit -> stock; the Wan tier is never attempted."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
        patch("utils.asset_router.local_video.generate_video", gen),
    ):
        result = _run(route_scene(_scene(), budget=0.0, run_id="r1"))
    assert result["asset_source"] == "stock"
    assert result["asset_ref"] == STOCK_URL
    assert result["asset_status"] == "matched"
    gen.assert_not_called()


def test_stock_miss_local_image_miss_routes_local_video(monkeypatch):
    """Stock miss + local-image miss + GPU + installed + adopted ->
    local-video, matched, seed recorded in the result."""
    fake_path = "/tmp/fake-gen/wan_1_777.mp4"
    _adopted(monkeypatch)
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_image.availability",
            return_value={
                "available": True,
                "reason": "",
                "gpu_available": True,
                "model_installed": True,
            },
        ),
        patch(
            "utils.asset_router.local_image.generate_image",
            side_effect=RuntimeError("SDXL failed"),
        ),
        patch(
            "utils.asset_router.local_video.availability",
            return_value={
                "available": True,
                "reason": "",
                "gpu_available": True,
                "model_installed": True,
                "tier_enabled": True,
                "killed": False,
            },
        ),
        patch(
            "utils.asset_router.local_video.generate_video",
            return_value=fake_path,
        ) as gen,
    ):
        result = _run(route_scene(_scene(idx=1), budget=0.0, run_id="plan-1"))
    assert result["asset_source"] == "local-video"
    assert result["asset_status"] == "matched"
    assert result["asset_ref"] == fake_path
    assert result["seed"] == 777
    assert "seed 777" in result["reason"]
    gen.assert_called_once()
    _args, kwargs = gen.call_args
    assert kwargs["scene_idx"] == 1
    assert kwargs["run_id"] == "plan-1"


def test_dormant_by_default_no_scene_routes_to_local_video(monkeypatch):
    """Tier dormant by default (adopted: false, WAN_ENABLED unset):
    no scene routes to local-video even when GPU + model are
    mocked present — the tier is never even attempted."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    monkeypatch.delenv("WAN_ENABLED", raising=False)
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_video.availability",
            return_value={
                "available": True,
                "reason": "",
                "gpu_available": True,
                "model_installed": True,
                "tier_enabled": False,
                "killed": False,
            },
        ),
        patch("utils.asset_router.local_video.generate_video", gen),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert result["asset_ref"] is None
    assert "not adopted" in result["reason"]
    gen.assert_not_called()


def test_long_scene_never_routed_to_local_video(monkeypatch):
    """A scene over 5s is never routed to local-video — it stays
    stock / motion-plate; splitting is a render-time decision."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    _adopted(monkeypatch)
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_image.availability",
            return_value={
                "available": False,
                "reason": "no GPU",
                "gpu_available": False,
                "model_installed": False,
            },
        ),
        patch(
            "utils.asset_router.local_video.availability",
            return_value={
                "available": True,
                "reason": "",
                "gpu_available": True,
                "model_installed": True,
                "tier_enabled": True,
                "killed": False,
            },
        ),
        patch("utils.asset_router.local_video.generate_video", gen),
    ):
        result = _run(route_scene(_scene(start=0.0, end=8.0), budget=0.0))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert "over the 5s" in result["reason"]
    gen.assert_not_called()


def test_dry_run_makes_no_video_call(monkeypatch):
    """Dry-run routing spends $0 and makes no provider call — the
    Wan tier is never attempted, even with a GPU + model."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    _adopted(monkeypatch)
    with patch(
        "utils.asset_router.local_video.generate_video", gen
    ), patch(
        "utils.asset_router.local_video.availability",
        return_value={
            "available": True,
            "reason": "",
            "gpu_available": True,
            "model_installed": True,
            "tier_enabled": True,
            "killed": False,
        },
    ):
        result = _run(route_scene(_scene(), budget=0.0, dry_run=True))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    gen.assert_not_called()


def test_model_absent_refusal_names_download_command(monkeypatch):
    """GPU present but the model file absent -> the local-video tier
    REFUSES naming the approved download command, and the scene
    falls back to the motion-plate proposal with that refusal in
    its reason (never a silent download, never a silent fallback)."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    _adopted(monkeypatch)
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_image.availability",
            return_value={
                "available": False,
                "reason": "no GPU",
                "gpu_available": False,
                "model_installed": False,
            },
        ),
        patch(
            "utils.asset_router.local_video.availability",
            return_value={
                "available": False,
                "reason": "Wan model not installed",
                "gpu_available": True,
                "model_installed": False,
                "tier_enabled": True,
                "killed": False,
            },
        ),
        patch("utils.asset_router.local_video.generate_video", gen),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert (
        "huggingface-cli download Wan-AI/Wan2.1-T2V-1.3B-Diffusers "
        "--local-dir C:\\AI\\models\\wan\\Wan2.1-T2V-1.3B-Diffusers"
        in result["reason"]
    )
    assert "Local-video refused" in result["reason"]
    gen.assert_not_called()


def test_failed_generation_falls_back_to_motion_plate(monkeypatch):
    """A generation that raises (e.g. a plain pipeline error) falls
    back to the motion-plate proposal with the failure recorded —
    and does NOT trip the kill."""
    _adopted(monkeypatch)
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_image.availability",
            return_value={
                "available": False,
                "reason": "no GPU",
                "gpu_available": False,
                "model_installed": False,
            },
        ),
        patch(
            "utils.asset_router.local_video.availability",
            return_value={
                "available": True,
                "reason": "",
                "gpu_available": True,
                "model_installed": True,
                "tier_enabled": True,
                "killed": False,
            },
        ),
        patch(
            "utils.asset_router.local_video.generate_video",
            side_effect=RuntimeError("pipeline blew up"),
        ),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert "Local-video generation failed" in result["reason"]
    assert local_video.is_killed() is False


def test_kill_trip_disables_tier_and_routes_next(monkeypatch):
    """A mocked kill-condition trip (generation > 10 min / unfixable
    OOM) disables the tier and routes the scene to the next tier,
    logged — and the tier stays disabled for the next scene."""
    _adopted(monkeypatch)

    def _trip(*args, **kwargs):
        local_video.record_kill("mocked: generation took 601.0s")
        raise local_video.KillConditionTriggered(
            "mocked: generation took 601.0s"
        )

    avail = {
        "available": True,
        "reason": "",
        "gpu_available": True,
        "model_installed": True,
        "tier_enabled": True,
        "killed": False,
    }
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_image.availability",
            return_value={
                "available": False,
                "reason": "no GPU",
                "gpu_available": False,
                "model_installed": False,
            },
        ),
        patch(
            "utils.asset_router.local_video.availability",
            return_value=avail,
        ),
        patch(
            "utils.asset_router.local_video.generate_video",
            side_effect=_trip,
        ),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert "KILL CONDITION" in result["reason"]
    assert local_video.is_killed() is True
    # Second scene: the tier is disabled in-process, so generation
    # is never attempted again.
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_image.availability",
            return_value={
                "available": False,
                "reason": "no GPU",
                "gpu_available": False,
                "model_installed": False,
            },
        ),
        patch("utils.asset_router.local_video.generate_video", gen),
    ):
        result2 = _run(route_scene(_scene(idx=1), budget=0.0))
    assert result2["asset_source"] == "motion-plate"
    assert "kill condition" in result2["reason"].lower()
    gen.assert_not_called()


# ── Cap counting: local-video scenes do not count ───────────────────────────


def test_cap_counts_plates_not_local_videos(monkeypatch):
    """2 plates + 2 local-video scenes -> NO cap warning (the cap
    counts motion-plate scenes only — Gate 5 cap-rule change)."""
    _adopted(monkeypatch)
    calls = {"n": 0}

    def _gen(prompt, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            return f"/tmp/fake-gen/wan_{kwargs['scene_idx']}_777.mp4"
        raise RuntimeError("Wan failed")

    scenes = [
        _scene(idx=0, start=0.0, end=3.0),
        _scene(idx=1, start=3.0, end=6.0),
        _scene(idx=2, start=6.0, end=9.0),
        _scene(idx=3, start=9.0, end=12.0),
    ]
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_image.availability",
            return_value={
                "available": False,
                "reason": "no GPU",
                "gpu_available": False,
                "model_installed": False,
            },
        ),
        patch(
            "utils.asset_router.local_video.availability",
            return_value={
                "available": True,
                "reason": "",
                "gpu_available": True,
                "model_installed": True,
                "tier_enabled": True,
                "killed": False,
            },
        ),
        patch(
            "utils.asset_router.local_video.generate_video",
            side_effect=_gen,
        ),
    ):
        results, warnings = _run(route_plan(scenes, budget=0.0, run_id="plan-cap"))
    sources = [r["asset_source"] for r in results]
    assert sources == [
        "local-video",
        "local-video",
        "motion-plate",
        "motion-plate",
    ]
    assert warnings == []
    assert plan_routing_warnings(results) == []


# ── Seed in job_events ──────────────────────────────────────────────────────


@pytest.fixture
def scratch_db(tmp_path):
    """Minimal scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate8_local_video.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    session_factory = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _setup():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_factory() as session:
            owner = User(email=OWNER_EMAIL, password_hash="hash", plan="pro")
            session.add(owner)
            await session.commit()
            return owner.id

    owner_id = asyncio.run(_setup())
    yield session_factory, owner_id
    asyncio.run(engine.dispose())


def test_seed_recorded_in_job_events(scratch_db):
    """record_local_video_event writes a row naming the scene, the
    file, and the seed — the audit trail for exact regeneration."""
    session_factory, _owner_id = scratch_db

    async def _run():
        async with session_factory() as session:
            await record_local_video_event(
                session,
                job_id="plan-xyz",
                scene_idx=2,
                clip_path="/x/generated_videos/plan-xyz/wan_2_424242.mp4",
                seed=424242,
            )
            await session.commit()
        async with session_factory() as session:
            rows = (
                await session.execute(select(JobEvents))
            ).scalars().all()
            return rows

    rows = asyncio.run(_run())
    assert len(rows) == 1
    row = rows[0]
    assert row.job_id == "plan-xyz"
    assert row.stage == "asset-router"
    assert row.status == "local-video"
    assert "scene 2" in row.detail
    assert "wan_2_424242.mp4" in row.detail
    assert "424242" in row.detail


# ── Render worker: local-video clip → real 1080x1920 MP4 ───────────────────


def _make_audio(path: Path, duration: float = 5.1) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"sine=frequency=440:duration={duration}",
            "-ar", "44100", "-ac", "2", str(path),
        ],
        check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _make_clip(path: Path, duration: float = 3.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", f"color=c=0xE8E8E8:s=1080x1920:r=30:d={duration}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-movflags", "+faststart", str(path),
        ],
        check=True, timeout=60,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return path


def _ffprobe(path: Path) -> dict:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_type,width,height",
            "-show_entries", "format=duration",
            "-of", "json", str(path),
        ],
        check=True, capture_output=True, text=True, timeout=30,
    )
    return json.loads(out.stdout)


@pytest.fixture(autouse=True)
def _reset_render_guard(monkeypatch):
    monkeypatch.setenv("MAX_CONCURRENT_VIDEO_RENDERS", "1")
    render_guard.reset_render_guard_for_tests()
    yield
    render_guard.reset_render_guard_for_tests()


def _seed_job(session_factory, owner_id, plan_id, scenes, planned_duration_s=5.1):
    batch_id = f"batch_{uuid.uuid4().hex[:12]}"

    async def _run():
        async with session_factory() as session:
            batch = BatchJob(
                id=batch_id, user_id=owner_id, total_videos=1, status="queued"
            )
            session.add(batch)
            generation = Generation(
                user_id=owner_id, input_type="text",
                input_content=TOPIC, topic=TOPIC, status="processing",
                batch_id=batch_id,
            )
            session.add(generation)
            await session.flush()
            plan = ShotPlan(
                id=plan_id, generation_id=generation.id, user_id=owner_id,
                topic=TOPIC, format="bodytruth-test", status="approved",
                planned_duration_s=planned_duration_s,
            )
            session.add(plan)
            await session.flush()
            for spec in scenes:
                session.add(
                    ShotScene(
                        shot_plan_id=plan_id,
                        idx=spec["idx"],
                        start_s=spec["start_s"],
                        end_s=spec["end_s"],
                        part=spec["part"],
                        narration_text=spec["narration_text"],
                        on_screen_text=spec.get("on_screen_text"),
                        visual_description=spec.get("visual_description"),
                        keywords=json.dumps(spec.get("keywords") or []),
                        energy=spec.get("energy"),
                        asset_source=spec.get("asset_source"),
                        asset_ref=spec.get("asset_ref"),
                        asset_status=spec.get("asset_status", "unmatched"),
                        fallback_reason=spec.get("fallback_reason"),
                        visual_score=spec.get("visual_score"),
                        credits_cost=0.0,
                    )
                )
            await session.commit()
            return batch_id, generation.id

    return asyncio.run(_run())


def _rows(session_factory, model, **filters):
    async def _run():
        async with session_factory() as session:
            q = select(model)
            for key, value in filters.items():
                q = q.where(getattr(model, key) == value)
            return (await session.execute(q)).scalars().all()

    return asyncio.run(_run())


def test_worker_renders_local_video_scene(scratch_db, tmp_path):
    """Stock scene + matched local-video scene (real 832x480
    fixture clip, 33 frames at 16 fps) -> the worker upscales via
    ffmpeg lanczos and assembles a real 1080x1920 MP4; the seed
    lands in job_events."""
    session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=3.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=5.1)
    wan_clip = _make_wan_fixture(
        tmp_path / "wan_1_424242.mp4", duration=33 / 16
    )
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _seed_job(session_factory, owner_id, plan_id, scenes=[
        {
            "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
            "narration_text": "Can you pass the chair-stand test?",
            "on_screen_text": "CAN YOU PASS?",
            "visual_description": "Hero close-up mid-test",
            "keywords": ["chair", "stand", "test"],
            "energy": "urgency", "visual_score": 10,
            "asset_source": "stock", "asset_ref": str(clip),
            "asset_status": "matched",
        },
        {
            "idx": 1, "start_s": 3.0, "end_s": 5.1, "part": "body",
            "narration_text": "Stand up and sit down five times.",
            "on_screen_text": "5 TIMES",
            "visual_description": "person standing up from a chair",
            "keywords": ["chair", "stand"],
            "energy": "curiosity", "visual_score": 8,
            "asset_source": "local-video", "asset_ref": str(wan_clip),
            "asset_status": "matched",
        },
    ])
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    video_path = None
    try:
        with (
            patch.object(shot_plan_render, "generate_voice", tts),
            patch(
                "utils.video_pipeline.fetch_runwayml_clip",
                side_effect=RuntimeError("Runway must never be called"),
            ),
        ):
            result = asyncio.run(
                shot_plan_render.run_shot_plan_render(
                    plan_id, owner_id, session_factory=session_factory
                )
            )
        assert result["status"] == "done", result
        video_path = result["video_file"]
        assert Path(video_path).exists()
        probe = _ffprobe(Path(video_path))
        video_stream = next(
            s for s in probe["streams"] if s["codec_type"] == "video"
        )
        assert (video_stream["width"], video_stream["height"]) == (1080, 1920)
        assert any(s["codec_type"] == "audio" for s in probe["streams"])
        assert abs(float(probe["format"]["duration"]) - 5.1) <= 0.5
        events = _rows(session_factory, JobEvents, status="local-video")
        assert len(events) == 1
        assert "scene 1" in events[0].detail
        assert "wan_1_424242.mp4" in events[0].detail
        assert "424242" in events[0].detail
    finally:
        if video_path:
            for suffix in ("", ".tmp"):
                try:
                    Path(str(video_path) + suffix).unlink(missing_ok=True)
                except OSError:
                    pass


def test_worker_fails_visibly_when_local_video_missing(scratch_db, tmp_path):
    """A local-video scene whose clip file is gone fails visibly —
    never a silent re-search or substitution.

    Phase 4, Gate 5: the failure now comes from the QA T7 fail-fast
    at render start (before the slot / TTS), not from the asset-prep
    stage after TTS — the message changed, the guarantee did not,
    and no TTS is burned.
    """
    session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=3.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=5.1)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _seed_job(session_factory, owner_id, plan_id, scenes=[
        {
            "idx": 0, "start_s": 0.0, "end_s": 3.0, "part": "hook",
            "narration_text": "Can you pass the chair-stand test?",
            "on_screen_text": "CAN YOU PASS?",
            "visual_description": "Hero close-up mid-test",
            "keywords": ["chair", "stand", "test"],
            "energy": "urgency", "visual_score": 10,
            "asset_source": "stock", "asset_ref": str(clip),
            "asset_status": "matched",
        },
        {
            "idx": 1, "start_s": 3.0, "end_s": 5.1, "part": "body",
            "narration_text": "Stand up and sit down five times.",
            "on_screen_text": "5 TIMES",
            "visual_description": "person standing up from a chair",
            "keywords": ["chair", "stand"],
            "energy": "curiosity", "visual_score": 8,
            "asset_source": "local-video",
            "asset_ref": str(tmp_path / "wan_1_424242.mp4"),
            "asset_status": "matched",
        },
    ])
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    with (
        patch.object(shot_plan_render, "generate_voice", tts),
        patch(
            "utils.video_pipeline.fetch_runwayml_clip",
            side_effect=RuntimeError("Runway must never be called"),
        ),
    ):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "failed", result
    plans = _rows(session_factory, ShotPlan, id=plan_id)
    assert len(plans) == 1
    assert plans[0].status == "failed"
    assert "QA T7" in (plans[0].error_message or "")
    assert "scene 1 (local-video) asset file missing" in (
        plans[0].error_message or ""
    )
    assert "wan_1_424242.mp4" in (plans[0].error_message or "")
    tts.assert_not_called()


# ── fetch_scene_clips: mode="local_video" hook ─────────────────────────────


def _make_scene_plan(idx=0, start=0.0, end=5.0, asset_source="local-video"):
    return ScenePlan(
        idx=idx,
        start=start,
        end=end,
        part="body",
        source_text="Stand up and sit down five times.",
        subtitle="5 TIMES",
        visual_description="person standing up from a chair",
        keywords=["chair", "stand"],
        energy="curiosity",
        asset_source=asset_source,
    )


def test_fetch_local_video_mode_generates_clip(tmp_path, monkeypatch):
    """mode="local_video": a local-video scene generates its clip
    here (mocked Wan pipeline) instead of fetching stock or
    calling Runway — no stock search runs at all."""
    fixture = _make_wan_fixture(tmp_path / "wan_fixture.mp4", duration=33 / 16)

    def _fake_gen(prompt, *, scene_idx, run_id, **kwargs):
        seed = local_video.derive_seed(prompt, scene_idx)
        dest = local_video.output_path(run_id, scene_idx, seed)
        dest.parent.mkdir(parents=True, exist_ok=True)
        import shutil

        shutil.copyfile(fixture, dest)
        return str(dest)

    scene = _make_scene_plan(idx=1, start=0.0, end=5.0)
    with (
        patch(
            "utils.video_pipeline._search_pexels_video",
            new=AsyncMock(
                side_effect=AssertionError("stock must not be searched")
            ),
        ),
        patch(
            "utils.video_pipeline._search_pixabay_video",
            new=AsyncMock(
                side_effect=AssertionError("stock must not be searched")
            ),
        ),
        patch("utils.local_video.generate_video", side_effect=_fake_gen),
    ):
        scenes = asyncio.run(
            fetch_scene_clips([scene], run_id="run-lv", mode="local_video")
        )
    assert len(scenes) == 1
    assert scenes[0].clip_path is not None
    assert Path(scenes[0].clip_path).is_file()
    assert Path(scenes[0].clip_path).name.startswith("wan_1_")
    info = local_video.ffprobe_clip(scenes[0].clip_path)
    assert (info["width"], info["height"]) == (832, 480)


def test_fetch_local_video_mode_long_scene_falls_back_to_stock(monkeypatch):
    """mode="local_video" with an 8s local-video scene: no Wan
    generation is attempted — the scene falls through to the
    stock path (which finds nothing here, so the fetch fails
    visibly naming the scene)."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    scene = _make_scene_plan(idx=0, start=0.0, end=8.0)
    with (
        patch(
            "utils.video_pipeline._search_pexels_video",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "utils.video_pipeline._search_pixabay_video",
            new=AsyncMock(return_value=None),
        ),
        patch("utils.local_video.generate_video", gen),
    ):
        with pytest.raises(
            RuntimeError, match="No matching stock clips found for any scene"
        ):
            asyncio.run(
                fetch_scene_clips([scene], run_id="run-lv", mode="local_video")
            )
    gen.assert_not_called()
