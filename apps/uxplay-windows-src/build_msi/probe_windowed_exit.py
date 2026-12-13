"""Verify the 5-click escape's window surgery is honoured by the real sink.

Runs a genuine GStreamer d3d11videosink pipeline in native fullscreen (the same
mode the receiver uses), then applies exactly the Win32 restore that
MainWindow::exitToWindowedMode() performs, and checks 3 s later that the window
is still a normal captioned window at 80% of the work area (i.e. the sink does
not bounce it back to fullscreen when it handles WM_SIZE).
"""
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import time

user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.SetProcessDPIAware()

GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_SYSMENU = 0x00080000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_EX_TOPMOST = 0x00000008
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
GA_ROOT = 2


def enum_windows(pid):
    out = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def cb(hwnd, _):
        p = wt.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value == pid:
            cls = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(hwnd, cls, 128)
            if "GST" in cls.value.upper() or "D3D" in cls.value.upper():
                out.append((hwnd, cls.value))
        return True

    user32.EnumWindows(cb, 0)
    return out


def info(hwnd):
    r = wt.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
    ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
    return {
        "rect": (r.left, r.top, r.right, r.bottom),
        "size": (r.right - r.left, r.bottom - r.top),
        "has_caption": bool(style & WS_CAPTION),
        "is_popup": bool(style & WS_POPUP),
        "topmost": bool(ex & WS_EX_TOPMOST),
        "visible": bool(user32.IsWindowVisible(hwnd)),
    }


def work_area():
    r = wt.RECT()
    user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0)  # SPI_GETWORKAREA
    return r


def main():
    gst = r"C:\msys64\ucrt64\bin\gst-launch-1.0.exe"
    if not os.path.exists(gst):
        print("MISSING", gst)
        return 1
    pipe = (
        "videotestsrc is-live=true pattern=smpte ! "
        "video/x-raw,width=640,height=480,framerate=30/1 ! "
        "d3d11videosink fullscreen-toggle-mode=property fullscreen=true"
    )
    proc = subprocess.Popen([gst, "-q"] + pipe.split(" "),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            creationflags=0x00000008)
    print("gst-launch pid", proc.pid)

    hwnd = None
    for _ in range(30):
        time.sleep(0.5)
        wins = enum_windows(proc.pid)
        if wins:
            hwnd = wins[0][0]
            break
    if not hwnd:
        print("FAIL: no GST window appeared")
        proc.kill()
        return 1
    hwnd = user32.GetAncestor(hwnd, GA_ROOT) or hwnd

    time.sleep(2.0)
    before = info(hwnd)
    print("fullscreen :", before)

    # --- exactly what exitToWindowedMode() does ---
    style = user32.GetWindowLongW(hwnd, GWL_STYLE) & 0xFFFFFFFF
    style &= ~WS_POPUP
    style |= WS_CAPTION | WS_THICKFRAME | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_VISIBLE
    user32.SetWindowLongW(hwnd, GWL_STYLE, style)
    ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & 0xFFFFFFFF
    user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex & ~WS_EX_TOPMOST)

    wa = work_area()
    ww, wh = wa.right - wa.left, wa.bottom - wa.top
    w, h = ww * 4 // 5, wh * 4 // 5
    x, y = wa.left + (ww - w) // 2, wa.top + (wh - h) // 2
    HWND_NOTOPMOST = wt.HWND(-2)
    user32.SetWindowPos(hwnd, HWND_NOTOPMOST, x, y, w, h,
                        SWP_FRAMECHANGED | SWP_SHOWWINDOW)

    time.sleep(3.0)
    after = info(hwnd)   # the sink has had 3 s / many WM_SIZE to bounce back
    print("windowed   :", after)

    ok = (after["has_caption"] and not after["is_popup"]
          and not after["topmost"] and after["visible"]
          and abs(after["size"][0] - w) <= 40 and abs(after["size"][1] - h) <= 40)
    print("VERDICT:", "PASS (sink honours the restore, no bounce-back)" if ok else "FAIL")
    proc.kill()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
