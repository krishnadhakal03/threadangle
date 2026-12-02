#!/usr/bin/env bash
# backup_db.sh — ThreadAngle SQLite backup (Phase 1, Gate 3).
#
# Backs up backend/threadangle.db with sqlite3's online `.backup` (safe
# against a live WAL database — never copy the .db file directly), gzip
# compresses it to a timestamped file, verifies the backup's LOGICAL
# content (SQL-dump hash) against the source, prunes backups older than
# the retention window, and optionally copies the backup off-host.
#
# Usage:
#   scripts/backup_db.sh [DB_PATH] [BACKUP_DIR]
#   THREADANGLE_DB=/path/to/threadangle.db \
#   THREADANGLE_BACKUP_DIR=/path/to/backups \
#   THREADANGLE_BACKUP_OFFHOST=/mnt/offhost/threadangle-backups \
#   THREADANGLE_BACKUP_KEEP_DAYS=14 \
#     scripts/backup_db.sh
#
# Defaults: DB = <repo>/backend/threadangle.db, backups go to
# <repo>/backups/ as threadangle-YYYYMMDD-HHMMSS.db.gz.
#
# Exit codes: 0 = backup written + SHA-verified; 1 = refused/failed
# (missing DB, missing sqlite3+python3, backup or verification error).
# An unreachable off-host location only WARNS — the local backup itself
# already succeeded and is verified.
#
# Restore drill (run after every backup change, and before Gate 4):
#   gunzip -c backups/threadangle-<ts>.db.gz > /tmp/restored.db
#   DATABASE_URL=sqlite+aiosqlite:////tmp/restored.db <boot the app>
#   curl localhost:8000/api/health   # expect {"status":"ok"}
#   sqlite3 /tmp/restored.db "PRAGMA user_version; SELECT COUNT(*) FROM generations;"
# See the Gate 3 report for the exact drill commands and results.
# Windows equivalent: scripts/backup_db.ps1 (same layout, Compress-Archive).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DB_PATH="${1:-${THREADANGLE_DB:-$REPO_ROOT/backend/threadangle.db}}"
BACKUP_DIR="${2:-${THREADANGLE_BACKUP_DIR:-$REPO_ROOT/backups}}"
OFFHOST_DIR="${THREADANGLE_BACKUP_OFFHOST:-}"
KEEP_DAYS="${THREADANGLE_BACKUP_KEEP_DAYS:-14}"

# --- Refuse to run if the DB file is missing -------------------------------
if [[ ! -f "$DB_PATH" ]]; then
    echo "[backup] ERROR: database file not found: $DB_PATH" >&2
    echo "[backup] Refusing to back up a missing DB (a backup of nothing would look like success)." >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
TS="$(date +%Y%m%d-%H%M%S)"
BACKUP_FILE="$BACKUP_DIR/threadangle-$TS.db.gz"
TMP_DB="$(mktemp "$BACKUP_DIR/.threadangle-backup-XXXXXX.db")"
trap 'rm -f "$TMP_DB"' EXIT

# --- Online backup (safe on a live WAL DB) ----------------------------------
if command -v sqlite3 >/dev/null 2>&1; then
    sqlite3 "$DB_PATH" ".backup '$TMP_DB'"
elif command -v python3 >/dev/null 2>&1; then
    echo "[backup] sqlite3 CLI not found; falling back to Python sqlite3 backup API." >&2
    THREADANGLE_BACKUP_SRC="$DB_PATH" THREADANGLE_BACKUP_DST="$TMP_DB" python3 -c "
import os, sqlite3
src = sqlite3.connect('file:' + os.environ['THREADANGLE_BACKUP_SRC'] + '?mode=ro', uri=True)
dst = sqlite3.connect(os.environ['THREADANGLE_BACKUP_DST'])
src.backup(dst)
dst.close(); src.close()
"
else
    echo "[backup] ERROR: neither 'sqlite3' nor 'python3' is available; cannot back up safely." >&2
    exit 1
fi

# --- Compress ----------------------------------------------------------------
gzip -c "$TMP_DB" > "$BACKUP_FILE"
rm -f "$TMP_DB"
trap - EXIT

# --- Verify: LOGICAL content must be identical --------------------------------
# NOTE: a raw file SHA256 is the WRONG check here — sqlite3 `.backup`
# copies pages, not bytes, so the backup file differs from the source in
# header bookkeeping only (file change counter, schema cookie), while
# holding identical schema + rows. Verified 2026-12-02: backup file SHA
# differed but `.dump` SHA256 was identical. So compare the SQL dumps.
dump_sha() {
    if command -v sqlite3 >/dev/null 2>&1; then
        sqlite3 "$1" .dump | sha256sum | awk '{print $1}'
    else
        python3 -c "
import sqlite3, sys, hashlib
conn = sqlite3.connect('file:' + sys.argv[1] + '?mode=ro', uri=True)
h = hashlib.sha256()
for line in conn.iterdump():
    h.update(line.encode('utf-8')); h.update(b'\n')
print(h.hexdigest())
" "$1"
    fi
}
SRC_SHA="$(sha256sum "$DB_PATH" | awk '{print $1}')"
VERIFY_DB="$(mktemp "$BACKUP_DIR/.threadangle-verify-XXXXXX.db")"
gunzip -c "$BACKUP_FILE" > "$VERIFY_DB"
SRC_DUMP_SHA="$(dump_sha "$DB_PATH")"
BACKUP_DUMP_SHA="$(dump_sha "$VERIFY_DB")"
rm -f "$VERIFY_DB"
if [[ "$SRC_DUMP_SHA" != "$BACKUP_DUMP_SHA" ]]; then
    echo "[backup] ERROR: content mismatch after backup! source dump=$SRC_DUMP_SHA backup dump=$BACKUP_DUMP_SHA" >&2
    echo "[backup] Keeping the suspect file for inspection: $BACKUP_FILE" >&2
    exit 1
fi

# --- Retention: keep KEEP_DAYS days ------------------------------------------
find "$BACKUP_DIR" -maxdepth 1 -name 'threadangle-*.db.gz' -type f -mtime "+$KEEP_DAYS" -print -delete || true

# --- Off-host copy (documented parameter; warn-only on failure) -------------
if [[ -n "$OFFHOST_DIR" ]]; then
    if [[ -d "$OFFHOST_DIR" ]] && cp "$BACKUP_FILE" "$OFFHOST_DIR/" 2>/dev/null; then
        echo "[backup] off-host copy: $OFFHOST_DIR/$(basename "$BACKUP_FILE")"
    else
        echo "[backup] WARNING: off-host location '$OFFHOST_DIR' is missing or not writable — local backup is still valid; copy it manually." >&2
    fi
fi

echo "[backup] OK: $BACKUP_FILE"
echo "[backup] source file SHA256: $SRC_SHA"
echo "[backup] logical content verified: SQL-dump SHA256 $SRC_DUMP_SHA matches the source"
echo "[backup] size: $(du -h "$BACKUP_FILE" | cut -f1) compressed"
