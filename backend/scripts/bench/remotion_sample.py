"""Phase 4, Gate 0 — RAM + CPU sampler for the Remotion benchmark.

Samples RAM (psutil when installed, ``/proc/meminfo`` on Linux
otherwise — same fallback as ``sample_vram.py``) and CPU % of the
whole machine every 2 s during a render; the max over the samples
is the run's peak. This is the plan §6.4 measurement method —
peaks are sampled, never estimated afterwards.

VRAM sampling is REUSED from ``sample_vram.py`` where a GPU is
present (``query_vram_mb`` / :class:`NoNvidiaSmiError`): this
module does not re-implement the nvidia-smi query. Absent
nvidia-smi is a clear error (:class:`NoNvidiaSmiError`), never a
silent zero — callers that need VRAM pass ``require_vram=True``
and fail loudly; callers that only need RAM/CPU (the Remotion
benchmark records RAM + CPU per render; VRAM is a laptop-only
extra) pass ``require_vram=False`` and get ``peak_vram_mb=None``.

CPU % is measured the same way psutil measures it:
``psutil.cpu_percent(interval=...)`` (system-wide, 0–100 per
logical CPU summed — i.e. up to 100 * cpu_count on a loaded
multi-core box; the benchmark records the raw value and the
runbook states the core count beside it). Without psutil, Linux
falls back to ``/proc/stat`` deltas; without either, the CPU
peak is None (recorded as NULL, never guessed).

Usage as a library (``run_remotion_bench.py`` drives it in a thread)::

    sampler = RemotionSampler(interval_s=2.0, require_vram=False)
    sampler.start()
    ... render ...
    peaks = sampler.stop()  # {"peak_ram_mb": ..., "peak_cpu_pct": ...,
                            #  "peak_vram_mb": None, "samples": N}

Usage as a standalone probe (a second shell during a manual run)::

    python remotion_sample.py --duration 30 --out peaks.json
    python remotion_sample.py --duration 30 --require-vram --out peaks.json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from pathlib import Path

_BENCH_DIR = Path(__file__).resolve().parent
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

from sample_vram import NoNvidiaSmiError, query_vram_mb  # noqa: E402

DEFAULT_INTERVAL_S = 2.0


def _psutil():
    """The psutil module, or None when it is not installed."""
    try:
        import psutil  # type: ignore[import-not-found]

        return psutil
    except Exception:  # noqa: BLE001 — psutil absent or unusable
        return None


def query_ram_used_mb() -> int | None:
    """Current RAM used (MB): total minus available.

    psutil when installed; ``/proc/meminfo`` on Linux otherwise
    (same fallback as ``sample_vram.query_ram_used_mb``); None when
    neither works — the caller records a NULL peak, never a guessed
    number.
    """
    psutil = _psutil()
    if psutil is not None:
        try:
            mem = psutil.virtual_memory()
            return int((mem.total - mem.available) // (1024 * 1024))
        except Exception:  # noqa: BLE001 — psutil unusable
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


def _proc_stat_cpu_times() -> tuple[int, int] | None:
    """(total, idle) jiffies from /proc/stat, or None when unreadable."""
    try:
        first = Path("/proc/stat").read_text(encoding="utf-8").splitlines()[0]
        parts = first.split()
        if parts[0] != "cpu":
            return None
        values = [int(v) for v in parts[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return sum(values), idle
    except Exception:  # noqa: BLE001 — not Linux, or unreadable
        return None


class CpuProbe:
    """One CPU-% probe: psutil when installed, /proc/stat deltas
    on Linux otherwise, None when neither works.

    ``sample()`` returns the system-wide CPU % since the previous
    call (first call returns None — there is no previous sample to
    compare against — and establishes the baseline).
    """

    def __init__(self) -> None:
        self._psutil = _psutil()
        self._psutil_baselined = False
        self._last_stat: tuple[int, int] | None = None

    def sample(self) -> float | None:
        if self._psutil is not None:
            try:
                # interval=None: non-blocking, % since the last call.
                # The first call has no baseline — return None and
                # mark baselined so the next call reports a real value.
                value = float(self._psutil.cpu_percent(interval=None))
                if not self._psutil_baselined:
                    self._psutil_baselined = True
                    return None
                return value
            except Exception:  # noqa: BLE001 — psutil unusable
                self._psutil = None
        current = _proc_stat_cpu_times()
        if current is None or self._last_stat is None:
            self._last_stat = current
            return None
        prev_total, prev_idle = self._last_stat
        total, idle = current
        self._last_stat = current
        delta_total = total - prev_total
        delta_idle = idle - prev_idle
        if delta_total <= 0:
            return None
        return round(100.0 * (delta_total - delta_idle) / delta_total, 1)


class RemotionSampler:
    """Threaded RAM/CPU (+ optional VRAM) sampler (2 s cadence,
    plan §6.4).

    ``require_vram=True`` raises :class:`NoNvidiaSmiError` from
    :meth:`start` when nvidia-smi is absent — a run that needs its
    VRAM measurement must not start without it. With
    ``require_vram=False`` a missing nvidia-smi only means
    ``peak_vram_mb`` comes back None (the Remotion benchmark's
    RAM + CPU measurement still runs).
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
        self._cpu = CpuProbe()

    @property
    def samples(self) -> list[dict]:
        """Samples so far (each: {"t": epoch, "ram_mb": int|None,
        "cpu_pct": float|None, "vram_mb": int|None}). A copy —
        reading never mutates state."""
        return [dict(s) for s in self._samples]

    def _sample_once(self) -> dict:
        sample: dict = {
            "t": time.time(),
            "ram_mb": None,
            "cpu_pct": None,
            "vram_mb": None,
        }
        if not self._vram_failed:
            try:
                sample["vram_mb"] = query_vram_mb(self.nvidia_smi)
            except NoNvidiaSmiError:
                # Absent mid-run (driver died?) — stop asking, keep
                # sampling RAM/CPU; the peak reports what was measured.
                self._vram_failed = True
        try:
            sample["ram_mb"] = query_ram_used_mb()
        except Exception:  # noqa: BLE001 — RAM probe must not kill a run
            sample["ram_mb"] = None
        try:
            sample["cpu_pct"] = self._cpu.sample()
        except Exception:  # noqa: BLE001 — CPU probe must not kill a run
            sample["cpu_pct"] = None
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
            target=self._loop, name="remotion-bench-sampler", daemon=True
        )
        self._thread.start()

    def stop(self) -> dict:
        """Stop sampling and return the peaks.

        ``{"peak_ram_mb": int|None, "peak_cpu_pct": float|None,
        "peak_vram_mb": int|None, "samples": int,
        "ram_samples": int, "cpu_samples": int, "vram_samples": int}``
        — a peak is None when that probe never returned a value.
        """
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval_s + 5)
        ram = [s["ram_mb"] for s in self._samples if s["ram_mb"] is not None]
        cpu = [s["cpu_pct"] for s in self._samples if s["cpu_pct"] is not None]
        vram = [s["vram_mb"] for s in self._samples if s["vram_mb"] is not None]
        return {
            "peak_ram_mb": max(ram) if ram else None,
            "peak_cpu_pct": max(cpu) if cpu else None,
            "peak_vram_mb": max(vram) if vram else None,
            "samples": len(self._samples),
            "ram_samples": len(ram),
            "cpu_samples": len(cpu),
            "vram_samples": len(vram),
        }


def sample_for_duration(
    duration_s: float,
    *,
    interval_s: float = DEFAULT_INTERVAL_S,
    require_vram: bool = False,
    nvidia_smi: str | None = None,
) -> dict:
    """Sample for a fixed duration; returns the same dict as
    :meth:`RemotionSampler.stop` (plus the duration). The standalone-
    CLI path."""
    sampler = RemotionSampler(
        interval_s=interval_s, require_vram=require_vram, nvidia_smi=nvidia_smi
    )
    sampler.start()
    time.sleep(max(0.0, float(duration_s)))
    result = sampler.stop()
    result["duration_s"] = float(duration_s)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Sample RAM + CPU (and VRAM when present) every 2s; "
        "report peaks."
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_S,
        help="sampling cadence in seconds (default 2.0, plan §6.4)",
    )
    parser.add_argument("--duration", type=float, required=True,
                        help="sample this many seconds")
    parser.add_argument(
        "--out",
        default=None,
        help="write the peaks JSON here (default: print to stdout)",
    )
    parser.add_argument(
        "--require-vram",
        action="store_true",
        help="fail when nvidia-smi is absent (default: RAM + CPU only; "
        "peak_vram_mb will be null)",
    )
    args = parser.parse_args(argv)
    sampler = RemotionSampler(
        interval_s=args.interval,
        require_vram=args.require_vram,
        nvidia_smi=None,
    )
    try:
        sampler.start()
    except NoNvidiaSmiError as exc:
        print(f"[remotion_sample] ERROR: {exc}", file=sys.stderr)
        return 2
    time.sleep(max(0.0, args.duration))
    result = sampler.stop()
    result["duration_s"] = float(args.duration)
    text = json.dumps(result, indent=2, sort_keys=True)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
        print(f"[remotion_sample] peaks written to {args.out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
