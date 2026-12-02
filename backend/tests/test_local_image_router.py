"""Gate 5 (Phase 3) — SDXL local-image tier tests.

Covers ``backend/utils/local_image.py`` + the Gate 5 wiring in
``backend/utils/asset_router.py`` (tier order, cap counting, seed
audit trail) + the render worker's local-image plate path:

  * wrapper: deterministic seed, output-path shape, seed parsing,
    fake-pipeline generation writes a real PNG at the expected
    path, absent-model refusal names the approved download
    command, lazy import (no torch/diffusers at module top);
  * router tier order: stock hit -> stock; stock miss + GPU +
    installed -> local-image; GPU absent -> motion-plate proposal;
    dry-run -> no generation call; model absent -> refusal naming
    the download command; failed generation -> motion-plate;
  * cap counting: 2 plates + 2 local-image scenes -> no cap
    warning; 3 plates -> warning; the cap counts plates only
    (``plan_routing_warnings`` + ``_apply_scene_asset_strategy``);
  * seed recorded in the filename + ``job_events``;
  * render worker: a matched local-image scene (real SDXL-shaped
    PNG fixture) upscales via ffmpeg lanczos and assembles into a
    real 1080x1920 MP4.

The diffusers pipeline is MOCKED throughout (it is not installed
on this VM) — no test claims a real SDXL generation here. The
laptop-only determinism check (same prompt + same seed ->
identical file hash on the same machine) is a laptop acceptance
item, recorded in the Gate 5 report — not a VM unit test.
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
from utils import local_image, render_guard, shot_plan_render  # noqa: E402
from utils.asset_router import (  # noqa: E402
    ASSET_SOURCES,
    plan_routing_warnings,
    record_local_image_event,
    route_plan,
    route_scene,
)
from utils.model_registry import ModelNotInstalledError  # noqa: E402
from utils.video_pipeline import (  # noqa: E402
    ScenePlan,
    _apply_scene_asset_strategy,
    counts_against_non_stock_cap,
)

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


class _FakePipeline:
    """Stand-in for the diffusers pipeline: records the call and
    returns a real 1024x1024 image."""

    def __init__(self):
        self.calls = []

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            images=[Image.new("RGB", (1024, 1024), (200, 30, 30))]
        )


# ── local_image: seeds, paths, lazy import ───────────────────────────────────


def test_derive_seed_is_deterministic_and_scene_scoped():
    assert local_image.derive_seed("person standing", 1) == local_image.derive_seed(
        "person standing", 1
    )
    assert local_image.derive_seed("person standing", 1) != local_image.derive_seed(
        "person standing", 2
    )
    assert local_image.derive_seed("person standing", 1) != local_image.derive_seed(
        "person sitting", 1
    )


def test_output_path_shape_and_run_id_sanitised():
    path = local_image.output_path("plan-abc", 2, 12345)
    assert path.name == "sdxl_2_12345.png"
    assert path.parent.name == "plan-abc"
    assert path.parent.parent.name == "generated_videos"
    # A hostile run_id is a directory name, never a path.
    assert ".." not in local_image.output_path("../../etc", 0, 1).parts
    assert local_image.output_path(None, 0, 1).parent.name == "sdxl"


def test_parse_sdxl_seed_round_trip():
    assert local_image.parse_sdxl_seed("sdxl_2_12345.png") == 12345
    assert local_image.parse_sdxl_seed("/x/y/sdxl_0_987.png") == 987
    assert local_image.parse_sdxl_seed("hero_0.mp4") is None
    assert local_image.parse_sdxl_seed("sdxl_2_notanumber.png") is None


def test_module_imports_without_torch_or_diffusers():
    """Lazy load: importing the wrapper must not pull in torch or
    diffusers (neither is installed on this VM; the backend must
    boot without them)."""
    assert "torch" not in sys.modules
    assert "diffusers" not in sys.modules
    import utils.local_image  # noqa: F401 — already imported above

    assert "torch" not in sys.modules
    assert "diffusers" not in sys.modules


def test_availability_on_this_vm_is_false_with_reasons():
    avail = local_image.availability()
    assert avail["available"] is False
    assert avail["gpu_available"] is False
    assert avail["model_installed"] is False
    assert "no GPU" in avail["reason"]
    assert "not installed" in avail["reason"]


def test_require_model_refuses_naming_the_download_command():
    with pytest.raises(ModelNotInstalledError) as excinfo:
        local_image.require_model()
    msg = str(excinfo.value)
    assert "sdxl-base-1.0" in msg
    assert (
        "huggingface-cli download stabilityai/stable-diffusion-xl-base-1.0 "
        "sd_xl_base_1.0.safetensors" in msg
    )
    assert "7099 MB" in msg


def test_generate_image_refuses_without_a_model():
    """No injected pipeline + absent model file -> refusal naming
    the approved download (never a silent download)."""
    with pytest.raises(ModelNotInstalledError) as excinfo:
        local_image.generate_image("a person standing from a chair")
    assert "huggingface-cli download stabilityai/stable-diffusion-xl-base-1.0" in str(
        excinfo.value
    )


def test_generate_image_rejects_empty_prompt():
    with pytest.raises(ValueError, match="non-empty prompt"):
        local_image.generate_image("   ", pipeline=_FakePipeline())


def test_generate_image_with_fake_pipeline_writes_png(tmp_path, monkeypatch):
    """Injected pipeline: a real PNG lands at the expected path,
    the filename carries the seed, and the pipeline got the seam
    arguments (prompt, negative, 1024x1024, 20 steps)."""
    fake = _FakePipeline()
    # Route the output into the tmp dir (never the repo tree).
    monkeypatch.setattr(
        local_image,
        "output_path",
        lambda run_id, scene_idx, seed: (
            tmp_path / f"sdxl_{scene_idx}_{seed}.png"
        ),
    )
    out = local_image.generate_image(
        "person standing up from a chair",
        "watermark, text",
        scene_idx=2,
        run_id="run-test",
        pipeline=fake,
    )
    path = Path(out)
    assert path.name.startswith("sdxl_2_")
    assert path.suffix == ".png"
    assert path.is_file()
    with Image.open(path) as img:
        assert img.size == (1024, 1024)
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["prompt"] == "person standing up from a chair"
    assert call["negative_prompt"] == "watermark, text"
    assert (call["width"], call["height"]) == (1024, 1024)
    assert call["num_inference_steps"] == 20
    # The seed in the filename is the derived seed for this prompt.
    seed = local_image.parse_sdxl_seed(path)
    assert seed == local_image.derive_seed(
        "person standing up from a chair", 2
    )


def test_generate_image_uses_explicit_seed_and_default_negative(tmp_path, monkeypatch):
    monkeypatch.setattr(
        local_image,
        "output_path",
        lambda run_id, scene_idx, seed: (
            tmp_path / f"sdxl_{scene_idx}_{seed}.png"
        ),
    )
    fake = _FakePipeline()
    out = local_image.generate_image(
        "a bright living room",
        None,
        seed=424242,
        scene_idx=0,
        run_id="run-test",
        pipeline=fake,
    )
    assert Path(out).name == "sdxl_0_424242.png"
    assert fake.calls[0]["negative_prompt"] == local_image.DEFAULT_NEGATIVE_PROMPT


def test_generate_image_pipeline_error_propagates_unchanged():
    """A fake-pipeline failure is not swallowed or retried as OOM —
    it propagates so the router can fall back to the motion-plate."""
    failing = MagicMock(side_effect=RuntimeError("boom"))
    with pytest.raises(RuntimeError, match="boom"):
        local_image.generate_image("x", pipeline=failing)


# ── Router: tier order ───────────────────────────────────────────────────────


def test_asset_sources_enum_order():
    # Gate 8: final tier order — local-video sits after
    # local-image, before motion-plate.
    assert ASSET_SOURCES == (
        "stock",
        "local-image",
        "local-video",
        "motion-plate",
        "runway",
    )


def test_stock_hit_never_calls_generation(monkeypatch):
    """Stock hit -> stock; the SDXL tier is never attempted."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    with (
        patch(
            "utils.asset_router._search_pexels_video",
            new=AsyncMock(return_value=STOCK_URL),
        ),
        patch("utils.asset_router.local_image.generate_image", gen),
    ):
        result = _run(route_scene(_scene(), budget=0.0, run_id="r1"))
    assert result["asset_source"] == "stock"
    assert result["asset_ref"] == STOCK_URL
    assert result["asset_status"] == "matched"
    gen.assert_not_called()


def test_stock_miss_with_gpu_and_model_routes_local_image(monkeypatch):
    """Stock miss + GPU + installed -> local-image, matched, seed
    recorded in the result and in the filename."""
    fake_path = "/tmp/fake-gen/sdxl_1_777.png"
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
            return_value=fake_path,
        ) as gen,
    ):
        result = _run(
            route_scene(_scene(idx=1), budget=0.0, run_id="plan-1")
        )
    assert result["asset_source"] == "local-image"
    assert result["asset_status"] == "matched"
    assert result["asset_ref"] == fake_path
    assert result["seed"] == 777
    assert "seed 777" in result["reason"]
    gen.assert_called_once()
    _args, kwargs = gen.call_args
    assert kwargs["scene_idx"] == 1
    assert kwargs["run_id"] == "plan-1"


def test_gpu_absent_proposes_motion_plate_without_generation():
    """GPU absent (this VM, unmocked) -> motion-plate proposal, no
    generation call, reason says why local-image was skipped."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    with _no_stock()[0], _no_stock()[1], patch(
        "utils.asset_router.local_image.generate_image", gen
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert result["asset_ref"] is None
    assert "no GPU" in result["reason"]
    gen.assert_not_called()


def test_dry_run_makes_no_generation_call():
    """Dry-run routing spends $0 and makes no provider call — the
    SDXL tier is never attempted, even with a GPU + model."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    with patch(
        "utils.asset_router.local_image.generate_image", gen
    ), patch(
        "utils.asset_router.local_image.availability",
        return_value={
            "available": True,
            "reason": "",
            "gpu_available": True,
            "model_installed": True,
        },
    ):
        result = _run(route_scene(_scene(), budget=0.0, dry_run=True))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    gen.assert_not_called()


def test_model_absent_refusal_names_download_command():
    """GPU present but the model file absent -> the local-image tier
    REFUSES naming the approved download command, and the scene
    falls back to the motion-plate proposal with that refusal in
    its reason (never a silent download, never a silent fallback)."""
    gen = MagicMock(side_effect=AssertionError("generation must not run"))
    with (
        _no_stock()[0],
        _no_stock()[1],
        patch(
            "utils.asset_router.local_image.availability",
            return_value={
                "available": False,
                "reason": "SDXL model not installed",
                "gpu_available": True,
                "model_installed": False,
            },
        ),
        patch("utils.asset_router.local_image.generate_image", gen),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert (
        "huggingface-cli download stabilityai/stable-diffusion-xl-base-1.0 "
        "sd_xl_base_1.0.safetensors" in result["reason"]
    )
    assert "Local-image refused" in result["reason"]
    gen.assert_not_called()


def test_failed_generation_falls_back_to_motion_plate():
    """A generation that raises (e.g. CUDA OOM on the laptop) falls
    back to the motion-plate proposal with the failure recorded."""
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
            side_effect=RuntimeError("CUDA out of memory"),
        ),
    ):
        result = _run(route_scene(_scene(), budget=0.0))
    assert result["asset_source"] == "motion-plate"
    assert result["asset_status"] == "fallback-proposed"
    assert "Local-image generation failed" in result["reason"]
    assert "CUDA out of memory" in result["reason"]


# ── Cap counting: plates only, never generated visuals ──────────────────────


def test_cap_counts_plates_not_local_images():
    """2 plates + 2 local-image scenes -> NO cap warning (the cap
    counts motion-plate scenes only)."""
    scenes = [_scene(idx=i, start=float(i * 3), end=float(i * 3 + 3)) for i in range(4)]
    generated = ["/tmp/fake/sdxl_0_111.png", "/tmp/fake/sdxl_1_222.png"]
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
            side_effect=[generated[0], generated[1],
                         RuntimeError("OOM"), RuntimeError("OOM")],
        ),
    ):
        results, warnings = _run(route_plan(scenes, budget=0.0))
    assert [r["asset_source"] for r in results] == [
        "local-image", "local-image", "motion-plate", "motion-plate",
    ]
    assert warnings == []


def test_three_plates_still_warn():
    """3 motion-plate fallbacks -> the cap warning, naming the
    count and the plates-only rule."""
    scenes = [_scene(idx=i, start=float(i * 3), end=float(i * 3 + 3)) for i in range(3)]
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
            side_effect=RuntimeError("OOM"),
        ),
    ):
        _, warnings = _run(route_plan(scenes, budget=0.0))
    assert len(warnings) == 1
    assert "3 scenes" in warnings[0]
    assert "cap of 2" in warnings[0]
    assert "counts plates only" in warnings[0]
    assert "not applied silently" in warnings[0]


def test_plan_routing_warnings_counts_plates_only():
    """Stored rows: 2 plates + 2 local-image -> no warning;
    3 plates -> warning naming the plates-only rule."""
    plate = {"asset_source": "motion-plate", "asset_status": "fallback-proposed"}
    local = {"asset_source": "local-image", "asset_status": "matched"}
    assert plan_routing_warnings([plate, plate, local, local]) == []
    warnings = plan_routing_warnings([plate, plate, plate, local, local])
    assert len(warnings) == 1
    assert "3 scenes" in warnings[0]
    assert "counts plates only" in warnings[0]


def test_counts_against_non_stock_cap_helper():
    assert counts_against_non_stock_cap("cta_card") is True
    assert counts_against_non_stock_cap("dashboard_mockup") is True
    assert counts_against_non_stock_cap("info_card") is True
    assert counts_against_non_stock_cap("stock_video") is False
    assert counts_against_non_stock_cap("generated_visual") is False
    assert counts_against_non_stock_cap("local-image") is False


def _sp(idx, part, text, asset_source=""):
    return ScenePlan(
        idx=idx, start=float(idx * 3), end=float(idx * 3 + 3), part=part,
        source_text=text, subtitle=text, visual_description=text,
        keywords=[], energy="curiosity", asset_source=asset_source,
    )


def test_strategy_exempts_generated_visuals_from_the_cap():
    """2 local-image scenes + an info-card + a CTA card: the local
    scenes are GENERATED_VISUAL_EXEMPT and the CTA card still fits
    the 2-plate cap (if the local scenes wrongly counted, the CTA
    would be capped)."""
    scenes = [
        _sp(0, "body", "person standing from a chair", "local-image"),
        _sp(1, "body", "person standing from a chair", "local-image"),
        _sp(2, "body", "why this matters for your balance"),
        _sp(3, "cta", "try it now and tell us your count"),
    ]
    strategy = _apply_scene_asset_strategy(scenes)
    assert strategy[0]["asset_type"] == "generated_visual"
    assert strategy[0]["reason"] == "GENERATED_VISUAL_EXEMPT"
    assert strategy[1]["asset_type"] == "generated_visual"
    assert strategy[2]["asset_type"] == "info_card"
    assert strategy[3]["asset_type"] == "cta_card"


def test_strategy_cap_still_bites_at_two_plates():
    """Control: without any local scenes, the 3rd plate attempt is
    capped (NON_STOCK_CAP_REACHED) — the cap itself is unchanged,
    only its counting changed."""
    scenes = [
        _sp(0, "body", "why this matters for your balance"),
        _sp(1, "body", "dashboard metrics for the week"),
        _sp(2, "cta", "try it now and tell us your count"),
    ]
    strategy = _apply_scene_asset_strategy(scenes)
    assert strategy[0]["asset_type"] == "info_card"
    assert strategy[1]["asset_type"] == "dashboard_mockup"
    assert strategy[2]["asset_type"] == "stock_video"
    assert strategy[2]["reason"] == "NON_STOCK_CAP_REACHED"


# ── Seed in job_events ───────────────────────────────────────────────────────


@pytest.fixture
def scratch_db(tmp_path):
    """Minimal scratch SQLite DB (create_all) with an owner user."""
    db_path = tmp_path / "gate5_local_image.db"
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
    """record_local_image_event writes a row naming the scene, the
    file, and the seed — the audit trail for exact regeneration."""
    session_factory, _owner_id = scratch_db

    async def _run():
        async with session_factory() as session:
            await record_local_image_event(
                session,
                job_id="plan-xyz",
                scene_idx=2,
                image_path="/x/generated_videos/plan-xyz/sdxl_2_424242.png",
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
    assert row.status == "local-image"
    assert "scene 2" in row.detail
    assert "sdxl_2_424242.png" in row.detail
    assert "424242" in row.detail


# ── Render worker: local-image plate → real 1080x1920 MP4 ───────────────────


def _make_audio(path: Path, duration: float = 6.0) -> Path:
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


def _make_clip(path: Path, duration: float = 6.0) -> Path:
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


def _make_sdxl_plate(path: Path) -> Path:
    """A 1024x1024 PNG shaped like a route-time SDXL plate."""
    Image.new("RGB", (1024, 1024), (30, 120, 200)).save(str(path), format="PNG")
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


def _seed_job(session_factory, owner_id, plan_id, scenes, planned_duration_s=6.0):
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


def test_worker_renders_local_image_scene(scratch_db, tmp_path):
    """Stock scene + matched local-image scene (real 1024x1024 PNG
    fixture) -> the worker upscales via ffmpeg lanczos, builds the
    clip on the existing plate path, and assembles a real
    1080x1920 MP4; the seed lands in job_events."""
    session_factory, owner_id = scratch_db
    clip = _make_clip(tmp_path / "fixture-clip.mp4", duration=6.0)
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plate = _make_sdxl_plate(tmp_path / "sdxl_1_424242.png")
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
            "idx": 1, "start_s": 3.0, "end_s": 6.0, "part": "body",
            "narration_text": "Stand up and sit down five times.",
            "on_screen_text": "5 TIMES",
            "visual_description": "person standing up from a chair",
            "keywords": ["chair", "stand"],
            "energy": "curiosity", "visual_score": 8,
            "asset_source": "local-image", "asset_ref": str(plate),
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
        assert abs(float(probe["format"]["duration"]) - 6.0) <= 0.5
        plan = _rows(session_factory, ShotPlan, id=plan_id)[0]
        assert plan.status == "done"
        events = _rows(session_factory, JobEvents)
        assert any(
            e.stage == "asset-router"
            and e.status == "local-image"
            and "424242" in (e.detail or "")
            and "sdxl_1_424242.png" in (e.detail or "")
            for e in events
        ), [f"{e.stage}/{e.status}: {e.detail}" for e in events]
        assert render_guard._active_renders == 0
    finally:
        if video_path:
            # Remove the run's outputs (gitignored either way).
            run_dir = Path(video_path).parent
            if (
                run_dir.parent.name == "generated_videos"
                and run_dir.name != "generated_videos"
            ):
                import shutil

                shutil.rmtree(run_dir, ignore_errors=True)


def test_worker_fails_visibly_when_local_image_missing(scratch_db, tmp_path):
    """A local-image scene whose PNG is gone is a visible failure
    naming the scene — never a silent re-search or substitution.

    Phase 4, Gate 5: the failure now comes from the QA T7 fail-fast
    at render start (before the slot / TTS), not from the asset-prep
    stage after TTS — the message changed, the guarantee did not,
    and no TTS is burned.
    """
    session_factory, owner_id = scratch_db
    audio = _make_audio(tmp_path / "fixture-audio.mp3", duration=6.0)
    plan_id = f"plan-{uuid.uuid4().hex[:8]}"
    _seed_job(session_factory, owner_id, plan_id, scenes=[
        {
            "idx": 0, "start_s": 0.0, "end_s": 6.0, "part": "body",
            "narration_text": "Stand up and sit down five times.",
            "on_screen_text": "5 TIMES",
            "visual_description": "person standing up from a chair",
            "keywords": ["chair", "stand"],
            "energy": "curiosity", "visual_score": 8,
            "asset_source": "local-image",
            "asset_ref": "/nonexistent/sdxl_0_999.png",
            "asset_status": "matched",
        },
    ])
    tts = MagicMock(
        return_value=SimpleNamespace(
            audio_file=str(audio), provider="fixture", audio_url=""
        )
    )
    with patch.object(shot_plan_render, "generate_voice", tts):
        result = asyncio.run(
            shot_plan_render.run_shot_plan_render(
                plan_id, owner_id, session_factory=session_factory
            )
        )
    assert result["status"] == "failed", result
    assert "QA T7" in result["error"]
    assert "scene 0 (local-image) asset file missing" in result["error"]
    assert "/nonexistent/sdxl_0_999.png" in result["error"]
    tts.assert_not_called()
    plan = _rows(session_factory, ShotPlan, id=plan_id)[0]
    assert plan.status == "failed"
    assert "QA T7" in (plan.error_message or "")
    assert "scene 0 (local-image) asset file missing" in (plan.error_message or "")
