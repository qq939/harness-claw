using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json;

namespace AirPlay.Services
{
    /// <summary>
    /// Display settings for the AirPlay mirroring player.
    /// Stored as display.json next to the executable so the tray UI can edit it
    /// without touching code. Environment variables override the file.
    /// </summary>
    public class DisplaySettings
    {
        // stretch: fill the screen, ignoring the original aspect ratio
        // cover:   keep aspect ratio, crop the overflow (no bars, no distortion)
        // contain: keep aspect ratio, pad with black bars
        public string ScaleMode { get; set; } = "cover";

        // 0 = use the primary monitor's current resolution
        public int Width { get; set; } = 0;
        public int Height { get; set; } = 0;

        public bool AlwaysOnTop { get; set; } = true;

        private static string SettingsPath =>
            Path.Combine(AppDomain.CurrentDomain.BaseDirectory, "display.json");

        public static DisplaySettings Load()
        {
            var settings = new DisplaySettings();
            try
            {
                if (File.Exists(SettingsPath))
                {
                    var loaded = JsonSerializer.Deserialize<DisplaySettings>(File.ReadAllText(SettingsPath));
                    if (loaded != null) settings = loaded;
                }
            }
            catch { }

            var mode = Environment.GetEnvironmentVariable("AIRPLAY_SCALE_MODE");
            if (!string.IsNullOrWhiteSpace(mode))
                settings.ScaleMode = mode.Trim().ToLowerInvariant();

            var w = Environment.GetEnvironmentVariable("AIRPLAY_TARGET_W");
            if (int.TryParse(w, out var wi) && wi > 0) settings.Width = wi;

            var h = Environment.GetEnvironmentVariable("AIRPLAY_TARGET_H");
            if (int.TryParse(h, out var hi) && hi > 0) settings.Height = hi;

            return settings;
        }

        public void Save()
        {
            try
            {
                var json = JsonSerializer.Serialize(this, new JsonSerializerOptions { WriteIndented = true });
                File.WriteAllText(SettingsPath, json);
            }
            catch { }
        }

        public (int Width, int Height) ResolveTarget()
        {
            if (Width > 0 && Height > 0) return (Width, Height);
            return ScreenSize.Primary();
        }

        /// <summary>
        /// Build the ffmpeg filter chain. setpts=0 keeps latency low; the rest
        /// forces the decoded AirPlay frame onto the requested output size.
        /// </summary>
        public string BuildVideoFilter()
        {
            var (w, h) = ResolveTarget();
            switch (ScaleMode)
            {
                case "stretch":
                    return $"setpts=0,scale={w}:{h}";
                case "contain":
                    return $"setpts=0,scale={w}:{h}:force_original_aspect_ratio=decrease," +
                           $"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2";
                case "cover":
                default:
                    return $"setpts=0,scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}";
            }
        }
    }

    internal static class ScreenSize
    {
        [DllImport("user32.dll")]
        private static extern int GetSystemMetrics(int nIndex);

        [DllImport("user32.dll")]
        private static extern bool SetProcessDPIAware();

        private const int SM_CXSCREEN = 0;
        private const int SM_CYSCREEN = 1;

        public static (int Width, int Height) Primary()
        {
            try { SetProcessDPIAware(); } catch { }
            var w = GetSystemMetrics(SM_CXSCREEN);
            var h = GetSystemMetrics(SM_CYSCREEN);
            if (w < 320 || h < 240) return (1920, 1080);
            return (w, h);
        }
    }
}
