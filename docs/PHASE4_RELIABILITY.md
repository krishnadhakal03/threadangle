# ThreadAngle Phase 4 — Production reliability (Gate 2)

Date: 2026-12-02. Plan:
`~/workspace/threadangle-plan/THREADANGLE_2.0_PHASE4_PLAN.md`
(Gate 2). Gate report:
`~/workspace/threadangle-plan/phase4-gates/gate2-report.md`.

Gate 2 adds NO new rendering capability. Every item closes a named
gap from Phases 1–3 or the governing docs.

## Worker-hardening decision (recorded, not built)

**Decision: the single FastAPI process + `gpu_scheduler.Semaphore(1)`
remains the worker.** No second process is built in this phase.

The old mapping said "worker hardening only if the laptop proves it
needs a second process — not assumed". There is still no such
evidence: no queued job has timed out on the laptop, no render has
been starved by API traffic (L1–L3 are still UNVERIFIED, and the
laptop has not run a render under load). A second process would add
a supervisor, a second log stream, and a new failure mode to fix a
problem nobody has measured.

**Revisit trigger (laptop evidence only):** queued jobs timing out,
or renders starved by API traffic, observed on the OMEN. If either
is measured, the worker decision is re-opened with the numbers —
not before. The single-job rule itself is enforced in two places
and stays: `gpu_scheduler.Semaphore(1)` (one heavy job at a time)
and the render slot in `utils/render_guard.py` (one render at a
time, 429 + `Retry-After: 60` for the second).

## Per-stage render instrumentation

`render_stage_timings` (migration 0008 — NOT 0007: the runner is
whole-file versioned and 0007 was already applied at user_version
7, so extending it would silently never apply; see the Gate 2
report). One row per render stage per job
(`job_id` = BatchJob uuid or Generation id, same convention as
`job_events`):

| Stage | What it times |
|---|---|
| `plan_load` | Loading the plan + scenes + Generation |
| `worker_checks` | Approval / hero / renderable / cancel checks |
| `slot_acquire` | Acquiring the render slot |
| `hero` | Runway hero generation (~0 ms, "no hero scenes", when none) |
| `tts_<provider>` | TTS, named for the provider that delivered it (`tts_edge`, `tts_elevenlabs`, `tts_kokoro`, …) |
| `asset_prep` | Per-scene asset prep (detail: scene counts by source) |
| `assemble` | ffmpeg assembly (one row per attempt on a moviepy fallback) |
| `validation` | `validate_output` on the assembled file |
| `finalize` | Success path: status updates, costs, job event, commit |

Writer: `backend/utils/render_stages.py` (`record_stage_timing()`,
`timed_stage()`). Recording NEVER raises and never changes a render
outcome — a stage that cannot be recorded (pre-0008 DB, locked DB)
is a missing measurement, not a failed video.

Reader: the Phase 3 Gate 9 harness (`backend/scripts/bench/run_bench.py`)
reads the rows instead of attributing the whole `render` phase to one
pipeline's dominant compute. The old phase-attributed path is kept
as a fallback when no stage rows exist (a render from before
migration 0008), and the fallback is LOGGED, never silent.

## Export bundle

`GET /api/generate/video/{generation_id}/export-bundle` (read-only,
in `backend/routes/generate.py` — the file that owns downloads):
one zip of MP4 + thumbnail + metadata JSON. Verified missing before
building: the old mapping claimed Phase 2 delivered it, but only
the three separate downloads existed. A missing thumbnail is
omitted (and noted in metadata.json); anything else missing is a
404. Unlike `/video/download` it does not require
`input_type == "video"` — shot-plan renders store `input_type ==
"text"` with a `video_file` set.

## Nightly backup scheduler

`scripts/register_backup_task.ps1` registers a Windows Task
Scheduler task (`ThreadAngleNightlyBackup`, daily 03:00 local) that
runs `scripts/backup_db.ps1`. It REFUSES without the `sqlite3` CLI
(same rule as the backup script) and prints a `-DryRun` form. The
task runs as the current user while signed in; a missed run starts
at the next sign-in (`-StartWhenAvailable`). Off-host copy stays
optional and warn-only. **The registered task itself is
laptop-only and UNVERIFIED until the laptop session** — the script
+ docs are VM-verifiable, the registration is not.

Full section: `docs/LOCAL_SETUP.md` ("Phase 4 — Production
reliability (Gate 2)").

## Monthly cost report

`GET /api/generate/video/cost-report?month=YYYY-MM` (read-only,
`backend/routes/costs.py`): per-provider totals from the cost
ledger ONLY — actuals, never estimates. A NULL actual is "not yet
known" (counted in `actual_pending_count`), never zero. A dry-run
month returns $0 with `dry_run_confirmed: true`; an unknown month
returns empty totals (200), not an error. `per_pipeline` is empty
with a note: the ledger records no pipeline per generation, so
nothing is invented. `COST_REPORT_MONTHS=12` (in
`backend/.env.example`) documents the retention window; the ledger
is never pruned by it.

## Launcher Node floor

`scripts/START_THREADANGLE_LAPTOP.ps1` enforces Node `>=20.19`
(accepting 20/22/24, per the Remotion template requirement
`^20.19.0 || ^22.13.0 || >=24`) and fails with a named message
instead of a mysterious render failure later. Verified by running
the check logic against fake `node --version` outputs
(`backend/tests/test_launcher_node_floor.py`) — the `.ps1` itself
is not executed on this VM (no PowerShell here).

## Render lockfile + TMPDIR discipline

`scripts/render_remotion_segment.ps1` is the single command that
renders one Remotion segment: it creates a lockfile before the
render and releases it in a `finally` after it (a second render
finding the lock REFUSES with the holder named — two concurrent
renders OOM each other on 16 GB RAM), and sets TMPDIR/TEMP/TMP to
the workspace temp dir for the child process, never system `/tmp`.
This ships even if Gate 1 rejects Remotion — it documents the
discipline and is harmless without it (it refuses with a named
error when the `remotion/` package is absent). The cross-reference
lives in `docs/PHASE3_GPU.md` ("Render slot (GPU-aware)").

## Carried-over Phase 3 decisions (LEAVE-AS-IS, changed nothing)

Both are user decisions in the Phase 3 report §12 checklist, with
default LEAVE-AS-IS. Neither route was touched in Gate 2:

- **Runway preview disable:** non-stock scenes are rejected with
  HTTP 410 at the route (`backend/routes/generate.py`, the preview
  path); the working stock path is live. The full disable decision
  is the user's to make.
- **`/generate-hooks` dry-run semantics:** the endpoint
  (`backend/routes/free.py`, the public free-tools router) is
  deliberately ungated — dry-run semantics are its design, not a
  bug to fix. Also the user's decision.
