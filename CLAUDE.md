# CLAUDE.md — Threadangle

## Stack
- **Backend:** FastAPI — `backend/`
- **Frontend:** React + Tailwind — `frontend/`
- **Video engine:** Remotion — `remotion/`
- **Scripts:** Python — `scripts/`

## Working Architecture
- **Claude Chat:** planning and ticket drafting.
- **Claude Code (VS Code):** coding, local testing, GitHub issue management (`gh` CLI).
- **Cowork:** non-code documents, PDFs, marketing roadmaps.

## Local Startup & Testing Rules
- Always boot local services with `START_LOCAL.bat` and shut them down cleanly with `STOP_LOCAL.bat`.
- Always run backend `pytest` or API checks before modifying frontend code.
- For `remotion/` changes, ONLY render 1–2 test frames (`npx remotion still`) or a 2-second low-res preview. Never render full production videos during testing.
- Read `TESTING_INSTRUCTIONS.md` and `FRONTEND_AUTO_POSTING_TESTS.md` before writing new tests.

## Git Rules
- Active branch: `feature/batch6-hook-visual`.
- Make small, atomic commits after local tests pass.

## Tooling skills
- Claude Code tooling (not runtime deps): ffmpeg-skill, official Remotion skills, Remocn + scene-reviewer.
- Record, pins, limits: `docs/tooling-skills.md`. Install/refresh with `bash scripts/install-tooling-skills.sh` (pinned, idempotent).
- Installed content under `.claude/skills/` is gitignored — never commit it.
