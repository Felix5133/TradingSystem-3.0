#Requires -Version 7.2
[CmdletBinding()]
param([Parameter(Mandatory)][ValidateSet('Init','Tick','Status')][string]$Action)
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\QuantVerifier'
if ($PSScriptRoot -ne "$root\bin") { throw 'Only the protected installation may run.' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = [Security.Principal.WindowsPrincipal]::new($identity)
if ($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator) -or
    $identity.Groups.Value -contains 'S-1-5-32-544' -or $identity.Name -ne "$env:COMPUTERNAME\QuantVerifier") {
    throw 'Restricted local verifier required.'
}
$admin = [Security.Principal.SecurityIdentifier]'S-1-5-32-544'
$system = [Security.Principal.SecurityIdentifier]'S-1-5-18'
foreach ($dir in @($root,"$root\bin","$root\approval","$root\inbox","$root\state","$root\health")) {
    $acl = Get-Acl -LiteralPath $dir
    if (-not $acl.AreAccessRulesProtected -or $acl.GetOwner([Security.Principal.SecurityIdentifier]) -ne $admin -or
        (Get-Item -LiteralPath $dir).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
        throw 'Unsafe custody root.'
    }
    $wanted = [Security.AccessControl.DirectorySecurity]::new()
    $wanted.SetAccessRuleProtection($true,$false)
    foreach ($sid in @($admin,$system,$identity.User)) {
        $rights = if ($sid -ne $identity.User) { 'FullControl' } elseif ($dir -in @("$root\state","$root\health")) {
            'Modify'
        } else { 'ReadAndExecute' }
        $wanted.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
            $sid,$rights,'ContainerInherit,ObjectInherit','None','Allow'))
    }
    if ($acl.GetSecurityDescriptorSddlForm('Access') -ne $wanted.GetSecurityDescriptorSddlForm('Access')) {
        throw 'Custody permissions changed.'
    }
}
# Check descendants too. Moving a file into a private folder can preserve its old grants.
$folders = if ($Action -eq 'Status') { 'bin','health' } else { 'bin','health','approval','inbox','state' }
foreach ($folder in $folders) {
    foreach ($child in Get-ChildItem -LiteralPath (Join-Path $root $folder) -Recurse -Force) {
        if ($child.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) { throw 'Redirected input.' }
        $childAcl = Get-Acl -LiteralPath $child.FullName
        $explicitRules = $childAcl.GetAccessRules($true,$false,[Security.Principal.SecurityIdentifier])
        if ($childAcl.AreAccessRulesProtected -or $explicitRules.Count -ne 0) {
            throw 'Descendant must inherit only the private folder ACL.'
        }
        $owner = $childAcl.GetOwner([Security.Principal.SecurityIdentifier])
        if ($owner -notin @($admin,$system,$identity.User) -or
            ($owner -eq $identity.User -and $folder -notin @('state','health'))) {
            throw 'Unexpected file owner.'
        }
    }
}
$policy = Get-Content -LiteralPath "$root\bin\policy.json" -Raw | ConvertFrom-Json
if ($identity.User.Value -ne $policy.VerifierSID -or
    (Get-FileHash -LiteralPath $PSCommandPath).Hash -ne $policy.WorkerSHA256 -or
    (Get-FileHash -LiteralPath "$root\bin\archive.py").Hash -ne $policy.ArchiveSHA256 -or
    (Get-FileHash -LiteralPath $policy.Python).Hash -ne $policy.PythonSHA256) {
    throw 'Verifier identity or approved code changed.'
}
Set-Location -LiteralPath "$root\bin"
& $policy.Python -I -S -B "$root\bin\archive.py" $Action.ToLowerInvariant()
exit $LASTEXITCODE
