"""Guard test for #146: tooling-skills adoption record, pinned installer, gitignore.

Fast, no network. Keeps the doc, installer, and .gitignore in sync.
"""
from __future__ import annotations

from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DOC = REPO / "docs" / "tooling-skills.md"
INSTALLER = REPO / "scripts" / "install-tooling-skills.sh"
GITIGNORE = REPO / ".gitignore"

TOOLS = ["ffmpeg-skill", "remotion-dev/skills", "Remocn"]
PINS = ["v4.40.16", "95b307d6c8b2", "dcb684f238c6"]
IGNORED_PATHS = [
    ".claude/skills/ffmpeg-skill/",
    ".claude/skills/remotion-*/",
    ".claude/skills/remocn/",
    ".claude/agents/scene-reviewer.md",
]


def test_doc_names_tools_and_pins():
    text = DOC.read_text(encoding="utf-8")
    for item in TOOLS + PINS:
        assert item in text, f"{item} missing from docs/tooling-skills.md"


def test_installer_exists_with_pins():
    assert INSTALLER.is_file()
    text = INSTALLER.read_text(encoding="utf-8")
    # Documented invocation is `bash scripts/install-tooling-skills.sh`
    # (docs/tooling-skills.md), so no executable bit is required; the
    # shebang keeps direct execution working where the bit is set.
    assert text.startswith("#!") and "bash" in text.splitlines()[0]
    assert "set -euo pipefail" in text
    for pin in PINS:
        assert pin in text, f"pin {pin} missing from installer"


def test_gitignore_covers_installed_paths():
    lines = {l.strip() for l in GITIGNORE.read_text(encoding="utf-8").splitlines()}
    for path in IGNORED_PATHS:
        assert path in lines, f"{path} not in .gitignore"
    assert ".claude/" not in lines, "do not ignore all of .claude/"
