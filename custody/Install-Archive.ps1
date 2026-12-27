#Requires -Version 7.2
[CmdletBinding(SupportsShouldProcess)]
param(
    [string]$PythonExe = 'C:\Program Files\Python310\python.exe',
    [string]$PythonSha256,
    [string]$ReviewedPackageSha256
)
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\QuantVerifier'
$name = 'QuantVerifier'
$taskName = 'QuantVerifier-A01-Archive'
$monitorName = 'QuantVerifier-A01-Health'
$exe = Join-Path $PSHOME 'pwsh.exe'
$archive = Join-Path $PSScriptRoot 'archive.py'
$worker = Join-Path $PSScriptRoot 'Invoke-Archive.ps1'
$admin = [Security.Principal.WindowsPrincipal]::new([Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)
$tools = 'New-LocalUser','Get-LocalUser','Enable-LocalUser','New-ScheduledTaskSettingsSet',
    'New-ScheduledTaskPrincipal','New-ScheduledTaskAction','New-ScheduledTaskTrigger','Register-ScheduledTask'
foreach ($tool in $tools) { Get-Command $tool -ErrorAction Stop | Out-Null }
$archiveHash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash
$workerHash = (Get-FileHash -LiteralPath $worker -Algorithm SHA256).Hash
$bundle = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData(
    [Text.Encoding]::ASCII.GetBytes("$archiveHash$workerHash")))
if ((Get-LocalUser | Where-Object Name -eq $name) -or (Test-Path -LiteralPath $root) -or
    (Get-ScheduledTask | Where-Object TaskName -in @($taskName,$monitorName))) {
    throw 'Existing installation or name conflict. No reuse, overwrite or reset.'
}
$runtime = Test-Path -LiteralPath $PythonExe -PathType Leaf
[pscustomobject]@{
    Administrator = $admin
    PythonPresent = $runtime
    PackageSHA256 = $bundle
    Tasks = @($taskName,$monitorName)
    Active = $false
}
if (-not $PSCmdlet.ShouldProcess($root,'Provision a private account, archive and disabled daily tasks')) { return }
if (-not $admin -or -not $runtime -or ($bundle -ne $ReviewedPackageSha256)) {
    throw 'Independent administrator, reviewed package hash and trusted Python required.'
}
foreach ($file in @($PythonExe,$exe)) {
    $item = Get-Item -LiteralPath $file
    if (-not $item.FullName.StartsWith('C:\Program Files\', [StringComparison]::OrdinalIgnoreCase) -or
        $file -ne $item.FullName) { throw 'Use an absolute, administrator-managed runtime path.' }
    while ($item) {
        if ($item.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) { throw 'Redirected runtime.' }
        if ($item -is [IO.FileInfo]) { $item = $item.Directory } else { $item = $item.Parent }
    }
}
if ((Get-FileHash -LiteralPath $PythonExe -Algorithm SHA256).Hash -ne $PythonSha256) {
    throw 'Python binary differs from the independent approval.'
}
if ((Get-Item -LiteralPath 'C:\ProgramData').Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
    throw 'Redirected parent directory.'
}
$secret = Read-Host 'Independent custodian only: enter a unique password' -AsSecureString
try {
    $user = New-LocalUser -Name $name -Password $secret -Disabled -Description 'A01 offline archive only'
} finally { $secret.Dispose() }
$admins = [Security.Principal.SecurityIdentifier]'S-1-5-32-544'
$system = [Security.Principal.SecurityIdentifier]'S-1-5-18'
function New-CustodyDirectory([string]$Path, [string]$Rights) {
    if (Test-Path -LiteralPath $Path) { throw 'Directory already exists.' }
    $acl = [Security.AccessControl.DirectorySecurity]::new()
    $acl.SetAccessRuleProtection($true,$false)
    $acl.SetOwner($admins)
    foreach ($sid in @($admins,$system,$user.SID)) {
        $level = if ($sid -eq $user.SID) { $Rights } else { 'FullControl' }
        $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $sid,$level,'ContainerInherit,ObjectInherit','None','Allow'))
    }
    [IO.FileSystemAclExtensions]::CreateDirectory($acl,$Path) | Out-Null
    $actual = Get-Acl -LiteralPath $Path
    if (-not $actual.AreAccessRulesProtected -or $actual.GetOwner([Security.Principal.SecurityIdentifier]) -ne $admins -or
        $actual.GetSecurityDescriptorSddlForm('Access') -ne $acl.GetSecurityDescriptorSddlForm('Access') -or
        (Get-Item -LiteralPath $Path).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
        throw 'Custody ACL failed verification. Leave the account disabled.'
    }
}
New-CustodyDirectory $root ReadAndExecute
foreach ($folder in 'bin','approval','inbox') { New-CustodyDirectory (Join-Path $root $folder) ReadAndExecute }
foreach ($folder in 'state','health') { New-CustodyDirectory (Join-Path $root $folder) Modify }
foreach ($folder in 'bin','approval','inbox','health') {
    [IO.File]::WriteAllText((Join-Path $root "$folder\isolation.probe"), 'A01 isolation probe')
}
foreach ($source in $archive,$worker) {
    $dst = Join-Path "$root\bin" ([IO.Path]::GetFileName($source))
    [IO.File]::Copy($source, $dst, $false)
    $expected = if ($source -eq $archive) { $archiveHash } else { $workerHash }
    if ((Get-FileHash -LiteralPath $dst -Algorithm SHA256).Hash -ne $expected) { throw 'Package drift.' }
}
@{ VerifierSID=$user.SID.Value; Python=$PythonExe; PythonSHA256=$PythonSha256; ArchiveSHA256=$archiveHash;
   WorkerSHA256=$workerHash } | ConvertTo-Json | Set-Content -LiteralPath "$root\bin\policy.json" -Encoding utf8NoBOM
$principal = New-ScheduledTaskPrincipal -UserId "$env:COMPUTERNAME\$name" -LogonType S4U -RunLevel Limited
foreach ($job in @(
    @{ Name=$taskName; Action='Tick'; At='20:30' },
    @{ Name=$monitorName; Action='Status'; At='09:00' }
)) {
    $arguments = '-NoLogo -NoProfile -NonInteractive -File "C:\ProgramData\QuantVerifier\bin\Invoke-Archive.ps1" -Action ' + $job.Action
    $action = New-ScheduledTaskAction -Execute $exe -WorkingDirectory "$root\bin" -Argument $arguments
    $trigger = New-ScheduledTaskTrigger -Daily -At $job.At
    $settings = New-ScheduledTaskSettingsSet -Disable -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 4)
    Register-ScheduledTask -TaskName $job.Name -Action $action -Trigger $trigger -Settings $settings -Principal $principal | Out-Null
    if ((Get-ScheduledTask -TaskName $job.Name).State -ne 'Disabled') { throw 'Unexpected task state.' }
}
Enable-LocalUser -SID $user.SID
Write-Output 'Account provisioned. Tasks remain disabled pending independent acceptance.'
