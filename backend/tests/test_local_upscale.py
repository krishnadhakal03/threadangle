"""Gate 6 (Phase 3) — Real-ESRGAN local-upscale tier tests.

Covers ``backend/utils/local_upscale.py`` + the Gate 6 wiring in
``backend/utils/shot_plan_render.py`` (the upscale step after SDXL
plate generation) + the registry ``adopted`` flag:

  * tiling: boxes cover the plate exactly; tiled upscale matches a
    direct full-image upscale within tolerance (no visible seams);
  * VRAM bound: tile size drops on simulated OOM, then the lanczos
    fallback is logged (and still produces a valid plate);
  * adoption flag: default OFF -> render path uses lanczos and never
    calls the upscaler; flag ON + model absent -> refusal naming
    the approved download command; flag ON + mocked model present
    -> upscaler called;
  * the bar result recorded as a fixture: decision PENDING, 3
    plates, plate 1 is the Gate 5 benchmark plate.

The neural network is MOCKED throughout (realesrgan/torch are not
installed on this VM) — a fake enhancer that does a deterministic
4x LANCZOS resize of each tile, so the tiling math is genuinely
exercised while only the inference itself is faked. No test claims
a real Real-ESRGAN upscale here. The bar decision is laptop-only.
"""
from __future__ import annotations

import math
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image, ImageChops

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from utils import local_upscale, shot_plan_render  # noqa: E402
from utils.model_registry import (  # noqa: E402
    ModelNotInstalledError,
    get_registry,
    reset_registry_for_tests,
)
from utils.video_pipeline import ScenePlan  # noqa: E402

M4_COMMAND = (
    "huggingface-cli download amd/realesrgan-x4plus "
    "RealESRGAN_x4plus.pth"
)

# The Gate 5 benchmark plate — plate 1 of the bar (same prompt +
# seed, so Gate 9 can regenerate it exactly).
GATE5_PROMPT = (
    "a fit older adult standing up from a chair in a bright living "
    "room, natural light, photorealistic, full body"
)
GATE5_SEED = 20261202


@pytest.fixture(autouse=True)
def _reset_registry():
    reset_registry_for_tests()
    yield
    reset_registry_for_tests()


def _make_gradient_plate(path: Path, size: int = 1024) -> Path:
    """A smooth 1024x1024 plate: diagonal gradient + sine ripples.

    Smooth content is the honest seam test — a flat-colour plate
    would hide a tile boundary, a gradient shows one.
    """
    small = Image.new("RGB", (256, 256))
    px = []
    for y in range(256):
        for x in range(256):
            px.append((
                int(255 * x / 255),
                int(255 * y / 255),
                int(128 + 127 * math.sin((x + y) / 24.0)),
            ))
    small.putdata(px)
    small.resize((size, size), Image.LANCZOS).save(str(path), format="PNG")
    return path


def _max_diff(a: Image.Image, b: Image.Image) -> int:
    """Largest per-channel absolute pixel difference (0-255)."""
    return max(mx for _mn, mx in ImageChops.difference(a, b).getextrema())


class _FakeUpscaler:
    """Stand-in for the Real-ESRGAN enhancer: a deterministic 4x
    LANCZOS resize of the tile it is given.

    ``oom_above``: raise a CUDA-OOM-shaped error for any tile whose
    longest side exceeds it (simulates VRAM pressure); ``always_oom``
    raises on every call. Every call — failed or not — is recorded,
    so the OOM ladder's tile sizes are observable.
    """

    def __init__(self, oom_above: int | None = None, always_oom: bool = False):
        self.oom_above = oom_above
        self.always_oom = always_oom
        self.calls: list[tuple[int, int]] = []

    def __call__(self, tile: Image.Image) -> Image.Image:
        self.calls.append(tile.size)
        if self.always_oom or (
            self.oom_above is not None and max(tile.size) > self.oom_above
        ):
            raise RuntimeError(
                "CUDA out of memory. Tried to allocate 2.00 GiB "
                "(GPU 0; 8.00 GiB total capacity)"
            )
        return tile.resize(
            (tile.width * 4, tile.height * 4), Image.LANCZOS
        )


def _temp_manifest(tmp_path: Path, *, adopted: bool, present: bool) -> Path:
    """A manifest with only the realesrgan record (adopted as
    asked; the weights file present or absent)."""
    weights = tmp_path / "RealESRGAN_x4plus.pth"
    if present:
        weights.write_bytes(b"fake-weights")
    manifest = tmp_path / "models.local.yaml"
    manifest.write_text(
        "models:\n"
        "  - id: realesrgan-x4plus\n"
        "    version: xinntao/Real-ESRGAN v0.1.0\n"
        "    purpose: Tiled upscale of SDXL plates\n"
        "    license: BSD-3-Clause\n"
        "    size_mb: 67\n"
        "    vram_mb: 4096\n"
        "    ram_mb: 0\n"
        "    typical_time_s: 20\n"
        "    quality_notes: test\n"
        f"    local_path: '{weights}'\n"
        "    install_check: file\n"
        "    import_name: ''\n"
        "    download_command: 'huggingface-cli download "
        "amd/realesrgan-x4plus RealESRGAN_x4plus.pth --local-dir "
        r"C:\AI\models\realesrgan'"
        "\n"
        "    gate: Gate 6\n"
        f"    adopted: {'true' if adopted else 'false'}\n",
        encoding="utf-8",
    )
    return manifest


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
    import json

    return json.loads(out.stdout)


# ---------------------------------------------------------------------------
# Module shape
# ---------------------------------------------------------------------------


def test_module_imports_without_torch_or_realesrgan():
    """Lazy load: importing the module leaves torch / realesrgan /
    basicsr out of sys.modules — the backend boots with no GPU."""
    assert "torch" not in sys.modules
    assert "realesrgan" not in sys.modules
    assert "basicsr" not in sys.modules


def test_tile_boxes_cover_1024_without_gaps():
    """1024x1024 at tile 512 -> exactly 4 boxes, edges shared, no
    box past the image edge."""
    boxes = local_upscale.tile_boxes(1024, 1024)
    assert boxes == [
        (0, 0, 512, 512),
        (512, 0, 1024, 512),
        (0, 512, 512, 1024),
        (512, 512, 1024, 1024),
    ]


def test_tile_boxes_clamp_non_divisible_sizes():
    """A 1000x700 plate: the last tile ends exactly at the edge
    (never past it, never short of it)."""
    boxes = local_upscale.tile_boxes(1000, 700)
    assert max(x1 for _x0, _y0, x1, _y1 in boxes) == 1000
    assert max(y1 for _x0, _y0, _x1, y1 in boxes) == 700
    assert all(0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 700
               for x0, y0, x1, y1 in boxes)


# ---------------------------------------------------------------------------
# Tiled upscale correctness (mocked model, real fixture image)
# ---------------------------------------------------------------------------


def test_tiled_upscale_matches_direct_upscale_no_seams(tmp_path):
    """Tiled 4x upscale of a real gradient fixture matches the
    direct full-image 4x resize within tolerance — including the
    strips straddling the tile boundaries, where a seam would show."""
    plate = _make_gradient_plate(tmp_path / "plate.png")
    with Image.open(plate) as im:
        src = im.convert("RGB")
    fake = _FakeUpscaler()
    tiled = local_upscale._upscale_tiled(src, fake, tile=512, overlap=32)
    direct = src.resize((4096, 4096), Image.LANCZOS)
    assert tiled.size == (4096, 4096)
    assert _max_diff(tiled, direct) <= 2
    # Tile boundaries in 4x space are at x=2048 and y=2048: a 5 px
    # strip straddling each must match the direct resize too.
    for box in ((2046, 0, 2051, 4096), (0, 2046, 4096, 2051)):
        assert _max_diff(tiled.crop(box), direct.crop(box)) <= 2
    assert len(fake.calls) == 4  # one call per tile, no re-runs


def test_upscale_with_realesrgan_writes_1080x1920(tmp_path):
    """Mocked model end-to-end: output is exactly 1080x1920."""
    plate = _make_gradient_plate(tmp_path / "plate.png")
    dst = tmp_path / "upscaled.png"
    out, method = local_upscale.upscale_with_realesrgan(
        plate, dst, model=_FakeUpscaler()
    )
    assert method == "realesrgan"
    assert out == dst and dst.is_file()
    with Image.open(dst) as img:
        assert img.size == (1080, 1920)


# ---------------------------------------------------------------------------
# VRAM bound: OOM ladder + lanczos fallback
# ---------------------------------------------------------------------------


def test_tile_size_drops_on_oom_then_succeeds(tmp_path):
    """A fake that OOMs on tiles wider than 300 px: the 512 attempt
    fails, 256 fails, 128 succeeds — the ladder drops the tile size
    instead of failing the render."""
    plate = _make_gradient_plate(tmp_path / "plate.png")
    fake = _FakeUpscaler(oom_above=300)
    out, method = local_upscale.upscale_with_realesrgan(
        plate, tmp_path / "upscaled.png", model=fake
    )
    assert method == "realesrgan"
    assert out.is_file()
    with Image.open(out) as img:
        assert img.size == (1080, 1920)
    dims = [max(size) for size in fake.calls]
    assert max(dims) > 512  # started at tile 512 (+ overlap)
    assert min(dims) <= 192  # dropped to tile 128 (+ overlap)
    assert len(fake.calls) > 4  # retries happened, not one clean pass


def test_oom_at_min_tile_falls_back_to_lanczos_and_logs(tmp_path, caplog):
    """A fake that always OOMs: every tile size is tried, then the
    lanczos fallback saves the render and the reason is logged."""
    import logging

    plate = _make_gradient_plate(tmp_path / "plate.png")
    fake = _FakeUpscaler(always_oom=True)
    with caplog.at_level(logging.WARNING, logger="utils.local_upscale"):
        out, method = local_upscale.upscale_with_realesrgan(
            plate, tmp_path / "upscaled.png", model=fake
        )
    assert method == "lanczos-oom-fallback"
    assert out.is_file()
    with Image.open(out) as img:
        assert img.size == (1080, 1920)
    assert "falling back to ffmpeg lanczos" in caplog.text
    assert "minimum tile" in caplog.text


def test_non_oom_pipeline_error_propagates(tmp_path):
    """A non-OOM failure from the model is NOT retried or hidden —
    it propagates unchanged (the OOM ladder is for OOM only)."""
    plate = _make_gradient_plate(tmp_path / "plate.png")

    def _boom(_tile):
        raise RuntimeError("model weights are corrupt")

    with pytest.raises(RuntimeError, match="weights are corrupt"):
        local_upscale.upscale_with_realesrgan(
            plate, tmp_path / "upscaled.png", model=_boom
        )


# ---------------------------------------------------------------------------
# Adoption flag: the live-path decision
# ---------------------------------------------------------------------------


def test_flag_default_off_uses_lanczos_and_never_calls_upscaler(
    tmp_path, monkeypatch
):
    """Default (env unset): lanczos, and the upscaler is never
    called — the dormant tier cannot run by accident."""
    monkeypatch.delenv("REALESRGAN_ENABLED", raising=False)
    plate = _make_gradient_plate(tmp_path / "plate.png")
    fake = _FakeUpscaler()
    out, method = local_upscale.upscale_plate(
        plate, tmp_path / "upscaled.png", model=fake
    )
    assert method == "lanczos"
    assert fake.calls == []
    with Image.open(out) as img:
        assert img.size == (1080, 1920)


def test_flag_on_but_not_adopted_uses_lanczos(tmp_path, monkeypatch):
    """Flag ON alone does not switch the live path: the registry
    record is still adopted:false (bar PENDING), so lanczos runs
    and the upscaler is never called."""
    monkeypatch.setenv("REALESRGAN_ENABLED", "1")
    assert local_upscale.is_adopted() is False  # shipped manifest
    plate = _make_gradient_plate(tmp_path / "plate.png")
    fake = _FakeUpscaler()
    out, method = local_upscale.upscale_plate(
        plate, tmp_path / "upscaled.png", model=fake
    )
    assert method == "lanczos"
    assert fake.calls == []


def test_flag_on_adopted_model_absent_refuses_naming_download(
    tmp_path, monkeypatch
):
    """Flag ON + adopted + model file absent: loud refusal naming
    the approved M4 download command (67 MB) — never a silent
    lanczos substitution, never a download."""
    monkeypatch.setenv("REALESRGAN_ENABLED", "1")
    get_registry(_temp_manifest(tmp_path, adopted=True, present=False))
    plate = _make_gradient_plate(tmp_path / "plate.png")
    assert local_upscale.is_adopted() is True
    with pytest.raises(ModelNotInstalledError) as excinfo:
        local_upscale.upscale_plate(plate, tmp_path / "upscaled.png")
    message = str(excinfo.value)
    assert "realesrgan-x4plus" in message
    assert M4_COMMAND in message
    assert "67 MB" in message


def test_flag_on_adopted_mocked_model_calls_upscaler(tmp_path, monkeypatch):
    """Flag ON + adopted + model present (mocked): the upscaler is
    called and the method is realesrgan."""
    monkeypatch.setenv("REALESRGAN_ENABLED", "1")
    get_registry(_temp_manifest(tmp_path, adopted=True, present=True))
    plate = _make_gradient_plate(tmp_path / "plate.png")
    fake = _FakeUpscaler()
    out, method = local_upscale.upscale_plate(
        plate, tmp_path / "upscaled.png", model=fake
    )
    assert method == "realesrgan"
    assert len(fake.calls) == 4
    with Image.open(out) as img:
        assert img.size == (1080, 1920)


def test_require_model_refuses_naming_download_command():
    """On this VM the M4 file is absent: require_model refuses with
    the approved download command named."""
    with pytest.raises(ModelNotInstalledError) as excinfo:
        local_upscale.require_model()
    message = str(excinfo.value)
    assert "realesrgan-x4plus" in message
    assert M4_COMMAND in message


def test_upscale_plate_rejects_missing_source(tmp_path, monkeypatch):
    """A missing source plate is an error, never a blank output."""
    monkeypatch.delenv("REALESRGAN_ENABLED", raising=False)
    with pytest.raises((FileNotFoundError, RuntimeError)):
        local_upscale.upscale_plate(
            tmp_path / "nope.png", tmp_path / "out.png"
        )


# ---------------------------------------------------------------------------
# The bar fixture: decision PENDING until the laptop run
# ---------------------------------------------------------------------------


def test_bar_fixture_is_pending():
    """The bar result is recorded as a fixture with the decision
    PENDING — the laptop run fills it in; nothing here claims a win."""
    bar = local_upscale.bar_result()
    assert bar["decision"] == "PENDING"
    assert bar["phone"] is None
    assert bar["date"] is None
    assert ">= 2 of 3" in bar["bar"]
    assert "phone-frame overlay" in bar["bar"]
    plates = bar["plates"]
    assert [p["id"] for p in plates] == ["plate-1", "plate-2", "plate-3"]
    assert all(p["winner"] is None for p in plates)
    # Plate 1 IS the Gate 5 benchmark plate (same prompt + seed).
    assert plates[0]["prompt"] == GATE5_PROMPT
    assert plates[0]["seed"] == GATE5_SEED
    assert plates[1]["seed"] == 20261203
    assert plates[2]["seed"] == 20261204
    # Reading the fixture never mutates the module constant.
    bar["decision"] = "ADOPTED"
    assert local_upscale.GATE6_BAR["decision"] == "PENDING"


# ---------------------------------------------------------------------------
# Render worker: the upscale step after SDXL plate generation
# ---------------------------------------------------------------------------


def _scene_plan(idx: int = 1) -> ScenePlan:
    return ScenePlan(
        idx=idx, start=0.0, end=3.0, part="body",
        source_text="Stand up and sit down five times.",
        subtitle="5 TIMES",
        visual_description="person standing up from a chair",
        keywords=["chair", "stand"], energy="curiosity",
    )


def test_worker_builds_clip_with_lanczos_by_default(tmp_path, monkeypatch):
    """The worker's local-image clip path calls upscale_plate once
    and, by default, the method is lanczos — a real 1080x1920 MP4
    is produced from a real fixture plate."""
    monkeypatch.delenv("REALESRGAN_ENABLED", raising=False)
    plate = _make_gradient_plate(tmp_path / "sdxl_1_424242.png")
    run_id = f"gate6-{uuid.uuid4().hex[:8]}"
    clip = None
    calls: list = []
    real_upscale = local_upscale.upscale_plate

    def _spy(src, dst, **kw):
        result = real_upscale(src, dst, **kw)
        calls.append(result)
        return result

    try:
        with patch.object(shot_plan_render, "upscale_plate", _spy):
            clip = shot_plan_render._build_local_image_clip(
                _scene_plan(), plate, run_id
            )
        assert len(calls) == 1
        assert calls[0][1] == "lanczos"
        assert Path(clip).is_file()
        probe = _ffprobe(Path(clip))
        video = [s for s in probe["streams"]
                 if s["codec_type"] == "video"][0]
        assert (video["width"], video["height"]) == (1080, 1920)
    finally:
        shutil.rmtree(
            Path(__file__).resolve().parents[1] / "generated_videos" / run_id,
            ignore_errors=True,
        )


def test_worker_flag_on_alone_still_uses_lanczos(tmp_path, monkeypatch):
    """Flag ON with the record still unadopted: the worker still
    builds the clip with lanczos — the env flag alone cannot switch
    the live path."""
    monkeypatch.setenv("REALESRGAN_ENABLED", "1")
    assert local_upscale.is_adopted() is False
    plate = _make_gradient_plate(tmp_path / "sdxl_1_424242.png")
    run_id = f"gate6-{uuid.uuid4().hex[:8]}"
    calls: list = []
    real_upscale = local_upscale.upscale_plate

    def _spy(src, dst, **kw):
        result = real_upscale(src, dst, **kw)
        calls.append(result)
        return result

    try:
        with patch.object(shot_plan_render, "upscale_plate", _spy):
            clip = shot_plan_render._build_local_image_clip(
                _scene_plan(), plate, run_id
            )
        assert len(calls) == 1
        assert calls[0][1] == "lanczos"
        assert Path(clip).is_file()
    finally:
        shutil.rmtree(
            Path(__file__).resolve().parents[1] / "generated_videos" / run_id,
            ignore_errors=True,
        )
