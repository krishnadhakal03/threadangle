# register_backup_task.ps1 — ThreadAngle nightly DB backup scheduler (Phase 4, Gate 2).
#
# Registers a Windows Task Scheduler task that runs scripts\backup_db.ps1
# nightly (default 03:00 local time). The task itself is LAPTOP-ONLY:
# this script is VM-verifiable (it is reviewed + dry-runnable), but the
# registered task can only be verified on the OMEN.
#
# Usage (from anywhere — paths default from the script):
#   .\scripts\register_backup_task.ps1
#   .\scripts\register_backup_task.ps1 -Time "02:30" -OffHostPath \\NAS\backups
#   .\scripts\register_backup_task.ps1 -DryRun        # print what would be registered, change nothing
#   .\scripts\register_backup_task.ps1 -Unregister   # remove the task again
#
# Prerequisites: the `sqlite3` CLI must be on PATH — same rule as
# scripts\backup_db.ps1 (PowerShell has no built-in SQLite backup API,
# so the script REFUSES to run without the CLI rather than register a
# task that would fail every night). Install it first:
# https://sqlite.org/download.html or `winget install SQLite.SQLite`.
#
# How the task runs: as the current user, only while signed in
# (LogonType Interactive — no password is stored anywhere). The laptop
# is a personal machine that is normally left signed in; if it is off
# or signed out at 03:00, -StartWhenAvailable runs the missed backup
# at the next sign-in. Off-host copy stays optional: pass
# -OffHostPath and an unreachable location only WARNS (the local
# backup itself already succeeded and is verified) — same as
# backup_db.ps1.
#
# Exit codes: 0 = registered (or dry-run printed / unregistered);
# 1 = refused/failed (missing sqlite3 CLI, missing backup script,
# task already exists without -Force, registration error).
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$TaskName = "ThreadAngleNightlyBackup",
    [string]$Time = "03:00",
    [string]$OffHostPath = "",
    [int]$KeepDays = 14,
    [switch]$Force,
    [switch]$DryRun,
    [switch]$Unregister
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$BackupScript = Join-Path $RepoRoot "scripts\backup_db.ps1"

# --- Unregister path --------------------------------------------------------
if ($Unregister) {
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $existing) {
        Write-Host "[backup-task] no task named '$TaskName' — nothing to remove."
        exit 0
    }
    if ($DryRun -or $WhatIfPreference) {
        Write-Host "[backup-task] DRY RUN: would unregister task '$TaskName'."
        exit 0
    }
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "[backup-task] unregistered task '$TaskName'."
    exit 0
}

# --- Refuse without the sqlite3 CLI (same rule as backup_db.ps1) ------------
if (-not (Get-Command sqlite3 -ErrorAction SilentlyContinue)) {
    Write-Error "[backup-task] ERROR: 'sqlite3' CLI not found on PATH. Install it (https://sqlite.org/download.html or 'winget install SQLite.SQLite') and re-run — a nightly task without it would fail every night."
    exit 1
}

# --- Refuse if the backup script itself is missing --------------------------
if (-not (Test-Path -LiteralPath $BackupScript -PathType Leaf)) {
    Write-Error "[backup-task] ERROR: backup script not found: $BackupScript"
    exit 1
}

# --- Validate the time ------------------------------------------------------
try {
    $TriggerTime = [datetime]::ParseExact($Time, "HH:mm", $null)
} catch {
    Write-Error "[backup-task] ERROR: -Time must be HH:mm (24-hour), got '$Time'."
    exit 1
}

$ScriptArgs = "-File `"$BackupScript`""
if ($OffHostPath) { $ScriptArgs += " -OffHostPath `"$OffHostPath`"" }
if ($KeepDays -ne 14) { $ScriptArgs += " -KeepDays $KeepDays" }
$ActionArgs = "-NoProfile -ExecutionPolicy Bypass $ScriptArgs"
$Action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $ActionArgs -WorkingDirectory $RepoRoot
$Trigger = New-ScheduledTaskTrigger -Daily -At $TriggerTime
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
$Principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited

if ($DryRun -or $WhatIfPreference) {
    Write-Host "[backup-task] DRY RUN — nothing registered:"
    Write-Host "[backup-task]   task:     $TaskName"
    Write-Host "[backup-task]   trigger:  daily at $($TriggerTime.ToString('HH:mm')) local"
    Write-Host "[backup-task]   action:   powershell.exe $ActionArgs"
    Write-Host "[backup-task]   runs as:  $env:USERNAME (while signed in; missed runs start at next sign-in)"
    Write-Host "[backup-task]   script:   $BackupScript"
    exit 0
}

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing -and -not $Force) {
    Write-Error "[backup-task] ERROR: task '$TaskName' already exists (next run: $($existing.NextRunTime)). Re-run with -Force to replace it, or -Unregister to remove it first."
    exit 1
}

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Principal $Principal -Force:$Force -Description "ThreadAngle nightly SQLite backup (scripts\backup_db.ps1). Registered by scripts\register_backup_task.ps1 (Phase 4, Gate 2)." | Out-Null
$registered = Get-ScheduledTask -TaskName $TaskName
Write-Host "[backup-task] OK: task '$TaskName' registered — daily at $($TriggerTime.ToString('HH:mm')) local, runs as $env:USERNAME (while signed in)."
Write-Host "[backup-task] next run: $($registered.NextRunTime) | state: $($registered.State)"
Write-Host "[backup-task] verify: Get-ScheduledTask -TaskName '$TaskName' ; check <repo>\backups\ for threadangle-<timestamp>.db.zip after the first run."
