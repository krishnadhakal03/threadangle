"""Gate 0 — GPU probe for the ThreadAngle laptop smoke test (Phase 3).

Prints torch / CUDA facts for the OMEN laptop: torch version, whether
CUDA is available, the device name, and total VRAM in MB. Exits 0 only
when CUDA is available.

Called by ``scripts/gpu_smoke_test.ps1`` (checks S4/S5) using the
``backend\\venv-gpu`` interpreter, where torch cu128 lives.

torch is imported INSIDE ``main()`` only — importing this module never
requires torch, so it is safe to import (or py_compile) on a machine
with no GPU and no torch installed.
"""
from __future__ import annotations

import sys


def main() -> int:
    try:
        import torch
    except ImportError as exc:
        print(f"torch import failed: {exc}")
        return 1

    print(f"torch version: {torch.__version__}")
    available = torch.cuda.is_available()
    print(f"cuda available: {available}")
    if not available:
        print("device name: no-gpu")
        return 1

    print(f"device name: {torch.cuda.get_device_name(0)}")
    total_mb = torch.cuda.get_device_properties(0).total_memory // 1024 // 1024
    print(f"total memory MB: {total_mb}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
