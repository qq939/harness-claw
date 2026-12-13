#include "mainwindow.h"
#include "airplayworker.h"
#include "mdns_responder.hpp"
#include <windows.h>
#include <winsvc.h>

#include <QProcess>
#include <QAction>
#include <QApplication>
#include <QCloseEvent>
#include <QDesktopServices>
#include <QDir>
#include <QFile>
#include <QFileInfo>
#include <vector>
#include <QLabel>
#include <QMenu>
#include <QMessageBox>
#include <QPushButton>
#include <QSettings>
#include <QSignalBlocker>
#include <QRandomGenerator>
#include <QStandardPaths>
#include <QStyle>
#include <QSystemTrayIcon>
#include <QComboBox>
#include <QTimer>
#include <QUrl>
#include <QVBoxLayout>
#include <QTextStream>
#include <QMessageBox>

struct RenameData {
    DWORD pid;
    QString newTitle;
};

// Callback method that Windows calls for every opened window
BOOL CALLBACK EnumWindowsProcRename(HWND hwnd, LPARAM lParam) {
    RenameData *data = reinterpret_cast<RenameData*>(lParam);
    DWORD windowPid;
    GetWindowThreadProcessId(hwnd, &windowPid);

    if (windowPid == data->pid) {
        char windowTitle[512];
        if (GetWindowTextA(hwnd, windowTitle, sizeof(windowTitle))) {
            QString title = QString::fromLocal8Bit(windowTitle);

            if (title.contains("Direct") && title.contains("enderer")) {
                printf("found window to rename, setting new name...\n");
                SetWindowTextW(hwnd, reinterpret_cast<const wchar_t*>(data->newTitle.utf16()));
                return FALSE;
            }
        }
    }
    return TRUE;
}

// ---- Fullscreen controller -------------------------------------------------
// GStreamer's d3d11/d3d12 videosink creates its own top-level HWND in this
// process. Its built-in "-fs" is a plain fullscreen that keeps the taskbar and
// does not stretch the picture. We take over that HWND with Win32 APIs instead:
//   * strip caption/border -> WS_POPUP (true "video/game" fullscreen)
//   * HWND_TOPMOST + cover the whole virtual screen (covers the taskbar)
//   * repeatedly enforced because GStreamer may recreate/resize the window.
struct FullscreenFindData {
    DWORD pid;
    HWND found = nullptr;
};

static bool isOurVideoWindow(HWND hwnd) {
    if (!IsWindow(hwnd) || !IsWindowVisible(hwnd)) return false;
    wchar_t cls[128] = {0};
    GetClassNameW(hwnd, cls, 128);
    // GStreamer 1.28 names these windows "GSTD3D11" / "GSTD3D12" (verified by
    // running the sink standalone); older builds used "D3D*"/"Direct*" too.
    QString className = QString::fromWCharArray(cls);
    if (className.contains("GSTD3D", Qt::CaseInsensitive) ||
        className.contains("Direct", Qt::CaseInsensitive) ||
        className.contains("D3D", Qt::CaseInsensitive) ||
        className.contains("GStreamer", Qt::CaseInsensitive) ||
        className.contains("Video", Qt::CaseInsensitive)) {
        return true;
    }
    wchar_t title[512] = {0};
    int n = GetWindowTextW(hwnd, title, 512);
    QString t = QString::fromWCharArray(title, n);
    if (t.contains("Direct") && t.contains("enderer")) return true;
    if (t == QString::fromUtf8("AirPlay Video Stream")) return true;
    return false;
}

BOOL CALLBACK EnumWindowsProcFullscreen(HWND hwnd, LPARAM lParam) {
    FullscreenFindData *data = reinterpret_cast<FullscreenFindData*>(lParam);
    DWORD windowPid = 0;
    GetWindowThreadProcessId(hwnd, &windowPid);
    if (windowPid != data->pid) return TRUE;
    if (!isOurVideoWindow(hwnd)) return TRUE;
    data->found = hwnd;
    return FALSE; // stop at first match
}

// Defined further down (windowed-mode helpers); declared here because the
// fullscreen monitor latch needs it before its definition.
static HWND findVideoRootWindow();

// ---- Toggle gesture: 5 quick clicks in the top-right corner ---------------
// While mirroring, the video window is borderless + TOPMOST and covers the
// whole screen including the taskbar, so neither this app's window nor the
// tray icon is reachable — there was no way out without Alt+F4. A low-level
// mouse hook watches for five rapid left clicks inside a hot zone at the top
// right of the virtual screen and *toggles* the video HWND:
//   fullscreen -> normal, movable, closable window
//   windowed   -> back to borderless stretched fullscreen
// The hook is armed whenever the video window exists (both directions need it)
// and removed once the stream ends, so it never interferes with desktop use.
static HHOOK g_exitGestureHook = nullptr;
static MainWindow *g_exitGestureWindow = nullptr;
static int g_exitGestureClicks = 0;
static ULONGLONG g_exitGestureLastMs = 0;

static LRESULT CALLBACK ExitGestureMouseProc(int nCode, WPARAM wParam, LPARAM lParam) {
    if (nCode == HC_ACTION && wParam == WM_LBUTTONDOWN && g_exitGestureWindow) {
        const MSLLHOOKSTRUCT *ms = reinterpret_cast<const MSLLHOOKSTRUCT *>(lParam);
        if (ms) {
            g_exitGestureWindow->handleExitGestureClick(ms->pt.x, ms->pt.y);
        }
    }
    // Must chain and return FAST: Windows silently removes a low-level hook
    // whose callback is slow. The actual window surgery is queued to the Qt
    // event loop by handleExitGestureClick().
    return CallNextHookEx(g_exitGestureHook, nCode, wParam, lParam);
}

// ---- Test-only fake video window ------------------------------------------
// The real video HWND only exists while an iPhone is mirroring, which makes the
// fullscreen / maximize logic impossible to exercise end-to-end on a machine
// with no iOS device attached. With UXPLAY_TEST_VIDEO_WINDOW=1 the app creates
// a window that is indistinguishable from the GStreamer sink (class "GSTD3D11",
// title "Direct3D11 renderer") inside its own process, so the production code
// paths (enforceVideoWindowFullscreen / promoteMaximizedVideoWindow /
// exitToWindowedMode) run for real. Inert unless the variable is set.
static DWORD WINAPI FakeVideoWindowThread(LPVOID) {
    WNDCLASSW wc{};
    wc.lpfnWndProc = DefWindowProcW;
    wc.hInstance = GetModuleHandleW(nullptr);
    wc.lpszClassName = L"GSTD3D11";
    RegisterClassW(&wc);
    HWND hwnd = CreateWindowExW(0, L"GSTD3D11", L"Direct3D11 renderer",
                                WS_OVERLAPPEDWINDOW | WS_VISIBLE,
                                120, 120, 800, 450,
                                nullptr, nullptr, wc.hInstance, nullptr);
    if (!hwnd) return 1;
    MSG msg;
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    return 0;
}

MainWindow::MainWindow(QWidget *parent) : QMainWindow(parent) {
    ensureSettingsFileExists();
    setupTray();
    setupUI();

    // Test-only hook: lets the end-to-end test drive the escape gesture without
    // a live mirror. In normal use the hook is armed only once a video window
    // actually goes fullscreen.
    if (qEnvironmentVariableIsSet("UXPLAY_TEST_GESTURE")) {
        installExitGestureHook();
    }

    // Test-only: stand in for the GStreamer sink window (see FakeVideoWindowThread).
    if (qEnvironmentVariableIsSet("UXPLAY_TEST_VIDEO_WINDOW")) {
        CreateThread(nullptr, 0, FakeVideoWindowThread, nullptr, 0, nullptr);
    }

    // The window/tray must appear on every double-click, so bring-up is
    // deferred: doing the (possibly UAC-elevated) Bonjour install inside the
    // constructor blocks the event loop and makes a double-click look like it
    // did nothing.
    //
    // AirPlay discovery REQUIRES the *system* Bonjour service on Windows:
    // dnssd.dll only talks to a daemon registered as a service and returns
    // -65563 ("background daemon is not running") for mDNSResponder "-server"
    // debug mode. That is exactly why devices could not see this PC before.
    QTimer::singleShot(400, this, &MainWindow::bringUpAirplay);
}

void MainWindow::bringUpAirplay() {
    // Prefer the real Bonjour service (same as the original project's
    // installer). It is installed once (one UAC prompt the first time); after
    // that it is reused silently. If it cannot be installed we still start the
    // engine and show the UI, but discovery will not work — the tray balloon
    // says so instead of the app silently dying.
    if (ensureBonjourServiceInstalled()) {
        // A freshly installed service needs a moment before dnssd.dll can
        // register; starting the engine too early would fail registration.
        QTimer::singleShot(800, this, &MainWindow::startServer);
        return;
    }

    startMdnsDaemon();   // last resort only (no discovery, but UI stays alive)
    startServer();
}

MainWindow::~MainWindow() {
    qDebug() << "MainWindow destroyed";
    m_quitting = true;
    stopServer();
    stopMdnsDaemon();
}

void MainWindow::ensureSettingsFileExists() {
    QString appDataPath = QStandardPaths::writableLocation(QStandardPaths::AppDataLocation);
    QDir dir(appDataPath);
    if (!dir.exists()) {
        dir.mkpath(".");
    }

    QString filePath = appDataPath + "/arguments.txt";
    QFile file(filePath);
    if (!file.exists()) {
        if (file.open(QIODevice::WriteOnly | QIODevice::Text)) {
            QTextStream out(&file);
            out << "-n uxplay-windows -nh";
            file.close();
        }
    }

    // One-time migration: this custom build ships with borderless stretched
    // fullscreen ON by default. Older builds stored force_fs_enabled=false, so
    // flip it once on first run of this version (unless the user already set
    // the v2 marker, which respects their later choice).
    QSettings settings;
    if (!settings.contains("force_fs_v2_migrated")) {
        settings.setValue("force_fs_enabled", true);
        settings.setValue("force_fs_v2_migrated", true);
    }

    // One-time migration: earlier builds defaulted BLE discovery ON, which
    // broke reliable AirPlay discovery when the beacon helper was missing.
    // Force the standard mDNS path once; the user can re-enable BLE manually.
    if (!settings.contains("ble_v3_migrated")) {
        settings.setValue("ble_enabled", false);
        settings.setValue("ble_v3_migrated", true);
    }
}

QStringList MainWindow::getArgumentsFromFile() {
    QString appDataPath = QStandardPaths::writableLocation(QStandardPaths::AppDataLocation);
    QFile file(appDataPath + "/arguments.txt");
    if (file.open(QIODevice::ReadOnly | QIODevice::Text)) {
        QString content = QTextStream(&file).readAll().trimmed();
        file.close();
        return content.split(" ", Qt::SkipEmptyParts);
    }
    return QStringList() << "-n" << "uxplay-windows" << "-nh";
}

// Advertise as "windows_<ComputerName>" (e.g. windows_DESKTOP-8KQ2L1A): the
// name shown in the iPhone's Screen Mirroring list identifies the actual PC, so
// the user can pick the right receiver on a busy LAN. It is derived from the
// machine name on every launch instead of being random (or persisted), so it
// stays identical across sessions — a changing name would leave stale entries
// behind while Bonjour caches old instances.
//
// Bonjour instance labels are limited to 63 bytes, so the machine part is
// trimmed; characters that would break mDNS display or argv handling are
// normalised to '_'.
QString MainWindow::mdnsServiceName() {
    QString computer;
    wchar_t buf[MAX_COMPUTERNAME_LENGTH + 1] = {0};
    DWORD size = static_cast<DWORD>(sizeof(buf) / sizeof(buf[0]));
    if (GetComputerNameW(buf, &size) && size > 0) {
        computer = QString::fromWCharArray(buf, static_cast<int>(size));
    }
    if (computer.trimmed().isEmpty()) {
        computer = qEnvironmentVariable("COMPUTERNAME");
    }

    // Keep it printable and space-free: a space is legal in mDNS but makes the
    // name awkward to read in the device list and to pass around on a command
    // line, and some AirPlay clients show it inconsistently.
    QString cleaned;
    cleaned.reserve(computer.size());
    for (const QChar ch : computer) {
        if (ch.isLetterOrNumber() || ch == QLatin1Char('-') || ch == QLatin1Char('_')) {
            cleaned += ch;
        } else if (!cleaned.isEmpty() && cleaned.back() != QLatin1Char('_')) {
            cleaned += QLatin1Char('_');
        }
    }
    while (cleaned.endsWith(QLatin1Char('_'))) cleaned.chop(1);

    if (cleaned.isEmpty()) cleaned = QStringLiteral("PC");
    // "windows_" is 8 chars -> keep the whole label inside 63 UTF-8 bytes.
    if (cleaned.size() > 48) cleaned.truncate(48);

    return QStringLiteral("windows_%1").arg(cleaned);
}

void MainWindow::setupUI() {
    setWindowTitle("uxplay-windows");
    setWindowIcon(QApplication::windowIcon());
    setFixedSize(300, 260);

    auto *central = new QWidget(this);
    setCentralWidget(central);
    auto *layout = new QVBoxLayout(central);

    m_statusLabel = new QLabel("Initializing...", this);
    m_statusLabel->setAlignment(Qt::AlignCenter);
    layout->addWidget(m_statusLabel);

    // Bluetooth Discovery Checkbox
    m_bleCheckbox = new QCheckBox("Enable Bluetooth Discovery", this);
    QSettings settings;
    // Default OFF: standard Bonjour/mDNS discovery is the reliable path for
    // iPhone "Screen Mirroring". BLE discovery only works when the beacon
    // helper is present and should be an explicit opt-in.
    m_bleCheckbox->setChecked(settings.value("ble_enabled", false).toBool());
    connect(m_bleCheckbox, &QCheckBox::toggled, this, &MainWindow::toggleBle);
    layout->addWidget(m_bleCheckbox);

    // Force Fullscreen Checkbox
    // Default ON in this custom build: the whole point of this receiver is a
    // stretched, borderless fullscreen mirror. Users can still turn it off.
    m_fullscreenCheckbox = new QCheckBox("Force Fullscreen (stretch + borderless, covers taskbar)", this);
    m_fullscreenCheckbox->setChecked(
        settings.value("force_fs_enabled", true).toBool()
    );
    connect(m_fullscreenCheckbox, &QCheckBox::toggled, this,
            &MainWindow::toggleForceFullscreen);
    layout->addWidget(m_fullscreenCheckbox);

    // Renderer dropdown
    m_rendererCombo = new QComboBox(this);
    m_rendererCombo->addItem("Video Renderer (Auto)", "auto");
    m_rendererCombo->addItem("D3D11", "d3d11");
    m_rendererCombo->addItem("D3D12", "d3d12");

    {
        QString saved = settings.value("renderer_mode", "auto").toString();
        int idx = m_rendererCombo->findData(saved);
        if (idx >= 0) m_rendererCombo->setCurrentIndex(idx);
    }

    connect(m_rendererCombo,
            QOverload<int>::of(&QComboBox::currentIndexChanged),
            this, &MainWindow::onRendererChanged);

    layout->addWidget(m_rendererCombo);


    m_settingsBtn = new QPushButton("Edit UxPlay Arguments (Advanced)", this);
    connect(m_settingsBtn, &QPushButton::clicked, this, &MainWindow::openSettingsFile);
    layout->addWidget(m_settingsBtn);

    m_listargsBtn = new QPushButton("List UxPlay arguments", this);
    connect(m_listargsBtn, &QPushButton::clicked, this, &MainWindow::openListArgsFile);
    layout->addWidget(m_listargsBtn);

    m_autostartBtn = new QPushButton(this);
    connect(m_autostartBtn, &QPushButton::clicked, this, &MainWindow::toggleAutostart);
    layout->addWidget(m_autostartBtn);

    m_licenseBtn = new QPushButton("License Information", this);
    connect(m_licenseBtn, &QPushButton::clicked, this, &MainWindow::showLicense);
    layout->addWidget(m_licenseBtn);

    layout->addStretch();
    updateStatus();
}

void MainWindow::openSettingsFile() {
    QString appDataPath = QStandardPaths::writableLocation(QStandardPaths::AppDataLocation);
    QString filePath = appDataPath + "/arguments.txt";
    QDesktopServices::openUrl(QUrl::fromLocalFile(filePath));
    
    m_tray->showMessage("Settings", "Restart the app or disconnect current session to apply new arguments.", 
                        QSystemTrayIcon::Information, 3000);
}

void MainWindow::openListArgsFile() {
    QString filePath = QApplication::applicationDirPath() + "/resources/uxplay_arguments_list.txt";
    QFile::setPermissions(filePath, QFile::ReadOwner | QFile::ReadGroup | QFile::ReadOther);
    QDesktopServices::openUrl(QUrl::fromLocalFile(filePath));
}

void MainWindow::setupTray() {
    m_tray = new QSystemTrayIcon(this);
    QIcon trayIcon;
    QString icoPath = QApplication::applicationDirPath() + "/resources/icon.ico";
    trayIcon = QIcon(icoPath);
    if (trayIcon.isNull()) {
        trayIcon = QApplication::style()->standardIcon(QStyle::SP_MediaPlay);
    }
    m_tray->setIcon(trayIcon);
    m_tray->setToolTip("uxplay-windows");

    m_trayMenu = new QMenu(this);

    // Runtime fullscreen <-> windowed switch. Doubles as the escape hatch for
    // the 5-click gesture (and the way back to fullscreen afterwards).
    m_fullscreenAction = m_trayMenu->addAction("Fullscreen (stretch, covers taskbar)");
    m_fullscreenAction->setCheckable(true);
    m_fullscreenAction->setChecked(isForceFullscreenEnabled());
    connect(m_fullscreenAction, &QAction::toggled,
            this, &MainWindow::toggleForceFullscreen);

    m_trayMenu->addSeparator();
    m_trayMenu->addAction("Quit", this, &MainWindow::quit);
    m_trayMenu->addAction("Restart", this, &MainWindow::restartApplication);

    // Attribution must be reachable from the shipped UI, not just from the
    // repository: this binary is a GPL-3.0 fork of someone else's work.
    m_trayMenu->addAction("About / 开源来源", this, [this]() {
        QMessageBox box(this);
        box.setWindowTitle("About / 开源来源");
        box.setTextFormat(Qt::RichText);
        box.setTextInteractionFlags(Qt::TextBrowserInteraction);
        box.setText(
            "<b>这是 uxplay-windows 的修改版（fork），并非原创软件。</b><br><br>"
            "直接 fork 自：<a href=\"https://github.com/leapbtw/uxplay-windows\">"
            "leapbtw/uxplay-windows</a>（GPL-3.0）<br>"
            "再上游：<a href=\"https://github.com/FDH2/UxPlay\">FDH2/UxPlay</a>"
            "（GPL-3.0）<br><br>"
            "本版本改动：强制拉伸无边框全屏（覆盖标题栏与任务栏）、"
            "屏幕右上角连点 5 下在“窗口 ⇄ 全屏”之间切换、"
            "窗口模式可任意调整宽高比（画面自动拉伸填满）、"
            "设备名固定为 windows_&lt;电脑名称&gt;、引擎退出修复、免安装打包。");
        box.exec();
    });

    m_tray->setContextMenu(m_trayMenu);
    
    connect(m_tray, &QSystemTrayIcon::activated, this, &MainWindow::onTrayActivated);
    m_tray->show();
}

void MainWindow::onTrayActivated(QSystemTrayIcon::ActivationReason reason) {
    if (reason == QSystemTrayIcon::Trigger) {
        isVisible() ? hide() : showNormal();
    }
}

void MainWindow::toggleBle(bool checked) {
    QSettings settings;
    
    if (settings.value("ble_enabled").toBool() == checked) {
        return;
    }

    settings.setValue("ble_enabled", checked);
    
    QMessageBox::information(this, "uxplay-windows", "Please restart the uxplay-windows to apply changes.\n\n(Right click the tray icon to Quit.)");
}

void MainWindow::toggleForceFullscreen(bool checked) {
    // Fullscreen is now driven at runtime (Win32 style + 300 ms monitor), so
    // this takes effect immediately instead of asking for a restart.
    QSettings settings;
    settings.setValue("force_fs_enabled", checked);

    // Keep the checkbox and the tray action in sync without recursing.
    if (m_fullscreenCheckbox && m_fullscreenCheckbox->isChecked() != checked) {
        QSignalBlocker block(m_fullscreenCheckbox);
        m_fullscreenCheckbox->setChecked(checked);
    }
    if (m_fullscreenAction && m_fullscreenAction->isChecked() != checked) {
        QSignalBlocker block(m_fullscreenAction);
        m_fullscreenAction->setChecked(checked);
    }

    if (checked) {
        // Tray / checkbox path has no click hint: latch the screen the video
        // window currently sits on (or the one under the mouse).
        if (!m_fsMonitor) latchFullscreenMonitor();
        enforceVideoWindowFullscreen();   // applies to a live stream right away
        if (m_tray) {
            m_tray->showMessage("uxplay-windows", "Fullscreen enabled.",
                                QSystemTrayIcon::Information, 2500);
        }
    } else {
        exitToWindowedMode();
    }
}

void MainWindow::onRendererChanged(int /*index*/) {
    if (!m_rendererCombo) return;

    QString mode = m_rendererCombo->currentData().toString();

    QSettings settings;
    QString saved = settings.value("renderer_mode", "auto").toString();
    if (saved == mode) return;

    settings.setValue("renderer_mode", mode);
    QMessageBox::information(
        this, "uxplay-windows",
        "Please restart the uxplay-windows to apply changes.\n\n"
        "(Right click the tray icon to Quit.)"
    );
}

bool MainWindow::isForceFullscreenEnabled() const {
    QSettings settings;
    if (m_fullscreenCheckbox) return m_fullscreenCheckbox->isChecked();
    return settings.value("force_fs_enabled", true).toBool();
}

void MainWindow::applyRendererAndFullscreenArgs(QStringList &args) {
    // Remove any legacy -fs flags: we drive fullscreen from Win32 on the video
    // HWND instead, because the GStreamer "-fs" keeps the taskbar and cannot
    // stretch the picture to the window resolution.
    while (true) {
        int idx = args.indexOf("-fs");
        if (idx < 0) break;
        args.removeAt(idx);
    }

    // Remove existing "-vs <sink>" pairs (and an optional options token).
    for (int i = 0; i < args.size();) {
        if (args[i] == "-vs") {
            args.removeAt(i); // -vs
            if (i < args.size() && !args[i].startsWith("-")) {
                args.removeAt(i); // sink
            }
            continue;
        }
        ++i;
    }

    QString mode = "auto";
    if (m_rendererCombo) {
        mode = m_rendererCombo->currentData().toString();
    }

    // Always pin a concrete D3D sink. "auto" falls back to D3D11 on Windows so
    // that we can (a) force stretching and (b) reliably find the video HWND.
    QString sink = (mode == "d3d12") ? "d3d12videosink" : "d3d11videosink";

    // uxplay parses "-vs <sink> <options>" by splitting the sink string itself
    // on the first space (see uxplay.cpp: videosink.find(" ")). That means the
    // options must be *inside one single argv element*, passed as one token.
    // AirPlayWorker forwards each QStringList item as one argv element, so we
    // build that combined token here.
    QString sinkWithOptions = sink;

    // Always stretch: the mirror must fill the target window/screen even when
    // the source aspect ratio differs (e.g. 4:3 iPad -> 16:9 monitor). Verified
    // against GStreamer 1.28: without this the sink letterboxes with black bars.
    sinkWithOptions += " force-aspect-ratio=false";

    if (isForceFullscreenEnabled()) {
        // Native fullscreen too. GStreamer's d3d11 sink switches its own HWND to
        // a borderless window covering the whole screen; the Win32 enforcement
        // below then adds TOPMOST so it also covers the taskbar. Belt and braces:
        // if either mechanism is fought by the sink, the other still holds.
        sinkWithOptions += " fullscreen-toggle-mode=property fullscreen=true";
    }

    args << "-vs" << sinkWithOptions;
    qDebug() << "video sink:" << sinkWithOptions
             << "| force fullscreen =" << isForceFullscreenEnabled();
}

void MainWindow::startServer() {
    if (m_worker && m_worker->isRunning()) return;

    QString appData = QStandardPaths::writableLocation(QStandardPaths::AppDataLocation);
    QDir().mkpath(appData);
    
    QStringList args = getArgumentsFromFile();
    
    int bleIdx = args.indexOf("-ble");
    if (bleIdx != -1) {
        args.removeAt(bleIdx);
        if (bleIdx < args.size() && !args[bleIdx].startsWith("-")) {
            args.removeAt(bleIdx);
        }
    }

    applyRendererAndFullscreenArgs(args);

    // Advertise under our own stable windows_<ComputerName> name. This overrides
    // any -n value from arguments.txt so the LAN/iPhone list always shows the
    // windows_* entry instead of a stale generic name.
    {
        const QString displayName = mdnsServiceName();
        const int nameIdx = args.indexOf("-n");
        if (nameIdx >= 0 && nameIdx + 1 < args.size()) {
            args[nameIdx + 1] = displayName;
        } else {
            args << "-n" << displayName;
        }
        qDebug() << "advertised AirPlay name:" << displayName;
    }

    // Only add -ble and start beacon if checkbox is checked
    if (!m_bleCheckbox) return;
    if (m_bleCheckbox->isChecked()) {
        QString bleFilePath = QDir::toNativeSeparators(appData + "/uxplay_status.ble");
        args << "-ble" << bleFilePath;
        startBluetoothBeacon
    (bleFilePath);
    } else {
        stopBluetoothBeacon();
    }

    m_worker = new AirPlayWorker(this);
    m_worker->setArgs(args);

    connect(m_worker, &AirPlayWorker::started, this, &MainWindow::onAirplayStarted);
    connect(m_worker, &AirPlayWorker::stopped, this, &MainWindow::onAirplayStopped);
    connect(m_worker, &AirPlayWorker::finished, m_worker, &QObject::deleteLater);

    m_worker->start();
}

void MainWindow::stopServer() {
    uninstallExitGestureHook();
    stopBluetoothBeacon();
    if (m_worker) {
        m_worker->disconnect();
        if (m_worker->isRunning()) {
            QMetaObject::invokeMethod(m_worker, &AirPlayWorker::stopAirplay, Qt::QueuedConnection);
            if (!m_worker->wait(1000)) {
                m_worker->terminate();
            }
        }
        m_worker = nullptr;
    }
    m_running = false;
    updateStatus();
}

// ---- Bonjour last-resort daemon -------------------------------------------
// Only used when the system "Bonjour Service" could not be installed (e.g. the
// user declined the UAC prompt). dnssd.dll does NOT talk to this mode, so
// discovery will not work — but the UI/engine keep running instead of dying.
void MainWindow::startMdnsDaemon() {
    QString exe = QDir::toNativeSeparators(
        QApplication::applicationDirPath() + "/mDNSResponder.exe");
    if (!QFile::exists(exe)) return;

    // If the system service is (or became) available, it owns port 5354 and is
    // the only thing dnssd.dll accepts — do not fight it.
    if (isWindowsServicePresent(L"Bonjour Service")) return;

    // Launch the daemon fully detached: it must not share this GUI process's
    // console/handles or lifecycle. A child QProcess made the GUI exit ~14s
    // later (QBasicTimer::stop warnings) and kept the native log handle open.
    // startDetached gives Bonjour an independent process that simply listens
    // on 127.0.0.1:5354 for dnssd.dll; it dies on logoff like any tray helper.
    QStringList args;
    args << "-server";
    qint64 pid = 0;
    bool ok = QProcess::startDetached(exe, args, QApplication::applicationDirPath(), &pid);
    if (ok) {
        qDebug() << "mDNSResponder -server started detached, pid=" << pid;
    } else {
        qDebug() << "mDNSResponder -server FAILED to start";
    }
}

void MainWindow::stopMdnsDaemon() {
    // Detached daemon is intentionally left running: killing it on GUI exit
    // would drop AirPlay discovery while a second instance might be starting.
    // Nothing to do here.
}


void MainWindow::onAirplayStarted() {
    m_running = true;
    updateStatus();

    printf("onAirplayStarted()!\n");

    // Rename the GStreamer video window when it pops up, and (when enabled)
    // repeatedly enforce a true borderless topmost fullscreen on that HWND.
    // A short 300ms interval is needed because GStreamer can recreate/resize
    // the window during stream negotiation.
    QTimer *monitorTimer = new QTimer(this);
    connect(monitorTimer, &QTimer::timeout, this, [this, monitorTimer]() {
        if (!m_running) {
            monitorTimer->stop();
            monitorTimer->deleteLater();
            return;
        }

        RenameData info;
        info.pid = GetCurrentProcessId();
        info.newTitle = "AirPlay Video Stream";
        EnumWindows(EnumWindowsProcRename, reinterpret_cast<LPARAM>(&info));

        if (isForceFullscreenEnabled()) {
            enforceVideoWindowFullscreen();
        } else {
            // Windowed: keep the 5-click toggle armed so the same hot-zone
            // gesture switches back to fullscreen, and make sure the window is
            // freely resizable (any width/height combination, picture
            // stretched to fill it — force-aspect-ratio=false).
            if (videoWindowExists()) {
                ensureVideoWindowResizable();
                installExitGestureHook();
            } else {
                uninstallExitGestureHook();
            }
        }
    });
    monitorTimer->start(300);
}

// Test-only: UXPLAY_TEST_FS_RECT="x,y,w,h" pretends the latched monitor is that
// rectangle, so the single-monitor placement can be asserted on a one-screen
// machine (see probe_dual_monitor.py).
static bool testFullscreenRect(RECT *out) {
    static bool parsed = false;
    static bool present = false;
    static RECT r{};
    if (!parsed) {
        parsed = true;
        const QByteArray v = qgetenv("UXPLAY_TEST_FS_RECT");
        if (!v.isEmpty()) {
            int x = 0, y = 0, w = 0, h = 0;
            if (sscanf(v.constData(), "%d,%d,%d,%d", &x, &y, &w, &h) == 4
                && w > 0 && h > 0) {
                r = RECT{x, y, x + w, y + h};
                present = true;
            }
        }
    }
    if (present && out) *out = r;
    return present;
}

// Pick the ONE monitor this fullscreen session lives on and remember it.
// Preference: the screen the gesture was clicked on -> the screen the video
// window currently sits on -> the screen under the mouse pointer. Latching is
// deliberate: re-evaluating every 300 ms tick would make the picture hop
// between monitors whenever the cursor crossed the edge.
void MainWindow::latchFullscreenMonitor(void *hintMonitor) {
    HMONITOR mon = static_cast<HMONITOR>(hintMonitor);
    if (!mon) {
        HWND hwnd = findVideoRootWindow();
        if (hwnd) mon = MonitorFromWindow(hwnd, MONITOR_DEFAULTTOPRIMARY);
    }
    if (!mon) {
        POINT pt{};
        if (GetCursorPos(&pt)) mon = MonitorFromPoint(pt, MONITOR_DEFAULTTOPRIMARY);
    }
    if (!mon) mon = MonitorFromWindow(nullptr, MONITOR_DEFAULTTOPRIMARY);
    if (mon != m_fsMonitor) {
        MONITORINFO mi{};
        mi.cbSize = sizeof(mi);
        if (mon && GetMonitorInfoW(mon, &mi)) {
            printf("fullscreen monitor latched: %ld,%ld %ldx%ld\n",
                   mi.rcMonitor.left, mi.rcMonitor.top,
                   mi.rcMonitor.right - mi.rcMonitor.left,
                   mi.rcMonitor.bottom - mi.rcMonitor.top);
        }
    }
    m_fsMonitor = mon;
}

void MainWindow::enforceVideoWindowFullscreen() {
    FullscreenFindData data;
    data.pid = GetCurrentProcessId();
    EnumWindows(EnumWindowsProcFullscreen, reinterpret_cast<LPARAM>(&data));
    if (!data.found) return;

    HWND hwnd = data.found;

    // Normalise to the top-level window: a sink may render into a child HWND,
    // and only the top-level one has caption/taskbar covering semantics.
    HWND root = GetAncestor(hwnd, GA_ROOT);
    if (root) hwnd = root;

    // Never touch our own Qt main window (it must keep its normal chrome).
    if (hwnd == reinterpret_cast<HWND>(winId())) return;

    // Fullscreen covers exactly ONE monitor — never the virtual desktop. On a
    // dual-screen setup the old code used SM_*VIRTUALSCREEN, which stretched
    // the mirror across both displays (half on each). The monitor is latched
    // when fullscreen is entered (see latchFullscreenMonitor) and kept for the
    // whole session, so the picture cannot jump between screens when the mouse
    // moves. rcMonitor (not rcWork) is used on purpose: it includes the taskbar
    // area, which the TOPMOST popup then covers.
    RECT target{};
    if (!testFullscreenRect(&target)) {
        HMONITOR mon = static_cast<HMONITOR>(m_fsMonitor);
        if (!mon) {
            mon = MonitorFromWindow(hwnd, MONITOR_DEFAULTTOPRIMARY);
            m_fsMonitor = mon;
        }
        MONITORINFO mi{};
        mi.cbSize = sizeof(mi);
        if (mon && GetMonitorInfoW(mon, &mi)) {
            target = mi.rcMonitor;
        } else {
            target = RECT{0, 0, GetSystemMetrics(SM_CXSCREEN),
                          GetSystemMetrics(SM_CYSCREEN)};
        }
    }
    const int vx = target.left;
    const int vy = target.top;
    const int vw = target.right - target.left;
    const int vh = target.bottom - target.top;

    // Strip caption, thick frame, border and system menu -> borderless popup.
    LONG_PTR style = GetWindowLongPtr(hwnd, GWL_STYLE);
    LONG_PTR newStyle = style
        & ~(WS_CAPTION | WS_THICKFRAME | WS_BORDER | WS_DLGFRAME
            | WS_SYSMENU | WS_MINIMIZEBOX | WS_MAXIMIZEBOX);
    newStyle |= WS_POPUP | WS_VISIBLE;
    if (style != newStyle) {
        SetWindowLongPtr(hwnd, GWL_STYLE, newStyle);
    }

    LONG_PTR exStyle = GetWindowLongPtr(hwnd, GWL_EXSTYLE);
    if (!(exStyle & WS_EX_TOPMOST)) {
        SetWindowLongPtr(hwnd, GWL_EXSTYLE, exStyle | WS_EX_TOPMOST);
    }

    // MoveAndSize with SWP_FRAMECHANGED applies the changed style immediately.
    SetWindowPos(hwnd, HWND_TOPMOST, vx, vy, vw, vh,
                 SWP_FRAMECHANGED | SWP_SHOWWINDOW | SWP_NOACTIVATE);

    // Fullscreen is live and the screen is covered -> arm the escape gesture.
    installExitGestureHook();
}

// ---- Windowed-mode helpers ------------------------------------------------
// In windowed mode the video window must behave like any other window: it can
// be dragged, closed, and resized to *any* width/height combination (the sink
// runs with force-aspect-ratio=false, so the picture stretches to whatever
// shape the window has). The maximize button is left alone — going back to
// true fullscreen is the 5-click gesture, so a normal maximize is harmless.
static HWND findVideoRootWindow() {
    FullscreenFindData data;
    data.pid = GetCurrentProcessId();
    EnumWindows(EnumWindowsProcFullscreen, reinterpret_cast<LPARAM>(&data));
    if (!data.found) return nullptr;
    HWND root = GetAncestor(data.found, GA_ROOT);
    return root ? root : data.found;
}

bool MainWindow::videoWindowExists() {
    HWND hwnd = findVideoRootWindow();
    return hwnd && hwnd != reinterpret_cast<HWND>(winId());
}

void MainWindow::ensureVideoWindowResizable() {
    HWND hwnd = findVideoRootWindow();
    if (!hwnd || hwnd == reinterpret_cast<HWND>(winId())) return;

    LONG_PTR style = GetWindowLongPtr(hwnd, GWL_STYLE);
    const LONG_PTR wanted = WS_CAPTION | WS_THICKFRAME | WS_SYSMENU
                            | WS_MINIMIZEBOX | WS_MAXIMIZEBOX;
    LONG_PTR newStyle = (style | wanted) & ~static_cast<LONG_PTR>(WS_POPUP);
    if (newStyle != style) {
        SetWindowLongPtr(hwnd, GWL_STYLE, newStyle);
        // SWP_FRAMECHANGED makes the resize borders appear immediately, so the
        // user can grab an edge right after leaving fullscreen.
        SetWindowPos(hwnd, nullptr, 0, 0, 0, 0,
                     SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER
                     | SWP_FRAMECHANGED | SWP_NOACTIVATE);
    }

    LONG_PTR ex = GetWindowLongPtr(hwnd, GWL_EXSTYLE);
    if (ex & WS_EX_TOPMOST) {
        SetWindowLongPtr(hwnd, GWL_EXSTYLE, ex & ~static_cast<LONG_PTR>(WS_EX_TOPMOST));
        SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0,
                     SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE);
    }
}

void MainWindow::installExitGestureHook() {
    if (g_exitGestureHook) return;
    g_exitGestureWindow = this;
    g_exitGestureClicks = 0;
    g_exitGestureLastMs = 0;
    // Low-level mouse hooks run in our own process, so the module handle of the
    // executable is enough. WH_MOUSE_LL needs no DLL injection and reaches us
    // even while a TOPMOST foreign window (the video sink) has focus.
    g_exitGestureHook = SetWindowsHookExW(
        WH_MOUSE_LL, ExitGestureMouseProc, GetModuleHandleW(nullptr), 0);
    if (g_exitGestureHook) {
        printf("exit gesture hook armed (top-right, 5 clicks)\n");
    } else {
        printf("exit gesture hook FAILED (err=%lu)\n", GetLastError());
    }
}

void MainWindow::uninstallExitGestureHook() {
    if (g_exitGestureHook) {
        UnhookWindowsHookEx(g_exitGestureHook);
        g_exitGestureHook = nullptr;
    }
    g_exitGestureWindow = nullptr;
    g_exitGestureClicks = 0;
}

void MainWindow::handleExitGestureClick(int screenX, int screenY) {
    // Hot zone = top-right corner of the monitor the click landed on (not of
    // the virtual desktop): on a multi-monitor desk every screen has its own
    // corner, and the one you click is the one that goes fullscreen.
    POINT pt{screenX, screenY};
    HMONITOR mon = MonitorFromPoint(pt, MONITOR_DEFAULTTONULL);
    MONITORINFO mi{};
    mi.cbSize = sizeof(mi);
    if (!mon || !GetMonitorInfoW(mon, &mi)) {
        g_exitGestureClicks = 0;
        return;
    }
    const RECT mr = mi.rcMonitor;
    const int mw = mr.right - mr.left;
    const int mh = mr.bottom - mr.top;
    const int hw = qBound(160, mw / 6, 360);
    const int hh = qBound(120, mh / 6, 280);

    const bool inZone = screenX >= mr.right - hw && screenX <= mr.right &&
                        screenY >= mr.top && screenY <= mr.top + hh;
    if (!inZone) {
        g_exitGestureClicks = 0;   // a click elsewhere resets the sequence
        return;
    }

    const ULONGLONG now = GetTickCount64();
    if (g_exitGestureClicks == 0 || now - g_exitGestureLastMs > 1200) {
        g_exitGestureClicks = 1;
    } else {
        ++g_exitGestureClicks;
    }
    g_exitGestureLastMs = now;

    if (g_exitGestureClicks >= 5) {
        g_exitGestureClicks = 0;
        const bool wasFullscreen = isForceFullscreenEnabled();
        printf("toggle gesture (5 clicks, top-right) -> %s\n",
               wasFullscreen ? "windowed" : "fullscreen");
        if (!wasFullscreen) {
            // Go fullscreen on the screen whose corner was clicked.
            m_fsMonitor = mon;
        }
        // Never touch windows inside a hook callback — queue to the event loop.
        if (wasFullscreen) {
            QMetaObject::invokeMethod(this, &MainWindow::exitToWindowedMode,
                                      Qt::QueuedConnection);
        } else {
            QMetaObject::invokeMethod(this, &MainWindow::enterFullscreenMode,
                                      Qt::QueuedConnection);
        }
    }
}

// Windowed -> fullscreen, used by the 5-click toggle (and mirrors what the
// tray checkbox does). Fullscreen -> windowed lives in exitToWindowedMode().
void MainWindow::enterFullscreenMode() {
    if (m_tray) {
        m_tray->showMessage("uxplay-windows",
                            "Back to fullscreen (stretch, covers taskbar).\n"
                            "Click the top-right corner 5 times again to return "
                            "to a window.",
                            QSystemTrayIcon::Information, 3000);
    }
    toggleForceFullscreen(true);
}

void MainWindow::exitToWindowedMode() {

    // Persist windowed mode so the next session also starts windowed; keep the
    // checkbox and tray action in sync without re-entering the toggle slot.
    QSettings settings;
    settings.setValue("force_fs_enabled", false);
    if (m_fullscreenCheckbox && m_fullscreenCheckbox->isChecked()) {
        QSignalBlocker block(m_fullscreenCheckbox);
        m_fullscreenCheckbox->setChecked(false);
    }
    if (m_fullscreenAction && m_fullscreenAction->isChecked()) {
        QSignalBlocker block(m_fullscreenAction);
        m_fullscreenAction->setChecked(false);
    }

    FullscreenFindData data;
    data.pid = GetCurrentProcessId();
    EnumWindows(EnumWindowsProcFullscreen, reinterpret_cast<LPARAM>(&data));
    HWND hwnd = data.found;
    if (hwnd) {
        hwnd = GetAncestor(hwnd, GA_ROOT);
        // A maximize request may have left WS_MAXIMIZE set; clear it so the
        // explicit windowed geometry below is honoured (and so the next
        // maximize click is a fresh one, not a "restore").
        if (hwnd && IsZoomed(hwnd)) ShowWindow(hwnd, SW_RESTORE);
        LONG_PTR style = GetWindowLongPtr(hwnd, GWL_STYLE);
        style &= ~WS_POPUP;
        style |= WS_CAPTION | WS_THICKFRAME | WS_SYSMENU
               | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_VISIBLE;
        SetWindowLongPtr(hwnd, GWL_STYLE, style);

        LONG_PTR exStyle = GetWindowLongPtr(hwnd, GWL_EXSTYLE);
        SetWindowLongPtr(hwnd, GWL_EXSTYLE, exStyle & ~WS_EX_TOPMOST);

        // Size down to 80% of *this monitor's* work area (the screen minus the
        // taskbar) and centre it there, so the window comes back on the same
        // display it was fullscreen on (SPI_GETWORKAREA would only know the
        // primary monitor on a multi-screen desk).
        MONITORINFO mi{};
        mi.cbSize = sizeof(mi);
        RECT work{};
        if (GetMonitorInfoW(MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST), &mi)) {
            work = mi.rcWork;
        } else {
            SystemParametersInfoW(SPI_GETWORKAREA, 0, &work, 0);
        }
        int ww = work.right - work.left;
        int wh = work.bottom - work.top;
        if (ww < 200 || wh < 150) {
            work = RECT{0, 0, GetSystemMetrics(SM_CXSCREEN), GetSystemMetrics(SM_CYSCREEN)};
            ww = work.right - work.left;
            wh = work.bottom - work.top;
        }
        int w = ww * 4 / 5;
        int h = wh * 4 / 5;
        int x = work.left + (ww - w) / 2;
        int y = work.top + (wh - h) / 2;
        SetWindowPos(hwnd, HWND_NOTOPMOST, x, y, w, h,
                     SWP_FRAMECHANGED | SWP_SHOWWINDOW);
        SetForegroundWindow(hwnd);
        printf("video window restored to windowed mode %dx%d (monitor %ld,%ld)\n",
               w, h, work.left, work.top);
    }

    // Forget the latched monitor: the next fullscreen picks a screen again
    // (the one the gesture is clicked on, or wherever the window sits).
    m_fsMonitor = nullptr;

    if (m_tray) {
        m_tray->showMessage(
            "uxplay-windows",
            "Switched to windowed mode.\n"
            "Right-click the tray icon to quit, or tick \u201cForce Fullscreen\u201d "
            "in the app window to go fullscreen again.",
            QSystemTrayIcon::Information, 4000);
    }
}

void MainWindow::onAirplayStopped() {
    m_running = false;
    // The video HWND is gone with the stream: disarm the gesture until a new
    // mirror goes fullscreen again, and forget the screen we had latched.
    uninstallExitGestureHook();
    m_fsMonitor = nullptr;
    updateStatus();
    
    if (!m_quitting) {
        qDebug() << "Session ended, restarting server to stay ready...";
        QTimer::singleShot(1000, this, &MainWindow::startServer);
    }
}

void MainWindow::onAirplayError(const QString &message) {
    m_tray->showMessage("uxplay-windows", message, QSystemTrayIcon::Warning, 3000);
}

void MainWindow::toggleAutostart() {
    bool enable = !isAutostartEnabled();
    setAutostart(enable);
    if (m_autostartAction)
        m_autostartAction->setChecked(enable);
    updateStatus();
}

bool MainWindow::isAutostartEnabled() const {
    QSettings reg("HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run", QSettings::NativeFormat);
    return reg.contains("uxplay-windows");
}

void MainWindow::setAutostart(bool enabled) {
    QSettings reg("HKEY_CURRENT_USER\\Software\\Microsoft\\Windows\\CurrentVersion\\Run", QSettings::NativeFormat);
    if (enabled) {
        QString path = QDir::toNativeSeparators(QApplication::applicationFilePath());
        reg.setValue("uxplay-windows", "\"" + path + "\"");
    } else {
        reg.remove("uxplay-windows");
    }
}

void MainWindow::startBluetoothBeacon(const QString &path) {
    if (m_beacon && m_beacon->state() != QProcess::NotRunning)
        return;

    QString exe = QApplication::applicationDirPath() + "/uxplay-bluetooth-beacon.exe";
    if (!QFile::exists(exe)) {
        qDebug() << "uxplay-bluetooth-beacon.exe not found";
        return;
    }

    m_beacon = new QProcess(this);
    m_beacon->setProcessChannelMode(QProcess::MergedChannels);

    connect(m_beacon, &QProcess::readyRead, this, [this]() {
        // Forward beacon logs to our debug console
        qDebug() << "[beacon output]" << m_beacon->readAll().trimmed();
    });

    // Pass the explicit path to the beacon file
    m_beacon->start(exe, {"--path", path});
    qDebug() << "Beacon process started watching:" << path;
}

void MainWindow::stopBluetoothBeacon() {
    if (!m_beacon) return;
    
    qDebug() << "Stopping beacon process";
    if (m_beacon->state() != QProcess::NotRunning) {
        m_beacon->terminate();
        if (!m_beacon->waitForFinished(500)) {
            qDebug() << "Beacon didn't terminate, killing";
            m_beacon->kill();
            m_beacon->waitForFinished(100);
        }
    }
    
    delete m_beacon;
    m_beacon = nullptr;
    qDebug() << "Beacon stopped and cleaned up";
}

void MainWindow::showLicense() {
    QString path = QApplication::applicationDirPath() + "/LICENSE.rtf";
    if (QFile::exists(path)) {
        QDesktopServices::openUrl(QUrl::fromLocalFile(path));
    } else qDebug() << "License file not found:" << path;
}

void MainWindow::quit() {
    qDebug() << "MainWindow::quit() slot called";
    m_quitting = true;
    stopServer();
    stopMdnsDaemon();
    QApplication::quit();
}

void MainWindow::closeEvent(QCloseEvent *event) {
    if (!m_quitting) {
        hide();
        event->ignore();
    } else {
        event->accept();
    }
}

void MainWindow::updateStatus() {
    QString status = m_running ? "Server running" : "Server stopped";
    // Show the exact Bonjour name so the user knows what to look for on the
    // iPhone ("Screen Mirroring" list).
    status += "\nAdvertised as: " + mdnsServiceName();
    m_statusLabel->setText(status);
    m_autostartBtn->setText(isAutostartEnabled() ? "Disable Autostart" : "Enable Autostart");
}

bool MainWindow::isWindowsServicePresent(const std::wstring& serviceName) const {
    SC_HANDLE hSCM = OpenSCManagerW(nullptr, nullptr, SC_MANAGER_CONNECT);
    if (!hSCM) return false;

    SC_HANDLE hSvc = OpenServiceW(hSCM, serviceName.c_str(),
                                  SERVICE_QUERY_STATUS | SERVICE_QUERY_CONFIG);
    if (!hSvc) {
        DWORD err = GetLastError();
        CloseServiceHandle(hSCM);
        return err != ERROR_SERVICE_DOES_NOT_EXIST;
    }

    // Healthy = the service's executable actually exists on disk. A leftover
    // service whose binary was removed (e.g. old install path deleted) would
    // otherwise look "present" while being unable to start, which silently
    // breaks AirPlay discovery.
    bool healthy = true;
    DWORD needed = 0;
    QueryServiceConfigW(hSvc, nullptr, 0, &needed);
    if (needed > 0) {
        std::vector<BYTE> buf(needed);
        LPQUERY_SERVICE_CONFIGW cfg =
            reinterpret_cast<LPQUERY_SERVICE_CONFIGW>(buf.data());
        if (QueryServiceConfigW(hSvc, cfg, needed, &needed) && cfg->lpBinaryPathName) {
            QString bin = QString::fromWCharArray(cfg->lpBinaryPathName).trimmed();
            if (bin.startsWith('"')) {
                int end = bin.indexOf('"', 1);
                if (end > 0) bin = bin.mid(1, end - 1);
            } else {
                int sp = bin.indexOf(' ');
                if (sp > 0) bin = bin.left(sp);
            }
            if (!QFileInfo::exists(bin)) {
                healthy = false;
            }
        }
    }

    CloseServiceHandle(hSvc);
    CloseServiceHandle(hSCM);
    return healthy;
}

bool MainWindow::ensureBonjourServiceInstalled() {
    const std::wstring serviceName = L"Bonjour Service";

    // A running service is not enough: it must point at THIS copy of the
    // package. Otherwise the folder was moved, or another build (an older
    // portable directory, a test copy) installed the service last. Discovery
    // then dies the moment that other folder is deleted — which looks exactly
    // like "iPhone can't find the receiver any more". Re-point it at our own
    // mDNSResponder.exe so the app is relocatable.
    if (isWindowsServicePresent(serviceName)) {
        const QString expected = QDir::toNativeSeparators(
            QCoreApplication::applicationDirPath() + "/mDNSResponder.exe");
        const QString actual = windowsServiceBinaryPath(serviceName);
        if (actual.isEmpty() || actual.compare(expected, Qt::CaseInsensitive) == 0) {
            return true;   // unknown path: leave it alone rather than risk a UAC loop
        }
        qDebug() << "Bonjour service points elsewhere, repairing:" << actual << "->" << expected;
        mdns::MdnsResponder::remove();
        mdns::MdnsResponder::install();
        if (isWindowsServicePresent(serviceName)) {
            qDebug() << "Bonjour service re-pointed at this package";
            return true;
        }
    }

    // No interactive prompt: repairing/installing Bonjour is required for the
    // app to work at all, so just do it. A UAC prompt may appear (mDNSResponder
    // -install self-elevates). If the service exists but is broken (stale
    // binary path), remove it first — plain -install would fail with 1073 and
    // never repair the path.
    int rc = 1;
    if (serviceExistsRaw(serviceName)) {
        mdns::MdnsResponder::remove();   // clean up the broken registration
        rc = mdns::MdnsResponder::install();
    } else {
        rc = mdns::MdnsResponder::install();
    }

    if (isWindowsServicePresent(serviceName)) {
        return true;    // repaired; start the server this run
    }

    // Never block or quit: the window/tray stay up. Show a non-modal balloon
    // instead of a modal MessageBox (which could appear before the window is
    // shown and look like "nothing opened"). Discovery can be retried later.
    if (m_tray) {
        m_tray->showMessage(
            "Bonjour Service",
            "AirPlay discovery needs the Bonjour service; it could not be "
            "installed automatically. The app is still running.",
            QSystemTrayIcon::Warning, 5000);
    }
    return false;
}

// Binary path the Windows SCM has on file for a service (empty when unknown).
QString MainWindow::windowsServiceBinaryPath(const std::wstring& serviceName) const {
    QString result;
    SC_HANDLE hSCM = OpenSCManagerW(nullptr, nullptr, SC_MANAGER_CONNECT);
    if (!hSCM) return result;
    SC_HANDLE hSvc = OpenServiceW(hSCM, serviceName.c_str(), SERVICE_QUERY_CONFIG);
    if (hSvc) {
        DWORD needed = 0;
        QueryServiceConfigW(hSvc, nullptr, 0, &needed);
        if (needed > 0) {
            std::vector<BYTE> buffer(needed);
            auto *cfg = reinterpret_cast<LPQUERY_SERVICE_CONFIGW>(buffer.data());
            if (QueryServiceConfigW(hSvc, cfg, needed, &needed) && cfg->lpBinaryPathName) {
                result = QString::fromWCharArray(cfg->lpBinaryPathName).trimmed();
            }
        }
        CloseServiceHandle(hSvc);
    }
    CloseServiceHandle(hSCM);
    return result;
}

bool MainWindow::serviceExistsRaw(const std::wstring& serviceName) const {
    SC_HANDLE hSCM = OpenSCManagerW(nullptr, nullptr, SC_MANAGER_CONNECT);
    if (!hSCM) return false;
    SC_HANDLE hSvc = OpenServiceW(hSCM, serviceName.c_str(), SERVICE_QUERY_STATUS);
    bool exists = (hSvc != nullptr);
    if (hSvc) CloseServiceHandle(hSvc);
    CloseServiceHandle(hSCM);
    return exists;
}

void MainWindow::restartApplication() {
    m_quitting = true;
    stopServer();

    QString exePath = QApplication::applicationFilePath();
    QStringList args = QCoreApplication::arguments();
    if (!args.isEmpty()) args.removeFirst(); // remove exe path

    QProcess::startDetached(exePath, args);

    // close GUI of current process after a short delay
    QTimer::singleShot(200, qApp, &QCoreApplication::quit);
}
