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
$scheduler = New-Object -ComObject Schedule.Service
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
$validateOnly = 1
$createOnly = 2
$logonS4U = 2
$existing = @(Get-ScheduledTask -ErrorAction Stop | Where-Object TaskPath -eq '\' | Select-Object -ExpandProperty TaskName)
foreach ($job in @(
    @{ Name='QuantVerifier-A01-Archive'; Action='Tick'; At='20:30' },
    @{ Name='QuantVerifier-A01-Health'; Action='Status'; At='09:00' }
)) {
    $arguments = '-NoLogo -NoProfile -NonInteractive -File "C:\ProgramData\QuantVerifier\bin\Invoke-Archive.ps1" -Action ' + $job.Action
    if ($job.Name -notin $existing) {
        $def = $scheduler.NewTask(0)
        $def.Principal.UserId = $me.User.Value
        $def.Principal.LogonType = $logonS4U
        $def.Principal.RunLevel = 0
        $def.Settings.Enabled = $false
        $def.Settings.StartWhenAvailable = $true
        $def.Settings.ExecutionTimeLimit = 'PT4H'
        $def.Settings.MultipleInstances = 2
        $trigger = $def.Triggers.Create(2)
        $trigger.StartBoundary = (Get-Date -Format yyyy-MM-dd) + 'T' + $job.At + ':00'
        $trigger.DaysInterval = 1
        $action = $def.Actions.Create(0)
        $action.Path = $exe
        $action.WorkingDirectory = "$root\bin"
        $action.Arguments = $arguments
        $folder.RegisterTaskDefinition($job.Name,$def,$validateOnly,$null,$null,$logonS4U,$null) | Out-Null
        if (-not $PSCmdlet.ShouldProcess($job.Name,'Register disabled limited S4U task as self')) {continue}
        try {
            $folder.RegisterTaskDefinition($job.Name,$def,$createOnly,$null,$null,$logonS4U,$null) | Out-Null
        } catch {
            $underlying = $_.Exception.GetBaseException()
            throw ('Native registration failed: 0x{0:X8} {1}' -f $underlying.HResult,$underlying.Message)
        }
    }
    $t = Get-ScheduledTask -TaskName $job.Name -TaskPath '\' -ErrorAction Stop
    if ($t.State -ne 'Disabled' -or $t.Principal.LogonType -ne 'S4U' -or $t.Principal.RunLevel -ne 'Limited' -or
        $t.Principal.UserId -notin @($me.Name,'QuantVerifier',$me.User.Value) -or
        $t.Actions.Count -ne 1 -or $t.Actions.Execute -ne $exe -or $t.Actions.WorkingDirectory -ne "$root\bin" -or
        $t.Actions.Arguments -ne $arguments -or $t.Triggers.Count -ne 1 -or $t.Triggers[0].DaysInterval -ne 1 -or
        ([datetime]$t.Triggers[0].StartBoundary).ToString('HH:mm') -ne $job.At) {throw 'Task differs. Stop.'}
    $t | Format-Table TaskName,State
}
