#pragma once

#include <string>

#include <QLabel>
#include <QMainWindow>
#include <QComboBox>
#include <QPushButton>
#include <QSystemTrayIcon>
#include <QProcess>
#include <QCheckBox>
#include <QMessageBox>

class QMenu;
class QAction;
class AirPlayWorker;

class MainWindow : public QMainWindow {
    Q_OBJECT

public:
    explicit MainWindow(QWidget *parent = nullptr);
    ~MainWindow() override;

    // Called from the low-level mouse hook (see ExitGestureMouseProc). Kept
    // public because the hook callback is a free function.
    void handleExitGestureClick(int screenX, int screenY);

protected:
    void closeEvent(QCloseEvent *event) override;

private slots:
    void onTrayActivated(QSystemTrayIcon::ActivationReason reason);
    void toggleAutostart();
    void showLicense();
    void openSettingsFile();
    void openListArgsFile();
    void quit();
    void onAirplayStarted();
    void onAirplayStopped();
    void onAirplayError(const QString &message);
    void toggleBle(bool checked); // bluetooth
    void toggleForceFullscreen(bool checked);
    void onRendererChanged(int index);
    void enforceVideoWindowFullscreen(); // force borderless topmost fullscreen on the GStreamer video HWND
    void latchFullscreenMonitor(void *hintMonitor = nullptr); // pick the ONE screen to fill (HMONITOR)
    void enterFullscreenMode();          // windowed: 5-click toggle -> stretched fullscreen
    void exitToWindowedMode();           // 5-click toggle / tray: restore a normal closable window
    void ensureVideoWindowResizable();   // windowed: keep caption + free resize borders
    bool videoWindowExists();


private:
    void bringUpAirplay();    // show-first: ensure Bonjour, then start the engine
    void startServer();
    void stopServer();
    void startMdnsDaemon();   // last-resort: bundled mDNSResponder -server (no service/UAC)
    void stopMdnsDaemon();
    void setupTray();
    void setupUI();
    void updateStatus();
    void startBluetoothBeacon(const QString &path);
    void stopBluetoothBeacon();
    void applyRendererAndFullscreenArgs(QStringList &args);
    bool isForceFullscreenEnabled() const;
    void installExitGestureHook();    // low-level mouse hook for the 5-click escape
    void uninstallExitGestureHook();

    QProcess *m_beacon = nullptr;
    QProcess *m_mdns = nullptr;   // bundled Bonjour daemon (portable mode)
    QTimer *m_fullscreenTimer = nullptr;
    void *m_fsMonitor = nullptr;   // latched single monitor for fullscreen (HMONITOR)

    QStringList getArgumentsFromFile();
    QString mdnsServiceName();   // stable "windows_<ComputerName>" Bonjour name
    void ensureSettingsFileExists();
    bool ensureBonjourServiceInstalled();
    bool isWindowsServicePresent(const std::wstring &serviceName) const;
    bool serviceExistsRaw(const std::wstring &serviceName) const;
    QString windowsServiceBinaryPath(const std::wstring &serviceName) const;
    void restartApplication();

    bool isAutostartEnabled() const;
    void setAutostart(bool enabled);

    QCheckBox *m_bleCheckbox = nullptr;
    QCheckBox *m_fullscreenCheckbox = nullptr;
    QComboBox *m_rendererCombo = nullptr;
    QSystemTrayIcon *m_tray = nullptr;
    QMenu *m_trayMenu = nullptr;
    QAction *m_autostartAction = nullptr;
    QAction *m_statusAction = nullptr;
    QAction *m_fullscreenAction = nullptr;   // tray: Fullscreen <-> Windowed

    QPushButton *m_autostartBtn = nullptr;
    QPushButton *m_settingsBtn = nullptr;
    QPushButton *m_listargsBtn = nullptr;
    QPushButton *m_licenseBtn = nullptr;
    QLabel *m_statusLabel = nullptr;

    AirPlayWorker *m_worker = nullptr;

    bool m_running = false;
    bool m_quitting = false;
};
