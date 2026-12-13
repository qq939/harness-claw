# 这是 uxplay-windows 的修改版（Fork）

本项目**不是原创软件**，而是以下开源项目的修改版本，全部版权归原作者所有。

## 上游来源

| 关系 | 项目 | 地址 | 许可证 |
| --- | --- | --- | --- |
| 直接 fork 自 | **uxplay-windows** (作者 leapbtw) | https://github.com/leapbtw/uxplay-windows | GPL-3.0 |
| 再上游 | **UxPlay** (作者 FDH2) | https://github.com/FDH2/UxPlay | GPL-3.0 |

`uxplay-windows` 把 `UxPlay`（AirPlay 接收端的核心实现）封装成 Windows 桌面程序；
本仓库在 `uxplay-windows` 的基础上只做了下面列出的有限改动，没有重新实现 AirPlay 协议。

## 本 fork 的改动

1. **强制拉伸全屏**：不再使用 GStreamer 自带的 `-fs`，改为在视频 HWND 上做 Win32 处理
   ——去掉标题栏/边框（`WS_POPUP`）、`HWND_TOPMOST`、铺满**单块显示器**，画面
   `force-aspect-ratio=false` 直接拉伸到窗口分辨率（不留黑边），并覆盖上方的标题栏与下方的任务栏。
   多显示器时只占一块屏（原先用 `SM_*VIRTUALSCREEN` 会横跨两块屏）。
2. **鼠标手势双向切换**：鼠标在屏幕右上角 1.2 秒内连点 5 下 —— 全屏时切回带标题栏的普通窗口，
   窗口模式下再连点 5 下切回拉伸全屏；双屏时全屏到“被连点的那块屏”。
3. **窗口模式自由宽高比**：带标题栏的普通窗口可任意拖动边框改变宽高比，
   画面 `force-aspect-ratio=false` 自动拉伸填满，不留黑边。
4. **设备名固定为 `windows_<电脑名称>`**：局域网/iPhone 投屏列表里能直接认出是哪台电脑
   （原来跟随主机名或随机名）。
5. **引擎崩溃修复**：libuxplay 内嵌模式下 `cleanup()` 不再调用 `exit(0)`，
   避免宿主进程在 14~60 秒后静默退出；注册失败不再触发重启死循环。
6. **免安装打包**：`build_msi/build_portable.py` 输出便携目录（无需安装、可整目录搬动），
   首次运行自动安装 Bonjour 服务以保证 iPhone 能发现本机。

## 许可证

本修改版同样遵循 **GPL-3.0**（见 `src/LICENSE.rtf` 与上游仓库）。
分发本程序的二进制时，须同时提供对应源代码与本来源声明。
