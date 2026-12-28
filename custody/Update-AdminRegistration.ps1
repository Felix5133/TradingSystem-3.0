#Requires -Version 7.2
[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory)][ValidateNotNullOrEmpty()][string]$SourceDirectory)
$ErrorActionPreference='Stop'
$target='C:\Program Files\TradingSystem-Custody\custody'
$src = (Get-Item -LiteralPath $SourceDirectory -ErrorAction Stop).FullName
if ($PSScriptRoot -ne $target -and -not $WhatIfPreference) {throw 'Run the protected copy only'}
$identity=[Security.Principal.WindowsIdentity]::GetCurrent()
if (-not $WhatIfPreference -and -not [Security.Principal.WindowsPrincipal]::new($identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {throw 'Elevation required'}
foreach ($item in @($target,(Split-Path $target -Parent))) {
    if ((Get-Item -LiteralPath $item).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {throw 'Redirected target'}
}
$old = [ordered]@{
    'Resume-Lab.ps1'='F7560A79EE85322C7A2E21DB97BD07524333ED4C99D80922A6C47DD40774459C'
    'Install-Archive.ps1'='647011C82B244F25ADF1AB807B2048EE4B85BB711D53D1B61930500C441704BB'
    'Install-Archive-Lab.ps1'='0D6659B91C438C812938A9A7BF5E0220BB7D0CFB6ABAF6A63E8445D261B15E51'
}
$checks = @{
    'Resume-Lab.ps1'='90BFC2AAAC06E2E3B67CABA79F2753919F2D8A9DCC0D5A2FBFB1F6B0EFE74B02'
    'Install-Archive.ps1'='4C4F707A5184471895552E09AE3BFD8AD14D39AF7B3158A07BB89638E3C5E216'
}
$payload=@{}
foreach($file in $checks.Keys) {
    $payload[$file]=[IO.File]::ReadAllBytes((Join-Path $src $file))
    if ([Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($payload[$file])) -ne $checks[$file]) {throw "Source drift: $file"}
}
$todo=@{}
foreach($file in $old.Keys) {
    $from=if($file -eq 'Install-Archive-Lab.ps1'){'Install-Archive.ps1'}else{$file}
    $path=Join-Path $target $file
    $info=Get-Item -LiteralPath $path
    if ($info.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or $info.LinkType) {throw "Linked file: $file"}
    $actual=(Get-FileHash -LiteralPath $path).Hash
    if ($actual -eq $checks[$from]) {continue}
    if ($actual -ne $old[$file] -or (Test-Path -LiteralPath "$path.prior")) {throw "Unexpected existing file: $file"}
    $todo[$file]=$from
}
foreach($file in $old.Keys) {
    if(-not $todo.ContainsKey($file)){continue}
    if(-not $PSCmdlet.ShouldProcess($file,'Back up and install approved registration fix')){continue}
    $path=Join-Path $target $file
    $stage=Join-Path $target ([guid]::NewGuid().ToString('N')+'.tmp')
    [IO.File]::WriteAllBytes($stage,$payload[$todo[$file]])
    [IO.File]::Replace($stage,$path,"$path.prior")
    if((Get-FileHash -LiteralPath $path).Hash -ne $checks[$todo[$file]]){throw 'Copy verification failed'}
}
if (-not $WhatIfPreference) {
    & "$target\Resume-Lab.ps1" -Stage Prepare
}