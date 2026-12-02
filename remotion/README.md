# ThreadAngle Remotion package — Phase 4 benchmark only (Gate 0)

Own package (own `package.json`, own `node_modules`) — its
dependencies never enter the FastAPI backend or the Vite
frontend. No integration code exists yet: the Gate 1 benchmark
decides ADOPT / ADOPT-PARTIAL / REJECT, and only what it
justifies gets built (Gates 3–4).

## Contents (Gate 0)

- `src/compositions/BenchmarkProbe.tsx` — the ONE minimal light
  composition: flat background, one title line, one caption
  line. No `<Video>`, no blur, no backdrop-filter, no confetti.
- `src/components/` — empty placeholder; shared components
  (`KineticCaption`, `TitleCard`, `StatVisual`, `EndCard`,
  `Transition`) arrive in Gate 4 only if adopted.
- `remotion.config.ts` — jpeg frames, concurrency 1, overwrite.
- `package.json` / `package-lock.json` — exact pinned versions
  (§5 of the Phase 4 plan): Remotion 4.0.548, React 19.2.4,
  TypeScript 5.9.3 (latest 5.x at install time).

## Registry defect workaround — read before touching `overrides`

On 2026-12-02 the install failed three times: npm resolves the
`@babel` 7.x line to `latest-7` (7.29.17), but the 7.29.17
tarballs 404 on registry.npmjs.org while the 7.29.7 tarballs
return HTTP 200 (verified per package with `curl -I`). The
`overrides` block pins all 16 `@babel/*` packages in the tree to
7.29.7. Re-check before removing it: delete `overrides`, run
`npm install --package-lock-only`, and confirm no 7.29.17 entry
remains in `package-lock.json`. If the registry carries 7.29.17
tarballs again (or a later 7.x), the overrides can go.

## Browser

Chrome Headless Shell lives in `node_modules/.remotion`
(~243 MB unpacked, pulled once with `npx remotion browser
ensure`, ~102 MB download). It is git-ignored with the rest of
`node_modules/`.

## Probe (Gate 0, this VM)

```sh
TMPDIR=~/workspace/tmp_remotion npx remotion render BenchmarkProbe \
  ~/workspace/tmp_remotion/benchmark_probe.mp4 \
  --concurrency=1 --image-format=jpeg --muted
```

Wall time on this VM (1.5 shared CPUs): 1m26s for the 3-second
segment — a toolchain proof, not a benchmark number. Full
evidence: `~/workspace/threadangle-plan/phase4-gates/gate0-report.md`.
