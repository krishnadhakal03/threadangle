# Phase 4 — Quality evaluation (Gate 5)

Automated technical checks T1–T8 (blocking for export) and creative
checks C1–C8 (flagging only), with a QA report attached to every
generation rendered by the shot-plan worker.

Implementation: `backend/utils/quality_evaluator.py`. Storage:
`generations.qa_report_json` (migration 0009 — see the migration
note below). Read endpoint:
`GET /api/creative/shot-plan/{plan_id}/qa-report`. Display:
`frontend/src/components/WorkflowQAPanel.jsx` (automated-report
section, below the manual checklist — the manual panel is kept, not
replaced).

**A QA score is never a promise of views.** Every report carries
the disclaimer: "A QA score describes this video's technical and
creative signals only. It is not a prediction of views,
subscribers, or performance." `assert_no_promise_language()` in the
evaluator enforces that no report text contains view/subscriber
promise language, and the suite asserts it.

## Technical checks T1–T8 — blocking for export

A failing technical check sets `export_blocked: true` on the
report, and the export-bundle endpoint
(`GET /api/generate/video/{id}/export-bundle`) refuses the download
with 409 naming the failed checks. A failed check never fails the
render itself: a video that assembled and validated still completes,
with its report attached. Checks that cannot run (no data supplied)
are `skipped`, never a silent pass, and never block.

| Check | What it does | How |
|---|---|---|
| T1 resolution/aspect | Video is exactly 1080×1920 | Reuses `video_encoder.validate_output()` (ffprobe) |
| T2 duration | Duration within ±0.5s of planned | Reuses `validate_output()` |
| T3 audio | Audio stream exists; loudness −23…−12 LUFS; true peak ≤ −1 dBTP; A/V offset < 100ms; no silent stretch > 0.5s except planned pauses | ffmpeg `loudnorm`, `silencedetect`, ffprobe stream `start_time` |
| T4 black frames | No black frames outside the first/last 0.2s | ffmpeg `blackdetect`. Also the probe for the headless-Chromium `<Video>`-renders-black failure mode |
| T5 gaps | No frozen frame > 0.5s unless the Shot Plan marks it planned | ffmpeg `freezedetect`. A freeze inside a `motion-plate` / `local-image` scene is a planned still (static plates by design) |
| T6 captions | Every caption word has a real Whisper timestamp (validated, not trusted); text inside the safe zone; contrast against the plate behind it | ASS parse (MarginV, `\pos`, Dialogue times) + rendered-frame contrast in the caption band computed from the ASS geometry. Uniformly-spaced word timings are rejected as estimated, not real Whisper output |
| T7 missing assets | Every scene's `asset_ref` resolves to a real file on disk before assembly starts | Runs at render start (fail fast, before the slot/TTS) and again in the report. `motion-plate` builds its plate, `runway` is generated, `stock` with no ref is resolved by the stock fetch, remote URLs are validated by the fetch — only local files that must exist are checked on disk |
| T8 valid MP4 | ffprobe reads it, moov atom present, playable (faststart verified — moov before mdat) | ffprobe + MP4 box parse |

## Creative checks C1–C8 — flagging only, never blocking

A creative flag is a review note. It never blocks export and never
needs an override.

| Check | What it does | How |
|---|---|---|
| C1 hook clarity | First 3 seconds state the payoff or the question | Hook text + first caption |
| C2 visual relevance | Each beat's visual matches its narration | Reuses `visual_scoring.score_scene_heuristic`, surfaced per beat (score + reasoning). The heuristic floors at 5/10, so a beat flags only when it scores below 5 or has no narration at all |
| C3 story progression | No beat repeats the previous beat's claim | Jaccard similarity on narration tokens; adjacent pair > 0.6 flags |
| C4 pacing | A cut or visual change every 2–5s | Scene durations from the Shot Plan vs the 2–5s band |
| C5 visual variety | No more than 2 consecutive beats with the same visual treatment | Runs of `asset_source` from the Shot Plan |
| C6 audio quality | Narration loudness in range, no clipping | Reuses the T3 loudness measurement. Music ducking is **not** measured from the final mix (no stems) — the report says so, never claims it |
| C7 ending/payoff | The promised result appears in the last 3 seconds + loop or CTA | Payoff beat within the final 3s + CTA words in the last scene |
| C8 unsupported claims | Every factual claim has a source or is flagged | Reuses `evidence_director.all_sourced_or_flagged` over `ShotPlan.evidence_json`. A flagged claim counts as accounted for; an unsourced *and* unflagged claim flags |

Each check returns a score (0.0–1.0) + the evidence (which beat,
which frame/time). Scores are **deterministic**: the same video
scored twice gives the same checks (the only non-deterministic
field is `generated_at`, which is metadata, not a score). No model
calls, no temperature, no paid service, no torch import.

## The report

```json
{
  "version": 1,
  "generated_at": "2026-12-02T...",
  "video_path": "...",
  "planned_duration_s": 6.0,
  "duration_s": 6.0,
  "technical": [{ "id": "T1", "name": "...", "kind": "technical",
                  "status": "pass", "score": 1.0, "detail": "...",
                  "evidence": {} }],
  "creative": [{ "id": "C1", "...", "status": "flag", "score": 0.5 }],
  "technical_passed": 8,
  "technical_failed": [],
  "technical_skipped": [],
  "creative_flags": ["C1"],
  "export_blocked": false,
  "blocked_by": [],
  "overridden_by": null,
  "override_reason": null,
  "override_at": null,
  "disclaimer": "A QA score describes ..."
}
```

The worker writes the report in the render success path, **before**
marking the plan `done`, and records a `job_events` row
(`stage="qa-report"`, `status="qa-complete"` or `"qa-blocked"`).
If the evaluator itself errors, the render still completes and an
error report is stored (`evaluation_error` set, loud log line) —
the evaluation is a report, not a render gate. The earlier
`validate_output()` gate still fails a broken render before any of
this runs.

## Override rule — explicit, never silent

A failing technical check blocks export. A user may override **one**
blocked export with a recorded reason:

- `POST /api/creative/shot-plan/{plan_id}/qa-override`
  `{"override_reason": "..."}` (400 when the reason is missing,
  404 when there is no report, 409 when nothing is blocked or the
  report is already overridden).
- The report gains `overridden_by` (the user's email) +
  `override_reason` + `override_at`, `export_blocked` becomes
  false, and the failed checks stay listed in `blocked_by` — the
  override is visible in the report itself.
- The override is also recorded in `job_events`
  (`stage="qa-override"`, `status="override-recorded"`).
- There is no silent override, no bulk override, and no second
  override of the same report. Creative flags never need an
  override.

## Migration note — why 0009, not an extension of 0007

The plan says "Migration 0007 part 4". The runner is whole-file
versioned: files with a version ≤ `user_version` are skipped and
never revisited. Gate 0 already applied 0007 (and Gate 2 applied
0008), so appending part 4 to `0007_phase4_quality.sql` would
silently never apply on any DB that already ran Gate 0. Part 4
therefore lives in `backend/migrations/0009_phase4_quality.sql`
(`ALTER TABLE generations ADD COLUMN qa_report_json TEXT`,
user_version 8 → 9) — the same established pattern Gate 2 used
for part 2 (0008). The plan's own storage decision stands: the
report JSON lives on the Generation row and nothing new is indexed
— no second `qa_reports` table was created for the same data.

## What is NOT verified here

- Real Whisper caption timings in production renders: the worker
  passes the assembled ASS file to T6, not a word-timing list
  (the word timings live inside caption generation during
  assembly). T6 validates the ASS + the rendered frames; the
  word-timestamp sub-check runs whenever word timings are supplied
  (tests supply them).
- Loudness windows are calibrated to this VM's ffmpeg loudnorm
  (see the calibration note in `test_quality_evaluator.py`); the
  laptop's ffmpeg should measure the same, but the numbers were
  not re-measured there.
- No Remotion integration: Gate 5 reads Shot Plan structure only.
  No `remotion` router tier, template fields, or segment rendering
  were added.
