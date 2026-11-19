# OmniSignal Ad Workbench - unattended daemon
#
# Starts the workbench service (with the collection worker), restarts it if the
# process exits, and writes logs under data/ad-workbench/logs/.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\workbench-daemon.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\workbench-daemon.ps1 -Once
#
# Pure process supervision: no registry writes, no Windows service install.
# ASCII-only on purpose. Windows PowerShell 5 reads a BOM-less UTF-8 file as
# GBK and fails to parse non-ASCII source.

param(
    [int]$Port = 8503,
    [switch]$Once,
    [int]$RestartDelaySeconds = 15
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
Set-Location -LiteralPath $projectRoot

$dataDir = if ($env:OMNISIGNAL_WORKBENCH_DIR) { $env:OMNISIGNAL_WORKBENCH_DIR } else { Join-Path $projectRoot 'data/ad-workbench' }
New-Item -ItemType Directory -Force -Path $dataDir | Out-Null
$logDir = Join-Path $dataDir 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$pidFile = Join-Path $dataDir 'daemon.pid'
$logFile = Join-Path $logDir ("workbench-{0:yyyyMMdd}.log" -f (Get-Date))

function Write-Log([string]$message) {
    $line = "{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $message
    Add-Content -LiteralPath $logFile -Value $line -Encoding utf8
    Write-Host $line
}

if (-not (Test-Path -LiteralPath (Join-Path $projectRoot 'frontend/dist/index.html'))) {
    Write-Log 'ERROR frontend/dist/index.html missing: run npm ci and npm run build in frontend first.'
    exit 1
}

# Server configuration lives only in this process, never in user environment.
$env:PYTHONPATH = Join-Path $projectRoot 'src'
$env:OMNISIGNAL_WORKBENCH_DIR = $dataDir
$env:OMNISIGNAL_WORKBENCH_WORKER = 'true'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'

$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) {
    Write-Log 'ERROR python not found on PATH.'
    exit 1
}

Set-Content -LiteralPath $pidFile -Value $PID -Encoding ascii
Write-Log "daemon start pid=$PID python=$python port=$Port data=$dataDir"

$attempt = 0
try {
    while ($true) {
        $attempt++
        $outLog = Join-Path $logDir 'service-out.log'
        $errLog = Join-Path $logDir 'service-err.log'
        Write-Log "starting service (attempt $attempt)"

        $started = Get-Date
        # Start-Process returns immediately; the servlet keeps running on its own.
        $proc = Start-Process -FilePath $python `
            -ArgumentList '-m','uvicorn','omnisignal.workbench.app:create_app','--factory',
                          '--host','127.0.0.1','--port',$Port,'--workers','1',
                          '--timeout-graceful-shutdown','180' `
            -RedirectStandardOutput $outLog -RedirectStandardError $errLog `
            -WorkingDirectory $projectRoot -NoNewWindow -PassThru

        Write-Log "service pid=$($proc.Id); supervising"
        try { $proc.WaitForExit() } catch { }
        $ran = ((Get-Date) - $started).TotalSeconds
        Write-Log ("service exited code={0} after {1:N0}s" -f $proc.ExitCode, $ran)
        if (Test-Path -LiteralPath $errLog) {
            Get-Content -LiteralPath $errLog -Tail 15 | ForEach-Object {
                Add-Content -LiteralPath $logFile -Value ("  stderr: " + $_) -Encoding utf8
            }
        }

        if ($Once) { break }
        $delay = if ($ran -lt 30) { [Math]::Min($RestartDelaySeconds * $attempt, 300) } else { $RestartDelaySeconds }
        Write-Log "restarting in ${delay}s"
        Start-Sleep -Seconds $delay
    }
}
finally {
    Remove-Item -LiteralPath $pidFile -ErrorAction SilentlyContinue
    Write-Log 'daemon exit'
}
