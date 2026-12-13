"""Does the sink's own native fullscreen break free resizing in windowed mode?

Reproduces the app's real pipeline (incl. fullscreen-toggle-mode=property
fullscreen=true), then shrinks the HWND with SetWindowPos and screenshots the
window: stretched-to-window / letterboxed / clipped.
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import time

from PIL import ImageGrab

u = ctypes.WinDLL("user32")
u.SetProcessDPIAware()
GST = r"C:\msys64\ucrt64\bin\gst-launch-1.0.exe"
env = os.environ.copy()
env["PATH"] = r"C:\msys64\ucrt64\bin;" + env.get("PATH", "")

SINK = ("d3d11videosink fullscreen-toggle-mode=property fullscreen=true "
        "force-aspect-ratio=false")
p = subprocess.Popen([GST, "-q", "videotestsrc", "pattern=smpte", "!",
                      "video/x-raw,width=1280,height=720", "!", SINK],
                     env=env, creationflags=0x08)
time.sleep(4)


def find(pid):
    out = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(h, _):
        q = wt.DWORD()
        u.GetWindowThreadProcessId(h, ctypes.byref(q))
        if q.value == pid and u.IsWindowVisible(h):
            c = ctypes.create_unicode_buffer(128)
            u.GetClassNameW(h, c, 128)
            if "GST" in c.value.upper():
                out.append(h)
        return True

    u.EnumWindows(cb, 0)
    return out[0] if out else None


h = find(p.pid)
print("hwnd", h)
for tag in ("native-fullscreen", "after shrink", "after second shrink"):
    if tag != "native-fullscreen":
        w, hh = (700, 420) if tag == "after shrink" else (1000, 300)
        u.SetWindowPos(h, 0, 60, 60, w, hh, 0x0004 | 0x0010 | 0x0040)
        time.sleep(2.5)
    r = wt.RECT()
    u.GetWindowRect(h, ctypes.byref(r))
    full = ImageGrab.grab()
    box = (max(r.left, 0), max(r.top, 0),
           min(r.right, full.size[0]), min(r.bottom, full.size[1]))
    img = full.crop(box)
    w2, h2 = img.size
    if w2 < 8 or h2 < 8:
        print(tag, "grab too small", img.size)
        continue
    pts = [(w2 // 2, 4), (4, h2 // 2), (w2 // 2, h2 // 2),
           (w2 - 4, h2 // 2), (w2 // 2, h2 - 4)]
    cols = [img.getpixel(pt) for pt in pts]
    black = sum(1 for c in cols if sum(c[:3]) < 40)
    print(f"{tag}: rect={r.left},{r.top},{r.right - r.left},{r.bottom - r.top} "
          f"cols={cols} black={black}")
p.kill()
