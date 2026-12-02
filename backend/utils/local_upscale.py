"""Real-ESRGAN local-upscale tier (Phase 3, Gate 6) — CONDITIONAL, DORMANT.

Tiled Real-ESRGAN x4plus inference: a 1024x1024 SDXL plate is
upscaled 4x tile-by-tile (tile 512, overlap 32 — seam-safe), then
resized to the 1080x1920 render canvas. The geometric treatment
matches the ffmpeg lanczos baseline exactly (square plate stretched
to portrait), so the Gate 6 bar compares ONLY detail quality.

DORMANT BY DESIGN — read this before flipping anything on.
The Gate 6 bar (side-by-side phone test on 3 plates, Real-ESRGAN
vs ffmpeg lanczos, Real-ESRGAN must win >= 2 of 3) can ONLY run on
the laptop: SDXL cannot generate plates on this VM and there is no
GPU here. So this module exists, is structure-verified with a
mocked model, and is NOT adopted: the live render path still uses
ffmpeg lanczos unless BOTH gates below are true:

* ``REALESRGAN_ENABLED=1`` (env; default ``0``), AND
* the model registry record for ``realesrgan-x4plus`` has
  ``adopted: true`` (``backend/models.local.yaml``; ``false`` until
  the bar passes on the laptop).

Either one alone keeps lanczos. The bar result is recorded as the
``GATE6_BAR`` fixture below (decision ``PENDING``); the laptop run
fills it in. If the bar fails, the gate is SKIPPED, this tier stays
dormant, and the delivery report records the bar result. No silent
adoption, no silent drop.

Lazy load, always: neither ``torch`` nor ``realesrgan`` /
``basicsr`` is imported at module top level — the backend boots
with no GPU, no torch, and no model installed (the R7 guard
asserts the top level stays clean). A missing model is a loud
refusal naming the approved download command (plan §5 M4:
``RealESRGAN_x4plus.pth``, 67 MB); nothing is ever downloaded
here.

VRAM shape (RTX 5070 Laptop, 8 GB): fp16 inference, one tile at a
time, so VRAM is bounded by the tile, not the plate. On a CUDA OOM
the tile size halves (512 -> 256 -> 128) and the run retries; at
the minimum tile it falls back to ffmpeg lanczos with the reason
logged — never a failed render, never a silent fallback.
"""
from __future__ import annotations

import copy
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Registry id (plan §5 M4).
MODEL_ID = "realesrgan-x4plus"
#: Real-ESRGAN x4plus upscale factor.
UPSCALE_FACTOR = 4
#: Render canvas (the worker's plate size).
TARGET_SIZE: tuple[int, int] = (1080, 1920)
#: Tiling: 512 px tiles with a 32 px overlap — the overlap is
#: cropped away after inference, so tile edges never show as seams.
DEFAULT_TILE = 512
DEFAULT_OVERLAP = 32
#: Smallest tile the OOM ladder will try before giving up to lanczos.
MIN_TILE = 128

#: Env values that count as "on" for REALESRGAN_ENABLED.
_ON_VALUES = {"1", "true", "yes", "on"}

#: The approved download command (plan §5 M4) — also recorded in
#: the registry; repeated here so the refusal message names it
#: even when the registry cannot be read.
DOWNLOAD_COMMAND = (
    "huggingface-cli download amd/realesrgan-x4plus "
    "RealESRGAN_x4plus.pth --local-dir C:\\AI\\models\\realesrgan"
)

# ---------------------------------------------------------------------------
# The bar (agreed BEFORE the work, not after) + its result fixture
# ---------------------------------------------------------------------------
#
# Verbatim from the plan (§4 Gate 6): "Side-by-side phone test on 3
# plates (SDXL 1024x1024 -> 1080x1920): Real-ESRGAN vs ffmpeg
# lanczos, same source, same phone, phone-frame overlay on.
# Real-ESRGAN wins on >= 2 of 3 (visible detail, no shimmer, no
# artifacts). If it does not win, the gate is SKIPPED, the tier is
# not wired in, and the delivery report records the bar result."
#
# Plate 1 is the Gate 5 benchmark plate (same prompt + seed, so
# Gate 9 can regenerate it exactly). Plates 2 and 3 are defined
# here so the laptop run needs no new decisions: plate 2 is a
# detail-dense close-up (hands + skin texture, where an upscaler
# earns its keep or invents artifacts), plate 3 is a full-body
# walking shot (where shimmer on moving edges would show).

GATE6_BAR: dict[str, Any] = {
    "decision": "PENDING",
    "bar": (
        "Side-by-side phone test on 3 plates (SDXL 1024x1024 -> "
        "1080x1920): Real-ESRGAN vs ffmpeg lanczos, same source, "
        "same phone, phone-frame overlay on. Real-ESRGAN wins on "
        ">= 2 of 3 (visible detail, no shimmer, no artifacts)."
    ),
    "plates": [
        {
            "id": "plate-1",
            "prompt": (
                "a fit older adult standing up from a chair in a "
                "bright living room, natural light, photorealistic, "
                "full body"
            ),
            "seed": 20261202,
            "scene_idx": 0,
            "run_id": "bench-sdxl",
            "winner": None,
            "notes": "",
        },
        {
            "id": "plate-2",
            "prompt": (
                "close-up of weathered hands gripping a wooden "
                "chair arm, warm afternoon light, photorealistic, "
                "detailed skin texture"
            ),
            "seed": 20261203,
            "scene_idx": 1,
            "run_id": "bench-esrgan-2",
            "winner": None,
            "notes": "",
        },
        {
            "id": "plate-3",
            "prompt": (
                "an older adult walking down a bright hallway "
                "toward the camera, photorealistic, full body, "
                "natural light"
            ),
            "seed": 20261204,
            "scene_idx": 2,
            "run_id": "bench-esrgan-3",
            "winner": None,
            "notes": "",
        },
    ],
    "phone": None,
    "date": None,
    "decided_by": None,
}


def bar_result() -> dict[str, Any]:
    """A copy of the Gate 6 bar fixture (decision ``PENDING`` until
    the laptop run fills it in — the module constant is never
    mutated by a read)."""
    return copy.deepcopy(GATE6_BAR)


# ---------------------------------------------------------------------------
# Adoption flag — env AND registry, both must say yes
# ---------------------------------------------------------------------------


def realesrgan_enabled() -> bool:
    """``REALESRGAN_ENABLED`` env flag. Default ``0`` (off)."""
    return str(os.getenv("REALESRGAN_ENABLED", "0")).strip().lower() in _ON_VALUES


def is_adopted(registry=None) -> bool:
    """Whether the registry record says this tier is adopted.

    ``False`` until the Gate 6 bar passes on the laptop and the
    record is flipped to ``adopted: true`` in
    ``backend/models.local.yaml``. A registry failure is "not
    adopted", never a crash.
    """
    try:
        from utils.model_registry import get_registry

        record = (registry or get_registry()).get_model(MODEL_ID)
        return bool(record is not None and record.adopted)
    except Exception:  # noqa: BLE001 — registry failure = not adopted
        return False


def upscale_enabled(registry=None) -> bool:
    """The live-path decision: env flag AND registry adoption.

    Both must be true. The env flag alone cannot switch the live
    path (the bar has not passed yet); adoption alone cannot
    either (the flag is the operator's switch).
    """
    return bool(realesrgan_enabled() and is_adopted(registry))


def require_model():
    """Return the Real-ESRGAN registry record, or refuse loudly.

    The refusal names the approved download command (plan §5 M4)
    — never a silent download, never a silent fallback.
    """
    from utils.model_registry import get_registry

    return get_registry().require_model(MODEL_ID)


# ---------------------------------------------------------------------------
# Lanczos baseline (the live path — moved here from
# shot_plan_render.py so the upscale decision lives in one place)
# ---------------------------------------------------------------------------


def upscale_plate_lanczos(src: Path, dst: Path) -> Path:
    """Upscale any plate image to 1080x1920 with ffmpeg lanczos.

    Raises ``RuntimeError`` on failure: a broken upscale is a
    visible render failure, never a silent fallback to the
    un-upscaled plate.
    """
    from PIL import Image

    dst.parent.mkdir(parents=True, exist_ok=True)
    # The exact Gate 5 command, so the baseline is byte-identical
    # to what Gate 5 measured.
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-vf",
        "scale=1080:1920:flags=lanczos",
        str(dst),
    ]
    result = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
    )
    if result.returncode != 0 or not dst.is_file():
        raise RuntimeError(
            "ffmpeg lanczos upscale failed for "
            f"{src}: {(result.stderr or '').strip()[-300:]}"
        )
    # Touch Pillow only to validate the output is a readable image
    # at the target size (the render worker trusts this file).
    with Image.open(dst) as img:
        if img.size != TARGET_SIZE:
            raise RuntimeError(
                f"lanczos upscale produced {img.size}, expected "
                f"{TARGET_SIZE} for {src}"
            )
    return dst


# ---------------------------------------------------------------------------
# Tiling (pure — no model, no GPU, unit-testable)
# ---------------------------------------------------------------------------


def _axis_starts(length: int, tile: int) -> list[int]:
    """Tile start positions along one axis: full coverage, the last
    tile clamped to end exactly at ``length`` (never past it)."""
    length = int(length)
    tile = int(tile)
    if length <= tile:
        return [0]
    starts = list(range(0, length, tile))
    if starts[-1] + tile > length:
        starts[-1] = length - tile
    return sorted(set(starts))


def tile_boxes(
    width: int, height: int, tile: int = DEFAULT_TILE,
    overlap: int = DEFAULT_OVERLAP,
) -> list[tuple[int, int, int, int]]:
    """Core tile boxes (x0, y0, x1, y1) covering the image.

    Each tile is at most ``tile`` px on a side; edge tiles are
    clamped, never short of the image edge. The overlap is NOT in
    these boxes — it is added at inference time (see
    ``_upscale_tiled``), so the boxes tile the image exactly with
    no gaps and no double-coverage.
    """
    return [
        (x0, y0, min(x0 + tile, int(width)), min(y0 + tile, int(height)))
        for y0 in _axis_starts(height, tile)
        for x0 in _axis_starts(width, tile)
    ]


def _upscale_tiled(image, enhance: Callable, tile: int, overlap: int):
    """Run ``enhance`` (PIL tile -> 4x PIL tile) over the image.

    Each core tile is extracted with an ``overlap`` margin on every
    side (clamped at the image edge), enhanced, and only its core
    region is pasted into the 4x canvas — the overlap margin is
    cropped away, so the model's edge behaviour never lands on a
    tile boundary and no seam can appear.
    """
    from PIL import Image

    width, height = image.size
    canvas = Image.new("RGB", (width * UPSCALE_FACTOR, height * UPSCALE_FACTOR))
    for (x0, y0, x1, y1) in tile_boxes(width, height, tile, overlap):
        ex0, ey0 = max(0, x0 - overlap), max(0, y0 - overlap)
        ex1, ey1 = min(width, x1 + overlap), min(height, y1 + overlap)
        region = image.crop((ex0, ey0, ex1, ey1))
        enhanced = enhance(region)
        if enhanced.size != (
            (ex1 - ex0) * UPSCALE_FACTOR,
            (ey1 - ey0) * UPSCALE_FACTOR,
        ):
            raise RuntimeError(
                f"upscaler returned {enhanced.size} for a "
                f"{region.size} tile (expected "
                f"{(ex1 - ex0) * UPSCALE_FACTOR}x"
                f"{(ey1 - ey0) * UPSCALE_FACTOR})"
            )
        # Core offset inside the enhanced region, in 4x pixels.
        cx0, cy0 = (x0 - ex0) * UPSCALE_FACTOR, (y0 - ey0) * UPSCALE_FACTOR
        core = enhanced.crop(
            (cx0, cy0, cx0 + (x1 - x0) * UPSCALE_FACTOR,
             cy0 + (y1 - y0) * UPSCALE_FACTOR)
        )
        canvas.paste(core, (x0 * UPSCALE_FACTOR, y0 * UPSCALE_FACTOR))
    return canvas


def _is_oom(exc: BaseException) -> bool:
    """A CUDA out-of-memory failure, by message (torch is not
    imported here — the laptop path raises ``torch.OutOfMemoryError``,
    whose message contains this text)."""
    return "out of memory" in str(exc).lower()


# ---------------------------------------------------------------------------
# Model loading (lazy torch/realesrgan — laptop-only code path)
# ---------------------------------------------------------------------------


def _load_model(model_path: str) -> Callable:
    """Build the Real-ESRGAN x4plus enhancer from the weights file.

    Lazy imports only — this function is never called on a machine
    without realesrgan installed (``require_model`` refuses first
    when the file is absent, and the worker refuses first when the
    tier is not adopted). Returns a callable ``enhance(tile: PIL
    Image) -> PIL Image`` at 4x, fp16, with the library's internal
    tiling DISABLED (``tile=0``) — this module tiles explicitly so
    the OOM ladder owns the tile size.
    """
    import numpy as np
    import torch
    from basicsr.archs.rrdbnet_arch import RRDBNet
    from realesrgan import RealESRGANer

    from PIL import Image

    model = RRDBNet(
        num_in_ch=3, num_out_ch=3, num_feat=64, num_block=23,
        num_grow_ch=32, scale=UPSCALE_FACTOR,
    )
    upsampler = RealESRGANer(
        scale=UPSCALE_FACTOR,
        model_path=model_path,
        model=model,
        tile=0,
        tile_pad=10,
        pre_pad=0,
        half=True,
        gpu_id=0,
    )

    def enhance(tile_image) -> Any:
        arr = np.array(tile_image.convert("RGB"))
        output, _ = upsampler.enhance(arr, outscale=UPSCALE_FACTOR)
        return Image.fromarray(output)

    logger.info("[LOCAL_UPSCALE] Real-ESRGAN x4plus loaded (fp16): %s",
                model_path)
    return enhance


# ---------------------------------------------------------------------------
# Public seam: (plate image) -> 1080x1920 plate
# ---------------------------------------------------------------------------


def upscale_with_realesrgan(
    src: Path, dst: Path, *, model=None, tile: int = DEFAULT_TILE,
    overlap: int = DEFAULT_OVERLAP,
) -> tuple[Path, str]:
    """Upscale ``src`` with tiled Real-ESRGAN x4plus, then resize to
    1080x1920. Returns ``(path, method)`` where method is
    ``"realesrgan"`` — or ``"lanczos-oom-fallback"`` when every tile
    size OOMs and the lanczos fallback saved the render (logged).

    ``model`` is injectable for tests (a callable PIL tile -> 4x
    PIL tile) — with one injected, no model file, GPU, or
    realesrgan install is needed. Without one, the model file is
    required (``require_model`` refuses naming the approved
    download command) and the model is loaded lazily.
    """
    from PIL import Image

    src = Path(src)
    if not src.is_file():
        raise FileNotFoundError(f"upscale source missing: {src}")
    if model is None:
        record = require_model()
        enhance = _load_model(str(record.local_path))
    else:
        enhance = model

    with Image.open(src) as img:
        image = img.convert("RGB")

    # OOM ladder: halve the tile and retry, down to MIN_TILE.
    tile_sizes = [int(tile)]
    while tile_sizes[-1] > MIN_TILE:
        tile_sizes.append(tile_sizes[-1] // 2)
    last_oom: BaseException | None = None
    for attempt_tile in tile_sizes:
        try:
            upscaled4x = _upscale_tiled(image, enhance, attempt_tile, overlap)
            break
        except Exception as exc:  # noqa: BLE001 — OOM is retried, else raised
            if not _is_oom(exc):
                raise
            last_oom = exc
            logger.warning(
                "[LOCAL_UPSCALE] CUDA OOM at tile %s — retrying smaller",
                attempt_tile,
            )
    else:
        logger.warning(
            "[LOCAL_UPSCALE] CUDA OOM at minimum tile %s (%s) — "
            "falling back to ffmpeg lanczos",
            MIN_TILE, last_oom,
        )
        return upscale_plate_lanczos(src, dst), "lanczos-oom-fallback"

    if attempt_tile != tile:
        logger.info(
            "[LOCAL_UPSCALE] tiled upscale succeeded at tile %s "
            "(started at %s)", attempt_tile, tile,
        )
    dst.parent.mkdir(parents=True, exist_ok=True)
    upscaled4x.resize(TARGET_SIZE, Image.LANCZOS).save(str(dst), format="PNG")
    logger.info("[LOCAL_UPSCALE] %s -> %s (realesrgan, tile %s)",
                src, dst, attempt_tile)
    return dst, "realesrgan"


def upscale_plate(
    src: Path, dst: Path, *, model=None, tile: int = DEFAULT_TILE,
    overlap: int = DEFAULT_OVERLAP, registry=None,
) -> tuple[Path, str]:
    """Upscale one plate to 1080x1920. Returns ``(path, method)``.

    The live-path decision: Real-ESRGAN runs ONLY when
    ``upscale_enabled()`` (env ``REALESRGAN_ENABLED=1`` AND registry
    ``adopted: true``); otherwise the ffmpeg lanczos baseline runs
    and the method is ``"lanczos"``. With the tier enabled and the
    model absent, ``require_model`` refuses naming the approved
    download command (plan §5 M4) — the render fails visibly rather
    than silently upscaling with lanczos. With an injected
    ``model`` (tests), the registry file check is skipped — the
    injected model IS the present model.
    """
    if not upscale_enabled(registry):
        return upscale_plate_lanczos(src, dst), "lanczos"
    if model is None:
        # Loud refusal when the file is absent (names M4).
        require_model()
    return upscale_with_realesrgan(src, dst, model=model, tile=tile,
                                   overlap=overlap)
