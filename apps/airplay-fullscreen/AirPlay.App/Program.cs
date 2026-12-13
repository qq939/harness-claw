using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;

namespace AirPlay.App;

internal class DisplayConfig
{
    public string ScaleMode { get; set; } = "cover";
    public int Width { get; set; } = 0;
    public int Height { get; set; } = 0;
    public bool AlwaysOnTop { get; set; } = false;
}

internal static class Program
{
    [STAThread]
    private static void Main()
    {
        ApplicationConfiguration.Initialize();
        Application.Run(new MainForm());
    }
}

internal sealed class MainForm : Form
{
    private static readonly string Root = AppDomain.CurrentDomain.BaseDirectory;
    private static readonly string SettingsPath = Path.Combine(Root, "display.json");
    private static readonly string LogDir = Path.Combine(Root, "logs");

    private readonly Panel _screen = new() { BackColor = Color.Black, Dock = DockStyle.Fill };
    private readonly MenuStrip _menu = new();
    private readonly StatusStrip _status = new();
    private readonly ToolStripStatusLabel _statusLabel = new();
    private readonly System.Windows.Forms.Timer _embedTimer = new() { Interval = 400 };
    private readonly NotifyIcon _tray = new();

    private Process _receiver;
    private IntPtr _embeddedHwnd = IntPtr.Zero;
    private bool _closing;
    private Rectangle _normalBounds;
    private FormWindowState _normalState;
    private bool _fullscreen;

    public MainForm()
    {
        Text = "AirPlay 投屏接收器";
        BackColor = Color.Black;
        ForeColor = Color.White;
        StartPosition = FormStartPosition.CenterScreen;
        MinimumSize = new Size(480, 320);
        ApplyDefaultSize();

        Controls.Add(_screen);   // 无投屏时保持纯黑，不加任何占位文字

        BuildMenu();
        Controls.Add(_menu);
        Controls.Add(_status);
        _status.Items.Add(_statusLabel);
        _statusLabel.Text = "接收器启动中…";

        _embedTimer.Tick += (_, _) => TryEmbedPlayer();
        _embedTimer.Start();

        _tray.Icon = SystemIcons.Application;
        _tray.Text = "AirPlay 投屏接收器";
        _tray.Visible = true;
        _tray.DoubleClick += (_, _) => { Show(); WindowState = FormWindowState.Normal; };

        Resize += (_, _) => PositionEmbedded();
        FormClosing += MainForm_FormClosing;
        Shown += (_, _) => { StartReceiver(); SetStatus("就绪，等待投屏"); };
    }

    private void ApplyDefaultSize()
    {
        var cfg = LoadConfig();
        if (cfg.Width > 0 && cfg.Height > 0)
        {
            // 目标分辨率很大时，窗口按 50% 缩放显示，避免直接铺满整屏。
            Size = new Size(Math.Max(640, cfg.Width / 2), Math.Max(400, cfg.Height / 2));
        }
        else
        {
            Size = new Size(1280, 800);
        }
    }

    private void BuildMenu()
    {
        var file = new ToolStripMenuItem("接收器");
        file.DropDownItems.Add(MenuItem("启动/重启", () => StartReceiver()));
        file.DropDownItems.Add(MenuItem("停止", () => StopReceiver()));
        file.DropDownItems.Add(new ToolStripSeparator());
        file.DropDownItems.Add(MenuItem("退出", Close));
        _menu.Items.Add(file);

        var view = new ToolStripMenuItem("画面");
        view.DropDownItems.Add(MenuItem("切换全屏 (F11)", ToggleFullscreen));
        view.DropDownItems.Add(MenuItem("适应窗口", () => { _fullscreen = false; RestoreWindow(); }));
        _menu.Items.Add(view);

        var scale = new ToolStripMenuItem("缩放模式");
        foreach (var (key, label) in new[]
                 {
                     ("cover", "等比裁剪铺满（推荐）"),
                     ("stretch", "拉伸铺满"),
                     ("contain", "等比留黑边")
                 })
            scale.DropDownItems.Add(MenuItem(label, () => SetScale(key)));
        _menu.Items.Add(scale);

        var size = new ToolStripMenuItem("输出分辨率");
        foreach (var (label, w, h) in new[]
                 {
                     ("跟随屏幕（推荐）", 0, 0),
                     ("1920 × 1080", 1920, 1080),
                     ("2560 × 1440", 2560, 1440),
                     ("3840 × 2160", 3840, 2160)
                 })
            size.DropDownItems.Add(MenuItem(label, () => SetSize(w, h)));
        _menu.Items.Add(size);

        var help = new ToolStripMenuItem("帮助");
        help.DropDownItems.Add(MenuItem("打开显示配置", () => OpenFile(SettingsPath)));
        help.DropDownItems.Add(MenuItem("打开日志", () => OpenFile(Path.Combine(LogDir, "receiver.log"))));
        _menu.Items.Add(help);
    }

    private static ToolStripMenuItem MenuItem(string text, Action action)
    {
        var item = new ToolStripMenuItem(text);
        item.Click += (_, _) => { try { action(); } catch (Exception ex) { Log("menu error: " + ex.Message); } };
        return item;
    }

    private void ToggleFullscreen()
    {
        if (_fullscreen)
        {
            _fullscreen = false;
            RestoreWindow();
        }
        else
        {
            _normalBounds = Bounds;
            _normalState = WindowState;
            _fullscreen = true;
            FormBorderStyle = FormBorderStyle.None;
            WindowState = FormWindowState.Normal;
            Bounds = Screen.FromHandle(Handle).Bounds;
            TopMost = true;
        }
        PositionEmbedded();
    }

    private void RestoreWindow()
    {
        TopMost = false;
        FormBorderStyle = FormBorderStyle.Sizable;
        WindowState = _normalState;
        Bounds = _normalBounds;
        PositionEmbedded();
    }

    private static DisplayConfig LoadConfig() => File.Exists(SettingsPath)
        ? JsonSerializer.Deserialize<DisplayConfig>(File.ReadAllText(SettingsPath)) ?? new DisplayConfig()
        : new DisplayConfig();

    private static void SetScale(string mode)
    {
        var cfg = LoadConfig(); cfg.ScaleMode = mode; Save(cfg);
    }

    private static void SetSize(int w, int h)
    {
        var cfg = LoadConfig(); cfg.Width = w; cfg.Height = h; Save(cfg);
    }

    private static void Save(DisplayConfig cfg) =>
        File.WriteAllText(SettingsPath, JsonSerializer.Serialize(cfg, new JsonSerializerOptions { WriteIndented = true }));

    private void StartReceiver()
    {
        StopReceiver();
        Directory.CreateDirectory(LogDir);
        var exe = Path.Combine(Root, "AirPlay.exe");
        if (!File.Exists(exe)) { SetStatus("找不到 AirPlay.exe"); return; }

        var psi = new ProcessStartInfo
        {
            FileName = exe,
            WorkingDirectory = Root,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        _receiver = new Process { StartInfo = psi, EnableRaisingEvents = true };
        _receiver.OutputDataReceived += (_, e) => Log(e.Data);
        _receiver.ErrorDataReceived += (_, e) => Log(e.Data);
        _receiver.Exited += (_, _) =>
        {
            if (!_closing) BeginInvoke(() => SetStatus("接收器意外退出，可点『启动/重启』"));
        };
        try
        {
            _receiver.Start();
            _receiver.BeginOutputReadLine();
            _receiver.BeginErrorReadLine();
            SetStatus("接收器已启动，等待投屏");
        }
        catch (Exception ex) { SetStatus("启动失败：" + ex.Message); Log("start failed: " + ex.Message); }
    }

    private void StopReceiver()
    {
        KillPlayers();
        if (_receiver == null) return;
        try
        {
            if (!_receiver.HasExited) { _receiver.Kill(true); _receiver.WaitForExit(3000); }
        }
        catch (Exception ex) { Log("stop failed: " + ex.Message); }
        finally { _receiver.Dispose(); _receiver = null; }
    }

    private static void KillPlayers()
    {
        foreach (var p in Process.GetProcessesByName("ffplay"))
        {
            try { p.Kill(true); p.WaitForExit(2000); }
            catch { }
        }
    }

    private void TryEmbedPlayer()
    {
        var player = Process.GetProcessesByName("ffplay")
            .FirstOrDefault(p => p.MainWindowHandle != IntPtr.Zero);
        if (player == null)
        {
            if (_embeddedHwnd != IntPtr.Zero) { _embeddedHwnd = IntPtr.Zero; SetStatus("等待投屏"); }
            return;
        }

        var hwnd = player.MainWindowHandle;
        if (hwnd != _embeddedHwnd)
        {
            _embeddedHwnd = hwnd;
            Native.SetParent(hwnd, _screen.Handle);
            var style = Native.GetWindowLong(hwnd, Native.GWL_STYLE);
            style &= ~(Native.WS_CAPTION | Native.WS_THICKFRAME | Native.WS_BORDER | Native.WS_SYSMENU);
            Native.SetWindowLong(hwnd, Native.GWL_STYLE, style);
            SetStatus("投屏中");
        }
        PositionEmbedded();
    }

    private void PositionEmbedded()
    {
        if (_embeddedHwnd == IntPtr.Zero) return;
        var r = _screen.ClientRectangle;
        Native.MoveWindow(_embeddedHwnd, r.X, r.Y, r.Width, r.Height, true);
    }

    private void SetStatus(string text)
    {
        if (!IsHandleCreated || IsDisposed) return;
        try { BeginInvoke(() => _statusLabel.Text = text + "  ·  " + DateTime.Now.ToString("HH:mm:ss")); }
        catch { }
    }

    private void MainForm_FormClosing(object sender, FormClosingEventArgs e)
    {
        _closing = true;
        _embedTimer.Stop();
        StopReceiver();
        _tray.Visible = false;
        _tray.Dispose();
    }

    protected override bool ProcessCmdKey(ref Message msg, Keys keyData)
    {
        if (keyData == Keys.F11) { ToggleFullscreen(); return true; }
        return base.ProcessCmdKey(ref msg, keyData);
    }

    private static void OpenFile(string path)
    {
        try
        {
            if (!File.Exists(path)) File.WriteAllText(path, "");
            Process.Start(new ProcessStartInfo(path) { UseShellExecute = true });
        }
        catch (Exception ex) { Log("open failed: " + ex.Message); }
    }

    private static void Log(string line)
    {
        if (string.IsNullOrWhiteSpace(line)) return;
        try
        {
            Directory.CreateDirectory(LogDir);
            File.AppendAllText(Path.Combine(LogDir, "receiver.log"),
                DateTime.Now.ToString("HH:mm:ss ") + line + Environment.NewLine);
        }
        catch { }
    }

    private static class Native
    {
        public const int GWL_STYLE = -16;
        public const long WS_CAPTION = 0x00C00000L;
        public const long WS_THICKFRAME = 0x00040000L;
        public const long WS_BORDER = 0x00800000L;
        public const long WS_SYSMENU = 0x00080000L;

        [DllImport("user32.dll")] public static extern IntPtr SetParent(IntPtr hWndChild, IntPtr hWndNewParent);
        [DllImport("user32.dll")] public static extern bool MoveWindow(IntPtr hWnd, int x, int y, int w, int h, bool repaint);
        [DllImport("user32.dll", EntryPoint = "GetWindowLongPtr", SetLastError = true)]
        private static extern IntPtr GetWindowLongPtr64(IntPtr hWnd, int nIndex);
        [DllImport("user32.dll", EntryPoint = "GetWindowLong", SetLastError = true)]
        private static extern int GetWindowLong32(IntPtr hWnd, int nIndex);
        [DllImport("user32.dll", EntryPoint = "SetWindowLongPtr", SetLastError = true)]
        private static extern IntPtr SetWindowLongPtr64(IntPtr hWnd, int nIndex, IntPtr dwNewLong);
        [DllImport("user32.dll", EntryPoint = "SetWindowLong", SetLastError = true)]
        private static extern int SetWindowLong32(IntPtr hWnd, int nIndex, int dwNewLong);

        public static long GetWindowLong(IntPtr hWnd, int nIndex) => IntPtr.Size == 8
            ? GetWindowLongPtr64(hWnd, nIndex).ToInt64() : GetWindowLong32(hWnd, nIndex);

        public static void SetWindowLong(IntPtr hWnd, int nIndex, long value)
        {
            if (IntPtr.Size == 8) SetWindowLongPtr64(hWnd, nIndex, new IntPtr(value));
            else SetWindowLong32(hWnd, nIndex, (int)value);
        }
    }
}
