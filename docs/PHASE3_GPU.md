# ThreadAngle Phase 3 — GPU architecture note (Gate 1)

Local GPU engine: the laptop does the heavy work, measurably. This
note is the architecture record for the foundation built in Gate 1.
Tier code lands in Gates 3–8; Gate 3 (faster-whisper GPU) landed
Dec 2, 2026 — see the Gate 3 section below.

## Hardware this is built for

HP OMEN 15: Ryzen 9 8940HX, **RTX 5070 Laptop 8 GB GDDR7**, 16 GB
DDR5-5200, 954 GB SSD, Windows 11 Home 26H2, Studio Driver 621.47.
The binding constraints are 8 GB VRAM and 16 GB RAM — everything
below is shaped by them. The dev VM has no GPU: all GPU behaviour
there is "available: False with a reason", never an exception.

## Modules (Gate 1)

| Module | Role |
|---|---|
| `backend/utils/gpu_capability.py` | Single source of truth for "what hardware is here": nvidia-smi parsing, ffmpeg NVENC probe, lazy torch import (torch only inside functions — the backend boots with no GPU and no torch), psutil RAM with `/proc/meminfo` fallback, 30 s cached JSON snapshot. Never raises on a GPU-less machine. |
| `backend/utils/gpu_scheduler.py` | One heavy job at a time: FIFO `Semaphore(1)`, VRAM reservation + 800 MB headroom, `torch.cuda.empty_cache()` between jobs, OOM ladder (retry smaller → CPU fallback → cloud ONLY if `ALLOW_CLOUD_FALLBACK=1` and the job was approved for cloud). Every fallback is logged with its reason. |
| `backend/utils/model_registry.py` + `backend/models.local.yaml` | The plan §5 manifest (M1–M8) in machine-readable form. A model whose file is absent reports `installed: False`; its tier refuses with a message naming the approved download command. |
| `backend/requirements-gpu.txt` | Laptop-only pins (torch 2.9.1+cu128 floor — PROVISIONAL until Gate 0 passes — diffusers 0.43.0, transformers 5.25.0, accelerate 1.16.0, faster-whisper 1.2.1, kokoro 0.9.4, realesrgan 0.3.0, psutil 7.2.2, PyYAML 6.0.4). Never in base `requirements.txt`. |
| `backend/routes/gpu.py` | `GET /api/generate/video/gpu-status` (read-only): GPU model, VRAM total/free, driver, torch CUDA, NVENC, current job. No auth change, no spend, no job control. |

## Tiers (order is governing — plan §3)

1. **Gate 3 — faster-whisper GPU** (small model, `float16`):
   LANDED Dec 2, 2026 (this VM; GPU behaviour laptop-only). Device
   via `gpu_capability.whisper_device()` — `cuda` when CUDA is
   available AND `LOCAL_GPU_ENABLED != "off"`, else `cpu`. Model:
   GPU → `small`, CPU → `base` (preserved); `FAST_WHISPER_MODEL`
   still overrides on both paths. `compute_type`: `float16` on GPU
   (plan DEFAULT — **NOT measured**: this VM has no CUDA, so the
   float16-vs-int8 speed comparison is deferred to the laptop, Gate
   9 micro-benchmark below), `int8` on CPU. `WHISPER_MODEL_DIR`
   explicit (laptop `C:\AI\models\whisper`, VM
   `~/.cache/huggingface`); absent weights refuse with a
   `RuntimeError` naming the approved download command — never a
   silent download — and every load passes `local_files_only=True`.
   Layouts accepted: direct `<dir>/<name>/model.bin` (manifest
   `--local-dir`) and HF hub cache `<hub>/models--Systran--
   faster-whisper-<name>/snapshots/*/model.bin`. Real word-level
   timestamps, never estimated; CPU `base` behaviour on this VM is
   unchanged (verified against the real cached weights).
2. **Gate 4 — NVENC encode**: `h264_nvenc` where present, libx264
   where not; ffprobe validation before a video is marked complete.
3. **Gate 5 — SDXL images**: local images between stock and the
   motion-plate fallback; seeded, reproducible. LANDED Dec 2,
   2026 (this VM; GPU behaviour laptop-only) — diffusers direct,
   see §SDXL-decision above. Router order now stock →
   local-image → motion-plate → cloud-hero; the cap counts
   motion-plate scenes only.
4. **Gate 6 — Real-ESRGAN** (conditional): only if it wins ≥ 2 of 3
   on the phone side-by-side bar vs ffmpeg lanczos. DORMANT Dec 2,
   2026 — the tier code + tests landed on this VM, the bar is
   PENDING (laptop-only), lanczos stays the live path. See the
   Gate 6 section below.
5. **Gate 7 — Kokoro TTS** (conditional): only if it ties/beats Edge
   TTS in the blind listen and the user picks it blind. DORMANT Dec 2,
   2026 — the tier code + tests landed on this VM, the comparison is
   PENDING (laptop-only), Edge TTS stays the live default. See the
   Gate 7 section below.
6. **Gate 8 — Wan 2.1 1.3B video** (experimental, last, not
   mandatory): 480p, 5 s clips. DORMANT Dec 2, 2026 — the tier
   code + tests landed on this VM, the micro-benchmark is
   PENDING (laptop-only), the tier is not adopted. Kill
   condition: one 5 s clip > 10 min or unfixable OOM → re-scope
   to images + upscaling only. See the §Wan-decision section
   above and the Gate 8 section below.

Router order once all tiers land: stock → local-image → local-video
→ motion-plate → cloud-hero. (Gate 1 changes no routing.)

## Gate 5 — §SDXL-decision: diffusers direct (not a ComfyUI API worker)

**Decision (written Dec 2, 2026, before any Gate 5 code): use
diffusers directly in `backend/utils/local_image.py`. No ComfyUI
server, no second process, no workflow JSON.**

**Why — maintainability, not fashion:**

1. **One stack, one venv.** diffusers 0.43.0 + torch 2.9.1+cu128
   are already pinned in `backend/requirements-gpu.txt` (Gate 1)
   for the SDXL/Wan tiers. ComfyUI would add a second runtime to
   install, pin, start, health-check, and keep alive on the laptop
   — a server lifecycle (port, process supervision, queue) for a
   job that is a single function call.
2. **The job needs no ComfyUI-only node.** Gate 5 is plain
   text-to-image: 1024×1024, 20 steps, seeded, one image at a
   time. No ControlNet, LoRA, IP-Adapter, or custom node is in
   scope. ComfyUI's advantage — node-graph composability — buys
   nothing here, and its cost (workflow JSON drift, node-version
   pinning) is paid on every later change.
3. **The public seam is the same either way, so the decision is
   reversible for the price of one module.**
   `local_image.py` takes (prompt, negative prompt, size, steps,
   seed) and returns a file path. The Asset Router, the render
   worker, and the tests only ever see that seam. If a later gate
   finds a concrete ComfyUI-only need, the swap is contained in
   this one file.
4. **One GPU lifecycle, not two.** The backend already owns it:
   `gpu_scheduler` (`Semaphore(1)`, VRAM budget, OOM ladder),
   `gpu_capability`, `model_registry`. A ComfyUI worker would
   duplicate the queue and VRAM accounting in a second process,
   and a failure would split across two logs (backend + ComfyUI
   server) instead of one.
5. **Failure modes stay in-process and visible.** A diffusers
   exception is caught by the router and falls back to the
   motion-plate proposal with the reason recorded; a ComfyUI
   failure could equally be a dead server, a timed-out HTTP call,
   or a workflow error — three more ways to be down, none of
   which the router can distinguish.

**Reconsider trigger (recorded, not assumed):** ComfyUI is
revisited only if a later gate needs a node the diffusers
pipeline lacks — e.g. a ControlNet / IP-Adapter workflow for a
hero style, or the Gate 8 Wan note finding the diffusers Wan
path unusable on 8 GB VRAM while the ComfyUI path works. "The
laptop plan used ComfyUI for Wan" is not, by itself, a reason
to use it for SDXL.

**Implementation shape (the seam, decided here):**

- Lazy load — never at import; the backend boots with no model
  and no diffusers installed.
- Official fp16 single-file weights
  (`sd_xl_base_1.0.safetensors`, 6.94 GB, allowlist file only —
  never the full ~35 GB repo); `local_files_only=True`, never a
  silent download.
- fp8 layerwise casting (`torch.float8_e4m3fn`) attempted on the
  UNet, with fp16 compute under autocast; if the cast is
  unavailable it logs and continues fp16 — the cast must never
  fail a generation.
- VAE slicing on; `enable_model_cpu_offload()` when VRAM is
  tight (the OMEN's 8 GB card — the default path there), plain
  `.to("cuda")` only when the card reports more headroom. CUDA
  OOM retries once with offload enabled, then raises (the router
  falls back to the motion-plate proposal).
- Seed is deterministic from prompt + scene idx (sha256 → int),
  so the same scene regenerates the same seed; the seed is
  recorded in the filename (`sdxl_<idx>_<seed>.png`) AND in
  `job_events`, so a plate can be regenerated exactly.
- **Determinism is same-machine only** (same GPU, driver, and
  diffusers build). An identical file hash across different
  hardware/drivers is NOT promised — the laptop acceptance check
  is same prompt + same seed → identical hash on the same
  machine.

## Gate 8 — §Wan-decision: diffusers WanPipeline (not native Wan code, not ComfyUI)

**Decision (written Dec 2, 2026, before any Gate 8 code): use
diffusers `WanPipeline` (`Wan-AI/Wan2.1-T2V-1.3B-Diffusers`,
bf16, `enable_model_cpu_offload()`) in
`backend/utils/local_video.py`. No native Wan repo checkout, no
ComfyUI server.**

**Why — same stack as Gate 5, not fashion:**

1. **One stack, one venv.** diffusers 0.43.0 + torch 2.9.1+cu128
   are already pinned in `backend/requirements-gpu.txt` (Gate 1)
   for the SDXL/Wan tiers, and diffusers 0.43.0 is ≥ 0.33.1, the
   version that added official `WanPipeline` support. Native Wan
   code would add a second checkout (the Wan-AI/Wan2.1 repo, its
   own dependency set, its own `generate.py` CLI) and ComfyUI
   would add a second server — both for a job that is a single
   function call returning one MP4.
2. **One GPU lifecycle, not two.** The backend already owns it
   (`gpu_scheduler` `Semaphore(1)`, VRAM budget, OOM ladder,
   `gpu_capability`, `model_registry`). A ComfyUI worker would
   duplicate the queue and VRAM accounting in a second process,
   and a failure would split across two logs.
3. **The public seam is the same either way, so the decision is
   reversible for the price of one module.**
   `local_video.py` takes (prompt, size, fps, frames, seed) and
   returns a file path. The Asset Router, the render worker, and
   the tests only ever see that seam. If a later measurement
   finds a concrete need the diffusers pipeline cannot meet, the
   swap is contained in this one file.
4. **Failure modes stay in-process and visible.** A diffusers
   exception is caught by the router and falls back to the
   motion-plate proposal with the reason recorded; a ComfyUI
   failure could equally be a dead server, a timed-out HTTP call,
   or a workflow error — three more ways to be down.

**The honest flag — 11 GB vs 8.19 GB (plan §5, Appendix A3,
neither number wins until measured):** the HF diffusers docs
example for this model says it "requires 11GB VRAM" — which
EXCEEDS the OMEN's 8 GB card — so the diffusers path runs ONLY
with CPU offload (`enable_model_cpu_offload()`), and offload
makes it slower. The upstream Wan repo claims 8.19 GB, but that
number comes from the native-code path (b), not diffusers. The
two numbers come from different paths (diffusers bf16 + offload
vs native code) and different measurement conditions; neither is
adopted here as the budget. The micro-benchmark (Gate 9 input,
procedure in the Gate 8 section below) measures the diffusers
path on the laptop first, and the kill condition decides.

**Fallback order (tried in this order, on the laptop, with the
numbers recorded for each):**

1. **(a) diffusers `WanPipeline` + CPU offload** — the default
   above. If the micro-benchmark passes (one 5 s clip ≤ 10 min,
   no unfixable OOM), the tier is adopted on this path and the
   other paths are never tried.
2. **(b) Native Wan code** (Wan-AI/Wan2.1 repo,
   `generate.py --task t2v-1.3B --size 832*480`) — tried ONLY if
   (a) is unusable (kill condition fires on the diffusers path).
   This is the path the 8.19 GB claim comes from; if it passes
   the same ≤ 10 min bar, the wrapper is re-pointed at it (the
   seam stays the same) and the note is updated with the numbers.
3. **(c) ComfyUI API worker** — the laptop plan's path. Tried
   ONLY if both (a) and (b) are unusable. If (c) also fails the
   bar, the kill condition fires and Phase 3 re-scopes (below).

**fp8 T5 variant — UNVERIFIED, not a download basis.** The plan
says a fp8 T5 variant exists in the ComfyUI ecosystem and would
cut the total substantially, but its exact size is UNVERIFIED.
No download decision is based on it. The number the approver
works from is the official repo total **~17.6 GB** (DiT 5.68 GB
+ T5-XXL text encoder ~11 GB bf16 + VAE; plan §5 M6). If the
laptop run verifies an fp8 T5 size, it is recorded here with the
source before any decision uses it.

**Kill condition (agreed BEFORE the runs — plan §4 Gate 8 /
§6.5, verbatim):** one 5s clip > 10 min OR any OOM that
offload/tiling cannot fix → **RE-SCOPE**: Wan drops out of
Phase 3, the Asset Router loses the `local-video` tier (code
kept, tier disabled in the registry), Phase 3 = images +
upscaling only, and the engine still works (stock + local images
+ motion plates cover most beats). The delivery report records
the kill-condition evidence (times, VRAM, OOM logs). A re-scope
is a decision, not a failure. On this VM the kill condition is
UNEVALUATED — PENDING, laptop-only (see the Gate 8 section
below).

**Recorded deviation from the plan's letter (video upscale).**
The plan's Gate 8 table says the 480p clip goes to 1080×1920
"via ffmpeg lanczos (+ Real-ESRGAN if Gate 6 adopted)". The
Gate 6 seam (`utils.local_upscale.upscale_plate`) is an
IMAGE-plate seam — it takes one PIL image. Per-frame Real-ESRGAN
on a 5 s × 16 fps clip would mean running the tiled model on
~80 frames; at the Gate 6 bar of < 30 s/image that is up to
~40 min per clip, which would itself trip the kill condition.
So the video path upscales with ffmpeg lanczos unconditionally
(`local_video.upscale_clip_lanczos`, the video analogue of
`upscale_plate_lanczos` — same lanczos filter, same 1080×1920
target, no duplicated logic in the render worker), and the
Gate 6 adoption flag does not change video upscaling. The
lanczos video upscale is the live path either way; if a
per-frame video upscaler is ever wanted, it is a new gate, not
a flag flip.

**Dormant-flag design (two keys, both must turn — the Gate 6/7
pattern).** The router attempts local-video ONLY when
`wan_enabled()` is true, i.e. BOTH `WAN_ENABLED=1` (env, default
`0`) AND the registry record `wan-2.1-t2v-1.3b` has
`adopted: true` in `backend/models.local.yaml` (currently
`false`). Either one alone keeps the tier dormant. The kill
condition is enforced in code, not just in the note:
`local_video.evaluate_kill_condition()` disables the tier
(sets the in-process kill flag, logged) when a generation
exceeds 10 min or raises an unfixable OOM, and the router then
routes the scene to the next tier.

**Implementation shape (the seam, decided here):**

- Lazy load — never at import; the backend boots with no model
  and no diffusers/torch installed.
- Official diffusers repo (`Wan-AI/Wan2.1-T2V-1.3B-Diffusers`),
  bf16, `local_files_only=True`, never a silent download; absent
  model refuses naming the approved M6 download command.
- 832×480, 5 s, 16 fps, 33 frames; VAE in fp16;
  `enable_model_cpu_offload()` (the 8 GB card is the default
  path there); output MP4 via `export_to_video`; one clip at a
  time (the Gate 1 scheduler enforces it).
- Seed via `torch.Generator`, deterministic from prompt + scene
  idx (sha256 → int) unless passed explicitly; recorded in the
  filename (`wan_<idx>_<seed>.mp4`) AND in `job_events`, like
  Gate 5.
- Router tier order once adopted: stock → local-image →
  local-video → motion-plate → cloud-hero. Local-video is
  attempted only when the GPU is available, the model is
  installed, the tier is adopted, the scene is short (≤ 5 s —
  longer scenes are split or stay stock), and the run is not
  dry-run. A failed or refused generation falls back to the
  motion-plate proposal with the reason recorded — never a silent
  substitution.

## Fallbacks (the explicit-fallback rule)

Every GPU tier degrades to the current CPU/stock path when the GPU
is absent or out of memory — a fallback is **logged with its
reason, never silent**. An unmatched scene is a decision the user
sees and approves, or a visible failure — never a silent
substitution. Cloud fallback is off by default
(`ALLOW_CLOUD_FALLBACK=0`); it needs an approved cloud job AND the
env flag.

## VRAM budget (one model at a time, enforced by the scheduler)

| Tier | VRAM |
|---|---|
| faster-whisper small | ~1 GB |
| SDXL | ~4–5.5 GB |
| Real-ESRGAN (tiled) | < 4 GB |
| Kokoro | ~0.5 GB |
| Wan 2.1 1.3B | 8.19 GB claimed (native) / 11 GB (diffusers docs) — **documented exception** to the 7168 MB cap: runs alone, CPU offload for T5/VAE, micro-benchmark decides |

`GPU_MAX_VRAM_MB=7168` is the budget for the SDXL-era tiers (800 MB
headroom on the 8 GB card). Nothing runs concurrently with a heavy
job — the scheduler's `Semaphore(1)` is the enforcement.

## Environment variables (Appendix C)

| Var | Default | Meaning |
|---|---|---|
| `LOCAL_GPU_ENABLED` | `auto` | `auto` (use GPU when present) / `off` (force CPU) / `on` (fail loudly if no GPU; benchmark runs only) |
| `GPU_MAX_VRAM_MB` | `7168` | VRAM budget for SDXL-era tiers; Wan is the documented exception |
| `GPU_MAX_CONCURRENT_JOBS` | `1` | Heavy jobs run one at a time |
| `ALLOW_CLOUD_FALLBACK` | `0` | Cloud fallback off by default; `1` only with an approved cloud job |
| `LOCAL_MODEL_ALLOW_DOWNLOAD` | `0` | Model downloads need explicit approval with the size shown first |
| `VIDEO_ENCODER` | `auto` | `auto` (NVENC when available) / `cpu` (force libx264) |
| `WHISPER_MODEL_DIR` | `C:\AI\models\whisper` (laptop) | Where faster-whisper weights live; absent file = refusal, never a silent download (Gate 3) |
| `REALESRGAN_ENABLED` | `0` | Gate 6; `1` ONLY after the bar passes AND the registry record is `adopted: true` — either alone keeps lanczos |
| `KOKORO_ENABLED` / `KOKORO_VOICE` | `0` / `af_heart` | Gate 7; off until adopted |

## Model paths (laptop)

Models live in `C:\AI\models` on the laptop, never in git. Full set
(M1–M8) is ~26 GB — see `backend/models.local.yaml` for the
per-model record (size, license, download command, gate). Each line
is individually approvable; M4/M5/M6 download only if their gate's
condition is met. `LOCAL_MODEL_ALLOW_DOWNLOAD=0` by default.

## Render slot (GPU-aware)

`utils/render_guard.py`: a GPU job reserves the GPU (via
`gpu_scheduler`) as well as the render slot, so a GPU job and a CPU
job can never run concurrently. A second job — GPU or CPU — still
gets 429 + `Retry-After: 60`. Default stays 1 concurrent render.

**Render lockfile + TMPDIR discipline (Phase 4, Gate 2):** the same
one-render-at-a-time rule extends to Remotion renders, which run
headless Chromium + ffmpeg and OOM each other on 16 GB RAM just as
easily. `scripts/render_remotion_segment.ps1` is the single command
that renders one segment: it holds a lockfile for the whole render
(a second render finding it REFUSES with the holder named) and sets
TMPDIR/TEMP/TMP to the workspace temp dir for the child process,
never system `/tmp`. Full note: `docs/PHASE4_RELIABILITY.md`.

## How to add a tier

1. Add the model to `backend/models.local.yaml` (size, VRAM, license,
   approved download command) and the library to
   `backend/requirements-gpu.txt` (pinned, verified version).
2. Write `backend/utils/local_<tier>.py` with a lazy load (never at
   import — the backend boots without the model), a `require_model()`
   refusal when the file is absent, and seed recording in the
   filename + `job_events` where generation is seeded.
3. Add the tier to the Asset Router order (stock → … → motion-plate
   → cloud-hero) with an explicit fallback to the next tier, logged.
4. Route heavy work through `gpu_scheduler.run_heavy_job()` (VRAM
   request in MB, CPU fallback, cloud only when approved).
5. Add tests: tier order, absent-model refusal naming the download
   command, OOM → fallback path, determinism check on the laptop.
6. If the module imports torch/diffusers, add its filename to
   `PHASE3_GPU_ALLOWLIST` in `backend/tests/test_phase2_no_gpu.py`
   (the allowlist test asserts the exact list — widening it is a
   reviewed change) and keep the import lazy.

## What Gate 1 deliberately did NOT change

- `/generate-hooks` (`backend/routes/free.py`) and
  `POST /video/generate-from-preview` (`backend/routes/generate.py`):
  both stay **LEAVE-AS-IS** (plan §12 defaults — the user chose
  "start building now" without answering those decisions).
  `/generate-hooks` stays a standalone user-initiated paid Claude
  call, documented as deliberately ungated. The Runway preview path
  stays as Phase 2 left it: non-stock scenes 410, stock path live.
- No routing change, no TTS chain change, no encoder change — those
  land with their tiers in Gates 3–8.

## Gate 3 micro-benchmark — procedure for Gate 9 (LAPTOP-ONLY)

Pass bars (plan §6): transcribe < 30 s for 30 s audio, VRAM < 1.5 GB.
Nothing below was measured on this VM (no CUDA); run it verbatim on
the laptop and record the numbers in the Gate 9 benchmark report.

**Fixture audio** (exact file): `backend/assets/voice_cache/voice_free_5c6c65d89d62dc0f.wav`
— 32.37 s Edge TTS output (`en-US-GuyNeural`, the free-TTS cache
file from the L2 runs; git-ignored, so re-use it on the laptop if it
is present after the L1–L3 runs). If it is absent, synthesize an
equivalent ~30 s narration first and record the path used:

```powershell
cd backend
.\venv-gpu\Scripts\python.exe -c "from utils.edge_tts import generate_edge_tts_sync; generate_edge_tts_sync('Can you pass the chair stand test? Stand up from a chair five times, as fast as you can, without using your hands. Your legs carry you everywhere. This simple test predicts how long you will stay independent.', 'assets\voice_cache\whisper_bench_30s.mp3')"
```

**Transcribe + time (GPU venv, repo root `backend/`):**

```powershell
cd backend
.\venv-gpu\Scripts\python.exe -c "import time; from utils.caption_generator import _whisper_word_timings, _resolve_whisper_config; print(_resolve_whisper_config()); t=time.time(); w=_whisper_word_timings(r'assets\voice_cache\voice_free_5c6c65d89d62dc0f.wav'); print(f'transcribe_s={time.time()-t:.1f} words={len(w)}')"
```

**VRAM:** in a second PowerShell window during the run, sample every
2 s (`nvidia-smi --query-gpu=memory.used --format=csv,noheader`)
and record the peak; or use the Gate 9 `sample_vram.py` harness when
it lands. Faster-whisper runs alone here (no other model resident).

**float16 vs int8 on CUDA (the deferred in-gate measurement):**
run the same fixture twice through the loader with an explicit
compute type and compare transcribe time at equal word-timing
accuracy (same word count/order, per-word starts within 0.15 s):

```powershell
cd backend
.\venv-gpu\Scripts\python.exe -c "import time; from utils.caption_generator import _get_faster_whisper_model; m=_get_faster_whisper_model('small','cuda','float16'); t=time.time(); s,_=m.transcribe(r'assets\voice_cache\voice_free_5c6c65d89d62dc0f.wav', word_timestamps=True); print(f'float16 transcribe_s={time.time()-t:.1f}')"
.\venv-gpu\Scripts\python.exe -c "import time; from utils.caption_generator import _get_faster_whisper_model; m=_get_faster_whisper_model('small','cuda','int8'); t=time.time(); s,_=m.transcribe(r'assets\voice_cache\voice_free_5c6c65d89d62dc0f.wav', word_timestamps=True); print(f'int8 transcribe_s={time.time()-t:.1f}')"
```

(Time the `transcribe` call only — the single-slot model cache
reloads on a compute-type change, so load time is not comparable.
Pick the faster at equal accuracy; record the winner and both times
in the Gate 9 report. If `int8` wins, the `float16` default in
`caption_generator.py` changes then, with the numbers as evidence.)

**Also still to verify on the laptop:** real base-vs-small parity
(same fixture, CPU `base` vs GPU `small`: word count/order
identical, per-word starts within 0.15 s) — the VM parity test
mocks the small side because the `small` weights are absent here.

## Gate 5 micro-benchmark — procedure for Gate 9 (LAPTOP-ONLY)

Pass bars (plan §6): **< 90 s/image, VRAM < 6 GB** (1 prompt,
1024×1024, 20 steps). Nothing below was measured on this VM (no
CUDA, no diffusers, no model file); run it verbatim on the laptop
and record the numbers in the Gate 9 benchmark report.

**Prompt + seed (exact — Gate 9 repeats these):**

- Prompt: `a fit older adult standing up from a chair in a bright
  living room, natural light, photorealistic, full body`
- Negative prompt: the wrapper default (`blurry, low quality,
  distorted, deformed, watermark, text, logo, extra fingers, bad
  anatomy`) — pass none, so the default is what is measured.
- Seed: `20261202` (explicit, so the run is repeatable);
  `scene_idx=0`, `run_id='bench-sdxl'`.
- Expected output:
  `backend\generated_videos\bench-sdxl\sdxl_0_20261202.png`
  (1024×1024 PNG).

**Prerequisite (do first, record the result):** the M3 model file
is present — `C:\AI\models\sdxl\sd_xl_base_1.0.safetensors`
(6.94 GB, allowlist file only). If it is absent, the wrapper
refuses naming the approved download command; that refusal is
itself the first thing to verify (run the command below with the
file moved aside, confirm the refusal names
`huggingface-cli download stabilityai/stable-diffusion-xl-base-1.0
sd_xl_base_1.0.safetensors`, then restore the file).

**Generate + time (GPU venv, repo root `backend/`):**

```powershell
cd backend
.\venv-gpu\Scripts\python.exe -c "import time; from utils.local_image import generate_image; t=time.time(); p=generate_image('a fit older adult standing up from a chair in a bright living room, natural light, photorealistic, full body', scene_idx=0, seed=20261202, run_id='bench-sdxl'); print(f'gen_s={time.time()-t:.1f} path={p}')"
```

(Time the `generate_image` call — the first run includes the
pipeline load; run it twice and record BOTH times, using the
second (warm) run against the < 90 s bar. Record the log lines
too: whether the fp8 UNet cast succeeded and whether CPU offload
was enabled — both are in the `[LOCAL_IMAGE]` log.)

**VRAM:** in a second PowerShell window during the run, sample
every 2 s (`nvidia-smi --query-gpu=memory.used --format=csv,noheader`)
and record the peak; or use the Gate 9 `sample_vram.py` harness
when it lands. SDXL runs alone here (no other model resident).
The peak must be < 6 GB.

**Determinism check (laptop acceptance item, same machine):**
run the exact command above a second time into a different
`run_id` (`bench-sdxl-2`), then compare file hashes:

```powershell
(Get-FileHash generated_videos\bench-sdxl\sdxl_0_20261202.png).Hash
(Get-FileHash generated_videos\bench-sdxl-2\sdxl_0_20261202.png).Hash
```

Identical hashes = pass (same prompt + same seed → identical file
on the same machine). Different hashes are NOT a VM-test failure
— record them with the GPU/driver/diffusers versions; determinism
is same-machine only and GPU kernels are not guaranteed
bit-identical across runs. If the hashes differ, note it in the
Gate 9 report and do NOT present the seed as a bit-exact guarantee.

**Also verify through the real code paths (same laptop session):**
1. Route a live (non-dry-run) plan with a stock-miss scene and
   confirm the scene routes to `local-image` with `asset_status`
   `matched`, `asset_ref` the PNG path, and a `job_events` row
   (`stage=asset-router`, `status=local-image`) naming the seed.
2. Render a shot plan containing that scene end-to-end and confirm
   the plan is `done`, the output is 1080×1920 with audio, and a
   second `job_events` row records the plate at render time.
3. Confirm the cap rule live: a plan with 2 motion-plate scenes +
   2 local-image scenes shows NO cap warning.

**If the pass bar fails:** record the numbers (gen time, peak
VRAM, which step was slow — load vs denoise) — a miss does not
silently widen the bar. Options then are fewer steps (15), a
smaller size, or dropping the fp8 cast; the Gate 9 report decides
with the numbers.

## Gate 6 — Real-ESRGAN (conditional, DORMANT) + bar and micro-benchmark procedures (LAPTOP-ONLY)

**Status Dec 2, 2026: DORMANT — code + tests landed on this VM,
decision PENDING, lanczos is the live path.** Nothing below was
measured on this VM (no CUDA, no realesrgan, no model file, and
SDXL cannot generate plates here). Run it verbatim on the laptop
and record the numbers + the bar result in the Gate 9 benchmark
report and the Phase 3 delivery report.

**The bar (agreed BEFORE the work, not after — plan §4 Gate 6,
verbatim):** "Side-by-side phone test on 3 plates (SDXL 1024×1024
→ 1080×1920): Real-ESRGAN vs ffmpeg lanczos, same source, same
phone, phone-frame overlay on. Real-ESRGAN wins on **≥ 2 of 3**
(visible detail, no shimmer, no artifacts). If it does not win,
the gate is SKIPPED, the tier is not wired in, and the delivery
report records the bar result."

**Recorded deviation from the plan's letter.** The plan says the
files are created "only if the bar is met". The bar can only run
on the laptop, so Gate 6 on this VM built the tier code + tests
(structure-verified, mocked model) and left it DORMANT behind an
explicit adoption flag that defaults OFF — the code exists but is
not adopted and cannot run until the bar passes on the laptop.
This is deliberate and recorded, not silent: the live path is
unchanged (lanczos), and the decision is PENDING, not adopted.

**Dormant-flag design (two keys, both must turn).** The render
worker upscales through `utils.local_upscale.upscale_plate`, which
runs Real-ESRGAN ONLY when `upscale_enabled()` is true, i.e. BOTH
`REALESRGAN_ENABLED=1` (env, default `0`) AND the registry record
`realesrgan-x4plus` has `adopted: true` in
`backend/models.local.yaml` (currently `false`). Either one alone
keeps lanczos. With the tier enabled and the model file absent,
the worker refuses naming the approved M4 download command —
never a silent lanczos substitution.

**The 3 bar plates (exact — the fixture is also
`GATE6_BAR` in `backend/utils/local_upscale.py`):**

| Plate | Prompt | Seed | `run_id` |
|---|---|---|---|
| plate-1 | `a fit older adult standing up from a chair in a bright living room, natural light, photorealistic, full body` | `20261202` | `bench-sdxl` |
| plate-2 | `close-up of weathered hands gripping a wooden chair arm, warm afternoon light, photorealistic, detailed skin texture` | `20261203` | `bench-esrgan-2` |
| plate-3 | `an older adult walking down a bright hallway toward the camera, photorealistic, full body, natural light` | `20261204` | `bench-esrgan-3` |

Plate 1 is the Gate 5 benchmark plate (same prompt + seed).
Plate 2 is detail-dense (hands + skin texture — where an upscaler
earns its keep or invents artifacts). Plate 3 is a full-body
walking shot (where shimmer on edges would show).

**Prerequisite (do first, record the result):** the M4 file is
present — `C:\AI\models\realesrgan\RealESRGAN_x4plus.pth`
(67 MB). Reading note on the plan's "download only on a win":
the 67 MB download is the bar's INPUT — the bar cannot run
without the model — so the download happens to RUN the bar; what
is win-gated is ADOPTION (flag + registry), not the download.
With the file moved aside, `upscale_with_realesrgan` must refuse
naming `huggingface-cli download amd/realesrgan-x4plus
RealESRGAN_x4plus.pth`; then restore the file.

**Bar procedure (same laptop session):**

1. Generate the 3 plates with SDXL (Gate 5 procedure — same
   prompt + seed + `run_id` per plate above). Each lands as
   `backend\generated_videos\<run_id>\sdxl_<idx>_<seed>.png`
   (1024×1024).
2. For each plate, produce BOTH 1080×1920 versions through the
   module seam (NOT by flipping the live flag early — the flag
   flips only after a win):
   ```powershell
   cd backend
   .\venv-gpu\Scripts\python.exe -c "from utils.local_upscale import upscale_plate_lanczos; from pathlib import Path; upscale_plate_lanczos(Path(r'generated_videos\bench-sdxl\sdxl_0_20261202.png'), Path(r'generated_videos\bench-esrgan\sdxl_0_lanczos.png'))"
   .\venv-gpu\Scripts\python.exe -c "from utils.local_upscale import upscale_with_realesrgan; from pathlib import Path; print(upscale_with_realesrgan(Path(r'generated_videos\bench-sdxl\sdxl_0_20261202.png'), Path(r'generated_videos\bench-esrgan\sdxl_0_realesrgan.png')))"
   ```
   (Repeat for plates 2 and 3 with their paths; the second call
   loads the real model and prints the method — record it.)
3. Phone test: same phone, phone-frame overlay on, the two
   versions of each plate side by side. Judge each plate on
   visible detail, shimmer, artifacts. Record the winner per
   plate (`realesrgan` / `lanczos` / `tie`) + notes + phone model
   + date in `GATE6_BAR` and in the Gate 9 report.
4. **Decision:** Real-ESRGAN wins ≥ 2 of 3 → ADOPTED: flip
   `adopted: true` on `realesrgan-x4plus` in
   `backend/models.local.yaml`, set `REALESRGAN_ENABLED=1` in the
   laptop `.env`, and re-render one shot plan with a local-image
   scene end-to-end to confirm the live path uses it (the render
   log prints `upscale=realesrgan`). Otherwise → SKIPPED: the
   tier stays dormant, the flag stays `0`, `adopted` stays
   `false`, and the delivery report records the bar result
   (which plates, why). No silent adoption, no silent drop.

**Micro-benchmark (Gate 9 input — same session, plate 1):**
pass bars (plan §6): **< 30 s/image, VRAM < 4 GB**
(1024×1024 → 1080×1920, tiled). Nothing was measured on this VM;
run it verbatim and record the numbers in the Gate 9 report.

```powershell
cd backend
.\venv-gpu\Scripts\python.exe -c "import time; from utils.local_upscale import upscale_with_realesrgan; from pathlib import Path; t=time.time(); p,m=upscale_with_realesrgan(Path(r'generated_videos\bench-sdxl\sdxl_0_20261202.png'), Path(r'generated_videos\bench-esrgan\bench_1.png')); print(f'upscale_s={time.time()-t:.1f} method={m} path={p}')"
```

(Time the `upscale_with_realesrgan` call — the first run includes
the model load; run it twice and record BOTH times, using the
second (warm) run against the < 30 s bar. Record the log lines
too: which tile size succeeded and whether the OOM ladder fired —
both are in the `[LOCAL_UPSCALE]` log.)

**VRAM:** in a second PowerShell window during the run, sample
every 2 s (`nvidia-smi --query-gpu=memory.used
--format=csv,noheader`) and record the peak; or use the Gate 9
`sample_vram.py` harness when it lands. Real-ESRGAN runs alone
here (no other model resident). The peak must be < 4 GB.

**If the pass bar fails:** record the numbers (upscale time, peak
VRAM, which tile size the ladder settled on) — a miss does not
silently widen the bar. Options then are a smaller tile (256) or
accepting lanczos; the Gate 9 report decides with the numbers.
A micro-benchmark miss does not by itself fail the bar — the bar
is the visual test — but both numbers go in the report.

## Gate 7 — Kokoro TTS (conditional, DORMANT) + comparison and micro-benchmark procedures (LAPTOP-ONLY)

**Status Dec 2, 2026: DORMANT — code + tests landed on this VM,
decision PENDING, Edge TTS is the live default.** Nothing below was
measured on this VM (no kokoro, no torch, no model file, and no
audio was synthesized). Run it verbatim on the laptop and record
the scores + the numbers in the Gate 9 benchmark report and the
Phase 3 delivery report.

**The comparison protocol (agreed BEFORE anyone listens — plan
§4 Gate 7, verbatim):** "Same 300-char BodyTruth script,
synthesized three ways: Edge TTS (`en-US-GuyNeural`, the current
default) vs Kokoro `af_heart` vs Kokoro best alternate voice
(chosen in-gate from the 54 voices, American-accent, energetic
sports-broadcast delivery — the standing voice rule). Blind phone
listen: order randomized, labels hidden, the user scores each on
naturalness 1–5, clarity 1–5, energy/fit 1–5. **Kokoro is adopted
ONLY if it ties or beats Edge on total AND the user picks it
blind.** If it loses, the gate ends in "not adopted", Edge stays
the default, and the report records the scores."

**Recorded deviation from the plan's letter.** The plan says the
model downloads "only on a win". The download is the
comparison's INPUT — the blind listen cannot run without the
model — so the download happens to RUN the comparison; what is
win-gated is ADOPTION (env flag + registry), not the download.
Same shape as the Gate 6 deviation, recorded here, not silently.

**Package decision: `kokoro` (torch-based), NOT `kokoro-onnx`.**
Reason: torch 2.9.1+cu128 is already present for the SDXL/Wan
tiers and `kokoro==0.9.4` is already pinned in
`backend/requirements-gpu.txt` (Gate 1) — the ONNX build would add
a second TTS runtime to install, pin, and keep in sync for a model
that runs in ~0.5 GB either way, and it would split the voice
behaviour (ONNX vs torch pipelines can differ) from the comparison
the user actually listens to. Reconsider only if the laptop
micro-benchmark shows the torch pipeline missing the < 2×
real-time bar while ONNX would meet it.

**Dormant-flag design (three keys, all must turn).** The voice
chain tries Kokoro ONLY when `kokoro_available()` is true, i.e.
ALL THREE: `KOKORO_ENABLED=1` (env, default `0`) AND the registry
record `kokoro-82m` has `adopted: true` in
`backend/models.local.yaml` (currently `false`) AND the model file
is installed (registry `installed`). Any one missing keeps Edge
first. With the tier enabled and the model absent, the wrapper
refuses naming the approved M5 download command — the voice
chain logs it and falls through to Edge, never a silent
substitution, never a download.

**The voices (chosen in-gate, from the 54).** `af_heart` — the
flagship American female voice, the default (`KOKORO_VOICE`).
`am_adam` — the best alternate: American male, the closest
register to an energetic sports-broadcast delivery (the standing
voice rule). `af_bella` — second alternate, downloaded as a spare
American female voice if `af_heart` misfires on the script.
Chosen from the published voice list by accent + register, NOT
by listening — the blind listen is the decider, and the laptop
run may substitute a different alternate (record it in
`GATE7_COMPARISON` if it does). Only these three voice files are
ever downloaded, not all 54 (~0.1 MB each).

**The comparison script (exact — the fixture is also
`GATE7_COMPARISON` in `backend/utils/local_tts.py`):** 300 chars,
56 words — do not reword it (rewording breaks comparability
between the three takes, and between the comparison and the
Gate 9 micro-benchmark, which uses the same text):

> Can you pass this test? Stand up from a chair ten times in
> thirty seconds — no hands, never stopping. People in the top
> fifth lived forty-five percent longer in a study of thirteen
> thousand adults. Try it now, count each rep, and comment your
> number below. Start with one a day. No gym, no equipment.

**Prerequisite (do first, record the result):** the M5 file is
present — `C:\AI\models\kokoro\kokoro-v1_0.pth` (327 MB) — plus
the three voice files (`C:\AI\models\kokoro\voices\af_heart.pt`,
`am_adam.pt`, `af_bella.pt`, ~0.1 MB each). Commands:

```powershell
huggingface-cli download hexgrad/Kokoro-82M kokoro-v1_0.pth --local-dir C:\AI\models\kokoro
huggingface-cli download hexgrad/Kokoro-82M voices/af_heart.pt --local-dir C:\AI\models\kokoro\voices
huggingface-cli download hexgrad/Kokoro-82M voices/am_adam.pt --local-dir C:\AI\models\kokoro\voices
huggingface-cli download hexgrad/Kokoro-82M voices/af_bella.pt --local-dir C:\AI\models\kokoro\voices
```

Also install espeak-ng on the laptop first (Kokoro uses it for
the English out-of-distribution fallback). With the model file
moved aside, `synthesize_kokoro` must refuse naming the M5
command; then restore the file. **Local-file note (verify on the
laptop):** `KPipeline` resolves weights/voices through
huggingface_hub, not from a path passed to the constructor — the
loader passes `model_filename` when the installed kokoro accepts
it and logs which path was taken. Confirm whether the pipeline
picks the weights up from the HF cache or needs `HF_HUB_CACHE`
pointed at `C:\AI\models`, and record the outcome in the Gate 7
laptop notes before any adoption decision.

**Comparison procedure (same laptop session):**

1. Save the script verbatim from the module constant (never
   retype it — a retype breaks comparability), then synthesize
   the three takes through the module seam (NOT by flipping the
   live flag early — the flag flips only after a win):
   ```powershell
   cd backend
   .\venv-gpu\Scripts\python.exe -c "from utils.local_tts import COMPARISON_SCRIPT; from pathlib import Path; p=Path(r'generated_videos\bench-kokoro\script.txt'); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(COMPARISON_SCRIPT, encoding='utf-8'); print(f'script_chars={len(COMPARISON_SCRIPT)}')"
   .\venv-gpu\Scripts\python.exe -c "from utils.edge_tts import generate_edge_tts_sync; from pathlib import Path; generate_edge_tts_sync(Path(r'generated_videos\bench-kokoro\script.txt').read_text(encoding='utf-8'), r'generated_videos\bench-kokoro\take-edge.mp3')"
   .\venv-gpu\Scripts\python.exe -c "from utils.local_tts import synthesize_kokoro; from pathlib import Path; print(synthesize_kokoro(Path(r'generated_videos\bench-kokoro\script.txt').read_text(encoding='utf-8'), r'generated_videos\bench-kokoro\take-kokoro-heart.wav', voice='af_heart'))"
   .\venv-gpu\Scripts\python.exe -c "from utils.local_tts import synthesize_kokoro; from pathlib import Path; print(synthesize_kokoro(Path(r'generated_videos\bench-kokoro\script.txt').read_text(encoding='utf-8'), r'generated_videos\bench-kokoro\take-kokoro-adam.wav', voice='am_adam'))"
   ```
   (The Edge take is an MP3 from the production
   `generate_edge_tts_sync()`; the Kokoro takes are WAVs from
   `synthesize_kokoro` — convert the Edge MP3 to WAV with ffmpeg
   before the listen so all three files play identically, and
   record the synth time printed for each Kokoro take.)
2. Blind listen: randomize the order, hide the labels (rename
   the files to `take-A.wav` / `take-B.wav` / `take-C.wav` and
   keep the mapping sealed until after scoring), play on the
   phone. The user scores each take on naturalness 1–5, clarity
   1–5, energy/fit 1–5. Record the scores + the blind order +
   the user's pick + phone model + date in `GATE7_COMPARISON`
   and in the Gate 9 report.
3. **Decision:** a Kokoro take ties or beats Edge on total AND
   the user picks it blind → ADOPTED: flip `adopted: true` on
   `kokoro-82m` in `backend/models.local.yaml`, set
   `KOKORO_ENABLED=1` and `KOKORO_VOICE=<winning voice>` in the
   laptop `.env`, and re-render one shot plan end-to-end to
   confirm the live path uses it (the render log prints
   `[TTS] Kokoro audio saved`). Otherwise → NOT ADOPTED: Edge
   stays the default, the flag stays `0`, `adopted` stays
   `false`, and the delivery report records the scores (which
   take won, by how much, and the user's pick). No silent
   adoption, no silent drop.

**Micro-benchmark (Gate 9 input — same session, same script):**
pass bar (plan §6): **synth time < 2× real-time** (300-char
script). Nothing was measured on this VM; run it verbatim and
record the numbers in the Gate 9 report.

```powershell
cd backend
.\venv-gpu\Scripts\python.exe -c "import time; from utils.local_tts import synthesize_kokoro; from pathlib import Path; t=time.time(); r=synthesize_kokoro(Path(r'generated_videos\bench-kokoro\script.txt').read_text(encoding='utf-8'), r'generated_videos\bench-kokoro\bench.wav', voice='af_heart'); print(f\"synth_s={time.time()-t:.1f} duration_s={r['duration_s']} synth_time_s={r['synth_time_s']}\")"
```

(Time the `synthesize_kokoro` call — the first run includes the
pipeline load; run it twice and record BOTH times, using the
second (warm) run against the < 2× real-time bar. `synth_time_s`
in the returned dict is the pure synthesis time; the wall time
around the call includes the load — record both. Also record
peak RAM: sample the Python process working set every 2 s in a
second window, or use the Gate 9 `sample_vram.py` harness when
it lands — Kokoro runs on CPU or ~0.5 GB VRAM, so RAM is the
number that matters.)

**Kokoro WPM (same session, after the comparison):** run the
calibration corpus against Kokoro audio so the planner gets a
second measured constant set:

```powershell
cd backend
.\venv-gpu\Scripts\python.exe scripts/calibrate_tts.py --provider kokoro --kokoro-voice af_heart
```

This rewrites ONLY the `BEGIN/END KOKORO GENERATED CONSTANTS`
block in `backend/utils/tts_calibration.py` (the Edge constants
are never touched by a Kokoro run). Verify the rewrite with
`git diff backend/utils/tts_calibration.py` — only the Kokoro
block changes, `KOKORO_MEASURED` becomes `True`, and the
provenance names the date, voice, and kokoro version. The Edge
constants are NOT touched here — Edge calibration is the L3
prerequisite, separate.

**Cache note (Gate 7 fix, verified in code).** The free-TTS cache
was write-only (files built, never read). `voice_gen.py` now
reads it before every synthesis, keyed by text hash + provider +
voice. The old shared `voice_free_<hash>.wav` served EVERY free
provider; each provider now has its own file
(`voice_kokoro_<voice>_`, `voice_edge_tts_<voice>_`,
`voice_gtts_`, `voice_pyttsx3_`, plus the existing
`elevenlabs_<voice>_` scheme). Old orphaned `voice_free_` files
are inert (never read). A cache hit returns the file without
re-synthesizing — the laptop run can prove it by calling
`generate_voice` twice with the same text and confirming the
second call makes zero synthesis calls (the tests prove this
with mocks; the live proof is the log line `[TTS] Kokoro cache
hit` / `[TTS] Edge TTS cache hit`).

**If the pass bar fails:** record the numbers (synth time,
audio duration, real-time factor, peak RAM) — a miss does not
silently widen the bar. A micro-benchmark miss does not by
itself fail the comparison (the comparison is the listening
test), but both numbers go in the report, and the package
decision (`kokoro` vs `kokoro-onnx`) is revisited only on a
measured miss, never on speculation.

## Gate 8 — Wan 2.1 1.3B video (experimental, DORMANT) + micro-benchmark procedure (LAPTOP-ONLY)

**Status Dec 2, 2026: DORMANT — code + tests landed on this VM,
decision PENDING, the tier is not adopted.** Nothing below was
measured on this VM (no CUDA, no diffusers/torch, no model
file, and Wan cannot generate clips here). Run it verbatim on
the laptop and record the numbers + the kill-condition evidence
in the Gate 9 benchmark report and the Phase 3 delivery report.

**The kill condition (agreed BEFORE the runs — plan §4 Gate 8 /
§6.5, verbatim):** one 5s clip > 10 min OR any OOM that
offload/tiling cannot fix → **RE-SCOPE**: Wan drops out of
Phase 3, the Asset Router loses the `local-video` tier (code
kept, tier disabled in the registry), Phase 3 = images +
upscaling only, and the engine still works (stock + local images
+ motion plates cover most beats). The delivery report records
the kill-condition evidence (times, VRAM, OOM logs). A re-scope
is a decision, not a failure.

**Dormant-flag design (two keys, both must turn — the Gate 6/7
pattern).** The router attempts local-video ONLY when
`local_video.tier_enabled()` is true, i.e. BOTH `WAN_ENABLED=1`
(env, default `0`) AND the registry record `wan-2.1-t2v-1.3b`
has `adopted: true` in `backend/models.local.yaml` (currently
`false`). Either one alone keeps the tier dormant. The kill
condition is also enforced in code: `local_video.evaluate_kill_condition()`
disables the tier in-process (logged) when a generation exceeds
10 min or raises an unfixable OOM, and the router then routes
the scene to the next tier. The kill result is recorded as the
`GATE8_KILL_CONDITION` fixture in `backend/utils/local_video.py`
(decision `PENDING`); the laptop run fills it in.

**Recorded deviations from the plan's letter.**

1. **Video upscale.** The plan's Gate 8 table says the 480p clip
   goes to 1080×1920 "via ffmpeg lanczos (+ Real-ESRGAN if Gate 6
   adopted)". The Gate 6 seam (`local_upscale.upscale_plate`) is
   an IMAGE-plate seam — it takes one PIL image. Per-frame
   Real-ESRGAN on a 5 s × 16 fps clip would mean running the
   tiled model on ~80 frames; at the Gate 6 bar of < 30 s/image
   that is up to ~40 min per clip, which would itself trip the
   kill condition. So the video path upscales with ffmpeg lanczos
   unconditionally (`local_video.upscale_clip_lanczos`, the video
   analogue of `upscale_plate_lanczos` — same lanczos filter,
   same 1080×1920 target), and the Gate 6 adoption flag does not
   change video upscaling. If a per-frame video upscaler is ever
   wanted, it is a new gate, not a flag flip.
2. **"5s, 16fps, 33 frames" is self-inconsistent.** 33 frames at
   16 fps is 2.06 s of video, not 5 s. 5 s is the SCENE-length
   cap (a Wan clip covers the first ~2 s of a ≤ 5 s scene; the
   assembler holds it to scene length), not the clip length.
   `validate_clip` defaults to the frames-derived length
   (33/16 ≈ 2.06 s); callers validating a fixture of a different
   length pass `duration_s` explicitly. The micro-benchmark
   below still measures "one 5 s clip" in the plan's sense — one
   generation for a ≤ 5 s scene — and records the actual clip
   duration from ffprobe.

**The micro-benchmark prompt + seed (exact — the fixture is also
`BENCH_PROMPT` / `BENCH_SEED` in `backend/utils/local_video.py`):**

> an older adult standing up from a chair in a bright living
> room, natural light, photorealistic, full body, smooth motion

Seed `20261202`, `scene_idx=0`, `run_id='bench-wan'`. Expected
output: `backend\generated_videos\bench-wan\wan_0_20261202.mp4`
(832×480 MP4, 33 frames at 16 fps).

**Prerequisite (do first, record the result):** the M6 model is
present — `C:\AI\models\wan\Wan2.1-T2V-1.3B-Diffusers`
(~17.6 GB repo total: DiT 5.68 GB + T5-XXL ~11 GB + VAE).
Command:

```powershell
huggingface-cli download Wan-AI/Wan2.1-T2V-1.3B-Diffusers --local-dir C:\AI\models\wan\Wan2.1-T2V-1.3B-Diffusers
```

Allowlisted files only, never an unlisted snapshot. The fp8 T5
variant is UNVERIFIED — do NOT base any download decision on it;
the ~17.6 GB official total is the number the approver works
from. With the model directory moved aside, `generate_video`
must refuse naming the approved download command above; then
restore the directory. (Same shape as the Gate 6/7 prerequisite
checks.)

**Micro-benchmark procedure (same laptop session):**

1. Generate + time (GPU venv, repo root `backend/`, PowerShell —
   through the module seam, NOT by flipping the live flag early;
   the flag flips only after a pass):
   ```powershell
   cd backend
   .\venv-gpu\Scripts\python.exe -c "import time; from utils.local_video import generate_video; t=time.time(); p=generate_video('an older adult standing up from a chair in a bright living room, natural light, photorealistic, full body, smooth motion', scene_idx=0, seed=20261202, run_id='bench-wan'); print(f'gen_s={time.time()-t:.1f} path={p}')"
   ```
   Run it twice, record BOTH times, use the second (warm) run
   against the ≤ 10 min bar (the first includes the pipeline
   load). Record the log lines too: whether the VAE fp16 cast
   succeeded and that CPU offload was enabled.
2. VRAM: sample `nvidia-smi --query-gpu=memory.used
   --format=csv,noheader` every 2 s in a second window during the
   run (or the Gate 9 `sample_vram.py` harness); record the peak.
   Wan runs alone (nothing else resident) — it is the documented
   exception to the 7168 MB cap (plan §5). Also record the actual
   clip duration from ffprobe (expect ~2.06 s for 33 frames at
   16 fps — see the deviation above, not a failure).
3. Validate the clip through the module seam:
   ```powershell
   .\venv-gpu\Scripts\python.exe -c "from utils.local_video import validate_clip; print(validate_clip(r'generated_videos\bench-wan\wan_0_20261202.mp4'))"
   ```
   It must pass (832×480, frames present, duration within
   ±0.5 s of 33/16 s).
4. Upscale check (same session): upscale the clip to 1080×1920
   through the render seam and ffprobe it:
   ```powershell
   .\venv-gpu\Scripts\python.exe -c "from utils.local_video import upscale_clip_lanczos; from pathlib import Path; print(upscale_clip_lanczos(Path(r'generated_videos\bench-wan\wan_0_20261202.mp4'), Path(r'generated_videos\bench-wan\wan_0_upscaled.mp4')))"
   ```
   The output must be 1080×1920 with frames.

**Decision (record the numbers, then decide — the decision table
in plan §6.5):**

- Warm generation ≤ 10 min AND no unfixable OOM → **ADOPTED**:
  flip `adopted: true` on `wan-2.1-t2v-1.3b` in
  `backend/models.local.yaml`, set `WAN_ENABLED=1` in the laptop
  `.env`, re-render one shot plan end-to-end with a ≤ 5 s
  local-video scene, confirm the log prints
  `[LOCAL_VIDEO] ... -> ...` and the output is 1080×1920 with
  audio. Fill in `GATE8_KILL_CONDITION` (`decision: ADOPTED`,
  `path_tried: diffusers`, gen seconds, peak VRAM, date).
- Warm generation > 10 min OR an unfixable OOM → **DO NOT adopt
  on the diffusers path.** Try the fallbacks IN ORDER, each with
  the same prompt + seed + ≤ 10 min bar, recording the numbers
  per path: (b) native Wan code (`generate.py --task t2v-1.3B
  --size 832*480`), then (c) ComfyUI API worker. If (b) passes,
  the wrapper is re-pointed at it (the seam stays the same) and
  the note is updated; if (c) passes, likewise. If all three
  fail the bar → **RE-SCOPE**: Wan drops out of Phase 3, the
  registry record stays `adopted: false`, Phase 3 = images +
  upscaling only. Fill in `GATE8_KILL_CONDITION`
  (`decision: RE-SCOPED`, each path tried with its numbers, OOM
  logs). A re-scope is a decision, not a failure.

**Also verify through the real code paths (same laptop session,
only after adoption):**

1. Route a live (non-dry-run) plan with a stock-miss,
   image-miss scene of ≤ 5 s and confirm the scene routes to
   `local-video` with `asset_status` `matched`, `asset_ref` the
   MP4 path, and a `job_events` row (`stage=asset-router`,
   `status=local-video`) naming the seed.
2. Render a shot plan containing that scene end-to-end and
   confirm the plan is `done`, the output is 1080×1920 with
   audio, and a second `job_events` row records the clip at
   render time.
3. Confirm the duration cap live: a > 5 s scene is never routed
   to local-video (it stays stock / motion-plate).
4. Confirm the kill path live (only if the benchmark was close):
   with the tier adopted, a forced slow generation disables the
   tier in-process and the next scene routes to the motion-plate
   with the kill named in its reason.

**If the pass bar fails:** record the numbers (gen time, peak
VRAM, load vs denoise split, OOM log) — a miss does not silently
widen the bar. The bar is ≤ 10 min or re-scope; there is no
"11 minutes is close enough".

## Unverified (laptop-only)

- Gate 0 smoke test (S1–S6) is UNVERIFIED — the torch pin
  (`2.9.1+cu128`) is the plan floor, provisional until S4 passes on
  the laptop.
- All GPU behaviour on this VM is the no-GPU path (`available:
  False`); real CUDA, NVENC, SDXL, Wan and benchmark numbers are
  laptop-only (Gates 3–9).
- Gate 3 float16-vs-int8 on CUDA: UNMEASURED here, procedure above.
  Real GPU `small` transcription and real base-vs-small parity:
  UNVERIFIED (the `small` weights — 486 MB — are absent from this
  VM; only tokenizer blobs are cached).
- Gate 6 Real-ESRGAN: DORMANT, bar PENDING (laptop-only phone
  test on the 3 plates in `GATE6_BAR`). No real upscale was run
  here — realesrgan/torch are not installed and the M4 file is
  absent; every upscale in the tests uses an injected fake
  enhancer, and every real file produced here is a PIL fixture
  upscaled by ffmpeg lanczos. First real proof is the procedure
  in the Gate 6 section above.
- Gate 7 Kokoro: DORMANT, comparison PENDING (laptop-only blind
  listen — the user scores the three takes on his phone). No real
  Kokoro audio was synthesized here — kokoro/torch are not
  installed and the M5 file is absent; every synthesis in the
  tests uses an injected fake pipeline, and every wav produced
  here is a silent fixture. First real proof is the procedure
  in the Gate 7 section above.
- Gate 8 Wan: DORMANT, micro-benchmark PENDING (laptop-only —
  one 5 s clip, 832×480, 16 fps, 33 frames; pass bar ≤ 10 min,
  no unfixable OOM). No real Wan clip was generated here —
  diffusers/torch are not installed and the M6 model is absent;
  every generation in the tests uses an injected fake pipeline,
  and every real MP4 produced here is an ffmpeg fixture (testsrc
  / PNG-sequence encode). First real proof is the procedure in
  the Gate 8 section below.
