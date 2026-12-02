"""Gate 3 — backup + restore tests (Phase 1, task 1.3; acceptance A7).

Covers scripts/backup_db.sh (the Linux script; the Windows
scripts/backup_db.ps1 is the same layout with Compress-Archive and is
NOT executable on this Linux VM — see the gate report):
  * the script refuses to run when the DB file is missing;
  * backup + restore round-trips a seeded DB (dump hash identical, every
    seeded row intact) and the Phase 0 baseline snapshot;
  * the app boots against the restored copy and serves /api/health;
  * old backups are pruned after the retention window;
  * an unreachable off-host location only warns — the local backup still
    succeeds.

All tests use scratch DBs and scratch backup dirs. The live
backend/threadangle.db is never written; the snapshot test only reads
the Phase 0 backup file.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# Gate 2: app modules fail fast without these; the boot test needs them.
os.environ.setdefault("JWT_SECRET", "test-secret")
os.environ.setdefault(
    "ENCRYPTION_KEY", "vCFWJC-V0zOgUtPquz3O33TOzSmZB7A-V4I5qHWEM8o="
)

REPO_ROOT = BACKEND_DIR.parent
BACKUP_SH = REPO_ROOT / "scripts" / "backup_db.sh"
SNAPSHOT = (
    Path.home()
    / "workspace"
    / "threadangle-plan"
    / "phase1-backups"
    / "threadangle.db.baseline-20261201"
)


# ── helpers ─────────────────────────────────────────────────────────────────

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


def _table_rows(db_path: Path) -> dict[str, list[tuple]]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        out = {}
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        for table in tables:
            out[table] = conn.execute(f"SELECT * FROM {table}").fetchall()
        return out
    finally:
        conn.close()


def _user_version(db_path: Path) -> int:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _seeded_db(db_path: Path) -> None:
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
            models.Generation(
                user_id=user.id,
                input_type="text",
                input_content="second video",
                topic="second",
                status="failed",
                error_message="boom",
            )
        )
        session.add(
            models.BatchJob(
                id="job-1",
                user_id=user.id,
                total_videos=2,
                completed_videos=1,
                status="processing",
                niche="fitness",
                topics_json='["a", "b"]',
            )
        )
        session.commit()
    engine.dispose()


def _run_backup(db_path: Path, backup_dir: Path, extra_env: dict | None = None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("THREADANGLE_BACKUP")}
    env["THREADANGLE_DB"] = str(db_path)
    env["THREADANGLE_BACKUP_DIR"] = str(backup_dir)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(BACKUP_SH)],
        capture_output=True,
        text=True,
        timeout=120,
        env=env,
    )


def _gunzip(gz_path: Path, dest: Path) -> None:
    import gzip

    with gzip.open(gz_path, "rb") as src, open(dest, "wb") as out:
        shutil.copyfileobj(src, out)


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


# ── tests ───────────────────────────────────────────────────────────────────

def test_backup_refuses_missing_db(tmp_path):
    backup_dir = tmp_path / "backups"
    result = _run_backup(tmp_path / "does-not-exist.db", backup_dir)
    assert result.returncode != 0
    assert "not found" in result.stderr
    assert not list(backup_dir.glob("*.db.gz")) if backup_dir.exists() else True


def test_backup_restore_roundtrip_seeded(tmp_path):
    db_path = tmp_path / "live.db"
    _seeded_db(db_path)
    backup_dir = tmp_path / "backups"

    result = _run_backup(db_path, backup_dir)

    assert result.returncode == 0, result.stderr
    assert "logical content verified" in result.stdout
    gz_files = sorted(backup_dir.glob("threadangle-*.db.gz"))
    assert len(gz_files) == 1
    restored = tmp_path / "restored.db"
    _gunzip(gz_files[0], restored)
    # Logical content identical (dump hash) and every seeded row intact.
    assert _dump_hash(restored) == _dump_hash(db_path)
    assert _table_rows(restored) == _table_rows(db_path)
    assert _user_version(restored) == _user_version(db_path)
    conn = sqlite3.connect(f"file:{restored}?mode=ro", uri=True)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute(
            "SELECT topic FROM generations WHERE batch_id='batch-1'"
        ).fetchone()[0] == "chair stand test"
        assert conn.execute(
            "SELECT COUNT(*) FROM generations"
        ).fetchone()[0] == 2
        assert conn.execute(
            "SELECT status FROM batch_jobs WHERE id='job-1'"
        ).fetchone()[0] == "processing"
    finally:
        conn.close()


def test_backup_restore_roundtrip_snapshot(tmp_path):
    if not SNAPSHOT.exists():
        pytest.skip(f"baseline snapshot not present on this machine: {SNAPSHOT}")
    db_path = tmp_path / "snapshot-copy.db"
    shutil.copyfile(SNAPSHOT, db_path)
    backup_dir = tmp_path / "backups"

    result = _run_backup(db_path, backup_dir)

    assert result.returncode == 0, result.stderr
    gz_files = sorted(backup_dir.glob("threadangle-*.db.gz"))
    assert len(gz_files) == 1
    restored = tmp_path / "restored.db"
    _gunzip(gz_files[0], restored)
    assert _dump_hash(restored) == _dump_hash(db_path)
    assert _table_rows(restored) == _table_rows(db_path)
    assert _user_version(restored) == 0


def test_restored_copy_boots_and_serves_health(tmp_path):
    db_path = tmp_path / "live.db"
    _seeded_db(db_path)
    backup_dir = tmp_path / "backups"
    assert _run_backup(db_path, backup_dir).returncode == 0
    gz_file = next(backup_dir.glob("threadangle-*.db.gz"))
    restored = tmp_path / "restored.db"
    _gunzip(gz_file, restored)
    rows_before = _table_rows(restored)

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
        env=_boot_env(restored),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "HEALTH 200 {'status': 'ok'}" in result.stdout
    # The boot migrates the restored copy (user_version 0 -> 8: 0001–0008).
    # Every seeded row survives the boot — except the one
    # non-terminal batch row, which startup recovery (Gate 4) honestly
    # marks failed: the backup was taken mid-batch, so that batch can
    # never complete and must not stay "processing" forever.
    assert _user_version(restored) == 8
    rows_after = _table_rows(restored)
    # The boot adds exactly two tables (0007 part 1 + 0008, both
    # migration-only, no ORM model) and both are empty; every
    # pre-boot table is intact.
    extra_tables = set(rows_after) - set(rows_before)
    assert len(extra_tables) == 2, extra_tables
    for _table in extra_tables:
        assert rows_after[_table] == []
    assert set(rows_after) >= set(rows_before)
    for table, rows in rows_before.items():
        if table != "batch_jobs":
            assert rows_after[table] == rows, table
    assert len(rows_after["batch_jobs"]) == 1
    conn = sqlite3.connect(f"file:{restored}?mode=ro", uri=True)
    try:
        job = conn.execute(
            "SELECT user_id, total_videos, completed_videos, failed_videos, "
            "status, niche, topics_json, error_message, completed_at, "
            "idempotency_key FROM batch_jobs WHERE id='job-1'"
        ).fetchone()
    finally:
        conn.close()
    # Same row, same counters — only status/error/completed_at changed.
    assert job[:8] == (
        1,
        2,
        1,
        0,
        "failed",
        "fitness",
        '["a", "b"]',
        "Orphaned: server restarted during generation. Please re-submit.",
    )
    assert job[8] is not None  # completed_at stamped by recovery
    assert job[9] is None  # no idempotency key on the seeded row


def test_backup_prunes_old_backups(tmp_path):
    db_path = tmp_path / "live.db"
    _seeded_db(db_path)
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    old = backup_dir / "threadangle-20000101-000000.db.gz"
    old.write_bytes(b"fake old backup")
    thirty_days_ago = time.time() - 30 * 86400
    os.utime(old, (thirty_days_ago, thirty_days_ago))

    result = _run_backup(
        db_path, backup_dir, {"THREADANGLE_BACKUP_KEEP_DAYS": "14"}
    )

    assert result.returncode == 0, result.stderr
    assert not old.exists()
    assert len(list(backup_dir.glob("threadangle-*.db.gz"))) == 1


def test_offhost_unreachable_warns_but_backup_succeeds(tmp_path):
    db_path = tmp_path / "live.db"
    _seeded_db(db_path)
    backup_dir = tmp_path / "backups"

    result = _run_backup(
        db_path,
        backup_dir,
        {"THREADANGLE_BACKUP_OFFHOST": str(tmp_path / "no-such-offhost")},
    )

    assert result.returncode == 0, result.stderr
    assert "WARNING" in result.stderr
    assert "off-host" in result.stderr
    assert len(list(backup_dir.glob("threadangle-*.db.gz"))) == 1
