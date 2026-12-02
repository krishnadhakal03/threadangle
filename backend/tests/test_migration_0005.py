"""Gate 1 — migration 0005 tests (Phase 3, Phase 2 follow-ups).

0005 adds ``shot_plans.error_message`` (nullable text) so a failed
render's reason lives on the plan object itself.

  * 0001–0004 apply to a fresh scratch DB (user_version 4), then
    0005 applies cleanly (user_version 5, column present) — the
    full-dir run also applies 0006 (user_version 6), which rides
    along here; the 0005-specific assertion is the column, not the
    version;
  * re-running the runner is a no-op (nothing applied, version stays 6);
  * on a DB built by ``create_all`` from the updated models.py the
    column already exists, so 0005's ADD COLUMN is skipped and the
    version still advances (the runner's skip-if-exists rule).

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


def _columns(db_path: Path, table: str) -> set[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
    finally:
        conn.close()


def test_0005_applies_cleanly_after_0001_to_0004(tmp_path):
    """Fresh DB: 0001–0004 (v4) then 0005 (v5) adds error_message."""
    db_path = tmp_path / "gate1_0005.db"
    staged = tmp_path / "migrations_1_4"
    staged.mkdir()
    for name in (
        "0001_baseline.sql",
        "0002_job_persistence.sql",
        "0003_cost_ledger.sql",
        "0004_phase2_creative.sql",
    ):
        shutil.copy(MIGRATIONS_DIR / name, staged / name)

    report = run_migrations(db_path, staged)
    assert report["current_version"] == 4
    assert "error_message" not in _columns(db_path, "shot_plans")

    report = run_migrations(db_path, MIGRATIONS_DIR)
    assert report["applied"] == ["0005_phase2_followups.sql", "0006_benchmark_runs.sql", "0007_phase4_quality.sql", "0008_phase4_reliability.sql", "0009_phase4_quality.sql"]
    assert report["current_version"] == 9
    assert "error_message" in _columns(db_path, "shot_plans")


def test_0005_rerun_is_a_noop(tmp_path):
    """A fully migrated DB re-runs with nothing applied, version unchanged."""
    db_path = tmp_path / "gate1_0005_noop.db"
    first = run_migrations(db_path, MIGRATIONS_DIR)
    assert first["current_version"] == 9
    second = run_migrations(db_path, MIGRATIONS_DIR)
    assert second["applied"] == []
    assert second["previous_version"] == 9
    assert second["current_version"] == 9
    assert "error_message" in _columns(db_path, "shot_plans")


def test_0005_skips_add_column_when_create_all_already_has_it(tmp_path):
    """A DB built by create_all (new models.py) already has the column:
    0005 still stamps user_version 5 without erroring on the ADD."""
    from sqlalchemy import create_engine

    import models  # noqa: F401 — registers all tables on Base  # noqa: E402
    from database import Base  # noqa: E402 — create_all needs the models

    db_path = tmp_path / "gate1_0005_createall.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    engine.dispose()
    assert "error_message" in _columns(db_path, "shot_plans")

    report = run_migrations(db_path, MIGRATIONS_DIR)
    assert report["current_version"] == 9
    assert get_user_version(sqlite3.connect(str(db_path))) == 9
    # Re-run stays a no-op.
    assert run_migrations(db_path, MIGRATIONS_DIR)["applied"] == []
