"""Empirically probe GStreamer d3d11videosink window + stretch behaviour.

Run 1: force-aspect-ratio=false, resize window to a very wide rect -> picture must
       stretch (no black side bars).
Run 2: fullscreen=true fullscreen-toggle-mode=property -> inspect resulting window
       geometry/style vs the screen (does it cover the taskbar?).
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time

from PIL import ImageGrab

GST = r"C:\msys64\ucrt64\bin\gst-launch-1.0.exe"
user32 = ctypes.WinDLL("user32", use_last_error=True)

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200


def enum_windows(pid):
    found = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        p = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid and user32.IsWindowVisible(hwnd):
            n = user32.GetWindowTextLengthW(hwnd)
            b = ctypes.create_unicode_buffer(n + 1)
            user32.GetWindowTextW(hwnd, b, n + 1)
            cls = ctypes.create_unicode_buffer(256)
            user32.GetClassNameW(hwnd, cls, 256)
            r = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(r))
            style = user32.GetWindowLongW(hwnd, -16)
            ex = user32.GetWindowLongW(hwnd, -20)
            found.append(dict(hwnd=hwnd, title=b.value, cls=cls.value,
                              rect=(r.left, r.top, r.right, r.bottom),
                              style=style, ex=ex))
        return True

    user32.EnumWindows(cb, 0)
    return found


def run(label, pipeline, resize=None, shot=None):
    env = os.environ.copy()
    env["PATH"] = r"C:\msys64\ucrt64\bin;" + env.get("PATH", "")
    args = [GST] + pipeline
    p = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL,
                         stderr=subprocess.PIPE,
                         creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP)
    print(f"\n===== {label} =====")
    wins = []
    for _ in range(20):
        time.sleep(0.4)
        wins = enum_windows(p.pid)
        if wins:
            break
    if not wins:
        print("  no window; stderr:", (p.stderr.read() or b"")[:600])
        p.kill()
        return
    w = wins[0]
    print(f"  window: title={w['title']!r} class={w['cls']!r} rect={w['rect']}")
    print(f"  style=0x{w['style']:08x} exstyle=0x{w['ex']:08x}")

    if resize:
        user32.SetWindowPos(w["hwnd"], 0, resize[0], resize[1],
                            resize[2], resize[3], 0x0040)
        time.sleep(1.5)
        r = wt.RECT()
        user32.GetWindowRect(w["hwnd"], ctypes.byref(r))
        print(f"  after resize rect={(r.left, r.top, r.right, r.bottom)}")

    if shot:
        time.sleep(0.5)
        r = wt.RECT()
        user32.GetWindowRect(w["hwnd"], ctypes.byref(r))
        img = ImageGrab.grab(bbox=(r.left, r.top, r.right, r.bottom))
        img.save(shot)
        wpx, hpx = img.size
        mid = hpx // 2
        for x in (2, wpx // 2, wpx - 3):
            print(f"  pixel@({x},{mid}) = {img.getpixel((x, mid))}")

    p.kill()
    time.sleep(0.6)


if __name__ == "__main__":
    base = ["videotestsrc", "pattern=red", "!",
            "video/x-raw,width=640,height=480,framerate=30/1", "!"]

    run("force-aspect-ratio=false",
        base + ["d3d11videosink", "force-aspect-ratio=false"],
        resize=(60, 60, 1200, 300),
        shot=os.path.join(os.environ["TEMP"], "probe_stretch.png"))

    run("force-aspect-ratio default(true)",
        base + ["d3d11videosink"],
        resize=(60, 60, 1200, 300),
        shot=os.path.join(os.environ["TEMP"], "probe_letterbox.png"))

    run("fullscreen property",
        base + ["d3d11videosink", "force-aspect-ratio=false",
                "fullscreen=true", "fullscreen-toggle-mode=property"],
        shot=os.path.join(os.environ["TEMP"], "probe_fullscreen.png"))
