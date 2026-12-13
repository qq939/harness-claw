#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Build the self-contained PORTABLE AirPlay receiver from release_new/.

No install, no Program Files, folder can be moved freely. Bonjour is handled the
same way as the original project: the first run installs the real system
"Bonjour Service" (one UAC prompt), which is the ONLY thing Apple's dnssd.dll
accepts on Windows. mDNSResponder "-server" debug mode does not work for
discovery (dnssd returns -65563 "daemon not running"), so the manifest must stay
requireAdministrator to allow that one-time elevated install.

Output:
  AirPlayReceiver-Portable-v7/     (double-click uxplay-windows.exe)
  AirPlayReceiver-Portable-v7.zip
"""
import shutil
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "release_new"
FRESH_EXE = HERE.parent / "src" / "build-v2" / "uxplay-windows.exe"
NAME = "AirPlayReceiver-Portable-v7"
PORTABLE = HERE / NAME
ZIP = HERE / (NAME + ".zip")

# ---------------------------------------------------------------------------
# 1. fresh copy of the dependency-closed release tree
# ---------------------------------------------------------------------------
if PORTABLE.exists():
    shutil.rmtree(PORTABLE)
shutil.copytree(SRC, PORTABLE)
print(f"[1] copied release_new -> {PORTABLE.name}")

# 1b. override with the freshly built exe (Bonjour-service-first bring-up,
#     always-stretch sink, native+Win32 fullscreen).
if not FRESH_EXE.exists():
    raise SystemExit(f"[1b] ERROR: fresh exe missing at {FRESH_EXE}")
shutil.copy2(FRESH_EXE, PORTABLE / "uxplay-windows.exe")
print(f"[1b] exe <- fresh build ({FRESH_EXE.stat().st_size} bytes)")

# ---------------------------------------------------------------------------
# 2. sanity: keep the ORIGINAL manifest (requireAdministrator).
#    It is what lets the one-time "Bonjour Service" install self-elevate.
# ---------------------------------------------------------------------------
mdns = PORTABLE / "mDNSResponder.exe"
data = mdns.read_bytes()
if b'level="requireAdministrator"' in data:
    print("[2] mDNSResponder.exe keeps requireAdministrator (needed for -install)")
elif b'level="asInvoker"' in data:
    print("[2] WARNING: mDNSResponder.exe is asInvoker; -install will fail. "
          "Use the pristine copy from release_new/ instead.")
else:
    print("[2] WARNING: unrecognised manifest state")

# ---------------------------------------------------------------------------
# 3. plain-language readme
# ---------------------------------------------------------------------------
readme = PORTABLE / "\u4f7f\u7528\u8bf4\u660e.txt"
readme.write_text(
    "AirPlay \u5168\u5c4f\u63a5\u6536\u5668 - \u514d\u5b89\u88c5\u7248\n"
    "==========================================\n\n"
    "1. \u53cc\u51fb uxplay-windows.exe\u3002\u7a97\u53e3\u548c\u6258\u76d8\u56fe\u6807"
    "\u4f1a\u7acb\u5373\u51fa\u73b0\u3002\n"
    "2. \u9996\u6b21\u8fd0\u884c\u4f1a\u5f39\u4e00\u6b21 UAC\uff08\u201c\u662f\u201d"
    "\u5373\u53ef\uff09\uff0c\u7528\u6765\u5b89\u88c5 AirPlay \u8bbe\u5907\u53d1\u73b0"
    "\u6240\u9700\u7684 Bonjour \u670d\u52a1\uff1b\u4e4b\u540e\u4e0d\u518d\u5f39\u3002\n"
    "   \u5982\u679c\u70b9\u4e86\u201c\u5426\u201d\uff0c\u8bbe\u5907\u5c06\u641c\u4e0d\u5230"
    "\u8fd9\u53f0\u7535\u8111\uff0c\u91cd\u542f\u7a0b\u5e8f\u5e76\u5141\u8bb8\u5373\u53ef\u3002\n"
    "3. iPhone\uff1a\u63a7\u5236\u4e2d\u5fc3 -> \u5c4f\u5e55\u6295\u5c04 -> \u9009\u8fd9"
    "\u53f0\u7535\u8111\u3002\u753b\u9762\u4f1a\u5f3a\u5236\u62c9\u4f38\u94fa\u6ee1\u5168"
    "\u5c4f\uff08\u4e0d\u7559\u9ed1\u8fb9\uff09\uff0c\u5e76\u76d6\u4f4f\u6807\u9898\u680f"
    "\u4e0e\u4efb\u52a1\u680f\u3002\n"
    "4. \u5173\u95ed\u7a97\u53e3\u53ea\u662f\u9690\u85cf\u5230\u6258\u76d8\uff1b"
    "\u6258\u76d8\u53f3\u952e Quit \u624d\u9000\u51fa\u3002\n\n"
    "\u65e0\u9700\u5b89\u88c5\u5230 Program Files\uff0c\u6574\u4e2a\u76ee\u5f55\u53ef\u4ee5"
    "\u968f\u610f\u62b7\u52a8\u3002\u5982\u679c\u62c7\u52a8\u540e\u8bbe\u5907\u53c8\u641c"
    "\u4e0d\u5230\uff0c\u91cd\u542f\u4e00\u6b21\u7a0b\u5e8f\u4f1a\u81ea\u52a8\u4fee\u590d"
    "\u670d\u52a1\u8def\u5f84\uff08\u53ef\u80fd\u518d\u5f39\u4e00\u6b21 UAC\uff09\u3002\n",
    encoding="utf-8",
)
print("[3] wrote usage readme")

# ---------------------------------------------------------------------------
# 4. zip it (store the folder name inside the archive)
# ---------------------------------------------------------------------------
if ZIP.exists():
    ZIP.unlink()
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for f in sorted(PORTABLE.rglob("*")):
        if f.is_file():
            z.write(f, f.relative_to(PORTABLE.parent))
print(f"[4] wrote {ZIP.name} ({ZIP.stat().st_size/1024/1024:.1f} MB)")

print(f"\nDone: {PORTABLE} "
      f"({sum(1 for _ in PORTABLE.rglob('*') if _.is_file())} files)")
