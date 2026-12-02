# ThreadAngle 2.0 — Phase 2: Creative Intelligence

How to use the creative flow: topic → hooks → script → shot plan →
approve → render. Phase 2 adds judgement to the engine — hooks that
are generated, scored and comparable; a script planner whose duration
numbers come from the real TTS voice; a Story Analyzer, Visual
Director and Evidence Director that turn a topic into a structured,
sourced, scene-by-scene plan; an editable Shot Plan the user approves
scene by scene; and an Asset Router that resolves every scene to a
real asset under the explicit-fallback rule.

Primary content focus: **BodyTruth** (human body facts and science,
YouTube Shorts). The first format config is the BodyTruth test format
(hook → test setup → attempt → result reveal in the last 3 seconds →
loop dare), in `backend/formats/bodytruth_test.json`. A format is a
JSON config, not a separate system — a second format is a new JSON
file, not a new pipeline.

All creative endpoints live under `/api/creative` (router
`backend/routes/creative.py`) and sit behind `require_full_access_user`
(the same beta gate the rest of the video API uses). The Claude-backed
endpoints carry slowapi rate limits (hooks 10/hour, script / story /
plan 30/hour, TTS re-measurement 5/hour).

## The flow, step by step

1. **Hooks** — `POST /api/creative/hooks` with `{"topic": "..."}`.
   One Claude Haiku call generates 5 Shorts-first hooks (curiosity
   gap, bold claim, number/stat, test dare, myth-vs-fact), each scored
   by the deterministic rubric below. `GET /api/creative/hooks/{id}`
   fetches a stored set; `POST /api/creative/hooks/{id}/pick` picks
   (or edits + picks) one. The picked hook flows into the script
   planner. A parse failure from the model is HTTP 400 with a clear
   message — never a silent `None`.
2. **Script** — `POST /api/creative/script` with topic + picked hook
   (+ optional `script_seed`). One Haiku call drafts the beats; the
   planner attaches measured duration estimates (see Calibration)
   and retention checkpoints (0–3s hook lands; mid-video tension;
   result reveal in the last 3s; loop dare ending). If the estimate
   is more than 10% off the requested duration, the lowest-priority
   beat is trimmed or extended and the adjustment is REPORTED in the
   plan — never silently.
3. **Directors / chain** — `POST /api/creative/plan` runs the whole
   chain in one call (hooks → script → Story Analyzer → Visual
   Director → Evidence Director → Shot Plan draft + routing), or use
   the per-step endpoints `POST /story`, `POST /visual`,
   `POST /evidence` for debugging. The chain makes 3 Haiku calls
   (hooks, script, story); visuals + evidence are pure (no provider
   calls). Every claim in the script becomes a claim row: `sourced`,
   `needs-source`, or `unverifiable-cut-candidate`. An unverifiable
   claim is shown in the Shot Plan with a flag and the USER chooses:
   supply a source, soften the wording, or cut the claim. The engine
   never cuts silently and never fabricates a citation — a source
   string that was not supplied is a defect, not a feature.
4. **Shot Plan** — `GET /api/creative/shot-plan/{id}` fetches the
   draft with its scenes. Edit scene-by-scene:
   `PUT .../scenes/{scene_id}` (narration / on-screen text / visual /
   keywords; sets `user_edited`), `POST .../scenes/{scene_id}/move`
   (reorder by idx swap), `POST .../shot-plan/{id}/route` (re-run the
   Asset Router after edits — scenes you already settled, matched
   with a real asset or fallback-approved, are never re-routed).
5. **Approve** — `POST .../scenes/{scene_id}/approve-fallback`
   approves one proposed fallback (recorded in `job_events`), then
   `POST .../shot-plan/{id}/approve` approves the plan. Approval is
   enforced server-side: it returns 400 listing the blocking scenes
   unless every scene is `matched` or `fallback-approved` (i.e. every
   fallback is approved or the scene was edited to a matched asset).
6. **Render** — `POST .../shot-plan/{id}/render` with a required
   `Idempotency-Key` header. Requires plan status `approved`; a
   double-submit with the same key returns the original job (one
   `BatchJob`, one set of cost records). The render creates the job
   through the existing batch path, mirrors the approved plan into
   the Generation's legacy `video_plan_json` / `video_scenes_json`,
   moves the plan to `rendering`, and starts the shot-plan-aware
   worker (`backend/utils/shot_plan_render.py`) as a background task.
   The worker re-checks approval, acquires the render slot BEFORE
   any TTS, assembles the video from the APPROVED ShotScene rows
   (stock clips, motion plates built from the approved fallback
   text, production TTS chain, existing `assemble_video`), and marks
   the plan `done` (Generation `success` + `video_file`) or `failed`
   (Generation `failed` + `error_message`). Poll
   `GET .../shot-plan/{id}/status` for plan + job status.

The old batch worker (`_generate_one`) is NEVER started on a
shot-plan batch — it re-plans from the topic and would render a
video from the topic, not from the approved scenes.

## The hook rubric

Scoring is a deterministic pure function in
`backend/utils/hook_engine.py` (no model call). Five dimensions ×
0–2 = /10, each stored with its per-dimension reasoning string.

| Dimension | 2 points | 1 point | 0 points |
|---|---|---|---|
| Clarity | One idea, plain words, readable in one breath; a first-time viewer knows what the video is about. | Understandable but wordy, or one piece of jargon. | Two ideas at once, or incomprehensible without context. |
| Curiosity gap | Opens a specific question the video promises to answer ("Can you pass…?", "Why does…?"). | A mild tease with no clear question. | No question at all, or pure clickbait the video cannot answer. |
| Specificity | Concrete number, named test, or named body part ("45% lower mortality", "chair-stand test", "grip strength"). | A concrete noun but no number or test. | Vague superlative ("shocking", "amazing", "you won't believe"). |
| Speakability (0–3s) | ≤12 words, no tongue-twister, no bracketed label, speakable in ~3s at the measured TTS rate. | 13–20 words, or one awkward phrase. | >20 words, or contains a `[HOOK]`-style label, or unpronounceable. |
| BodyTruth fit | A testable body fact with a sourceable claim; safe (no diagnosis, no medical advice, no "you have…" claim). | A body fact that is hard to source, or borderline advice ("try this"). | Not a body fact; or a diagnosis / medical directive; or an unsourceable medical claim. |

Worked examples (fixed in `backend/tests/test_hook_engine.py`):
- "Can you pass the chair-stand test?" → 10/10.
- "This will shock you." → 4/10.
- "Your grip strength predicts how long you will live — here's the test doctors use." (14 words) → 8/10.

Hook scores and any quality scores are measures of the plan's own
properties (clarity, specificity, sourcing), never a prediction of
YouTube performance. 10,000+ views/video remains an ambition, never
a guarantee.

## TTS calibration protocol — and its current status

**Status on this VM: UNMEASURED.** The constants in
`backend/utils/tts_calibration.py` are PLACEHOLDERS, not
measurements (`MEASURED = False`, provenance
"UNMEASURED — pending laptop synthesis"). Edge TTS was unreachable
from this VM, so the placeholder rate is derived from the repo's
existing caption-fallback pace (`_SECS_PER_WORD = 0.38` → 157.89
WPM) — a documented fallback rate, NOT a measured voice rate. The
planner's math is tested against labelled fixture durations; the
±10% check against LIVE synthesis is laptop acceptance L3, not a VM
test. Never present a placeholder as a measurement — `get_calibration()`
reports `measured: false` and the planner includes the provenance in
every plan.

**Protocol (plan Appendix C) — run this on the laptop to measure:**
1. Corpus: the 10 fixed sentences in `backend/scripts/calibrate_tts.py`
   (short/medium/long, with numbers, punctuation, a question, a CTA
   — BodyTruth-flavoured). Do not reword them: changing the corpus
   changes `CORPUS_SHA` and invalidates the constants.
2. Synthesize each sentence with the default Edge TTS voice
   (`en-US-GuyNeural` unless `EDGE_TTS_VOICE` is set — record the
   voice used) via the production `generate_edge_tts_sync()`.
3. Measure each MP3's duration with ffprobe. No estimation anywhere
   in this step.
4. Compute words/sec and chars/sec per sentence; take the median of
   each; record the worst per-sentence residual. The script writes
   the constants to `backend/utils/tts_calibration.py` with
   provenance: `WPM_MEDIAN`, `CHARS_PER_SEC`, `VOICE`,
   `MEASURED_AT`, `EDGE_TTS_VERSION`, `CORPUS_SHA`,
   `WORST_RESIDUAL_PCT`.
5. Re-measurement: `POST /api/creative/tts-calibration` repeats the
   corpus and logs old vs new constants; it never edits a constant
   by hand. `GET /api/creative/tts-calibration` shows the current
   constants + provenance.

**How the planner uses it:** per-beat duration = words in the beat ÷
measured WPM (chars/sec as a cross-check; if the two disagree by
>15% on a beat, the words-based figure wins and the disagreement is
logged). Beat durations sum to the planned total. Microsoft can
change the voice server-side, so stale constants are a known drift
risk — if L3 finds the estimate off by more than 10% on the laptop,
re-run the calibration endpoint and record the new constants; do not
adjust the constant by hand.

## The explicit-fallback rule

The Asset Router (`backend/utils/asset_router.py`) tiers, in order:
1. **Stock** — reuses `_search_pexels_video()` /
   `_search_pixabay_video()` from `video_pipeline.py`. A match sets
   `asset_source=stock`, `asset_status=matched`.
2. **Motion-plate** — the existing Pillow card builders. The router
   PROPOSES exactly one fallback per unmatched scene: a motion-plate
   carrying the scene's on-screen text, `asset_status=
   fallback-proposed`, `asset_ref=None`. Before it, ONE broader stock
   query is attempted once (its result recorded either way). The
   `max_non_stock_scenes = 2` cap is surfaced as a plan-level warning
   with the count, not applied silently.
3. **Cloud-AI hero** — `select_runway_model()`: hook scene or score
   ≥8, budget guardrail against true scene cost, approval-gated (the
   plan must mark hero scenes approved), ledgered via `record_costs()`.
   Hero only; never the default. No local tiers exist in Phase 2
   (SDXL/Wan are Phase 3 and do not appear in the router or the
   `asset_source` enum).

The rule, enforced in code and tests — not a convention:
- The router NEVER writes an `asset_ref` for an unmatched scene and
  NEVER substitutes silently. Unmatched → `asset_status="unmatched"`,
  `fallback_reason` set, Shot Plan scene updated, render blocked.
- The user approves the fallback in the Shot Plan UI/API; approval
  sets `fallback-approved` and records the decision in `job_events`.
  If the user instead edits the scene to a matched asset, the
  fallback is discarded with its reason kept in the scene history.
- Unapproved → `POST …/render` returns 400 with the scene ids +
  reasons; NO MP4 is produced; nothing is half-rendered; no TTS or
  stock spend has happened (the approval check runs BEFORE the render
  slot is acquired — the Phase 1 slot-before-TTS rule).
- The `RuntimeError` at `video_pipeline.py:3098-3099` stays as a
  last-resort guard (defense in depth) but is unreachable via the
  router path.

## Known limitation: Runway hero scenes cannot render in Phase 2

An approved RUNWAY hero scene CANNOT render in Phase 2 — the Runway
clip path is the disabled preview path (no stitching exists; its
repair is a 2–3d Phase 3+ decision, explicitly out of scope). If a
plan contains an approved hero scene, the render worker fails the
render VISIBLY: plan → `failed`, Generation → `failed`, with a clear
reason naming the hero scene (`Generation.error_message` +
`BatchJob.error_message` + a `job_events` row — `ShotPlan` has no
`error_message` column). There is no silent downgrade to stock and
no silent substitution. A plan that must render in Phase 2 uses
stock + fallback-approved motion-plate scenes only. (The E2E test
`backend/tests/test_phase2_e2e.py` is built exactly that way: stock
scenes + one fallback motion-plate scene, no hero scenes.)

## Endpoints

All under `/api/creative`, all behind `require_full_access_user`.

| Method + path | What it does |
|---|---|
| `POST /hooks` | Generate 5 scored hooks for a topic (1 Haiku call; dry-run returns 5 template hooks, $0). |
| `GET /hooks/{id}` | Fetch a stored hook set. |
| `POST /hooks/{id}/pick` | Pick (or edit + pick) a hook. |
| `POST /script` | Plan a script from topic + picked hook (1 Haiku call; dry-run uses the local template). |
| `GET /tts-calibration` | Current calibration constants + provenance (`measured` flag). |
| `POST /tts-calibration` | Re-run the calibration corpus, update constants, log old vs new. |
| `POST /story` | Story analysis for a topic/script (1 Haiku call). |
| `POST /visual` | Visual direction for a story (pure, no call). |
| `POST /evidence` | Evidence direction for a claim list (pure, no call). |
| `POST /plan` | The full chain (3 Haiku calls) + routing + Shot Plan draft persisted. |
| `GET /shot-plan/{id}` | Fetch a Shot Plan + its scenes. |
| `PUT /shot-plan/{id}` | Edit plan metadata. |
| `PUT /shot-plan/{id}/scenes/{scene_id}` | Edit one scene (sets `user_edited`). |
| `POST /shot-plan/{id}/scenes/{scene_id}/move` | Reorder by idx swap. |
| `POST /shot-plan/{id}/scenes/{scene_id}/approve-fallback` | Approve one proposed fallback (recorded in `job_events`). |
| `POST /shot-plan/{id}/approve` | Approve the plan (server-enforced: 400 + blocking scenes unless every scene is matched / fallback-approved). |
| `POST /shot-plan/{id}/render` | Render an approved plan (requires `Idempotency-Key`; starts the shot-plan worker). |
| `POST /shot-plan/{id}/route` | Re-run the Asset Router after edits (never re-routes settled scenes). |
| `GET /shot-plan/{id}/status` | Plan status + render-job status, for polling. |

## Dry-run

The dry-run brake is the same env predicate as the rest of the
product (`VIDEO_GENERATION_DRY_RUN == "1"`, non-overridable): when it
is on, the creative endpoints return template hooks / local planning
with ZERO Claude calls. A dry-run plan routes every scene to a
motion-plate fallback proposal (no stock search, no hero) and writes
no ledger row and no Generation anchor. A dry run stays genuinely
free — asserted by test, same pattern as
`backend/tests/test_dry_run_spend.py`.

## Costs

Every paid call is ledgered via `record_costs()` as
`provider="anthropic"` (planned from `max_tokens`, actual from the
response `usage`). Hero selections are ledgered as *planned* Runway
costs at route time; actuals land at render. The render worker
ledgers ElevenLabs actuals from the delivered provider (0 unless the
voice actually came from ElevenLabs) and Runway actuals (0 — no hero
scene can reach the worker). No new paid service, no new provider in
Phase 2.

## What Phase 2 does NOT do

- No GPU work (no torch/CUDA/NVENC/SDXL/Wan/Kokoro/Real-ESRGAN) —
  Phase 3, needs its own approval. Enforced by
  `backend/tests/test_phase2_no_gpu.py` (R7 guard).
- No Remotion install — Phase 4, conditional on its benchmark.
  Motion plates are the existing Pillow card builders, not Remotion
  compositions.
- No Runway repair, no ElevenLabs expansion, no new provider.
- No web verification of claims (the Evidence Director checks claims
  against sources supplied in the input and marks the rest) — web
  verification is a future capability, not a Phase 2 promise.
- The Runway `generate-from-preview` path is still live and NOT
  repaired, NOT built on (see the Phase 2 delivery report §8) —
  disabling it is a user decision.
- Frontend has zero test files — the Shot Plan UI is verified by Vite
  build + API tests + laptop check L3.
