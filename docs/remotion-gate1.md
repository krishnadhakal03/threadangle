# Remotion Gate 1 — verdict: ADOPT-PARTIAL (task #140)

Re-decided on VM evidence (the laptop benchmark will never run — the
laptop was returned).

## Evidence (this VM, 1.5 shared CPUs)

- v4 full-video Remotion render: **835 s for a 38.7 s video ≈ 21.6×
  realtime**.
- #147 pipeline shares for the ffmpeg path (28.9 s video, ~120 s total):
  assemble 32 %, asset_prep 29 %, finalize 28 %, tts 11 %. No single
  dominant stage a full-Remotion path could replace.
- #146 smoke stills (Remotion segment renders on this VM): 75 s / 110 s
  including browser startup.
- Motion-plate scenes are the weak visual (headline-only Pillow cards);
  Remotion segment renders for them are proven on this VM.
- Measured after embedding (Dec 11 e2e, product flow): 4 Remotion
  segments (11.4 s of video) rendered in **90.5 s ≈ 8× realtime**
  (~22.6 s per ~3 s segment incl. bundling/startup), recorded as the
  `asset_prep.remotion` stage row. Whole render 201.7 s vs 119.7 s
  for the same plan on plates — opt-in cost is real but bounded, and
  QA T1–T8 + C4 reveal check passed with the stats on screen.

## Verdict

| | |
|---|---|
| Adopted | Remotion replaces **motion-plate scenes only**, **opt-in per video** (`motion_engine=remotion` on the form). Templates: `DataPage`, `HookFirst`, `EndCard`. |
| Rejected | Remotion as the primary / full-video path on the VM (21.6× realtime fails the spirit of the Gate 1 bar and ffmpeg has no dominant stage to replace). |
| Default | ffmpeg stays primary. |

## Flag discipline

- `REMOTION_ENABLED=0` is the default. Flip it **only on the user's
  word**.
- Flag off, or `motion_engine` absent / `ffmpeg`: the current plate path
  runs unchanged and no Remotion code (or extra whisper pass) runs.
- `motion_engine=remotion` with the flag off: logged loudly, plates are
  used, and the export metadata records it (`remotion.enabled=false`,
  one fallback per motion-plate scene).
- Any Remotion failure on a scene falls back to the Pillow plate for that
  scene, recorded in `remotion.fallbacks`.

## Behaviour notes

- Reveal timing follows the #141 rule: reveals derive from whisper word
  timings of the narration (run before asset_prep, only when Remotion
  scenes are selected). Unanchored reveals fall to the last narration
  word of the scene — never early. QA C4 checks them.
- Render discipline: `~/workspace/.render_lock`, `TMPDIR` under
  `~/workspace/tmp_remotion`, ≤90-frame muted JPEG chunks, concurrency 1,
  non-black frame assertion, per-chunk timeout.
