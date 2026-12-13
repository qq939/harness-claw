#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Refresh the shipped readme and re-zip the existing portable folder in place.

The folder itself is live (the Bonjour service points into it and its
mDNSResponder.exe is in use), so it must not be deleted/recreated here — only
uxplay-windows.exe is swapped in by hand and the archive is rebuilt.
"""
import shutil
import zipfile
from pathlib import Path

PORTABLE = Path(r"c:\Users\qq939\Desktop\AirPlayReceiver-Portable-v7")
ZIP = Path(r"c:\Users\qq939\Desktop\AirPlayReceiver-Portable-v7.zip")
MIRROR = Path(r"c:\Users\qq939\Downloads\hermitclaw\apps\uxplay-windows-src\build_msi") / ZIP.name

readme_text = """AirPlay 全屏接收器 - 免安装版
==========================================

1. 双击 uxplay-windows.exe。窗口和托盘图标会立即出现。
2. 首次运行会弹一次 UAC（点“是”即可），用来安装 AirPlay 设备发现所需的 Bonjour 服务；之后不再弹。
   如果点了“否”，设备将搜不到这台电脑，重启程序并允许即可。
3. iPhone：控制中心 -> 屏幕投射 -> 选择窗口里 “Advertised as” 显示的名字（windows_电脑名称，
   例如 windows_GPU）。画面会强制拉伸铺满全屏（不留黑边），并盖住标题栏与任务栏。
   接多台显示器时：全屏只占一块屏（默认是视频窗口所在那块，或用连点手势选屏），不会横跨两块屏。
4. 窗口 / 全屏切换（新）：鼠标移到屏幕右上角，快速连点 5 下 —— 全屏时变成带标题栏的普通窗口；
   在窗口模式下再连点 5 下，回到拉伸全屏（覆盖标题栏与任务栏）。
   双屏时“哪块屏的右上角”被连点，就全屏到哪块屏。
5. 窗口模式下可以任意拖动边框改变宽高比，画面会自动拉伸填满窗口，不留黑边。
   这里的“最大化”就是普通最大化，要真正的全屏请用第 4 条的连点手势。
6. 托盘右键可勾选 “Fullscreen (stretch, covers taskbar)” 直接切全屏，Quit 完全退出。

无需安装到 Program Files，整个目录可以随意搬动。如果搬动后设备又搜不到，重启一次程序会自动修复服务路径（可能再弹一次 UAC）。

常见问题：iPhone 列表里能看到名字，但一点投屏就立刻失败。
    这几乎都是设备被广播到了错误的网卡地址（例如装了 Tailscale / VPN / Hyper-V 虚拟网卡，
    系统把 169.254.x.x 这类不可达地址播了出去）。本版本启动时会自动挑选“有真实局域网地址”
    的那块网卡来广播，不会再出现这种情况。若仍失败，请确认电脑和 iPhone 在同一网段，
    并且没有被 Windows 防火墙拦掉（首次投屏时如弹出防火墙询问，请允许专用网络）。
"""

readme = PORTABLE / "使用说明.txt"
readme.write_text(readme_text, encoding="utf-8-sig")
print("[1] readme updated")

if ZIP.exists():
    ZIP.unlink()
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
    for f in sorted(PORTABLE.rglob("*")):
        if f.is_file():
            z.write(f, f.relative_to(PORTABLE.parent))
shutil.copy2(ZIP, MIRROR)
print(f"[2] {ZIP.name}: {ZIP.stat().st_size / 1024 / 1024:.1f} MB "
      f"({sum(1 for _ in PORTABLE.rglob('*') if _.is_file())} files)")
