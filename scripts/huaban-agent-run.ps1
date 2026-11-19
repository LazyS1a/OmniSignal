param()
# Dumb executor launcher. No cadence, no enabled flag, no business logic here:
# huaban_local_agent.py polls the Omni control plane and obeys its decision.
$ErrorActionPreference = 'Stop'
$python = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv/Scripts/python.exe'
$agent = Join-Path $PSScriptRoot 'huaban_local_agent.py'
$base = 'http://127.0.0.1:18503'

if (-not (Test-Path $python) -or -not (Test-Path $agent)) { exit 2 }
# Wait briefly for the SSH tunnel to be available on boot.
$ready = $false
for ($i = 0; $i -lt 20; $i++) {
    try {
        $r = Invoke-WebRequest -Uri "$base/health/ready" -TimeoutSec 8 -UseBasicParsing
        if ($r.StatusCode -eq 200) { $ready = $true; break }
    } catch { Start-Sleep -Seconds 15 }
}
if (-not $ready) { exit 3 }
$env:PYTHONIOENCODING = 'utf-8'
& $python -B $agent --base $base --poll-interval 60
exit $LASTEXITCODE
