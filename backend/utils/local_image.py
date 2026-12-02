"""SDXL local-image tier (Phase 3, Gate 5) — diffusers direct.

Design decision (see ``docs/PHASE3_GPU.md`` §SDXL-decision): the
pipeline is diffusers ``StableDiffusionXLPipeline`` loaded from the
official fp16 single file — no ComfyUI server, no second process.
The public seam is deliberately narrow so the decision is
reversible for the price of this one module::

    generate_image(prompt, negative_prompt, size, steps, seed)
        -> path to ``backend/generated_videos/<run_id>/sdxl_<idx>_<seed>.png``

Lazy load, always: neither ``torch`` nor ``diffusers`` is imported
at module top level — the backend boots with no GPU, no torch, and
no model installed (the R7 guard asserts the top level stays
clean). A missing model is a loud refusal naming the approved
download command (plan §5 M3: the 6.94 GB fp16 file only — never
the full ~35 GB repo snapshot); nothing is ever downloaded here.

Seed: deterministic from prompt + scene idx (sha256 → int) unless
the caller passes one explicitly, so the same scene regenerates
the same seed. The seed is recorded in the filename AND in
``job_events`` (see ``asset_router.record_local_image_event``), so
a plate can be regenerated exactly. Determinism is same-machine
only (same GPU, driver, diffusers build) — cross-hardware
identical hashes are NOT promised; the laptop acceptance check is
same prompt + same seed → identical file hash on the same machine.

VRAM shape (RTX 5070 Laptop, 8 GB): fp16 weights + an attempted
layerwise fp8 cast of the UNet (``torch.float8_e4m3fn``, fp16
compute under autocast — the cast is best-effort and never fails
a generation) + VAE slicing + ``enable_model_cpu_offload()``
when VRAM is tight (the 8 GB card is the default path there).
A CUDA OOM retries once with offload enabled, then raises — the
router falls back to the motion-plate proposal.
"""
from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Registry id (plan §5 M3).
MODEL_ID = "sdxl-base-1.0"
#: Gate 5 generation defaults.
DEFAULT_SIZE: tuple[int, int] = (1024, 1024)
DEFAULT_STEPS = 20
#: VRAM at or below this → CPU offload is the default path.
OFFLOAD_VRAM_MB = 8192

#: The Visual Director supplies the prompt; this is the standing
#: negative prompt when a scene carries no ``negative_prompt``.
DEFAULT_NEGATIVE_PROMPT = (
    "blurry, low quality, distorted, deformed, watermark, text, "
    "logo, extra fingers, bad anatomy"
)

#: ``sdxl_<idx>_<seed>.png`` — the seed is part of the audit trail.
_FILENAME_RE = re.compile(r"^sdxl_(\d+)_(\d+)\.png$")

# ---------------------------------------------------------------------------
# Paths / seeds (pure — no model, no GPU, unit-testable)
# ---------------------------------------------------------------------------


def derive_seed(prompt: str, scene_idx: int = 0) -> int:
    """Deterministic seed for (prompt, scene idx).

    Same scene → same seed → the plate can be regenerated exactly
    from the recorded seed. Different scenes (or prompts) get
    different seeds, so two scenes never collide on a filename.
    """
    blob = f"{prompt or ''}|{int(scene_idx)}".encode("utf-8")
    return int(hashlib.sha256(blob).hexdigest()[:8], 16)


def output_path(run_id: str | None, scene_idx: int, seed: int) -> Path:
    """Where a generated plate lives.

    ``backend/generated_videos/<run_id>/sdxl_<idx>_<seed>.png``
    (the plan's shape; ``run_id`` is the shot-plan id at route
    time, the render run id at render time, ``"sdxl"`` when the
    caller passes none). The id is sanitised — it is a directory
    name, never a path.
    """
    safe_run = re.sub(r"[^A-Za-z0-9_.-]", "_", str(run_id or "sdxl"))
    backend_dir = Path(__file__).resolve().parents[1]
    return (
        backend_dir
        / "generated_videos"
        / safe_run
        / f"sdxl_{int(scene_idx)}_{int(seed)}.png"
    )


def parse_sdxl_seed(path: str | Path) -> int | None:
    """The seed recorded in an ``sdxl_<idx>_<seed>.png`` filename.

    ``None`` when the name does not match (e.g. a hand-placed
    file) — callers record "seed unknown" instead of guessing.
    """
    match = _FILENAME_RE.match(Path(path).name)
    if not match:
        return None
    try:
        return int(match.group(2))
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# Availability — GPU present AND model installed (router gate)
# ---------------------------------------------------------------------------


def availability() -> dict:
    """Whether this tier can run right now, and why not.

    ``{"available": bool, "reason": str, "gpu_available": bool,
    "model_installed": bool}``. Never raises: a probe failure is
    "not available with a reason", never a crash — the router falls
    back to the motion-plate proposal.
    """
    gpu_available = False
    gpu_reason = ""
    try:
        from utils.gpu_capability import get_gpu_capability

        cap = get_gpu_capability()
        gpu_available = bool(cap.get("available"))
        gpu_reason = str(cap.get("reason") or "")
    except Exception as exc:  # noqa: BLE001 — probe failure = unavailable
        gpu_reason = f"GPU capability probe failed: {exc}"

    model_installed = False
    model_detail = ""
    try:
        from utils.model_registry import get_registry

        record = get_registry().get_model(MODEL_ID)
        if record is not None:
            model_installed = bool(record.installed)
            model_detail = str(record.install_detail or "")
    except Exception as exc:  # noqa: BLE001 — registry failure = not installed
        model_detail = f"model registry unavailable: {exc}"

    if gpu_available and model_installed:
        return {
            "available": True,
            "reason": "",
            "gpu_available": True,
            "model_installed": True,
        }
    parts = []
    if not gpu_available:
        parts.append(f"no GPU ({gpu_reason or 'unavailable'})")
    if not model_installed:
        parts.append(f"SDXL model not installed ({model_detail})")
    return {
        "available": False,
        "reason": "; ".join(parts),
        "gpu_available": gpu_available,
        "model_installed": model_installed,
    }


def is_available() -> bool:
    """``True`` when the GPU is present AND the model is installed."""
    return bool(availability()["available"])


def require_model() -> Any:
    """Return the SDXL registry record, or refuse loudly.

    The refusal names the approved download command (plan §5 M3)
    — never a silent download, never a silent fallback.
    """
    from utils.model_registry import get_registry

    return get_registry().require_model(MODEL_ID)


# ---------------------------------------------------------------------------
# Pipeline loading (lazy torch/diffusers — laptop-only code path)
# ---------------------------------------------------------------------------


def _vram_total_mb() -> int | None:
    """Total VRAM in MB, or ``None`` when it cannot be probed."""
    try:
        from utils.gpu_capability import get_gpu_capability

        total = get_gpu_capability().get("vram_total_mb")
        return int(total) if total is not None else None
    except Exception:  # noqa: BLE001 — probe failure → offload (safe path)
        return None


def _load_pipeline(model_path: str):
    """Build the SDXL pipeline from the fp16 single file.

    Lazy imports only — this function is never called on a machine
    without diffusers installed (``require_model`` refuses first
    when the file is absent, and the router refuses first when
    there is no GPU). fp8 casting is best-effort: if the cast is
    unavailable it logs and continues fp16 — it must never fail a
    generation. VAE slicing is always on. CPU offload is the
    default on an 8 GB card (``OFFLOAD_VRAM_MB``); a bigger card
    gets a plain ``.to("cuda")``.
    """
    import torch
    from diffusers import StableDiffusionXLPipeline

    pipe = StableDiffusionXLPipeline.from_single_file(
        model_path,
        torch_dtype=torch.float16,
        use_safetensors=True,
        local_files_only=True,
    )
    # Layerwise fp8: cast the UNet weights to fp8, compute stays
    # fp16 under autocast at call time. Best-effort — an older
    # diffusers/torch that cannot cast keeps fp16 weights.
    try:
        pipe.unet.to(torch.float8_e4m3fn)
        logger.info("[LOCAL_IMAGE] UNet cast to float8_e4m3fn (fp16 compute)")
    except Exception as exc:  # noqa: BLE001 — fp8 is an optimisation
        logger.warning(
            "[LOCAL_IMAGE] fp8 UNet cast unavailable (%s) — continuing fp16",
            exc,
        )
    pipe.enable_vae_slicing()
    vram_total = _vram_total_mb()
    if vram_total is None or vram_total <= OFFLOAD_VRAM_MB:
        pipe.enable_model_cpu_offload()
        logger.info(
            "[LOCAL_IMAGE] CPU offload enabled (VRAM %s MB)",
            vram_total if vram_total is not None else "unknown",
        )
    else:
        pipe.to("cuda")
        logger.info("[LOCAL_IMAGE] pipeline on CUDA (VRAM %s MB)", vram_total)
    return pipe


def _run_pipeline(pipe, prompt: str, negative_prompt: str,
                  width: int, height: int, steps: int, seed: int,
                  *, use_torch: bool):
    """One generation attempt. Returns the first PIL image.

    ``use_torch=False`` is the injected-pipeline path (tests): the
    fake pipeline is called directly, with no torch import and no
    autocast — torch is not installed on the dev VM. The real path
    (``use_torch=True``) seeds a ``torch.Generator`` and runs under
    fp16 autocast.
    """
    kwargs = {
        "prompt": prompt,
        "negative_prompt": negative_prompt,
        "width": int(width),
        "height": int(height),
        "num_inference_steps": int(steps),
    }
    if use_torch:
        import torch

        device = "cuda" if torch.cuda.is_available() else "cpu"
        kwargs["generator"] = torch.Generator(device=device).manual_seed(
            int(seed)
        )
        with torch.autocast(device_type=device, dtype=torch.float16):
            result = pipe(**kwargs)
    else:
        kwargs["generator"] = None
        result = pipe(**kwargs)
    images = getattr(result, "images", None) or []
    if not images:
        raise RuntimeError("SDXL pipeline returned no images")
    return images[0]


# ---------------------------------------------------------------------------
# Public seam: (prompt, negative prompt, size, steps, seed) -> file path
# ---------------------------------------------------------------------------


def generate_image(
    prompt: str,
    negative_prompt: str | None = None,
    *,
    size: tuple[int, int] = DEFAULT_SIZE,
    steps: int = DEFAULT_STEPS,
    seed: int | None = None,
    scene_idx: int = 0,
    run_id: str | None = None,
    pipeline=None,
) -> str:
    """Generate one 1024×1024 SDXL plate. Returns the file path.

    ``pipeline`` is injectable for tests (a fake with the
    diffusers ``__call__`` shape) — with one injected, no model
    file, GPU, or diffusers install is needed. Without one, the
    model file is required (``require_model`` refuses naming the
    approved download command) and the pipeline is loaded lazily.
    A CUDA OOM retries once with CPU offload enabled, then raises
    — the router falls back to the motion-plate proposal.
    """
    prompt = (prompt or "").strip()
    if not prompt:
        raise ValueError("local_image.generate_image needs a non-empty prompt")
    width, height = int(size[0]), int(size[1])
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid size {size!r}")
    seed = int(seed) if seed is not None else derive_seed(prompt, scene_idx)
    out_path = output_path(run_id, scene_idx, seed)

    if pipeline is None:
        record = require_model()
        pipe = _load_pipeline(str(record.local_path))
    else:
        pipe = pipeline

    negative = (negative_prompt or "").strip() or DEFAULT_NEGATIVE_PROMPT
    use_torch = pipeline is None
    try:
        image = _run_pipeline(
            pipe, prompt, negative, width, height, int(steps), seed,
            use_torch=use_torch,
        )
    except Exception as exc:
        # OOM ladder: one retry with CPU offload, then give up loudly.
        # (Only on the real path — a fake pipeline in tests raises
        # plain errors, which must propagate unchanged.)
        is_oom = "out of memory" in str(exc).lower()
        offloaded = False
        if is_oom and pipeline is None:
            try:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    pipe.enable_model_cpu_offload()
                    offloaded = True
            except Exception:  # noqa: BLE001 — retry is best-effort
                offloaded = False
        if not offloaded:
            raise
        logger.warning(
            "[LOCAL_IMAGE] CUDA OOM — retrying once with CPU offload"
        )
        image = _run_pipeline(
            pipe, prompt, negative, width, height, int(steps), seed,
            use_torch=use_torch,
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(str(out_path), format="PNG")
    logger.info(
        "[LOCAL_IMAGE] scene %s seed %s -> %s", scene_idx, seed, out_path
    )
    return str(out_path)
