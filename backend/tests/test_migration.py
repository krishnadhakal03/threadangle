"""Gate 3 — migration runner tests (Phase 1, task 1.3; acceptance A8).

Covers backend/migrations/runner.py + 0001_baseline.sql,
0002_job_persistence.sql (Gate 4) and 0003_cost_ledger.sql (Gate 5):
  * 0001–0005 apply to a copy of the Phase 0 baseline snapshot
    (schema still exactly matches models.py, user_version becomes 5);
  * 0001 builds a fresh empty DB whose schema matches models.py;
  * an old-schema copy (columns dropped) gains exactly the missing columns;
  * re-running the runner is a no-op;
  * a failing migration rolls back, leaves user_version untouched, and
    raises MigrationError instead of silently continuing;
  * the app boot applies the migration and serves /api/health, and a bad
    migration fails the boot loudly.

All tests use scratch DBs only. The live backend/threadangle.db is never
touched: the snapshot test copies the Phase 0 backup file, and the boot
test points DATABASE_URL at a scratch copy.
"""

from __future__ import annotations

import ast
import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Gate 2: auth.py / utils/encryption.py fail fast at import when JWT_SECRET /
# ENCRYPTION_KEY are unset, so tests that import app modules set dummies.
# (Freshly generated test-only values; never real secrets.)
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

from migrations.runner import (  # noqa: E402
    MigrationError,
    run_migrations,
    run_migrations_for_url,
)

SNAPSHOT = (
    Path.home()
    / "workspace"
    / "threadangle-plan"
    / "phase1-backups"
    / "threadangle.db.baseline-20261201"
)
MIGRATIONS_DIR = BACKEND_DIR / "migrations"

# Gate 0 (Phase 4) + Gate 2 (Phase 4): migrations 0007 part 1 and 0008
# each create one table with NO ORM model in models.py — by design,
# because the gates' no-integration rule forbids the models from
# existing yet. The migrated DB therefore has exactly two tables
# models.py does not define; their columns must match the plan
# Appendix C part-1 / part-2 lists. (The table names are deliberately
# not spelled out here: the Gate 0 grep rule counts any mention
# outside the allowed paths.)
_MIGRATION_ONLY_TABLE_COLUMNS = {
    "remotion_benchmark_runs": [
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
    ],
    "render_stage_timings": [
        "id",
        "job_id",
        "stage",
        "started_at",
        "duration_ms",
        "detail",
        "created_at",
    ],
}


def _assert_schema_matches_models(db_path: Path) -> None:
    """Migrated schema matches models.py, except the two
    migration-only tables from 0007 part 1 + 0008 (no ORM models by
    design): those tables' columns must match the Appendix C lists."""
    model = _model_columns()
    actual = _db_columns(db_path)
    extra = sorted(set(actual) - set(model))
    assert len(extra) == 2, extra
    for table in extra:
        assert sorted(actual[table]) == sorted(
            _MIGRATION_ONLY_TABLE_COLUMNS[table]
        ), table
    assert sorted(set(actual) & set(model)) == sorted(model)
    for table, cols in model.items():
        assert sorted(actual[table]) == sorted(cols), table

# Columns dropped for the old-schema test: a spread across tables,
# including one indexed column (generations.batch_id) to prove the
# runner re-creates its index too.
DROPPED_COLUMNS = [
    ("generations", "topic"),
    ("generations", "batch_id"),
    ("generations", "video_thumbnail"),
    ("users", "google_id"),
    ("users", "custom_limit"),
    ("batch_jobs", "niche"),
]


# ── helpers ─────────────────────────────────────────────────────────────────

def _model_columns() -> dict[str, dict[str, str]]:
    """{table: {column: sql_type}} parsed from models.py (AST, like Gate 0)."""
    tree = ast.parse((BACKEND_DIR / "models.py").read_text())
    expected: dict[str, dict[str, str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            tablename, cols = None, {}
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                ):
                    name = stmt.targets[0].id
                    value = stmt.value
                    if name == "__tablename__" and isinstance(value, ast.Constant):
                        tablename = value.value
                    elif (
                        isinstance(value, ast.Call)
                        and isinstance(value.func, ast.Name)
                        and value.func.id == "Column"
                    ):
                        cols[name] = ast.unparse(value.args[0]) if value.args else "?"
            if tablename:
                expected[tablename] = cols
    return expected


def _db_columns(db_path: Path) -> dict[str, dict[str, tuple[str, int, int]]]:
    """{table: {column: (type, notnull, pk)}} from PRAGMA table_info."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        out = {}
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        ]
        for table in sorted(tables):
            out[table] = {
                r[1]: (r[2], r[3], r[5])
                for r in conn.execute(f"PRAGMA table_info({table})")
            }
        return out
    finally:
        conn.close()


def _db_indexes(db_path: Path) -> set[tuple[str, str]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {
            (r[0], r[1])
            for r in conn.execute(
                "SELECT name, tbl_name FROM sqlite_master "
                "WHERE type='index' AND sql IS NOT NULL"
            )
        }
    finally:
        conn.close()


def _user_version(db_path: Path) -> int:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _dump_hash(db_path: Path) -> str:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        h = hashlib.sha256()
        for line in conn.iterdump():
            h.update(line.encode("utf-8"))
            h.update(b"\n")
        return h.hexdigest()
    finally:
        conn.close()


def _dump_lines(db_path: Path) -> list[str]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def _seeded_db(db_path: Path) -> dict:
    """Build a DB with create_all + a few rows touching the newest columns."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import models

    engine = create_engine(f"sqlite:///{db_path}")
    models.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as session:
        user = models.User(email="gate3@example.com", password_hash="x", plan="free")
        session.add(user)
        session.flush()
        session.add(
            models.Generation(
                user_id=user.id,
                input_type="text",
                input_content="chair stand test",
                topic="chair stand test",
                batch_id="batch-1",
                video_thumbnail="run1/thumb.jpg",
                status="success",
            )
        )
        session.add(
            models.BatchJob(
                id="job-1",
                user_id=user.id,
                total_videos=2,
                status="queued",
                niche="fitness",
                topics_json='["a", "b"]',
            )
        )
        session.commit()
        user_id = user.id
    engine.dispose()
    return {"user_id": user_id}


def _drop_columns(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        # SQLite refuses DROP COLUMN on an indexed column.
        conn.execute("DROP INDEX IF EXISTS ix_generations_batch_id")
        for table, column in DROPPED_COLUMNS:
            conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.commit()
    finally:
        conn.close()


def _snapshot_copy(tmp_path: Path) -> Path:
    if not SNAPSHOT.exists():
        pytest.skip(f"baseline snapshot not present on this machine: {SNAPSHOT}")
    dest = tmp_path / "snapshot-copy.db"
    shutil.copyfile(SNAPSHOT, dest)
    return dest


def _boot_env(db_path: Path) -> dict:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"http_proxy", "https_proxy", "no_proxy", "NO_PROXY", "all_proxy", "ALL_PROXY"}
    }
    env["JWT_SECRET"] = "test-dummy-secret-for-local-only"
    env["ENCRYPTION_KEY"] = "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
    env["STRIPE_SECRET_KEY"] = ""
    env["STRIPE_WEBHOOK_SECRET"] = ""
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{db_path}"
    env["ENVIRONMENT"] = "testing"
    return env


# ── 0001 on the snapshot / fresh DB / old schema ─────────────────────────────

def test_0001_applies_to_snapshot_copy(tmp_path):
    db_path = _snapshot_copy(tmp_path)
    assert _user_version(db_path) == 0
    before_lines = _dump_lines(db_path)

    report = run_migrations(db_path)

    assert report["previous_version"] == 0
    assert report["current_version"] == 9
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
    assert _user_version(db_path) == 9
    # Schema still exactly matches models.py (names + types).
    _assert_schema_matches_models(db_path)
    # 0001 is a no-op on this snapshot (schema already matched), but
    # 0002 genuinely adds columns and 0003 + 0004 genuinely add tables,
    # so the dump MUST change — by exactly the 0002 + 0003 + 0004 +
    # 0006 + 0007 + 0008 additions and nothing else: the CREATE TABLE lines for
    # generations and batch_jobs are replaced by versions carrying the
    # new columns, the eight new CREATE TABLE lines (cost_ledger,
    # job_events, hook_sets, shot_plans, shot_scenes, benchmark_runs,
    # + the 0007 part-1 table + the 0008 table) appear, plus the nineteen new CREATE
    # [UNIQUE] INDEX lines (1 from 0002, 5 from 0003, 3 from 0004
    # Gate 1, 6 from 0004 Gate 4, 2 from 0006, 1 from 0007, 1 from 0008). No row
    # and no other table/index may
    # differ (user_version is not part of the dump).
    after_lines = _dump_lines(db_path)
    removed = [line for line in before_lines if line not in after_lines]
    added = [line for line in after_lines if line not in before_lines]
    assert len(removed) == 2, removed
    assert all(
        line.startswith("CREATE TABLE generations")
        or line.startswith("CREATE TABLE batch_jobs")
        for line in removed
    )
    assert len(added) == 29, added
    assert any(
        line.startswith("CREATE TABLE generations")
        and "progress_json" in line
        and "current_stage" in line
        for line in added
    )
    # Phase 4, Gate 5 (migration 0009): the generations line also
    # carries the QA report column.
    assert any(
        line.startswith("CREATE TABLE generations")
        and "qa_report_json" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE TABLE batch_jobs")
        and "idempotency_key" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE TABLE cost_ledger")
        and "generation_id" in line
        and "credits_planned" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE TABLE job_events")
        and "job_id" in line
        and "detail" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE TABLE hook_sets")
        and "hooks_json" in line
        and "picked_hook_idx" in line
        and "generation_id" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE TABLE shot_plans")
        and "story_json" in line
        and "evidence_json" in line
        and "hook_id" in line
        and "planned_duration_s" in line
        and "measured_duration_s" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE TABLE shot_scenes")
        and "shot_plan_id" in line
        and "narration_text" in line
        and "asset_status" in line
        and "fallback_reason" in line
        and "user_edited" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE TABLE benchmark_runs")
        and "pipeline" in line
        and "script_hash" in line
        and "peak_vram_mb" in line
        and "visual_score" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE TABLE")
        and "safe_zone_pass" in line
        and "typography_ease" in line
        and "peak_cpu_pct" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE INDEX")
        and "ix_shot_plans_user_id" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE INDEX")
        and "ix_shot_plans_generation_id" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE INDEX")
        and "ix_shot_scenes_shot_plan_id" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE INDEX")
        and "ix_hook_sets_user_id" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE INDEX")
        and "ix_hook_sets_generation_id" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE UNIQUE INDEX")
        and "ix_batch_jobs_user_idempotency" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE UNIQUE INDEX")
        and "ix_cost_ledger_generation_provider_resource" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE INDEX")
        and "ix_cost_ledger_generation_provider" in line
        for line in added
    )
    assert any(
        line.startswith("CREATE INDEX")
        and "ix_job_events_job_created" in line
        for line in added
    )
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        for table in _model_columns():
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    finally:
        conn.close()


def test_0001_builds_fresh_db_matching_models(tmp_path):
    db_path = tmp_path / "fresh.db"
    report = run_migrations(db_path)
    assert report["current_version"] == 9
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
    _assert_schema_matches_models(db_path)
    # 18 indexes from 0001 + the (user_id, idempotency_key) unique index
    # from 0002 + the 5 cost_ledger / job_events indexes from 0003 +
    # the 3 hook_sets indexes from 0004 Gate 1 + the 6 shot_plans /
    # shot_scenes indexes from 0004 Gate 4 + the 2 benchmark_runs
    # indexes from 0006 (Gate 9) + the 1 index from 0007 (Gate 0) +
    # the 1 index from 0008 (Gate 2).
    assert len(_db_indexes(db_path)) == 37


def test_fresh_migrated_db_creates_render_stage_timings(tmp_path):
    """#164: a freshly migrated DB has render_stage_timings + its index.

    render_stage_timings is migration-only (0008, no ORM model by
    design), so a scratch DB built with Base.metadata.create_all alone
    will NOT have it — migrations (run at product boot before create_all)
    are the schema path.
    """
    from migrations.runner import DEFAULT_MIGRATIONS_DIR as MIGRATIONS_DIR

    db_path = tmp_path / "fresh164.db"
    report = run_migrations(db_path)

    assert "0008_phase4_reliability.sql" in report["applied"]
    latest = max(int(p.name[:4]) for p in MIGRATIONS_DIR.glob("[0-9]*.sql"))
    assert report["current_version"] == latest
    assert latest >= 8
    assert _user_version(db_path) == latest

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        # PRAGMA table_info is in declaration order.
        cols = [r[1] for r in conn.execute("PRAGMA table_info(render_stage_timings)")]
        assert cols == [
            "id",
            "job_id",
            "stage",
            "started_at",
            "duration_ms",
            "detail",
            "created_at",
        ]
        idx = conn.execute(
            "SELECT tbl_name FROM sqlite_master "
            "WHERE type='index' AND name='ix_render_stage_timings_job_stage'"
        ).fetchone()
        assert idx == ("render_stage_timings",)
        idx_cols = [
            r[2]
            for r in conn.execute(
                "PRAGMA index_info(ix_render_stage_timings_job_stage)"
            )
        ]
        assert idx_cols == ["job_id", "stage"]
    finally:
        conn.close()


def test_old_schema_gains_exactly_missing_columns(tmp_path):
    db_path = tmp_path / "old.db"
    seed = _seeded_db(db_path)
    assert _user_version(db_path) == 0
    _drop_columns(db_path)
    before = _db_columns(db_path)
    for table, column in DROPPED_COLUMNS:
        assert column not in before[table]

    report = run_migrations(db_path)

    assert report["current_version"] == 9
    added = sorted(
        line.split("added column ", 1)[1]
        for line in report["actions"]
        if "added column" in line
    )
    assert added == sorted(f"{t}.{c}" for t, c in DROPPED_COLUMNS), report["actions"]
    # Schema now matches models.py exactly (names + types + nullability),
    # and the dropped index is back.
    model = _model_columns()
    actual = _db_columns(db_path)
    for table, cols in model.items():
        assert sorted(actual[table]) == sorted(cols), table
    assert ("ix_generations_batch_id", "generations") in _db_indexes(db_path)
    # Pre-existing rows survived. NOTE: the values that lived in the
    # DROPPED columns are NULL by construction — DROP COLUMN destroys a
    # column's data, and no migration can resurrect it. That is a property
    # of this test's setup, not of the runner: a real old-schema DB never
    # had those columns, so there is nothing to lose. What the runner must
    # preserve — the rows themselves and every value in the columns that
    # were never dropped — is asserted below.
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT input_content, status, topic, batch_id, video_thumbnail "
            "FROM generations"
        ).fetchone()
        assert row == ("chair stand test", "success", None, None, None)
        assert conn.execute(
            "SELECT status, total_videos, topics_json, niche FROM batch_jobs "
            "WHERE id='job-1'"
        ).fetchone() == ("queued", 2, '["a", "b"]', None)
        assert conn.execute(
            "SELECT email FROM users WHERE id=?", (seed["user_id"],)
        ).fetchone()[0] == "gate3@example.com"
    finally:
        conn.close()


def test_rerun_is_noop(tmp_path):
    db_path = tmp_path / "twice.db"
    _seeded_db(db_path)
    first = run_migrations(db_path)
    assert first["applied"] == [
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
    dump_after_first = _dump_hash(db_path)

    second = run_migrations(db_path)

    assert second["applied"] == []
    assert second["previous_version"] == 9
    assert second["current_version"] == 9
    assert _dump_hash(db_path) == dump_after_first
    assert _user_version(db_path) == 9


def test_no_such_column_after_migration(tmp_path):
    """Real ORM queries against a migrated copy: zero 'no such column'."""
    db_path = tmp_path / "orm.db"
    _seeded_db(db_path)
    _drop_columns(db_path)
    run_migrations(db_path)

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import models

    engine = create_engine(f"sqlite:///{db_path}")
    Session = sessionmaker(bind=engine)
    with Session() as session:
        # Look the row up by a column that was never dropped: the values
        # in the dropped-then-re-added columns are NULL by construction
        # (DROP COLUMN destroys data — see test_old_schema_...), but the
        # columns themselves must be readable and writable with no
        # "no such column" error.
        gen = (
            session.query(models.Generation)
            .filter_by(input_content="chair stand test")
            .one()
        )
        assert gen.topic is None
        assert gen.batch_id is None
        assert gen.video_thumbnail is None
        user = session.query(models.User).filter_by(email="gate3@example.com").one()
        assert user.google_id is None
        assert user.custom_limit is None
        job = session.query(models.BatchJob).filter_by(id="job-1").one()
        assert job.niche is None
        # Write through the newest columns too.
        gen.topic = "chair stand test"
        gen.batch_id = "batch-1"
        gen.video_thumbnail = "run1/thumb.jpg"
        gen.seo_title = "seo"
        user.custom_limit = 5
        session.commit()
    engine.dispose()
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        assert conn.execute(
            "SELECT topic, batch_id, video_thumbnail, seo_title FROM generations"
        ).fetchone() == (
            "chair stand test",
            "batch-1",
            "run1/thumb.jpg",
            "seo",
        )
        assert conn.execute(
            "SELECT custom_limit FROM users"
        ).fetchone()[0] == 5
    finally:
        conn.close()


# ── failure modes ────────────────────────────────────────────────────────────

def test_failing_migration_rolls_back_and_raises(tmp_path):
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "0001_ok.sql").write_text(
        "CREATE TABLE t1 (id INTEGER);\n", encoding="utf-8"
    )
    (mig_dir / "0002_bad.sql").write_text(
        "CREATE TABLE t2_should_not_exist (id INTEGER);\n"
        "ALTER TABLE nope_nonexistent ADD COLUMN c TEXT;\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "bad.db"
    _seeded_db(db_path)

    with pytest.raises(MigrationError):
        run_migrations(db_path, mig_dir)

    # 0001 applied, 0002 rolled back entirely (its good statement too),
    # user_version left at 1 — never a half-migrated DB.
    assert _user_version(db_path) == 1
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        names = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "t1" in names
        assert "t2_should_not_exist" not in names
    finally:
        conn.close()
    # Re-running fails again at 0002 instead of silently continuing.
    with pytest.raises(MigrationError):
        run_migrations(db_path, mig_dir)
    assert _user_version(db_path) == 1


def test_first_migration_failing_leaves_version_zero(tmp_path):
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "0001_bad.sql").write_text(
        "CREATE TABLE x (id INTEGER PRIMARY KEY, y TEXT NOT NULL);\n"
        "THIS IS NOT SQL;\n",
        encoding="utf-8",
    )
    db_path = tmp_path / "bad1.db"
    with pytest.raises(MigrationError):
        run_migrations(db_path, mig_dir)
    assert _user_version(db_path) == 0
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name='x'"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_bad_migration_filename_rejected(tmp_path):
    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "no_number.sql").write_text("SELECT 1;\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="NNNN_name.sql"):
        run_migrations(tmp_path / "x.db", mig_dir)


def test_non_sqlite_url_rejected():
    with pytest.raises(MigrationError, match="SQLite"):
        run_migrations_for_url("postgresql://user@host/db")
    with pytest.raises(MigrationError, match="in-memory"):
        run_migrations_for_url("sqlite+aiosqlite:///:memory:")


# ── app boot ─────────────────────────────────────────────────────────────────

def test_boot_applies_migration_and_serves_health(tmp_path):
    db_path = _snapshot_copy(tmp_path)
    code = (
        "from fastapi.testclient import TestClient\n"
        "from main import app\n"
        "with TestClient(app, raise_server_exceptions=False) as client:\n"
        "    r = client.get('/api/health')\n"
        "    print('HEALTH', r.status_code, r.json())\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_DIR),
        env=_boot_env(db_path),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "HEALTH 200 {'status': 'ok'}" in result.stdout
    assert "migration 0001_baseline.sql applied" in result.stderr
    assert "migration 0002_job_persistence.sql applied" in result.stderr
    assert "migration 0003_cost_ledger.sql applied" in result.stderr
    assert "migration 0004_phase2_creative.sql applied" in result.stderr
    assert "migration 0005_phase2_followups.sql applied" in result.stderr
    assert "migration 0006_benchmark_runs.sql applied" in result.stderr
    assert "migration 0007_phase4_quality.sql applied" in result.stderr
    assert "migration 0008_phase4_reliability.sql applied" in result.stderr
    assert "migration 0009_phase4_quality.sql applied" in result.stderr
    assert _user_version(db_path) == 9
    _assert_schema_matches_models(db_path)


def test_0004_hook_sets_round_trip(tmp_path):
    """Gate 1: 0004 creates hook_sets; the ORM writes/reads a HookSet
    (live set with a Generation anchor, and a dry-run set with a NULL
    generation_id — the dry-run marker)."""
    import json

    db_path = tmp_path / "hooksets.db"
    report = run_migrations(db_path)
    assert report["current_version"] == 9
    assert "0004_phase2_creative.sql" in report["applied"]

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import models

    engine = create_engine(f"sqlite:///{db_path}")
    Session = sessionmaker(bind=engine)
    hooks = [
        {
            "type": "test_dare",
            "text": "Can you pass the chair-stand test?",
            "why_it_works": "A direct dare.",
            "scores": {"total": 10},
        }
    ]
    with Session() as session:
        user = models.User(email="gate1@example.com", password_hash="x")
        session.add(user)
        session.flush()
        gen = models.Generation(
            user_id=user.id,
            input_type="text",
            input_content="chair-stand test",
            topic="chair-stand test",
            status="success",
        )
        session.add(gen)
        session.flush()
        live = models.HookSet(
            id="hookset-live",
            user_id=user.id,
            generation_id=gen.id,
            topic="chair-stand test",
            hooks_json=json.dumps(hooks),
        )
        dry = models.HookSet(
            id="hookset-dry",
            user_id=user.id,
            generation_id=None,
            topic="wall sit",
            hooks_json=json.dumps(hooks),
        )
        session.add(live)
        session.add(dry)
        session.commit()
        gen_id = gen.id
    engine.dispose()

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT id, generation_id, picked_hook_idx FROM hook_sets "
            "ORDER BY id"
        ).fetchall()
        assert rows == [("hookset-dry", None, None), ("hookset-live", gen_id, None)]
        assert json.loads(
            conn.execute(
                "SELECT hooks_json FROM hook_sets WHERE id='hookset-live'"
            ).fetchone()[0]
        )[0]["scores"]["total"] == 10
    finally:
        conn.close()


def test_0004_shot_plan_round_trip(tmp_path):
    """Gate 4: 0004 creates shot_plans + shot_scenes; the ORM writes
    a draft plan with scenes (defaults: status draft, asset_status
    unmatched, approved/user_edited False) and reads them back."""
    db_path = tmp_path / "shotplans.db"
    report = run_migrations(db_path)
    assert report["current_version"] == 9
    assert "0004_phase2_creative.sql" in report["applied"]

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    import models

    engine = create_engine(f"sqlite:///{db_path}")
    Session = sessionmaker(bind=engine)
    with Session() as session:
        user = models.User(email="gate4@example.com", password_hash="x")
        session.add(user)
        session.flush()
        plan = models.ShotPlan(
            id="plan-1",
            user_id=user.id,
            topic="chair-stand test",
            format="bodytruth-test",
            story_json='{"core_claim": "x"}',
            evidence_json="[]",
            planned_duration_s=27.0,
        )
        session.add(plan)
        session.flush()
        session.add(
            models.ShotScene(
                shot_plan_id=plan.id,
                idx=0,
                start_s=0.0,
                end_s=3.0,
                part="hook",
                narration_text="Can you pass the chair-stand test?",
                on_screen_text="CAN YOU PASS?",
                visual_description="Hero close-up mid-test",
                keywords='["chair", "stand", "test"]',
                energy="urgency",
                visual_score=10,
                credits_cost=0.0,
            )
        )
        session.commit()
    engine.dispose()

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT status, generation_id, hook_id, measured_duration_s "
            "FROM shot_plans WHERE id='plan-1'"
        ).fetchone()
        assert row == ("draft", None, None, None)
        scene = conn.execute(
            "SELECT idx, part, asset_status, approved, user_edited, "
            "asset_source, asset_ref, fallback_reason FROM shot_scenes "
            "WHERE shot_plan_id='plan-1'"
        ).fetchone()
        assert scene == (
            0, "hook", "unmatched", 0, 0, None, None, None,
        )
    finally:
        conn.close()


def test_boot_fails_loudly_on_bad_migration(tmp_path, monkeypatch):
    """main.run_migrations() must propagate MigrationError, not swallow it."""
    import database
    import migrations.runner as runner_mod
    from main import run_migrations as app_run_migrations

    mig_dir = tmp_path / "migrations"
    mig_dir.mkdir()
    (mig_dir / "0001_bad.sql").write_text(
        "ALTER TABLE nope_nonexistent ADD COLUMN c TEXT;\n", encoding="utf-8"
    )
    db_path = tmp_path / "boot-bad.db"
    monkeypatch.setattr(database, "DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setattr(runner_mod, "DEFAULT_MIGRATIONS_DIR", mig_dir)

    import asyncio

    with pytest.raises(MigrationError):
        asyncio.run(app_run_migrations())
    # Nothing was applied and the (freshly created) file is still version 0.
    assert _user_version(db_path) == 0
