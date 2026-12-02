"""Gate 9 — migration 0006 tests (Phase 3, benchmark harness).

0006 adds the ``benchmark_runs`` table (plan §6, Appendix C): one row
per benchmark run — pipeline (P1/P2/P3), duration (30/60/90),
script hash, wall/GPU/CPU/cloud times, peak VRAM/RAM, render time,
failures/retries (from job_events), cost actual (from the ledger),
manual correction time, output size, visual score 1–5 (NULL until
scored).

  * 0001–0005 apply to a fresh scratch DB (user_version 5), then
    0006 applies cleanly (user_version 6, table present with every
    Appendix C column);
  * re-running the runner is a no-op (nothing applied, version stays 6);
  * on a DB built by ``create_all`` from the updated models.py the
    table already exists, so 0006's CREATE TABLE is skipped and the
    version still advances (the runner's skip-if-exists rule);
  * the table deliberately has NO unique constraint on
    (pipeline, duration_s): the 10th run is a repeat of the 30s
    local-only (P2) run, i.e. a second row with the same pipeline
    and duration.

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
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from migrations.runner import get_user_version, run_migrations  # noqa: E402

MIGRATIONS_DIR = BACKEND_DIR / "migrations"

# Appendix C columns, in order — the migration must create exactly these.
EXPECTED_COLUMNS = [
    "id",
    "pipeline",
    "duration_s",
    "script_hash",
    "wall_s",
    "gpu_s",
    "cpu_s",
    "cloud_s",
    "peak_vram_mb",
    "peak_ram_mb",
    "render_s",
    "failures",
    "retries",
    "cost_usd_actual",
    "manual_correction_min",
    "output_mb",
    "visual_score",
    "created_at",
]


def _columns(db_path: Path, table: str) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')]
    finally:
        conn.close()


def test_0006_applies_cleanly_after_0001_to_0005(tmp_path):
    """Fresh DB: 0001–0005 (v5) then 0006 (v6) creates benchmark_runs.

    The 0006 step is run against a staged dir holding 0001–0006
    only, so the assertion stays about 0006 even though the full
    dir now also carries 0007 (Phase 4, Gate 0) after it.
    """
    db_path = tmp_path / "gate9_0006.db"
    staged = tmp_path / "migrations_1_5"
    staged.mkdir()
    for name in (
        "0001_baseline.sql",
        "0002_job_persistence.sql",
        "0003_cost_ledger.sql",
        "0004_phase2_creative.sql",
        "0005_phase2_followups.sql",
    ):
        shutil.copy(MIGRATIONS_DIR / name, staged / name)

    report = run_migrations(db_path, staged)
    assert report["current_version"] == 5
    assert _columns(db_path, "benchmark_runs") == []

    staged_1_6 = tmp_path / "migrations_1_6"
    staged_1_6.mkdir()
    for name in (
        "0001_baseline.sql",
        "0002_job_persistence.sql",
        "0003_cost_ledger.sql",
        "0004_phase2_creative.sql",
        "0005_phase2_followups.sql",
        "0006_benchmark_runs.sql",
    ):
        shutil.copy(MIGRATIONS_DIR / name, staged_1_6 / name)

    report = run_migrations(db_path, staged_1_6)
    assert report["applied"] == ["0006_benchmark_runs.sql"]
    assert report["current_version"] == 6
    assert _columns(db_path, "benchmark_runs") == EXPECTED_COLUMNS

    # The full dir then applies 0007 + 0008 after it (Phase 4, Gates 0–2).
    report = run_migrations(db_path, MIGRATIONS_DIR)
    assert report["applied"] == ["0007_phase4_quality.sql", "0008_phase4_reliability.sql", "0009_phase4_quality.sql"]
    assert report["current_version"] == 9


def test_0006_rerun_is_a_noop(tmp_path):
    """A fully migrated DB re-runs with nothing applied, version unchanged.

    Run against a staged dir holding 0001–0006 only, so the no-op
    assertion stays about 0006 (the full dir now also carries 0007).
    """
    db_path = tmp_path / "gate9_0006_noop.db"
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
    first = run_migrations(db_path, staged)
    assert first["current_version"] == 6
    second = run_migrations(db_path, staged)
    assert second["applied"] == []
    assert second["previous_version"] == 6
    assert second["current_version"] == 6
    assert _columns(db_path, "benchmark_runs") == EXPECTED_COLUMNS


def test_0006_skips_create_table_when_create_all_already_has_it(tmp_path):
    """A DB built by create_all (new models.py) already has the table:
    0006 still stamps user_version 6 without erroring on the CREATE
    (the full dir then applies 0007 + 0008 after it, landing at 8)."""
    from sqlalchemy import create_engine

    import models  # noqa: F401 — registers all tables on Base  # noqa: E402
    from database import Base  # noqa: E402 — create_all needs the models

    db_path = tmp_path / "gate9_0006_createall.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    assert _columns(db_path, "benchmark_runs") == EXPECTED_COLUMNS

    report = run_migrations(db_path, MIGRATIONS_DIR)
    # create_all leaves user_version at 0, so every migration file
    # stamps (its CREATE TABLE / ADD COLUMN steps are skipped where
    # the schema already has them); only 0007 + 0008 add anything new
    # (0009 adds qa_report_json, which create_all already built).
    assert report["applied"] == [
        "0001_baseline.sql",
        "0002_job_persistence.sql",
        "0003_cost_ledger.sql",
        "0004_phase2_creative.sql",
        "0005_phase2_followups.sql",
        "0006_benchmark_runs.sql",
        "0007_phase4_quality.sql",
        "0008_phase4_reliability.sql",
        "0009_phase4_quality.sql",
    ]
    assert report["current_version"] == 9
    assert get_user_version(sqlite3.connect(str(db_path))) == 9
    # Re-run stays a no-op.
    assert run_migrations(db_path, MIGRATIONS_DIR)["applied"] == []


def test_0006_allows_the_repeat_run(tmp_path):
    """Two rows with the same (pipeline, duration_s) coexist — the
    10th run is a repeat of the 30s local-only (P2) run."""
    db_path = tmp_path / "gate9_0006_repeat.db"
    run_migrations(db_path, MIGRATIONS_DIR)
    conn = sqlite3.connect(str(db_path))
    try:
        for _ in range(2):
            conn.execute(
                "INSERT INTO benchmark_runs "
                "(pipeline, duration_s, script_hash) VALUES (?, ?, ?)",
                ("P2", 30, "deadbeef"),
            )
        conn.commit()
        count = conn.execute(
            "SELECT COUNT(*) FROM benchmark_runs "
            "WHERE pipeline = 'P2' AND duration_s = 30"
        ).fetchone()[0]
        assert count == 2
    finally:
        conn.close()
