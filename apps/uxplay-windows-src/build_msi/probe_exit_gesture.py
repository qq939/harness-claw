"""End-to-end test for the 5-click escape gesture.

Boots the real receiver with UXPLAY_TEST_GESTURE=1 (arms the same low-level
mouse hook used during a live fullscreen mirror), injects left clicks in the
top-right hot zone with SendInput, and verifies the exit path actually ran.

The app persists windowed mode when the gesture fires, so the observable side
effect is force_fs_enabled flipping to false in HKCU. The test also proves the
threshold: four clicks must NOT change anything, the fifth must.
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time
import winreg

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SetProcessDPIAware()

INPUT_MOUSE = 0
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_MOVE = 0x0001

REG_KEY = r"Software\leapbtw\uxplay-windows"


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
    inp.type = INPUT_MOUSE
    inp.mi = MOUSEINPUT(0, 0, 0, flags, 0, None)
    if ax is not None:
        inp.mi.dx, inp.mi.dy = ax, ay
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def get_flag():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as k:
            return winreg.QueryValueEx(k, "force_fs_enabled")[0]
    except FileNotFoundError:
        return None


def set_flag(value):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_KEY) as k:
        winreg.SetValueEx(k, "force_fs_enabled", 0, winreg.REG_SZ, value)


def main():
    pkg = sys.argv[1] if len(sys.argv) > 1 else \
        r"c:\Users\qq939\Desktop\AirPlayReceiver-Portable-v7"
    exe = os.path.join(pkg, "uxplay-windows.exe")
    if not os.path.exists(exe):
        print("MISSING", exe)
        return 1

    # Precondition: fullscreen enabled, as it would be during a mirror.
    set_flag("true")
    print("precondition force_fs_enabled =", get_flag())

    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    orig = (pt.x, pt.y)

    env = os.environ.copy()
    env["UXPLAY_TEST_GESTURE"] = "1"
    proc = subprocess.Popen([exe], cwd=pkg, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=0x00000008 | 0x00000200)
    print("pid", proc.pid)
    time.sleep(4.0)

    vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
    vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
    tx, ty = vx + vw - 80, vy + 80
    ax = int((tx - vx) * 65535 / max(vw - 1, 1))
    ay = int((ty - vy) * 65535 / max(vh - 1, 1))
    print(f"clicking ({tx},{ty}) of virtual screen {vw}x{vh}")

    def click():
        send_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE, ax, ay)
        time.sleep(0.03)
        send_mouse(MOUSEEVENTF_LEFTDOWN)
        time.sleep(0.04)
        send_mouse(MOUSEEVENTF_LEFTUP)
        time.sleep(0.12)

    # --- negative control: 4 clicks must not trigger ---
    for i in range(4):
        click()
        print(f"  click {i + 1}/4")
    time.sleep(0.6)
    mid = get_flag()
    print("after 4 clicks force_fs_enabled =", mid, "(expected true)")

    # --- fifth click must trigger windowed mode (persisted false) ---
    click()
    print("  click 5/5")
    time.sleep(1.5)
    after = get_flag()
    print("after 5 clicks force_fs_enabled =", after, "(expected false)")

    user32.SetCursorPos(orig[0], orig[1])
    try:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/F"],
                       capture_output=True, timeout=10)
    except Exception:
        pass
    set_flag("true")   # restore the user's fullscreen default
    print("restored force_fs_enabled =", get_flag())

    ok = (str(mid).lower() == "true") and (str(after).lower() == "false")
    print("VERDICT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
