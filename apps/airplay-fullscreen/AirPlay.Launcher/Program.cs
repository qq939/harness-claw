using System.Diagnostics;
using System.IO.Compression;
using System.Reflection;
using System.Security.Cryptography;
using System.Windows.Forms;

namespace AirPlay.Launcher;

internal static class Program
{
    private const string ResourceName = "AirPlayFullscreen.bundle";
    private static readonly string InstallDir = Path.Combine(
        Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "AirPlayFullscreen");
    private static readonly string VersionFile = Path.Combine(InstallDir, ".version");
    private static readonly string TrayExe = Path.Combine(InstallDir, "AirPlay.App.exe");

    [STAThread]
    private static void Main()
    {
        ApplicationConfiguration.Initialize();

        // 已有一个主窗口实例在跑：直接退出，避免堆叠多个窗口/接收器。
        if (Process.GetProcessesByName("AirPlay.App").Length > 0) return;

        try
        {
            EnsureInstalled();
            Process.Start(new ProcessStartInfo(TrayExe)
            {
                WorkingDirectory = InstallDir,
                UseShellExecute = true
            });
        }
        catch (Exception ex)
        {
            MessageBox.Show("启动失败：" + ex.Message, "AirPlay 全屏接收器",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
    }

    private static void EnsureInstalled()
    {
        var asm = Assembly.GetExecutingAssembly();
        using var res = asm.GetManifestResourceStream(ResourceName);
        if (res == null) throw new FileNotFoundException("内嵌运行时丢失：" + ResourceName);

        // 先缓存到内存，既算哈希也供解压复用（单文件下资源流可重复读）。
        using var ms = new MemoryStream();
        res.CopyTo(ms);
        var bytes = ms.ToArray();
        var version = Convert.ToHexString(SHA256.HashData(bytes))[..16];

        var settingsPath = Path.Combine(InstallDir, "display.json");
        var savedSettings = File.Exists(settingsPath) ? File.ReadAllText(settingsPath) : null;
        var upToDate = File.Exists(VersionFile) && File.Exists(TrayExe) &&
                       File.ReadAllText(VersionFile).Trim() == version;

        if (upToDate)
        {
            RestoreSettings(settingsPath, savedSettings);
            return;
        }

        // 升级/首次安装：关掉旧托盘与接收器，避免文件被占用。
        foreach (var name in new[] { "AirPlay.App", "AirPlay.Tray", "AirPlay" })
            foreach (var p in Process.GetProcessesByName(name))
            {
                try { p.Kill(true); p.WaitForExit(2000); } catch { }
            }

        Directory.CreateDirectory(InstallDir);
        ms.Position = 0;
        using var zip = new ZipArchive(ms, ZipArchiveMode.Read);
        foreach (var entry in zip.Entries)
        {
            var full = Path.GetFullPath(Path.Combine(InstallDir, entry.FullName));
            if (!full.StartsWith(InstallDir, StringComparison.OrdinalIgnoreCase))
                throw new InvalidDataException("压缩包含非法路径：" + entry.FullName);
            if (string.IsNullOrEmpty(entry.Name)) { Directory.CreateDirectory(full); continue; }
            Directory.CreateDirectory(Path.GetDirectoryName(full)!);
            entry.ExtractToFile(full, true);
        }

        RestoreSettings(settingsPath, savedSettings);
        File.WriteAllText(VersionFile, version);
    }

    private static void RestoreSettings(string path, string saved)
    {
        // 用户调过的缩放/分辨率不能被新版本默认值覆盖。
        if (saved != null && !string.IsNullOrWhiteSpace(saved))
            File.WriteAllText(path, saved);
    }
}
