#Requires -Version 7.2
[CmdletBinding()]
param([switch]$TestSchedule)

$ErrorActionPreference = 'Stop'
function Get-NextLabTime([datetime]$From,[int]$Minutes) {
    $due = $From.Date.AddMinutes($Minutes)
    if ($due -le $From) { $due = $due.AddDays(1) }
    return $due
}
if ($TestSchedule) {
    $sample = [datetime]'2026-12-28T09:00:00'
    if ((Get-NextLabTime $sample 540) -ne $sample.AddDays(1) -or
        (Get-NextLabTime $sample 1230) -ne $sample.AddHours(11.5) -or
        (Get-NextLabTime $sample.AddSeconds(-1) 540) -ne $sample) {throw 'schedule'}
    'SCHEDULE_TEST_OK'
    return
}
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
if ($me.Name -ne "$env:COMPUTERNAME\QuantVerifier" -or $me.Groups.Value -contains 'S-1-5-32-544' -or
    [Security.Principal.WindowsPrincipal]::new($me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Ordinary QuantVerifier account required.'
}
if ($PSScriptRoot -ne 'C:\Program Files\TradingSystem-Custody\custody') {throw 'Protected copy required'}
$root = 'C:\ProgramData\QuantVerifier'
$exe = 'C:\Program Files\PowerShell\7\pwsh.exe'
$worker = "$root\bin\Invoke-Archive.ps1"
function Invoke-LabCheck([string]$Action) {
    foreach ($folder in 'approval','inbox') {
        $items = @(Get-ChildItem -LiteralPath "$root\$folder" -Force)
        if ($items.Count -ne 1 -or $items[0].Name -ne 'isolation.probe') {throw 'Nonempty lab. Halt.'}
    }
    foreach ($folder in 'bin','state','approval','inbox','health') {
        if (-not (Test-Path -LiteralPath "$root\$folder\isolation.probe" -PathType Leaf)) {throw 'Missing probe'}
    }
    if ((Get-FileHash -LiteralPath $worker).Hash -ne 'AA9C5C742822272CB86EC25FD0F888E3C6457B657C2E5E7564DA890D0BB3FB95' -or
        (Get-FileHash -LiteralPath $exe).Hash -ne 'D654A4B483453F5DDE56C8529100387E3996023DCE1C4B414156FDC0CC44B734') {throw 'Runtime mismatch'}
    $started = [datetimeoffset]::UtcNow
    $output = & $exe -NoProfile -NonInteractive -File $worker -Action $Action
    if ($LASTEXITCODE -ne 2 -or "$output".Trim() -ne 'WAITING_PLAN') {throw "Unexpected $Action result: $output"}
    $beat = Get-Content -LiteralPath "$root\health\health.json" -Raw | ConvertFrom-Json
    if ($beat.version -ne 'A01-RC1' -or $beat.state -ne 'WAITING_PLAN' -or $beat.validation -ne 'LOCKED' -or
        $beat.due -ne 0 -or $beat.sealed -ne 0 -or $beat.deployable -ne $false) {throw 'Unexpected lab status'}
    if ($Action -eq 'Tick' -and [datetimeoffset]$beat.utc -lt $started.AddSeconds(-1)) {throw 'Old heartbeat'}
    Write-Host "$(Get-Date -Format s) $Action WAITING_PLAN LOCKED sealed=0"
}
$guard = [IO.File]::Open("$root\state\empty-lab.lock",[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
try {
    Invoke-LabCheck Tick
    Invoke-LabCheck Status
    $nextTick = Get-NextLabTime (Get-Date) 1230
    $nextStatus = Get-NextLabTime (Get-Date) 540
    Write-Host "LAB_READY | Tick $($nextTick.ToString('s')) | Status $($nextStatus.ToString('s')) | Ctrl+C to stop"
    while ($true) {
        Start-Sleep -Seconds 15
        $now = Get-Date
        if ($now -ge $nextStatus) {
            Invoke-LabCheck Status
            $nextStatus = Get-NextLabTime $now 540
        }
        if ($now -ge $nextTick) {
            Invoke-LabCheck Tick
            $nextTick = Get-NextLabTime $now 1230
        }
    }
} finally { $guard.Dispose() }