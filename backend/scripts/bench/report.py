"""Phase 3, Gate 9 — benchmark report generator.

Reads the ``benchmark_runs`` rows and writes the markdown benchmark
report (default: ``~/workspace/threadangle-plan/phase3-gates/
benchmark-report.md``, overridable with ``--out``).

It REFUSES to generate with missing rows (plan Appendix C): the 10
expected rows are 3 pipelines x 3 durations + 1 repeat of the 30s
local-only (P2) run. A missing row exits non-zero and names exactly
which pipeline/duration rows are missing — a half-finished benchmark
never produces a report that looks complete. Visual scores and
manual-correction times may still be NULL (the phone review happens
after the runs); those are shown as "not scored yet", not as missing
rows.

The report restates the §6.5 pass bars with the measured numbers
beside each one, and the RAM decision (§6.6) made by measurement:
peak RAM > 13 GB on any run → 32GB required before Phase 4;
otherwise 16 GB is sufficient and the upgrade stays optional.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))
_BENCH_DIR = Path(__file__).resolve().parent
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

from run_bench import EXPECTED_RUNS, fetch_rows, resolve_db_path  # noqa: E402

DEFAULT_OUT = (
    Path.home()
    / "workspace"
    / "threadangle-plan"
    / "phase3-gates"
    / "benchmark-report.md"
)

RAM_LIMIT_MB = 13 * 1024  # 13 GB — the §6.5 bar (and §6.6 decision line)
VRAM_LIMIT_MB = 7200  # §6.5 bar; Wan is the documented exception (§5)
LOCAL_ONLY_30S_LIMIT_S = 15 * 60  # §6.5: local-only 30s ≤ 15 min
HYBRID_30S_LIMIT_S = 10 * 60  # §6.5: hybrid 30s ≤ 10 min
HYBRID_30S_COST_LIMIT_USD = 0.50  # §6.5: hybrid 30s ≤ $0.50


class IncompleteBenchmarkError(RuntimeError):
    """Raised when rows are missing; carries the missing runs."""

    def __init__(self, missing: list[tuple[str, int, int]]) -> None:
        self.missing = missing
        names = ", ".join(
            f"{p}/{d}s" + (" (repeat)" if o == 2 else "")
            for p, d, o in missing
        )
        super().__init__(
            f"benchmark is incomplete — {len(missing)} run(s) missing: "
            f"{names}. Run them (see benchmark-runbook.md) before "
            "generating the report."
        )


def find_missing_rows(rows: list[dict]) -> list[tuple[str, int, int]]:
    """Expected (pipeline, duration, occurrence) triples with no row.

    Occurrence k is present iff at least k rows exist for that
    pipeline/duration — the P2/30s repeat needs TWO rows.
    """
    missing: list[tuple[str, int, int]] = []
    for pipeline, duration, occurrence in EXPECTED_RUNS:
        count = sum(
            1
            for r in rows
            if r["pipeline"] == pipeline and r["duration_s"] == duration
        )
        if count < occurrence:
            missing.append((pipeline, duration, occurrence))
    return missing


def check_complete(rows: list[dict]) -> None:
    """Raise IncompleteBenchmarkError naming the missing rows."""
    missing = find_missing_rows(rows)
    if missing:
        raise IncompleteBenchmarkError(missing)


def _row_for(rows: list[dict], pipeline: str, duration: int, occurrence: int = 1) -> dict | None:
    matches = [
        r for r in rows
        if r["pipeline"] == pipeline and r["duration_s"] == duration
    ]
    matches.sort(key=lambda r: r["id"])
    return matches[occurrence - 1] if len(matches) >= occurrence else None


def _fmt(value, suffix: str = "", ndigits: int = 1) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{ndigits}f}{suffix}"
    return f"{value}{suffix}"


def _pass_bar_checks(rows: list[dict]) -> list[tuple[str, str, str]]:
    """(bar, verdict, measured detail) for each §6.5 engine pass bar."""
    checks: list[tuple[str, str, str]] = []
    p2_30 = _row_for(rows, "P2", 30)
    p2_30_repeat = _row_for(rows, "P2", 30, occurrence=2)
    p3_30 = _row_for(rows, "P3", 30)

    # 9/9 watchable (a row exists + an output file was recorded).
    missing_output = [
        f"{r['pipeline']}/{r['duration_s']}s"
        for r in rows
        if r["output_mb"] is None
    ]
    checks.append((
        "9/9 watchable 1080×1920 MP4s with captions + audio",
        "PASS" if not missing_output else "CHECK",
        "all 10 rows have an output file recorded"
        if not missing_output
        else f"no output file recorded for: {', '.join(missing_output)} "
        "(watchability was judged at review — see visual scores)",
    ))

    # VRAM ≤ 7,200 MB (Wan excepted per §5 — the exception is recorded
    # per run in the runbook, not inferred here).
    vram = [r["peak_vram_mb"] for r in rows if r["peak_vram_mb"] is not None]
    worst = max(vram) if vram else None
    checks.append((
        "VRAM ≤ 7,200 MB (Wan excepted per §5)",
        "PASS" if worst is not None and worst <= VRAM_LIMIT_MB else "FAIL",
        f"peak VRAM across runs: {worst} MB"
        if worst is not None
        else "no VRAM peaks recorded (nvidia-smi sampling failed?)",
    ))

    # Zero OOM — proxied by zero failures in job_events for the runs.
    total_failures = sum(r["failures"] or 0 for r in rows)
    total_retries = sum(r["retries"] or 0 for r in rows)
    checks.append((
        "Zero OOM",
        "PASS" if total_failures == 0 else "FAIL",
        f"failures={total_failures} retries={total_retries} across all "
        "runs (counted from job_events; an OOM would surface here as "
        "a failed run — check the run's job_events detail to confirm)",
    ))

    # RAM ≤ 13 GB.
    ram = [r["peak_ram_mb"] for r in rows if r["peak_ram_mb"] is not None]
    worst_ram = max(ram) if ram else None
    checks.append((
        "RAM ≤ 13 GB",
        "PASS" if worst_ram is not None and worst_ram <= RAM_LIMIT_MB else "FAIL",
        f"peak RAM across runs: {worst_ram} MB"
        if worst_ram is not None
        else "no RAM peaks recorded",
    ))

    # Local-only 30s ≤ 15 min.
    wall = p2_30["wall_s"] if p2_30 and p2_30.get("wall_s") is not None else None
    checks.append((
        "Local-only 30s ≤ 15 min",
        "PASS" if wall is not None and wall <= LOCAL_ONLY_30S_LIMIT_S else "FAIL",
        f"P2/30s wall: {_fmt(wall, 's')}"
        + (f" (repeat: {_fmt(p2_30_repeat['wall_s'], 's')})"
           if p2_30_repeat and p2_30_repeat.get("wall_s") is not None else ""),
    ))

    # Hybrid 30s ≤ 10 min.
    wall = p3_30["wall_s"] if p3_30 and p3_30.get("wall_s") is not None else None
    checks.append((
        "Hybrid 30s ≤ 10 min",
        "PASS" if wall is not None and wall <= HYBRID_30S_LIMIT_S else "FAIL",
        f"P3/30s wall: {_fmt(wall, 's')}",
    ))

    # Hybrid 30s ≤ $0.50.
    cost = p3_30["cost_usd_actual"] if p3_30 else None
    checks.append((
        "Hybrid 30s ≤ $0.50 (vs ~$3.78 all-Runway baseline)",
        "PASS" if cost is not None and cost <= HYBRID_30S_COST_LIMIT_USD else "FAIL",
        f"P3/30s cost (ledger actual): "
        f"{f'${cost:.4f}' if cost is not None else '— (actuals pending)'}",
    ))

    # Visual score within 1 point across pipelines.
    scores = [
        (d, [r["visual_score"] for r in rows
             if r["duration_s"] == d and r["visual_score"] is not None])
        for d in (30, 60, 90)
    ]
    unscored = [d for d, s in scores if len(s) < 3]
    gaps = {d: (max(s) - min(s)) for d, s in scores if len(s) == 3}
    if unscored:
        checks.append((
            "Visual score within 1 point across pipelines",
            "PENDING",
            "unscored durations: "
            + ", ".join(f"{d}s" for d in unscored)
            + " — score every run on the phone, then regenerate",
        ))
    else:
        worst_gap = max(gaps.values())
        checks.append((
            "Visual score within 1 point across pipelines",
            "PASS" if worst_gap <= 1 else "FAIL",
            "gaps: " + ", ".join(f"{d}s: {g}" for d, g in sorted(gaps.items())),
        ))
    return checks


def _decision_table_outcomes(rows: list[dict]) -> list[tuple[str, str]]:
    """§6.5 decision table, applied to the measured rows."""
    outcomes: list[tuple[str, str]] = []
    p2_30 = _row_for(rows, "P2", 30)
    ram = [r["peak_ram_mb"] for r in rows if r["peak_ram_mb"] is not None]
    worst_ram = max(ram) if ram else None
    p3_30 = _row_for(rows, "P3", 30)

    wall = p2_30["wall_s"] if p2_30 and p2_30.get("wall_s") is not None else None
    if wall is not None and wall > LOCAL_ONLY_30S_LIMIT_S:
        outcomes.append((
            "Local-only 30s > 15 min",
            "TRIGGERED — diagnose the slowest stage, cut its "
            "resolution/steps, re-run once; if still > 15 min, "
            "local-only becomes 'overnight batch' mode, not the "
            "interactive path.",
        ))
    else:
        outcomes.append(("Local-only 30s > 15 min", "Not triggered."))

    if worst_ram is not None and worst_ram > RAM_LIMIT_MB:
        outcomes.append((
            "RAM peaks > 13 GB",
            "TRIGGERED — 32GB upgrade moves from 'recommended' to "
            "'REQUIRED before Phase 4'. See the RAM decision below.",
        ))
    else:
        outcomes.append(("RAM peaks > 13 GB", "Not triggered."))

    scores = [
        [r["visual_score"] for r in rows
         if r["duration_s"] == d and r["visual_score"] is not None]
        for d in (30, 60, 90)
    ]
    gaps = [max(s) - min(s) for s in scores if len(s) == 3]
    if gaps and max(gaps) > 1:
        outcomes.append((
            "Visual score gap > 1 point (local vs cloud)",
            "TRIGGERED — the gap is documented beat-by-beat below; "
            "cloud stays for hero scenes only, local stays for the "
            "rest. (Beat-by-beat notes are entered by the reviewer.)",
        ))
    elif gaps:
        outcomes.append(("Visual score gap > 1 point (local vs cloud)", "Not triggered."))
    else:
        outcomes.append((
            "Visual score gap > 1 point (local vs cloud)",
            "PENDING — not all runs scored yet.",
        ))

    cost = p3_30["cost_usd_actual"] if p3_30 else None
    if cost is not None and cost > HYBRID_30S_COST_LIMIT_USD:
        outcomes.append((
            "Hybrid 30s > $0.50",
            "TRIGGERED — the Runway hero shot is the cause; reduce "
            "hero shots to one per video or drop Runway for that format.",
        ))
    else:
        outcomes.append(("Hybrid 30s > $0.50", "Not triggered."))
    return outcomes


def _ram_decision(rows: list[dict]) -> str:
    ram = [r["peak_ram_mb"] for r in rows if r["peak_ram_mb"] is not None]
    worst = max(ram) if ram else None
    if worst is None:
        return "UNDECIDED — no RAM peaks recorded."
    if worst > RAM_LIMIT_MB:
        return (
            f"**32GB REQUIRED before Phase 4.** Peak RAM {worst} MB "
            f"exceeds the 13 GB line (§6.6). Verify the OMEN 15's exact "
            "DDR5-5600 SODIMM spec before buying (2×16GB)."
        )
    return (
        f"**16GB sufficient — upgrade stays optional.** Peak RAM "
        f"{worst} MB stays at or under the 13 GB line across all 10 "
        "runs (§6.6)."
    )


def render_markdown(rows: list[dict]) -> str:
    """Render the report markdown from complete rows (raises
    IncompleteBenchmarkError when rows are missing)."""
    check_complete(rows)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines: list[str] = []
    lines.append("# ThreadAngle Phase 3 — Benchmark Report (Gate 9)")
    lines.append("")
    lines.append(f"Generated {now} from the `benchmark_runs` table "
                 "(10 rows). Every number below is MEASURED, not "
                 "estimated: wall/GPU/CPU/cloud times are timestamps "
                 "around each stage, peaks are nvidia-smi/psutil "
                 "samples every 2 s, cost is the ledger actual, "
                 "failures/retries are counted from `job_events`.")
    lines.append("")
    lines.append("## Runs (one row per run)")
    lines.append("")
    lines.append("| # | Pipeline | Duration | Wall (s) | GPU (s) | CPU (s) | Cloud (s) | "
                 "Render (s) | Peak VRAM (MB) | Peak RAM (MB) | Failures | Retries | "
                 "Cost (USD actual) | Output (MB) | Manual fix (min) | Visual (1–5) |")
    lines.append("|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    ordered = sorted(rows, key=lambda r: (r["pipeline"], r["duration_s"], r["id"]))
    for i, r in enumerate(ordered, start=1):
        lines.append(
            f"| {i} | {r['pipeline']} | {r['duration_s']}s | "
            f"{_fmt(r.get('wall_s'))} | {_fmt(r.get('gpu_s'))} | "
            f"{_fmt(r.get('cpu_s'))} | {_fmt(r.get('cloud_s'))} | "
            f"{_fmt(r.get('render_s'))} | {_fmt(r.get('peak_vram_mb'), '')} | "
            f"{_fmt(r.get('peak_ram_mb'), '')} | {_fmt(r.get('failures'), '')} | "
            f"{_fmt(r.get('retries'), '')} | "
            f"{('$' + format(r['cost_usd_actual'], '.4f')) if r.get('cost_usd_actual') is not None else '—'} | "
            f"{_fmt(r.get('output_mb'), '', 2)} | "
            f"{_fmt(r.get('manual_correction_min'), '', 1)} | "
            f"{_fmt(r.get('visual_score'), '')} |"
        )
    lines.append("")
    lines.append("Pipelines: P1 existing hybrid (stock + Edge TTS + CPU Whisper "
                 "+ libx264); P2 local-only (local images + local TTS + GPU "
                 "Whisper + NVENC, zero cloud spend); P3 hybrid-with-Runway-hook "
                 "(P2 + one Runway hero shot, hook scene only). The second "
                 "P2/30s row is the repeat run (stability check).")
    lines.append("")
    unscored = [r for r in rows if r.get("visual_score") is None]
    if unscored:
        names = ", ".join(f"{r['pipeline']}/{r['duration_s']}s" for r in unscored)
        lines.append(f"> **Visual scores pending** for: {names}. Score each run "
                     "on the phone (phone-frame overlay, pause test), record "
                     "with `run_bench.py --review-only`, then regenerate this "
                     "report.")
        lines.append("")
    lines.append("## §6.5 pass bars (measured)")
    lines.append("")
    lines.append("| Pass bar | Verdict | Measured |")
    lines.append("|---|---|---|")
    for bar, verdict, detail in _pass_bar_checks(rows):
        lines.append(f"| {bar} | **{verdict}** | {detail} |")
    lines.append("")
    lines.append("## §6.5 decision table")
    lines.append("")
    for trigger, outcome in _decision_table_outcomes(rows):
        lines.append(f"- **{trigger}:** {outcome}")
    lines.append("")
    lines.append("Wan re-scope trigger (1.3B 5s clip > 10 min or unstable) is "
                 "decided by the Gate 8 micro-benchmark, not by these 10 "
                 "runs — see the Gate 8 kill-condition record "
                 "(`GATE8_KILL_CONDITION` in `utils/local_video.py`).")
    lines.append("")
    lines.append("## RAM decision (§6.6)")
    lines.append("")
    lines.append(_ram_decision(rows))
    lines.append("")
    lines.append("## What this does NOT prove")
    lines.append("")
    lines.append("These benchmarks prove watchability, time, VRAM, RAM, and "
                 "cost. They do NOT prove a video will get views — a "
                 "benchmark video that scores 5/5 visually can still flop "
                 "on YouTube. No result here is presented as a promise of "
                 "views.")
    lines.append("")
    return "\n".join(lines)


def generate_report(db_path: Path | str, out_path: Path | str | None = None) -> Path:
    """Generate the report from the DB; refuse (raise) with missing rows.

    Returns the written path.
    """
    out = Path(out_path) if out_path is not None else DEFAULT_OUT
    conn = sqlite3.connect(str(db_path))
    try:
        rows = fetch_rows(conn)
    finally:
        conn.close()
    check_complete(rows)  # raises IncompleteBenchmarkError naming the rows
    text = render_markdown(rows)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate the Gate 9 benchmark report from benchmark_runs."
    )
    parser.add_argument("--db", default=None, help="SQLite DB path")
    parser.add_argument(
        "--out",
        default=None,
        help=f"report path (default: {DEFAULT_OUT})",
    )
    args = parser.parse_args(argv)
    db = resolve_db_path(args.db)
    try:
        out = generate_report(db, args.out)
    except IncompleteBenchmarkError as exc:
        print(f"[report] ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"[report] wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
