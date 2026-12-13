#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Rebuild release/ with a self-consistent MSYS2 ucrt64 runtime that matches the
freshly compiled uxplay-windows.exe.

Steps:
  1. BFS over PE import table of the exe, collecting all non-system DLLs,
     resolving each from MSYS2 ucrt64/bin, recursively.
  2. Copy Qt6 plugins (platforms/styles/imageformats/iconengines) from MSYS2.
  3. Copy GStreamer plugins from MSYS2 ucrt64/lib/gstreamer-1.0.
  4. Keep app-specific payload from the old release: dnssd.dll, resources/.

Output goes to release_new/ (does NOT touch release/ or release_v2 staging).
"""
import os
import re
import shutil
import subprocess
from pathlib import Path

MSYS_ROOT = Path("C:/msys64/ucrt64")
MSYS_BIN = MSYS_ROOT / "bin"
MSYS_LIB = MSYS_ROOT / "lib"
MSYS_SHARE = MSYS_ROOT / "share"
HERE = Path(__file__).resolve().parent
OLD_REL = HERE / "release"
NEW_REL = HERE / "release_new"
EXE = HERE.parent / "src" / "build-v2" / "uxplay-windows.exe"

OBJDUMP = str(MSYS_BIN / "objdump.exe")

if NEW_REL.exists():
    shutil.rmtree(NEW_REL)
NEW_REL.mkdir(parents=True, exist_ok=True)

# Windows-provided DLLs: never bundle.
SYS_RE = re.compile(
    r"^(kernel32|user32|advapi32|shell32|ws2_32|wsock32|iphlpapi|ole32|oleaut32|"
    r"gdi32|comdlg32|comctl32|version|winmm|winspool|shlwapi|msvcrt|ntdll|"
    r"crypt32|secur32|bcrypt|bcryptprimitives|userenv|setupapi|cfgmgr32|"
    r"imm32|wininet|winhttp|dnsapi|netapi32|powrprof|psapi|dbghelp|"
    r"api-ms-win-.*|ext-ms-win-.*|msys-.*|mpr|rpcrt4|sspicli|"
    r"kernelbase|ucrtbase|vcruntime.*|concrt.*|msvcp.*)$",
    re.I,
)


def imported_dlls(path: Path):
    try:
        out = subprocess.check_output(
            [OBJDUMP, "-p", str(path)], stderr=subprocess.DEVNULL, text=True, errors="replace"
        )
    except Exception:
        return []
    return [m.group(1) for m in re.finditer(r"DLL Name:\s*(\S+)", out)]


def resolve(dll: str):
    p = MSYS_BIN / dll
    if p.exists():
        return p
    # case-insensitive fallback
    low = dll.lower()
    for f in MSYS_BIN.iterdir():
        if f.is_file() and f.name.lower() == low:
            return f
    return None


# ---- 1. BFS dependency closure over MSYS2 bin -------------------------------
seen = set()
queue = [EXE]
copied = []

while queue:
    target = queue.pop(0)
    for dll in imported_dlls(target):
        key = dll.lower()
        if key in seen or SYS_RE.match(dll):
            continue
        seen.add(key)
        src = resolve(dll)
        if src is None:
            print(f"  [WARN] unresolved: {dll} (imported by {target.name})")
            continue
        dst = NEW_REL / src.name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(src.name)
        queue.append(src)

print(f"[1] DLLs copied: {len(copied)}")

# ---- 2. Qt plugins ----------------------------------------------------------
qt_plugins_src = MSYS_SHARE / "qt6" / "plugins"
qt_plugin_dirs = ["platforms", "styles", "imageformats", "iconengines", "platformthemes", "networkinformation"]
for d in qt_plugin_dirs:
    s = qt_plugins_src / d
    if s.is_dir():
        dst = NEW_REL / d
        dst.mkdir(parents=True, exist_ok=True)
        for f in s.glob("*.dll"):
            shutil.copy2(f, dst / f.name)
        print(f"[2] Qt plugin dir: {d} ({len(list(s.glob('*.dll')))} dll)")

# ---- 3. GStreamer plugins ---------------------------------------------------
# Only copy plugins uxplay actually uses (keep package lean), then feed each
# plugin into the BFS so its private dependency DLLs (openh264, avcodec, etc.)
# are collected too.
WANTED_GST = [
    "libgstapp.dll", "libgstaudioconvert.dll", "libgstaudioresample.dll",
    "libgstautodetect.dll", "libgstcoreelements.dll", "libgstd3d11.dll",
    "libgstd3d12.dll", "libgstlevel.dll", "libgstopenh264.dll",
    "libgstlibav.dll",
    "libgstplayback.dll", "libgstvideoconvertscale.dll",
    "libgstvideoparsersbad.dll", "libgstvolume.dll", "libgstwasapi2.dll",
    "libgsttypefindfunctions.dll", "libgstisomp4.dll", "libgstmpegtsdemux.dll",
]
gst_src = MSYS_LIB / "gstreamer-1.0"
if gst_src.is_dir():
    gst_dst = NEW_REL / "lib" / "gstreamer-1.0"
    gst_dst.mkdir(parents=True, exist_ok=True)
    n = 0
    # copy wanted ones that exist; also always include coreelements/typefind
    for name in WANTED_GST:
        s = gst_src / name
        if s.exists():
            shutil.copy2(s, gst_dst / name)
            copied.append(name)
            queue.append(s)   # BFS its dependencies
            n += 1
        else:
            print(f"  [WARN] gst plugin missing: {name}")
    print(f"[3] GStreamer plugins: {n} dll")

# ---- 3b. second BFS pass: plugin dependencies -------------------------------
while queue:
    target = queue.pop(0)
    for dll in imported_dlls(target):
        key = dll.lower()
        if key in seen or SYS_RE.match(dll):
            continue
        seen.add(key)
        src = resolve(dll)
        if src is None:
            print(f"  [WARN][gst] unresolved: {dll} (imported by {target.name})")
            continue
        dst = NEW_REL / src.name
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied.append(src.name)
        queue.append(src)
print(f"[3b] total DLLs after plugin closure: {len(copied)}")

# ---- 4. App payload from old release ---------------------------------------
# Non-DLL runtime assets that the BFS cannot discover but the app needs:
#  - dnssd.dll            : Bonjour client
#  - mDNSResponder.exe    : the Bonjour service binary (AirPlay discovery)
#  - uxplay-bluetooth-beacon.exe : BLE beacon helper (referenced by -ble)
#  - tls/                 : Qt TLS backends (Schannel)
#  - generic/             : Qt touch/input plugin used by mirroring
#  - resources/           : icons + args list
for name in ["dnssd.dll", "mDNSResponder.exe", "uxplay-bluetooth-beacon.exe"]:
    s = OLD_REL / name
    if s.exists():
        shutil.copy2(s, NEW_REL / name)
        print(f"[4] kept: {name}")
    else:
        print(f"[4] [WARN] missing in old release: {name}")

for d in ["tls", "generic", "resources"]:
    s = OLD_REL / d
    if s.is_dir():
        shutil.copytree(s, NEW_REL / d, dirs_exist_ok=True)
        print(f"[4] kept: {d}/")

# ---- 5. main exe ------------------------------------------------------------
shutil.copy2(EXE, NEW_REL / "uxplay-windows.exe")
print("[5] main exe copied")

print(f"\nDone. release_new/ = {sum(1 for _ in NEW_REL.rglob('*') if _.is_file())} files")
