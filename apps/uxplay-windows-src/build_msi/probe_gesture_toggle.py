"""Verify the 5-click hot-zone gesture toggles fullscreen <-> windowed.

Uses UXPLAY_TEST_VIDEO_WINDOW=1 so the real binary owns a window that looks
like the GStreamer sink (class GSTD3D11) in its own process; the production
hook/slot/Win32 code paths run untouched.

  1. start windowed (force_fs_enabled=false)  -> captioned, resize borders
  2. resize it to a tall 420x900 (free aspect) -> size is accepted as asked
  3. 5 clicks in the top-right hot zone        -> borderless TOPMOST fullscreen
  4. 5 clicks again                            -> back to a captioned window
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


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wt.ULONG))]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("mi", MOUSEINPUT)]


def send_mouse(flags, ax=None, ay=None):
    inp = INPUT(type=0)
    inp.mi.dwFlags = flags
    if ax is not None:
        inp.mi.dx, inp.mi.dy = ax, ay
    u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(inp))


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
        "size": (r.right - r.left, r.bottom - r.top),
        "pos": (r.left, r.top),
        "caption": bool(style & WS_CAPTION),
        "popup": bool(style & WS_POPUP),
        "thick": bool(style & WS_THICKFRAME),
        "topmost": bool(ex & WS_EX_TOPMOST),
    }


def five_clicks():
    vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
    vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
    tx, ty = vx + vw - 80, vy + 80
    ax = int((tx - vx) * 65535 / max(vw - 1, 1))
    ay = int((ty - vy) * 65535 / max(vh - 1, 1))
    for _ in range(5):
        send_mouse(0x8001, ax, ay)
        time.sleep(0.03)
        send_mouse(0x0002)
        time.sleep(0.04)
        send_mouse(0x0004)
        time.sleep(0.12)


results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")


before_fs = reg_get("force_fs_enabled")
before_ble = reg_get("ble_enabled")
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
        print("initial:", s)
        check("windowed: caption + resize borders", s["caption"] and s["thick"], str(s))
        check("windowed: not popup / not topmost",
              not s["popup"] and not s["topmost"], str(s))

        # free aspect: tall window must be accepted exactly as asked
        u.SetWindowPos(hwnd, 0, 80, 80, 420, 900, 0x0004 | 0x0010)
        time.sleep(0.8)
        s = snap(hwnd)
        check("windowed: 420x900 accepted (free aspect)", s["size"] == (420, 900),
              str(s["size"]))

        # --- gesture: windowed -> fullscreen -----------------------------
        five_clicks()
        time.sleep(1.5)
        vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
        vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
        s = snap(hwnd)
        print("after 5 clicks:", s)
        check("click 5 -> fullscreen popup", s["popup"] and not s["caption"], str(s))
        check("click 5 -> topmost", s["topmost"], str(s))
        check("click 5 -> covers virtual screen",
              s["pos"] == (vx, vy) and s["size"] == (vw, vh),
              f'{s["pos"]} {s["size"]} vs {(vx, vy)} {(vw, vh)}')
        check("click 5 -> force_fs persisted", reg_get("force_fs_enabled") == "true",
              str(reg_get("force_fs_enabled")))

        # --- gesture: fullscreen -> windowed -----------------------------
        five_clicks()
        time.sleep(1.5)
        s = snap(hwnd)
        print("after 5 more clicks:", s)
        check("click 5 again -> windowed", s["caption"] and not s["popup"], str(s))
        check("click 5 again -> not topmost", not s["topmost"], str(s))
        check("click 5 again -> windowed size < screen",
              s["size"][0] < vw and s["size"][1] < vh, str(s["size"]))
finally:
    subprocess.run(["taskkill", "/F", "/IM", "uxplay-windows.exe"],
                   capture_output=True)
    time.sleep(0.4)
    for k, v in (("force_fs_enabled", before_fs), ("ble_enabled", before_ble)):
        if v is not None:
            reg_set(k, v)
    print("restored force_fs_enabled=", reg_get("force_fs_enabled"))

failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
for n, _, d in failed:
    print("  FAILED:", n, d)
sys.exit(1 if failed or not results else 0)
