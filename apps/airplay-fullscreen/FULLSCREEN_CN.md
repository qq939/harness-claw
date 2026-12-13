# AirPlay 全屏接收器（Windows）

把这台电脑变成 AirPlay 接收端，iPhone / iPad 投屏后画面**铺满全屏**，没有黑边、没有标题栏。

## 使用

**推荐**：双击桌面上的 `AirPlay全屏接收器.exe`（单文件，114 MB，自带 .NET 运行时）。
打开后是一个**黑色窗口**（带标题栏，可最小化/最大化/关闭；F11 切换无边框全屏），
没有投屏时保持纯黑。首次运行把运行时解压到 `%LOCALAPPDATA%\AirPlayFullscreen`，
之后复用缓存；重复双击不会启动多个实例。

投屏时，iPhone 画面会嵌入到这个黑色窗口里，窗口缩放时画面跟随。

也可以双击 `publish/start.bat`（需同目录文件齐全，且机器装有 .NET 8）。

iPhone：控制中心 → 屏幕镜像 → 选择 **YMZS-AirPlay2-Win**。

托盘右键菜单：

| 菜单 | 作用 |
|---|---|
| 停止/启动接收 | 控制接收器 |
| 缩放模式 | 等比裁剪铺满（推荐）/ 拉伸铺满 / 等比留黑边 |
| 输出分辨率 | 跟随屏幕（推荐）/ 1080p / 1440p / 4K |
| 打开显示配置 | 直接编辑 `display.json` |
| 打开日志 | 查看 `logs/receiver.log` |

改完配置后，断开并重新投屏即可生效（每个镜像会话启动时读取配置）。

## 原理

基于开源 `Airplay2OnWindows`（.NET 8）改造：

```
iPhone --AirPlay--> AirPlay.exe --H.264--> \\.\pipe\AirPlayVideo --> ffplay 全屏渲染
                         |--AAC-ELD--> NAudio 系统音频输出
```

改动的文件：

- `AirPlay/Services/DisplaySettings.cs`：缩放模式、目标分辨率、置顶配置
- `AirPlay/Services/VideoOutputService.cs`：ffplay 参数改为 `-fs -noborder` + 缩放滤镜
- `AirPlay.App/`：主窗口 app（黑色窗口、菜单、F11 全屏），启动隐藏接收器，把 ffplay 窗口 SetParent 嵌入并随窗口缩放
- `AirPlay.Tray/`：早期托盘 app（已被 AirPlay.App 取代，保留源码）
- `AirPlay.Launcher/`：单文件启动器，内嵌压缩运行时，负责解压到用户目录并拉起主窗口（保留用户改过的 `display.json`）

滤镜链示例（`cover`，目标 1920×1080）：

```
setpts=0,scale=1920:1080:force_original_aspect_ratio=increase,crop=1920:1080
```

`setpts=0` 保持低延迟；`cover` 等比放大后裁剪溢出部分，既不拉伸变形也没有黑边。
`stretch` 直接拉伸到目标尺寸；`contain` 等比缩放后补黑边。

## 从源码重建

前置条件：.NET 8 SDK。仓库自带 `runtime/bin/ffplay.exe`（gyan.dev FFmpeg essentials 9.1）。

```bash
dotnet publish AirPlay/AirPlay.csproj -c Release -o publish
dotnet publish AirPlay.Tray/AirPlay.Tray.csproj -c Release -o publish
cp runtime/bin/ffplay.exe publish/
cp AirPlay/appsettings_win.json publish/

# 重新生成桌面单文件 exe
python - <<'PY'
import zipfile, os
with zipfile.ZipFile('AirPlayFullscreen.bundle','w',zipfile.ZIP_DEFLATED,compresslevel=6) as z:
    for root,_,files in os.walk('publish'):
        for f in files:
            if f.endswith('.pdb'): continue
            p=os.path.join(root,f); z.write(p,os.path.relpath(p,'publish'))
PY
dotnet publish AirPlay.Launcher/AirPlay.Launcher.csproj -c Release -o single-exe
copy single-exe\AirPlay全屏接收器.exe %USERPROFILE%\Desktop\
```

## 注意事项

- 手机和电脑必须在同一局域网。程序会列出本机所有网卡，多网卡环境（WSL / Tailscale）可能需要关闭无关网卡。
- ffplay 全屏时鼠标移到屏幕边缘会短暂显示控制条，移开后自动消失。
- 镜像分辨率由 iPhone 端决定；“输出分辨率”控制电脑上的渲染尺寸，不会改变手机推流码率。
- 改设备名：编辑 `publish/appsettings_win.json` 的 `AirPlayReceiver.Instance`。
- ffplay 必须留在发布目录，不能单独删除。
