# ThreadAngle — local setup (Windows laptop)

Run the whole app locally with one script. No Stripe, no paid APIs, no
deploy. The live site is untouched by anything here.

## Prerequisites

- Python 3.12+ on PATH (`python --version`)
- Node.js 20 LTS on PATH (`node --version`)
- ffmpeg on PATH (`ffmpeg -version`)
- Git, repo cloned (branch `feature/batch6-hook-visual`)

The launcher checks all four and stops with a clear error if one is missing.

## First run

```powershell
# 1. Copy the example env files and fill the REQUIRED keys:
copy backend\.env.example backend\.env
copy frontend\.env.example frontend\.env
# 2. Start everything:
powershell -ExecutionPolicy Bypass -File .\scripts\START_THREADANGLE_LAPTOP.ps1
```

Required keys in `backend/.env` (the startup log lists anything missing as
`[WARN]`): `ANTHROPIC_API_KEY`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`,
`JWT_SECRET`, and an SMTP user/password (`SMTP_USER`/`SMTP_PASSWORD`, or the
`ZOHO_*` pair). Everything else has a safe default — see the comments in
`backend/.env.example` (106 variables documented).

**Stripe is intentionally left blank locally.** With no `STRIPE_SECRET_KEY`
set, the backend boots without Stripe and `/api/payments` is disabled (the
startup log says so). Only set Stripe keys on a machine that must serve
payments. The frontend's `VITE_STRIPE_PUBLISHABLE_KEY` stays blank too.

## How to start / stop

- Start: the `.ps1` above. It opens two windows — backend
  (`http://127.0.0.1:8000`, docs at `/docs`) and frontend
  (`https://localhost:5173`, Vite self-signed cert — accept it once).
  The backend runs in local mode (`VIDEO_GENERATION_DRY_RUN=0`,
  `ENABLE_SERVER_VIDEO_RENDERING=1`); the repo defaults stay dry-run/off.
- Stop: `Ctrl+C` in each window, or close the windows.

## Logs

`logs\backend-<timestamp>.log` and `logs\frontend-<timestamp>.log` in the
repo root. The backend log also prints the startup env check and the
`[startup.no_spend]` line showing the effective render/spend flags.

## Recovering from a failed start

| Symptom | Fix |
|---|---|
| `Port 8000/5173 is already in use` | Stop the old backend/frontend window (or the process named in the error) and re-run. |
| `backend\.env not found` warning | Copy `backend\.env.example` to `backend\.env` and fill the REQUIRED keys. |
| `'python' / 'node' / 'ffmpeg' was not found` | Install it, restart PowerShell, re-run. |
| Backend window exits at once | Read its log in `logs\` — the startup env check names the missing key. |
| `venv` broken / deps out of date | Delete `backend\venv` and re-run; the launcher recreates it and reinstalls `requirements.txt`. |
| Frontend shows a blank page / API errors | Check `frontend\.env` has `VITE_API_URL=http://127.0.0.1:8000`, then restart the frontend window (Vite reads `.env` at startup). |

## Phase 2 — creative endpoints (no new env vars)

Phase 2 adds the creative-intelligence API under `/api/creative`
(full guide: `docs/PHASE2_CREATIVE.md`): topic → hooks → script →
shot plan → approve → render. The flow is in the Dashboard
(creative-flow steps) and the VideoEditor "Scenes" tab.

**No new required env vars in Phase 2 — state that explicitly so
nobody hunts for one.** `ANTHROPIC_API_KEY` was already required for
non-dry-run planning; `EDGE_TTS_VOICE` already exists (default
`en-US-GuyNeural`). The creative endpoints obey the same
`VIDEO_GENERATION_DRY_RUN` brake as the rest of the product: with it
on, hooks/script/plan return templates with zero Claude calls.

First boot after pulling Phase 2 applies migration 0004
(`user_version` 3→4: `shot_plans` / `shot_scenes` / `hook_sets`);
read the startup log's "+ added column" lines. Back up the laptop DB
first (`.\scripts\backup_db.ps1` — needs `sqlite3` on PATH).

Laptop calibration (Phase 2, Gate 2): the TTS duration constants
shipped on this VM are UNMEASURED placeholders (Edge TTS was
unreachable from the dev VM). After the first boot, measure them on
the laptop — `python backend\scripts\calibrate_tts.py`, or
`POST /api/creative/tts-calibration` — and confirm the duration
estimate is within ±10% of the laptop's real Edge TTS narration
(laptop acceptance L3). Do not edit the constants by hand.

## Notes

- The backend binds `127.0.0.1` only — it is not reachable from other machines.
- Never commit a real `.env` (both are git-ignored). Never paste real keys
  into `.env.example` — dummy placeholders only.
- Windows execution of the `.ps1` itself is verified on the OMEN laptop,
  not on the Linux dev VM.

## Phase 3 — local GPU (Gate 1)

The GPU engine is laptop-only (OMEN, RTX 5070 Laptop 8 GB). Full
architecture note: `docs/PHASE3_GPU.md`. On a machine with no GPU
the backend boots normally and `GET /api/generate/video/gpu-status`
returns `available: False` with a reason — that is the correct
answer there, not an error.

**Install (laptop, separate venv — never the base venv):**

```powershell
python -m venv backend\venv-gpu
backend\venv-gpu\Scripts\pip install -r backend\requirements-gpu.txt
```

The torch pin (`2.9.1+cu128`) is the plan floor and is PROVISIONAL
until the Gate 0 smoke test passes on the laptop
(`.\scripts\gpu_smoke_test.ps1`, checks S1–S6) — pin the version
that passes S4. Never add `requirements-gpu.txt` to the base
`requirements.txt`: the base backend must boot with no GPU and no
torch installed.

**GPU env vars** (all in `backend/.env.example`, all optional —
defaults are safe): `LOCAL_GPU_ENABLED=auto`,
`GPU_MAX_VRAM_MB=7168`, `GPU_MAX_CONCURRENT_JOBS=1`,
`ALLOW_CLOUD_FALLBACK=0`, `LOCAL_MODEL_ALLOW_DOWNLOAD=0`,
`VIDEO_ENCODER=auto`. `LOCAL_MODEL_ALLOW_DOWNLOAD=0` by default —
a model download needs explicit approval with the size shown
first. Models live in `C:\AI\models` (see
`backend/models.local.yaml` for the per-model manifest, ~26 GB for
the full M1–M8 set); each line is individually approvable.

**Check the GPU from the API:** `GET /api/generate/video/gpu-status`
— GPU model, VRAM total/free, driver, torch CUDA, NVENC available,
current job. Read-only; no spend, no job control.

## Phase 4 — Remotion benchmark (Gate 0)

Remotion is a possible addition decided by a benchmark
(FFmpeg-only vs Remotion-only vs Remotion+FFmpeg); FFmpeg remains
primary. Full spec + laptop runbook:
`docs/PHASE4_REMOTION_BENCHMARK.md`. The benchmark itself (Gate 1)
runs on the OMEN only; Gate 0 (this VM) proved the toolchain
renders one 3-second light segment — see the Gate 0 report in
`~/workspace/threadangle-plan/phase4-gates/gate0-report.md`.

**Prerequisites (laptop):**

- Node.js ≥ 20.19 (`node --version` — the launcher enforces the
  floor from Gate 2). Remotion's own
  templates require `^20.19.0 || ^22.13.0 || >=24`.
- The `remotion/` package installed (own `package.json`, own
  `node_modules` — never into the backend or frontend):
  `cd remotion && npm install`
- Chrome Headless Shell, pulled once (~102 MB download,
  ~243 MB unpacked into `remotion/node_modules/.remotion`):
  `npx remotion browser ensure`
- Disk budget for the whole Remotion project: ~570–900 MB
  including `node_modules`, the headless browser, and bundler
  cache. No model download is part of this phase.

**Env vars** (all in `backend/.env.example`, all optional,
defaults are safe): `REMOTION_ENABLED=0` (master switch — flips
to `1` only when Gate 1 adopts Remotion),
`REMOTION_BENCHMARK_MODE=0` (`1` = benchmark scenes only),
`REMOTION_RENDER_TIMEOUT_S=600`,
`REMOTION_TMPDIR=` (unset = workspace temp — never system
`/tmp`).

## Phase 4 — Production reliability (Gate 2)

Full note: `docs/PHASE4_RELIABILITY.md`. Gate 2 adds no new
rendering capability.

**Nightly backup scheduler (laptop-only registration):**

- Prerequisite: the `sqlite3` CLI on PATH
  (`winget install SQLite.SQLite`). Both the backup script and
  the scheduler script REFUSE without it.
- Register (once, from PowerShell):
  `.\scripts\register_backup_task.ps1` — daily 03:00 local,
  task name `ThreadAngleNightlyBackup`, runs
  `scripts\backup_db.ps1` (14-day retention, dump-hash verified).
  Dry-run first: `.\scripts\register_backup_task.ps1 -DryRun`.
  Change the time: `-Time "02:30"`. Remove it:
  `-Unregister`.
- The task runs as you, while signed in; a missed run (laptop
  off / signed out at 03:00) starts at the next sign-in.
- Off-host copy stays optional: `-OffHostPath \\NAS\backups`
  (an unreachable location only warns — the local backup already
  succeeded and is verified).
- **UNVERIFIED until the laptop session:** the script + docs are
  VM-verifiable, the registered task is not. After registering,
  check `Get-ScheduledTask -TaskName 'ThreadAngleNightlyBackup'`
  and look for `backups\threadangle-<timestamp>.db.zip` after
  the first run.

**Render lockfile + TMPDIR discipline:**

- Render ONE Remotion segment at a time with
  `scripts\render_remotion_segment.ps1 -Composition <name> -Out
  <path.mp4>` — it holds a lockfile (default
  `<repo>\tmp_remotion\.render_lock`, or `$env:REMOTION_TMPDIR`)
  for the whole render and refuses when another render holds it.
  Re-run with `-Force` ONLY if you are sure no render is running.
- Temp goes to the workspace temp dir, never system `/tmp`
  (TMPDIR/TEMP/TMP are set for the child process).
- This ships even if Gate 1 rejects Remotion — it documents the
  discipline and refuses with a named error when the `remotion/`
  package is absent.

**Monthly cost report (ledger actuals only):**
`GET /api/generate/video/cost-report?month=YYYY-MM` — per-provider
totals, dry-run months return $0, unknown months return empty
totals (not an error). `COST_REPORT_MONTHS=12` in
`backend/.env.example` documents the retention window; the ledger
is never pruned.

**Export bundle (one download):**
`GET /api/generate/video/{generation_id}/export-bundle` — a zip
of MP4 + thumbnail + metadata JSON.

## Phase 4 — Quality evaluation (Gate 5) + integration (Gate 6)

Full notes: `docs/PHASE4_QUALITY.md` (checks, blocking, override),
`docs/PHASE4_RELIABILITY.md` (worker decision, lockfile/TMPDIR,
export bundle), `docs/PHASE4_REMOTION_BENCHMARK.md` (benchmark
spec + laptop runbook).

**Remotion benchmark decision: PENDING.** Gate 1 runs on the OMEN
only — the three-pipeline comparison (FFmpeg-only vs
Remotion-only vs Remotion+FFmpeg) has not run and no ADOPT /
ADOPT-PARTIAL / REJECT decision exists. Until it does, FFmpeg is
the only render path, Gates 3–4 (Remotion integration + templates)
do not start, and the Remotion half of the end-to-end test (title
card + kinetic captions, phone-frame QA) is UNVERIFIED. The Gate 6
end-to-end run on this VM proves the ffmpeg-only path only
(chair-stand Short, mocked Claude/stock, real ffmpeg — see the
Gate 6 report in
`~/workspace/threadangle-plan/phase4-gates/gate6-report.md`).

**QA report (Gate 5):** every shot-plan render writes a QA report
to the Generation (`generations.qa_report_json`, migration 0009)
before the plan is marked `done`. Technical checks T1–T8 block
export (the export-bundle endpoint refuses with 409 naming the
failed checks); creative checks C1–C8 flag for review only and
never block. Read it: `GET /api/creative/shot-plan/{plan_id}/qa-report`
(read-only). Override one blocked export with a recorded reason:
`POST /api/creative/shot-plan/{plan_id}/qa-override`
`{"override_reason": "..."}` — no silent or bulk override. The
automated report is shown in the Workflow QA panel below the
manual checklist (kept, not replaced). **A QA score is never a
promise of views** — every report carries that disclaimer, and
the suite asserts no report text promises views or performance.

**R7 guard — Remotion allowlist deferred to Gate 3.** The plan
says Gate 6 extends the R7 guard with a Remotion allowlist, but
that extension belongs to `backend/utils/remotion_render.py`
(Gate 3), which does not exist while Gate 1 is PENDING. No
allowlist was invented for a file that does not exist; the R7
guard (`backend/tests/test_phase2_no_gpu.py`) still passes as-is,
and the extension lands when Gate 3 starts. See the Gate 6 report.
