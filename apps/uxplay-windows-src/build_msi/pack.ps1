param([string]$Version = "2.0.0.1737")
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$src  = Join-Path $root "release"
$wxs  = Join-Path $root "product.wxs"
$out  = Join-Path $root "uxplay-windows-$Version-x64.msi"

# product.wxs at repo root expects ./release and ./LICENSE.rtf relative to cwd.
Push-Location (Split-Path -Parent $root)
try {
  & wix extension add WixToolset.UI.wixext
  & wix build -d Version="$Version" -o $out $wxs
} finally { Pop-Location }
if ($LASTEXITCODE -ne 0) { throw "wix build failed: $LASTEXITCODE" }
Write-Host "MSI: $out"
