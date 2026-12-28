#Requires -Version 7.2
# Use only in-memory TaskDefinition objects. The fake folder never registers a task.
$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot '..\custody\Resume-Lab.ps1'
$errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($source,[ref]$null,[ref]$errors)
if ($errors) {throw $errors[0]}
foreach ($fn in $ast.FindAll({param($a) $a -is [System.Management.Automation.Language.FunctionDefinitionAst]},$true)) {
    . ([scriptblock]::Create($fn.Extent.Text))
}
Initialize-RightApi
function Assert-Check($ok,[string]$reason) { if (-not $ok) {throw $reason} }
$name = 'QuantVerifier'
$pwsh = 'C:\Program Files\PowerShell\7\pwsh.exe'
$root = 'C:\ProgramData\QuantVerifier'
$jobs = [ordered]@{'QuantVerifier-A01-Archive'=@('Tick','20:30');'QuantVerifier-A01-Health'=@('Status','09:00')}
$serviceOnly = New-Object -ComObject Schedule.Service
$serviceOnly.Connect()
function Test-Registration([string]$deniedJob, [int]$failure, [int]$prompts, [string]$expected) {
    $existing = @()
    $fixture = @{tasks=@{}; inputs=0; code=$failure; deniedJob=$deniedJob}
    $mock = [pscustomobject]@{}
    $mock | Add-Member ScriptMethod Connect {}
    $mock | Add-Member ScriptMethod GetFolder {param($path) if ($path -ne '\') {throw 'wrong folder'}; return $this}
    $mock | Add-Member ScriptMethod NewTask {param($flags) return $serviceOnly.NewTask(0)}
    $mock | Add-Member ScriptMethod RegisterTaskDefinition {
        param($job,$def,$flag,$account,$unused,$logon,$acl)
        Assert-Check (-not $def.Settings.Enabled -and $def.Principal.RunLevel -eq 0) 'disabled limited'
        Assert-Check ($def.Principal.LogonType -eq $logon) 'logon mismatch'
        if ($flag -eq 1) {return}
        Assert-Check ($account -eq "$env:COMPUTERNAME\QuantVerifier") 'wrong user'
        if ($job -eq $fixture.deniedJob -and $logon -eq 2) {
            throw [System.Runtime.InteropServices.COMException]::new('simulation',$fixture.code)
        }
        Assert-Check (($flag -eq 4) -eq $fixture.tasks.ContainsKey($job)) 'overwrite'
        $fixture.tasks[$job] = $def
    }
    function New-Object {param($ComObject) if ($ComObject -ne 'Schedule.Service') {throw 'unexpected COM'}; $mock}
    function Get-OperationalState {return $false}
    function Read-Host {param($Prompt,[switch]$AsSecureString)
        Assert-Check $AsSecureString.IsPresent 'insecure input'
        $fixture.inputs++
        $s = [securestring]::new()
        $s.AppendChar([char]88)
        return $s
    }
    function Get-ScheduledTask {
        param($TaskName,$TaskPath,$ErrorAction)
        $d=$fixture.tasks[$TaskName]
        if (-not $d) {throw 'task missing'}
        $kind=if ($d.Principal.LogonType -eq 1) {'Password'} else {'S4U'}
        [pscustomobject]@{State='Disabled';Principal=[pscustomobject]@{
          LogonType=$kind;RunLevel='Limited';UserId=$d.Principal.UserId}
          Actions=@([pscustomobject]@{Execute=$d.Actions.Item(1).Path;WorkingDirectory=$d.Actions.Item(1).WorkingDirectory;Arguments=$d.Actions.Item(1).Arguments})
          Triggers=@($d.Triggers.Item(1))}
    }
    try {
        Register-LabPair
        Assert-Check ($expected -ne 'STOP') 'non-access error did not stop'
        Assert-Check ($fixture.tasks.Count -eq 2) 'incomplete pair'
        foreach ($j in $jobs.Keys) {Confirm-LabTask $j $expected}
    } catch {
        if ($expected -ne 'STOP' -or (Get-RegistrationFailure $_.Exception) -ne '0x80070057') {throw}
    }
    Assert-Check ($fixture.inputs -eq $prompts) 'wrong prompt count'
}
Test-Registration '' 0 0 S4U
Test-Registration 'QuantVerifier-A01-Archive' 0x80070005 1 Password
Test-Registration 'QuantVerifier-A01-Health' 0x80070005 1 Password
Test-Registration 'QuantVerifier-A01-Archive' 0x80070057 0 STOP
'PASS: S4U, first/second access denial, non-access error. No task or policy changes.'