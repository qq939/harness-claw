"""5-click gesture: toggles fullscreen <-> windowed, on the screen you click.

This machine really has two monitors (primary 3840x2560 + a 2240x1260 on the
left), so the multi-screen latch is exercised for real:

  1. windowed start, freely resizable (420x900 accepted)
  2. 5 clicks in the SECOND screen's top-right -> fullscreen on that screen only
  3. 5 clicks again                            -> back to a captioned window
  4. 5 clicks in the PRIMARY screen's corner    -> fullscreen moves there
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
WS_CAPTION, WS_POPUP, WS_THICKFRAME = 0x00C00000, 0x80000000, 0x00040000
WS_EX_TOPMOST = 0x00000008
REG = r"Software\leapbtw\uxplay-windows"
PKG = sys.argv[1] if len(sys.argv) > 1 else \
    r"c:\Users\qq939\Desktop\AirPlayReceiver-Portable-v7"
EXE = os.path.join(PKG, "uxplay-windows.exe")


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT),
                ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wt.ULONG))]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("mi", MOUSEINPUT)]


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
    return sorted(out)


def send_mouse(flags, ax=None, ay=None):
    inp = INPUT(type=0)
    inp.mi.dwFlags = flags
    if ax is not None:
        inp.mi.dx, inp.mi.dy = ax, ay
    u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))


def click_five(tx, ty):
    # Absolute coordinates are normalised over the WHOLE virtual desktop, so
    # MOUSEEVENTF_VIRTUALDESK is required — without it clicks are clamped to the
    # primary monitor and never reach the other screen's corner.
    vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
    vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
    ax = int((tx - vx) * 65535 / max(vw - 1, 1))
    ay = int((ty - vy) * 65535 / max(vh - 1, 1))
    for _ in range(5):
        send_mouse(0x8001 | 0x4000, ax, ay)   # MOVE|ABSOLUTE|VIRTUALDESK
        time.sleep(0.03)
        send_mouse(0x0002)
        time.sleep(0.04)
        send_mouse(0x0004)
        time.sleep(0.12)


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


def snap(hwnd):
    r = wt.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    style = u.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
    ex = u.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
    return {
        "rect": (r.left, r.top, r.right - r.left, r.bottom - r.top),
        "caption": bool(style & WS_CAPTION),
        "popup": bool(style & WS_POPUP),
        "thick": bool(style & WS_THICKFRAME),
        "topmost": bool(ex & WS_EX_TOPMOST),
    }


results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")


mons = monitors()
print("monitors:", mons)
if len(mons) < 2:
    print("SKIP: this machine has a single monitor; the multi-screen latch is "
          "covered by probe_dual_monitor.py (UXPLAY_TEST_FS_RECT)")
    sys.exit(2)
prim, second = mons[0], mons[1]
before_fs, before_ble = reg_get("force_fs_enabled"), reg_get("ble_enabled")
reg_set("force_fs_enabled", "false")
reg_set("ble_enabled", "false")

subprocess.run(["taskkill", "/F", "/IM", "uxplay-windows.exe"],
               capture_output=True, text=True)
time.sleep(0.6)

env = os.environ.copy()
env["UXPLAY_DEBUG_LOG"] = "1"
env["UXPLAY_TEST_VIDEO_WINDOW"] = "1"
proc = subprocess.Popen([EXE], cwd=PKG, env=env,
                        creationflags=0x08, close_fds=True)
print("pid", proc.pid)

try:
    hwnd = None
    for _ in range(80):
        hwnd = video_window(proc.pid)
        if hwnd:
            break
        time.sleep(0.1)
    check("video window created", hwnd is not None, str(hwnd))

    if hwnd:
        time.sleep(1.2)
        s = snap(hwnd)
        check("windowed: caption + resize borders", s["caption"] and s["thick"], str(s))
        u.SetWindowPos(hwnd, 0, 80, 80, 420, 900, 0x0004 | 0x0010)
        time.sleep(0.8)
        check("windowed: 420x900 accepted (free aspect)",
              snap(hwnd)["rect"][2:] == (420, 900), str(snap(hwnd)["rect"]))

        # --- 5 clicks in the SECOND screen's top-right corner --------------
        tx = second[0] + second[2] - 80
        ty = second[1] + 80
        click_five(tx, ty)
        time.sleep(1.6)
        s = snap(hwnd)
        print(f"after clicking second screen ({tx},{ty}):", s)
        check("fullscreen on the clicked screen only", s["rect"] == second, str(s["rect"]))
        check("fullscreen: borderless popup + topmost",
              s["popup"] and not s["caption"] and s["topmost"], str(s))
        check("fullscreen: force_fs persisted", reg_get("force_fs_enabled") == "true")

        # --- 5 clicks again -> windowed on that screen ---------------------
        click_five(tx, ty)
        time.sleep(1.6)
        s = snap(hwnd)
        print("after 5 clicks again:", s)
        check("back to windowed window", s["caption"] and not s["popup"]
              and not s["topmost"], str(s))
        check("windowed window stays on the second screen",
              second[0] <= s["rect"][0] < second[0] + second[2], str(s["rect"]))

        # --- 5 clicks in the PRIMARY screen's corner ----------------------
        tx2 = prim[0] + prim[2] - 80
        ty2 = prim[1] + 80
        click_five(tx2, ty2)
        time.sleep(1.6)
        s = snap(hwnd)
        print(f"after clicking primary ({tx2},{ty2}):", s)
        check("fullscreen follows the clicked screen", s["rect"] == prim, str(s["rect"]))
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
