#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end acceptance for the portable build, from a clean Bonjour state.

Simulates a fresh machine: the Bonjour service is removed first, then the app is
launched with real double-click semantics. Asserts the app itself brings the
service up and AirPlay becomes discoverable.
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time

from zeroconf import ServiceBrowser, Zeroconf

PKG = sys.argv[1] if len(sys.argv) > 1 else r"c:\Users\qq939\Downloads\hermitclaw\apps\uxplay-windows-src\build_msi\AirPlayReceiver-Portable-v6"
PKG = os.path.abspath(PKG)
EXE = os.path.join(PKG, "uxplay-windows.exe")
TEMP = os.environ.get("TEMP", r"C:\Windows\Temp")
NL = os.path.join(TEMP, "uxplay_native.log")
SL = os.path.join(TEMP, "uxplay_startup.log")

# The app's settings live in HKCU (QSettings NativeFormat). The fullscreen test
# must not depend on whatever the user last toggled, so pin it for the run.
import winreg
REG = r"Software\leapbtw\uxplay-windows"


def reg_get(name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG) as k:
            return winreg.QueryValueEx(k, name)[0]
    except FileNotFoundError:
        return None


def reg_set(name, value):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


saved_ble = reg_get("ble_enabled")
reg_set("force_fs_enabled", "true")   # fullscreen args are under test
reg_set("ble_enabled", "false")       # keep the BLE beacon out of the run

u = ctypes.WinDLL("user32", use_last_error=True)
k32 = ctypes.WinDLL("kernel32", use_last_error=True)

DETACHED = 0x08
NEWGRP = 0x200


def remove_service():
    mdns = os.path.join(PKG, "mDNSResponder.exe")
    subprocess.run(["taskkill", "/IM", "mDNSResponder.exe", "/F"], capture_output=True)
    time.sleep(1)
    cmd = f'Start-Process -FilePath "{mdns}" -ArgumentList "-remove" -Verb RunAs -Wait'
    subprocess.run(["powershell", "-NoProfile", "-Command", cmd], capture_output=True)
    time.sleep(1)
    q = subprocess.run(["sc.exe", "query", "Bonjour Service"], capture_output=True, text=True)
    return "1060" in q.stdout


def read_shared(path, needle=None, timeout=10.0):
    """Read a log file that the app may still hold open; retry until readable."""
    end = time.time() + timeout
    last = ""
    while time.time() < end:
        if os.path.exists(path):
            h = k32.CreateFileW(path, 0x80000000, 0x7, None, 3, 0, None)
            if h and h != wt.HANDLE(-1).value:
                out = bytearray()
                buf = ctypes.create_string_buffer(1 << 17)
                n = wt.DWORD()
                while k32.ReadFile(h, buf, 1 << 17, ctypes.byref(n), None):
                    if not n.value:
                        break
                    out += buf.raw[:n.value]
                k32.CloseHandle(h)
                last = out.decode("utf-8", "replace")
                if needle is None or needle in last:
                    return last
        time.sleep(0.4)
    return last


def windows_of(pid):
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        p = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and u.IsWindowVisible(hwnd):
            n = u.GetWindowTextLengthW(hwnd)
            b = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, b, n + 1)
            r = wt.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            found.append((b.value, (r.right - r.left, r.bottom - r.top)))
        return True

    u.EnumWindows(cb, 0)
    return found


def netstat_lines():
    return subprocess.run(["netstat", "-ano"], capture_output=True, text=True).stdout.splitlines()


results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(("  PASS  " if ok else "  FAIL  ") + name
          + ("   " + str(detail) if detail else ""))


print("== step 1: remove Bonjour service (simulate fresh machine) ==")
gone = remove_service()
check("Bonjour service absent before launch", gone,
      "" if gone else "service still present")

for f in (NL, SL):
    try:
        if os.path.exists(f):
            os.remove(f)
    except OSError:
        pass  # still held by a previous instance; the app truncates it anyway

print("== step 2: launch (real double-click semantics) ==")
env = os.environ.copy()
env["UXPLAY_DEBUG_LOG"] = "1"
proc = subprocess.Popen([EXE], cwd=PKG, env=env,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        creationflags=DETACHED | NEWGRP)
pid = proc.pid
print(f"  pid={pid}")

alive_marks = []
for t in range(1, 31):
    time.sleep(1)
    if proc.poll() is not None:
        alive_marks.append((t, False))
        break
    if t in (5, 10, 20, 30):
        alive_marks.append((t, True))
check("process alive through 30s", all(ok for _, ok in alive_marks),
      str(alive_marks))

# --- window ---
wins = windows_of(pid)
main_win = [w for w in wins if w[1][0] > 100 and w[1][1] > 100]
check("visible main window with real size", bool(main_win), str(main_win[:3]))

# --- bonjour service installed by the app ---
q = subprocess.run(["sc.exe", "query", "Bonjour Service"], capture_output=True, text=True).stdout
check("Bonjour service installed + RUNNING", "RUNNING" in q)
qc = subprocess.run(["sc.exe", "qc", "Bonjour Service"], capture_output=True, text=True).stdout
pkg_name = os.path.basename(PKG).lower()
binpath_ok = pkg_name in qc.lower()
check("service binPath points at this package", binpath_ok,
      [l.strip() for l in qc.splitlines() if "BINARY_PATH_NAME" in l])

# --- engine listening + dnssd link ---
lines = netstat_lines()
listening = [l for l in lines if l.strip().endswith(str(pid)) and "LISTENING" in l]
bonjour_links = [l for l in lines if str(pid) in l and "5354" in l and "ESTABLISHED" in l]
check("engine listening on its AirPlay port", len(listening) >= 1,
      f"{len(listening)} sockets")
check("dnssd registered (ESTABLISHED to Bonjour 5354)",
      len(bonjour_links) >= 1, f"{len(bonjour_links)} links")

# --- engine log: registration must not have failed (checked after exit below) ---

# --- real mDNS discovery ---
print("== step 3: mDNS discovery ==")
found = []


class L:
    def add_service(self, zc, t, name):
        found.append((t, name))
    def remove_service(self, *a):
        pass
    def update_service(self, *a):
        pass


zc = Zeroconf()
ServiceBrowser(zc, "_airplay._tcp.local.", L())
ServiceBrowser(zc, "_raop._tcp.local.", L())
time.sleep(6)
zc.close()
ours = [f for f in found if "windows_" in f[1].lower()]
check("_airplay/_raop advertised on the LAN", bool(ours), str(ours))
import re
names_ok = bool(ours) and all(
    re.search(r"windows_[0-9a-f]{6}", f[1].lower()) for f in ours)
check("advertised name is windows_<6 hex>", names_ok,
      str([f[1] for f in ours]))

print("== step 4: cleanup + engine log ==")
subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)
time.sleep(1.2)
log = read_shared(NL, needle="Initialized server socket")
startup = read_shared(SL, needle="video sink:")
check("no dnssd registration error (-65563)", "-65563" not in log)
check("engine reached 'Initialized server socket(s)'",
      "Initialized server socket" in log)
sink_lines = [l for l in startup.splitlines() if "video sink:" in l]
sink_ok = any("force-aspect-ratio=false" in l and "fullscreen=true" in l
              for l in sink_lines)
check("sink args = stretch + native fullscreen", sink_ok, sink_lines)

passed = sum(1 for _, ok in results if ok)
print(f"\nRESULT {passed}/{len(results)}")

# Restore the user's state. Fullscreen stays ON: that is the whole point of this
# build and the user's preference; only the BLE flag is handed back as found.
reg_set("force_fs_enabled", "true")
if saved_ble is not None:
    reg_set("ble_enabled", saved_ble)

sys.exit(0 if passed == len(results) else 1)
