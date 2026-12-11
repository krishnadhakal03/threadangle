# Tooling skills (#146)

Three maintained skill libraries adopted as **Claude Code agent tooling**.
They are **not** runtime dependencies and **not** shipped code: nothing in
`backend/requirements.txt` or `frontend/package.json` changes. Installed
content lives under `.claude/skills/` and `.claude/agents/scene-reviewer.md`,
is **gitignored, and is never committed** (ffmpeg-skill alone is ~120MB).
Hand-written skills/agents elsewhere in `.claude/` stay trackable.

Verified live Dec 11, 2026.

| Tool | Repo | License | Pin |
|---|---|---|---|
| ffmpeg-skill | kajisho5/ffmpeg-skill | MIT | tag `v4.40.16` (HEAD `b94e605d6ed5`, released Dec 10, 2026) |
| Remotion Agent Skills | remotion-dev/skills | none in repo (see below) | commit `95b307d6c8b2` (no tags; pushed Dec 7, 2026) |
| Remocn | Remocn/remocn | MIT | commit `dcb684f238c6` (no tags; pushed Dec 6, 2026) |

## Install

Pinned and idempotent; skips anything already at the right pin, fails loudly
on network/clone errors. Run from the repo root of any worktree.

**VM (bash):**
```bash
bash scripts/install-tooling-skills.sh
```

**Laptop (PowerShell)** — run the same script via Git Bash / WSL:
```powershell
& "C:\Program Files\Git\bin\bash.exe" scripts/install-tooling-skills.sh
# or: wsl bash scripts/install-tooling-skills.sh
```

Pins live as variables at the top of the script.

## 1. ffmpeg-skill

41 typed Python tools (stdlib only, offline, no API key) wrapping local
ffmpeg/ffprobe. Needs ffmpeg 6.1+ and Python 3.10+ (VM has 8.1.2). Installed as
a shallow clone at the tag into `.claude/skills/ffmpeg-skill` (root `SKILL.md`
is the entry); tools run as
`python3 .claude/skills/ffmpeg-skill/scripts/<tool>.py`. Upstream also offers
`npx ffmpeg-skill setup`; we use the pinned clone so the version is exact and
inspectable. The clone is ~120MB (demos/assets); sparse checkout is a future
optimization.

**Fit:** cuts, reframe, captions, loudness, delivery checks, and the
verify-after-render step for hand-built Shorts. Complements the product
pipeline; does not replace it.

**Smoke test** (real fire-drill hallway clip, 720x1280 HEVC HLG, 9.6s):
- probe 0.3s (detected HLG/bt2020)
- cut 5s lossless 2.5s (honest +0.067s packet precision)
- fit 1080x1920 51.9s (libx265, HDR preserved)
- color `--to-sdr` 29.2s (hable tonemap)
- caption karaoke `--platform youtube-shorts` 24.3s (placement measured;
  caption block bottom ~409px above frame bottom)
- loudness -14 LUFS 2.1s (measured -15.2, delta reported honestly)

Every writing tool self-verified its output (`verified: true` + measured
summary JSON). It refuses impossible requests with a fix hint (h264 on HLG
source → "run color.py --to-sdr first").

**Honest limits:**
- `--hw` NVENC on the VM silently falls back to CPU (`encode.hw: false`,
  encoder libx264, no loud note). Always check `encode.hw` in the output JSON.
- The NVENC-vs-835s-baseline comparison from #146 is laptop-only; the laptop is
  being returned, so it is deferred until a GPU machine exists again.
- Its Shorts caption margin (22% of frame height) is less conservative than
  our rule (text ≥500px above bottom, ≥220px below top). Pass `--margin` to
  match ours.

## 2. Official Remotion Agent Skills

First-party (Remotion team). **The repo has no LICENSE file** (GitHub detects
none); installed via Remotion's own documented method. Remotion itself is
source-available (companies need a paid license; fine for a solo user).

14 skills (version 4.0.549): remotion-best-practices (router), remotion-create,
remotion-markup, remotion-studio, remotion-render, remotion-maps,
remotion-elements, remotion-captions, remotion-saas, remotion-interactivity,
remotion-docs, remotion-license, remotion-upgrade, remotion-multimedia.

Install: shallow fetch at the pinned commit, copy `skills/*` into
`.claude/skills/`. Upstream routes (`npx remotion skills add`, inside a Remotion
project, or `npx skills add remotion-dev/skills`) install latest, unpinned; we
pin by commit. The installer records the pin in
`.claude/skills/remotion-best-practices/.tooling-pin`.

**Fit:** Remotion composition authoring (#140 templates); reduces API-guessing
loops. Changes authoring quality, not render speed.

**Smoke test:** Claude Code authored a 1080x1920 title-card composition in a
scratch project (remotion 4.0.528) using the skills: typecheck clean (needed
`@types/react`), still rendered first try, whole run 75s. Conventions applied:
inline `interpolate()` on style (no CSS transitions), CSS `scale` shorthand with
`output: 'perceptual-scale'`, `Interactive.Div` + string-literal composition id.

## 3. Remocn

935 MIT Remotion components via shadcn registry
(`https://remocn.dev/r/{name}.json`) plus a Claude Code plugin/skill/MCP
(`remocn.dev/mcp`, free, read-only).

Install (our route): from the pinned clone, copy
`plugins/remocn/skills/remocn` → `.claude/skills/remocn` and
`plugins/remocn/agents/scene-reviewer.md` → `.claude/agents/`. We deliberately
do **not** copy the workflow skills (`video`, `add`, `setup`, `changelog`) as
project skills: their names are generic and collision-prone. They are
namespaced (`/remocn:video` etc.) only via the plugin route, in interactive
Claude Code (unpinned, installs latest):
`/plugin install remocn --marketplace Remocn/remocn`.

Components install per Remotion project at use time: `components.json` with the
`@remocn` registry + `@/*` tsconfig path + `@` webpack alias in
`remotion.config.ts`, then `npx shadcn@latest add @remocn/<name> --yes`.

**Fit:** component library for data-page/stat beats (#140) plus scene-reviewer
stills QA before hand-off. Components are generic product-demo flavored, not
Shorts/health flavored.

**Smoke test:** setup + `shadcn add @remocn/blur-out-up` into the scratch
project (component + 3 registry deps as source files, no npm deps); composition
+ still rendered first try, typecheck clean; whole run ~110s.

**scene-reviewer smoke:** rendered frames 2/45/88 in ~45s and caught both real
defects (char-split gaps + serif fallback) with root cause in the component
source and concrete fixes; safe-zone check passed. Coverage limit: samples 3 of
90 frames.

**Friction / honest limits:**
- The README's own example `@remocn/blur-reveal` 404s (not in catalog); check
  `llms-components.txt` for real names.
- blur-out-up splits text per character with 0.25em margins ("4 5 %") and falls
  back to a serif font without Geist loaded. Component quality varies; inspect
  before use. It is an exit animation, not a reveal.
- Single `color` prop per instance.
- Skill canvas standard is 1280x720@60 vs our 1080x1920@30 (component timings
  worked at 30fps anyway).

## Updating pins

1. Edit the pin variables at the top of `scripts/install-tooling-skills.sh`
   and the Pin column/text in this doc (the guard test
   `backend/tests/test_tooling_skills_doc.py` keeps them in sync).
2. Delete the old install (`rm -rf .claude/skills/ffmpeg-skill` etc., or the
   relevant `.tooling-pin` marker) and re-run the installer.
3. Re-smoke-test before adopting; update the results above.
