"""Verify fullscreen fills ONE monitor, never the whole virtual desktop.

A second physical monitor is simulated through the app's test hook
UXPLAY_TEST_FS_RECT="x,y,w,h" (it replaces the latched monitor rectangle), so
the single-screen placement can be asserted on this one-screen machine:

  1. override = 1920,0,1920,1080 (a "second screen" to the right)
     -> window must be exactly that rect, i.e. NOT the 3840x2560 virtual screen
  2. no override -> window must equal the real monitor's rcMonitor
     (still one screen; before the fix it used SM_C*VIRTUALSCREEN)
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time
import winreg

u = ctypes.WinDLL("user32", use_last_error=True)
u.SetProcessDPIAware()

GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_POPUP = 0x80000000
WS_EX_TOPMOST = 0x00000008
REG = r"Software\leapbtw\uxplay-windows"
PKG = sys.argv[1] if len(sys.argv) > 1 else \
    r"c:\Users\qq939\Desktop\AirPlayReceiver-Portable-v7"
EXE = os.path.join(PKG, "uxplay-windows.exe")

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")


def reg_set(name, value):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def reg_get(name):
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG) as k:
            return winreg.QueryValueEx(k, name)[0]
    except FileNotFoundError:
        return None


def video_window(pid):
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        p = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and u.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(128)
            u.GetClassNameW(hwnd, cls, 128)
            if "GST" in cls.value.upper() or "D3D" in cls.value.upper():
                found.append(hwnd)
        return True

    u.EnumWindows(cb, 0)
    return found[0] if found else None


def rect_of(hwnd):
    r = wt.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    return (r.left, r.top, r.right - r.left, r.bottom - r.top)


def run_case(label, rect_env):
    subprocess.run(["taskkill", "/F", "/IM", "uxplay-windows.exe"],
                   capture_output=True, text=True)
    time.sleep(0.6)
    env = os.environ.copy()
    env["UXPLAY_DEBUG_LOG"] = "1"
    env["UXPLAY_TEST_VIDEO_WINDOW"] = "1"
    if rect_env:
        env["UXPLAY_TEST_FS_RECT"] = rect_env
    proc = subprocess.Popen([EXE], cwd=PKG, env=env,
                            creationflags=0x08, close_fds=True)
    hwnd = None
    for _ in range(80):
        hwnd = video_window(proc.pid)
        if hwnd:
            break
        time.sleep(0.1)
    if not hwnd:
        check(f"{label}: video window", False)
        return
    time.sleep(1.5)   # 300 ms enforcer
    r = rect_of(hwnd)
    style = u.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
    ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
    print(f"{label}: rect={r} popup={bool(style & WS_POPUP)} "
          f"topmost={bool(ex & WS_EX_TOPMOST)}")
    return r, bool(style & WS_POPUP), bool(ex & WS_EX_TOPMOST)


def monitors():
    out = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC,
                        ctypes.POINTER(wt.RECT), wt.LPARAM)
    def cb(hmon, _hdc, _rc, _data):
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            m = mi.rcMonitor
            out.append((m.left, m.top, m.right - m.left, m.bottom - m.top))
        return True

    u.EnumDisplayMonitors(None, None, cb, 0)
    return out


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT),
                ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
mons = monitors()
print(f"virtual screen {vx},{vy} {vw}x{vh}")
print(f"monitors: {mons}")

before_fs, before_ble = reg_get("force_fs_enabled"), reg_get("ble_enabled")
reg_set("force_fs_enabled", "true")
reg_set("ble_enabled", "false")

try:
    # 1) simulated second monitor: fullscreen must be confined to it
    res = run_case("override 1920,0,1920,1080", "1920,0,1920,1080")
    if res:
        r, popup, topmost = res
        check("override: exactly one monitor rect", r == (1920, 0, 1920, 1080), str(r))
        check("override: not the virtual desktop",
              r != (vx, vy, vw, vh) and r[2] < vw, str(r))
        check("override: borderless topmost", popup and topmost)

    # 2) real monitor, no override
    res = run_case("real monitor", None)
    if res:
        r, popup, topmost = res
        check("real: equals exactly one physical monitor", r in mons, f"{r} in {mons}")
        if len(mons) > 1:
            check("real: not the virtual desktop spanning both screens",
                  r != (vx, vy, vw, vh) and r[2] < vw, str(r))
        check("real: borderless topmost", popup and topmost)
finally:
    subprocess.run(["taskkill", "/F", "/IM", "uxplay-windows.exe"],
                   capture_output=True)
    time.sleep(0.4)
    for k, v in (("force_fs_enabled", before_fs), ("ble_enabled", before_ble)):
        if v is not None:
            reg_set(k, v)

failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
for n, _, d in failed:
    print("  FAILED:", n, d)
sys.exit(1 if failed or not results else 0)
