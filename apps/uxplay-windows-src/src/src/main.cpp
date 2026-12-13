#include "mainwindow.h"
#include <QApplication>
#include <QMessageBox>
#include <QSystemTrayIcon>
#include <QDir>
#include <QProcessEnvironment>
#include <QIcon>
#include <QDateTime>
#include <QFile>
#include <QTextStream>
#include <QMutex>

#ifdef _WIN32
#include <windows.h>
#include <cstdio>
#include <io.h>
#include <share.h>
#endif

// Optional diagnostics: only active when env UXPLAY_DEBUG_LOG=1 is set.
// Production users never generate logs; the test harness enables it.
static QMutex g_logMutex;
static QString g_logPath;
static bool g_logEnabled = false;

static void logLine(const QString &s) {
    if (!g_logEnabled) return;
    QMutexLocker lock(&g_logMutex);
    QFile f(g_logPath);
    if (f.open(QIODevice::Append | QIODevice::Text | QIODevice::WriteOnly)) {
        QTextStream ts(&f);
        ts << QDateTime::currentDateTime().toString("hh:mm:ss.zzz") << " " << s << "\n";
        f.close();
    }
}

static void qtMessageHandler(QtMsgType type, const QMessageLogContext &, const QString &msg) {
    QString lvl;
    switch (type) {
        case QtDebugMsg: lvl = "DBG"; break;
        case QtInfoMsg: lvl = "INF"; break;
        case QtWarningMsg: lvl = "WRN"; break;
        case QtCriticalMsg: lvl = "CRT"; break;
        case QtFatalMsg: lvl = "FTL"; break;
    }
    logLine("[" + lvl + "] " + msg);
}

int main(int argc, char *argv[]) {
#ifdef _WIN32
    if (AttachConsole(ATTACH_PARENT_PROCESS)) {
        FILE* fp;
        freopen_s(&fp, "CONOUT$", "w", stdout);
        freopen_s(&fp, "CONOUT$", "w", stderr);
        freopen_s(&fp, "CONIN$", "r", stdin);
        std::ios::sync_with_stdio();
    }
#endif

    {
        QByteArray dbg = qgetenv("UXPLAY_DEBUG_LOG");
        if (dbg == "1") {
            g_logEnabled = true;
            g_logPath = QDir::tempPath() + "/uxplay_startup.log";
            QFile::remove(g_logPath);
            qInstallMessageHandler(qtMessageHandler);
            logLine("=== main() entered (debug log on) ===");
#ifdef _WIN32
            QString nativeLog = QDir::tempPath() + "/uxplay_native.log";
            // Open ONCE with _SH_DENYNO and point both stdout and stderr at that
            // handle. The old two freopen() calls opened the same path twice
            // with an exclusive share mode, which made the log unreadable while
            // the app was running (broke diagnostics and the e2e tests).
            QFile::remove(nativeLog);
            FILE *nf = _fsopen(nativeLog.toLocal8Bit().constData(), "w", _SH_DENYNO);
            logLine(QString("native log open: ") + (nf ? "ok" : "FAILED") + " " + nativeLog);
            if (nf) {
                _dup2(_fileno(nf), _fileno(stdout));
                _dup2(_fileno(nf), _fileno(stderr));
                setvbuf(stdout, nullptr, _IONBF, 0);
                setvbuf(stderr, nullptr, _IONBF, 0);
            }
#endif
        }
    }

    QApplication app(argc, argv);
    logLine("QApplication constructed");
    app.setOrganizationName("leapbtw");
    app.setApplicationName("uxplay-windows");
    app.setWindowIcon(QIcon(QApplication::applicationDirPath() + "/resources/icon.ico"));
    logLine("appPath=" + QApplication::applicationDirPath());

    QString pluginPath = QDir::toNativeSeparators(QApplication::applicationDirPath() + "/lib/gstreamer-1.0");
    qputenv("GST_PLUGIN_PATH", pluginPath.toUtf8());
    logLine("GST_PLUGIN_PATH=" + pluginPath);

    QProcessEnvironment env = QProcessEnvironment::systemEnvironment();
    QString path = QDir::toNativeSeparators(QApplication::applicationDirPath()) + ";" + env.value("PATH");
    qputenv("PATH", path.toUtf8());

    app.setQuitOnLastWindowClosed(false);
    QObject::connect(&app, &QCoreApplication::aboutToQuit, []() {
        logLine("aboutToQuit signal emitted");
    });

    bool trayOk = QSystemTrayIcon::isSystemTrayAvailable();
    logLine(QString("tray available=") + (trayOk ? "yes" : "no"));

    MainWindow window;
    logLine("MainWindow constructed");

    // Always show the main window on launch so the user immediately sees the
    // app (status, fullscreen toggle, renderer). Closing it hides to tray.
    window.setWindowTitle("AirPlay \xe5\x85\xa8\xe5\xb1\x8f\xe6\x8e\xa5\xe6\x94\xb6\xe5\x99\xa8");
    window.showNormal();
    window.raise();
    window.activateWindow();
    logLine("main window shown");

    logLine("entering app.exec()");
    int rc = app.exec();
    logLine("app.exec() returned " + QString::number(rc));
    return rc;
}
