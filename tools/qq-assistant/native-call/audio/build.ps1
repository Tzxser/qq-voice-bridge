[CmdletBinding()]
param([string]$OutputDirectory)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '../../../..')).Path
if (!$OutputDirectory) { $OutputDirectory = Join-Path $root 'artifacts/native-call' }
$vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
$vs = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
if (!$vs) { throw 'Install the Visual Studio C++ build tools and Windows SDK.' }
$dev = Join-Path $vs 'Common7/Tools/VsDevCmd.bat'
foreach ($line in (& cmd.exe /d /s /c ('call "{0}" -arch=x64 -host_arch=x64 >nul && set' -f $dev))) {
    if ($line -match '^(PATH|INCLUDE|LIB|LIBPATH)=(.*)$') {
        [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
    }
}
$dest = [IO.Directory]::CreateDirectory($OutputDirectory).FullName
$scratch = [IO.Directory]::CreateDirectory((Join-Path ([IO.Path]::GetTempPath()) ('life-audio-build-' + [guid]::NewGuid()))).FullName
$cpp = Join-Path $PSScriptRoot 'call_audio.cpp'
$obj = Join-Path $scratch 'call_audio.obj'
$exe = Join-Path $scratch 'life-qq-call-audio.exe'
try {
    & cl.exe /nologo /W4 /O2 /std:c++17 /EHsc /MT /utf-8 /DUNICODE /D_UNICODE /D_WIN32_WINNT=0x0A00 "/Fo$obj" "/Fe$exe" $cpp /link /INCREMENTAL:NO ole32.lib mmdevapi.lib uuid.lib
    if ($LASTEXITCODE) { throw 'The QQ call audio tool failed to build.' }
    Copy-Item -LiteralPath $exe -Destination $dest -Force
    Write-Output (Join-Path $dest 'life-qq-call-audio.exe')
} finally {
    if (Test-Path -LiteralPath $obj) { Remove-Item -LiteralPath $obj }
    if (Test-Path -LiteralPath $exe) { Remove-Item -LiteralPath $exe }
    [IO.Directory]::Delete($scratch)
}
