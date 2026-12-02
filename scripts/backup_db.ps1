# backup_db.ps1 - ThreadAngle SQLite backup, Windows (Phase 1, Gate 3).
#
# Backs up backend\threadangle.db with sqlite3's online `.backup` (safe
# against a live WAL database - never copy the .db file directly),
# compresses it with Compress-Archive to a timestamped .zip, verifies the
# backup's LOGICAL content (SQL-dump hash) against the source, prunes
# backups older than the retention window, and optionally copies the
# backup off-host.
#
# Usage (from the repo root, or anywhere - paths default from the script):
#   .\scripts\backup_db.ps1
#   .\scripts\backup_db.ps1 -DbPath C:\AI\threadangle\backend\threadangle.db `
#       -BackupDir D:\backups\threadangle -OffHostPath \\NAS\backups -KeepDays 14
#
# Defaults: DB = <repo>\backend\threadangle.db, backups go to
# <repo>\backups\ as threadangle-YYYYMMDD-HHMMSS.db.zip.
#
# Prerequisites: the `sqlite3` CLI must be on PATH (it ships with the
# Python sqlite3 module's DLLs only as a library - install the CLI from
# https://sqlite.org/download.html or `winget install SQLite.SQLite`).
# PowerShell has no built-in SQLite backup API, so the script REFUSES to
# run without the CLI rather than risk a torn file copy.
#
# Exit codes: 0 = backup written + SHA-verified; 1 = refused/failed
# (missing DB, missing sqlite3 CLI, backup or verification error).
# An unreachable off-host location only WARNS - the local backup itself
# already succeeded and is verified.
#
# Restore drill (run after every backup change, and before Gate 4):
#   Expand-Archive backups\threadangle-<ts>.db.zip -DestinationPath C:\temp\restore
#   $env:DATABASE_URL = "sqlite+aiosqlite:///C:/temp/restore/threadangle.db"
#   # start the backend (scripts\START_THREADANGLE_LAPTOP.ps1) and check
#   # http://127.0.0.1:8000/api/health  ->  {"status":"ok"}
#   sqlite3 C:\temp\restore\threadangle.db "PRAGMA user_version; SELECT COUNT(*) FROM generations;"
# Linux equivalent: scripts/backup_db.sh (same layout, gzip instead of zip).
# See the Gate 3 report for the exact drill commands and results.
[CmdletBinding()]
param(
    [string]$DbPath = "",
    [string]$BackupDir = "",
    [string]$OffHostPath = "",
    [int]$KeepDays = 14
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
if (-not $DbPath)   { $DbPath   = Join-Path $RepoRoot "backend\threadangle.db" }
if (-not $BackupDir) { $BackupDir = Join-Path $RepoRoot "backups" }

# --- Refuse to run if the DB file is missing --------------------------------
if (-not (Test-Path -LiteralPath $DbPath -PathType Leaf)) {
    Write-Error "[backup] ERROR: database file not found: $DbPath"
    Write-Error "[backup] Refusing to back up a missing DB (a backup of nothing would look like success)."
    exit 1
}

# --- sqlite3 CLI is required (no built-in SQLite backup API in PowerShell) --
if (-not (Get-Command sqlite3 -ErrorAction SilentlyContinue)) {
    Write-Error "[backup] ERROR: 'sqlite3' CLI not found on PATH. Install it (https://sqlite.org/download.html or 'winget install SQLite.SQLite') and re-run."
    exit 1
}

New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null
$Timestamp = Get-Date -Format "yyyyMMdd-HHmmss"
$BackupFile = Join-Path $BackupDir "threadangle-$Timestamp.db.zip"
$TmpDb = Join-Path $BackupDir ".threadangle-backup-$Timestamp.db"

try {
    # --- Online backup (safe on a live WAL DB) ------------------------------
    & sqlite3 $DbPath ".backup $TmpDb"
    if ($LASTEXITCODE -ne 0) { throw "sqlite3 .backup failed with exit code $LASTEXITCODE" }

    # --- Compress ------------------------------------------------------------
    Compress-Archive -LiteralPath $TmpDb -DestinationPath $BackupFile -Force

    # --- Verify: LOGICAL content must be identical ------------------------
    # NOTE: a raw file SHA256 is the WRONG check here - sqlite3 `.backup`
    # copies pages, not bytes, so the backup file differs from the source
    # in header bookkeeping only (file change counter, schema cookie),
    # while holding identical schema + rows. Verified 2026-12-02 on
    # Linux: backup file SHA differed but `.dump` SHA256 was identical.
    # So compare the SQL dumps.
    $SrcHash = (Get-FileHash -LiteralPath $DbPath -Algorithm SHA256).Hash
    $SrcDump = Join-Path ([System.IO.Path]::GetTempPath()) "threadangle-src-dump-$Timestamp.sql"
    $BackupDump = Join-Path ([System.IO.Path]::GetTempPath()) "threadangle-backup-dump-$Timestamp.sql"
    $VerifyDir = Join-Path ([System.IO.Path]::GetTempPath()) "threadangle-backup-verify-$Timestamp"
    New-Item -ItemType Directory -Force -Path $VerifyDir | Out-Null
    try {
        & sqlite3 $DbPath ".dump" | Out-File -LiteralPath $SrcDump -Encoding utf8
        Expand-Archive -LiteralPath $BackupFile -DestinationPath $VerifyDir -Force
        $RestoredDb = Join-Path $VerifyDir ([System.IO.Path]::GetFileName($TmpDb))
        & sqlite3 $RestoredDb ".dump" | Out-File -LiteralPath $BackupDump -Encoding utf8
        $SrcDumpHash = (Get-FileHash -LiteralPath $SrcDump -Algorithm SHA256).Hash
        $BackupDumpHash = (Get-FileHash -LiteralPath $BackupDump -Algorithm SHA256).Hash
    } finally {
        Remove-Item -LiteralPath $VerifyDir -Recurse -Force -ErrorAction SilentlyContinue
        Remove-Item -LiteralPath $SrcDump, $BackupDump -Force -ErrorAction SilentlyContinue
    }
    if ($SrcDumpHash -ne $BackupDumpHash) {
        Write-Error "[backup] ERROR: content mismatch after backup! source dump=$SrcDumpHash backup dump=$BackupDumpHash"
        Write-Error "[backup] Keeping the suspect file for inspection: $BackupFile"
        exit 1
    }

    # --- Retention: keep $KeepDays days --------------------------------------
    $Cutoff = (Get-Date).AddDays(-$KeepDays)
    Get-ChildItem -LiteralPath $BackupDir -Filter "threadangle-*.db.zip" -File |
        Where-Object { $_.LastWriteTime -lt $Cutoff } |
        ForEach-Object { Write-Host "[backup] pruning old backup: $($_.Name)"; Remove-Item -LiteralPath $_.FullName -Force }

    # --- Off-host copy (documented parameter; warn-only on failure) ---------
    if ($OffHostPath) {
        try {
            if (-not (Test-Path -LiteralPath $OffHostPath -PathType Container)) { throw "off-host path does not exist or is not a directory" }
            Copy-Item -LiteralPath $BackupFile -Destination $OffHostPath -Force
            Write-Host "[backup] off-host copy: $(Join-Path $OffHostPath (Split-Path -Leaf $BackupFile))"
        } catch {
            Write-Warning "[backup] WARNING: off-host location '$OffHostPath' failed ($_) - local backup is still valid; copy it manually."
        }
    }

    $Size = (Get-Item -LiteralPath $BackupFile).Length
    Write-Host "[backup] OK: $BackupFile"
    Write-Host "[backup] source file SHA256: $SrcHash"
    Write-Host "[backup] logical content verified: SQL-dump SHA256 $SrcDumpHash matches the source"
    Write-Host "[backup] size: $Size bytes compressed"
} finally {
    Remove-Item -LiteralPath $TmpDb -Force -ErrorAction SilentlyContinue
}
