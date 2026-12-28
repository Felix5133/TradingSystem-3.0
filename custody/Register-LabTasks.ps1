#Requires -Version 7.2
[CmdletBinding(SupportsShouldProcess)]
param()
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\QuantVerifier'
$exe = 'C:\Program Files\PowerShell\7\pwsh.exe'
$worker = "$root\bin\Invoke-Archive.ps1"
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
if ($me.Name -ne "$env:COMPUTERNAME\QuantVerifier" -or $me.Groups.Value -contains 'S-1-5-32-544' -or
    [Security.Principal.WindowsPrincipal]::new($me).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Only the ordinary QuantVerifier account may register its own tasks.'
}
if ((Get-FileHash -LiteralPath $worker).Hash -ne 'AA9C5C742822272CB86EC25FD0F888E3C6457B657C2E5E7564DA890D0BB3FB95' -or
    (Get-FileHash -LiteralPath $exe).Hash -ne 'D654A4B483453F5DDE56C8529100387E3996023DCE1C4B414156FDC0CC44B734') {
    throw 'Worker or PowerShell hash mismatch.'
}
foreach ($folder in 'approval','inbox') {
    if (Get-ChildItem -LiteralPath "$root\$folder" -Force | Where-Object Name -ne 'isolation.probe') {
        throw 'Not an empty lab.'
    }
}
if (-not (Test-Path -LiteralPath "$root\state\archive.sqlite3" -PathType Leaf)) {throw 'Not initialized'}
$check = & $exe -NoProfile -NonInteractive -File $worker -Action Tick
if ($LASTEXITCODE -ne 2 -or "$check".Trim() -ne 'WAITING_PLAN') {throw "Expected WAITING_PLAN: $check"}
$principal = New-ScheduledTaskPrincipal -UserId $me.Name -LogonType S4U -RunLevel Limited
$existing = @(Get-ScheduledTask -ErrorAction Stop | Where-Object TaskPath -eq '\' | Select-Object -ExpandProperty TaskName)
foreach ($job in @(
    @{ Name='QuantVerifier-A01-Archive'; Action='Tick'; At='20:30' },
    @{ Name='QuantVerifier-A01-Health'; Action='Status'; At='09:00' }
)) {
    $arguments = '-NoLogo -NoProfile -NonInteractive -File "C:\ProgramData\QuantVerifier\bin\Invoke-Archive.ps1" -Action ' + $job.Action
    if ($job.Name -notin $existing) {
        if (-not $PSCmdlet.ShouldProcess($job.Name,'Register disabled limited S4U task as self')) {continue}
        $action = New-ScheduledTaskAction -Execute $exe -WorkingDirectory "$root\bin" -Argument $arguments
        $trigger = New-ScheduledTaskTrigger -Daily -At $job.At
        $settings = New-ScheduledTaskSettingsSet -Disable -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 4)
        Register-ScheduledTask -TaskPath '\' -TaskName $job.Name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -ErrorAction Stop | Out-Null
    }
    $t = Get-ScheduledTask -TaskName $job.Name -TaskPath '\' -ErrorAction Stop
    if ($t.State -ne 'Disabled' -or $t.Principal.LogonType -ne 'S4U' -or $t.Principal.RunLevel -ne 'Limited' -or
        $t.Principal.UserId -notin @($me.Name,'QuantVerifier',$me.User.Value) -or
        $t.Actions.Count -ne 1 -or $t.Actions.Execute -ne $exe -or $t.Actions.WorkingDirectory -ne "$root\bin" -or
        $t.Actions.Arguments -ne $arguments -or $t.Triggers.Count -ne 1 -or $t.Triggers[0].DaysInterval -ne 1 -or
        ([datetime]$t.Triggers[0].StartBoundary).ToString('HH:mm') -ne $job.At) {throw 'Task differs. Stop.'}
    $t | Format-Table TaskName,State
}