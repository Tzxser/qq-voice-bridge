[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$source = Join-Path $repo 'tools/qq-assistant/native-call'
$out = Join-Path $env:LOCALAPPDATA 'LIFE-QQ/native-call'
$binary = 'life-qq-call-audio.exe'
$wheelName = 'comtypes-1.4.17-py3-none-any.whl'
$binarySource = $source
if (!(Test-Path -LiteralPath (Join-Path $binarySource $binary) -PathType Leaf)) {
    $binarySource = Join-Path $repo 'artifacts/native-call'
}
$wheel = Join-Path $binarySource $wheelName
$digest = '4e0a221dde2c589b82977bed802efd71cd5eb67a380347b732e02735e597f586'
if ((Get-FileHash -LiteralPath $wheel).Hash -ne $digest) { throw 'The packaged comtypes wheel failed its SHA-256 check.' }
$files = @(
    (Join-Path $source 'call.py')
    (Join-Path $source 'call_echo.py')
    (Join-Path $source 'group_call.py')
    (Join-Path $source 'call_memory.py')
    (Join-Path $source 'realtime_turn.py')
    (Join-Path $source 'call_service.py')
    (Join-Path $source 'incoming_watch.py')
    (Join-Path $source 'incoming_ring.py')
    (Join-Path $source 'call_label.py')
    (Join-Path $source 'qq_ui.py')
    (Join-Path $source 'missed_call.py')
    (Join-Path $source 'pairing_chat.py')
    (Join-Path $source 'OhWhale-LICENSE.txt')
    (Join-Path $source 'friend_note.py')
    (Join-Path $source 'conversation.py')
    (Join-Path $binarySource $binary)
)
foreach ($file in $files) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw "Missing QQ call component: $file" }
}
$null = [IO.Directory]::CreateDirectory($out)
# Keep the optional COM dependency isolated from AstrBot. The pinned wheel also contains its licence.
Add-Type -AssemblyName System.IO.Compression.FileSystem
$vendor = Join-Path $out 'vendor'
$archive = [IO.Compression.ZipFile]::OpenRead($wheel)
try {
    foreach ($entry in $archive.Entries) {
        if (!$entry.Name) { continue }
        $target = Join-Path $vendor $entry.FullName
        $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target))
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $target, $true)
    }
} finally { $archive.Dispose() }
foreach ($file in $files) {
    $target = Join-Path $out ([IO.Path]::GetFileName($file))
    if ((Test-Path -LiteralPath $target) -and (Get-FileHash -LiteralPath $file).Hash -eq (Get-FileHash -LiteralPath $target).Hash) { continue }
    Copy-Item -LiteralPath $file -Destination $target -Force
}
Write-Output 'QQ call components installed. Use the manual call launcher to check this computer.'
