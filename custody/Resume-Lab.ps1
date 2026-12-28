#Requires -Version 7.2
[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory)][ValidateSet('Prepare','Check','Start')][string]$Stage)
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\QuantVerifier'
$name = 'QuantVerifier'
$pwsh = 'C:\Program Files\PowerShell\7\pwsh.exe'
$python = 'C:\Program Files\Python314\python.exe'
$jobs = [ordered]@{'QuantVerifier-A01-Archive'=@('Tick','20:30'); 'QuantVerifier-A01-Health'=@('Status','09:00')}
$admin = [Security.Principal.SecurityIdentifier]'S-1-5-32-544'
$system = [Security.Principal.SecurityIdentifier]'S-1-5-18'
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$user = Get-LocalUser -Name $name
if ($user.Description -ne 'A01 offline archive only' -or -not $user.PasswordLastSet -or
    (Get-LocalGroupMember -SID $admin | Where-Object SID -eq $user.SID)) {
    throw 'Unexpected account. Stop.'
}
if (-not [Security.Principal.WindowsPrincipal]::new($identity).IsInRole($admin)) {
    if ($WhatIfPreference) { Write-Output 'PREVIEW ONLY: administrator checks still required'; return }
    throw 'Open PowerShell 7 as administrator.'
}
function Confirm-ArchiveScope {
    foreach ($dir in @($root,"$root\bin","$root\approval","$root\inbox","$root\state","$root\health")) {
        $acl = Get-Acl -LiteralPath $dir
        $expected = [Security.AccessControl.DirectorySecurity]::new()
        $expected.SetAccessRuleProtection($true,$false)
        foreach ($sid in @($admin,$system,$user.SID)) {
            $rights = if ($sid -ne $user.SID) { 'FullControl' } elseif ($dir -in @("$root\state","$root\health")) {
                'Modify'
            } else { 'ReadAndExecute' }
            $expected.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
                $sid,$rights,'ContainerInherit,ObjectInherit','None','Allow'))
        }
        if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner([Security.Principal.SecurityIdentifier]) -ne $admin -or
            (Get-Item -LiteralPath $dir -Force).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or
            $acl.GetSecurityDescriptorSddlForm('Access') -ne $expected.GetSecurityDescriptorSddlForm('Access')) {
            throw "Unexpected private directory or ACL: $dir"
        }
    }
    foreach ($folder in 'approval','inbox') {
        $files = @(Get-ChildItem -LiteralPath "$root\$folder" -Force)
        if ($files.Count -ne 1 -or $files[0].Name -ne 'isolation.probe') {throw 'Nonempty intake. Stop.'}
    }
    foreach ($file in Get-ChildItem -LiteralPath "$root\bin" -Force) {
        if ($file.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {throw 'Redirected file'}
    }
    $policy = Get-Content -Raw -LiteralPath "$root\bin\policy.json" | ConvertFrom-Json
    if ($policy.VerifierSID -ne $user.SID.Value -or $policy.Python -ne $python) {throw 'Policy mismatch'}
    $hashes = @{
        $pwsh = 'D654A4B483453F5DDE56C8529100387E3996023DCE1C4B414156FDC0CC44B734'
        $python = 'FC50E7DA042C5AFDF66DE615DDEB8AEEA12BBFE098EDD81B82340DBD9D8D0DA6'
        "$root\bin\archive.py" = 'A577507CBB58DC3AEB393A2FB7D163EDB04AF01D7A6521D2E5824808667399E3'
        "$root\bin\Invoke-Archive.ps1" = 'AA9C5C742822272CB86EC25FD0F888E3C6457B657C2E5E7564DA890D0BB3FB95'
    }
    foreach ($path in $hashes.Keys) {
        if ((Get-FileHash -LiteralPath $path).Hash -ne $hashes[$path]) {throw "Unexpected binary: $path"}
    }
    if ($policy.PythonSHA256 -ne $hashes[$python] -or $policy.WorkerSHA256 -ne $hashes["$root\bin\Invoke-Archive.ps1"] -or
        $policy.ArchiveSHA256 -ne $hashes["$root\bin\archive.py"]) {throw 'Runtime identity mismatch'}
}
function Get-LabArguments([string]$JobName) {
    '-NoLogo -NoProfile -NonInteractive -File "C:\ProgramData\QuantVerifier\bin\Invoke-Archive.ps1" -Action ' + $jobs[$JobName][0]
}
function Confirm-LabTask([string]$JobName, [string]$ExpectedMode='') {
    $t = Get-ScheduledTask -TaskName $JobName -TaskPath '\' -ErrorAction Stop
    if ($t.State -ne 'Disabled' -or $t.Principal.LogonType -notin @('S4U','Password') -or
        ($ExpectedMode -and $t.Principal.LogonType -ne $ExpectedMode) -or $t.Principal.RunLevel -ne 'Limited' -or
        $t.Principal.UserId -notin @("$env:COMPUTERNAME\$name",$name,$user.SID.Value) -or
        $t.Actions.Count -ne 1 -or $t.Actions.Execute -ne $pwsh -or $t.Actions.WorkingDirectory -ne "$root\bin" -or
        $t.Actions.Arguments -ne (Get-LabArguments $JobName) -or $t.Triggers.Count -ne 1 -or
        $t.Triggers[0].DaysInterval -ne 1 -or ([datetime]$t.Triggers[0].StartBoundary).ToString('HH:mm') -ne $jobs[$JobName][1]) {
        throw "Unexpected task configuration: $JobName"
    }
}

function Initialize-RightApi {
    if ('Custody.BatchRight' -as [type]) {return}
    Add-Type -TypeDefinition @"
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;

namespace Custody {
    public static class BatchRight {
        [StructLayout(LayoutKind.Sequential)]
        struct Attributes {
            public uint Length;
            public IntPtr Root, Name;
            public uint Flags;
            public IntPtr Security, Quality;
        }
        [StructLayout(LayoutKind.Sequential)]
        struct Text {
            public ushort Length, Capacity;
            public IntPtr Buffer;
        }
        [DllImport("advapi32.dll")] static extern uint LsaOpenPolicy(IntPtr system, ref Attributes attr, uint access, out IntPtr handle);
        [DllImport("advapi32.dll")] static extern uint LsaClose(IntPtr handle);
        [DllImport("advapi32.dll")] static extern uint LsaFreeMemory(IntPtr addr);
        [DllImport("advapi32.dll")] static extern uint LsaNtStatusToWinError(uint status);
        [DllImport("advapi32.dll")] static extern uint LsaAddAccountRights(IntPtr handle, byte[] sid, ref Text name, uint count);
        [DllImport("advapi32.dll")] static extern uint LsaEnumerateAccountRights(IntPtr handle, byte[] sid, out IntPtr rights, out uint count);

        static void Check(uint status) {
            if (status != 0) throw new Win32Exception((int)LsaNtStatusToWinError(status));
        }
        static IntPtr Open(uint access) {
            var attr = new Attributes { Length=(uint)Marshal.SizeOf<Attributes>() };
            IntPtr h;
            Check(LsaOpenPolicy(IntPtr.Zero, ref attr, access, out h));
            return h;
        }
        static byte[] Bytes(SecurityIdentifier sid) {
            var bytes = new byte[sid.BinaryLength];
            sid.GetBinaryForm(bytes, 0);
            return bytes;
        }
        public static string[] Read(SecurityIdentifier sid) {
            var h = Open(0x800); // POLICY_LOOKUP_NAMES
            IntPtr buf = IntPtr.Zero;
            try {
                uint count;
                uint status = LsaEnumerateAccountRights(h, Bytes(sid), out buf, out count);
                if (status == 0xC0000034) return new string[0];
                Check(status);
                var result = new string[count];
                for (int i=0; i<count; i++) {
                    var item = Marshal.PtrToStructure<Text>(IntPtr.Add(buf, i*Marshal.SizeOf<Text>()));
                    result[i] = Marshal.PtrToStringUni(item.Buffer, item.Length/2);
                }
                return result;
            } finally {
                if (buf != IntPtr.Zero) LsaFreeMemory(buf);
                LsaClose(h);
            }
        }
        public static void GrantVerifier(SecurityIdentifier expected) {
            var sid = (SecurityIdentifier)new NTAccount(Environment.MachineName,"QuantVerifier").Translate(typeof(SecurityIdentifier));
            if (!sid.Equals(expected)) throw new InvalidOperationException("Account SID changed");
            const string right = "SeBatchLogonRight";
            var h = Open(0x810); // LOOKUP_NAMES | CREATE_ACCOUNT for first right
            var name = new Text();
            try {
                name.Length = (ushort)(right.Length*2);
                name.Capacity = (ushort)(name.Length+2);
                name.Buffer = Marshal.StringToHGlobalUni(right);
                Check(LsaAddAccountRights(h, Bytes(sid), ref name, 1));
            } finally {
                Marshal.FreeHGlobal(name.Buffer);
                LsaClose(h);
            }
        }
    }
}
"@
}

function Confirm-NoBatchDeny {
    $principals = @($user.SID)
    foreach ($group in 'S-1-1-0','S-1-5-11','S-1-5-32-545','S-1-5-113','S-1-5-3','S-1-2-0') {
        $principals += [Security.Principal.SecurityIdentifier]::new($group)
    }
    foreach ($id in $principals) {
        if ([Custody.BatchRight]::Read($id) -contains 'SeDenyBatchLogonRight') {
            throw 'A batch logon denial was found. Existing restrictions are preserved.'
        }
    }
}

function Set-ApprovedBatchRight {
    Initialize-RightApi
    Confirm-NoBatchDeny
    $before = [Custody.BatchRight]::Read($user.SID)
    if ($before -notcontains 'SeBatchLogonRight') {
        [Custody.BatchRight]::GrantVerifier($user.SID)
        Write-Host 'BatchRight: added to QuantVerifier only'
    } else { Write-Host 'BatchRight: already assigned' }
    & "$env:SystemRoot\System32\gpupdate.exe" /force
    if ($LASTEXITCODE -ne 0) {throw "gpupdate failed: $LASTEXITCODE"}
    Confirm-NoBatchDeny
    $after = [Custody.BatchRight]::Read($user.SID)
    if ($after -notcontains 'SeBatchLogonRight') {throw 'Batch right missing after policy refresh'}
    foreach ($right in $before) {
        if ($after -notcontains $right) {throw 'Unexpected policy change'}
    }
    Write-Host 'BatchRight: verified after policy refresh'
}

function Get-RegistrationFailure([System.Exception]$Exception) {
    $cause = $Exception.GetBaseException()
    return ('0x{0:X8}' -f $cause.HResult)
}

function Get-OperationalState {
    try {
        return (Get-WinEvent -ListLog 'Microsoft-Windows-TaskScheduler/Operational' -ErrorAction Stop).IsEnabled
    } catch {return 'UNKNOWN'}
}

function New-LabDefinition($Service, [string]$JobName, [ValidateSet('S4U','Password')]$Mode) {
    $def = $Service.NewTask(0)
    $def.Principal.UserId = "$env:COMPUTERNAME\$name"
    $def.Principal.LogonType = if ($Mode -eq 'S4U') { 2 } else { 1 }
    $def.Principal.RunLevel = 0
    $def.Settings.Enabled = $false
    $def.Settings.StartWhenAvailable = $true
    $def.Settings.ExecutionTimeLimit = 'PT4H'
    $def.Settings.MultipleInstances = 2
    $trigger = $def.Triggers.Create(2)
    $trigger.StartBoundary = (Get-Date -Format yyyy-MM-dd) + 'T' + $jobs[$JobName][1] + ':00'
    $trigger.DaysInterval = 1
    $action = $def.Actions.Create(0)
    $action.Path = $pwsh
    $action.WorkingDirectory = "$root\bin"
    $action.Arguments = Get-LabArguments $JobName
    return $def
}

function Register-LabPair {
    $service = New-Object -ComObject Schedule.Service
    $service.Connect()
    $folder = $service.GetFolder('\')
    $account = "$env:COMPUTERNAME\$name"
    $created = @()
    $found = @($jobs.Keys | Where-Object { $existing -contains $_ })
    if ($found.Count -eq 2) {Confirm-LabPair; return}
    if ($found.Count -eq 1) {
        Confirm-LabTask $found[0] S4U
    }
    $mode = 'S4U'
    foreach ($job in $jobs.Keys) {
        if ($existing -contains $job) {continue}
        $def = New-LabDefinition $service $job S4U
        # TASK_VALIDATE_ONLY and TASK_CREATE. No update of pre-existing tasks.
        $folder.RegisterTaskDefinition($job,$def,1,$null,$null,2,$null) | Out-Null
        try {
            $folder.RegisterTaskDefinition($job,$def,2,$account,$null,2,$null) | Out-Null
        } catch {
            $stopCode = Get-RegistrationFailure $_.Exception
            Write-Warning "S4U $job HRESULT=$stopCode Operational=$(Get-OperationalState)"
            if ($stopCode -ne '0x80070005') {throw}
            $mode = 'Password'
            break
        }
        Confirm-LabTask $job S4U
        $created += $job
    }
    if ($mode -eq 'Password') {
        foreach ($job in $jobs.Keys) {
            if ($existing -contains $job) {Confirm-LabTask $job Password}
        }
        Write-Host 'S4U denied. Windows Task Scheduler Password logon for QuantVerifier, limited and disabled.'
        $secret = Read-Host 'QuantVerifier password (local input only; Ctrl+C to cancel)' -AsSecureString
        try {
            if (-not $secret -or $secret.Length -eq 0) {throw 'Empty password'}
            foreach ($job in $jobs.Keys) {
                if ($existing -contains $job) {continue}
                $flag = 2
                if ($created -contains $job) {
                    # Only convert a matching, disabled task just created by this invocation.
                    Confirm-LabTask $job S4U
                    $flag = 4
                }
                $def = New-LabDefinition $service $job Password
                try {
                    $folder.RegisterTaskDefinition($job,$def,$flag,$account,
                        [System.Net.NetworkCredential]::new('', $secret).Password,1,$null) | Out-Null
                } catch {
                    $hr = Get-RegistrationFailure $_.Exception
                    throw "Password registration failed for $job HRESULT=$hr Operational=$(Get-OperationalState)"
                }
                Confirm-LabTask $job Password
            }
        } finally {
            if ($secret) { $secret.Dispose() }
        }
    }
    Confirm-LabPair
}

function Confirm-LabPair {
    $logons = foreach ($job in $jobs.Keys) {
        Confirm-LabTask $job
        $t = Get-ScheduledTask -TaskName $job -TaskPath '\' -ErrorAction Stop
        Write-Host "$job $($t.State) $($t.Principal.LogonType) $($t.Principal.RunLevel)"
        [string]$t.Principal.LogonType
    }
    if (@($logons | Select-Object -Unique).Count -ne 1) {throw 'Mixed task logon modes'}
}

Confirm-ArchiveScope
$existing = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop | Select-Object -ExpandProperty TaskName)
foreach ($job in $jobs.Keys) {
    if ($job -in $existing) {Confirm-LabTask $job}
    elseif ($Stage -ne 'Prepare') {throw "Missing task: $job"}
}
if (-not $PSCmdlet.ShouldProcess($root,"$Stage empty lab only")) {return}
if ($Stage -eq 'Prepare') {
    $wasEnabled = $user.Enabled
    try {
        if (-not $wasEnabled) {Enable-LocalUser -SID $user.SID -ErrorAction Stop}
        if (-not (Get-LocalUser -SID $user.SID).Enabled) {throw 'Account still disabled'}
        Set-ApprovedBatchRight
        Confirm-ArchiveScope
        if (-not (Get-LocalUser -SID $user.SID).Enabled -or
            (Get-LocalGroupMember -SID $admin | Where-Object SID -eq $user.SID)) {throw 'Account state changed'}
        Register-LabPair
        Write-Output 'PREPARED: verifier enabled, both tasks disabled'
    } catch {
        if (-not $wasEnabled) {Disable-LocalUser -SID $user.SID -ErrorAction Stop}
        Write-Warning ("Failed at {0}: {1}" -f $_.InvocationInfo.ScriptLineNumber,$_.FullyQualifiedErrorId)
        throw
    }
    return
}
if (-not $user.Enabled) {throw 'Verifier disabled'}
Initialize-RightApi
Confirm-NoBatchDeny
if ([Custody.BatchRight]::Read($user.SID) -notcontains 'SeBatchLogonRight') {throw 'Batch right missing'}
Confirm-LabPair
if ($Stage -eq 'Check') {return}
foreach ($folder in 'bin','approval','inbox','state','health') {
    if (-not (Test-Path -LiteralPath "$root\$folder\isolation.probe" -PathType Leaf)) { throw 'Missing probe' }
}
function Get-LabHeartbeat {
    $doc = Get-Content "$root\health\health.json" -Raw | ConvertFrom-Json
    if ($doc.state -ne 'WAITING_PLAN' -or $doc.validation -ne 'LOCKED' -or $doc.sealed -ne 0 -or
        $doc.due -ne 0 -or $doc.deployable -ne $false -or $doc.version -ne 'A01-RC1') {throw 'Unexpected heartbeat'}
    return $doc
}
$before = Get-LabHeartbeat
$enabled = @()
try {
    foreach ($job in $jobs.Keys) {
        $old = (Get-ScheduledTaskInfo -TaskName $job -TaskPath '\').LastRunTime
        Enable-ScheduledTask -TaskName $job -TaskPath '\' -ErrorAction Stop | Out-Null
        $enabled += $job
        Start-ScheduledTask -TaskName $job -TaskPath '\' -ErrorAction Stop
        $limit = (Get-Date).AddSeconds(90)
        do {
            Start-Sleep -Seconds 2
            $info = Get-ScheduledTaskInfo -TaskName $job -TaskPath '\'
            $state = (Get-ScheduledTask -TaskName $job -TaskPath '\').State
        } until (($info.LastRunTime -gt $old -and $state -eq 'Ready') -or (Get-Date) -gt $limit)
        $info | Format-List TaskName,LastRunTime,LastTaskResult,NextRunTime
        if ($info.LastRunTime -le $old -or $state -ne 'Ready' -or $info.LastTaskResult -ne 2) {throw "Check scheduled task: $job"}
    }
    $after = Get-LabHeartbeat
    if ([datetimeoffset]$after.utc -le [datetimeoffset]$before.utc) {throw 'Heartbeat not updated'}
    $after | Format-List
    Write-Output 'LAB_READY: both tasks enabled; no approved intake'
} catch {
    foreach ($job in $enabled) { Disable-ScheduledTask -TaskName $job -TaskPath '\' -ErrorAction Continue | Out-Null }
    throw
}