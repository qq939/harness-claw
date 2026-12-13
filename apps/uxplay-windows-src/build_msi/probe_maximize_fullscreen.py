"""Verify: maximize on the windowed video window promotes to TRUE fullscreen.

Uses the app's test hook UXPLAY_TEST_VIDEO_WINDOW=1, which makes the real binary
create a window that looks exactly like the GStreamer sink (class GSTD3D11) in
its own process, so the production code paths run for real:

  1. force_fs_enabled=false  -> app keeps the video window windowed
  2. assert the window has a caption + maximize box (it is a normal window)
  3. ShowWindow(SW_MAXIMIZE) -> the app's 300 ms monitor must convert it to
     WS_POPUP + TOPMOST covering the whole virtual screen (taskbar included)
  4. assert the setting was flipped on and the window is no longer "zoomed"

Finally the registry value is restored to whatever it was before the test.
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time
import winreg

KEY = r"Software\leapbtw\uxplay-windows"
EXE = (sys.argv[1] if len(sys.argv) > 1 else os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "src", "build-v2", "uxplay-windows.exe",
))

u = ctypes.WinDLL("user32", use_last_error=True)
u.SetProcessDPIAware()

GWL_STYLE, GWL_EXSTYLE = -16, -20
WS_CAPTION, WS_POPUP, WS_MAXIMIZEBOX, WS_THICKFRAME = 0x00C00000, 0x80000000, 0x00010000, 0x00040000
WS_EX_TOPMOST = 0x00000008


def read_fs():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY) as k:
            return winreg.QueryValueEx(k, "force_fs_enabled")[0]
    except FileNotFoundError:
        return None


def write_fs(value):
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, KEY) as k:
        winreg.SetValueEx(k, "force_fs_enabled", 0, winreg.REG_SZ, value)


def virtual_screen():
    return (u.GetSystemMetrics(76), u.GetSystemMetrics(77),
            u.GetSystemMetrics(78), u.GetSystemMetrics(79))


def find_video_window():
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        if not u.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(256)
        u.GetClassNameW(hwnd, cls, 256)
        if cls.value == "GSTD3D11":
            found.append(hwnd)
        return True

    u.EnumWindows(cb, 0)
    return found[0] if found else None


def rect(hwnd):
    r = wt.RECT()
    u.GetWindowRect(hwnd, ctypes.byref(r))
    return (r.left, r.top, r.right - r.left, r.bottom - r.top)


def style(hwnd):
    return u.GetWindowLongPtrW(hwnd, GWL_STYLE)


results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name} {detail}")


before = read_fs()
print("force_fs_enabled before test:", before)
write_fs("false")

subprocess.run(["taskkill", "/F", "/IM", "uxplay-windows.exe"],
               capture_output=True, text=True)
time.sleep(0.6)

log_path = os.path.join(os.environ.get("TEMP", "."), "uxplay_startup.log")
try:
    os.remove(log_path)
except OSError:
    pass

env = os.environ.copy()
env["UXPLAY_TEST_VIDEO_WINDOW"] = "1"
env["UXPLAY_DEBUG_LOG"] = "1"   # the app only writes logs in this mode
DETACHED = 0x00000008
proc = subprocess.Popen([EXE], cwd=os.path.dirname(EXE), env=env,
                        creationflags=DETACHED, close_fds=True)
print("launched pid", proc.pid)

hwnd = None
for _ in range(80):
    hwnd = find_video_window()
    if hwnd:
        break
    time.sleep(0.1)

try:
    check("fake video window created", hwnd is not None, f"hwnd={hwnd}")

    if hwnd:
        time.sleep(0.8)   # let the 300 ms monitor settle into windowed mode
        s = style(hwnd)
        check("windowed: has caption", s & WS_CAPTION, hex(s))
        check("windowed: has maximize box", s & WS_MAXIMIZEBOX, hex(s))
        check("windowed: is NOT popup", not (s & WS_POPUP), hex(s))
        check("windowed: not zoomed", not u.IsZoomed(hwnd))
        wr = rect(hwnd)
        check("windowed: smaller than screen", wr[2] < u.GetSystemMetrics(0),
              str(wr))

        # --- the actual request: click maximize ---------------------------
        u.ShowWindow(hwnd, 3)  # SW_MAXIMIZE
        time.sleep(1.5)        # monitor tick is 300 ms

        vx, vy, vw, vh = virtual_screen()
        s = style(hwnd)
        r = rect(hwnd)
        ex = u.GetWindowLongPtrW(hwnd, GWL_EXSTYLE)
        check("after maximize: WS_POPUP set", bool(s & WS_POPUP), hex(s))
        check("after maximize: caption gone", not (s & WS_CAPTION), hex(s))
        check("after maximize: TOPMOST", bool(ex & WS_EX_TOPMOST), hex(ex))
        check("after maximize: covers virtual screen", r == (vx, vy, vw, vh),
              f"{r} vs {(vx, vy, vw, vh)}")
        check("after maximize: no stale zoom state", not u.IsZoomed(hwnd))
        check("after maximize: force_fs_enabled persisted",
              read_fs() == "true", str(read_fs()))

    # --- Bonjour name -----------------------------------------------------
    name_line = None
    for _ in range(40):
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "advertised AirPlay name" in line:
                        name_line = line.strip()
        except OSError:
            pass
        if name_line:
            break
        time.sleep(0.2)

    computer = os.environ.get("COMPUTERNAME", "")
    expect = "windows_" + "".join(
        c if (c.isalnum() or c in "-_") else "_" for c in computer)
    ok = bool(name_line) and expect in name_line
    check("advertised name is windows_<ComputerName>", ok,
          f"{name_line} (expected {expect})")
finally:
    subprocess.run(["taskkill", "/F", "/IM", "uxplay-windows.exe"],
                   capture_output=True, text=True)
    time.sleep(0.4)
    if before is None:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, "force_fs_enabled")
        except OSError:
            pass
    else:
        write_fs(before)
    print("force_fs_enabled restored to:", read_fs())

failed = [r for r in results if not r[1]]
print(f"\n{len(results) - len(failed)}/{len(results)} checks passed")
if failed:
    for n, _, d in failed:
        print("  FAILED:", n, d)
sys.exit(1 if failed or not results else 0)
