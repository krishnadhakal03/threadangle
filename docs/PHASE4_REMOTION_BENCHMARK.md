# ThreadAngle Phase 4 — Remotion Benchmark (Gate 0 spec / Gate 1 runbook)

Date: 2026-12-02 (Gate 0). Status: SPEC + TOOLCHAIN PROBE DONE;
the benchmark itself (Gate 1) is LAPTOP-ONLY and UNVERIFIED until
it runs on the OMEN. This document is the runbook the laptop
session follows — the decision rule below was agreed BEFORE any
run, not after.

Source of truth: Phase 4 plan §6 (adapted from readiness report
C8). Nothing here is a promise of views: the benchmark proves
time, RAM/CPU, visual quality and caption/typography ease. It
does NOT prove a video will get views.

## 1. What the benchmark proves (and what it does not)

Proves: whether Remotion segments are faster or slower than the
ffmpeg-only path for the same content, whether they look better
on the phone, whether they stay inside the RAM budget, and
whether captions/typography are easier or harder in Remotion.

Does NOT prove: a video will get views. No benchmark result is
ever presented as a promise of views.

## 2. Fixed scenes (same content, same durations, all three pipelines)

From the chair-stand BodyTruth Short (the Phase 2 E2E plan — the
content already exists, so the only variable is the pipeline):

| # | Scene | Duration | Content |
|---|---|---|---|
| S1 | Title card | 3s | Hook text, flat background, title treatment |
| S2 | Kinetic caption beat | 3s | One narration line, word-by-word caption reveal |
| S3 | Stat beat (people) | 5s | Five people, one fails; number revealed at full value only when spoken |
| S4 | Transition | 1s | Cut/wipe between beats |
| S5 | End card / loop dare | 3s | Payoff + "try it, comment your count" loop dare |

Stat-beat rule (the Part 5 lesson, non-negotiable): show PEOPLE,
never bare dots; reveal each number at full value only when the
voiceover speaks it — never a count-up under a headline that
already states the final number.

## 3. Pipelines (3)

- **P1 — FFmpeg-only (today's path):** Pillow title card + ASS
  captions (MarginV 500) + ffmpeg assembly. The baseline.
- **P2 — Remotion-only:** all five scenes as Remotion segments,
  composited by ffmpeg.
- **P3 — Remotion+FFmpeg (the expected winner if any):** Remotion
  title card + kinetic captions, ffmpeg for the rest.

## 4. Metrics per render (one row per render in `remotion_benchmark_runs`)

| Metric | How measured |
|---|---|
| Wall time per segment | `perf_counter` around the render, from the harness — never estimated |
| Peak RAM (MB) | `remotion_sample.RemotionSampler` (psutil, `/proc/meminfo` fallback), every 2 s, max recorded |
| Peak CPU % | Same sampler (psutil `cpu_percent`, `/proc/stat` fallback) |
| Visual score 1–5 | Scored by the user on the phone against the phone-frame overlay (top 150px + bottom 350px masked); a frozen frame must pass the pause test |
| Safe-zone pass/fail | Checked from the rendered frames, not the config: text ≥220px below the top edge and ≥500px above the bottom of the 1080×1920 frame |
| Caption/typography ease 1–5 + notes | Subjective, recorded with the reason |
| Maintainability notes | Template lines of code, debuggability — recorded as notes, not a score |
| Failures/retries | A failed render records NO row; re-run the command to retry it |
| Output size (MB) | The rendered file's bytes on disk, recorded in `notes` |

15 rows total: 5 scenes × 3 pipelines. The harness
(`backend/scripts/bench/run_remotion_bench.py`) refuses to
generate a report with missing rows, naming exactly which
pipeline/scene rows are missing — same contract as Phase 3
`report.py`.

## 5. Pass bars + decision table (agreed BEFORE the runs, not after)

- **Time bar:** P3 total segment time ≤ 3 min on the OMEN for
  the five scenes combined. (Reference: this project's own
  history — a light 20s video rendered in ~3 min on this VM's
  1.5 CPUs; the Ryzen 9 is far faster, so 3 min for 15s of
  segments is a generous bar, and the actuals are recorded
  either way.)
- **Quality bar:** P3 visual score ≥ P1 visual score, and every
  sampled frame passes the safe-zone check.
- **Reliability bar:** 3/3 pipeline runs complete (15/15 segments
  or every failure recorded with its reason); zero OOM; peak RAM
  ≤ 13 GB during Remotion renders.

Decision table:

| Outcome | Decision |
|---|---|
| All bars pass | **ADOPT.** Gates 3–4 build all three templates. |
| Quality bar passes but the time bar fails on some template types | **ADOPT-PARTIAL.** Adopt only the template types that passed all bars; record exactly which ones, and why the others failed. Gates 3–4 build the adopted subset only. |
| Quality bar fails on any template type, or any reliability bar fails, or P3 time > 2× P1 time | **REJECT.** Gates 3–4 collapse to the 0.5d close-out; FFmpeg remains primary; the rejection is recorded with the numbers. |

**RAM consequence:** if Remotion renders push peak RAM over
13 GB, the 32 GB upgrade moves from "recommended" to "required
before any further Remotion work" — decided by this
measurement, not by opinion. (The Phase 3 Gate 9 numbers decide
the same question for the GPU path; the Remotion numbers are a
second, independent input.)

## 6. Gate 1 procedure (laptop session)

Prerequisites (laptop): the Phase 4 plan §11 laptop session has
run (push → pull → DB backup → L1–L3 re-check); migration 0007
applied on first boot (`user_version` 6→7); Node ≥ 20.19
(launcher enforces it in Gate 2 — until then check
`node --version` by hand); `remotion/` installed
(`npm install` inside `remotion/`) and the browser present
(`npx remotion browser ensure` — already pulled by the Gate 0
probe on the VM; re-run on the laptop, ~102 MB).

Render discipline (every render, no exceptions — the standing
lessons from this project's history):

- Compositions light: flat colors, hard text shadows, no blur /
  backdrop-filter, minimal confetti.
- Muted jpeg chunks with concurrency=1:
  `npx remotion render <comp> <out> --concurrency=1
  --image-format=jpeg --muted` (chunk when a segment exceeds
  the chunk length).
- ONE render at a time: the render lockfile
  (`~/workspace/.render_lock` on this VM; the laptop equivalent
  under the workspace temp dir — `scripts/render_remotion_segment.ps1`
  in Gate 2) must be held for the whole render and released
  afterwards. Two concurrent renders OOM-kill Chrome on 16 GB.
- `TMPDIR` is the workspace temp dir, never system `/tmp`
  (`REMOTION_TMPDIR` env var; unset = workspace temp).
- Real footage as a background is pre-extracted to JPEG plates
  with ffmpeg — headless Chromium renders `<Video>` as pure
  black with NO errors in the log. Assert non-black frames on
  every rendered segment (see §7).
- No CSS `transform` on an `<svg>` element itself (use
  `transform` attributes on inner `<g>`).
- `interpolate` with an explicit frame guard
  (`if (frame < at) return null`, never `extrapolateLeft:
  "clamp"` on a mid-scene flash).

Commands (from the repo root, backend venv active; `--db`
defaults to the app DB — on the laptop `--db` and the app's
`DATABASE_URL` must name the same file):

```powershell
# One row per invocation (15 total). --resume skips rows already recorded.
python backend\scripts\bench\run_remotion_bench.py --pipeline ffmpeg-only --scene title-card
python backend\scripts\bench\run_remotion_bench.py --pipeline ffmpeg-only --scene kinetic-caption
python backend\scripts\bench\run_remotion_bench.py --pipeline ffmpeg-only --scene stat-beat
python backend\scripts\bench\run_remotion_bench.py --pipeline ffmpeg-only --scene transition
python backend\scripts\bench\run_remotion_bench.py --pipeline ffmpeg-only --scene end-card
python backend\scripts\bench\run_remotion_bench.py --pipeline remotion-only --scene title-card
# ... and so on for remotion-only and remotion-ffmpeg (5 scenes each).
# Re-run any failed scene with the same command (a failed render
# records no row); pass --resume to skip completed rows.
```

Phone review (after all 15 rows exist — scores may be recorded
per row as you go):

```powershell
python backend\scripts\bench\run_remotion_bench.py --review-only --pipeline remotion-ffmpeg --scene title-card --visual-score 4 --safe-zone-pass --typography-ease 4 --notes "crisper type than P1; caption reveal feels native"
```

The report is written to
`~/workspace/threadangle-plan/phase4-gates/remotion-benchmark-report.md`
by the harness `--review-only` path (same refusal contract as
Phase 3 `report.py`): it refuses with missing rows, naming them.

## 7. Verification per segment (do not skip)

- `ffprobe` the output: 1080×1920, expected frame count
  (duration × 30 fps), moov atom present.
- Non-black frames: sample frames across the segment and assert
  they are not black — the headless-Chromium `<Video>` failure
  mode is silent, so the exit code alone proves nothing.
- Phone-frame overlay: mask the top 150px + bottom 350px and
  confirm the title/captions survive; the pause test — a frozen
  frame must instantly communicate its beat's idea.

## 8. Gate 0 probe (already done on this VM — record, not a benchmark)

The Gate 0 probe rendered ONE 3-second light segment
(`BenchmarkProbe`: flat teal background, one title line, one
caption line) with `npx remotion render` and proved: exit 0;
valid 1080×1920 MP4 with the expected frame count; TMPDIR the
workspace temp dir; the render lockfile created and released;
frames non-black. Wall time is recorded in the Gate 0 report
(`~/workspace/threadangle-plan/phase4-gates/gate0-report.md`) —
it is a toolchain proof, not a benchmark number, and must never
be quoted as one.
