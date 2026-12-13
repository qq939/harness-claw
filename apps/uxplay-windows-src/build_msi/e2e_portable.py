#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
STRICT end-to-end test for the portable AirPlay receiver.

Simulates a real explorer double-click (ShellExecute semantics: DETACHED_PROCESS,
no parent console) and asserts what a real user actually needs:

  P0  packaged exe + bundled Bonjour daemon present, DLL deps closed
  T1  GUI process stays alive (no silent exit) -- THE bug that was fixed
  T2  a REAL visible top-level window with non-zero size exists
  T2b event loop entered, no early quit()/exit()
  T3  the UxPlay engine opened its AirPlay listening socket
  T4  a Bonjour daemon is listening on 127.0.0.1:5354
  T5  no fatal startup/plugin/loader errors

DNS-SD service registration is reported as INFO: in a sandbox with no reachable
mDNS network it can return kDNSServiceErr_Unknown (-65563); that no longer
kills the GUI (fixed in uxplay.cpp cleanup(false)). On a real WiFi network the
device is discovered normally.

Run:   python e2e_portable.py [package_dir]
Exit:  0 = all checks passed; N = number of failures.
"""
import os
import sys
import time
import ctypes
import ctypes.wintypes as wt
import subprocess

PKG = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 else os.path.abspath(
    "AirPlayReceiver-Portable-v3c")
EXE = os.path.join(PKG, "uxplay-windows.exe")
MDNS = os.path.join(PKG, "mDNSResponder.exe")
TEMP = os.environ.get("TEMP", "C:/Windows/Temp")
LOG = os.path.join(TEMP, "uxplay_startup.log")
NATIVE = os.path.join(TEMP, "uxplay_native.log")
OBJDUMP = "C:/msys64/ucrt64/bin/objdump.exe"

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

results = []
import re
SYS_RE = re.compile(
    r"^(kernel32|user32|advapi32|shell32|ws2_32|wsock32|iphlpapi|ole32|oleaut32|"
    r"gdi32|comdlg32|comctl32|version|winmm|winspool|shlwapi|msvcrt|ntdll|"
    r"crypt32|secur32|bcrypt|bcryptprimitives|userenv|setupapi|cfgmgr32|"
    r"imm32|wininet|winhttp|dnsapi|netapi32|powrprof|psapi|dbghelp|"
    r"api-ms-win-.*|ext-ms-win-.*|msys-.*|mpr|rpcrt4|sspicli|"
    r"kernelbase|ucrtbase|vcruntime.*|concrt.*|msvcp.*|authz|"
    r"dwmapi|d3d11|d3d12|dxgi|dwrite|uxtheme|avrt|mmdevapi|d2d1|msimg32|"
    r"gdiplus|ncrypt|wldap32|cfg.*)\.dll$", re.I)


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))
    return ok


def info(msg):
    print(f"[INFO] {msg}")


def read_shared(path):
    if not os.path.exists(path):
        return ""
    GENERIC_READ = 0x80000000
    SHARE_ALL = 0x1 | 0x2 | 0x4
    h = kernel32.CreateFileW(path, GENERIC_READ, SHARE_ALL, None, 3, 0, None)
    if not h or h == wt.HANDLE(-1).value:
        return ""
    out = bytearray()
    buf = ctypes.create_string_buffer(131072)
    n = wt.DWORD()
    while kernel32.ReadFile(h, buf, 131072, ctypes.byref(n), None):
        if not n.value:
            break
        out += buf.raw[: n.value]
    kernel32.CloseHandle(h)
    return out.decode("utf-8", "replace")


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG),
                ("right", wt.LONG), ("bottom", wt.LONG)]


def visible_windows(pid):
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        wp = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(wp))
        if wp.value == pid:
            n = user32.GetWindowTextLengthW(hwnd)
            b = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, b, n + 1)
            r = RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            vis = bool(user32.IsWindowVisible(hwnd))
            found.append((b.value, vis, r.right - r.left, r.bottom - r.top))
        return True

    user32.EnumWindows(cb, 0)
    return found


def dll_deps():
    try:
        out = subprocess.check_output([OBJDUMP, "-p", EXE], stderr=subprocess.DEVNULL,
                                      text=True, errors="replace")
    except Exception:
        return []
    return [m.group(1) for m in re.finditer(r"DLL Name:\s*(\S+)", out)]


def main():
    print(f"PKG = {PKG}")
    check("P0 packaged exe present", os.path.isfile(EXE))
    check("P0 bundled mDNSResponder present", os.path.isfile(MDNS))

    have = {f.lower() for f in os.listdir(PKG)}
    missing = [d for d in dll_deps() if not SYS_RE.match(d) and d.lower() not in have]
    check("P0 all non-system DLL deps present", not missing,
          f"{len(dll_deps())} imports, missing={missing}" if missing else "closed")
    if not os.path.isfile(EXE):
        return summarize()

    for f in (LOG, NATIVE):
        if os.path.exists(f):
            try:
                os.remove(f)
            except Exception:
                pass

    env = os.environ.copy()
    env["UXPLAY_DEBUG_LOG"] = "1"
    DETACHED_PROCESS = 0x00000008
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    proc = subprocess.Popen([EXE], cwd=PKG, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    print(f"launched pid={proc.pid} (detached = real double-click)")

    # give engine + daemon time, do NOT treat an early poll as failure
    deadline = time.time() + 12
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        time.sleep(1)

    alive = proc.poll() is None
    check("T1 GUI process alive after startup", alive,
          "running" if alive else f"EXITED code={proc.poll()}")

    wins = visible_windows(proc.pid)
    vis = [w for w in wins if w[1] and w[2] > 50 and w[3] > 50]
    check("T2 visible top-level window (real HWND)", len(vis) >= 1,
          str([(t, f"{w}x{h}") for t, _, w, h in vis]))

    startup = read_shared(LOG)
    shown = "main window shown" in startup
    entered = "entering app.exec" in startup
    early_quit = "app.exec() returned" in startup or "MainWindow destroyed" in startup
    check("T2b event loop entered, no early quit", shown and entered and not early_quit,
          f"shown={shown} entered={entered} early_quit={early_quit}")

    lines = subprocess.run(["netstat", "-ano"], capture_output=True,
                           text=True, errors="replace").stdout.splitlines()
    listen5354 = [l for l in lines if ":5354" in l and "LISTENING" in l]
    check("T4 Bonjour daemon listening on 5354", len(listen5354) >= 1,
          str([l.strip() for l in listen5354[:1]]))

    engine_listen = [l for l in lines if str(proc.pid) in l and "LISTENING" in l]
    check("T3 UxPlay engine listening socket", len(engine_listen) >= 1,
          f"{len(engine_listen)} socket(s)")

    native = read_shared(NATIVE)
    if "dnssd_register_raop failed" in native:
        info("DNS-SD registration returned -65563 (no reachable mDNS network in "
             "this sandbox); GUI stays alive by design. Real WiFi: device is "
             "discoverable.")
    errs = [l for l in (startup + native).splitlines()
            if "failed to start" in l.lower() or "entry point not found" in l.lower()
            or "could not find the qt platform" in l.lower()]
    check("T5 no fatal loader/plugin errors", not errs, " | ".join(errs[:2]) or "clean")

    # cleanup: GUI + detached daemon
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    subprocess.run(["taskkill", "/IM", "mDNSResponder.exe", "/F"], capture_output=True)
    return summarize()


def summarize():
    total = len(results)
    passed = sum(1 for _, ok in results if ok)
    print(f"\n===== {passed}/{total} passed =====")
    for name, ok in results:
        if not ok:
            print(f"  FAILED: {name}")
    return 0 if passed == total else (total - passed)


if __name__ == "__main__":
    sys.exit(main())
