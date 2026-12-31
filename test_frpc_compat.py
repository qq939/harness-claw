# -*- coding: utf-8 -*-
"""TDD 校验：2026-12-31 frpc 拆分后，hermit-claw 只管理 harness 自己的 frpc。

覆盖点：
  1) control/app.py 指向 frpc-harness.ini，重启容器为 hermit-frpc，端口只管理 <20000。
  2) resolve_frpc_config_path() 按 FRPC_CONFIG_FILE 动态探测实际目录。
  3) frpc_sync() 把 >=20000 的端口标记 delegated，不写进 harness 配置。
  4) docker-compose.yml 的 control 挂载项目 ./frp；frpc 服务挂载 ./frp:/etc/frp。
  5) 线上不变量：hermit-frpc 的 StartedAt 不能早于 frpc-harness.ini 的 mtime。

超时机制：整个校验在守护线程中执行，主线程 join(timeout)，超时判失败。
"""
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
import subprocess

TIMEOUT_SECONDS = 60
ROOT = os.path.dirname(os.path.abspath(__file__))

failures = []


def check(name, ok):
    print(("[PASS] " if ok else "[FAIL] ") + name, flush=True)
    if not ok:
        failures.append(name)


def read(rel):
    p = os.path.join(ROOT, rel)
    with open(p, "r", encoding="utf-8") as f:
        return f.read()


def run():
    app = read("control/app.py")
    compose = read("docker-compose.yml")

    # 1) 路径 / 文件名 / 容器名 / 端口归属
    check("control FRPC_PATH frp dir", 'FRPC_PATH = "/Users/jimjiang/Downloads/frp"' in app)
    check("control FRPC_ALT_PATH fallback", 'FRPC_ALT_PATH = "/Users/jimjiang/Downloads/frpc"' in app)
    check("control config file frpc-harness.ini", 'FRPC_CONFIG_FILE = "frpc-harness.ini"' in app)
    check("control frpc container hermit-frpc", 'FRPC_CONTAINER_DEFAULT = "hermit-frpc"' in app)
    check("control managed port ceiling 20000", 'FRPC_MANAGED_MAX_PORT = 20000' in app)

    # 2) 动态探测函数
    check("control has resolve_frpc_config_path", "def resolve_frpc_config_path" in app)
    check("control resolve probes FRPC_CONFIG_FILE", "os.path.join(d, FRPC_CONFIG_FILE)" in app)
    check("control no longer hardcodes frpc.ini", '"frpc.ini"' not in app)
    check("control no fixed FRPC_CONFIG_PATH", "FRPC_CONFIG_PATH" not in app)

    # 3) 重启与端口过滤
    restart_body = app.split("def _frpc_restart_verified")[1].split("\n    def ")[0]
    check("restart uses hermit-frpc container", "containers.get(_frpc_container_name())" in restart_body)
    check("restart still calls container.restart()", "container.restart()" in restart_body)
    check("control filters 2xxxx ports", "def _is_harness_frpc_port" in app and "delegated" in app)
    check("add_frpc_rule still syncs", "return frpc_sync(add_ports=[port]" in app)

    # 4) docker-compose 挂载
    #    2026-12-31：control 只挂项目内 ./frp；harness frpc 服务也挂 ./frp:/etc/frp。
    check("compose mounts project frp into control", "./frp:/Users/jimjiang/Downloads/frp" in compose)
    check("compose control drops ../frpc", "../frpc:/Users/jimjiang/Downloads/frpc" not in compose)
    check("compose control drops ../frp", "../frp:/Users/jimjiang/Downloads/frp" not in compose)
    check("compose frpc service mounts ./frp", "./frp:/etc/frp" in compose)
    check("compose frpc service is hermit-frpc", "container_name: hermit-frpc" in compose)
    active = [l for l in compose.splitlines() if not l.strip().startswith("#")]
    check("compose has no active ${PWD} dependency", all("${PWD}" not in l for l in active))

    # 5) 线上不变量：hermit-frpc 载入的配置不能比 frpc-harness.ini 旧
    run_live_freshness()


def _parse_iso(s):
    s = (s or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if "." in s:
        head, rest = s.split(".", 1)
        for sep in ("+", "-"):
            if sep in rest:
                frac, tz = rest.split(sep, 1)
                tz = sep + tz
                break
        else:
            frac, tz = rest, ""
        s = head + "." + frac[:6] + tz
    return datetime.fromisoformat(s)


def run_live_freshness():
    """hermit-frpc.StartedAt 必须 >= frpc-harness.ini 的 mtime（否则配置改了没加载）。"""
    ini = None
    for cand in (os.path.join(os.path.expanduser("~"), "Downloads", "hermitclaw", "frp", "frpc-harness.ini"),
                 os.path.join(os.path.expanduser("~"), "Downloads", "frp", "frpc-harness.ini")):
        if os.path.isfile(cand):
            ini = cand
            break
    if not ini:
        print("[SKIP] frpc freshness (本机找不到 frpc-harness.ini)", flush=True)
        return
    try:
        p = subprocess.run(["docker", "inspect", "hermit-frpc", "--format", "{{.State.StartedAt}}"],
                           capture_output=True, timeout=30)
        started = _parse_iso((p.stdout or b"").decode("utf-8", "replace"))
    except Exception as e:
        print("[SKIP] frpc freshness (docker 不可用: %s)" % e, flush=True)
        return
    mtime = datetime.fromtimestamp(os.path.getmtime(ini), tz=timezone.utc)
    # 给几秒余量：同一秒内的写入/重启不该误报
    check("hermit-frpc loaded config no older than frpc-harness.ini", started >= mtime - timedelta(seconds=5))
    print("   -> hermit-frpc started %s / frpc-harness.ini mtime %s" % (started.isoformat(), mtime.isoformat()), flush=True)


if __name__ == "__main__":
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(TIMEOUT_SECONDS)
    if t.is_alive():
        print("FAIL: test timed out after %ds" % TIMEOUT_SECONDS, flush=True)
        sys.exit(1)
    if failures:
        print("FAILED (%d): %s" % (len(failures), ", ".join(failures)), flush=True)
        sys.exit(1)
    print("ALL CHECKS PASSED", flush=True)
    sys.exit(0)
