"""Phase 4, Gate 0 — Remotion benchmark tests.

Covers the Gate 0 deliverables with mocked renders and mocked
metrics — no Chromium, no GPU, no model, no paid call, no network
anywhere here (the real probe render is asserted by file +
ffprobe in the Gate 0 report, not by pytest — it is too slow
for the suite):

  * migration 0007 part 1 applies cleanly after 0001–0006
    (user_version 9 with 0009 also applied, the new table present
    with every Appendix C column) and re-running the runner is a no-op;
  * ``run_remotion_bench`` records a row (mocked render + mocked
    sampler) with all §6.4 fields present;
  * ``--resume`` skips completed rows (a second run with the same
    pipeline/scene does not duplicate the row); without it a
    duplicate is a loud error;
  * a failed render records NO benchmark row;
  * the harness refuses with missing rows, naming exactly which
    pipeline/scene rows are missing (same contract as
    ``report.py`` for the Phase 3 harness);
  * review recording (visual score 1–5, safe-zone pass/fail,
    typography ease 1–5, notes) lands on the right row, and only
    on an existing row;
  * ``remotion_sample`` errors clearly when nvidia-smi is absent
    and ``require_vram`` is set (never a silent zero), and still
    samples RAM/CPU without it;
  * the Remotion toolchain gate refuses loudly when the package
    or CLI is absent.

Scratch DBs only — the live backend/threadangle.db is never touched.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
BENCH_DIR = BACKEND_DIR / "scripts" / "bench"
for _p in (str(BACKEND_DIR), str(BENCH_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

import remotion_sample  # noqa: E402
import run_remotion_bench  # noqa: E402
from migrations.runner import get_user_version, run_migrations  # noqa: E402
from remotion_sample import CpuProbe, RemotionSampler, sample_for_duration  # noqa: E402
from run_remotion_bench import (  # noqa: E402
    EXPECTED_RUNS,
    BenchmarkError,
    RemotionToolchainError,
    count_completed,
    fetch_rows,
    find_missing_rows,
    record_review,
    require_remotion_toolchain,
    run_benchmark_row,
)
from sample_vram import NoNvidiaSmiError  # noqa: E402

MIGRATIONS_DIR = BACKEND_DIR / "migrations"

# Appendix C part-1 columns, in order — the migration must create
# exactly these.
EXPECTED_COLUMNS = [
    "id",
    "pipeline",
    "scene",
    "duration_s",
    "wall_time_s",
    "peak_ram_mb",
    "peak_cpu_pct",
    "visual_score",
    "safe_zone_pass",
    "typography_ease",
    "notes",
    "created_at",
]


def _columns(db_path: Path, table: str) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


class _StubSampler:
    """Sampler stub: fixed peaks, no subprocess, no psutil."""

    def __init__(self, peaks=None):
        self.peaks = peaks or {
            "peak_ram_mb": 4200,
            "peak_cpu_pct": 87.5,
            "peak_vram_mb": None,
        }

    def start(self):
        return None

    def stop(self):
        return dict(self.peaks)


@pytest.fixture
def bench_db(tmp_path):
    """Scratch DB with all migrations applied (user_version 9)."""
    db_path = tmp_path / "remotion_bench.db"
    report = run_migrations(db_path, MIGRATIONS_DIR)
    assert report["current_version"] == 9
    return db_path


@pytest.fixture
def output_file(tmp_path):
    """A fake rendered MP4 (exactly 1.5 MB on disk)."""
    path = tmp_path / "remotion_output.mp4"
    path.write_bytes(b"\x00" * (1_500_000))
    return path


def _ok_render(output_file):
    def render_fn(pipeline, scene, out_dir=None):
        return {
            "status": "done",
            "output_path": str(output_file),
            "error": None,
        }

    return render_fn


def _failed_render(pipeline, scene, out_dir=None):
    return {
        "status": "failed",
        "output_path": None,
        "error": "boom: composition not found",
    }


# ── Migration 0007 (part 1) ─────────────────────────────────────────────────


def test_0007_applies_cleanly_after_0001_to_0006(tmp_path):
    """Fresh DB: 0001–0006 (v6) then 0007 + 0008 (v8) — 0007 creates the new table."""
    db_path = tmp_path / "gate0_0007.db"
    staged = tmp_path / "migrations_1_6"
    staged.mkdir()
    for name in (
        "0001_baseline.sql",
        "0002_job_persistence.sql",
        "0003_cost_ledger.sql",
        "0004_phase2_creative.sql",
        "0005_phase2_followups.sql",
        "0006_benchmark_runs.sql",
    ):
        shutil.copy(MIGRATIONS_DIR / name, staged / name)

    report = run_migrations(db_path, staged)
    assert report["current_version"] == 6
    assert _columns(db_path, "remotion_benchmark_runs") == []

    report = run_migrations(db_path, MIGRATIONS_DIR)
    assert report["applied"] == ["0007_phase4_quality.sql", "0008_phase4_reliability.sql", "0009_phase4_quality.sql"]
    assert report["current_version"] == 9
    assert _columns(db_path, "remotion_benchmark_runs") == EXPECTED_COLUMNS


def test_0007_rerun_is_a_noop(tmp_path):
    """A fully migrated DB re-runs with nothing applied, version unchanged."""
    db_path = tmp_path / "gate0_0007_noop.db"
    first = run_migrations(db_path, MIGRATIONS_DIR)
    assert first["current_version"] == 9
    second = run_migrations(db_path, MIGRATIONS_DIR)
    assert second["applied"] == []
    assert second["previous_version"] == 9
    assert second["current_version"] == 9
    assert _columns(db_path, "remotion_benchmark_runs") == EXPECTED_COLUMNS


def test_0007_row_round_trip(bench_db):
    """A benchmark row inserts and reads back with every column."""
    conn = sqlite3.connect(str(bench_db))
    try:
        conn.execute(
            "INSERT INTO remotion_benchmark_runs "
            "(pipeline, scene, duration_s, wall_time_s, peak_ram_mb, "
            "peak_cpu_pct, visual_score, safe_zone_pass, "
            "typography_ease, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("remotion-ffmpeg", "title-card", 3.0, 42.5, 4200.0, 87.5,
             4, 1, 4, "crisper type than P1"),
        )
        conn.commit()
        row = conn.execute(
            "SELECT pipeline, scene, duration_s, wall_time_s, "
            "peak_ram_mb, peak_cpu_pct, visual_score, safe_zone_pass, "
            "typography_ease, notes FROM remotion_benchmark_runs"
        ).fetchone()
        assert row == (
            "remotion-ffmpeg", "title-card", 3.0, 42.5, 4200.0, 87.5,
            4, 1, 4, "crisper type than P1",
        )
        # The (pipeline, scene) index exists (plan Appendix C).
        indexes = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND tbl_name = 'remotion_benchmark_runs'"
        ).fetchall()
        assert any("pipeline_scene" in name for (name,) in indexes)
    finally:
        conn.close()


# ── Harness: one row ────────────────────────────────────────────────────────


def test_run_records_row_with_all_fields(bench_db, output_file):
    """Mocked render + mocked sampler -> one row, all §6.4 fields."""
    row = run_benchmark_row(
        pipeline="remotion-ffmpeg",
        scene="title-card",
        db_path=bench_db,
        render_fn=_ok_render(output_file),
        sampler=_StubSampler(),
    )
    assert row["status"] == "done"
    assert row["pipeline"] == "remotion-ffmpeg"
    assert row["scene"] == "title-card"
    assert row["duration_s"] == 3.0  # S1 is 3s (plan §6.2)
    assert row["wall_time_s"] is not None and row["wall_time_s"] >= 0
    assert row["peak_ram_mb"] == 4200
    assert row["peak_cpu_pct"] == 87.5
    assert row["visual_score"] is None  # NULL until the phone review
    assert row["safe_zone_pass"] is None
    assert row["typography_ease"] is None
    assert count_completed(
        sqlite3.connect(str(bench_db)), "remotion-ffmpeg", "title-card"
    ) == 1


def test_scene_durations_match_plan_section_6_2():
    """The five fixed scenes carry the plan's durations."""
    assert run_remotion_bench.SCENES["title-card"]["duration_s"] == 3.0
    assert run_remotion_bench.SCENES["kinetic-caption"]["duration_s"] == 3.0
    assert run_remotion_bench.SCENES["stat-beat"]["duration_s"] == 5.0
    assert run_remotion_bench.SCENES["transition"]["duration_s"] == 1.0
    assert run_remotion_bench.SCENES["end-card"]["duration_s"] == 3.0
    assert len(EXPECTED_RUNS) == 15  # 5 scenes x 3 pipelines


def test_resume_skips_completed_row(bench_db, output_file):
    """--resume: a second run with the same pipeline/scene skips."""
    run_benchmark_row(
        pipeline="remotion-only",
        scene="stat-beat",
        db_path=bench_db,
        render_fn=_ok_render(output_file),
        sampler=_StubSampler(),
    )
    skipped = run_benchmark_row(
        pipeline="remotion-only",
        scene="stat-beat",
        db_path=bench_db,
        resume=True,
        render_fn=_ok_render(output_file),
        sampler=_StubSampler(),
    )
    assert skipped["status"] == "skipped"
    assert count_completed(
        sqlite3.connect(str(bench_db)), "remotion-only", "stat-beat"
    ) == 1


def test_duplicate_without_resume_is_a_loud_error(bench_db, output_file):
    """Without --resume a duplicate row is a loud error, not a copy."""
    run_benchmark_row(
        pipeline="ffmpeg-only",
        scene="end-card",
        db_path=bench_db,
        render_fn=_ok_render(output_file),
        sampler=_StubSampler(),
    )
    with pytest.raises(BenchmarkError, match="already recorded"):
        run_benchmark_row(
            pipeline="ffmpeg-only",
            scene="end-card",
            db_path=bench_db,
            render_fn=_ok_render(output_file),
            sampler=_StubSampler(),
        )


def test_failed_render_records_no_row(bench_db):
    """A failed render records NO benchmark row — retry it instead."""
    with pytest.raises(BenchmarkError, match="render failed"):
        run_benchmark_row(
            pipeline="remotion-only",
            scene="transition",
            db_path=bench_db,
            render_fn=_failed_render,
            sampler=_StubSampler(),
        )
    assert count_completed(
        sqlite3.connect(str(bench_db)), "remotion-only", "transition"
    ) == 0


def test_unknown_pipeline_and_scene_refused(bench_db):
    """Unknown pipeline / scene names fail loudly before any work."""
    with pytest.raises(BenchmarkError, match="unknown pipeline"):
        run_benchmark_row(
            pipeline="nope",
            scene="title-card",
            db_path=bench_db,
            render_fn=_ok_render(Path("/nonexistent.mp4")),
            sampler=_StubSampler(),
        )
    with pytest.raises(BenchmarkError, match="unknown scene"):
        run_benchmark_row(
            pipeline="remotion-only",
            scene="nope",
            db_path=bench_db,
            render_fn=_ok_render(Path("/nonexistent.mp4")),
            sampler=_StubSampler(),
        )


# ── Harness: completeness + review ──────────────────────────────────────────


def test_find_missing_rows_names_each_missing_pair(bench_db, output_file):
    """Completeness: missing rows are named pipeline/scene by pipeline/scene."""
    rows = fetch_rows(sqlite3.connect(str(bench_db)))
    assert len(find_missing_rows(rows)) == 15
    run_benchmark_row(
        pipeline="ffmpeg-only",
        scene="title-card",
        db_path=bench_db,
        render_fn=_ok_render(output_file),
        sampler=_StubSampler(),
    )
    rows = fetch_rows(sqlite3.connect(str(bench_db)))
    missing = find_missing_rows(rows)
    assert len(missing) == 14
    assert ("ffmpeg-only", "title-card") not in missing
    assert ("remotion-only", "stat-beat") in missing


def test_check_complete_refuses_naming_missing_rows(bench_db):
    """Completeness refusal: empty DB names all 15 missing rows."""
    rows = fetch_rows(sqlite3.connect(str(bench_db)))
    with pytest.raises(run_remotion_bench.IncompleteBenchmarkError) as exc:
        run_remotion_bench.check_complete(rows)
    assert len(exc.value.missing) == 15
    assert "ffmpeg-only/title-card" in str(exc.value)
    assert "remotion-ffmpeg/end-card" in str(exc.value)


def test_check_complete_cli_exits_1_then_0(bench_db, output_file, capsys):
    """--check-complete: exit 1 naming the rows, then 0 when complete."""
    assert run_remotion_bench.main(
        ["--db", str(bench_db), "--check-complete"]
    ) == 1
    captured = capsys.readouterr()
    assert "ffmpeg-only/title-card" in captured.err
    for pipeline, scene in EXPECTED_RUNS:
        run_benchmark_row(
            pipeline=pipeline,
            scene=scene,
            db_path=bench_db,
            render_fn=_ok_render(output_file),
            sampler=_StubSampler(),
        )
    assert run_remotion_bench.main(
        ["--db", str(bench_db), "--check-complete"]
    ) == 0
    captured = capsys.readouterr()
    assert "all 15 pipeline/scene rows present" in captured.out


def test_record_review_lands_on_the_right_row(bench_db, output_file):
    """Phone review: scores + safe-zone + typography ease land on the row."""
    run_benchmark_row(
        pipeline="remotion-ffmpeg",
        scene="kinetic-caption",
        db_path=bench_db,
        render_fn=_ok_render(output_file),
        sampler=_StubSampler(),
    )
    conn = sqlite3.connect(str(bench_db))
    try:
        updated = record_review(
            conn,
            pipeline="remotion-ffmpeg",
            scene="kinetic-caption",
            visual_score=4,
            safe_zone_pass=True,
            typography_ease=5,
            notes="crisper type than P1",
        )
        assert updated["id"] is not None
        row = conn.execute(
            "SELECT visual_score, safe_zone_pass, typography_ease, notes "
            "FROM remotion_benchmark_runs WHERE id = ?",
            (updated["id"],),
        ).fetchone()
        assert row == (4, 1, 5, "crisper type than P1")
    finally:
        conn.close()


def test_record_review_refuses_without_a_row(bench_db):
    """Review on a row that does not exist yet is a loud error."""
    conn = sqlite3.connect(str(bench_db))
    try:
        with pytest.raises(BenchmarkError, match="no benchmark row"):
            record_review(
                conn,
                pipeline="remotion-only",
                scene="end-card",
                visual_score=3,
            )
    finally:
        conn.close()


def test_record_review_validates_score_ranges(bench_db, output_file):
    """Visual score / typography ease outside 1–5 are refused."""
    run_benchmark_row(
        pipeline="remotion-only",
        scene="title-card",
        db_path=bench_db,
        render_fn=_ok_render(output_file),
        sampler=_StubSampler(),
    )
    conn = sqlite3.connect(str(bench_db))
    try:
        with pytest.raises(BenchmarkError, match="visual_score must be 1–5"):
            record_review(conn, pipeline="remotion-only",
                          scene="title-card", visual_score=6)
        with pytest.raises(BenchmarkError, match="typography_ease must be 1–5"):
            record_review(conn, pipeline="remotion-only",
                          scene="title-card", typography_ease=0)
    finally:
        conn.close()


# ── Sampler ─────────────────────────────────────────────────────────────────


def test_sampler_requires_vram_loudly_when_nvidia_smi_absent():
    """require_vram=True with no nvidia-smi: clear error, never a zero."""
    sampler = RemotionSampler(
        interval_s=0.05,
        require_vram=True,
        nvidia_smi="/definitely/not/here/nvidia-smi",
    )
    with pytest.raises(NoNvidiaSmiError):
        sampler.start()


def test_sampler_samples_ram_without_vram():
    """require_vram=False: RAM is sampled (via /proc/meminfo here),
    peak_vram_mb comes back None — not a guessed zero."""
    result = sample_for_duration(0.3, interval_s=0.05, require_vram=False)
    assert result["samples"] >= 1
    assert result["peak_ram_mb"] is not None
    assert result["peak_ram_mb"] > 0
    assert result["peak_vram_mb"] is None
    assert result["ram_samples"] >= 1


def test_cpu_probe_baseline_then_value():
    """First CPU sample establishes the baseline (None); the next
    returns a real percentage."""
    probe = CpuProbe()
    first = probe.sample()
    assert first is None
    import time

    time.sleep(0.05)
    second = probe.sample()
    assert second is not None
    assert 0.0 <= second <= 100.0 * (os.cpu_count() or 1)


def test_remotion_sampler_stop_returns_peaks():
    """Threaded sampler: start/stop returns peaks for RAM + CPU."""
    sampler = RemotionSampler(interval_s=0.05, require_vram=False)
    sampler.start()
    import time

    time.sleep(0.2)
    peaks = sampler.stop()
    assert peaks["samples"] >= 1
    assert peaks["peak_ram_mb"] is not None
    assert peaks["peak_ram_mb"] > 0
    assert peaks["peak_vram_mb"] is None  # no GPU here — NULL, not zero
    # CPU may legitimately have no second sample on a very short
    # run; when present it is a real percentage.
    if peaks["peak_cpu_pct"] is not None:
        assert 0.0 <= peaks["peak_cpu_pct"] <= 100.0 * (os.cpu_count() or 1)


# ── Toolchain gate ──────────────────────────────────────────────────────────


def test_toolchain_gate_refuses_without_package(tmp_path):
    """No package.json in the Remotion dir: loud refusal, not a stub."""
    empty = tmp_path / "empty-remotion"
    empty.mkdir()
    with pytest.raises(RemotionToolchainError, match="package not found"):
        require_remotion_toolchain(empty)


def test_toolchain_gate_refuses_without_cli(tmp_path):
    """package.json present but no installed CLI: loud refusal."""
    root = tmp_path / "remotion-no-cli"
    root.mkdir()
    (root / "package.json").write_text('{"name": "x"}', encoding="utf-8")
    with pytest.raises(RemotionToolchainError, match="CLI not installed"):
        require_remotion_toolchain(root)


def test_toolchain_gate_accepts_installed_cli(tmp_path):
    """package.json + node_modules/.bin/remotion: the gate passes."""
    root = tmp_path / "remotion-ok"
    cli_dir = root / "node_modules" / ".bin"
    cli_dir.mkdir(parents=True)
    (root / "package.json").write_text('{"name": "x"}', encoding="utf-8")
    (cli_dir / "remotion").write_text("#!/bin/sh\n", encoding="utf-8")
    assert require_remotion_toolchain(root) == root
