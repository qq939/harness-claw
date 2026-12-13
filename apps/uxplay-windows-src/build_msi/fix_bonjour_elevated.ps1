$src = "C:\Users\qq939\Downloads\hermitclaw\apps\uxplay-windows-src\build_msi\release_new\mDNSResponder.exe"
$dir = "C:\Program Files\uxplay-windows"
if (-not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
Copy-Item -Path $src -Destination (Join-Path $dir "mDNSResponder.exe") -Force
$out = @()
try { Stop-Service "Bonjour Service" -Force -ErrorAction SilentlyContinue } catch {}
& sc.exe config "Bonjour Service" binPath= "`"$dir\mDNSResponder.exe`"" | Out-Null
try { Start-Service "Bonjour Service" -ErrorAction Stop; $out += "START_OK" } catch { $out += "START_FAIL: $($_.Exception.Message)" }
$out += "STATUS: $((Get-Service 'Bonjour Service').Status)"
$out | Set-Content -Path "C:\Users\qq939\Downloads\hermitclaw\apps\uxplay-windows-src\build_msi\fix_result.txt" -Encoding UTF8
