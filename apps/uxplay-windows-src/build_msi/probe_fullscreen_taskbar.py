"""Verify that a WS_POPUP + TOPMOST video window really covers the taskbar.

1. start d3d11videosink in native fullscreen (covers full screen, exstyle=0)
2. take a FULL-SCREEN grab -> is the taskbar still painted on top?
3. apply the app's enforcement (WS_POPUP + HWND_TOPMOST + virtual screen)
4. take another full-screen grab -> taskbar covered?
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import time

from PIL import ImageGrab

GST = r"C:\msys64\ucrt64\bin\gst-launch-1.0.exe"
u = ctypes.WinDLL("user32", use_last_error=True)
SW, SH = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
print("screen", SW, SH)

tb = u.FindWindowW("Shell_TrayWnd", None)
tr = wt.RECT()
u.GetWindowRect(tb, ctypes.byref(tr))
print("taskbar", (tr.left, tr.top, tr.right, tr.bottom))
probe_pts = [(80, tr.bottom - 8), (SW // 2, tr.bottom - 8)]


def sample(png, label):
    img = ImageGrab.grab(bbox=(0, 0, SW, SH))
    img.save(os.path.join(os.environ["TEMP"], png))
    print(f"  [{label}] size={img.size}")
    for p in probe_pts:
        print(f"    pixel{p} = {img.getpixel(p)}")
    return img


def enum(pid):
    out = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        p = wt.DWORD()
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and u.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(hwnd, cls, 256)
            r = wt.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            out.append((hwnd, cls.value, (r.left, r.top, r.right, r.bottom),
                        u.GetWindowLongW(hwnd, -20)))
        return True

    u.EnumWindows(cb, 0)
    return out


env = os.environ.copy()
env["PATH"] = r"C:\msys64\ucrt64\bin;" + env.get("PATH", "")
p = subprocess.Popen(
    [GST, "videotestsrc", "pattern=red", "!",
     "video/x-raw,width=640,height=480,framerate=30/1", "!",
     "d3d11videosink", "force-aspect-ratio=false",
     "fullscreen=true", "fullscreen-toggle-mode=property"],
    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    creationflags=0x08 | 0x200)

for _ in range(20):
    time.sleep(0.4)
    wins = enum(p.pid)
    if wins:
        break
hwnd, cls, rect, ex = wins[0]
print("window", cls, rect, "exstyle=0x%08x" % ex)
time.sleep(1.0)
sample("fs_native.png", "native fullscreen")

# ---- apply the app's enforcement ----
GWLP = u.SetWindowLongPtrW if hasattr(u, "SetWindowLongPtrW") else u.SetWindowLongW
style = u.GetWindowLongW(hwnd, -16)
new = style & ~(0x00C00000 | 0x00040000 | 0x00080000 | 0x00020000 | 0x00010000 | 0x00800000)
new |= 0x80000000 | 0x10000000  # WS_POPUP | WS_VISIBLE
u.SetWindowLongW(hwnd, -16, new)
exs = u.GetWindowLongW(hwnd, -20)
u.SetWindowLongW(hwnd, -20, exs | 0x00000008)  # WS_EX_TOPMOST
u.SetWindowPos(hwnd, -1, 0, 0, SW, SH, 0x0020 | 0x0040 | 0x0010)  # FRAMECHANGED|SHOWWINDOW|NOACTIVATE
time.sleep(1.2)
r2 = wt.RECT()
u.GetWindowRect(hwnd, ctypes.byref(r2))
print("after enforce rect", (r2.left, r2.top, r2.right, r2.bottom),
      "style=0x%08x" % u.GetWindowLongW(hwnd, -16),
      "ex=0x%08x" % u.GetWindowLongW(hwnd, -20))
sample("fs_enforced.png", "enforced topmost")

p.kill()
