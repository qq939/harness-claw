# -*- coding: utf-8 -*-
"""TDD 校验：control 创建/重建容器时，把宿主机 tools 目录挂载到每个容器卡片工作目录下。

覆盖点：
  1) control/app.py 声明 HOST_TOOLS_ROOT_ENV = "HOST_TOOLS_ROOT"、TOOLS_MOUNT_SUBDIR = "tools"。
  2) derive_host_tools_root()：由 <harness>/workspaces 推导 <harness>/tools；
     对 control 容器内的挂载点 "/workspaces" 返回 ""（不返回错误的 "/tools"）。
  3) _build_runtime_volumes 里 tools 挂载存在、只读、路径用 project_path_for_agent_type()+"/tools"，
     且 "/tools" 这种容器内路径会直接报错而不是静默挂错。
  4) _build_runtime_env 用 GIT_CONFIG_* 把 credential.helper 指到 tools/.git-credentials。
  5) Python 语法编译通过。

超时机制：整个校验在守护线程中执行，主线程 join(timeout)，超时判失败。
"""
import os
import sys
import threading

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

    # 1) 全局常量
    check("declares HOST_TOOLS_ROOT_ENV", 'HOST_TOOLS_ROOT_ENV = "HOST_TOOLS_ROOT"' in app)
    check("declares TOOLS_MOUNT_SUBDIR", 'TOOLS_MOUNT_SUBDIR = "tools"' in app)
    check("declares GIT_CREDENTIALS_FILENAME", 'GIT_CREDENTIALS_FILENAME = ".git-credentials"' in app)

    # 2) 推导函数不再制造 "/tools"
    check("has derive_host_tools_root()", "def derive_host_tools_root(" in app)
    check("derive uses env override", 'os.environ.get(HOST_TOOLS_ROOT_ENV) or ""' in app)
    check("derive rejects container mount point", 'if not parent or parent in ("/", ""):' in app)
    check("both call sites use derive_host_tools_root",
          app.count("derive_host_tools_root(host_ws)") >= 1
          and app.count("derive_host_tools_root(_self_roots[1])") >= 1)

    # 3) tools 挂载（只读、固定子目录）
    tools_bind = ('f"{host_tools_root}": {"bind": project_path_for_agent_type(agent_type) '
                  '+ "/" + TOOLS_MOUNT_SUBDIR, "mode": "ro"}')
    check("volumes mount tools ro at <project>/tools", tools_bind in app)
    check("volumes reject bad host tools root",
          '_is_host_abs_path(host_tools_root) or host_tools_root.rstrip("/").lower() == "/tools"' in app)
    check("host abs path accepts windows drive", 're.match(r"^[A-Za-z]:/", path)' in app)

    # 4) 凭据只读可用（env 注入 credential helper）
    check("env sets GIT_CONFIG_COUNT", 'env_vars["GIT_CONFIG_COUNT"] = "1"' in app)
    check("env sets credential.helper", 'env_vars["GIT_CONFIG_KEY_0"] = "credential.helper"' in app)
    check("env points helper at tools creds",
          'store --file=%s/%s' in app and "GIT_CREDENTIALS_FILENAME" in app)

    # 5) 语法编译
    import py_compile
    try:
        py_compile.compile(os.path.join(ROOT, "control/app.py"), doraise=True)
        check("compile control/app.py", True)
    except Exception as e:
        check("compile control/app.py", False)
        print("   -> %s" % e, flush=True)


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
