"""Phase 4, Gate 0 — Remotion benchmark runner (plan §6).

Runs the Remotion benchmark: the same five fixed scenes (§6.2)
rendered through three pipelines (§6.3) and records one row per
render in ``remotion_benchmark_runs`` (migration 0007, part 1).

The 15 expected rows (5 scenes x 3 pipelines):

* Scenes (same content, same durations, all three pipelines —
  the only variable is the pipeline):
    S1 title-card       3s — hook text, flat background, title treatment
    S2 kinetic-caption  3s — one narration line, word-by-word reveal
    S3 stat-beat         5s — five people, one fails; number revealed
                             at full value only when spoken
    S4 transition       1s — cut/wipe between beats
    S5 end-card         3s — payoff + "try it, comment your count" loop dare
* Pipelines:
    ffmpeg-only    (P1, today's path) — Pillow title card + ASS
                     captions (MarginV 500) + ffmpeg assembly.
    remotion-only  (P2) — all five scenes as Remotion segments,
                     composited by ffmpeg.
    remotion-ffmpeg (P3, the expected winner if any) — Remotion
                     title card + kinetic captions, ffmpeg for the rest.

``--resume`` — the 15 renders span sessions, so a second
invocation with the same pipeline/scene skips the row instead of
duplicating it. ``--review-only`` records the phone review
(visual score 1–5, safe-zone pass/fail, typography ease 1–5 +
notes) on an existing row — same contract as ``report.py``: the
runner REFUSES to declare the benchmark complete with missing
rows (``--check-complete`` exits non-zero and names exactly
which pipeline/scene rows are missing). Visual scores may still
be NULL (the phone review happens after the runs); those are
shown as "not scored yet", not as missing rows.

How the numbers are measured (plan §6.4 — never estimated)
-----------------------------------------------------------
* Wall time: ``time.perf_counter()`` around the whole render.
* Peak RAM / CPU: :class:`remotion_sample.RemotionSampler`
  (psutil + /proc fallback, every 2 s, max recorded).
* Output size: the rendered file's bytes on disk.
* Visual score / safe-zone pass / typography ease: NULL until the
  review; record them afterwards with ``--review-only``.
* Failures: a failed render records NO benchmark row — re-run the
  same command to retry it. The failure is visible on
  stdout/stderr; the renderer's error is not swallowed.

Laptop-only note: the real renders run on the OMEN only (Gate 1).
On this VM the runner's default render function refuses loudly
when the Remotion toolchain is absent; the tests drive it with a
mocked render function (same seam as ``run_bench.py``).

No integration code lives here: this module shells out to the
Remotion CLI for the P2/P3 renders and to ffmpeg for P1/P3
assembly. It never imports the backend app, torch, or a GPU.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))
# The bench package itself (for `remotion_sample` when this file is
# run directly as `python scripts/bench/run_remotion_bench.py`).
_BENCH_DIR = Path(__file__).resolve().parent
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

from remotion_sample import RemotionSampler  # noqa: E402

# ── Pipelines (plan §6.3) ───────────────────────────────────────────────────

PIPELINES: dict[str, dict] = {
    "ffmpeg-only": {
        "label": "P1 — Pillow title card + ASS captions + ffmpeg assembly",
        "needs_remotion": False,
    },
    "remotion-only": {
        "label": "P2 — all five scenes as Remotion segments, ffmpeg composite",
        "needs_remotion": True,
    },
    "remotion-ffmpeg": {
        "label": "P3 — Remotion title card + kinetic captions, ffmpeg rest",
        "needs_remotion": True,
    },
}

# ── Fixed scenes (plan §6.2) ───────────────────────────────────────────────

SCENES: dict[str, dict] = {
    "title-card": {
        "duration_s": 3.0,
        "content": "Hook text, flat background, title treatment",
    },
    "kinetic-caption": {
        "duration_s": 3.0,
        "content": "One narration line, word-by-word caption reveal",
    },
    "stat-beat": {
        "duration_s": 5.0,
        "content": "Five people, one fails; number revealed at full "
        "value only when spoken",
    },
    "transition": {
        "duration_s": 1.0,
        "content": "Cut/wipe between beats",
    },
    "end-card": {
        "duration_s": 3.0,
        "content": "Payoff + 'try it, comment your count' loop dare",
    },
}

# The 15 expected rows: (pipeline, scene). No repeats — unlike the
# Phase 3 harness, the Remotion benchmark has no repeat run.
EXPECTED_RUNS: list[tuple[str, str]] = [
    (pipeline, scene)
    for pipeline in ("ffmpeg-only", "remotion-only", "remotion-ffmpeg")
    for scene in ("title-card", "kinetic-caption", "stat-beat",
                  "transition", "end-card")
]

REMOTION_DIR = Path(__file__).resolve().parents[3] / "remotion"


# ── Errors ─────────────────────────────────────────────────────────────────


class BenchmarkError(RuntimeError):
    """The benchmark run itself failed (render, validation, DB)."""


class RemotionToolchainError(RuntimeError):
    """The Remotion toolchain is absent or unusable on this machine."""


# ── DB helpers (sqlite3; the app DB is SQLite) ──────────────────────────────


def resolve_db_path(db_arg: str | None) -> Path:
    """Explicit --db, else DATABASE_URL (sqlite), else backend/threadangle.db."""
    if db_arg:
        return Path(db_arg)
    url = (os.getenv("DATABASE_URL") or "").strip()
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if url.startswith(prefix):
            raw = url[len(prefix):]
            path = Path(raw)
            if not path.is_absolute():
                path = (BACKEND_DIR / path).resolve()
            return path
    return BACKEND_DIR / "threadangle.db"


def ensure_remotion_benchmark_table(conn: sqlite3.Connection) -> None:
    """CREATE TABLE IF NOT EXISTS for remotion_benchmark_runs (safety
    net — the laptop flow runs migration 0007 first; this only covers
    a DB the migrations have not touched yet)."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS remotion_benchmark_runs ("
        "id INTEGER NOT NULL, pipeline VARCHAR NOT NULL, "
        "scene VARCHAR NOT NULL, duration_s REAL NOT NULL, "
        "wall_time_s REAL, peak_ram_mb REAL, peak_cpu_pct REAL, "
        "visual_score INTEGER, safe_zone_pass BOOLEAN, "
        "typography_ease INTEGER, notes TEXT, "
        "created_at DATETIME DEFAULT (CURRENT_TIMESTAMP), "
        "PRIMARY KEY (id))"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS "
        "\"ix_remotion_benchmark_runs_pipeline_scene\" "
        "ON \"remotion_benchmark_runs\" (\"pipeline\", \"scene\")"
    )
    conn.commit()


def count_completed(conn: sqlite3.Connection, pipeline: str, scene: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) FROM remotion_benchmark_runs "
        "WHERE pipeline = ? AND scene = ?",
        (pipeline, scene),
    ).fetchone()
    return int(row[0]) if row else 0


def insert_row(conn: sqlite3.Connection, row: dict) -> int:
    columns = [
        "pipeline", "scene", "duration_s", "wall_time_s",
        "peak_ram_mb", "peak_cpu_pct", "visual_score",
        "safe_zone_pass", "typography_ease", "notes",
    ]
    values = [row.get(c) for c in columns]
    cur = conn.execute(
        f"INSERT INTO remotion_benchmark_runs ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})",
        values,
    )
    conn.commit()
    return int(cur.lastrowid)


def fetch_rows(conn: sqlite3.Connection) -> list[dict]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM remotion_benchmark_runs ORDER BY pipeline, scene, id"
    ).fetchall()
    return [dict(r) for r in rows]


def find_missing_rows(rows: list[dict]) -> list[tuple[str, str]]:
    """Expected (pipeline, scene) pairs with no row."""
    missing: list[tuple[str, str]] = []
    for pipeline, scene in EXPECTED_RUNS:
        count = sum(
            1
            for r in rows
            if r["pipeline"] == pipeline and r["scene"] == scene
        )
        if count < 1:
            missing.append((pipeline, scene))
    return missing


class IncompleteBenchmarkError(RuntimeError):
    """Raised when rows are missing; carries the missing runs."""

    def __init__(self, missing: list[tuple[str, str]]) -> None:
        self.missing = missing
        names = ", ".join(f"{p}/{s}" for p, s in missing)
        super().__init__(
            f"benchmark is incomplete — {len(missing)} run(s) missing: "
            f"{names}. Run them (see docs/PHASE4_REMOTION_BENCHMARK.md) "
            "before generating the report."
        )


def check_complete(rows: list[dict]) -> None:
    """Raise IncompleteBenchmarkError naming the missing rows."""
    missing = find_missing_rows(rows)
    if missing:
        raise IncompleteBenchmarkError(missing)


def record_review(
    conn: sqlite3.Connection,
    *,
    pipeline: str,
    scene: str,
    visual_score: int | None = None,
    safe_zone_pass: bool | None = None,
    typography_ease: int | None = None,
    notes: str | None = None,
) -> dict:
    """Record the phone review on an existing row (visual score 1–5,
    safe-zone pass/fail, typography ease 1–5, notes). Raises
    BenchmarkError when the row does not exist yet."""
    if visual_score is not None and visual_score not in (1, 2, 3, 4, 5):
        raise BenchmarkError(f"visual_score must be 1–5, got {visual_score!r}")
    if typography_ease is not None and typography_ease not in (1, 2, 3, 4, 5):
        raise BenchmarkError(
            f"typography_ease must be 1–5, got {typography_ease!r}"
        )
    rows = conn.execute(
        "SELECT id FROM remotion_benchmark_runs "
        "WHERE pipeline = ? AND scene = ? ORDER BY id",
        (pipeline, scene),
    ).fetchall()
    if not rows:
        raise BenchmarkError(
            f"no benchmark row for {pipeline}/{scene} yet — run it "
            "first, then record the review"
        )
    row_id = rows[0][0]
    updates: list[str] = []
    params: list = []
    if visual_score is not None:
        updates.append("visual_score = ?")
        params.append(int(visual_score))
    if safe_zone_pass is not None:
        updates.append("safe_zone_pass = ?")
        params.append(1 if safe_zone_pass else 0)
    if typography_ease is not None:
        updates.append("typography_ease = ?")
        params.append(int(typography_ease))
    if notes is not None:
        updates.append("notes = ?")
        params.append(notes)
    if not updates:
        raise BenchmarkError(
            "nothing to record: pass --visual-score, --safe-zone-pass / "
            "--safe-zone-fail, --typography-ease and/or --notes"
        )
    params.append(row_id)
    conn.execute(
        f"UPDATE remotion_benchmark_runs SET {', '.join(updates)} WHERE id = ?",
        params,
    )
    conn.commit()
    return {
        "id": row_id,
        "visual_score": visual_score,
        "safe_zone_pass": safe_zone_pass,
        "typography_ease": typography_ease,
        "notes": notes,
    }


# ── Default render (Remotion CLI / ffmpeg, laptop-only) ────────────────────
#
# The Gate 1 runbook drives this on the OMEN. The P2/P3 paths render
# one Remotion segment per scene via the CLI (muted jpeg chunks,
# concurrency 1, lockfile + workspace TMPDIR — the Gate 2 script
# owns those rules in production; this harness applies the same
# rules inline so the benchmark measures the disciplined path).
# The P1 path is the ffmpeg-only baseline (Pillow title card + ASS
# captions + ffmpeg assembly) and is implemented by the same
# ffmpeg assembly the production worker uses.


def require_remotion_toolchain(remotion_dir: Path | None = None) -> Path:
    """Fail loudly when the Remotion toolchain is absent (plan §5:
    own package.json, own node_modules, Chrome Headless Shell via
    `npx remotion browser ensure`). Returns the remotion dir."""
    root = Path(remotion_dir) if remotion_dir is not None else REMOTION_DIR
    package_json = root / "package.json"
    if not package_json.exists():
        raise RemotionToolchainError(
            f"Remotion package not found at {root} (no package.json) — "
            "the benchmark needs the Gate 0 package; see "
            "docs/PHASE4_REMOTION_BENCHMARK.md."
        )
    node_modules = root / "node_modules"
    cli = node_modules / ".bin" / "remotion"
    if not cli.exists():
        raise RemotionToolchainError(
            f"Remotion CLI not installed in {root} (no "
            "node_modules/.bin/remotion) — run `npm install` in "
            "remotion/ first, then `npx remotion browser ensure`."
        )
    return root


def default_render(
    pipeline: str,
    scene: str,
    *,
    out_dir: Path | None = None,
    remotion_dir: Path | None = None,
    timeout_s: float = 600.0,
) -> dict:
    """Render one benchmark scene through the named pipeline.

    Returns ``{"status": "done"|"failed", "output_path": str|None,
    "error": str|None}``. P2/P3 shell out to
    ``npx remotion render``; P1 is the ffmpeg-only path and is
    implemented in Gate 1 on the laptop (this VM has no stock/TTS
    path to render it with — the harness refuses rather than
    recording a fake P1 row).
    """
    if pipeline not in PIPELINES:
        raise BenchmarkError(f"unknown pipeline {pipeline!r}")
    if scene not in SCENES:
        raise BenchmarkError(f"unknown scene {scene!r}")
    duration_s = SCENES[scene]["duration_s"]
    out = Path(out_dir) if out_dir is not None else (
        Path.home() / "workspace" / "tmp_remotion" / "bench"
    )
    out.mkdir(parents=True, exist_ok=True)
    output_path = out / f"{pipeline}_{scene}.mp4"

    if not PIPELINES[pipeline]["needs_remotion"]:
        # P1 (ffmpeg-only) is the production ffmpeg path; the
        # benchmark renders it with the real worker on the laptop
        # (Gate 1 runbook). Refusing here is honest: a P1 row must
        # never be recorded from a stub render.
        raise BenchmarkError(
            "ffmpeg-only (P1) rendering is implemented by the Gate 1 "
            "runbook on the laptop (real Pillow + ASS + ffmpeg "
            "assembly) — this harness does not stub it. Run the "
            "benchmark on the OMEN per docs/PHASE4_REMOTION_BENCHMARK.md."
        )

    root = require_remotion_toolchain(remotion_dir)
    tmpdir = os.environ.get("REMOTION_TMPDIR") or str(
        Path.home() / "workspace" / "tmp_remotion"
    )
    env = dict(os.environ)
    env["TMPDIR"] = tmpdir
    # Composition ids for the benchmark scenes land in Gate 4;
    # Gate 0 ships only BenchmarkProbe, so a P2/P3 render before
    # Gate 4 names the composition it cannot find — loudly.
    composition = {
        "title-card": "TitleCard",
        "kinetic-caption": "KineticCaption",
        "stat-beat": "StatVisual",
        "transition": "Transition",
        "end-card": "EndCard",
    }[scene]
    frames = int(round(duration_s * 30))
    cmd = [
        "npx", "remotion", "render", composition, str(output_path),
        "--frames", f"0-{frames - 1}",
        "--concurrency=1", "--image-format=jpeg", "--muted",
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=float(timeout_s),
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "failed",
            "output_path": None,
            "error": f"remotion render timed out after {timeout_s}s",
        }
    if proc.returncode != 0:
        return {
            "status": "failed",
            "output_path": None,
            "error": (
                f"remotion render exited {proc.returncode}: "
                f"{(proc.stderr or proc.stdout or '').strip()[-500:]}"
            ),
        }
    if not output_path.exists():
        return {
            "status": "failed",
            "output_path": None,
            "error": f"remotion render exited 0 but {output_path} is missing",
        }
    return {"status": "done", "output_path": str(output_path), "error": None}


# ── One benchmark row ────────────────────────────────────────────────────────


def run_benchmark_row(
    *,
    pipeline: str,
    scene: str,
    db_path: Path | str | None = None,
    resume: bool = False,
    render_fn=None,
    sampler=None,
    out_dir: Path | None = None,
) -> dict:
    """Run (or resume-skip) one benchmark row and record it.

    Returns the row dict (with ``status`` "done" or "skipped").
    Raises :class:`BenchmarkError` for a failed render or a
    duplicate row without ``--resume``, and
    :class:`RemotionToolchainError` for a Remotion pipeline on a
    machine without the toolchain. A failed render records NO row
    — re-run the command to retry it.
    """
    if pipeline not in PIPELINES:
        raise BenchmarkError(f"unknown pipeline {pipeline!r}")
    if scene not in SCENES:
        raise BenchmarkError(f"unknown scene {scene!r}")

    db = Path(db_path) if db_path is not None else resolve_db_path(None)
    conn = sqlite3.connect(str(db))
    try:
        ensure_remotion_benchmark_table(conn)
        done = count_completed(conn, pipeline, scene)
        if done >= 1:
            if resume:
                print(
                    f"[run_remotion_bench] {pipeline}/{scene} already "
                    f"recorded ({done} row(s)) — skipping (--resume)"
                )
                return {
                    "status": "skipped",
                    "pipeline": pipeline,
                    "scene": scene,
                }
            raise BenchmarkError(
                f"{pipeline}/{scene} is already recorded ({done} "
                "row(s)). Pass --resume to skip it."
            )

        duration_s = SCENES[scene]["duration_s"]
        print(
            f"[run_remotion_bench] {pipeline} "
            f"({PIPELINES[pipeline]['label']}) — {scene}, "
            f"{duration_s}s"
        )

        wall_t0 = time.perf_counter()
        sampler = sampler or RemotionSampler(interval_s=2.0, require_vram=False)
        sampler.start()
        try:
            fn = render_fn or default_render
            result = fn(pipeline, scene, out_dir=out_dir)
        finally:
            peaks = sampler.stop()
        wall_s = round(time.perf_counter() - wall_t0, 3)

        if result.get("status") != "done":
            raise BenchmarkError(
                "render failed — no benchmark row recorded "
                f"(error: {result.get('error') or 'unknown'})"
            )

        output_path = result.get("output_path")
        output_mb = None
        if output_path:
            try:
                output_mb = round(
                    Path(output_path).stat().st_size / (1024 * 1024), 3
                )
            except OSError:
                output_mb = None

        row = {
            "pipeline": pipeline,
            "scene": scene,
            "duration_s": duration_s,
            "wall_time_s": wall_s,
            "peak_ram_mb": peaks.get("peak_ram_mb"),
            "peak_cpu_pct": peaks.get("peak_cpu_pct"),
            "visual_score": None,
            "safe_zone_pass": None,
            "typography_ease": None,
            "notes": (
                f"output={output_mb}MB" if output_mb is not None else None
            ),
        }
        row_id = insert_row(conn, row)
        row["id"] = row_id
        row["status"] = "done"
        print(
            f"[run_remotion_bench] recorded row {row_id}: "
            f"{pipeline}/{scene} wall={wall_s}s "
            f"peak_ram={peaks.get('peak_ram_mb')}MB "
            f"peak_cpu={peaks.get('peak_cpu_pct')}% "
            f"output={output_mb}MB"
        )
        return row
    finally:
        conn.close()


# ── CLI ────────────────────────────────────────────────────────────────────


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run one Remotion benchmark row (Phase 4, Gate 0/1)."
    )
    parser.add_argument(
        "--pipeline",
        default=None,
        choices=["ffmpeg-only", "remotion-only", "remotion-ffmpeg"],
        help="required for a render or a review; not needed for "
        "--check-complete",
    )
    parser.add_argument(
        "--scene",
        default=None,
        choices=["title-card", "kinetic-caption", "stat-beat",
                 "transition", "end-card"],
        help="required for a render or a review; not needed for "
        "--check-complete",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="skip the row when it is already recorded (no duplicate)",
    )
    parser.add_argument("--db", default=None, help="SQLite DB path")
    parser.add_argument(
        "--out-dir",
        default=None,
        help="render output dir (default: ~/workspace/tmp_remotion/bench)",
    )
    parser.add_argument(
        "--review-only",
        action="store_true",
        help="do not render: record the phone review on an existing row",
    )
    parser.add_argument("--visual-score", type=int, default=None, choices=[1, 2, 3, 4, 5])
    parser.add_argument(
        "--safe-zone-pass",
        dest="safe_zone_pass",
        action="store_true",
        default=None,
        help="record safe-zone PASS (text inside the zone on sampled frames)",
    )
    parser.add_argument(
        "--safe-zone-fail",
        dest="safe_zone_pass",
        action="store_false",
        help="record safe-zone FAIL (text outside the zone)",
    )
    parser.add_argument(
        "--typography-ease", type=int, default=None, choices=[1, 2, 3, 4, 5]
    )
    parser.add_argument("--notes", default=None, help="review notes")
    parser.add_argument(
        "--check-complete",
        action="store_true",
        help="do not render: refuse (exit 1, naming the missing rows) "
        "unless all 15 pipeline/scene rows exist — the same refusal "
        "contract as report.py for the Phase 3 harness",
    )
    args = parser.parse_args(argv)

    db = resolve_db_path(args.db)
    if args.check_complete:
        conn = sqlite3.connect(str(db))
        try:
            ensure_remotion_benchmark_table(conn)
            rows = fetch_rows(conn)
            check_complete(rows)  # raises naming the missing rows
        except IncompleteBenchmarkError as exc:
            print(f"[run_remotion_bench] ERROR: {exc}", file=sys.stderr)
            return 1
        finally:
            conn.close()
        print(
            "[run_remotion_bench] complete: all 15 pipeline/scene rows "
            "present"
        )
        return 0
    if not args.pipeline or not args.scene:
        parser.error("--pipeline and --scene are required for a render "
                     "or a review (omit both only with --check-complete)")
    if args.review_only:
        conn = sqlite3.connect(str(db))
        try:
            ensure_remotion_benchmark_table(conn)
            updated = record_review(
                conn,
                pipeline=args.pipeline,
                scene=args.scene,
                visual_score=args.visual_score,
                safe_zone_pass=args.safe_zone_pass,
                typography_ease=args.typography_ease,
                notes=args.notes,
            )
        except BenchmarkError as exc:
            print(f"[run_remotion_bench] ERROR: {exc}", file=sys.stderr)
            return 1
        finally:
            conn.close()
        print(f"[run_remotion_bench] review recorded on row {updated['id']}: {updated}")
        return 0

    try:
        run_benchmark_row(
            pipeline=args.pipeline,
            scene=args.scene,
            db_path=db,
            resume=args.resume,
            out_dir=Path(args.out_dir) if args.out_dir else None,
        )
    except RemotionToolchainError as exc:
        print(f"[run_remotion_bench] ERROR: {exc}", file=sys.stderr)
        return 2
    except BenchmarkError as exc:
        print(f"[run_remotion_bench] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
