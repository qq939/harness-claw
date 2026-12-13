using System.Diagnostics;
using System.Text.Json;
using System.Windows.Forms;

namespace AirPlay.Tray;

/// <summary>
/// Settings mirrored to AirPlay/Services/DisplaySettings.cs.
/// The receiver reads display.json on every mirroring session.
/// </summary>
internal class DisplayConfig
{
    public string ScaleMode { get; set; } = "cover";
    public int Width { get; set; } = 0;
    public int Height { get; set; } = 0;
    public bool AlwaysOnTop { get; set; } = true;
}

internal static class Program
{
    private static NotifyIcon _tray;
    private static Process _receiver;
    private static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;
    private static readonly string SettingsPath = Path.Combine(Root, "display.json");
    private static readonly string LogDir = Path.Combine(Root, "logs");

    private static ToolStripMenuItem _statusItem;
    private static ToolStripMenuItem _toggleItem;
    private static readonly Dictionary<string, ToolStripMenuItem> ScaleItems = new();
    private static readonly Dictionary<string, ToolStripMenuItem> SizeItems = new();

    [STAThread]
    private static void Main()
    {
        ApplicationConfiguration.Initialize();
        Directory.CreateDirectory(LogDir);

        _tray = new NotifyIcon
        {
            Icon = SystemIcons.Application,
            Text = "AirPlay 全屏接收器",
            Visible = true,
            ContextMenuStrip = BuildMenu()
        };
        _tray.DoubleClick += (_, _) => ToggleReceiver();

        _tray.ContextMenuStrip.Opening += (_, _) => RefreshMenu();
        StartReceiver();
        _tray.ShowBalloonTip(4000, "AirPlay 全屏接收器",
            "已启动。iPhone：控制中心 → 屏幕镜像 → 选择本机名称。", ToolTipIcon.Info);

        Application.Run();
        StopReceiver();
        _tray.Visible = false;
        _tray.Dispose();
    }

    private static ContextMenuStrip BuildMenu()
    {
        var menu = new ContextMenuStrip();

        _statusItem = new ToolStripMenuItem("状态：启动中…") { Enabled = false };
        menu.Items.Add(_statusItem);
        menu.Items.Add(new ToolStripSeparator());

        _toggleItem = new ToolStripMenuItem("停止接收");
        _toggleItem.Click += (_, _) => ToggleReceiver();
        menu.Items.Add(_toggleItem);

        var scale = new ToolStripMenuItem("缩放模式");
        foreach (var (key, label) in new[]
                 {
                     ("cover", "等比裁剪铺满（推荐）"),
                     ("stretch", "拉伸铺满（不变形优先）"),
                     ("contain", "等比留黑边")
                 })
        {
            var item = new ToolStripMenuItem(label);
            item.Click += (_, _) => SetScale(key);
            ScaleItems[key] = item;
            scale.DropDownItems.Add(item);
        }
        menu.Items.Add(scale);

        var size = new ToolStripMenuItem("输出分辨率");
        foreach (var (key, label, w, h) in new[]
                 {
                     ("auto", "跟随屏幕（推荐）", 0, 0),
                     ("1080p", "1920 × 1080", 1920, 1080),
                     ("1440p", "2560 × 1440", 2560, 1440),
                     ("4k", "3840 × 2160", 3840, 2160)
                 })
        {
            var item = new ToolStripMenuItem(label);
            item.Tag = (w, h);
            item.Click += (_, _) => SetSize(w, h);
            SizeItems[key] = item;
            size.DropDownItems.Add(item);
        }
        menu.Items.Add(size);

        menu.Items.Add(new ToolStripSeparator());
        menu.Items.Add(new ToolStripMenuItem("打开显示配置"));
        menu.Items[menu.Items.Count - 1].Click += (_, _) => OpenFile(SettingsPath);
        menu.Items.Add(new ToolStripMenuItem("打开日志"));
        menu.Items[menu.Items.Count - 1].Click += (_, _) => OpenFile(Path.Combine(LogDir, "receiver.log"));
        menu.Items.Add(new ToolStripSeparator());

        var exit = new ToolStripMenuItem("退出");
        exit.Click += (_, _) =>
        {
            StopReceiver();
            _tray.Visible = false;
            Application.Exit();
        };
        menu.Items.Add(exit);

        return menu;
    }

    private static DisplayConfig Load() => File.Exists(SettingsPath)
        ? JsonSerializer.Deserialize<DisplayConfig>(File.ReadAllText(SettingsPath)) ?? new DisplayConfig()
        : new DisplayConfig();

    private static void Save(DisplayConfig cfg) =>
        File.WriteAllText(SettingsPath, JsonSerializer.Serialize(cfg, new JsonSerializerOptions { WriteIndented = true }));

    private static void SetScale(string mode)
    {
        var cfg = Load();
        cfg.ScaleMode = mode;
        Save(cfg);
        ShowBalloon($"缩放模式：{mode}");
    }

    private static void SetSize(int width, int height)
    {
        var cfg = Load();
        cfg.Width = width;
        cfg.Height = height;
        Save(cfg);
        ShowBalloon(width == 0 ? "输出分辨率：跟随屏幕" : $"输出分辨率：{width}×{height}");
    }

    private static void RefreshMenu()
    {
        var alive = _receiver != null && !_receiver.HasExited;
        _statusItem.Text = alive ? $"状态：接收中 (PID {_receiver.Id})" : "状态：未运行";
        _toggleItem.Text = alive ? "停止接收" : "启动接收";

        var cfg = Load();
        foreach (var (key, item) in ScaleItems) item.Checked = cfg.ScaleMode == key;
        var sizeKey = cfg.Width == 0 && cfg.Height == 0 ? "auto"
            : cfg.Width == 1920 ? "1080p" : cfg.Width == 2560 ? "1440p" : cfg.Width == 3840 ? "4k" : "auto";
        foreach (var (key, item) in SizeItems) item.Checked = key == sizeKey;
    }

    private static void ToggleReceiver()
    {
        if (_receiver != null && !_receiver.HasExited) StopReceiver();
        else StartReceiver();
        RefreshMenu();
    }

    private static void StartReceiver()
    {
        var exe = Path.Combine(Root, "AirPlay.exe");
        if (!File.Exists(exe))
        {
            ShowBalloon("找不到 AirPlay.exe，请把托盘程序放到发布目录里。");
            return;
        }

        var psi = new ProcessStartInfo
        {
            FileName = exe,
            WorkingDirectory = Root,
            UseShellExecute = false,
            CreateNoWindow = true,
            WindowStyle = ProcessWindowStyle.Hidden,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };

        _receiver = new Process { StartInfo = psi, EnableRaisingEvents = true };
        _receiver.OutputDataReceived += (_, e) => Log(e.Data);
        _receiver.ErrorDataReceived += (_, e) => Log(e.Data);
        _receiver.Exited += (_, _) => Log("receiver exited, code=" + _receiver.ExitCode);
        try
        {
            _receiver.Start();
            _receiver.BeginOutputReadLine();
            _receiver.BeginErrorReadLine();
            ShowBalloon("接收器已启动");
        }
        catch (Exception ex)
        {
            Log("start failed: " + ex.Message);
            ShowBalloon("启动失败：" + ex.Message);
        }
    }

    private static void StopReceiver()
    {
        if (_receiver == null) return;
        try
        {
            if (!_receiver.HasExited) _receiver.Kill(true);
            _receiver.WaitForExit(3000);
        }
        catch (Exception ex) { Log("stop failed: " + ex.Message); }
        finally { _receiver.Dispose(); _receiver = null; }
    }

    private static void Log(string line)
    {
        if (string.IsNullOrWhiteSpace(line)) return;
        try { File.AppendAllText(Path.Combine(LogDir, "receiver.log"), DateTime.Now.ToString("HH:mm:ss ") + line + Environment.NewLine); }
        catch { }
    }

    private static void OpenFile(string path)
    {
        try
        {
            if (!File.Exists(path)) File.WriteAllText(path, "");
            Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });
        }
        catch (Exception ex) { ShowBalloon("打开失败：" + ex.Message); }
    }

    private static void ShowBalloon(string text) =>
        _tray?.ShowBalloonTip(2500, "AirPlay 全屏接收器", text, ToolTipIcon.Info);
}
