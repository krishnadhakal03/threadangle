# ThreadAngle Remotion package

Own package (own `package.json`, `node_modules`) — its dependencies never
enter the FastAPI backend or the Vite frontend. Since task #140 it is
**no longer benchmark-only**: Gate 1 was re-decided **ADOPT-PARTIAL**
(see `docs/remotion-gate1.md`). Remotion renders motion-plate scenes only,
opt-in per video, behind `REMOTION_ENABLED` (default `0`).

## Templates (`src/compositions/`)

All 1080x1920 @ 30 fps; duration comes from the `durationInFrames` prop
(`calculateMetadata`). Reveal frames are scene-relative and computed by
`backend/utils/remotion_render.py` from real word timings.

| id | props |
|---|---|
| `DataPage` | `kicker, stat, headline, rows[{label, revealFrame}] (max 3), source, statRevealFrame, headlineRevealFrame, durationInFrames` — the stat pops in at full value (never a count-up) |
| `HookFirst` | `headline, subline, revealFrame, durationInFrames` |
| `EndCard` | `headline, subline, revealFrame, durationInFrames` (CTA) |
| `BenchmarkProbe` | none (toolchain probe, 3 s) |

Shared pieces (DotGrid, Fade, Pop, Rule, Tick, Source; navy `#0B1530` /
gold `#F5B942`) live in `src/components/common.tsx`. The font is bundled
at `public/fonts/NotoSans-ExtraBold.ttf` and loaded via `staticFile` —
no network at render time.

## Composition rules

Light only: flat colours, hard text shadows. No blur / backdrop-filter /
confetti, no `<Video>` (headless Chromium renders it black silently), no
CSS transform on an `<svg>` (inner elements only), mid-scene flashes
guarded with `if (frame < at) return null`. Safe zone: all text between
y=220 and y=1420.

## Install the toolchain

```sh
cd remotion && npm install && npx remotion browser ensure
npx tsc --noEmit        # typecheck
```

Registry note: the `overrides` block pins all `@babel/*` packages to
7.29.7 because the 7.29.17 tarballs 404 on registry.npmjs.org (seen
2026-12-02). Re-check before removing it.

## Render discipline

- Never render full production videos while testing: 1–2 stills
  (`npx remotion still`) or a 2 s low-res preview.
- Backend renders go through `render_remotion_segment`: takes
  `~/workspace/.render_lock` (waits on a fresh foreign lock, never
  stomps it), `TMPDIR=~/workspace/tmp_remotion` (never `/tmp`),
  ≤90-frame chunks with `--concurrency=1 --image-format=jpeg --muted`,
  ffmpeg concat, non-black luma assertion, per-chunk timeout
  (`REMOTION_CHUNK_TIMEOUT_S`, default 600).
- Manual probe:

```sh
TMPDIR=~/workspace/tmp_remotion npx remotion still src/index.ts DataPage \
  ~/workspace/tmp_remotion/dp.jpg --frame=60 --image-format=jpeg \
  --props=props.json
```
