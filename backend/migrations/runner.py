"""Versioned plain-SQL migration runner for ThreadAngle (Phase 1, Gate 3).

Applies ordered ``NNNN_name.sql`` files from ``backend/migrations/`` to the
local SQLite database, tracking the applied version in
``PRAGMA user_version``.

Design rules (readiness report §4 task 1.3, acceptance A7/A8):

* Plain SQL only — a future migration is just a new numbered ``.sql`` file.
  No Alembic, no ORM dependency; this module imports stdlib only, so it can
  run before the app (and its fail-fast secrets) is imported.
* Additive only — the runner NEVER drops a column, table, index, record or
  constraint. For ``ALTER TABLE ... ADD COLUMN`` it first checks
  ``PRAGMA table_info`` and skips (logging it) any column that already
  exists. SQLite has no ``ADD COLUMN IF NOT EXISTS``, so the check-then-add
  is what makes re-running — and running against a DB that already has the
  columns — a no-op.
* Idempotent — re-running the runner after everything is applied changes
  nothing (files with a version <= ``user_version`` are skipped) and logs
  that the database is already in sync.
* Loud failure — each migration file runs in a single transaction. Any
  error rolls that file back and raises :class:`MigrationError`; the
  caller (``main.py`` startup) must let that fail the boot rather than
  start on a half-migrated DB. ``user_version`` is only advanced after a
  file applies cleanly.
* 0001 baseline note — on the Phase 0 snapshot the schema already exactly
  matches ``models.py`` (zero missing columns), so 0001's ``ALTER``s are
  all skipped there and it only stamps ``user_version = 1``. On a database
  that genuinely lacks model columns (e.g. the laptop DB, whose state is
  unverified), the same 0001 adds exactly the missing ones. The ``ADD
  COLUMN`` forms are deliberately nullable even where the model says
  ``nullable=False``: SQLite rejects adding a ``NOT NULL`` column without a
  constant default, and the ``CREATE TABLE`` forms in 0001 carry the full
  constraints for databases built from scratch.

Usage::

    python -m migrations.runner --db backend/threadangle.db
    python -m migrations.runner --url "sqlite+aiosqlite:////path/to.db"

From ``main.py`` startup (before ``Base.metadata.create_all``)::

    from migrations.runner import run_migrations_for_url
    run_migrations_for_url(DATABASE_URL)
"""

from __future__ import annotations

import argparse
import logging
import re
import sqlite3
import sys
from pathlib import Path

logger = logging.getLogger("migrations.runner")

DEFAULT_MIGRATIONS_DIR = Path(__file__).resolve().parent

_MIGRATION_FILE_RE = re.compile(r"^(\d+)_.*\.sql$", re.IGNORECASE)
_ALTER_ADD_COLUMN_RE = re.compile(
    r"""^\s*ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?
        (?:"(?P<tq>[^"]+)"|`(?P<tb>[^`]+)`|\[(?P<tbr>[^\]]+)\]|(?P<tu>\w+))
        \s+ADD\s+(?:COLUMN\s+)?
        (?:"(?P<cq>[^"]+)"|`(?P<cb>[^`]+)`|\[(?P<cbr>[^\]]+)\]|(?P<cu>\w+))""",
    re.IGNORECASE | re.VERBOSE,
)


class MigrationError(Exception):
    """Raised when a migration cannot be applied. Never swallow this."""


def get_user_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0]) if row else 0


def set_user_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(f"PRAGMA user_version = {int(version)}")


def _split_statements(sql: str) -> list[str]:
    """Split SQL text into statements, respecting quotes and comments.

    A naive ``str.split(";")`` would break on semicolons inside string
    literals; this scanner tracks single/double-quoted strings, backtick
    and bracket-quoted identifiers, ``--`` line comments and ``/* */``
    block comments.
    """
    statements: list[str] = []
    buf: list[str] = []
    i, n = 0, len(sql)
    in_single = in_double = in_backtick = in_bracket = False
    in_line_comment = in_block_comment = False
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                buf.append(ch)
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            i += 1
            continue
        if in_single:
            buf.append(ch)
            if ch == "'":
                if nxt == "'":  # escaped quote ''
                    buf.append(nxt)
                    i += 2
                    continue
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue
        if in_backtick:
            buf.append(ch)
            if ch == "`":
                in_backtick = False
            i += 1
            continue
        if in_bracket:
            buf.append(ch)
            if ch == "]":
                in_bracket = False
            i += 1
            continue
        # Not inside anything: look for comment/string starts or terminator.
        if ch == "-" and nxt == "-":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            in_backtick = True
            buf.append(ch)
            i += 1
            continue
        if ch == "[":
            in_bracket = True
            buf.append(ch)
            i += 1
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


def _parse_alter_add_column(statement: str) -> tuple[str, str] | None:
    """Return (table, column) for ALTER TABLE ... ADD COLUMN, else None."""
    m = _ALTER_ADD_COLUMN_RE.match(statement)
    if not m:
        return None
    table = m.group("tq") or m.group("tb") or m.group("tbr") or m.group("tu")
    column = m.group("cq") or m.group("cb") or m.group("cbr") or m.group("cu")
    return table, column


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str] | None:
    """Column names of `table`, or None if the table does not exist."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if not exists:
        return None
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}


def discover_migrations(migrations_dir: Path) -> list[tuple[int, Path]]:
    """Ordered (version, path) for every ``NNNN_*.sql`` in the directory.

    Raises :class:`MigrationError` on any ``*.sql`` file whose name does
    not start with a version number — a typo'd migration name must fail
    loudly, not be silently skipped.
    """
    migrations_dir = Path(migrations_dir)
    if not migrations_dir.is_dir():
        raise MigrationError(f"migrations directory not found: {migrations_dir}")
    found: list[tuple[int, Path]] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        m = _MIGRATION_FILE_RE.match(path.name)
        if not m:
            raise MigrationError(
                f"migration file {path.name} does not match NNNN_name.sql — "
                "rename it with a version number or remove it"
            )
        found.append((int(m.group(1)), path))
    found.sort(key=lambda item: (item[0], item[1].name))
    versions = [v for v, _ in found]
    if len(set(versions)) != len(versions):
        raise MigrationError(f"duplicate migration version in {migrations_dir}")
    return found


def _apply_file(
    conn: sqlite3.Connection, version: int, path: Path
) -> list[str]:
    """Apply one migration file in a single transaction.

    Returns the list of human-readable actions taken (also logged).
    On any error the transaction is rolled back and MigrationError is
    raised; ``user_version`` is left exactly as it was.
    """
    actions: list[str] = []
    sql_text = path.read_text(encoding="utf-8")
    statements = _split_statements(sql_text)
    try:
        conn.execute("BEGIN")
        for stmt in statements:
            parsed = _parse_alter_add_column(stmt)
            if parsed is not None:
                table, column = parsed
                existing = _table_columns(conn, table)
                if existing is None:
                    raise MigrationError(
                        f"{path.name}: table {table!r} does not exist for "
                        f"statement: {stmt[:120]}"
                    )
                if column in existing:
                    msg = f"  = column {table}.{column} already present, skipped"
                    actions.append(msg)
                    logger.info(msg)
                    continue
                conn.execute(stmt)
                msg = f"  + added column {table}.{column}"
                actions.append(msg)
                logger.info(msg)
                continue
            conn.execute(stmt)
        set_user_version(conn, version)
        conn.execute("COMMIT")
    except (sqlite3.Error, MigrationError) as exc:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        if isinstance(exc, MigrationError):
            raise
        raise MigrationError(
            f"{path.name}: failed to apply migration: {exc}"
        ) from exc
    return actions


def run_migrations_on_connection(
    conn: sqlite3.Connection, migrations_dir: Path | None = None
) -> dict:
    """Apply all pending migrations on an open sqlite3 connection.

    The caller owns the connection (open/close, journal mode). Returns a
    report dict: ``previous_version``, ``current_version``,
    ``applied`` (filenames) and ``actions`` (per-statement log lines).
    """
    migrations_dir = Path(migrations_dir) if migrations_dir else DEFAULT_MIGRATIONS_DIR
    migrations = discover_migrations(migrations_dir)
    previous = get_user_version(conn)
    if migrations and previous > migrations[-1][0]:
        logger.warning(
            "database user_version=%d is newer than the latest migration "
            "(%d); nothing to apply and no downgrade will be attempted",
            previous,
            migrations[-1][0],
        )
    applied: list[str] = []
    actions: list[str] = []
    for version, path in migrations:
        if version <= previous:
            logger.info(
                "migration %s already applied (user_version=%d), skipping",
                path.name,
                previous,
            )
            continue
        logger.info("applying migration %s ...", path.name)
        file_actions = _apply_file(conn, version, path)
        applied.append(path.name)
        actions.extend(file_actions)
        logger.info(
            "migration %s applied; user_version is now %d", path.name, version
        )
    current = get_user_version(conn)
    if not applied:
        logger.info("database already in sync (user_version=%d)", current)
    return {
        "previous_version": previous,
        "current_version": current,
        "applied": applied,
        "actions": actions,
    }


def run_migrations(
    db_path: str | Path, migrations_dir: Path | None = None
) -> dict:
    """Apply all pending migrations to the SQLite file at ``db_path``.

    Creates the file if it does not exist yet (a fresh local DB is built
    by 0001's CREATE TABLEs, then by ``create_all`` at startup). The
    source file is never rewritten in place beyond the migration itself:
    only missing columns/tables/indexes are added.
    """
    db_path = Path(db_path)
    if db_path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"} and db_path.name != ":memory:":
        logger.warning("migrating unusual database filename: %s", db_path)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        if str(db_path) != ":memory:":
            # Match the app engine's WAL mode (database.py connect listener).
            conn.execute("PRAGMA journal_mode = WAL")
        return run_migrations_on_connection(conn, migrations_dir)
    finally:
        conn.close()


def _path_from_database_url(database_url: str) -> Path:
    """Resolve a SQLAlchemy SQLite URL to a filesystem path.

    Accepts ``sqlite:///path`` and ``sqlite+aiosqlite:///path``; relative
    paths resolve against ``backend/`` exactly like ``database.py``'s
    ``_normalize_database_url``. Anything else raises MigrationError —
    this runner is SQLite-only and must fail loudly rather than silently
    skip migrations on an unsupported database.
    """
    url = (database_url or "").strip()
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if url.startswith(prefix):
            raw = url[len(prefix):]
            break
    else:
        raise MigrationError(
            f"migration runner supports SQLite DATABASE_URLs only, got: "
            f"{url.split('://')[0] if '://' in url else url!r}"
        )
    if not raw or raw == ":memory:":
        raise MigrationError(
            "migration runner cannot run against an in-memory database "
            "(each connection would be a different empty DB)"
        )
    path = Path(raw)
    if not path.is_absolute():
        backend_dir = Path(__file__).resolve().parent.parent
        path = (backend_dir / path).resolve()
    return path


def run_migrations_for_url(
    database_url: str, migrations_dir: Path | None = None
) -> dict:
    """Apply pending migrations to the DB named by a SQLAlchemy URL."""
    return run_migrations(_path_from_database_url(database_url), migrations_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply pending ThreadAngle SQL migrations (Gate 3)."
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--db", help="path to the SQLite database file")
    target.add_argument("--url", help="SQLAlchemy SQLite DATABASE_URL")
    parser.add_argument(
        "--migrations-dir",
        default=None,
        help="directory of NNNN_*.sql files (default: backend/migrations/)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        if args.url:
            report = run_migrations_for_url(
                args.url,
                Path(args.migrations_dir) if args.migrations_dir else None,
            )
        else:
            report = run_migrations(
                args.db,
                Path(args.migrations_dir) if args.migrations_dir else None,
            )
    except MigrationError as exc:
        print(f"[migrations] FAILED: {exc}", file=sys.stderr)
        return 1
    if report["applied"]:
        print(
            f"[migrations] applied: {', '.join(report['applied'])}; "
            f"user_version {report['previous_version']} -> "
            f"{report['current_version']}"
        )
    else:
        print(
            f"[migrations] already in sync (user_version="
            f"{report['current_version']}); nothing applied"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
