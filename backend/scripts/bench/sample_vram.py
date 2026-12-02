"""Phase 3, Gate 9 — VRAM / RAM sampler for benchmark runs.

Samples ``nvidia-smi`` (VRAM used, MB) and psutil (RAM used, MB) every
2 s during a run; the max over the samples is the run's peak. This is
the plan §6.4 measurement method — peaks are sampled, never estimated
afterwards.

A machine with no NVIDIA driver has no ``nvidia-smi``: that is a
clear error (:class:`NoNvidiaSmiError`), never a crash and never a
silent zero. Callers that only need RAM (the P1 CPU pipeline) use
``require_vram=False`` and get ``peak_vram_mb=None``; callers that
need VRAM (P2/P3 GPU pipelines) use ``require_vram=True`` and fail
loudly when the hardware is absent.

Usage as a library (``run_bench.py`` drives it in a thread)::

    sampler = Sampler(interval_s=2.0, require_vram=True)
    sampler.start()
    ... render ...
    peaks = sampler.stop()  # {"peak_vram_mb": ..., "peak_ram_mb": ..., "samples": N}

Usage as a standalone probe (a second shell during a manual run)::

    python sample_vram.py --duration 120 --out peaks.json
    python sample_vram.py --stop-file stop.txt --out peaks.json
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

DEFAULT_INTERVAL_S = 2.0

# nvidia-smi query used everywhere (plan §6.4; same as the Gate 3–8
# micro-benchmark procedures). `nounits` keeps the output a plain int.
_NVIDIA_SMI_ARGS = [
    "--query-gpu=memory.used",
    "--format=csv,noheader,nounits",
]


class NoNvidiaSmiError(RuntimeError):
    """nvidia-smi is absent or unusable — no NVIDIA driver/GPU here."""


def find_nvidia_smi() -> str | None:
    """Path to nvidia-smi, or None when there is no NVIDIA driver."""
    return shutil.which("nvidia-smi")


def parse_nvidia_smi_memory_used(text: str) -> int | None:
    """Parse one ``nvidia-smi --query-gpu=memory.used`` output.

    Takes the first non-empty line and returns its integer MB value.
    Tolerates a trailing ``MiB`` unit (a non-``nounits`` invocation)
    and surrounding whitespace. Returns None when the output has no
    parseable line — the caller turns that into a clear error, never
    a silent zero.
    """
    for line in (text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.match(r"^(\d+)", line)
        if m:
            return int(m.group(1))
        return None
    return None


def query_vram_mb(nvidia_smi: str | None = None) -> int:
    """Current VRAM used (MB) from nvidia-smi.

    Raises :class:`NoNvidiaSmiError` when nvidia-smi is absent, and
    RuntimeError with the nvidia-smi stderr when it fails or its
    output cannot be parsed. Never returns a guessed value.
    """
    exe = nvidia_smi or find_nvidia_smi()
    if not exe:
        raise NoNvidiaSmiError(
            "nvidia-smi not found on PATH — no NVIDIA driver/GPU on "
            "this machine, so VRAM cannot be sampled. A GPU-pipeline "
            "benchmark (P2/P3) needs the laptop (Gate 0 smoke test "
            "S1); run a P1 (CPU) benchmark here instead, or install "
            "the NVIDIA driver first."
        )
    try:
        out = subprocess.run(
            [exe, *_NVIDIA_SMI_ARGS],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as exc:  # noqa: BLE001 — timeout, permission, ...
        raise NoNvidiaSmiError(f"nvidia-smi failed to run: {exc}") from exc
    if out.returncode != 0:
        raise NoNvidiaSmiError(
            "nvidia-smi exited non-zero: "
            f"{(out.stderr or '').strip()[:200]}"
        )
    value = parse_nvidia_smi_memory_used(out.stdout or "")
    if value is None:
        raise NoNvidiaSmiError(
            "nvidia-smi returned no parseable memory.used value: "
            f"{(out.stdout or '').strip()[:200]!r}"
        )
    return value


def query_ram_used_mb() -> int | None:
    """Current RAM used (MB): total minus available.

    psutil when installed; ``/proc/meminfo`` on Linux otherwise;
    None when neither works (e.g. Windows without psutil) — the
    caller records a NULL peak, never a guessed number.
    """
    try:
        import psutil  # type: ignore[import-not-found]  # optional dep

        mem = psutil.virtual_memory()
        return int((mem.total - mem.available) // (1024 * 1024))
    except Exception:  # noqa: BLE001 — psutil absent or unusable
        pass
    try:
        fields: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            m = re.match(r"(\w+):\s+(\d+)\s+kB", line)
            if m:
                fields[m.group(1)] = int(m.group(2))
        if "MemTotal" in fields:
            available = fields.get("MemAvailable", fields.get("MemFree", 0))
            return (fields["MemTotal"] - available) // 1024
    except Exception:  # noqa: BLE001 — not Linux, or unreadable
        pass
    return None


class Sampler:
    """Threaded VRAM/RAM sampler (2 s cadence, plan §6.4).

    ``require_vram=True`` raises :class:`NoNvidiaSmiError` from
    :meth:`start` when nvidia-smi is absent — a GPU-pipeline run
    must not start without its VRAM measurement. With
    ``require_vram=False`` a missing nvidia-smi only means
    ``peak_vram_mb`` comes back None (the P1 CPU pipeline still
    samples RAM).
    """

    def __init__(
        self,
        *,
        interval_s: float = DEFAULT_INTERVAL_S,
        require_vram: bool = False,
        nvidia_smi: str | None = None,
    ) -> None:
        self.interval_s = float(interval_s)
        self.require_vram = require_vram
        self.nvidia_smi = nvidia_smi
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._samples: list[dict] = []
        self._vram_failed = False

    @property
    def samples(self) -> list[dict]:
        """Samples so far (each: {"t": epoch, "vram_mb": int|None,
        "ram_mb": int|None}). A copy — reading never mutates state."""
        return [dict(s) for s in self._samples]

    def _sample_once(self) -> dict:
        sample: dict = {"t": time.time(), "vram_mb": None, "ram_mb": None}
        if not self._vram_failed:
            try:
                sample["vram_mb"] = query_vram_mb(self.nvidia_smi)
            except NoNvidiaSmiError:
                # Absent mid-run (driver died?) — stop asking, keep
                # sampling RAM; the peak reports what was measured.
                self._vram_failed = True
        try:
            sample["ram_mb"] = query_ram_used_mb()
        except Exception:  # noqa: BLE001 — RAM probe must not kill a run
            sample["ram_mb"] = None
        return sample

    def _loop(self) -> None:
        while not self._stop.wait(self.interval_s):
            self._samples.append(self._sample_once())

    def start(self) -> None:
        """Start sampling (one immediate sample, then every interval).

        Raises :class:`NoNvidiaSmiError` when ``require_vram`` is
        set and nvidia-smi is absent — before the run starts.
        """
        if self.require_vram:
            # Fail fast, before the render burns minutes: one probe now.
            query_vram_mb(self.nvidia_smi)
        self._samples.append(self._sample_once())
        self._thread = threading.Thread(
            target=self._loop, name="bench-vram-sampler", daemon=True
        )
        self._thread.start()

    def stop(self) -> dict:
        """Stop sampling and return the peaks.

        ``{"peak_vram_mb": int|None, "peak_ram_mb": int|None,
        "samples": int, "vram_samples": int, "ram_samples": int}`` —
        a peak is None when that probe never returned a value.
        """
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_s + 5)
        vram = [s["vram_mb"] for s in self._samples if s["vram_mb"] is not None]
        ram = [s["ram_mb"] for s in self._samples if s["ram_mb"] is not None]
        return {
            "peak_vram_mb": max(vram) if vram else None,
            "peak_ram_mb": max(ram) if ram else None,
            "samples": len(self._samples),
            "vram_samples": len(vram),
            "ram_samples": len(ram),
        }


def sample_for_duration(
    duration_s: float,
    *,
    interval_s: float = DEFAULT_INTERVAL_S,
    require_vram: bool = True,
    nvidia_smi: str | None = None,
) -> dict:
    """Sample for a fixed duration; returns the same dict as
    :meth:`Sampler.stop` (plus the duration). The standalone-CLI path."""
    sampler = Sampler(
        interval_s=interval_s, require_vram=require_vram, nvidia_smi=nvidia_smi
    )
    sampler.start()
    time.sleep(max(0.0, float(duration_s)))
    result = sampler.stop()
    result["duration_s"] = float(duration_s)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sample VRAM (nvidia-smi) + RAM every 2s; report peaks."
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_S,
        help="sampling cadence in seconds (default 2.0, plan §6.4)",
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--duration", type=float, help="sample this many seconds")
    target.add_argument(
        "--stop-file",
        help="sample until this file appears, then stop",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="write the peaks JSON here (default: print to stdout)",
    )
    parser.add_argument(
        "--allow-no-vram",
        action="store_true",
        help="do not fail when nvidia-smi is absent (RAM only; "
        "peak_vram_mb will be null)",
    )
    args = parser.parse_args(argv)
    sampler = Sampler(
        interval_s=args.interval,
        require_vram=not args.allow_no_vram,
        nvidia_smi=None,
    )
    try:
        sampler.start()
    except NoNvidiaSmiError as exc:
        print(f"[sample_vram] ERROR: {exc}", file=sys.stderr)
        return 2
    if args.duration is not None:
        time.sleep(max(0.0, args.duration))
    else:
        stop_path = Path(args.stop_file)
        while not stop_path.exists():
            time.sleep(0.5)
    result = sampler.stop()
    if args.duration is not None:
        result["duration_s"] = float(args.duration)
    text = json.dumps(result, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(f"[sample_vram] peaks written to {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
