"""End-to-end acceptance test for the portable package in the user's Desktop.

Focus: "iPhone 连接立刻失败" regression. It verifies the full discovery path the
iPhone actually uses:

  1. the app starts and stays alive,
  2. the Bonjour service is running and points at this package,
  3. the AirPlay port is listening and dnssd is connected to it,
  4. mDNS advertises windows_<COMPUTERNAME> with a REACHABLE LAN address
     (not 169.254.x.x from an idle VPN/Tailscale adapter),
  5. a real RTSP OPTIONS handshake (the iPhone's first packet) returns 200,
  6. the still-wanted features survive: stretch sink + 5-click toggle armed.

Run:  python build_msi/e2e_v8.py
"""

import ctypes
import os
import re
import socket
import subprocess
import time

APP_DIR = os.path.join(os.path.expanduser("~"), "Desktop", "AirPlayReceiver-Portable-v7")
EXE = os.path.join(APP_DIR, "uxplay-windows.exe")

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("  PASS  " if ok else "  FAIL  ") + name + (f"   [{detail}]" if detail else ""))


def lan_ip():
    """Local address of the interface that carries the default route."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def tcp_listening(pid):
    out = subprocess.run(["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
                         errors="replace").stdout
    ports = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[-1] == str(pid) and parts[3].upper() == "LISTENING":
            ports.append(int(parts[1].rsplit(":", 1)[-1]))
    return ports


def main():
    print(f"exe = {EXE}")
    if not os.path.isfile(EXE):
        print("MISSING PACKAGE")
        return 1

    subprocess.run(["taskkill", "/F", "/IM", "uxplay-windows.exe"],
                   capture_output=True, text=True)
    time.sleep(1.5)

    creation = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen([EXE], cwd=APP_DIR, close_fds=True, creationflags=creation)

    alive = []
    for waited in (5, 10, 20):
        time.sleep(waited - (alive[-1][0] if alive else 0))
        alive.append((waited, proc.poll() is None))
    check("process alive through 20s", all(a for _, a in alive), str(alive))

    pid = proc.pid

    # --- Bonjour service -----------------------------------------------------
    out = subprocess.run(["sc", "query", "Bonjour Service"], capture_output=True,
                         text=True, errors="replace").stdout
    check("Bonjour service RUNNING", "RUNNING" in out)
    reg = subprocess.run(["reg", "query", r"HKLM\SYSTEM\CurrentControlSet\Services\Bonjour Service",
                          "/v", "ImagePath"], capture_output=True, text=True, errors="replace").stdout
    check("service binPath points at this package", APP_DIR.replace("/", "\\").lower() in reg.lower(),
          reg.strip().splitlines()[-1][:90] if reg.strip() else "")

    # --- engine ports --------------------------------------------------------
    ports = [p for p in tcp_listening(pid) if p not in (0, 5354)]
    airplay_port = max(ports) if ports else 0
    check("engine listening on its AirPlay port", bool(ports), str(ports))

    net = subprocess.run(["netstat", "-ano"], capture_output=True, text=True,
                         errors="replace").stdout
    dnssd_links = len([l for l in net.splitlines()
                       if ":5354" in l and "ESTABLISHED" in l and l.split()[-1] == str(pid)])
    check("dnssd registered (ESTABLISHED to Bonjour 5354)", dnssd_links >= 1, f"{dnssd_links} links")

    # --- mDNS advertisement --------------------------------------------------
    from zeroconf import Zeroconf

    want_name = "windows_" + os.environ.get("COMPUTERNAME", "")
    zc = Zeroconf()
    info = None
    try:
        for _ in range(8):
            info = zc.get_service_info("_airplay._tcp.local.",
                                       f"{want_name}._airplay._tcp.local.", timeout=2500)
            if info:
                break
            time.sleep(1.5)
        check(f"advertised as {want_name}", info is not None,
              info.name if info else "not found")

        addrs = info.parsed_addresses() if info else []
        v4 = [a for a in addrs if ":" not in a]
        check("advertises the LAN address", lan_ip() in v4, str(v4))
        check("no APIPA/unreachable address advertised",
              not any(a.startswith("169.254.") for a in v4), str(v4))
    finally:
        zc.close()

    # --- RTSP handshake (what the iPhone sends first) ------------------------
    ok_rtsp = False
    detail = ""
    if airplay_port:
        req = ("OPTIONS * RTSP/1.0\r\nCSeq: 1\r\nUser-Agent: AirPlay/540.31\r\n"
               "Apple-Challenge: AAAAAAAAAAAAAAAAAAAAAAAA\r\n\r\n")
        for ip in [lan_ip()]:
            s = socket.socket()
            s.settimeout(6)
            try:
                s.connect((ip, airplay_port))
                s.sendall(req.encode())
                data = s.recv(2048).decode("utf-8", "replace")
                ok_rtsp = data.startswith("RTSP/1.0 200")
                detail = data.split("\r\n")[0]
            except OSError as exc:
                detail = str(exc)
            finally:
                s.close()
    check("RTSP OPTIONS handshake returns 200", ok_rtsp, detail)

    # --- wanted features still present --------------------------------------
    startup_log = os.path.join(os.environ.get("TEMP", "."), "uxplay_startup.log")
    log_text = ""
    try:
        with open(startup_log, "r", encoding="utf-8", errors="replace") as fh:
            log_text = fh.read()[-20000:]
    except OSError:
        pass
    check("sink keeps stretch + native fullscreen",
          "force-aspect-ratio=false" in log_text and "fullscreen=true" in log_text)
    check("no dnssd -65563 registration error", "-65563" not in log_text)
    check("5-click toggle feature compiled in", exe_mentions_gesture(APP_DIR))

    subprocess.run(["taskkill", "/F", "/IM", "uxplay-windows.exe"],
                   capture_output=True, text=True)

    passed = sum(1 for _, ok, _ in results if ok)
    print(f"\nRESULT {passed}/{len(results)}")
    return 0 if passed == len(results) else 1


def exe_mentions_gesture(app_dir):
    """Cheap presence check: the binary still carries the gesture strings."""
    try:
        with open(os.path.join(app_dir, "uxplay-windows.exe"), "rb") as fh:
            blob = fh.read().lower()
        return b"gesture" in blob
    except OSError:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
