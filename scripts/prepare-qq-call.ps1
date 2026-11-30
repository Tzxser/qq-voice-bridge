[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$out = Join-Path $repo 'artifacts/native-call'
& (Join-Path $repo 'tools/qq-assistant/native-call/audio/build.ps1') -OutputDirectory $out
$wheel = Join-Path $out 'comtypes-1.4.17-py3-none-any.whl'
$digest = '4e0a221dde2c589b82977bed802efd71cd5eb67a380347b732e02735e597f586'
if ((Test-Path -LiteralPath $wheel -PathType Leaf) -and (Get-FileHash -LiteralPath $wheel).Hash -eq $digest) { return }
$temp = Join-Path $out ('comtypes-download-' + [guid]::NewGuid() + '.whl')
try {
    $url = 'https://files.pythonhosted.org/packages/89/9c/d0bc1fb69ad22a04bdc01dd9b5613a2ebc4d02ba1ec24b02127dc93791ba/comtypes-1.4.17-py3-none-any.whl'
    & curl.exe --fail --silent --show-error --location --retry 2 $url --output $temp
    if ($LASTEXITCODE -or (Get-FileHash -LiteralPath $temp).Hash -ne $digest) { throw 'Could not verify the comtypes release.' }
    Move-Item -LiteralPath $temp -Destination $wheel -Force
} finally {
    if (Test-Path -LiteralPath $temp) { Remove-Item -LiteralPath $temp }
}
