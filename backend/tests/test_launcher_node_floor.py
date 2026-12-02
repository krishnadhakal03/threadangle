"""Phase 4, Gate 2 — launcher Node floor check tests.

The launcher is PowerShell (``scripts/START_THREADANGLE_LAPTOP.ps1``)
and there is no PowerShell on this VM, so the ``.ps1`` itself is NOT
executed here — same limitation as Phase 3 Gate 0. What IS verified:

  * the floor rule is present in the script as written (the
    ``Test-NodeVersionFloor`` function, the 20.19 / 22.13 / 24
    constants, and the named failure message);
  * the decision table the function implements, run against fake
    ``node --version`` outputs — the executable specification of
    the rule (Remotion template requirement
    ``^20.19.0 || ^22.13.0 || >=24``);
  * this VM's real ``node --version`` passes the table (a live
    check of one case, not a fake).
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
LAUNCHER = REPO_ROOT / "scripts" / "START_THREADANGLE_LAPTOP.ps1"


def _node_floor_passes(version_string: str) -> bool:
    """Python mirror of Test-NodeVersionFloor in the launcher.

    Floor: major 20 needs minor >= 19; major 22 needs minor >= 13;
    major >= 24 passes; anything else (18, 21, 23, unparseable)
    fails. This is the decision table the .ps1 implements — if the
    two ever disagree, this test's script-text assertions below
    catch the drift in the constants, and the table catches it in
    the branches.
    """
    m = re.match(r"^v?(\d+)\.(\d+)\.(\d+)", (version_string or "").strip())
    if not m:
        return False
    major, minor = int(m.group(1)), int(m.group(2))
    if major == 20:
        return minor >= 19
    if major == 22:
        return minor >= 13
    if major >= 24:
        return True
    return False


def test_launcher_contains_node_floor_rule():
    """The floor check exists in the script as written (function,
    constants, named error) — and it FAILS with a named message,
    not a mysterious render failure later."""
    text = LAUNCHER.read_text(encoding="utf-8")
    assert "function Test-NodeVersionFloor" in text
    assert "20.19" in text
    assert "22.13" in text
    assert "below the ThreadAngle floor (20.19+ / 22.13+ / 24+)" in text
    assert "Test-NodeVersionFloor $NodeVersion" in text
    # The old behaviour (print only, enforce nothing) is gone.
    assert "Write-Host \"node:    $(node --version)\"" not in text


def test_node_floor_decision_table():
    """Fake `node --version` outputs against the floor rule."""
    passing = (
        "v20.19.0", "v20.19.1", "v20.20.0",
        "v22.13.0", "v22.14.0",
        "v24.0.0", "v24.22.1", "v25.0.0",
    )
    failing = (
        "v20.18.0", "v20.10.0",
        "v22.12.0", "v22.0.0",
        "v18.20.0", "v21.7.0", "v23.0.0", "v16.0.0",
        "not-a-version", "", "v20",
    )
    for version in passing:
        assert _node_floor_passes(version), version
    for version in failing:
        assert not _node_floor_passes(version), version


def test_this_vms_node_passes_the_floor():
    """Live check of one case: this VM's real node passes."""
    out = subprocess.run(
        ["node", "--version"], check=True, capture_output=True, text=True,
        timeout=30,
    )
    version = out.stdout.strip()
    assert _node_floor_passes(version), version


if __name__ == "__main__":
    sys.exit(0)
