"""Wan 2.1 1.3B local-video tier (Phase 3, Gate 8) — EXPERIMENTAL, DORMANT.

Design decision (see ``docs/PHASE3_GPU.md`` §Wan-decision): the
pipeline is diffusers ``WanPipeline`` loaded from the official
repo ``Wan-AI/Wan2.1-T2V-1.3B-Diffusers`` — no native Wan repo
checkout, no ComfyUI server. The public seam is deliberately
narrow so the decision is reversible for the price of this one
module::

    generate_video(prompt, *, width, height, fps, num_frames,
                   steps, seed, scene_idx, run_id) -> path to
        ``backend/generated_videos/<run_id>/wan_<idx>_<seed>.mp4``

DORMANT BY DESIGN — read this before flipping anything on.
The micro-benchmark that decides adoption can ONLY run on the
laptop: diffusers/torch are not installed on this VM, the model
is absent, and there is no GPU here. So this module exists, is
structure-verified with a mocked pipeline, and is NOT adopted:
the router never routes a scene here unless BOTH gates below
are true:

* ``WAN_ENABLED=1`` (env; default ``0``), AND
* the model registry record for ``wan-2.1-t2v-1.3b`` has
  ``adopted: true`` (``backend/models.local.yaml``; ``false``
  until the micro-benchmark passes on the laptop).

Either one alone keeps the tier dormant. The kill condition
(see ``KILL_GEN_SECONDS`` / ``evaluate_kill_condition``) is
enforced in code, not just in the note: a generation that
exceeds 10 minutes, or an OOM that offload cannot fix, disables
the tier in-process (logged) and the router falls back to the
next tier.

Lazy load, always: neither ``torch`` nor ``diffusers`` is
imported at module top level — the backend boots with no GPU, no
torch, and no model installed (the R7 guard asserts the top
level stays clean). A missing model is a loud refusal naming the
approved download command (plan §5 M6: the ~17.6 GB official
repo — DiT 5.68 GB + T5-XXL text encoder ~11 GB + VAE); nothing
is ever downloaded here.

The honest flag (plan §5, Appendix A3 — neither number wins
until measured): the HF diffusers docs example for this model
says it "requires 11GB VRAM", which EXCEEDS the OMEN's 8 GB
card, so the diffusers path runs ONLY with CPU offload
(``enable_model_cpu_offload()``) and offload makes it slower.
The upstream Wan repo claims 8.19 GB, but that figure is
measured on the native-code path rather than the diffusers
path. The micro-benchmark measures the diffusers path on the
unusable, the fallback order is native Wan code, then ComfyUI
(see the design note). A fp8 T5 variant is said to exist in the
ComfyUI ecosystem, but its exact size is UNVERIFIED — no
download decision is based on it; the official repo total
(~17.6 GB) is the number the approver works from.

Seed: deterministic from prompt + scene idx (sha256 → int)
unless the caller passes one explicitly, so the same scene
regenerates the same seed. The seed is recorded in the filename
AND in ``job_events`` (see
``asset_router.record_local_video_event``), so a clip can be
regenerated exactly. Determinism is same-machine only (same GPU,
driver, diffusers build) — cross-hardware identical hashes are
NOT promised.

VRAM shape (RTX 5070 Laptop, 8 GB): bf16 weights + VAE in fp16
+ ``enable_model_cpu_offload()`` (the 8 GB card is the default
path there — Wan is the documented exception to the 7168 MB
cap in plan §5: it runs alone, nothing else resident, CPU
offload for T5/VAE). A CUDA OOM retries once with offload
enabled, then the kill condition fires — the router falls back
to the motion-plate proposal and the tier is disabled.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

#: Registry id (plan §5 M6).
MODEL_ID = "wan-2.1-t2v-1.3b"
#: Gate 8 generation defaults: 832x480, 5s, 16fps, 33 frames.
DEFAULT_WIDTH = 832
DEFAULT_HEIGHT = 480
DEFAULT_FPS = 16
DEFAULT_NUM_FRAMES = 33
DEFAULT_STEPS = 50
#: Longest scene a Wan clip may cover (plan §4 Gate 8): longer
#: scenes are split or stay stock — they are never routed here.
MAX_SCENE_DURATION_S = 5.0
#: Kill condition (plan §4 Gate 8 / §6.5, verbatim in
#: ``GATE8_KILL_CONDITION`` below): one 5s clip > 10 min.
KILL_GEN_SECONDS = 600.0

#: Env values that count as "on" for WAN_ENABLED.
_ON_VALUES = {"1", "true", "yes", "on"}

#: The approved download command (plan §5 M6) — also recorded in
#: the registry; repeated here so the refusal message names it
#: even when the registry cannot be read. Repo total ~17.6 GB
#: (DiT 5.68 GB + T5-XXL ~11 GB bf16 + VAE). Allowlisted files
#: only, never an unlisted snapshot.
DOWNLOAD_COMMAND = (
    "huggingface-cli download Wan-AI/Wan2.1-T2V-1.3B-Diffusers "
    "--local-dir C:\\AI\\models\\wan\\Wan2.1-T2V-1.3B-Diffusers"
)

#: ``wan_<idx>_<seed>.mp4`` — the seed is part of the audit trail.
_FILENAME_RE = re.compile(r"^wan_(\d+)_(\d+)\.mp4$")

# ---------------------------------------------------------------------------
# Kill condition (agreed BEFORE the runs — plan §4 Gate 8 / §6.5)
# ---------------------------------------------------------------------------
#
# Verbatim: "one 5s clip > 10 min OR any OOM that offload/tiling
# cannot fix → RE-SCOPE: Wan drops out of Phase 3, the Asset
# Router loses the local-video tier (code kept, tier disabled in
# the registry), Phase 3 = images + upscaling only, and the
# engine still works (stock + local images + motion plates cover
# most beats). The delivery report records the kill-condition
# evidence (times, VRAM, OOM logs). A re-scope is a decision, not
# a failure."
#
# On this VM the kill condition is UNEVALUATED — PENDING,
# laptop-only. The fixture below is the record the laptop run
# fills in (Gate 9 micro-benchmark procedure in
# ``docs/PHASE3_GPU.md``).

GATE8_KILL_CONDITION: dict[str, Any] = {
    "decision": "PENDING",
    "bar": (
        "One 5s clip (832x480, 16fps, 33 frames) in <= 10 min "
        "with no unfixable OOM, or RE-SCOPE: Wan drops out of "
        "Phase 3, the Asset Router loses the local-video tier "
        "(code kept, tier disabled in the registry), Phase 3 = "
        "images + upscaling only."
    ),
    "kill_seconds": KILL_GEN_SECONDS,
    "evidence": {
        "gen_seconds": None,
        "peak_vram_mb": None,
        "oom_log": None,
        "path_tried": None,  # diffusers | native | comfyui, in order
        "date": None,
        "decided_by": None,
    },
}

#: Micro-benchmark prompt + seed for Gate 9 (laptop-only — the
#: exact prompt the laptop run uses; never retype it).
BENCH_PROMPT = (
    "an older adult standing up from a chair in a bright living "
    "room, natural light, photorealistic, full body, smooth motion"
)
BENCH_SEED = 20261202
BENCH_RUN_ID = "bench-wan"


class KillConditionTriggered(RuntimeError):
    """A generation tripped the Gate 8 kill condition.

    The tier is disabled in-process (see :func:`record_kill`);
    the router falls back to the next tier. A re-scope is a
    decision, not a failure — the caller must log the reason,
    never swallow it.
    """


# ---------------------------------------------------------------------------
# Kill flag (in-process; the registry flip is the durable record)
# ---------------------------------------------------------------------------

_KILL_TRIGGERED: dict[str, Any] = {"triggered": False, "reason": ""}


def is_killed() -> bool:
    """Whether the kill condition has fired in this process."""
    return bool(_KILL_TRIGGERED["triggered"])


def kill_reason() -> str:
    """The recorded kill reason (``""`` when not triggered)."""
    return str(_KILL_TRIGGERED["reason"])


def record_kill(reason: str) -> None:
    """Disable the tier in-process and log the kill evidence."""
    _KILL_TRIGGERED["triggered"] = True
    _KILL_TRIGGERED["reason"] = str(reason)
    logger.error("[LOCAL_VIDEO] KILL CONDITION TRIGGERED: %s", reason)


def reset_kill_for_tests() -> None:
    """Clear the in-process kill flag (tests only)."""
    _KILL_TRIGGERED["triggered"] = False
    _KILL_TRIGGERED["reason"] = ""


def evaluate_kill_condition(
    gen_seconds: float | None = None, error: BaseException | None = None,
    *, limit_seconds: float = KILL_GEN_SECONDS,
) -> tuple[bool, str]:
    """Pure kill-condition check: ``(kill, reason)``.

    Kills when the generation took longer than ``limit_seconds``
    (default ``KILL_GEN_SECONDS``, 600 s) or when ``error`` is an
    OOM that offload/tiling could not fix. Any other error is NOT
    a kill — it is an ordinary generation failure (the router
    still falls back, but the tier stays enabled).
    """
    if gen_seconds is not None and float(gen_seconds) > float(limit_seconds):
        return True, (
            f"Wan generation took {float(gen_seconds):.1f}s for a 5s "
            f"clip — over the {float(limit_seconds):.0f}s kill bar"
        )
    if error is not None and _is_oom(error):
        return True, f"Wan generation OOM that offload could not fix: {error}"
    return False, ""


def _is_oom(exc: BaseException) -> bool:
    """Whether ``exc`` looks like a CUDA / out-of-memory failure."""
    text = str(exc).lower()
    return "out of memory" in text or "cuda oom" in text


# ---------------------------------------------------------------------------
# Paths / seeds (pure — no model, no GPU, unit-testable)
# ---------------------------------------------------------------------------


def derive_seed(prompt: str, scene_idx: int = 0) -> int:
    """Deterministic seed for (prompt, scene idx).

    Same scene → same seed → the clip can be regenerated exactly
    from the recorded seed. Different scenes (or prompts) get
    different seeds, so two scenes never collide on a filename.
    """
    blob = f"{prompt or ''}|{int(scene_idx)}".encode("utf-8")
    return int(hashlib.sha256(blob).hexdigest()[:8], 16)


def output_path(run_id: str | None, scene_idx: int, seed: int) -> Path:
    """Where a generated clip lives.

    ``backend/generated_videos/<run_id>/wan_<idx>_<seed>.mp4``
    (the plan's shape; ``run_id`` is the shot-plan id at route
    time, the render run id at render time, ``"wan"`` when the
    caller passes none). The id is sanitised — it is a directory
    name, never a path.
    """
    safe_run = re.sub(r"[^A-Za-z0-9_.-]", "_", str(run_id or "wan"))
    backend_dir = Path(__file__).resolve().parents[1]
    return (
        backend_dir
        / "generated_videos"
        / safe_run
        / f"wan_{int(scene_idx)}_{int(seed)}.mp4"
    )


def parse_wan_seed(path: str | Path) -> int | None:
    """The seed recorded in a ``wan_<idx>_<seed>.mp4`` filename.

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


def clip_duration_s(num_frames: int = DEFAULT_NUM_FRAMES, fps: int = DEFAULT_FPS) -> float:
    """Clip length in seconds for (frames, fps)."""
    return float(int(num_frames)) / float(int(fps))


# ---------------------------------------------------------------------------
# Adoption flag — env AND registry, both must say yes (Gate 6/7 pattern)
# ---------------------------------------------------------------------------


def wan_enabled() -> bool:
    """``WAN_ENABLED`` env flag. Default ``0`` (off)."""
    return str(os.getenv("WAN_ENABLED", "0")).strip().lower() in _ON_VALUES


def is_adopted(registry=None) -> bool:
    """Whether the registry record says this tier is adopted.

    ``False`` until the Gate 8 micro-benchmark passes on the
    laptop and the record is flipped to ``adopted: true`` in
    ``backend/models.local.yaml``. A registry failure is "not
    adopted", never a crash.
    """
    try:
        from utils.model_registry import get_registry

        record = (registry or get_registry()).get_model(MODEL_ID)
        return bool(record is not None and record.adopted)
    except Exception:  # noqa: BLE001 — registry failure = not adopted
        return False


def tier_enabled(registry=None) -> bool:
    """The live-path decision: env flag AND registry adoption.

    Both must be true. The env flag alone cannot switch the live
    path (the micro-benchmark has not passed yet); adoption alone
    cannot either (the flag is the operator's switch).
    """
    return bool(wan_enabled() and is_adopted(registry))


# ---------------------------------------------------------------------------
# Availability — GPU present AND model installed AND tier enabled
# (router gate). The kill flag overrides everything.
# ---------------------------------------------------------------------------


def availability(registry=None) -> dict:
    """Whether this tier can run right now, and why not.

    ``{"available": bool, "reason": str, "gpu_available": bool,
    "model_installed": bool, "tier_enabled": bool,
    "killed": bool}``. Never raises: a probe failure is "not
    available with a reason", never a crash — the router falls
    back to the motion-plate proposal.
    """
    if is_killed():
        return {
            "available": False,
            "reason": f"local-video tier disabled by kill condition: {kill_reason()}",
            "gpu_available": False,
            "model_installed": False,
            "tier_enabled": False,
            "killed": True,
        }
    enabled = tier_enabled(registry)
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

        record = (registry or get_registry()).get_model(MODEL_ID)
        if record is not None:
            model_installed = bool(record.installed)
            model_detail = str(record.install_detail or "")
    except Exception as exc:  # noqa: BLE001 — registry failure = not installed
        model_detail = f"model registry unavailable: {exc}"

    if enabled and gpu_available and model_installed:
        return {
            "available": True,
            "reason": "",
            "gpu_available": True,
            "model_installed": True,
            "tier_enabled": True,
            "killed": False,
        }
    parts = []
    if not enabled:
        parts.append(
            "local-video tier not adopted "
            "(WAN_ENABLED=1 and registry adopted: true both required; "
            "decision PENDING — laptop-only micro-benchmark)"
        )
    if not gpu_available:
        parts.append(f"no GPU ({gpu_reason or 'unavailable'})")
    if not model_installed:
        parts.append(f"Wan model not installed ({model_detail})")
    return {
        "available": False,
        "reason": "; ".join(parts),
        "gpu_available": gpu_available,
        "model_installed": model_installed,
        "tier_enabled": enabled,
        "killed": False,
    }


def is_available(registry=None) -> bool:
    """``True`` when the tier can run right now."""
    return bool(availability(registry)["available"])


def require_model() -> Any:
    """Return the Wan registry record, or refuse loudly.

    The refusal names the approved download command (plan §5 M6:
    the ~17.6 GB official repo — DiT 5.68 GB + T5-XXL ~11 GB +
    VAE; allowlisted files only) — never a silent download,
    never a silent fallback.
    """
    from utils.model_registry import get_registry

    return get_registry().require_model(MODEL_ID)


# ---------------------------------------------------------------------------
# Pipeline loading (lazy torch/diffusers — laptop-only code path)
# ---------------------------------------------------------------------------


def _load_pipeline(model_path: str):
    """Build the Wan pipeline from the official diffusers repo.

    Lazy imports only — this function is never called on a machine
    without diffusers installed (``require_model`` refuses first
    when the model is absent, and the router refuses first when
    there is no GPU or the tier is not adopted). bf16 weights,
    VAE in fp16, CPU offload on (the 8 GB card is the default path
    there — the diffusers docs example says this model "requires
    11GB VRAM", so offload is not optional on the OMEN).
    """
    import torch
    from diffusers import WanPipeline

    pipe = WanPipeline.from_pretrained(
        model_path,
        torch_dtype=torch.bfloat16,
        local_files_only=True,
    )
    # VAE in fp16 (the plan's shape) — best-effort: an older
    # diffusers build that cannot cast keeps the loaded dtype.
    try:
        pipe.vae.to(torch.float16)
        logger.info("[LOCAL_VIDEO] VAE cast to float16")
    except Exception as exc:  # noqa: BLE001 — VAE cast is an optimisation
        logger.warning(
            "[LOCAL_VIDEO] VAE fp16 cast unavailable (%s) — continuing", exc
        )
    try:
        pipe.enable_vae_slicing()
    except Exception:  # noqa: BLE001 — slicing is an optimisation
        pass
    pipe.enable_model_cpu_offload()
    logger.info("[LOCAL_VIDEO] CPU offload enabled (diffusers path, 8 GB card)")
    return pipe


def _run_pipeline(pipe, prompt: str, width: int, height: int,
                  num_frames: int, steps: int, seed: int,
                  *, use_torch: bool):
    """One generation attempt. Returns the list of frames.

    ``use_torch=False`` is the injected-pipeline path (tests): the
    fake pipeline is called directly, with no torch import — torch
    is not installed on the dev VM. The real path
    (``use_torch=True``) seeds a ``torch.Generator`` and runs the
    diffusers pipeline. Either way the return value is the
    pipeline output's ``frames`` (a list of PIL images).
    """
    kwargs = {
        "prompt": prompt,
        "height": int(height),
        "width": int(width),
        "num_frames": int(num_frames),
        "num_inference_steps": int(steps),
    }
    if use_torch:
        import torch

        device = "cuda" if torch.cuda.is_available() else "cpu"
        kwargs["generator"] = torch.Generator(device=device).manual_seed(
            int(seed)
        )
        result = pipe(**kwargs)
    else:
        kwargs["generator"] = None
        result = pipe(**kwargs)
    frames = getattr(result, "frames", None) or []
    if not frames:
        raise RuntimeError("Wan pipeline returned no frames")
    return frames


def _export_video(frames, out_path: Path, fps: int) -> Path:
    """Write frames to MP4 via diffusers' ``export_to_video``.

    Lazy import — diffusers is not installed on the dev VM. The
    ``video_export`` injectable in :func:`generate_video` replaces
    this in tests.
    """
    from diffusers.utils import export_to_video

    export_to_video(frames, str(out_path), fps=int(fps))
    return out_path


# ---------------------------------------------------------------------------
# Public seam: (prompt, size, fps, frames, steps, seed) -> file path
# ---------------------------------------------------------------------------


def generate_video(
    prompt: str,
    *,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    fps: int = DEFAULT_FPS,
    num_frames: int = DEFAULT_NUM_FRAMES,
    steps: int = DEFAULT_STEPS,
    seed: int | None = None,
    scene_idx: int = 0,
    run_id: str | None = None,
    pipeline=None,
    video_export=None,
    kill_seconds: float = KILL_GEN_SECONDS,
) -> str:
    """Generate one 832x480, 5s, 16fps Wan clip. Returns the file path.

    ``pipeline`` is injectable for tests (a fake with the
    diffusers ``__call__`` shape returning ``.frames``) and
    ``video_export`` is injectable for tests (a callable
    ``(frames, out_path, fps)`` that writes the MP4) — with both
    injected, no model file, GPU, or diffusers install is needed.
    Without them, the model file is required (``require_model``
    refuses naming the approved download command) and the pipeline
    is loaded lazily.

    A CUDA OOM retries once with CPU offload enabled, then the
    kill condition fires (``KillConditionTriggered``) — the router
    falls back to the motion-plate proposal and the tier is
    disabled in-process. A generation that runs longer than
    ``kill_seconds`` (default 600 s) trips the kill condition the
    same way. Any other failure raises unchanged (no kill — the
    tier stays enabled, the router still falls back).
    """
    prompt = (prompt or "").strip()
    if not prompt:
        raise ValueError("local_video.generate_video needs a non-empty prompt")
    duration = clip_duration_s(num_frames, fps)
    if duration > MAX_SCENE_DURATION_S + 1e-9:
        raise ValueError(
            f"Wan clip is {duration:.2f}s — over the "
            f"{MAX_SCENE_DURATION_S:.0f}s local-video cap; split the "
            "scene or keep it stock"
        )
    if is_killed():
        raise KillConditionTriggered(
            f"local-video tier disabled by kill condition: {kill_reason()}"
        )
    seed = int(seed) if seed is not None else derive_seed(prompt, scene_idx)
    out_path = output_path(run_id, scene_idx, seed)

    if pipeline is None:
        record = require_model()
        pipe = _load_pipeline(str(record.local_path))
    else:
        pipe = pipeline

    use_torch = pipeline is None
    started = time.monotonic()
    try:
        frames = _run_pipeline(
            pipe, prompt, width, height, num_frames, steps, seed,
            use_torch=use_torch,
        )
    except Exception as exc:
        # OOM ladder: one retry with CPU offload, then the kill
        # condition fires. (Only on the real path — a fake pipeline
        # in tests has no offload to retry, so its OOM is already
        # unfixable and kills directly.)
        offloaded = False
        if _is_oom(exc) and pipeline is None:
            try:
                import torch

                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    pipe.enable_model_cpu_offload()
                    offloaded = True
            except Exception:  # noqa: BLE001 — retry is best-effort
                offloaded = False
        if _is_oom(exc) and not offloaded:
            kill, reason = evaluate_kill_condition(error=exc)
            record_kill(reason)
            raise KillConditionTriggered(reason) from exc
        if not offloaded:
            raise
        logger.warning(
            "[LOCAL_VIDEO] CUDA OOM — retrying once with CPU offload"
        )
        try:
            frames = _run_pipeline(
                pipe, prompt, width, height, num_frames, steps, seed,
                use_torch=use_torch,
            )
        except Exception as retry_exc:
            if _is_oom(retry_exc):
                kill, reason = evaluate_kill_condition(error=retry_exc)
                record_kill(reason)
                raise KillConditionTriggered(reason) from retry_exc
            raise
    elapsed = time.monotonic() - started

    export = video_export or _export_video
    out_path.parent.mkdir(parents=True, exist_ok=True)
    export(frames, out_path, int(fps))
    if not out_path.is_file():
        raise RuntimeError(f"Wan export produced no file at {out_path}")
    logger.info(
        "[LOCAL_VIDEO] scene %s seed %s -> %s (gen %.1fs)",
        scene_idx, seed, out_path, elapsed,
    )
    kill, reason = evaluate_kill_condition(
        gen_seconds=elapsed, limit_seconds=kill_seconds
    )
    if kill:
        # The clip exists, but the tier is too slow to keep: the
        # kill fires now (before the clip can be routed again) and
        # the caller gets the clip path in the exception chain via
        # the log — the router falls back to the next tier.
        record_kill(reason)
        raise KillConditionTriggered(f"{reason} (clip was written to {out_path})")
    return str(out_path)


# ---------------------------------------------------------------------------
# Video upscale: 480p clip -> 1080x1920 (ffmpeg lanczos)
# ---------------------------------------------------------------------------


def upscale_clip_lanczos(src: Path, dst: Path) -> Path:
    """Upscale a 480p clip to 1080x1920 with ffmpeg lanczos.

    The video analogue of ``local_upscale.upscale_plate_lanczos``
    — same lanczos filter, same 1080x1920 target. Per-frame
    Real-ESRGAN is NOT used here: the Gate 6 seam
    (``upscale_plate``) is an image-plate seam, and running the
    tiled model on ~80 frames would itself trip the kill
    condition (see the §Wan-decision note). Raises
    ``RuntimeError`` on failure: a broken upscale is a visible
    render failure, never a silent fallback to the 480p clip.
    """
    src = Path(src)
    if not src.is_file():
        raise FileNotFoundError(f"upscale source missing: {src}")
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(src),
        "-vf",
        "scale=1080:1920:flags=lanczos",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        str(dst),
    ]
    result = subprocess.run(
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True
    )
    if result.returncode != 0 or not dst.is_file():
        raise RuntimeError(
            "ffmpeg lanczos video upscale failed for "
            f"{src}: {(result.stderr or '').strip()[-300:]}"
        )
    info = ffprobe_clip(dst)
    if (info["width"], info["height"]) != (1080, 1920):
        raise RuntimeError(
            f"lanczos video upscale produced "
            f"{info['width']}x{info['height']}, expected 1080x1920 for {src}"
        )
    if info["nb_frames"] is not None and info["nb_frames"] < 1:
        raise RuntimeError(f"lanczos video upscale produced no frames for {src}")
    return dst


def ffprobe_clip(path: str | Path) -> dict:
    """ffprobe a clip: width, height, duration, frame count.

    ``{"width": int, "height": int, "duration_s": float | None,
    "nb_frames": int | None}``. Raises ``RuntimeError`` when
    ffprobe fails or the file has no video stream — a clip that
    cannot be probed is not a valid clip.
    """
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height,nb_frames",
        "-show_entries",
        "format=duration",
        "-of",
        "json",
        str(path),
    ]
    result = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"ffprobe failed for {path}: "
            f"{(result.stderr or '').strip()[-300:]}"
        )
    import json

    data = json.loads(result.stdout or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError(f"ffprobe found no video stream in {path}")
    stream = streams[0]
    try:
        nb_frames = int(stream["nb_frames"])
    except (KeyError, TypeError, ValueError):
        nb_frames = None
    try:
        duration = float((data.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    return {
        "width": int(stream["width"]),
        "height": int(stream["height"]),
        "duration_s": duration,
        "nb_frames": nb_frames,
    }


def validate_clip(
    path: str | Path,
    *,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    duration_s: float | None = None,
    tolerance_s: float = 0.5,
) -> dict:
    """Validate a Wan clip with ffprobe (the Gate 8 clip-validity check).

    Returns the ffprobe dict on success. Raises
    ``RuntimeError`` naming the defect (wrong size, wrong
    duration, no frames) — a clip that fails validation is never
    routed or rendered.

    ``duration_s`` defaults to the frames-derived clip length
    (``DEFAULT_NUM_FRAMES / DEFAULT_FPS`` = 33/16 ≈ 2.06 s).
    Note the plan's shape — "5s, 16fps, 33 frames" — is
    self-inconsistent: 33 frames at 16 fps is 2.06 s of video,
    not 5 s. 5 s is the SCENE-length cap (a Wan clip covers the
    first ~2 s of a ≤ 5 s scene; the assembler holds it to scene
    length), not the clip length. Callers validating a fixture
    of a different length pass ``duration_s`` explicitly.
    """
    if duration_s is None:
        duration_s = clip_duration_s()
    info = ffprobe_clip(path)
    if (info["width"], info["height"]) != (int(width), int(height)):
        raise RuntimeError(
            f"Wan clip {path} is {info['width']}x{info['height']}, "
            f"expected {width}x{height}"
        )
    if info["nb_frames"] is not None and info["nb_frames"] < 1:
        raise RuntimeError(f"Wan clip {path} has no frames")
    if info["duration_s"] is not None and abs(
        info["duration_s"] - float(duration_s)
    ) > float(tolerance_s):
        raise RuntimeError(
            f"Wan clip {path} is {info['duration_s']:.2f}s, expected "
            f"{duration_s:.1f}s (+/- {tolerance_s:.1f}s)"
        )
    return info
