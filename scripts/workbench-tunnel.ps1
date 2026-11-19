# Keep the cloud workbench reachable through a loopback-only SSH tunnel.
# No credentials are copied; this uses the existing SSH config and known hosts.
# Actions: Install (login startup + start), Start, Stop, Status, Uninstall, Run.
# Stop pauses the connection and its task. Start resumes; Uninstall removes it.
# ASCII-only for Windows PowerShell 5.1 compatibility.
param(
    [ValidateSet('Install', 'Start', 'Stop', 'Status', 'Uninstall', 'Run')]
    [string]$Action = 'Start',
    [switch]$OpenBrowser
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path $PSScriptRoot -Parent
$scriptPath = $PSCommandPath
$stateDir = Join-Path $projectRoot 'artifacts/private/ad-rollout/tunnel-state'
$stateFile = Join-Path $stateDir 'status.json'
$stopFile = Join-Path $stateDir 'stop.requested'
$lockFile = Join-Path $stateDir 'supervisor.lock'
$logFile = Join-Path $stateDir 'supervisor.log'
$sshLog = Join-Path $stateDir 'ssh.log'
$sshConfig = Join-Path $env:USERPROFILE '.ssh/omnisignal_hk.conf'
$sshExecutable = if (Test-Path -LiteralPath 'D:/Git/usr/bin/ssh.exe') { 'D:/Git/usr/bin/ssh.exe' } else { (Get-Command ssh -ErrorAction Stop).Source }
$powerShell = Join-Path $env:SystemRoot 'System32/WindowsPowerShell/v1.0/powershell.exe'
$taskName = 'OmniSignal-Workbench-Tunnel'
$taskPath = '\'
$baseUrl = 'http://127.0.0.1:18503'
New-Item -ItemType Directory -Force -Path $stateDir | Out-Null

function Write-Log([string]$Message) {
    if ((Test-Path -LiteralPath $logFile) -and (Get-Item -LiteralPath $logFile).Length -gt 1MB) {
        Move-Item -LiteralPath $logFile -Destination ($logFile + '.previous') -Force
    }
    Add-Content -LiteralPath $logFile -Value ((Get-Date -Format 'o') + ' ' + $Message) -Encoding utf8
}

function Test-Ready {
    try {
        return (Invoke-RestMethod -Uri ($baseUrl + '/health/ready') -TimeoutSec 4).status -eq 'ready'
    } catch { return $false }
}

function Get-Listener {
    return @(Get-NetTCPConnection -LocalPort 18503 -State Listen -ErrorAction SilentlyContinue)
}

function Get-Status {
    $saved = $null
    if (Test-Path -LiteralPath $stateFile) {
        try { $saved = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json } catch { }
    }
    $locked = $false
    try {
        $probe = [IO.File]::Open($lockFile, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
        $probe.Dispose()
    } catch [IO.IOException] { $locked = $true }
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
    return [pscustomobject]@{
        url = $baseUrl + '/workbench/'
        ready = (Test-Ready)
        supervisor_running = $locked
        login_startup = [bool]($task -and $task.Settings.Enabled)
        task_state = if ($task) { [string]$task.State } else { 'NotInstalled' }
        listeners = @(Get-Listener | Select-Object LocalAddress, LocalPort, OwningProcess)
        supervisor = $saved
    }
}

function Assert-OwnTask($Task) {
    if ($Task -and (@($Task.Actions).Count -ne 1 -or $Task.Actions[0].Execute -ne $powerShell -or
        $Task.Actions[0].Arguments -notlike ('*"' + $scriptPath + '" -Action Run'))) {
        throw 'A different task already uses this name; it was not changed.'
    }
    if ($Task) {
        $owner = $Task.Principal.UserId
        $ownerSid = if ($owner -match '^S-1-') { $owner } else {
            ([Security.Principal.NTAccount]$owner).Translate([Security.Principal.SecurityIdentifier]).Value
        }
        if ($ownerSid -ne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value) {
            throw 'This task belongs to another user; it was not changed.'
        }
    }
}

function Get-OwnedChild {
    if (-not (Test-Path -LiteralPath $stateFile)) { return $null }
    try {
        $prior = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json
        if (-not $prior.ssh_pid -or -not $prior.ssh_started_at) { return $null }
        $candidate = Get-Process -Id $prior.ssh_pid -ErrorAction Stop
        $details = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $prior.ssh_pid)
        $owner = Invoke-CimMethod -InputObject $details -MethodName GetOwnerSid
        if ($candidate.StartTime.ToUniversalTime().Ticks -eq ([DateTime]$prior.ssh_started_at).ToUniversalTime().Ticks -and
            [IO.Path]::GetFullPath($candidate.Path) -eq [IO.Path]::GetFullPath($sshExecutable) -and
            $owner.Sid -eq [Security.Principal.WindowsIdentity]::GetCurrent().User.Value -and
            $details.CommandLine.Contains('-F "' + $sshConfig + '"') -and
            $details.CommandLine.Contains('-L 127.0.0.1:18503:127.0.0.1:8503') -and
            $details.CommandLine.TrimEnd().EndsWith(' omnisignal-cloud')) { return $candidate }
        $candidate.Dispose()
    } catch { }
    return $null
}

function Request-Stop {
    Set-Content -LiteralPath $stopFile -Value 'stop' -Encoding ascii
    for ($i = 0; $i -lt 20; $i++) {
        try {
            $probe = [IO.File]::Open($lockFile, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
            try {
                # A crashed supervisor can leave its child running. Stop only
                # the same precisely validated child that Run may recover.
                $orphan = Get-OwnedChild
                if ($orphan) {
                    if (-not $orphan.HasExited) { $orphan.Kill(); $orphan.WaitForExit(5000) | Out-Null }
                    $orphan.Dispose()
                }
                [pscustomobject]@{ supervisor_pid = $null; ssh_pid = $null; state = 'stopped'; ready = $false; updated_at = (Get-Date -Format 'o') } |
                    ConvertTo-Json | Set-Content -LiteralPath $stateFile -Encoding utf8
                Remove-Item -LiteralPath $stopFile -ErrorAction SilentlyContinue
            } finally { $probe.Dispose() }
            return
        } catch [IO.IOException] { Start-Sleep -Seconds 1 }
    }
    throw 'Supervisor did not finish stopping. No unrelated process was terminated.'
}

function Start-Background {
    if (-not (Test-Path -LiteralPath $sshConfig)) { throw 'Existing SSH configuration is missing.' }
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
    Assert-OwnTask $task
    if ($task -and -not $task.Settings.Enabled) { Enable-ScheduledTask -TaskName $taskName -TaskPath $taskPath | Out-Null }
    Remove-Item -LiteralPath $stopFile -ErrorAction SilentlyContinue
    $status = Get-Status
    if (-not $status.supervisor_running) {
        if ($task) {
            Start-ScheduledTask -TaskName $taskName -TaskPath $taskPath
        } else {
            $arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $scriptPath + '" -Action Run'
            Start-Process -FilePath $powerShell -ArgumentList $arguments -WindowStyle Hidden -WorkingDirectory $projectRoot | Out-Null
        }
    }
    for ($i = 0; $i -lt 30; $i++) {
        if (Test-Ready) {
            $observed = Get-Status
            if ($observed.supervisor_running -and $observed.supervisor -and $observed.supervisor.ready) {
                if ($OpenBrowser) { Start-Process ($baseUrl + '/workbench/') }
                $observed | ConvertTo-Json -Depth 5
                return
            }
        }
        Start-Sleep -Seconds 1
    }
    throw 'Tunnel supervisor started but the workbench is not ready yet. It will keep retrying; use -Action Status.'
}

if ($Action -eq 'Status') { Get-Status | ConvertTo-Json -Depth 5; exit 0 }
if ($Action -eq 'Stop') {
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
    Assert-OwnTask $task
    if ($task) { Disable-ScheduledTask -TaskName $taskName -TaskPath $taskPath | Out-Null }
    Request-Stop
    Get-Status | ConvertTo-Json -Depth 5
    exit 0
}
if ($Action -eq 'Uninstall') {
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
    Assert-OwnTask $task
    if ($task) { Disable-ScheduledTask -TaskName $taskName -TaskPath $taskPath | Out-Null }
    Request-Stop
    if ($task) { Unregister-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Confirm:$false }
    Get-Status | ConvertTo-Json -Depth 5
    exit 0
}
if ($Action -eq 'Install') {
    $existing = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath -ErrorAction SilentlyContinue
    Assert-OwnTask $existing
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "' + $scriptPath + '" -Action Run'
    $taskAction = New-ScheduledTaskAction -Execute $powerShell -Argument $arguments -WorkingDirectory $projectRoot
    $trigger = New-ScheduledTaskTrigger -AtLogOn -User $identity
    $watchdog = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
    $principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
        -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)
    Register-ScheduledTask -TaskName $taskName -TaskPath $taskPath -Action $taskAction -Trigger @($trigger, $watchdog) -Principal $principal -Settings $settings `
        -Description 'Keep the private OmniSignal SSH tunnel available for this signed-in user. No public service port.' -Force | Out-Null
    # Hand a manually started supervisor over to Task Scheduler once installed.
    # A task already running stays in place; the exclusive lock prevents duplicates.
    $installed = Get-ScheduledTask -TaskName $taskName -TaskPath $taskPath
    if ($installed.State -ne 'Running' -and (Get-Status).supervisor_running) { Request-Stop }
    Remove-Item -LiteralPath $stopFile -ErrorAction SilentlyContinue
    Start-Background
    exit 0
}
if ($Action -eq 'Start') { Start-Background; exit 0 }

# A file lock makes scheduled/manual starts one supervisor, even across sessions.
try {
    $lock = [IO.File]::Open($lockFile, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
} catch [IO.IOException] { exit 0 }
$child = $null
$lastState = ''
$attempt = 0
$nextAttempt = Get-Date
$nextHealth = Get-Date
$health = $false
try {
    if (-not (Test-Path -LiteralPath $sshConfig)) { throw 'Existing SSH configuration is missing.' }
    Write-Log ('supervisor-start pid=' + $PID)
    $child = Get-OwnedChild
    if ($child) { Write-Log ('ssh-recovered pid=' + $child.Id) }
    while (-not (Test-Path -LiteralPath $stopFile)) {
        $listeners = @(Get-Listener)
        if ($child -and $child.HasExited) {
            Write-Log ('ssh-exit code=' + $child.ExitCode)
            $child.Dispose()
            $child = $null
            $health = $false
            $nextAttempt = (Get-Date).AddSeconds([Math]::Min(3 * [Math]::Max($attempt, 1), 30))
        }
        if (-not $child -and $listeners.Count -eq 0 -and (Get-Date) -ge $nextAttempt) {
            $attempt++
            if ((Test-Path -LiteralPath $sshLog) -and (Get-Item -LiteralPath $sshLog).Length -gt 1MB) {
                Move-Item -LiteralPath $sshLog -Destination ($sshLog + '.previous') -Force
            }
            $arguments = '-C -F "' + $sshConfig + '" -N -T -L 127.0.0.1:18503:127.0.0.1:8503 -E "' + $sshLog + '"' +
                ' -o IPQoS=none -o BatchMode=yes -o StrictHostKeyChecking=yes -o ForwardAgent=no' +
                ' -o ExitOnForwardFailure=yes -o ConnectTimeout=10 -o ConnectionAttempts=1' +
                ' -o ServerAliveInterval=15 -o ServerAliveCountMax=3 omnisignal-cloud'
            $child = Start-Process -FilePath $sshExecutable -ArgumentList $arguments -WindowStyle Hidden -PassThru -WorkingDirectory $projectRoot
            Write-Log ('ssh-start pid=' + $child.Id + ' attempt=' + $attempt)
            $nextHealth = Get-Date
        }
        if ((Get-Date) -ge $nextHealth) {
            $health = Test-Ready
            $nextHealth = (Get-Date).AddSeconds(10)
            if ($health) { $attempt = 0 }
        }
        $mode = if ($child -and -not $child.HasExited) { if ($health) { 'ready' } else { 'connecting_or_server_unavailable' } } `
            elseif ($listeners.Count -gt 0) { 'existing_listener_no_duplicate_started' } else { 'retrying' }
        if ($mode -ne $lastState) { Write-Log ('state=' + $mode); $lastState = $mode }
        [pscustomobject]@{
            supervisor_pid = $PID
            ssh_pid = if ($child -and -not $child.HasExited) { $child.Id } else { $null }
            ssh_started_at = if ($child -and -not $child.HasExited) { $child.StartTime.ToUniversalTime().ToString('o') } else { $null }
            state = $mode
            ready = $health
            updated_at = (Get-Date -Format 'o')
        } | ConvertTo-Json | Set-Content -LiteralPath ($stateFile + '.tmp') -Encoding utf8
        Move-Item -LiteralPath ($stateFile + '.tmp') -Destination $stateFile -Force
        Start-Sleep -Seconds 2
    }
} finally {
    if ($child) {
        if (-not $child.HasExited) { $child.Kill(); $child.WaitForExit(5000) | Out-Null }
        $child.Dispose()
    }
    [pscustomobject]@{ supervisor_pid = $null; ssh_pid = $null; state = 'stopped'; ready = $false; updated_at = (Get-Date -Format 'o') } |
        ConvertTo-Json | Set-Content -LiteralPath $stateFile -Encoding utf8
    Write-Log 'supervisor-stop'
    $lock.Dispose()
}
