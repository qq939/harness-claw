import ctypes, ctypes.wintypes as wt, os, subprocess, time
from PIL import ImageGrab

u = ctypes.WinDLL("user32")
u.SetProcessDPIAware()
GST = r"C:\msys64\ucrt64\bin\gst-launch-1.0.exe"
env = os.environ.copy()
env["PATH"] = r"C:\msys64\ucrt64\bin;" + env.get("PATH", "")
p = subprocess.Popen([GST, "-q", "videotestsrc", "pattern=smpte", "!",
                      "video/x-raw,width=1280,height=720", "!",
                      "d3d11videosink", "force-aspect-ratio=false"],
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
r = wt.RECT()
u.GetWindowRect(h, ctypes.byref(r))
print("initial", r.left, r.top, r.right - r.left, r.bottom - r.top)
u.SetWindowPos(h, 0, 100, 100, 420, 900, 0x0004 | 0x0010 | 0x0040)
time.sleep(2)
r2 = wt.RECT()
u.GetWindowRect(h, ctypes.byref(r2))
print("after resize request 420x900 ->", r2.right - r2.left, r2.bottom - r2.top)
full = ImageGrab.grab()
print("full screen", full.size)
box = (max(r2.left, 0), max(r2.top, 0), min(r2.right, full.size[0]), min(r2.bottom, full.size[1]))
img = full.crop(box)
print("grab size", img.size)
w, h2 = img.size
sig = [img.getpixel((w // 2, 4)), img.getpixel((4, h2 // 2)),
       img.getpixel((w // 2, h2 // 2)), img.getpixel((w - 4, h2 // 2)),
       img.getpixel((w // 2, h2 - 4))]
print("samples top/mid-l/mid/mid-r/bottom:", sig)
print("black-ish samples:", sum(1 for px in sig if sum(px[:3]) < 30))
p.kill()
