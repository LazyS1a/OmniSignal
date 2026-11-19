param(
    [int]$Limit = 12,
    [switch]$Ingest
)
# Local Huaban collection runner. The site's datacenter-IP anti-bot policy
# rejects the server, so collection runs on this machine and posts results to
# Omni through the existing SSH tunnel. No proxy, IP rotation, or fingerprint
# spoofing is involved.
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$python = Join-Path (Split-Path $PSScriptRoot -Parent) '.venv/Scripts/python.exe'
$credFile = Join-Path $env:USERPROFILE '.omnisignal\huaban-collector.env'
$base = 'http://127.0.0.1:18503'

if (-not (Test-Path $python)) { throw 'collector python runtime missing' }
if (-not (Test-Path $credFile)) { throw 'collector credentials missing' }

$cred = Get-Content $credFile -Encoding UTF8
$env:OMNI_USER = ($cred | Where-Object { $_ -match '^OMNI_USER=' }) -replace '^OMNI_USER=', ''
$env:OMNI_PASSWORD = ($cred | Where-Object { $_ -match '^OMNI_PASSWORD=' }) -replace '^OMNI_PASSWORD=', ''
$env:PYTHONIOENCODING = 'utf-8'

# The tunnel must be up; otherwise the run would collect and fail to deliver.
$healthy = $false
for ($i = 0; $i -lt 3; $i++) {
    try {
        $response = Invoke-WebRequest -Uri "$base/health/ready" -TimeoutSec 8 -UseBasicParsing
        if ($response.StatusCode -eq 200) { $healthy = $true; break }
    } catch { Start-Sleep -Seconds 3 }
}
if (-not $healthy) {
    Write-Output '{"status":"skipped","reason":"tunnel_unavailable"}'
    exit 3
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$output = Join-Path $root ("artifacts\private\huaban-runs\" + $stamp)
$arguments = @('scripts\huaban_local_collect.py', '--limit', $Limit, '--output', $output)
if ($Ingest) { $arguments += @('--ingest', '--base', $base) }
& $python -B @arguments
exit $LASTEXITCODE
