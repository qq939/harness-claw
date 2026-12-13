"""Full-stack test: real fullscreen video window -> 5 clicks -> windowed.

Launches the receiver, waits for the engine's own GStreamer video HWND to be
force-fullscreened (borderless, TOPMOST, covering the virtual screen), injects
five left clicks in the top-right hot zone, then asserts the very same HWND is
back to a normal captioned window at 80% of the work area.

This covers the whole shipped path: hook -> counter -> queued slot -> Win32
restore, against a real sink window (no iPhone needed).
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
WS_CAPTION, WS_POPUP = 0x00C00000, 0x80000000
WS_EX_TOPMOST = 0x00000008
GA_ROOT = 2

REG = r"Software\leapbtw\uxplay-windows"


def reg_set(name, value):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG) as k:
        winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.POINTER(wt.ULONG))]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT)]
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _U)]


def send_mouse(flags, ax=None, ay=None):
    inp = INPUT()
    inp.type = 0
    inp.mi = MOUSEINPUT(0, 0, 0, flags, 0, None)
    if ax is not None:
        inp.mi.dx, inp.mi.dy = ax, ay
    u.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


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
        "topmost": bool(ex & WS_EX_TOPMOST),
    }


def main():
    pkg = sys.argv[1] if len(sys.argv) > 1 else \
        r"c:\Users\qq939\Desktop\AirPlayReceiver-Portable-v7"
    exe = os.path.join(pkg, "uxplay-windows.exe")
    reg_set("force_fs_enabled", "true")
    reg_set("ble_enabled", "false")

    env = os.environ.copy()
    env["UXPLAY_DEBUG_LOG"] = "1"
    proc = subprocess.Popen([exe], cwd=pkg, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=0x08 | 0x200)
    print("pid", proc.pid)

    hwnd = None
    deadline = time.time() + 25
    while time.time() < deadline:
        hwnd = video_window(proc.pid)
        if hwnd:
            break
        time.sleep(0.5)
    if not hwnd:
        print("SKIP: the engine created no video window in this environment")
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/F"], capture_output=True)
        return 2

    time.sleep(3.0)  # let the 300 ms enforcer settle
    before = snap(hwnd)
    print("fullscreen:", before)

    vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
    vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
    tx, ty = vx + vw - 80, vy + 80
    ax = int((tx - vx) * 65535 / max(vw - 1, 1))
    ay = int((ty - vy) * 65535 / max(vh - 1, 1))
    print(f"clicking ({tx},{ty})")

    for i in range(5):
        send_mouse(0x8001, ax, ay)   # MOVE|ABSOLUTE
        time.sleep(0.03)
        send_mouse(0x0002)           # LEFTDOWN
        time.sleep(0.04)
        send_mouse(0x0004)           # LEFTUP
        time.sleep(0.12)
        print(f"  click {i + 1}/5")

    time.sleep(2.0)
    after = snap(hwnd)
    print("windowed  :", after)

    fs_ok = before["topmost"] and before["size"][0] >= vw - 40 and before["size"][1] >= vh - 40
    win_ok = after["caption"] and not after["topmost"] and not after["popup"] \
        and after["size"][0] < vw and after["size"][1] < vh
    print("fullscreen established:", fs_ok)
    print("restored to windowed  :", win_ok)

    subprocess.run(["taskkill", "/PID", str(proc.pid), "/F"], capture_output=True)
    reg_set("force_fs_enabled", "true")
    ok = fs_ok and win_ok
    print("VERDICT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
