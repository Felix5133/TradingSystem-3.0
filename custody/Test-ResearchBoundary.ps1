#Requires -Version 7.2
[CmdletBinding()]
param([Parameter(Mandatory)][string]$ExpectedResearchSid)
$ErrorActionPreference = 'Stop'
$me = [Security.Principal.WindowsIdentity]::GetCurrent()
if ($me.User.Value -ne $ExpectedResearchSid -or $me.Groups.Value -contains 'S-1-5-32-544' -or
    $me.Name -eq "$env:COMPUTERNAME\QuantVerifier") {
    throw 'Wrong identity for the negative control.'
}
$root = 'C:\ProgramData\QuantVerifier'
foreach ($folder in 'bin','approval','inbox','state','health') {
    $directory = Join-Path $root $folder
    try {
        [void][IO.Directory]::GetFileSystemEntries($directory, 'isolation.probe')
        throw 'Enumeration permitted. Do not admit data.'
    } catch [UnauthorizedAccessException] {}
    foreach ($access in @([IO.FileAccess]::Read, [IO.FileAccess]::Write)) {
        try {
            $stream = [IO.File]::Open((Join-Path $directory 'isolation.probe'), [IO.FileMode]::Open, $access)
            $stream.Dispose()
            throw 'Canary accessible. Do not admit data.'
        } catch [UnauthorizedAccessException] {}
    }
}
Write-Output 'DENIED: enumeration and canary access. Custodian must independently confirm probe existence.'
