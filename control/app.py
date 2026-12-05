INITIAL_MESSAGE = "本项目非回合对话模式，对话后必须交付完整代码与交付件，使命必达。禁止中途确认，禁止未完成中断。禁止进入plan模式，直接行动，立刻调用工具，只输出结果。优先使用`Glob`/`Grep`工具代替`Read`工具。你负责的是完整的开发、测试、发现bug、变更的流程，项目是web app 8082（端口号），web app 8082所在的目录是/home/agent/.{agent}/workspace/project，如果project文件夹有web app，请查看启动脚本是否存在，/home/agent/.{agent}/workspace/project/user_start.sh。如果不存在启动脚本，请立即写好启动脚本user_start.sh，输出日志到当前目录下的logs/start.log。并且整理日志文件logs/agent_tui.log里的主要内容，梳理出项目构建的结构和细节，总结最后3轮对话的内容。项目所有惯例信息都在systemreadme.md中记载，最后更新项目README.md和项目SKILL.md。"
# FRPC_PATH / FRPC_ALT_PATH: frpc 配置目录（容器内路径，由 docker-compose.yml 把宿主机 ../frpc 与 ../frp 挂载进来）。
# 兼容 frp 与 frpc 两种目录：宿主机 frpc.ini 可能位于 frp 或 frpc 目录，优先使用实际存在的那个。
# 使用位置：resolve_frpc_config_path()（探测 frpc.ini 实际位置，约 L202）；add_frpc_rule()（写入端口映射规则）。
FRPC_PATH = "/Users/jimjiang/Downloads/frpc"
FRPC_ALT_PATH = "/Users/jimjiang/Downloads/frp"

def _d(tag, msg):
    """Debug 日志：写入 /logs/hermit/debug.log"""
    try:
        log_path = "/logs/hermit/debug.log"
        ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [{tag}] {msg}\n")
    except Exception:
        pass

import json
import logging
import os
import re
import sys
import subprocess
import base64
import tempfile
import uuid
import threading
import time
from datetime import datetime, timezone, timedelta
from io import BytesIO
import urllib.request
from urllib.request import urlopen, Request
from urllib.error import URLError, HTTPError

import docker
from docker.types import LogConfig
from flask import Flask, jsonify, make_response, request, send_file
from flask_sock import Sock
from tools.hub import registry as tools_hub

log = logging.getLogger("harness.control")

# 注册表共享路径：control 面板与 19081 Hub 卡片必须读写同一份 tools_registry.json。
#   - control 容器：./config 挂到 /config → 用 /config/registry/tools_registry.json
#   - agent 卡片：宿主机 config/registry 挂到卡片的 /config → 用默认 /config/tools_registry.json
# 两者指向宿主机同一个文件 config/registry/tools_registry.json（建卡片时挂载，见 _registry_volume）。
tools_hub.TOOLS_REGISTRY_PATH = (os.environ.get("TOOLS_REGISTRY_PATH")
                                 or "/config/registry/tools_registry.json")

# GLOBAL PARAMETERS
# Used in find_next_port (line 76) as the first generated agent host port.
START_HOST_PORT = 19081
# Used in find_next_port (line 76) as the upper bound for generated host ports.
END_HOST_PORT = 19999
# TOOLS_HUB_PORT: 工具 Hub 宿主机端口（19081），由独立容器 19081-hub 提供对接文档首页 + /api/tools 接口
TOOLS_HUB_PORT = 19081
# Used in create_agent (line 123) and API responses to enforce fixed in-container service port.
SERVICE_PORT = 8082
# Used in helper filters (line 52, 67) to identify containers created by this control plane.
MANAGED_LABEL_KEY = "hermit.managed"
# Used in create_agent (line 139) to mark new containers as managed by this control plane.
MANAGED_LABEL_VALUE = "true"
# Used in create_agent (line 127, 144) and validation to map UI type to image/config directory.
AGENT_SPECS = {
    "claude": {"image": "hermit-agent-claude:latest", "config_subdir": "claude"},
    "ollama": {"image": "hermit-agent-ollama:latest", "config_subdir": "ollama"},
    "openclaw@2026.2.9": {"image": "hermit-agent-openclaw-2026.2.9:latest", "config_subdir": "openclaw"},
}
# R34：harness 与 hermit 必须使用同一套新建/重建参数模型（字段名/默认值/校验一致）。
# 版本号改动时两边 control/app.py 必须同步；/api/container-param-schema 可直接对照。
CONTAINER_PARAM_SCHEMA_VERSION = 1
DEFAULT_CPU_PERCENT = 80
HLS_TIMEOUT_SECONDS = 180
CONTAINER_PARAM_SCHEMA = {
    "version": CONTAINER_PARAM_SCHEMA_VERSION,
    "fields": [
        {"name": "name", "label": "名称", "type": "string", "required_on_create": True},
        {"name": "type", "label": "类型", "type": "select", "options": list(AGENT_SPECS)},
        {"name": "image", "label": "镜像/分支", "type": "image", "default": ""},
        {"name": "branch", "label": "代码分支", "type": "string", "default": ""},
        {"name": "host_port", "label": "端口", "type": "int", "min": 19081, "max": 19999},
        {"name": "mounts", "label": "挂载", "type": "mounts", "default": []},
        {"name": "cpu_percent", "label": "CPU 限制(%)", "type": "int", "min": 0, "max": 100,
         "default": DEFAULT_CPU_PERCENT},
        {"name": "env", "label": "环境变量", "type": "env", "default": {}},
        {"name": "hls_enabled", "label": "HLS 全量", "type": "bool", "default": True},
    ],
    "defaults": {"cpu_percent": DEFAULT_CPU_PERCENT, "hls_enabled": True,
                 "hls_timeout_seconds": HLS_TIMEOUT_SECONDS},
}
# Used in API handlers (line 259, 300, 310) as default line count shown in each card.
DEFAULT_TAIL_LINES = 200
# Used in _safe_name_part (line 92) to sanitize user-provided agent names.
NAME_SANITIZE_PATTERN = re.compile(r"[^a-zA-Z0-9_-]+")
COMMIT_HASH_PATTERN = re.compile(r"^[0-9a-fA-F]{4,40}$")
# Used in create_agent (line 132) and api_command (line 247) so container startup and exec run as non-root agent user.
AGENT_RUNTIME_USER = "agent"
# Used in create_app (line 46-50) and create_agent (line 118-130) to translate in-container paths to actual host bind mount paths when creating new containers via Docker socket.
HOST_CONFIG_ROOT_ENV = "HOST_CONFIG_ROOT"
# Used in create_app (line 46-50) and create_agent (line 118-130) to translate in-container paths to actual host bind mount paths when creating new containers via Docker socket.
HOST_WORKSPACES_ROOT_ENV = "HOST_WORKSPACES_ROOT"
# HOST_TOOLS_ROOT_ENV: 宿主机 tools 目录环境变量名，用于把 tools 源码挂载到每个容器卡片工作目录下。
# 使用位置：create_app（解析 app.config["HOST_TOOLS_ROOT"]，约 L154）；create_agent / recreate_agent（读取 host_tools_root 并挂载 volume）。
HOST_TOOLS_ROOT_ENV = "HOST_TOOLS_ROOT"

# ---------------------------------------------------------------------------
# 今日花费：在卡片容器里扫今天的会话 jsonl，按 DeepSeek 官方分时价折算人民币。
# 价格（元/百万 tokens，2026-10 官方页）：
#   输入·缓存命中 0.02(谷)/0.04(峰)；输入·未命中 1(谷)/2(峰)；输出 4(谷)/8(峰)
#   峰时 = 北京时间周一至周五 9:00-12:00、14:00-18:00，其余为谷时（半价）
# 为什么不走 run_claude.js 记账：一次 --print 可能包含几十次工具调用（每轮一次 API），
# 只有会话 jsonl 里才有完整的分轮 usage；而且这里只读不写，不碰发消息链路。
# ---------------------------------------------------------------------------
USAGE_REFRESH_SECONDS = 300
# 每张卡片每天的花费上限（人民币，按下游 usage 估算）。达到即熔断：面板红灯 + 拒绝再发消息。
CARD_DAILY_LIMIT = float(os.environ.get("CARD_DAILY_LIMIT", "10"))
CARD_STATE_PATH = "/home/agent/.claude/workspace/project/logs/agent_state.json"


def read_card_agent_state(container):
    """读卡片里 run_claude.js 写的状态文件；读不到返回 None。"""
    try:
        res = container.exec_run(["cat", CARD_STATE_PATH], user=AGENT_RUNTIME_USER)
        if getattr(res, "exit_code", 1) == 0:
            raw = (res.output or b"").decode("utf-8", "replace").strip()
            data = json.loads(raw) if raw else None
            return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


def card_billing_state(container, usage):
    """返回 (状态文件, 是否卡死, 是否超今日限额, 是否 48h 超时)。"""
    st = read_card_agent_state(container) or {}
    cost = (usage or {}).get("cost")
    over = bool(cost is not None and CARD_DAILY_LIMIT > 0 and float(cost) >= CARD_DAILY_LIMIT)
    stuck = (st.get("state") == "stuck")
    timed_out = (st.get("state") == "timeout")
    return st, stuck, over, timed_out


def _card_over_limit(container_name):
    """给「发消息」用的轻量判断：只看 usage 缓存（5 分钟刷新一次）。"""
    try:
        with _USAGE_LOCK:
            usage = dict(_USAGE_CACHE.get(container_name) or {}) or None
        cost = (usage or {}).get("cost")
        return bool(cost is not None and CARD_DAILY_LIMIT > 0 and float(cost) >= CARD_DAILY_LIMIT)
    except Exception:
        return False
USAGE_SCAN_JS = r"""
const fs=require("fs"),path=require("path"),os=require("os");
const roots=[path.join(os.homedir(),".claude","projects")];
try{for(const h of fs.readdirSync("/home")){roots.push(path.join("/home",h,".claude","projects"));}}catch(e){}
const todayBj=new Date(Date.now()+8*3600000).toISOString().slice(0,10);
const dayStart=Date.parse(todayBj+"T00:00:00+08:00");
const seen=new Set(),files=[];
for(const r of roots){
  if(!fs.existsSync(r))continue;
  let ds=[];try{ds=fs.readdirSync(r);}catch(e){continue;}
  for(const d of ds){
    const dd=path.join(r,d);try{if(!fs.statSync(dd).isDirectory())continue;}catch(e){continue;}
    let names=[];try{names=fs.readdirSync(dd);}catch(e){continue;}
    for(const f of names){
      if(!f.endsWith(".jsonl"))continue;
      const p=path.join(dd,f);
      if(seen.has(p))continue;
      seen.add(p);
      try{if(fs.statSync(p).mtimeMs<dayStart)continue;}catch(e){continue;}
      files.push(p);
    }
  }
}
let turns=0,fresh=0,cached=0,out=0,cost=0;
for(const p of files){
  let lines=[];try{lines=fs.readFileSync(p,"utf8").split("\n");}catch(e){continue;}
  for(const line of lines){
    if(!line)continue;
    let o;try{o=JSON.parse(line);}catch(e){continue;}
    const u=(o.message&&o.message.usage)||o.usage;
    if(!u||u.input_tokens==null)continue;
    const t=Date.parse(o.timestamp||"");
    if(!t||t<dayStart)continue;
    const bj=new Date(t+8*3600000),h=bj.getUTCHours(),dw=bj.getUTCDay();
    const peak=dw>=1&&dw<=5&&((h>=9&&h<12)||(h>=14&&h<18));
    const fi=u.input_tokens||0,cr=u.cache_read_input_tokens||0,ou=u.output_tokens||0;
    turns++;fresh+=fi;cached+=cr;out+=ou;
    cost+=(fi*(peak?2:1)+cr*(peak?0.04:0.02)+ou*(peak?8:4))/1e6;
  }
}
console.log(JSON.stringify({turns,fresh,cached,out,cost:cost,files:files.length,day:todayBj}));
"""

_USAGE_CACHE = {}
_USAGE_LOCK = threading.Lock()


def agent_type_of(container):
    """卡片类型：先看 hermit.agent_type 标签，再退回 compose service。"""
    labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or (getattr(container, "labels", {}) or {})
    agent_type = labels.get("hermit.agent_type", "")
    if not agent_type:
        svc = labels.get("com.docker.compose.service") or ""
        agent_type = f"compose/{svc}" if svc else "unknown"
    return agent_type


def scan_card_usage(container, agent_type):
    """在卡片容器内扫今天的 usage，返回 {turns,fresh,cached,out,cost,...}；失败返回 None。"""
    if agent_type not in ("claude", "ollama"):
        return None
    try:
        res = container.exec_run(["node", "-e", USAGE_SCAN_JS], user=AGENT_RUNTIME_USER)
    except Exception:
        return None
    if getattr(res, "exit_code", 1) != 0:
        return None
    raw = (getattr(res, "output", b"") or b"").decode("utf-8", errors="replace").strip().splitlines()
    for line in reversed(raw):
        try:
            data = json.loads(line)
        except Exception:
            continue
        if isinstance(data, dict) and "cost" in data:
            data["cost"] = round(float(data.get("cost") or 0), 2)
            return data
    return None


# ---------------------------------------------------------------------------
# 思考程度（effort level）：面板右上角 高/中/低 三档
#   CLI 只认 CLAUDE_CODE_EFFORT_LEVEL（单数，值 low|medium|high）；
#   以前 settings.json 里写的 CLAUDE_CODE_EFFORT_LEVELS（复数）是无效键。
# 生效路径：容器每次启动都会把 /agent-config（= 宿主机 config/claude/）复制到
#   ~/.claude/，所以「写宿主机 settings.json* → 重启卡片」即可换档。
# 关键：不能把它注入容器进程 env —— 进程 env 优先于 settings.json，
#   一旦在创建时冻住，重启就永远改不了。create/recreate 处会主动 pop 掉。
# ---------------------------------------------------------------------------
THINKING_LEVEL_ENV = "CLAUDE_CODE_EFFORT_LEVEL"
THINKING_LEVELS = ("high", "medium", "low")
THINKING_LEVEL_LABELS = {"high": "高", "medium": "中", "low": "低"}

# ---------------------------------------------------------------------------
# WebSocket 鉴权
#   所有 ws 接口都必须带 ?token=<WS_TOKEN>，否则直接关闭连接。
#   WS_TOKEN 来自环境变量 HARNESS_WS_TOKEN，默认 "agent"。
#   为什么必须加：/ws/ssh 会用写死的 agent/agent 登进任意卡片，
#   2026-10-22 的入侵就是从公网无鉴权的面板进来的。
# ---------------------------------------------------------------------------
WS_TOKEN_ENV = "HARNESS_WS_TOKEN"
WS_TOKEN_DEFAULT = "agent"


def ws_token():
    return (os.environ.get(WS_TOKEN_ENV) or WS_TOKEN_DEFAULT).strip()


def ws_token_ok():
    """校验请求里的 ?token= 是否正确（比较时不做大小写折叠）。"""
    given = (request.args.get("token") or "").strip()
    expected = ws_token()
    if not expected:
        return True
    return given == expected


def _settings_json_paths(config_root="/config"):
    """settings.json 及其 profile 变体（settings.json.deepseek 等），默认配置排最前。"""
    d = os.path.join(config_root, "claude")
    try:
        names = [n for n in os.listdir(d) if n == "settings.json" or n.startswith("settings.json.")]
    except OSError:
        return []
    names.sort(key=lambda n: (n != "settings.json", n))
    return [os.path.join(d, n) for n in names]


def read_thinking_level(config_root="/config"):
    """当前档位；没配过就当 high（与历史行为一致）。"""
    for path in _settings_json_paths(config_root):
        try:
            with open(path, "r", encoding="utf-8") as f:
                env = (json.load(f) or {}).get("env") or {}
        except Exception:
            continue
        level = str(env.get(THINKING_LEVEL_ENV) or "").strip().lower()
        if level in THINKING_LEVELS:
            return level
    return "high"


def write_thinking_level(config_root, level):
    """把档位写进所有 settings.json*，返回改动文件数。非法的 level 抛 ValueError。"""
    if level not in THINKING_LEVELS:
        raise ValueError("level must be one of high/medium/low")
    written = 0
    for path in _settings_json_paths(config_root):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        env = data.get("env")
        if not isinstance(env, dict):
            env = {}
            data["env"] = env
        env.pop("CLAUDE_CODE_EFFORT_LEVELS", None)  # 旧的无效键，顺手清掉
        env[THINKING_LEVEL_ENV] = level
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
            f.write("\n")
        os.replace(tmp, path)
        written += 1
    return written

# HUB_API_URL: 容器内访问 19081 Hub 注册接口的地址。
# host.docker.internal 指向宿主机（19081 已发布到宿主机），比走公网域名更可靠。
HUB_API_URL = "http://host.docker.internal:19081/api/tools"

# REGISTER_MESSAGE: 面板「注册」按钮下达给容器的指令模板。
# 设计要点：注册内容由**容器自己**按 Hub 规范与真实接口生成（功能性 API + /ask/claude），
# control 不再代写固定记录 —— 否则 Hub 上的文档是模板套话，别的卡片照它调不通。
REGISTER_MESSAGE = """【注册到 19081 Hub】请按 Hub 规范，把本容器的对外能力注册到 Hub。

容器：{container}
宿主机端口：{port}（对外调用地址统一用 http://dimond.top:{port}）
Hub 注册接口（容器内可达）：POST {hub_api}
注册名 name 必须是 "{tool_name}"（面板据此显示「已注册」；同名重复注册会覆盖旧记录）

步骤：
1) 先读规范：/agent-config/skills/harness-tools-hub/SKILL.md，以及
   /home/agent/.claude/workspace/config-rules/systemreadme.md 的「核心三、注册到 Hub」。
2) 摸清本项目**真实**对外提供的接口（不要照抄模板/示例）：
   - 功能性 API：HTTP 端点（方法 + 路径 + 用途）、WebSocket、上传/下载、静态页面等；
   - 必带 /ask/claude（容器内 8082 端口的问答接口，其他容器卡片靠它与本卡片交流）。
3) 生成完整注册记录，doc_md 用 Markdown 写「功能概览表 + API 端点表 + curl 调用示例」：
   {{"name":"{tool_name}","display_name":"{container}","description":"<一句话>","port":{port},"container_name":"{container}","agent_type":"{agent_type}","doc_md":"<上面的 Markdown>"}}
   建议先把记录写成 JSON 文件（如 /tmp/hub_reg.json），再 curl --data-binary @/tmp/hub_reg.json 提交，避免转义踩坑。
4) 实际提交并确认 200：
   curl -sS -X POST {hub_api} -H 'Content-Type: application/json' --data-binary @/tmp/hub_reg.json
5) 总结里给出最终注册结果：name / port / 接口清单；若失败，附原始报错。
只更新你自己的注册记录，不要修改 Hub 自身代码。"""


def build_register_message(container_name, host_port, tool_name, agent_type):
    """渲染「注册」指令。"""
    return REGISTER_MESSAGE.format(container=container_name, port=host_port,
                                   tool_name=tool_name, agent_type=agent_type or "claude",
                                   hub_api=HUB_API_URL)


# GIT_INIT_MESSAGE: 面板「非Git项目」点击后下达的指令。
# 容器里普遍没有 git 身份配置（user.email 为空），直接 commit 会失败，所以指令里带上本地身份设置。
GIT_INIT_MESSAGE = """【初始化 Git 仓库】项目目录 /home/agent/.claude/workspace/project 目前不是 git 仓库，
所以 Control 面板的版本下拉框显示「非Git项目」。请在该目录一次性完成初始化（做完即止）：

1) cd /home/agent/.claude/workspace/project
2) 设置**本地**身份（不要 --global；容器里默认没有 git 身份，不设会 commit 失败）：
   git config user.name "harness-agent" && git config user.email "agent@harness.local"
3) git init
4) 确认 .gitignore 至少包含：logs/  node_modules/  .DS_Store  __pycache__/  *.log  .env  uploads/  dist/  build/
5) git add -A && git commit -m "Initial commit"
6) 在 logs/commit.txt 追加一行：<短commit_id> Initial commit
7) 交付证据：贴出 `git log --oneline -1` 与 `git status --short` 的输出

【绑定 GitHub 远程（需要时才做）】仓库名必须以 harness 开头，例如 harness-{suggested}。
   - 新建：gh repo create harness-{suggested} --private --source . --remote origin --push
   - 已有仓库但名字不合规：先在 GitHub 改名，再 git remote set-url origin <新地址>
   - 自检：git remote get-url origin | sed -E 's#.*/##; s#\\.git$##' | grep -q '^harness' || echo "远程仓库名不合规"

规范见 /agent-config/skills/harness-git/SKILL.md。只做仓库初始化与远程绑定，不要改动项目功能代码。"""


def build_git_init_message(container_name):
    """渲染「git init」指令；建议的仓库名按卡片名推导（去掉端口前缀）。"""
    suggested = re.sub(r"^\d{5}-", "", container_name or "").strip() or "project"
    suggested = re.sub(r"[^A-Za-z0-9._-]+", "-", suggested).strip("-") or "project"
    return GIT_INIT_MESSAGE.format(suggested=suggested)


# AGENT_UID / AGENT_GID: 容器内 agent 用户的 uid/gid（见 agents/claude/Dockerfile 的 useradd -u 501 -g 20）。
# 注册表要被卡片里的 Hub 进程（以 agent 身份写入），claudeagent.md 也要被卡片 agent 改写，所以属主必须是它。
AGENT_UID = 501
AGENT_GID = 20

# CLAUDEAGENT_FILE: 每张卡片自己的注入文件（project/claudeagent.md）。
# 机制：CLAUDE.md 是平台级注入（所有卡片共享，平台维护）；claudeagent.md 是**这一张卡片自己的**
# 注入（核心目标 / 职责 / 对外接口），由 run_claude.js 注入到每次 Claude 调用前面（含 /ask/claude）。
# 默认**空文件**：内容由用户通过面板卡片的「任务」按钮（或 GET/PUT API）填写；空文件不做注入。
CLAUDEAGENT_FILENAME = "claudeagent.md"


# agent_states: 容器卡片状态字典，key=container_name, value="idle"|"thinking"|"done"
# "idle": 空闲（绿色） / "thinking": 思考中（黄色） / "done": 回答完毕（红色+闪烁）
# 由 send-message(L942) 设 thinking，SessionEnd 钩子(L1008) 设 done，reset-state(L1008) 恢复 idle
agent_states = {}

# EMAIL_TRACK_FILE: SessionEnd 邮件通知追踪文件，存储 UUID→track_info 映射
# 用于回复链监控，格式: {"<uuid>": {"container_name":"...", "sent_at":"...", "ttl":"...", "subject_prefix":"...", "reply_chain":[], "last_checked":"..."}}
EMAIL_TRACK_FILE = os.path.join(os.path.dirname(__file__), "..", "logs", "email_tracks.json")
# EMAIL_SERVICE_URL: 远程邮件服务基址（email-sender skill 部署地址）
EMAIL_SERVICE_URL = "http://dimond.top:5030"
# EMAIL_OWNER: 主人邮箱，通知发送目标 + 回复监控源
EMAIL_OWNER = "939342547@qq.com"
# EMAIL_CHECK_INTERVAL: 邮件回复检查间隔（秒），默认 24 小时
EMAIL_CHECK_INTERVAL = 24 * 3600


def _load_email_tracks():
    try:
        if os.path.isfile(EMAIL_TRACK_FILE):
            with open(EMAIL_TRACK_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _save_email_tracks(tracks):
    os.makedirs(os.path.dirname(EMAIL_TRACK_FILE), exist_ok=True)
    with open(EMAIL_TRACK_FILE, "w", encoding="utf-8") as f:
        json.dump(tracks, f, ensure_ascii=False, indent=2)

def _send_email_via_service(subject, body):
    """通过远程邮件服务发送邮件，返回 (ok, message)"""
    try:
        data = json.dumps({"to": EMAIL_OWNER, "subject": subject, "body": body}).encode("utf-8")
        req = Request(f"{EMAIL_SERVICE_URL}/send-email/", data=data,
                       headers={"Content-Type": "application/json"})
        resp = urlopen(req, timeout=30)
        result = json.loads(resp.read().decode("utf-8"))
        return result.get("success", False), result.get("message", "")
    except Exception as e:
        return False, str(e)


def _fetch_recent_emails(days=1):
    """从邮件服务拉取最近N天的邮件，返回 [{id, subject, sender, date, body}]"""
    try:
        url = f"{EMAIL_SERVICE_URL}/emails/?limit=50&days={days}"
        resp = urlopen(url, timeout=30)
        return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []


def now_iso():
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# HTTP 鉴权：整站要求 CONTROL_TOKEN，来源优先级
#   X-Control-Token 头 > Authorization: Bearer > ?token= > ctl_token cookie。
#   2026-11-27：公网面板无鉴权被扫到，外部批量建卡（20004-20008 注入探测），故整站加锁；
#   首次带 ?token= 访问后写入 30 天 cookie，面板内相对路径请求不再需要手带参数。
#   与 WebSocket 的 WS_TOKEN 相互独立（WS 仍走各自的 ?token= 校验）。
# ---------------------------------------------------------------------------
CONTROL_TOKEN_ENV = "CONTROL_TOKEN"
CONTROL_TOKEN_DEFAULT = "agent"


def control_token():
    return (os.environ.get(CONTROL_TOKEN_ENV) or CONTROL_TOKEN_DEFAULT).strip()


def control_token_given():
    given = (request.headers.get("X-Control-Token") or "").strip()
    if not given:
        auth = (request.headers.get("Authorization") or "").strip()
        if auth.lower().startswith("bearer "):
            given = auth[7:].strip()
    if not given:
        given = (request.args.get("token") or "").strip()
    if not given:
        given = (request.cookies.get("ctl_token") or "").strip()
    return given


def control_token_ok():
    expected = control_token()
    if not expected:
        return True
    return control_token_given() == expected


CONTROL_LOGIN_HTML = """<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>Hermit 控制面板</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;background:#0e1116;color:#e6edf3;
display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0}
form{background:#161b22;padding:28px 32px;border-radius:12px;border:1px solid #30363d;max-width:420px}
input{font-size:16px;padding:8px 10px;border-radius:6px;border:1px solid #30363d;background:#0d1117;
color:#e6edf3;width:220px}
button{margin-left:8px;font-size:16px;padding:8px 14px;border-radius:6px;border:0;background:#238636;
color:#fff;cursor:pointer}
p{color:#8b949e;font-size:13px;line-height:1.6;margin:14px 0 0}
code{background:#0d1117;padding:1px 5px;border-radius:4px}
</style></head>
<body><form method="get" onsubmit="var v=document.getElementById('t').value.trim();
if(v){location.href='?token='+encodeURIComponent(v);}return false;">
<div style="font-size:18px;font-weight:600;margin-bottom:14px">控制面板需要 Token</div>
<input id="t" type="password" placeholder="token" autofocus><button type="submit">进入</button>
<p>首次访问：在地址后加 <code>?token=&lt;token&gt;</code>，通过后会记住 30 天。<br>
接口调用：请求头 <code>X-Control-Token: &lt;token&gt;</code> 或 <code>Authorization: Bearer &lt;token&gt;</code>。</p>
</form></body></html>"""


def create_app(docker_client=None):
    app = Flask(__name__)
    sock = Sock(app)

    @app.before_request
    def _require_control_token():
        if request.path in ("/healthz", "/favicon.ico"):
            return None
        if control_token_ok():
            return None
        if (request.args.get("token") or "").strip():
            return "token 不正确", 401
        if "text/html" in (request.headers.get("Accept") or ""):
            return CONTROL_LOGIN_HTML, 401
        return jsonify({"error": "unauthorized",
                        "hint": "加 ?token=<token>，或请求头 X-Control-Token / Authorization: Bearer"}), 401

    @app.after_request
    def _remember_control_token(resp):
        if (request.args.get("token") or "").strip() and control_token_ok():
            resp.set_cookie("ctl_token", control_token(), max_age=2592000, httponly=True, samesite="Lax")
        return resp
    app.config["DOCKER_CLIENT"] = docker_client
    app.config["CONFIG_ROOT"] = "/config"
    app.config["WORKSPACES_ROOT"] = "/workspaces"
    # LOGS_ROOT: 容器内的 logs 挂载点（compose 里 ./logs:/logs）；文件操作要用它而不是 HOST_LOGS_ROOT
    app.config["LOGS_ROOT"] = "/logs"
    app.config["HOST_CONFIG_ROOT"] = os.environ.get(HOST_CONFIG_ROOT_ENV) or app.config["CONFIG_ROOT"]
    # 容器内将 host.docker.internal 替换为宿主机实际路径（如果是相对路径 ./config）
    host_cfg = app.config["HOST_CONFIG_ROOT"]
    if host_cfg.startswith("./"):
        try:
            pwd = subprocess.check_output(["sh", "-c", "echo $PWD"], text=True).strip()
            host_cfg = pwd + host_cfg[1:]
        except:
            pass
        app.config["HOST_CONFIG_ROOT"] = host_cfg
    app.config["HOST_WORKSPACES_ROOT"] = os.environ.get(HOST_WORKSPACES_ROOT_ENV) or app.config["WORKSPACES_ROOT"]
    # 处理相对路径 logs
    host_ws = app.config["HOST_WORKSPACES_ROOT"]
    if host_ws.startswith("./"):
        try:
            pwd = subprocess.check_output(["sh", "-c", "echo $PWD"], text=True).strip()
            host_ws = pwd + host_ws[1:]
        except:
            pass
        app.config["HOST_WORKSPACES_ROOT"] = host_ws
    app.config["HOST_LOGS_ROOT"] = os.path.join(os.path.dirname(host_ws), "logs")
    # 宿主机 tools 目录（项目根下 tools/），默认由 HOST_WORKSPACES_ROOT 推导（<项目根>/tools），可被 HOST_TOOLS_ROOT 覆盖。
    app.config["HOST_TOOLS_ROOT"] = os.environ.get(HOST_TOOLS_ROOT_ENV) or os.path.join(os.path.dirname(host_ws), "tools")

    def docker_client_or_default():
        configured = app.config.get("DOCKER_CLIENT")
        if configured is not None:
            return configured
        return docker.from_env()

    def _host_roots_from_self_mounts():
        """用 control 自己容器的真实挂载反推宿主机根目录。

        为什么要这样：compose 里写的是 HOST_CONFIG_ROOT=${PWD}/config，而 ${PWD} 取的是
        「执行 compose 那个 shell 的环境变量」。只要从别的目录跑 compose（例如在 DSH checkout
        里 docker compose -f .../hermitclaw/docker-compose.yml up），HOST_CONFIG_ROOT 就会被烤成
        那个目录，之后新建/重建的卡片会把 /agent-config、/config、workspace 全挂到错误（甚至是空）
        的目录上——实测踩过：Hub 卡片挂到空目录后整个 web 服务起不来，注册表也读不到。

        这里以「/config、/workspaces 这两个挂载的宿主机 source」为准（compose 的相对路径
        ./config、./workspaces 是按 compose 文件所在目录解析的，跟 PWD 无关，最可靠）。
        """
        try:
            me = docker_client_or_default().containers.get(os.environ.get("HOSTNAME") or "")
            mounts = {}
            for m in ((getattr(me, "attrs", {}) or {}).get("Mounts") or []):
                dest, src = m.get("Destination"), m.get("Source")
                if dest and src:
                    mounts[dest] = src.replace("\\", "/")
            cfg, ws = mounts.get("/config"), mounts.get("/workspaces")
            if cfg and ws:
                return cfg, ws
        except Exception:
            pass
        return None

    _self_roots = _host_roots_from_self_mounts()
    if _self_roots:
        app.config["HOST_CONFIG_ROOT"], app.config["HOST_WORKSPACES_ROOT"] = _self_roots
        app.config["HOST_LOGS_ROOT"] = os.path.join(os.path.dirname(_self_roots[1]), "logs")
        app.config["HOST_TOOLS_ROOT"] = (os.environ.get(HOST_TOOLS_ROOT_ENV)
                                        or os.path.join(os.path.dirname(_self_roots[1]), "tools"))

    def _ensure_registry_file():
        """确保注册表文件存在，且容器内 agent 用户（uid 501）可读写。

        注册表会挂给卡片（见 _registry_volume），卡片里的 Hub 进程以 agent 身份运行，
        需要能写这个文件，否则 Hub 的 POST /api/tools 会因为权限被拒而 500。
        """
        path = tools_hub.TOOLS_REGISTRY_PATH
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if not os.path.exists(path):
                tools_hub.save_registry(tools_hub.load_registry(), path)
            os.chown(os.path.dirname(path), AGENT_UID, AGENT_GID)
            os.chown(path, AGENT_UID, AGENT_GID)
            os.chmod(path, 0o666)
        except Exception as e:
            print("[registry] prepare %s failed: %s" % (path, e), flush=True)

    _ensure_registry_file()

    def all_containers():
        return docker_client_or_default().containers.list(all=True)

    def is_managed(container):
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or {}
        if MANAGED_LABEL_KEY in labels:
            return labels.get(MANAGED_LABEL_KEY) == MANAGED_LABEL_VALUE
        return (getattr(container, "labels", {}) or {}).get(MANAGED_LABEL_KEY) == MANAGED_LABEL_VALUE

    def is_compose_member(container):
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or {}
        project = labels.get("com.docker.compose.project") or ""
        return project == "hermit-claw"

    def managed_containers():
        return sorted([c for c in all_containers() if is_managed(c)], key=lambda c: c.name)

    def display_containers():
        items = []
        for c in all_containers():
            if is_managed(c):
                items.append(c)
                continue
            if is_compose_member(c) and c.name not in ("hermit-control-19080", "hermit-ssh-gateway", "openclaw-gateway") and c.name.startswith("harness-agent-"):
                items.append(c)
        return sorted(items, key=lambda c: c.name)

    def container_host_port(container):
        bindings = ((getattr(container, "attrs", {}) or {}).get("HostConfig", {}) or {}).get("PortBindings", {}) or {}
        # 优先查找 8082 端口（claude/ollama agent），找不到则遍历所有端口映射
        container_ports = bindings.get(f"{SERVICE_PORT}/tcp")
        if container_ports:
            try:
                return int(container_ports[0].get("HostPort"))
            except (TypeError, ValueError, AttributeError, IndexError):
                return None
        # 遍历所有端口映射，取第一个（工具容器可能用 5030 等非 8082 端口）
        for port_list in bindings.values():
            if port_list and isinstance(port_list, list):
                for binding in port_list:
                    if binding and binding.get("HostPort"):
                        return int(binding["HostPort"])
        return None

    def resolve_frpc_config_path():
        # 兼容 frp / frpc 两种目录：优先返回实际存在 frpc.ini 的目录。
        for d in (FRPC_PATH, FRPC_ALT_PATH):
            p = os.path.join(d, "frpc.ini")
            if os.path.isfile(p):
                return p
        # 兜底：两者都不存在时写入主目录（FRPC_PATH），后续由挂载决定是否生效。
        return os.path.join(FRPC_PATH, "frpc.ini")

    # ------------------------------------------------------------------
    # frpc 规则管理（严谨版）
    # 目标：frpc.ini 里 [mac<port>] 段始终等于「当前卡的端口映射」，且改动后
    #      能确认 frps 真的接受了（日志里出现 start proxy success），失败自动回滚。
    # 原则：
    #   1) 只增删我们自己的 [mac<数字>] 段，绝不碰 [common] / [ssh] / 用户自定义段
    #   2) 文件写入原子化（临时文件 + os.replace），并保留最近 5 份备份
    #   3) 串行化（_FRPC_LOCK），避免并发保存互相覆盖
    #   4) 一批改动只重启一次 frpc；重启后按端口验证，未生效则回滚并报错
    #   5) 启动时对账：只补齐缺失规则，不自动删除（避免误删面板自身的 mac19080）
    # ------------------------------------------------------------------
    _FRPC_LOCK = threading.RLock()
    _FRPC_RULE_RE = re.compile(r"^\[(?:harness-|mac)(\d{2,5})\]$")

    def _frpc_path():
        return resolve_frpc_config_path()

    def _frpc_read():
        with open(_frpc_path(), "r", encoding="utf-8") as f:
            return f.read()

    def _frpc_write_atomic(text):
        path = _frpc_path()
        d = os.path.dirname(path)
        ts = time.strftime("%Y%m%d-%H%M%S")
        try:
            if os.path.exists(path):
                import shutil as _sh
                _sh.copy2(path, f"{path}.bak-{ts}")
                olds = sorted([f for f in os.listdir(d) if f.startswith(os.path.basename(path) + ".bak-")])
                for old in olds[:-5]:
                    try:
                        os.remove(os.path.join(d, old))
                    except OSError:
                        pass
        except Exception as e:
            print(f"[frpc] WARNING: backup failed: {e}", flush=True, file=sys.stderr)
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)

    def _frpc_section(port):
        """新约定：harness-<port>（旧命名 mac<port> 会被自动迁移）"""
        return f"[harness-{int(port)}]"

    def _frpc_rule_lines(port):
        return [_frpc_section(port), "type = tcp", "local_ip = 0.0.0.0",
                f"local_port = {int(port)}", f"remote_port = {int(port)}"]

    def _frpc_section_bounds(lines, name):
        for i, line in enumerate(lines):
            if line.strip() == name:
                end = len(lines)
                for j in range(i + 1, len(lines)):
                    if lines[j].lstrip().startswith("["):
                        end = j
                        break
                return i, end
        return None, None

    def _frpc_existing_ports(text, new_style_only=False):
        """从 frpc.ini 里解析端口；new_style_only=True 时忽略旧命名 [mac<port>]。"""
        out = set()
        for line in text.splitlines():
            s = line.strip()
            m = _FRPC_RULE_RE.match(s)
            if not m:
                continue
            if new_style_only and s.startswith("[mac"):
                continue
            out.add(int(m.group(1)))
        return out

    # ---------------- frpc 规则清单（appfrpc.ini，只记段标题） ----------------
    # 文件里列出的 [xxx] 就是 app 写入/管理的段；未列出的段（[common]/[ssh] 等）属于 frpc.ini 原有，
    # app 永不删改。首次接入时把已有的 [mac<port>] 段登记进来（视为 app 的命名约定）。
    def _appfrpc_path():
        return os.path.join(os.path.dirname(_frpc_path()), "appfrpc.ini")

    _APPFRPC_HEADER = "# appfrpc.ini — control 自动维护：下列段由 app 管理，其余段为 frpc.ini 原有\n"

    def appfrpc_load():
        """返回 app 管理的段标题集合；文件不存在返回 None。"""
        path = _appfrpc_path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                out = set()
                for line in f:
                    s = line.strip()
                    if s.startswith("[") and s.endswith("]"):
                        out.add(s)
                return out
        except FileNotFoundError:
            return None
        except Exception as e:
            print(f"[frpc] WARNING: read appfrpc.ini failed: {e}", flush=True, file=sys.stderr)
            return None

    def appfrpc_save(titles):
        path = _appfrpc_path()
        text = _APPFRPC_HEADER + "".join(f"{t}\n" for t in sorted(titles))
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)

    def _frpc_sections(text):
        out = []
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("[") and s.endswith("]"):
                out.append(s)
        return out

    def appfrpc_bootstrap_if_needed():
        """首次运行：把 frpc.ini 里已有的 [mac<port>] 段登记为 app 管理（其余不登记）。"""
        titles = appfrpc_load()
        if titles is not None:
            return titles
        try:
            sections = _frpc_sections(_frpc_read())
        except Exception as e:
            print(f"[frpc] bootstrap: read frpc.ini failed: {e}", flush=True, file=sys.stderr)
            return set()
        titles = {s for s in sections if _FRPC_RULE_RE.match(s)}
        try:
            appfrpc_save(titles)
            print(f"[frpc] bootstrap appfrpc.ini: {len(titles)} 个段归 app 管理", flush=True, file=sys.stderr)
        except Exception as e:
            print(f"[frpc] WARNING: write appfrpc.ini failed: {e}", flush=True, file=sys.stderr)
        return titles

    def appfrpc_add(section):
        titles = appfrpc_bootstrap_if_needed() or set()
        if section not in titles:
            titles.add(section)
            try:
                appfrpc_save(titles)
            except Exception as e:
                print(f"[frpc] WARNING: add {section} failed: {e}", flush=True, file=sys.stderr)

    def appfrpc_remove(section):
        titles = appfrpc_bootstrap_if_needed() or set()
        if section in titles:
            titles.discard(section)
            try:
                appfrpc_save(titles)
            except Exception as e:
                print(f"[frpc] WARNING: remove {section} failed: {e}", flush=True, file=sys.stderr)

    def _frpc_restart_verified(expected_ports, timeout=30):
        """重启 frpc 并确认每个端口在日志里出现 start proxy success；返回 {port: ok}。"""
        try:
            client = docker_client_or_default()
            container = client.containers.get("frpc")
            container.restart()
            container.reload()
            print(f"[frpc] restarted, verifying {sorted(expected_ports)}", flush=True, file=sys.stderr)
        except Exception as e:
            print(f"[frpc] ERROR: restart failed: {e}", flush=True, file=sys.stderr)
            return {p: False for p in expected_ports}

        deadline = time.time() + timeout
        confirmed = set()
        last_log = ""
        while time.time() < deadline and len(confirmed) < len(expected_ports):
            time.sleep(1)
            try:
                res = container.exec_run(["tail", "-n", "400", "/var/log/frpc.log"])
                last_log = (res.output or b"").decode("utf-8", "replace")
            except Exception:
                continue
            for p in expected_ports:
                if f"{_frpc_section(p)} start proxy success" in last_log:
                    confirmed.add(int(p))
        ok = {int(p): (int(p) in confirmed) for p in expected_ports}
        missing = [p for p, v in ok.items() if not v]
        if missing:
            print(f"[frpc] WARNING: not confirmed: {missing}; log tail:\n{last_log[-800:]}",
                  flush=True, file=sys.stderr)
        return ok

    def frpc_sync(add_ports=None, remove_ports=None, reason=""):
        """按需增删 [mac<port>] 规则；返回 {ok, added, removed, verified, failed}。"""
        add = sorted({int(p) for p in (add_ports or [])})
        rem = sorted({int(p) for p in (remove_ports or [])} - set(add))
        result = {"ok": True, "added": [], "removed": [], "verified": True, "failed": []}
        if not add and not rem:
            return result
        # 首次运行先登记现有段，保证「app 建的 / 原本就有的」可区分
        appfrpc_bootstrap_if_needed()
        with _FRPC_LOCK:
            path = _frpc_path()
            try:
                original = _frpc_read()
            except Exception as e:
                print(f"[frpc] ERROR: read {path}: {e}", flush=True, file=sys.stderr)
                result.update(ok=False, failed=add, verified=False)
                return result
            lines = original.splitlines()
            changed = False
            _managed = appfrpc_bootstrap_if_needed() or set()
            for port in rem:
                section = _frpc_section(port)
                if section not in _managed:
                    print(f"[frpc] refuse to delete non-managed section {section}", flush=True, file=sys.stderr)
                    continue
                s, e = _frpc_section_bounds(lines, section)
                if s is not None:
                    del lines[s:e]
                    changed = True
                    result["removed"].append(port)
                    appfrpc_remove(section)
                ls, le = _frpc_section_bounds(lines, f"[mac{port}]")
                if ls is not None:
                    del lines[ls:le]
                    changed = True
                    appfrpc_remove(f"[mac{port}]")
            for port in add:
                entry = _frpc_rule_lines(port)
                s, e = _frpc_section_bounds(lines, _frpc_section(port))
                if s is None:
                    while lines and not lines[-1].strip():
                        lines.pop()
                    lines.extend([""] + entry)
                    changed = True
                    result["added"].append(port)
                    appfrpc_add(_frpc_section(port))
                    # 迁移：删掉旧的 [mac<port>] 段
                    ls, le = _frpc_section_bounds(lines, f"[mac{port}]")
                    if ls is not None:
                        del lines[ls:le]
                        appfrpc_remove(f"[mac{port}]")
                        print(f"[frpc] migrated legacy [mac{port}] -> {_frpc_section(port)}",
                              flush=True, file=sys.stderr)
                else:
                    cur = [l.strip() for l in lines[s:e] if l.strip()]
                    if cur != entry:
                        lines[s:e] = entry
                        changed = True
                        result["added"].append(port)
                        appfrpc_add(_frpc_section(port))
            if not changed:
                print(f"[frpc] sync({reason}): no change", flush=True, file=sys.stderr)
                return result
            new_text = "\n".join(lines).rstrip("\n") + "\n"
            try:
                _frpc_write_atomic(new_text)
            except Exception as e:
                print(f"[frpc] ERROR: write failed: {e}", flush=True, file=sys.stderr)
                result.update(ok=False, failed=add, verified=False)
                return result
            print(f"[frpc] sync({reason}): added={result['added']} removed={result['removed']}",
                  flush=True, file=sys.stderr)
            expected = sorted(set(add) | (set(rem) if False else set()))
            # 只验证新增/改写的端口；删除的端口无法靠日志确认，靠 frpc 正常启动推断
            ok_map = _frpc_restart_verified(expected) if expected else _frpc_restart_verified([])
            failed = [p for p, v in ok_map.items() if not v]
            if failed:
                print(f"[frpc] rollback because {failed} not confirmed", flush=True, file=sys.stderr)
                try:
                    _frpc_write_atomic(original)
                    _frpc_restart_verified([])
                except Exception as e:
                    print(f"[frpc] ERROR: rollback failed: {e}", flush=True, file=sys.stderr)
                result.update(ok=False, verified=False, failed=failed)
            return result

    def frpc_reconcile(reason="startup"):
        """对账：把当前所有卡片的宿主端口补进 frpc.ini（只补不删）。"""
        try:
            appfrpc_bootstrap_if_needed()
            desired = set()
            # 控制面板自己的端口也要纳入管理（display_containers 里不含 control 自身）
            try:
                self_c = docker_client_or_default().containers.get("hermit-control-19080")
                for _cport, _lst in (((self_c.attrs or {}).get("HostConfig") or {}).get("PortBindings") or {}).items():
                    for _b in (_lst or []):
                        if isinstance(_b, dict) and _b.get("HostPort"):
                            desired.add(int(_b["HostPort"]))
            except Exception as _e:
                print(f"[frpc] reconcile: self port detect failed: {_e}", flush=True, file=sys.stderr)
            for c in display_containers():
                hp = container_host_port(c)
                if hp:
                    desired.add(int(hp))
                for item in _read_port_config(c.name):
                    try:
                        desired.add(int(str(item).split(":")[1]))
                    except (ValueError, IndexError):
                        continue
            with _FRPC_LOCK:
                try:
                    existing = _frpc_existing_ports(_frpc_read(), new_style_only=True)
                except Exception as e:
                    print(f"[frpc] reconcile: read failed: {e}", flush=True, file=sys.stderr)
                    return {"ok": False}
            missing = sorted(desired - existing)
            if not missing:
                print(f"[frpc] reconcile({reason}): all {len(desired)} rules present", flush=True, file=sys.stderr)
                return {"ok": True, "added": []}
            print(f"[frpc] reconcile({reason}): adding {missing}", flush=True, file=sys.stderr)
            return frpc_sync(add_ports=missing, reason=f"reconcile:{reason}")
        except Exception as e:
            print(f"[frpc] reconcile error: {e}", flush=True, file=sys.stderr)
            return {"ok": False}

    def add_frpc_rule(port):
        """兼容旧调用：确保某个宿主端口的 [mac<port>] 规则存在并生效。"""
        return frpc_sync(add_ports=[port], reason=f"add:{port}")
    def _platform_public_keys():
        """平台公钥：config/ssh/authorized_keys，一行一个；# 开头的行忽略。"""
        path = os.path.join(app.config["CONFIG_ROOT"], "ssh", "authorized_keys")
        try:
            with open(path, "r", encoding="utf-8") as f:
                return [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
        except OSError:
            return []

    def ensure_authorized_keys(container_name):
        """把平台公钥合并进卡片 ~/.ssh/authorized_keys（700 目录 / 600 文件，属主 agent）。

        sshd 是 StrictModes yes：权限或属主不对会直接忽略这个文件（不报错，只是登不上）。
        只追加不覆盖，卡片自己加的 key 保留；同一个 key 按前两段（类型+内容）去重。
        """
        keys = _platform_public_keys()
        if not keys:
            return 0
        try:
            container = docker_client_or_default().containers.get(container_name)
        except Exception:
            return 0
        try:
            cur = container.exec_run(["sh", "-lc", "cat ~/.ssh/authorized_keys 2>/dev/null"],
                                     user=AGENT_RUNTIME_USER)
            lines = [l.strip() for l in (cur.output or b"").decode("utf-8", "replace").splitlines() if l.strip()]
            seen = set()
            for line in lines:
                parts = line.split()
                if len(parts) >= 2:
                    seen.add(" ".join(parts[:2]))
            added = 0
            for key in keys:
                ident = " ".join(key.split()[:2])
                if ident in seen:
                    continue
                lines.append(key)
                seen.add(ident)
                added += 1
            if not added:
                return 0
            payload = base64.b64encode(("\n".join(lines) + "\n").encode("utf-8")).decode("ascii")
            cmd = ("mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
                   f"echo '{payload}' | base64 -d > ~/.ssh/authorized_keys && "
                   "chmod 600 ~/.ssh/authorized_keys")
            container.exec_run(["sh", "-lc", cmd], user=AGENT_RUNTIME_USER)
            return added
        except Exception as e:
            log.warning(f"[ssh] ensure_authorized_keys({container_name}) failed: {e}")
            return 0

    def scp_rules_to_container(container_name, project_path):
        # 顺手把平台公钥写进卡片（新建/重建都会走到这里）
        try:
            ensure_authorized_keys(container_name)
        except Exception:
            pass
        rules_dir = "/config/rules"
        _d("scp", f"container={container_name} project={project_path} rules_dir={rules_dir}")
        if not os.path.exists(rules_dir):
            _d("scp", f"{rules_dir} does not exist, skipping")
            print(f"[scp] {rules_dir} does not exist, skipping", flush=True, file=sys.stderr)
            return
        files = [f for f in os.listdir(rules_dir) if os.path.isfile(os.path.join(rules_dir, f))]
        _d("scp", f"files count={len(files)}: {files}")
        if not files:
            _d("scp", f"no files in {rules_dir}, skipping")
            print(f"[scp] no files in {rules_dir}, skipping", flush=True, file=sys.stderr)
            return
        try:
            import paramiko, socket
            ssh = paramiko.SSHClient()
            ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            _d("scp", f"connecting SSH to {container_name}...")
            print(f"[scp] waiting for SSH on {container_name}...", flush=True, file=sys.stderr)
            for attempt in range(1, 16):
                try:
                    ssh.connect(hostname=container_name, port=22, username="agent", password="agent", timeout=15, allow_agent=False, look_for_keys=False)
                    break
                except (socket.timeout, paramiko.ssh_exception.SSHException, OSError) as e:
                    print(f"[scp] attempt {attempt}/15 failed: {e}", flush=True, file=sys.stderr)
                    if attempt == 15:
                        raise
                    import time
                    time.sleep(3)
            _d("scp", "SSH connected")
            sftp = ssh.open_sftp()
            for fname in files:
                src = os.path.join(rules_dir, fname)
                dst = os.path.join(project_path, fname)
                sftp.put(src, dst)
                _d("scp", f"copied {fname}")
                print(f"[scp] copied {fname} -> {project_path}/", flush=True, file=sys.stderr)
            sftp.close()
            stdin, stdout, stderr = ssh.exec_command(f"chmod -R +x {project_path} 2>/dev/null || true")
            ssh.close()
            _d("scp", f"done, {len(files)} files copied")
            print(f"[scp] done, {len(files)} files copied", flush=True, file=sys.stderr)
        except Exception as e:
            _d("scp", f"ERROR: {e}")
            print(f"[scp] ERROR: {e}", flush=True, file=sys.stderr)

    def find_next_port():
        used = {p for p in [container_host_port(c) for c in managed_containers()] if p is not None}
        for port in range(START_HOST_PORT, END_HOST_PORT + 1):
            if port not in used:
                return port
        raise RuntimeError("No available host port in configured range")

    def project_path_for_agent_type(agent_type):
        if agent_type in ("claude", "ollama"):
            return "/home/agent/.claude/workspace/project"
        return "/home/agent/.openclaw/workspace/project"

    def log_path_for_agent_type(agent_type):
        if agent_type in ("claude", "ollama"):
            return "/home/agent/.claude/workspace/project/logs/agent_tui.log"
        return "/home/agent/.openclaw/workspace/project/logs/agent_tui.log"

    def derive_agent_basename(container_name):
        m = re.match(r"^\d+-(.+)$", container_name or "")
        if m:
            return m.group(1)
        return _safe_name_part(container_name)

    def _safe_name_part(raw):
        base = (raw or "").strip().lower()
        if not base:
            base = "agent"
        base = NAME_SANITIZE_PATTERN.sub("-", base)
        base = base.strip("-")
        return base or "agent"

    def _parse_cpu_percent(raw):
        """R34：CPU 限制统一用百分比（80 = NanoCpus 0.8 core；0 = 不限制）。"""
        if raw is None or raw == "":
            return DEFAULT_CPU_PERCENT
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise ValueError("CPU 限制必须是数字（百分比 0-100）")
        if value < 0 or value > 100:
            raise ValueError("CPU 限制必须在 0-100 之间（0=不限制）")
        return int(round(value))

    def _parse_env(raw):
        """接受 {K:V} 或每行 KEY=VALUE；拒绝非法 key。"""
        env = {}
        if raw is None or raw == "":
            return env
        if isinstance(raw, dict):
            items = raw.items()
        elif isinstance(raw, str):
            items = []
            for line in raw.replace("\r\n", "\n").split("\n"):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                if "=" not in line:
                    raise ValueError(f"环境变量格式错误（缺 =）：{line}")
                items.append(line.split("=", 1))
        else:
            raise ValueError("环境变量必须是对象或 KEY=VALUE 文本")
        for key, value in items:
            key = str(key).strip()
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key):
                raise ValueError(f"非法环境变量名：{key}")
            value = str(value)
            if len(value) > 8192:
                raise ValueError(f"环境变量 {key} 过长（>8192）")
            env[key] = value
        return env

    def _parse_mounts(raw):
        """接受 mounts 列表或每行 host:container[:ro|rw]；拒绝覆盖卡片固定挂载点。"""
        reserved = {
            "/agent-config", "/config", "/home/agent/.claude/projects",
            "/home/agent/.claude/workspace/config-rules",
            "/home/agent/.claude/workspace/project",
            "/home/agent/.openclaw/workspace/project",
        }
        lines = []
        if raw is None or raw == "":
            return []
        if isinstance(raw, str):
            lines = [x.strip() for x in raw.replace("\r\n", "\n").split("\n") if x.strip()]
        elif isinstance(raw, list):
            lines = raw
        else:
            raise ValueError("挂载必须是列表或每行一条文本")
        mounts = []
        for item in lines:
            if isinstance(item, dict):
                source = str(item.get("source") or "").strip()
                target = str(item.get("target") or "").strip()
                mode = str(item.get("mode") or "rw").strip()
            else:
                text = str(item).strip()
                m = re.fullmatch(r"(.+):(/[^:]+)(?::(ro|rw))?", text)
                if not m:
                    raise ValueError(f"挂载格式错误（host:container[:ro|rw]）：{text}")
                source, target, mode = m.group(1).strip(), m.group(2).strip(), (m.group(3) or "rw")
            if not source or not (re.match(r"^[A-Za-z]:[\\/]", source) or source.startswith("/")):
                raise ValueError(f"挂载源必须是绝对路径：{source}")
            if not target.startswith("/") or ".." in target.split("/"):
                raise ValueError(f"挂载目标必须是容器内绝对路径：{target}")
            if target.rstrip("/") in reserved:
                raise ValueError(f"挂载目标 {target} 是卡片保留路径，不能覆盖")
            if mode not in ("ro", "rw"):
                raise ValueError(f"挂载模式只能是 ro/rw：{mode}")
            mounts.append({"source": source, "target": target, "mode": mode})
        return mounts

    def _normalize_container_params(body, agent_type=None, name=None, existing=None):
        """R34 统一参数模型：新建/重建共用同一份解析与校验。"""
        body = body or {}
        existing = existing or {}
        atype = (body.get("type") or body.get("agent_type") or agent_type or existing.get("type") or "").strip()
        if atype not in AGENT_SPECS:
            raise ValueError("Unsupported agent type")
        spec = AGENT_SPECS[atype]
        raw_name = body.get("name", name if name is not None else existing.get("name", ""))
        base_name = _safe_name_part(raw_name)
        image = str(body.get("image") or existing.get("image") or spec["image"]).strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@+-]{0,199}", image):
            raise ValueError("镜像名非法（只允许字母数字 . _ / : @ + -）")
        branch = str(body.get("branch") or existing.get("branch") or "").strip()
        if branch and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}", branch):
            raise ValueError("分支名非法（只允许字母数字 . _ / -）")
        raw_port = body.get("host_port", existing.get("host_port"))
        if raw_port in (None, ""):
            host_port = None
        else:
            try:
                host_port = int(raw_port)
            except (TypeError, ValueError):
                raise ValueError("端口必须是整数")
            if host_port < START_HOST_PORT or host_port > END_HOST_PORT:
                raise ValueError(f"端口必须在 {START_HOST_PORT}-{END_HOST_PORT}")
        return {
            "schema_version": CONTAINER_PARAM_SCHEMA_VERSION,
            "name": base_name,
            "type": atype,
            "image": image,
            "branch": branch,
            "host_port": host_port,
            "mounts": _parse_mounts(body.get("mounts", existing.get("mounts"))),
            "cpu_percent": _parse_cpu_percent(body.get("cpu_percent", existing.get("cpu_percent"))),
            "env": _parse_env(body.get("env", existing.get("env"))),
            "hls_enabled": bool(body.get("hls_enabled", existing.get("hls_enabled", True))),
        }

    def _container_params_path(container_name):
        return os.path.join(app.config["WORKSPACES_ROOT"], container_name, "config", "container.json")

    def _read_container_params(container_name):
        try:
            with open(_container_params_path(container_name), "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_container_params(container_name, params):
        path = _container_params_path(container_name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(params, f, ensure_ascii=False, indent=2)
        try:
            os.chmod(tmp, 0o600)
        except Exception:
            pass
        os.replace(tmp, path)

    def _sync_hls_state(container_name, hls_enabled):
        """R34：HLS 开关落到卡片 logs/hls_cron.json（OCS/ODS/obs 读同一状态文件）。"""
        path = os.path.join(app.config["LOGS_ROOT"], container_name, "hls_cron.json")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"enabled": bool(hls_enabled), "updated_at": now_iso()}, f)
        except Exception as e:
            _d("params", f"hls state write failed {path}: {e}")

    def _extra_volumes(params):
        volumes = {}
        for m in params.get("mounts") or []:
            volumes[m["source"]] = {"bind": m["target"], "mode": m.get("mode", "rw")}
        return volumes

    def _build_runtime_volumes(container_name, params, spec):
        host_config_root = app.config["HOST_CONFIG_ROOT"]
        host_workspaces_root = app.config["HOST_WORKSPACES_ROOT"]
        host_logs_root = app.config.get("HOST_LOGS_ROOT") or os.path.join(os.path.dirname(host_workspaces_root), "logs")
        host_tools_root = app.config["HOST_TOOLS_ROOT"]
        if params["type"] in ("claude", "ollama"):
            log_bind = "/home/agent/.claude/workspace/project/logs"
        else:
            log_bind = "/home/agent/.openclaw/workspace/project/logs"
        return {
            f"{host_config_root}/{spec['config_subdir']}": {"bind": "/agent-config", "mode": "ro"},
            f"{host_workspaces_root}/{container_name}": {"bind": "/home/agent/.claude/workspace/project", "mode": "rw"},
            f"{host_workspaces_root}/{container_name}/sessions": {"bind": "/home/agent/.claude/projects", "mode": "rw"},
            f"{host_logs_root}/{container_name}": {"bind": log_bind, "mode": "rw"},
            f"{host_config_root}/rules": {"bind": "/home/agent/.claude/workspace/config-rules", "mode": "ro"},
            f"{host_tools_root}": {"bind": project_path_for_agent_type(params["type"]) + "/tools", "mode": "ro"},
            **_registry_volume(),
            **_extra_volumes(params),
        }

    def _build_runtime_env(container_name, params, spec):
        env_vars = {"TZ": "Asia/Shanghai"}
        config_root = app.config["CONFIG_ROOT"]
        if params["type"] in ("claude", "ollama"):
            settings_path = os.path.join(config_root, spec["config_subdir"], "settings.json")
            if os.path.exists(settings_path):
                try:
                    with open(settings_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data.get("env"), dict):
                        for k, v in data["env"].items():
                            env_vars[k] = str(v)
                except Exception:
                    pass
            config_path = os.path.join(config_root, spec["config_subdir"], "config.json")
            if os.path.exists(config_path):
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    for provider in (((data.get("claude") or {}).get("providers") or {}).values()):
                        env_cfg = ((provider or {}).get("settingsConfig") or {}).get("env") or {}
                        if env_cfg.get("ANTHROPIC_AUTH_TOKEN"):
                            env_vars["ANTHROPIC_AUTH_TOKEN"] = str(env_cfg["ANTHROPIC_AUTH_TOKEN"])
                            break
                except Exception:
                    pass
        elif params["type"] == "openclaw@2026.2.9":
            openclaw_path = os.path.join(config_root, spec["config_subdir"], "openclaw.json")
            if os.path.exists(openclaw_path):
                try:
                    with open(openclaw_path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    token = ((data.get("gateway") or {}).get("auth") or {}).get("token")
                    if token:
                        env_vars["OPENCLAW_GATEWAY_TOKEN"] = str(token)
                except Exception:
                    pass
            env_vars["OPENCLAW_GATEWAY_HOST"] = "172.30.0.10"
            env_vars["OPENCLAW_GATEWAY_PORT"] = "18790"
        # 用户参数后覆盖默认注入，但运行身份/HLS 由控制面兜底
        env_vars.update(params.get("env") or {})
        if params.get("branch"):
            env_vars["HERMIT_GIT_BRANCH"] = params["branch"]
        env_vars["HLS_CRON_ENABLED"] = "1" if params.get("hls_enabled", True) else "0"
        env_vars["HLS_TIMEOUT_SECONDS"] = str(HLS_TIMEOUT_SECONDS)
        env_vars["HOSTNAME"] = container_name
        env_vars.pop(THINKING_LEVEL_ENV, None)
        env_vars.pop("CLAUDE_CODE_EFFORT_LEVELS", None)
        return env_vars

    def _read_hls_state(container_name):
        try:
            with open(os.path.join(app.config["LOGS_ROOT"], container_name, "hls_cron.json"), "r", encoding="utf-8-sig") as f:
                data = json.load(f)
            return bool(data.get("enabled"))
        except Exception:
            return None

    def _params_from_container(container):
        """已有卡片：优先读 container.json；老卡片从 Docker 实际限制/env/labels/状态文件推导。"""
        name = container.name
        stored = _read_container_params(name)
        labels = ((container.attrs or {}).get("Config", {}) or {}).get("Labels", {}) or {}
        env = {}
        for item in ((container.attrs or {}).get("Config", {}) or {}).get("Env", []) or []:
            if "=" in item:
                k, v = item.split("=", 1)
                if k in ("HLS_CRON_ENABLED", "HLS_TIMEOUT_SECONDS", "HERMIT_GIT_BRANCH"):
                    env[k] = v
        nano = int(((container.attrs or {}).get("HostConfig", {}) or {}).get("NanoCpus") or 0)
        actual_cpu = int(round(nano / 10_000_000)) if nano else 0
        label_cpu = labels.get("hermit.cpu_percent")
        hls_state = _read_hls_state(name)
        if hls_state is None:
            hls_state = str(env.get("HLS_CRON_ENABLED", labels.get("hermit.hls_enabled", "0"))).lower() not in ("0", "false", "no")
        params = {
            "schema_version": CONTAINER_PARAM_SCHEMA_VERSION,
            "name": derive_agent_basename(name),
            "type": labels.get("hermit.agent_type", ""),
            "image": labels.get("hermit.image") or AGENT_SPECS.get(labels.get("hermit.agent_type", ""), {}).get("image", ""),
            "branch": labels.get("hermit.branch") or env.get("HERMIT_GIT_BRANCH", ""),
            "host_port": container_host_port(container),
            "mounts": [],
            # 老卡片没有 label 时以 Docker HostConfig.NanoCpus 为准，不能凭空显示 80%
            "cpu_percent": int(float(label_cpu)) if label_cpu not in (None, "") else actual_cpu,
            "env": {k: v for k, v in env.items() if k not in ("HLS_CRON_ENABLED", "HLS_TIMEOUT_SECONDS")},
            "hls_enabled": hls_state,
        }
        params.update({k: v for k, v in stored.items() if v not in (None, "")})
        return params


    def _tail_logs(container, tail):
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or (getattr(container, "labels", {}) or {})
        agent_type = labels.get("hermit.agent_type", "")
        log_path = log_path_for_agent_type(agent_type)
        try:
            result = container.exec_run(["/bin/sh", "-lc", f"tail -{tail} '{log_path}' 2>/dev/null"], user=AGENT_RUNTIME_USER)
            if isinstance(result.output, bytes):
                return result.output.decode("utf-8", errors="replace")
            return str(result.output)
        except Exception:
            return ""

    def _full_logs(container):
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or (getattr(container, "labels", {}) or {})
        agent_type = labels.get("hermit.agent_type", "")
        log_path = log_path_for_agent_type(agent_type)
        try:
            result = container.exec_run(["/bin/sh", "-lc", f"cat '{log_path}' 2>/dev/null"], user=AGENT_RUNTIME_USER)
            if isinstance(result.output, bytes):
                return result.output.decode("utf-8", errors="replace")
            return str(result.output)
        except Exception:
            return ""

    def _copy_workspace_tree(src_dir, dst_dir):
        import subprocess, shutil
        _d("copy", f"src={src_dir} dst={dst_dir}")
        if not os.path.isdir(src_dir):
            raise FileNotFoundError(f"Source workspace not found: {src_dir}")
        if os.path.exists(dst_dir):
            raise FileExistsError(f"目标工作空间已存在: {dst_dir}，请先删除再试")
        result = subprocess.run(["cp", "-a", src_dir, dst_dir], capture_output=True, text=True, timeout=3600)
        if result.returncode != 0:
            raise RuntimeError(f"copy failed: {result.stderr}")
        _d("copy", "cp -a done")
        sessions_dir = os.path.join(dst_dir, "sessions")
        os.makedirs(sessions_dir, exist_ok=True)
        try:
            os.chown(dst_dir, 501, 20)
            os.chown(sessions_dir, 501, 20)
        except Exception:
            pass
        _d("copy", "chown done")

    def _registry_volume():
        """注册表共享卷：宿主机 config/registry → 容器内 /config（rw）。

        这样 Hub 卡片用默认路径 /config/tools_registry.json 就能读到 control 面板
        「注册」写入的记录（修掉两边各写一份、Hub 页面看不到注册的问题）。
        """
        path = os.path.join(app.config["HOST_CONFIG_ROOT"], "registry")
        os.makedirs(path, exist_ok=True)
        return {path: {"bind": "/config", "mode": "rw"}}

    # ---- 每张卡片自己的注入文件 project/claudeagent.md（核心目标）----
    def _prepare_workspace_dirs(container_name):
        """准备好卡片的 workspace / logs / sessions 目录，并放成 777（容器内 agent 要能写）。

        用**容器内路径**（/workspaces、/logs）——它们就是宿主机上对应的 bind 目录；
        千万别用 HOST_* （那是宿主机路径，只该传给 Docker 当 bind source）。
        权限必须是 777：建卡后 control 会通过 SFTP 把规则文件写进 project/，写不进去卡片就废了。
        """
        ws_root = app.config["WORKSPACES_ROOT"]
        log_root = app.config.get("LOGS_ROOT", "/logs")
        for d in (f"{log_root}/{container_name}",
                  f"{ws_root}/{container_name}",
                  f"{ws_root}/{container_name}/sessions"):
            try:
                os.makedirs(d, mode=0o777, exist_ok=True)
                os.chmod(d, 0o777)
                os.chown(d, AGENT_UID, AGENT_GID)
            except Exception as e:
                print("[workspace] prepare %s failed: %s" % (d, e), flush=True)

    def _agent_profile_path(container_name):
        """claudeagent.md 的路径（**容器内路径**）。

        注意：control 自己是跑在容器里的，读写文件必须用容器内挂载路径（/workspaces/...）；
        HOST_WORKSPACES_ROOT 是宿主机路径，只适合传给 Docker 当 bind source（create/recreate 用）。
        混用会把文件写到 control 自己文件系统里一个叫 "C:" 的目录下——踩过。
        """
        return os.path.join(app.config["WORKSPACES_ROOT"], container_name, CLAUDEAGENT_FILENAME)

    def ensure_agent_profile(container_name, host_port=None, agent_type=None):
        """确保卡片有 claudeagent.md —— **默认空文件**（不写模板、绝不覆盖已有内容）。

        内容由用户通过面板「任务」按钮或 GET/PUT API 填写；空文件 run_claude.js 不注入。

        注意（踩过的坑）：这里会**先于 Docker** 创建卡片工作目录，所以必须把目录放成 777。
        否则 Docker 发现目录已存在就不会再按 777 建，容器里的 agent 用户（uid 501）写不进去，
        建卡后的规则下发（SFTP 写 project/）会 Permission denied，卡片一出生就"失联"
        （没有 run_claude.js/start.sh，初始消息直接 MODULE_NOT_FOUND）。
        """
        path = _agent_profile_path(container_name)
        try:
            _prepare_workspace_dirs(container_name)
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as f:
                    f.write("")
            try:
                os.chown(path, AGENT_UID, AGENT_GID)
                os.chmod(path, 0o664)
            except Exception:
                pass
        except Exception as e:
            print("[claudeagent] ensure %s failed: %s" % (path, e), flush=True)
        return path

    def create_agent(agent_type, custom_name, body=None):
        _d("create", f"ENTRY: type={agent_type} name={custom_name}")
        if agent_type not in AGENT_SPECS:
            raise ValueError("Unsupported agent type")
        if not str(custom_name or "").strip():
            raise ValueError("容器名称不能为空")
        params = _normalize_container_params(body or {}, agent_type=agent_type, name=custom_name)
        spec = AGENT_SPECS[params["type"]]
        host_port = params["host_port"]
        if host_port is None:
            host_port = find_next_port()
        else:
            for c in display_containers():
                if container_host_port(c) == host_port:
                    raise ValueError(f"宿主端口 {host_port} 已被 {c.name} 占用")
        normalized_name = params["name"]
        container_name = f"{host_port}-{normalized_name}"
        params["host_port"] = host_port
        params["name"] = normalized_name
        _d("create", f"container={container_name} host_port={host_port} cpu={params['cpu_percent']}%")
        labels = {
            MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE,
            "hermit.agent_type": params["type"],
            "hermit.host_port": str(host_port),
            "hermit.service_port": str(SERVICE_PORT),
            "hermit.params_version": str(CONTAINER_PARAM_SCHEMA_VERSION),
            "hermit.cpu_percent": str(params["cpu_percent"]),
            "hermit.image": params["image"],
            "hermit.branch": params["branch"],
            "hermit.hls_enabled": "1" if params["hls_enabled"] else "0",
        }
        # 注意：control 自己跑在容器里，创建目录/改权限必须用**容器内路径**（/workspaces、/logs）；
        # host_* 只是传给 Docker 当 bind source 的宿主机路径。目录必须是 777。
        _prepare_workspace_dirs(container_name)
        ensure_agent_profile(container_name, host_port, params["type"])
        volumes = _build_runtime_volumes(container_name, params, spec)
        log_config = LogConfig(type=LogConfig.types.JSON, config={"max-size": "500m", "max-file": "2"})
        env_vars = _build_runtime_env(container_name, params, spec)

        # 读取额外的端口映射
        port_map = {f"{SERVICE_PORT}/tcp": host_port}
        for p in _read_port_config(container_name):
            parts = str(p).split(":")
            if len(parts) == 2:
                port_map[f"{parts[0]}/tcp"] = int(parts[1])

        container = docker_client_or_default().containers.run(
            params["image"],
            name=container_name,
            detach=True,
            tty=True,
            stdin_open=True,
            user=AGENT_RUNTIME_USER,
            environment=env_vars,
            labels=labels,
            ports=port_map,
            volumes=volumes,
            restart_policy={"Name": "unless-stopped"},
            log_config=log_config,
            network="hermit-claw_openclaw-network",
            extra_hosts=["host.docker.internal:host-gateway"],
            shm_size="8g",
            # R33/R34：CPU 百分比 -> NanoCpus（80% = 0.8 core = 800000000）
            nano_cpus=int(params["cpu_percent"]) * 10_000_000,
            device_requests=[docker.types.DeviceRequest(count=-1, capabilities=[["gpu"]])],
        )
        _write_container_params(container_name, params)
        _sync_hls_state(container_name, params["hls_enabled"])
        _d("create", f"container.run() done, id={container.id} cpu={params['cpu_percent']}%")

        result = {
            "container_name": container.name,
            "agent_type": params["type"],
            "host_port": host_port,
            "service_port": SERVICE_PORT,
            "cpu_percent": params["cpu_percent"],
            "hls_enabled": params["hls_enabled"],
            "params": params,
            "created_at": now_iso(),
        }
        _d("create", f"RETURN: {result}")
        return result

    def recreate_agent(container_name, body=None):
        """R34：用同一套参数模型重建；body 为空时沿用 container.json / 现有 env。"""
        container = docker_client_or_default().containers.get(container_name)
        existing = _params_from_container(container)
        params = _normalize_container_params(body or {}, existing=existing)
        if params["type"] not in AGENT_SPECS:
            raise ValueError("Unsupported agent type")
        spec = AGENT_SPECS[params["type"]]
        old_host_port = container_host_port(container)
        if old_host_port is None:
            raise RuntimeError("Missing port binding")
        host_port = params.get("host_port") or old_host_port
        if host_port != old_host_port:
            for c in display_containers():
                if c.name != container_name and container_host_port(c) == host_port:
                    raise ValueError(f"宿主端口 {host_port} 已被 {c.name} 占用")
        params["host_port"] = host_port
        params["name"] = params["name"]

        # 可选代码分支：只在明确填写且与当前记录不同时切换；失败则保留旧容器不动。
        if params.get("branch") and params["branch"] != existing.get("branch"):
            project = project_path_for_agent_type(params["type"])
            result = container.exec_run(
                ["git", "-C", project, "checkout", params["branch"]],
                user=AGENT_RUNTIME_USER,
            )
            output = (result.output or b"").decode("utf-8", "replace").strip()
            if getattr(result, "exit_code", 1) != 0:
                raise ValueError(f"git checkout {params['branch']} 失败：{output or 'unknown error'}")

        _prepare_workspace_dirs(container_name)
        ensure_agent_profile(container_name, host_port, params["type"])
        volumes = _build_runtime_volumes(container_name, params, spec)
        log_config = LogConfig(type=LogConfig.types.JSON, config={"max-size": "500m", "max-file": "2"})
        env_vars = _build_runtime_env(container_name, params, spec)
        container.remove(force=True)

        try:
            docker_client_or_default().images.pull(params["image"])
        except Exception:
            pass

        labels = {
            MANAGED_LABEL_KEY: MANAGED_LABEL_VALUE,
            "hermit.agent_type": params["type"],
            "hermit.host_port": str(host_port),
            "hermit.service_port": str(SERVICE_PORT),
            "hermit.params_version": str(CONTAINER_PARAM_SCHEMA_VERSION),
            "hermit.cpu_percent": str(params["cpu_percent"]),
            "hermit.image": params["image"],
            "hermit.branch": params["branch"],
            "hermit.hls_enabled": "1" if params["hls_enabled"] else "0",
        }
        new_container = docker_client_or_default().containers.run(
            params["image"],
            name=container_name,
            detach=True,
            tty=True,
            stdin_open=True,
            user=AGENT_RUNTIME_USER,
            environment=env_vars,
            labels=labels,
            ports={f"{SERVICE_PORT}/tcp": host_port, **{p.split(":")[0]+"/tcp": int(p.split(":")[1]) for p in _read_port_config(container_name) if ":" in p}},
            volumes=volumes,
            restart_policy={"Name": "unless-stopped"},
            log_config=log_config,
            network="hermit-claw_openclaw-network",
            extra_hosts=["host.docker.internal:host-gateway"],
            shm_size="8g",
            nano_cpus=int(params["cpu_percent"]) * 10_000_000,
            device_requests=[docker.types.DeviceRequest(count=-1, capabilities=[["gpu"]])],
        )
        _write_container_params(container_name, params)
        _sync_hls_state(container_name, params["hls_enabled"])
        if host_port != old_host_port:
            try:
                frpc_sync(add_ports=[host_port], remove_ports=[old_host_port], reason=f"recreate:{container_name}")
            except Exception as e:
                _d("recreate", f"frpc_sync failed {container_name}: {e}")
        return {
            "container_name": new_container.name,
            "agent_type": params["type"],
            "host_port": host_port,
            "ssh_port": host_port - 10000,
            "service_port": SERVICE_PORT,
            "cpu_percent": params["cpu_percent"],
            "hls_enabled": params["hls_enabled"],
            "params": params,
            "recreated_at": now_iso(),
        }

    def fork_agent(container_name, fork_name=None):
        import shutil, traceback
        _d("fork", f"=== FORK START: {container_name} ===")
        
        container = docker_client_or_default().containers.get(container_name)
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or (getattr(container, "labels", {}) or {})
        agent_type = labels.get("hermit.agent_type") or ""
        _d("fork", f"agent_type={agent_type}")
        
        if agent_type not in AGENT_SPECS:
            raise ValueError(f"Unsupported agent type: {agent_type}")

        new_host_port = find_next_port()
        if fork_name and fork_name.strip():
            base_name = _safe_name_part(fork_name.strip())
        else:
            base_name = derive_agent_basename(container_name)
        new_container_name = f"{new_host_port}-{base_name}"

        src_workspace = f"/workspaces/{container_name}"
        dst_workspace = f"/workspaces/{new_container_name}"
        dst_logs = f"/logs/{new_container_name}"
        _d("fork", f"src={src_workspace} dst={dst_workspace}")

        try:
            _d("fork", "Step1: _copy_workspace_tree")
            _copy_workspace_tree(src_workspace, dst_workspace)
            
            _d("fork", "Step2: makedirs dst_logs")
            os.makedirs(dst_logs, exist_ok=True)
            try:
                os.chown(dst_logs, 501, 20)
            except Exception:
                pass

            _d("fork", "Step3: create_agent")
            body = {"message": ""}
            payload = create_agent(agent_type, base_name, body=body)
            _d("fork", f"payload={payload}")
            
            created_name = payload["container_name"]
            if created_name != new_container_name:
                created_container = docker_client_or_default().containers.get(created_name)
                created_container.remove(force=True)
                raise RuntimeError(f"Fork expected {new_container_name}, got {created_name}")

            _d("fork", "Step4: add_frpc_rule")
            add_frpc_rule(payload["host_port"])
            
            _d("fork", "Step5: sleep 5 then scp")
            project_path = project_path_for_agent_type(agent_type)
            import time
            time.sleep(5)
            
            scp_rules_to_container(payload["container_name"], project_path)
            
            _d("fork", f"SUCCESS: {payload}")
            return payload
        except FileExistsError as e:
            _d("fork", f"ERROR FileExistsError: {e}")
            raise ValueError(str(e))
        except Exception as e:
            _d("fork", f"ERROR: {e}\n{traceback.format_exc()}")
            shutil.rmtree(dst_workspace, ignore_errors=True)
            shutil.rmtree(dst_logs, ignore_errors=True)
            raise

    def format_item(container, tail):
        port = container_host_port(container)
        agent_type = agent_type_of(container)
        with _USAGE_LOCK:
            usage = dict(_USAGE_CACHE.get(container.name) or {}) or None
        agent_state_file, stuck, over_limit, timed_out = card_billing_state(container, usage)
        # 熔断 > 卡死 > 48h 超时 > 普通 running/idle：面板金额和状态灯都跟着变
        if over_limit:
            display_state = "limit"
        elif stuck:
            display_state = "stuck"
        elif timed_out:
            display_state = "timeout"
        else:
            display_state = agent_states.get(container.name, "idle")
        item = {
            "container_name": container.name,
            "agent_type": agent_type,
            "status": getattr(container, "status", "unknown"),
            "host_port": port,
            "ssh_port": port - 10000 if port else None,
            "service_port": SERVICE_PORT,
            "managed": is_managed(container),
            "logs": _tail_logs(container, tail=200),
            "state": display_state,
            "agent_state": agent_state_file,
            "stuck": stuck,
            "over_limit": over_limit,
            "timed_out": timed_out,
            "daily_limit": CARD_DAILY_LIMIT,
            "registered": _tool_record_for_container(container.name) is not None,
            "ports": _read_port_config(container.name),
            # 今日花费（人民币，按 DeepSeek 分时价估算）；后台线程每 5 分钟刷新，未刷新到为 None
            "today_cost": (usage or {}).get("cost"),
            "today_usage": usage,
        }
        try:
            p = _params_from_container(container)
            item.update({
                "params_version": p.get("schema_version"),
                "cpu_percent": p.get("cpu_percent"),
                "hls_enabled": p.get("hls_enabled"),
                "image": p.get("image"),
                "branch": p.get("branch"),
            })
        except Exception:
            pass
        return item

    @app.get("/api/agents/<path:name>/ssh-info")
    def api_agent_ssh_info(name):
        try:
            container = docker_client_or_default().containers.get(name)
            return jsonify({
                "host": "localhost",
                "port": 22,
                "user": "agent",
                "password": "agent",
                "container": container.name,
            })
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404

    @app.get("/api/agents/<path:name>/ssh-terminal")
    def api_agent_ssh_terminal(name):
        try:
            container = docker_client_or_default().containers.get(name)
            container_name = container.name
            html = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>Terminal - {name}</title>
  <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/xterm@5.3.0/css/xterm.css"/>
  <script src="https://cdn.jsdelivr.net/npm/xterm@5.3.0/lib/xterm.js"></script>
  <script src="https://cdn.jsdelivr.net/npm/xterm-addon-fit@0.8.0/lib/xterm-addon-fit.js"></script>
  <style>
    body {{ margin: 0; padding: 4px; background: #1e1e1e; overflow: hidden; }}
    #terminal {{ width: 100%; height: 100vh; }}
    #drop-hint {{ position: fixed; inset: 0; display: none; align-items: center; justify-content: center; background: rgba(0,0,0,0.6); color: #fff; font: 16px sans-serif; z-index: 99; border: 3px dashed #4caf50; box-sizing: border-box; }}
    #drop-hint.show {{ display: flex; }}
  </style>
</head>
<body>
  <div id="terminal"></div>
  <div id="drop-hint">松开鼠标：上传到当前目录</div>
  <script>
    const term = new Terminal({{ cursorBlink: true, fontSize: 14, fontFamily: 'Menlo, Monaco, "Courier New", monospace' }});
    const fitAddon = new FitAddon.FitAddon();
    term.loadAddon(fitAddon);
    term.open(document.getElementById('terminal'));
    fitAddon.fit();

    const wsProtocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const WS_TOKEN = '{ws_token()}';
    const wsUrl = wsProtocol + '//' + location.host + '/ws/ssh?container={container_name}&token=' + encodeURIComponent(WS_TOKEN);
    const ws = new WebSocket(wsUrl);

    ws.onopen = () => {{
      term.write('\\x1b[32mConnected to {container_name} via SSH\\x1b[0m\\r\\n');
      term.onData(data => ws.send(data));
    }};

    ws.onmessage = (event) => {{
      term.write(event.data);
    }};

    ws.onclose = () => {{
      term.write('\\r\\n\\x1b[31m[Connection Closed]\\x1b[0m\\r\\n');
    }};

    ws.onerror = (err) => {{
      term.write('\\r\\n\\x1b[31m[WebSocket Error]\\x1b[0m\\r\\n');
    }};

    // ---- 拖拽上传：文件落到交互 shell 的当前目录 ----
    const dropHint = document.getElementById('drop-hint');
    const DROP_CHUNK = 4 * 1024 * 1024;

    async function sendFile(file) {{
      if (ws.readyState !== WebSocket.OPEN) {{
        term.write('\\r\\n\\x1b[31m[上传] 连接已断开\\x1b[0m\\r\\n');
        return;
      }}
      term.write('\\x1b[36m[上传] ' + file.name + ' (' + file.size + ' 字节)…\\x1b[0m\\r\\n');
      ws.send('\\u0000' + JSON.stringify({{ t: 'drop-start', name: file.name, size: file.size }}));
      const buf = await file.arrayBuffer();
      for (let off = 0; off < buf.byteLength; off += DROP_CHUNK) {{
        ws.send(buf.slice(off, off + DROP_CHUNK));
      }}
      ws.send('\\u0000' + JSON.stringify({{ t: 'drop-end', name: file.name }}));
    }}

    ['dragenter', 'dragover'].forEach(ev => window.addEventListener(ev, e => {{
      e.preventDefault();
      if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
      dropHint.classList.add('show');
    }}));
    window.addEventListener('dragleave', e => {{
      if (e.relatedTarget === null) dropHint.classList.remove('show');
    }});
    window.addEventListener('drop', async e => {{
      e.preventDefault();
      dropHint.classList.remove('show');
      const files = e.dataTransfer ? Array.from(e.dataTransfer.files) : [];
      for (const f of files) await sendFile(f);
    }});

    window.addEventListener('resize', () => fitAddon.fit());
  </script>
</body>
</html>"""
            return html, 200, {"Content-Type": "text/html"}
        except docker.errors.NotFound:
            return "Container not found", 404

    @sock.route("/ws/ssh")
    def ws_ssh(ws):
        import threading
        # 鉴权：没有正确 token 直接拒绝（不泄露任何信息）
        if not ws_token_ok():
            try:
                ws.send('{"type":"error","message":"unauthorized: missing or bad token"}')
            except Exception:
                pass
            try:
                ws.close()
            except Exception:
                pass
            return
        container_name = request.args.get("container")
        if not container_name:
            ws.close()
            return

        try:
            client = docker_client_or_default()
            try:
                container = client.containers.get(container_name)
            except Exception:
                ws.close()
                return
            labels = ((container.attrs or {}).get("Config", {}) or {}).get("Labels", {}) or {}
            agent_type = labels.get("hermit.agent_type", "")
            if agent_type in ("claude", "ollama"):
                project_path = "/home/agent/.claude/workspace/project"
            else:
                project_path = "/home/agent/.openclaw/workspace/project"

            import paramiko
        except ImportError:
            ws.send("paramiko not installed\r\n")
            ws.close()
            return

        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())

        try:
            ssh.connect(
                hostname=container_name,
                port=22,
                username="agent",
                password="agent",
                timeout=10,
                allow_agent=False,
                look_for_keys=False,
            )
            transport = ssh.get_transport()
            if not transport:
                ws.close()
                return
            transport.set_keepalive(10)

            chan = ssh.invoke_shell(term="xterm-256color", width=80, height=24)
            chan.settimeout(0.1)

            chan.send(f"cd {project_path}\r")
            chan.send("clear\r")

            def pump():
                try:
                    while True:
                        if chan.exit_status_ready():
                            break
                        try:
                            data = chan.recv(65536)
                            if data:
                                ws.send(data.decode('utf-8', errors='replace'))
                            else:
                                break
                        except Exception:
                            pass
                except Exception:
                    pass
                finally:
                    try:
                        chan.close()
                    except Exception:
                        pass
                    ws.close()
                    ssh.close()

            t = threading.Thread(target=pump, daemon=True)
            t.start()

            # ---- 拖拽上传：二进制帧是文件内容，\x00{ 开头的文本帧是控制消息 ----
            DROP_MAX = 200 * 1024 * 1024
            drop = {"name": None, "buf": bytearray()}

            def _reset_drop():
                drop["name"] = None
                drop["buf"] = bytearray()

            def _drop_error(text):
                try:
                    ws.send("\r\n\x1b[31m[上传失败] %s\x1b[0m\r\n" % text)
                except Exception:
                    pass

            def _shell_cwd(sftp):
                """让交互 shell 把 pwd 写进临时文件，从而拿到它此刻的 cwd。"""
                probe = "/tmp/.dndcwd-" + uuid.uuid4().hex[:8]
                try:
                    # \x15 先清掉用户可能敲了一半的输入行
                    chan.send("\x15pwd > %s\r" % probe)
                    deadline = time.time() + 4
                    while time.time() < deadline:
                        try:
                            with sftp.open(probe, "r") as fh:
                                return fh.read().decode("utf-8", "replace").strip()
                        except IOError:
                            time.sleep(0.05)
                    return None
                finally:
                    try:
                        sftp.remove(probe)
                    except Exception:
                        pass

            def _finish_drop():
                name = drop["name"] or "upload"
                data = bytes(drop["buf"])
                _reset_drop()
                try:
                    sftp = ssh.open_sftp()
                except Exception as exc:
                    _drop_error("SFTP 不可用: %s" % exc)
                    return
                dest = None
                try:
                    cwd = _shell_cwd(sftp)
                    if not cwd:
                        _drop_error("拿不到当前目录（shell 可能正停在前台程序里）")
                        return
                    dest = os.path.join(cwd, name)
                    with sftp.file(dest, "wb") as fh:
                        fh.write(data)
                except Exception as exc:
                    _drop_error("写入失败: %s" % exc)
                    return
                finally:
                    try:
                        sftp.close()
                    except Exception:
                        pass
                try:
                    ws.send("\r\n\x1b[32m[已上传] %s（%d 字节）→ %s\x1b[0m\r\n"
                            % (name, len(data), dest))
                except Exception:
                    pass

            while True:
                try:
                    msg = ws.receive(timeout=0.05)
                    if isinstance(msg, (bytes, bytearray)):
                        if drop["name"] is not None:
                            drop["buf"].extend(msg)
                            if len(drop["buf"]) > DROP_MAX:
                                _reset_drop()
                                ws.send("\r\n\x1b[31m[上传失败] 文件超过 200MB\x1b[0m\r\n")
                        continue
                    if msg:
                        if msg.startswith("\x00{"):
                            try:
                                ctl = json.loads(msg[1:])
                            except Exception:
                                continue
                            if ctl.get("t") == "drop-start":
                                raw_name = str(ctl.get("name") or "upload").replace("\\", "/")
                                drop["name"] = os.path.basename(raw_name) or "upload"
                                drop["buf"] = bytearray()
                            elif ctl.get("t") == "drop-end" and drop["name"] is not None:
                                _finish_drop()
                            continue
                        chan.send(msg)
                except Exception:
                    break

        except Exception as e:
            try:
                ws.send(f"\r\n[SSH Error: {e}]\r\n")
            except Exception:
                pass
            ws.close()
        finally:
            try:
                ssh.close()
            except Exception:
                pass

    @app.get("/api/agent-types")
    def api_agent_types():
        return jsonify({"items": [{"value": k, "label": k} for k in AGENT_SPECS]})

    @app.get("/api/container-param-schema")
    def api_container_param_schema():
        """R34：harness/hermit 对照同一套字段/默认值/校验的机器可读版本。"""
        return jsonify(CONTAINER_PARAM_SCHEMA)

    @app.get("/api/agents/<path:name>/params")
    def api_agent_params(name):
        try:
            container = _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        return jsonify({"ok": True, "container_name": name,
                        "schema_version": CONTAINER_PARAM_SCHEMA_VERSION,
                        "params": _params_from_container(container)})

    @app.post("/api/claude-ask")
    def api_claude_ask():
        try:
            data = request.get_json() or {}
            user_message = data.get("message", "").strip()
            img_base64 = data.get("img")  # 可选，图片base64编码
            if not user_message:
                return jsonify({"error": "message is required"})
            system_prompt = "我问个问题，不需要改任何代码或者文件，参考文档在 /config 和/logs 目录"
            full_message = f"{system_prompt}\n\n{user_message}"
            log_file = "/logs/hermit/debug.log"
            tmp_file = tempfile.mktemp(suffix=".txt", dir="/app")
            with open(tmp_file, "w", encoding="utf-8") as f:
                f.write(full_message)
            
            # 读取 settings.json，注入所有环境变量（包括 ANTHROPIC_BASE_URL、API_KEY 等）
            env = os.environ.copy()
            settings_path = "/config/claude/settings.json"
            if os.path.exists(settings_path):
                try:
                    with open(settings_path, "r", encoding="utf-8") as f:
                        settings_data = json.load(f)
                        if "env" in settings_data and isinstance(settings_data["env"], dict):
                            for k, v in settings_data["env"].items():
                                if k not in env:
                                    env[k] = str(v)
                except Exception:
                    pass

            # 设置 permission mode 为 bypassPermissions，并覆盖 system prompt
            env["CLAUDE_PERMISSION_MODE"] = "bypassPermissions"
            env["CLAUDE_SYSTEM_PROMPT"] = "本项目非回合对话模式，对话后必须交付完整代码与交付件，使命必达。禁止中途确认，禁止未完成中断。禁止进入plan模式，直接行动，立刻调用工具，只输出结果。优先使用`Glob`/`Grep`工具代替`Read`工具。"

            # 读取 config.json，提取 ANTHROPIC_AUTH_TOKEN（补充 API_KEY）
            config_path = "/config/claude/config.json"
            if os.path.exists(config_path):
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        cfg_data = json.load(f)
                        providers = (cfg_data.get("claude", {}).get("providers", {}).values())
                        for provider in providers:
                            env_cfg = provider.get("settingsConfig", {}).get("env", {})
                            auth_token = env_cfg.get("ANTHROPIC_AUTH_TOKEN")
                            if auth_token:
                                env["ANTHROPIC_API_KEY"] = str(auth_token)
                                break
                except Exception as e:
                    with open(log_file, "a", encoding="utf-8") as f:
                        f.write(f"Error loading config.json: {str(e)}\n")

            with open(log_file, "a", encoding="utf-8") as f:
                f.write(f"\n=== {now_iso()} ===\n")
                f.write(f"User message: {user_message}\n")
                f.write(f"Full message:\n{full_message}\n")
                f.write(f"Temp file: {tmp_file}\n")
                f.write(f"API Key present: {'Yes' if 'ANTHROPIC_API_KEY' in env else 'No'}\n")
                f.write(f"BASE_URL present: {'Yes' if 'ANTHROPIC_BASE_URL' in env else 'No'}\n")
                f.write(f"Image present: {'Yes' if img_base64 else 'No'}\n")

            # 如果有图片，保存到临时文件并在消息中引用
            img_path = None
            if img_base64:
                img_path = tempfile.mktemp(suffix=".png", dir="/home/agent/.claude/workspace/project")
                try:
                    img_data = img_base64
                    if ',' in img_data:
                        img_data = img_data.split(',')[1]
                    with open(img_path, "wb") as f:
                        f.write(base64.b64decode(img_data))
                    # 在消息中引用图片
                    with open(tmp_file, "a", encoding="utf-8") as f:
                        f.write(f"\n\n[图片参考: {img_path}]\n")
                except Exception as e:
                    with open(log_file, "a", encoding="utf-8") as f:
                        f.write(f"Image save error: {str(e)}\n")

            # harness 控制面板只做问答，-p 模式不需要权限参数，root 下正常运行
            result = subprocess.run(
                ["claude", "-p", tmp_file, "--add-dir", "/config"],
                capture_output=True, text=True, timeout=172800,  # 48小时
                env=env
            )
            os.unlink(tmp_file)
            if img_path and os.path.exists(img_path):
                os.unlink(img_path)
            output = result.stdout
            stderr = result.stderr
            with open(log_file, "a", encoding="utf-8") as f:
                f.write(f"Return code: {result.returncode}\n")
                f.write(f"STDOUT:\n{output}\n")
                f.write(f"STDERR:\n{stderr}\n")
            return jsonify({"response": output or "(无输出)"})
        except subprocess.TimeoutExpired:
            return jsonify({"error": "请求超时（48小时）"})
        except Exception as e:
            return jsonify({"error": str(e)})

    @app.get("/api/agents")
    def api_agents():
        try:
            tail = int(request.args.get("tail", DEFAULT_TAIL_LINES))
        except ValueError:
            tail = DEFAULT_TAIL_LINES
        tail = max(1, min(200, tail))
        items = [format_item(c, tail) for c in display_containers()]
        return jsonify({"generated_at": now_iso(), "items": items})

    @app.post("/api/agents")
    def api_create_agent():
        body = request.get_json(silent=True) or {}
        agent_type = (body.get("type") or "").strip()
        name = body.get("name") or ""
        try:
            payload = create_agent(agent_type, name, body)
            add_frpc_rule(payload["host_port"])
            if agent_type in ("claude", "ollama"):
                scp_rules_to_container(payload["container_name"], "/home/agent/.claude/workspace/project")
            else:
                scp_rules_to_container(payload["container_name"], "/home/agent/.openclaw/workspace/project")
            return jsonify(payload), 201
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except docker.errors.ImageNotFound:
            return jsonify({"error": "Agent image missing. Please run: docker compose build"}), 400
        except docker.errors.APIError as e:
            return jsonify({"error": f"Docker API error: {str(e)}"}), 500
        except RuntimeError as e:
            return jsonify({"error": str(e)}), 409

    def _require_managed(name):
        container = docker_client_or_default().containers.get(name)
        if not is_managed(container) and not is_compose_member(container):
            raise PermissionError("Container is not managed by this control plane")
        return container

    @app.get("/api/agents/<path:name>/logs")
    def api_logs(name):
        try:
            tail = int(request.args.get("tail", DEFAULT_TAIL_LINES))
        except ValueError:
            tail = DEFAULT_TAIL_LINES
        tail = max(1, min(1000, tail))
        try:
            container = _require_managed(name)
            return jsonify({"container_name": name, "logs": _tail_logs(container, tail)})
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404

    @app.get("/api/agents/<path:name>/logs/download")
    def api_logs_download(name):
        try:
            container = _require_managed(name)
            data = _full_logs(container).encode("utf-8")
            return send_file(
                BytesIO(data),
                mimetype="text/plain; charset=utf-8",
                as_attachment=True,
                download_name=f"{name}.log",
            )
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404

    def _dispatch_to_agent(container, container_name, agent_type, message, with_image=False):
        """把一条指令交给容器内的 agent 执行，返回 (ok, error)。

        claude/ollama 走容器内 run_claude.js（= 容器内置接口），openclaw 走 openclaw agent。
        with_image=True 时带上 CLAUDE_IMG=1：run_claude.js 会把 project/tmp.png 追加到消息里
        （这就是"给卡片发图片"的落点，见 api_upload_image）。
        """
        if agent_type in ("claude", "ollama"):
            agent_states[container_name] = "thinking"
            msg_b64 = base64.b64encode(message.encode("utf-8")).decode("ascii")
            img_env = "CLAUDE_IMG=1 " if with_image else ""
            script = (f"{img_env}CLAUDE_PERMISSION_MODE=bypassPermissions CLAUDE_MSG='{msg_b64}' "
                      "node /home/agent/.claude/workspace/project/run_claude.js")
            try:
                container.exec_run(["/bin/sh", "-c", f"echo '{script}' > /tmp/send_msg.sh && chmod +x /tmp/send_msg.sh"], user=AGENT_RUNTIME_USER)
                container.exec_run(["/bin/sh", "-lc", "nohup /tmp/send_msg.sh >> /home/agent/.claude/workspace/project/logs/agent_tui.log 2>&1 &"],
                                   user=AGENT_RUNTIME_USER, detach=True)
            except Exception as e:
                return False, str(e)
            return True, None

        # openclaw：先把 gateway 的 bind/mode 去掉再用 openclaw agent 发消息
        log_path = "/home/agent/.openclaw/workspace/project/logs/agent_tui.log"
        escaped_msg = message.replace("'", "'\"'\"'")
        msg_b64 = base64.b64encode(message.encode("utf-8")).decode("ascii")
        script = (f"node -e 'const fs=require(\"fs\"); const p=process.env.HOME+\"/.openclaw/openclaw.json\"; "
                  "const j=JSON.parse(fs.readFileSync(p,\"utf8\")); delete j.gateway.bind; delete j.gateway.mode; "
                  "fs.writeFileSync(p,JSON.stringify(j));'; "
                  f"echo '{msg_b64}' | base64 -d | openclaw agent --session-id main -m \"$(cat)\" >> '{log_path}' 2>&1")
        try:
            ts = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
            container.exec_run(["/bin/sh", "-c", f"echo '[{ts}] $ {escaped_msg}' >> '{log_path}'"], user=AGENT_RUNTIME_USER)
            container.exec_run(["/bin/sh", "-c", f"echo '{script}' > /tmp/send_msg.sh && chmod +x /tmp/send_msg.sh"], user=AGENT_RUNTIME_USER)
            container.exec_run(["/bin/sh", "-lc", f"nohup /tmp/send_msg.sh >> '{log_path}' 2>&1 &"], user=AGENT_RUNTIME_USER, detach=True)
        except Exception as e:
            return False, str(e)
        return True, None

    @app.post("/api/agents/<path:name>/image")
    def api_upload_image(name):
        """把一张图片写进卡片工作目录（默认 tmp.png），供 run_claude.js 的图文模式使用。

        路线：面板（粘贴确认 / 拖入 / 选择文件）→ base64 → 宿主机 workspaces/<name>/tmp.png
        （= 容器内 /home/agent/.claude/workspace/project/tmp.png）→ 点「发送」时 control 带
        CLAUDE_IMG=1 调 run_claude.js → 它把 ![image](file://.../tmp.png) 追加到消息里。
        """
        body = request.get_json(silent=True) or {}
        img = body.get("img")
        # 只允许写在卡片工作目录内的简单文件名，防目录穿越
        filename = os.path.basename(str(body.get("filename") or "tmp.png").strip() or "tmp.png")
        if not isinstance(img, str) or not img.strip():
            return jsonify({"error": "img (base64 or data URL) is required"}), 400
        if img.strip().startswith("data:") and "," in img:
            img = img.split(",", 1)[1]
        try:
            raw = base64.b64decode(img, validate=False)
        except Exception as e:
            return jsonify({"error": "invalid base64: %s" % e}), 400
        if not raw:
            return jsonify({"error": "empty image"}), 400
        try:
            container = _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or {}
        agent_type = labels.get("hermit.agent_type", "")

        path = os.path.join(app.config["WORKSPACES_ROOT"], name, filename)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(raw)
            try:
                os.chown(path, AGENT_UID, AGENT_GID)
                os.chmod(path, 0o664)
            except Exception:
                pass
        except OSError as e:
            return jsonify({"error": str(e)}), 500
        return jsonify({"ok": True, "container_name": name, "filename": filename,
                        "bytes": len(raw),
                        "container_path": project_path_for_agent_type(agent_type) + "/" + filename})

    @app.delete("/api/agents/<path:name>/image")
    def api_delete_image(name):
        """删除卡片工作目录里待发送的图片（默认 tmp.png）。"""
        try:
            _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        filename = os.path.basename(str(request.args.get("filename") or "tmp.png"))
        path = os.path.join(app.config["WORKSPACES_ROOT"], name, filename)
        removed = False
        try:
            if os.path.exists(path):
                os.remove(path)
                removed = True
        except OSError as e:
            return jsonify({"error": str(e)}), 500
        return jsonify({"ok": True, "removed": removed, "filename": filename})

    @app.post("/api/agents/<path:name>/send-message")
    def api_send_message(name):
        body = request.get_json(silent=True) or {}
        message = (body.get("message") or "").strip()
        with_image = bool(body.get("with_image"))
        try:
            container = _require_managed(name)
            if _card_over_limit(name):
                return jsonify({"error": f"今日已超限额 {CARD_DAILY_LIMIT:g} 元，已熔断（明天 00:00 自动恢复）"}), 403
            labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or (getattr(container, "labels", {}) or {})
            agent_type = labels.get("hermit.agent_type", "")
            # 2026-10-28：空消息不再回退成 INITIAL_MESSAGE——
            # 规范/终极目标由 run_claude.js 拼到每条消息末尾，空消息就是空消息
            # （带图片时允许空文字）。
            # 带图发送：确认 tmp.png 真的在卡片工作目录里（run_claude.js 会读它）
            image_attached = False
            if with_image:
                image_attached = os.path.exists(os.path.join(app.config["WORKSPACES_ROOT"], name, "tmp.png"))
            if not message and not image_attached:
                return jsonify({"error": "message is required"}), 400
            ok, err = _dispatch_to_agent(container, name, agent_type, message,
                                         with_image=image_attached)
            if not ok:
                return jsonify({"error": err}), 500
            return jsonify({"ok": True, "container_name": name, "message": message,
                            "agent_type": agent_type, "image_attached": image_attached,
                            "sent_at": now_iso()})
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.post("/api/agents/<path:name>/restart")
    def api_restart_agent(name):
        try:
            container = _require_managed(name)
            container.restart()
            return jsonify({"ok": True, "container_name": name, "restarted_at": now_iso()})
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        except docker.errors.APIError as e:
            return jsonify({"error": f"Docker API error: {str(e)}"}), 500

    @app.post("/api/agents/<path:name>/cleanup-context")
    def api_cleanup_context(name):
        try:
            container = _require_managed(name)
            labels = ((container.attrs or {}).get("Config", {}) or {}).get("Labels", {}) or {}
            agent_type = labels.get("hermit.agent_type", "")
            if agent_type in ("claude", "ollama"):
                cmd = "rm -f ~/.claude/projects/*/*.jsonl ~/.claude/workspace/project/logs/*.log 2>/dev/null; echo done"
            else:
                cmd = "rm -f ~/.openclaw/projects/*/*.jsonl ~/.openclaw/workspace/project/logs/*.log 2>/dev/null; echo done"
            result = container.exec_run(["/bin/sh", "-lc", cmd], user=AGENT_RUNTIME_USER)
            output = result.output.decode("utf-8", errors="replace").strip()
            return jsonify({"ok": True, "container_name": name, "output": output})
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.post("/api/agents/<path:name>/session-end")
    def api_session_end(name):
        """SessionEnd 钩子回调：标记容器回答完毕（红色+闪烁）"""
        agent_states[name] = "done"
        return jsonify({"ok": True})

    @app.post("/api/agents/<path:name>/reset-state")
    def api_reset_state(name):
        """重置容器卡片状态为空闲（绿色）"""
        agent_states[name] = "idle"
        return jsonify({"ok": True})

    @app.post("/api/agents/<path:name>/notify-session-end")
    def api_notify_session_end(name):
        """SessionEnd 邮件通知：生成摘要+UUID，发送邮件，建立追踪"""
        try:
            container = _require_managed(name)
        except Exception:
            return jsonify({"ok": False, "error": "Container not found"}), 404
        try:
            agent_type = ((getattr(container, "labels", {}) or {}).get("hermit.agent_type") or "")
            log_path = log_path_for_agent_type(agent_type)
            result = container.exec_run(
                ["/bin/sh", "-lc", f"tail -c 4000 '{log_path}' 2>/dev/null"], user=AGENT_RUNTIME_USER)
            log_tail = (result.output or b"").decode("utf-8", errors="replace") if isinstance(result.output, bytes) else str(result.output)
        except Exception:
            log_tail = ""

        # 提取最后一段摘要（取最后200字符作为简述）
        summary = log_tail.strip()
        if len(summary) > 200:
            summary = summary[-200:]
        # 取最后一行非空内容作为简述，不超过100字
        lines = [l.strip() for l in summary.splitlines() if l.strip()]
        brief = lines[-1] if lines else "任务完成"
        if len(brief) > 100:
            brief = brief[:97] + "..."

        track_uuid = str(uuid.uuid4())[:8]
        subject = f"[Harness] {name} #{track_uuid}"
        body = f"容器: {name}\nUUID: {track_uuid}\n摘要: {brief}\n\n---\n此邮件由 Harness SessionEnd 钩子自动发送。"

        ok, msg = _send_email_via_service(subject, body)

        # 存储追踪信息
        if ok:
            tracks = _load_email_tracks()
            now = datetime.now(timezone.utc).isoformat()
            ttl = (datetime.now(timezone.utc) + timedelta(hours=36)).isoformat()
            tracks[track_uuid] = {
                "container_name": name,
                "sent_at": now,
                "ttl": ttl,
                "subject_prefix": f"[Harness] {name} #{track_uuid}",
                "reply_chain": [],
                "last_checked": now,
            }
            _save_email_tracks(tracks)

        return jsonify({"ok": ok, "uuid": track_uuid, "message": msg})

    # ------------------------------------------------------------------
    # 模型出口（harness-llm-gateway）：所有 API key 只在网关里，卡片不再持有。
    # 面板点 HARNESS 标题可切出口 profile，网关立刻生效（卡片无需重启）。
    # ------------------------------------------------------------------
    GATEWAY_NAME = "harness-llm-gateway"
    GATEWAY_URL = "http://%s:8080" % GATEWAY_NAME
    GATEWAY_TOKEN = os.environ.get("GATEWAY_TOKEN", "agent")

    def _gateway_request(path, method="GET", body=None):
        """从 control 容器调网关（走 docker 内网，网关不对公网开放）。"""
        url = GATEWAY_URL + path
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("x-api-key", GATEWAY_TOKEN)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read().decode("utf-8", errors="replace")
                return r.status, (json.loads(raw) if raw.strip() else {})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                return e.code, json.loads(raw)
            except Exception:
                return e.code, {"error": raw[:200]}
        except Exception as e:
            return 502, {"error": "网关不可达: %s" % e}

    def _gateway_current():
        """网关当前出口（profile + 实际模型 + 上游），供「查看模型」显示。"""
        code, data = _gateway_request("/health")
        if code != 200:
            return {"ok": False, "error": data.get("error") or "网关不可达"}
        return {
            "ok": True,
            "name": GATEWAY_NAME,
            "profile": data.get("profile"),
            "model": data.get("model"),
            "base_url": data.get("base_url"),
        }
    @app.get("/api/llm-gateway/profiles")
    def api_gateway_profiles():
        code, data = _gateway_request("/admin/profiles")
        if code != 200:
            return jsonify({"error": data.get("error") or "网关不可达", "gateway": GATEWAY_NAME}), code
        return jsonify(data)

    @app.post("/api/llm-gateway/profile")
    def api_gateway_switch_profile():
        body = request.get_json(silent=True) or {}
        profile = (body.get("profile") or "").strip()
        if not profile:
            return jsonify({"error": "profile 不能为空"}), 400
        code, data = _gateway_request("/admin/profile", "POST", {"profile": profile})
        if code != 200:
            return jsonify({"error": data.get("error") or "切换失败"}), code
        return jsonify(data)

    @app.post("/api/agents/<path:name>/switch-model")
    def api_switch_model(name):
        """卡片已不再持有 API key，模型统一由 harness-llm-gateway 出口。

        2026-10-25 起这个接口不再改卡片配置（改也没用：卡片只有网关地址+假 token），
        统一改成切网关出口，立刻对所有卡片生效。
        """
        data = request.get_json(silent=True) or {}
        profile = (data.get("profile") or "").strip()
        if not profile:
            return jsonify({"error": "Missing profile name"}), 400
        code, gw = _gateway_request("/admin/profile", "POST", {"profile": profile})
        if code != 200:
            return jsonify({"error": gw.get("error") or "切换失败"}), code
        return jsonify({"ok": True, "profile": gw.get("profile"), "model": gw.get("model"),
                        "gateway": GATEWAY_NAME, "restarted": False,
                        "note": "卡片不再持有 key，模型由 harness-llm-gateway 统一出口，已立刻生效"})

    # ------------------------------------------------------------------
    # 模型读取（纯只读，不修改任何容器）
    #
    # 只信容器内真实文件，不做"域名猜模型名"：
    #   settings.json → env.ANTHROPIC_BASE_URL     （容器实际连的端点）
    #   config.json   → claude.providers[*].name   （provider 显示名）
    #                   ...settingsConfig.env.ANTHROPIC_MODEL（精确模型 id）
    # 再拿这三项去和宿主机 config/claude/ 下的 profile 变体做精确匹配，
    # 得到 profile 名（无后缀默认配置记为空串，label 为"默认配置"）。
    # ------------------------------------------------------------------
    def _read_text_file(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read()
        except OSError:
            return ""

    def _parse_json_object(text):
        try:
            data = json.loads(text) if (text or "").strip() else {}
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    def _read_container_text(container, path):
        """读取容器内文件文本，失败返回空串。"""
        try:
            result = container.exec_run(
                ["/bin/sh", "-lc", f"cat {path} 2>/dev/null"], user=AGENT_RUNTIME_USER)
            output = result.output
            if isinstance(output, bytes):
                return output.decode("utf-8", errors="replace").strip()
            return str(output or "").strip()
        except Exception:
            return ""

    def _first_provider(config_data):
        """返回 config.json 里第一个 provider 的 (name, env)。"""
        providers = (((config_data or {}).get("claude") or {}).get("providers") or {})
        for provider in providers.values():
            if not isinstance(provider, dict):
                continue
            env = ((provider.get("settingsConfig") or {}).get("env") or {})
            return str(provider.get("name") or ""), (env if isinstance(env, dict) else {})
        return "", {}

    def _model_id_from_env(provider_env, provider_name):
        return (str((provider_env or {}).get("ANTHROPIC_MODEL") or "")
                or str((provider_env or {}).get("ANTHROPIC_DEFAULT_SONNET_MODEL") or "")
                or str(provider_name or ""))

    def _normalize_url(url):
        return str(url or "").strip().rstrip("/")

    def _host_model_profiles():
        """扫描 config/claude/ 的 settings.json[.p] + config.json[.p]。

        返回列表：第 0 项是无后缀默认配置，其余按 profile 名排序。
        """
        config_dir = os.path.join(app.config.get("CONFIG_ROOT", "/config"), "claude")
        suffixes = set()
        try:
            for entry in os.listdir(config_dir):
                m = re.match(r"^(?:config|settings)\.json\.(.+)$", entry)
                if m:
                    suffixes.add(m.group(1))
        except OSError:
            pass

        profiles = []
        for profile in [""] + sorted(suffixes):
            suffix = ("." + profile) if profile else ""
            settings_data = _parse_json_object(
                _read_text_file(os.path.join(config_dir, "settings.json" + suffix)))
            config_data = _parse_json_object(
                _read_text_file(os.path.join(config_dir, "config.json" + suffix)))
            settings_env = settings_data.get("env") or {}
            if not isinstance(settings_env, dict):
                settings_env = {}
            provider_name, provider_env = _first_provider(config_data)
            profiles.append({
                "profile": profile,
                "label": profile or "默认配置",
                "is_default": not profile,
                "base_url": str(settings_env.get("ANTHROPIC_BASE_URL")
                                or provider_env.get("ANTHROPIC_BASE_URL") or ""),
                "provider_name": provider_name,
                "model_id": _model_id_from_env(provider_env, provider_name),
            })
        return profiles

    def _match_profile(profiles, base_url, provider_name, model_id):
        """按 base_url 精确匹配 profile，再用 provider 名 / 模型 id 消歧。"""
        target = _normalize_url(base_url)
        if not target:
            return None
        candidates = [p for p in profiles if _normalize_url(p["base_url"]) == target]
        if not candidates:
            return None
        for key, value in (("provider_name", provider_name), ("model_id", model_id)):
            if not value:
                continue
            narrowed = [p for p in candidates if p[key] == value]
            if narrowed:
                candidates = narrowed
                if len(candidates) == 1:
                    break
        named = [p for p in candidates if not p["is_default"]]
        return (named or candidates)[0]

    # ------------------------------------------------------------------
    # 思考程度（全局）：高 / 中 / 低
    #   PUT 只写宿主机 config/claude/settings.json*，不重启任何容器。
    #   容器下次启动会从 /agent-config 复制，所以「重启卡片」后才生效。
    # ------------------------------------------------------------------
    @app.get("/api/thinking-level")
    def api_thinking_level():
        config_root = app.config["CONFIG_ROOT"]
        level = read_thinking_level(config_root)
        try:
            changed_at = os.path.getmtime(os.path.join(config_root, "claude", "settings.json"))
        except OSError:
            changed_at = 0
        pending = []
        for c in display_containers():
            if agent_type_of(c) not in ("claude", "ollama"):
                continue
            started = ((getattr(c, "attrs", {}) or {}).get("State") or {}).get("StartedAt") or ""
            try:
                started_ts = datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
            except Exception:
                started_ts = 0
            if started_ts and changed_at and started_ts < changed_at:
                pending.append(c.name)
        return jsonify({
            "level": level,
            "levels": list(THINKING_LEVELS),
            "labels": THINKING_LEVEL_LABELS,
            "pending": pending,
            "note": "已保存到配置；重启卡片后生效",
        })

    @app.put("/api/thinking-level")
    def api_set_thinking_level():
        data = request.get_json(silent=True) or {}
        level = str(data.get("level") or "").strip().lower()
        if level not in THINKING_LEVELS:
            return jsonify({"error": "level must be one of high/medium/low"}), 400
        try:
            files = write_thinking_level(app.config["CONFIG_ROOT"], level)
        except Exception as e:
            return jsonify({"error": str(e)}), 500
        return jsonify({"ok": True, "level": level, "files": files,
                        "note": "已保存，重启卡片后生效"})

    @app.get("/api/agents/<path:name>/current-model")
    def api_current_model(name):
        """读取容器内真实模型配置（只读）。

        返回容器自己文件里的精确模型信息：model_id / provider_name / base_url，
        以及匹配到的宿主机 profile（`profile`），并列出不一致告警。
        """
        try:
            container = _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except Exception:
            return jsonify({"error": "Container not found"}), 404

        settings_data = _parse_json_object(
            _read_container_text(container, "/home/agent/.claude/settings.json"))
        config_data = _parse_json_object(
            _read_container_text(container, "/home/agent/.claude/config.json"))

        settings_env = settings_data.get("env") or {}
        if not isinstance(settings_env, dict):
            settings_env = {}
        base_url = str(settings_env.get("ANTHROPIC_BASE_URL") or "")
        primary_model = str(settings_data.get("primaryModel") or "")

        provider_name, provider_env = _first_provider(config_data)
        config_base_url = str(provider_env.get("ANTHROPIC_BASE_URL") or "")
        model_id = _model_id_from_env(provider_env, provider_name)

        profiles = _host_model_profiles()
        default_profile = profiles[0] if profiles else None
        matched = _match_profile(profiles, base_url, provider_name, model_id)

        # 建容器时把 settings.json 的 env 注入进了容器进程环境（control/app.py 创建容器处），
        # 之后改文件/重启都不会更新它。实测（在容器里把进程 env 指向死端点，Claude 调用即失败）
        # 表明：**进程 env 优先于 settings.json**，所以 env 才是"实际生效"的端点。
        env_base_url = ""
        try:
            for entry in (((container.attrs or {}).get("Config") or {}).get("Env") or []):
                if entry.startswith("ANTHROPIC_BASE_URL="):
                    env_base_url = entry.split("=", 1)[1]
                    break
        except Exception:
            env_base_url = ""

        env_match = _match_profile(profiles, env_base_url, "", "") if env_base_url else None
        in_sync = (not env_base_url) or (_normalize_url(env_base_url) == _normalize_url(base_url))

        effective = {
            "base_url": env_base_url or base_url,
            "model_id": ((env_match or {}).get("model_id") or "") if env_base_url else model_id,
            "provider_name": ((env_match or {}).get("provider_name") or "") if env_base_url else provider_name,
            "profile": (env_match or {}).get("profile", "") if env_base_url else (matched or {}).get("profile", ""),
            "profile_label": (env_match or {}).get("label", "") if env_base_url else (matched or {}).get("label", ""),
            "source": "容器进程环境（创建容器时注入）" if env_base_url else "容器内 settings.json",
        }
        configured = {
            "base_url": base_url,
            "model_id": model_id,
            "provider_name": provider_name,
            "profile": (matched or {}).get("profile", ""),
            "profile_label": (matched or {}).get("label", ""),
            "source": "容器内 settings.json + config.json",
        }

        warnings = []
        if not base_url:
            warnings.append("读不到容器内 settings.json 的 ANTHROPIC_BASE_URL")
        if not model_id:
            warnings.append("读不到容器内 config.json 的模型信息")
        if base_url and config_base_url and _normalize_url(base_url) != _normalize_url(config_base_url):
            warnings.append("settings.json 与 config.json 的 base_url 不一致（config.json: %s）" % config_base_url)
        if env_base_url and not in_sync:
            warn = ("进程环境与容器文件不一致：实际生效 %s（%s），文件里写的是 %s（%s）——文件改动需重建容器才生效"
                    % (env_base_url, effective["model_id"] or "端点不在现有 profile 中",
                       base_url or "空", model_id or "?"))
            warnings.append(warn)
        if env_base_url and not env_match and in_sync:
            warnings.append("生效端点 %s 不在现有 profile 中，模型名由端点侧决定" % env_base_url)
        if default_profile and default_profile.get("base_url"):
            if _normalize_url(base_url) != _normalize_url(default_profile["base_url"]):
                warnings.append("容器文件落后于当前默认配置（默认: %s @ %s），重建后才会跟随" % (
                    default_profile.get("model_id") or "?", default_profile["base_url"]))

        # 头部字段：能确定"实际生效"时就用它，否则回落到文件里的值
        headline = effective if (env_base_url and not in_sync) else configured
        return jsonify({
            "model": headline["model_id"],          # 兼容旧字段名：精确模型 id（生效值优先）
            "model_id": headline["model_id"],
            "provider_name": headline["provider_name"],
            "base_url": headline["base_url"],
            "profile": headline["profile"],
            "profile_label": headline["profile_label"],
            "effective": effective,
            "configured": configured,
            "in_sync": in_sync,
            "env_base_url": env_base_url,
            "config_base_url": config_base_url,
            "primary_model": primary_model,
        # 网关当前实际出口（卡片只持有网关地址+假 token，真正用哪个模型由网关决定）
        "gateway": _gateway_current(),
            "is_default_config": bool(matched and matched["is_default"]),
            "default_model_id": (default_profile or {}).get("model_id", ""),
            "default_base_url": (default_profile or {}).get("base_url", ""),
            "warnings": warnings,
            "model_source": "%s → config.json:claude.providers[0].settingsConfig.env.ANTHROPIC_MODEL"
                            % headline["source"],
            "source": "container:/home/agent/.claude/{settings.json,config.json} + docker inspect env",
        })

    def _check_email_replies():
        """检查所有追踪邮件是否被回复，更新 TTL"""
        tracks = _load_email_tracks()
        if not tracks:
            return
        now = datetime.now(timezone.utc)
        today_str = now.strftime("%Y-%m-%d")
        changed = False

        # 拉取最近 2 天的邮件
        emails = _fetch_recent_emails(days=2)

        for tid, track in list(tracks.items()):
            ttl_dt = datetime.fromisoformat(track["ttl"])
            sent_dt = datetime.fromisoformat(track["sent_at"])
            sent_day = sent_dt.strftime("%Y-%m-%d")

            # TTL 过期 → 停止监控
            if now > ttl_dt:
                del tracks[tid]
                changed = True
                continue

            # 当天未回复 → 停止监控（仅限发送当天）
            if sent_day == today_str and now.hour >= 23:
                # 当天还没结束不急着判死，等 TTL 自然过期
                pass

            # 搜索回复：匹配 subject 中包含 UUID 前缀的邮件
            prefix = track.get("subject_prefix", "")
            for em in emails:
                subj = em.get("subject", "")
                body = em.get("body", "")
                sender = em.get("sender", "")
                # 回复的特征：subject 包含 UUID（或原 subject），发件人是主人
                if sender != EMAIL_OWNER:
                    continue
                # 检查是否包含 AI 标识，如果有则跳过（不带 ai 标识的主人回复才计入）
                ai_markers = ["[AI]", "[ai]", "ai-generated", "ai回复", "AI回复"]
                has_ai = any(m.lower() in subj.lower() or m.lower() in body.lower()[:200] for m in ai_markers)
                if has_ai:
                    continue
                # 匹配：邮件主题包含 uuid 或原始 subject_prefix
                matched = False
                if tid in subj or tid in body[:500]:
                    matched = True
                elif prefix and prefix in subj:
                    matched = True

                if matched:
                    reply_id = em.get("id", "")
                    chain = track.get("reply_chain", [])
                    if reply_id and reply_id not in chain:
                        chain.append(reply_id)
                        track["reply_chain"] = chain
                        # 刷新 TTL
                        track["ttl"] = (now + timedelta(hours=36)).isoformat()
                        changed = True

            track["last_checked"] = now.isoformat()
            tracks[tid] = track

        if changed:
            _save_email_tracks(tracks)

    def _email_monitor_loop():
        """后台线程：定期检查邮件回复"""
        while True:
            time.sleep(EMAIL_CHECK_INTERVAL)
            try:
                _check_email_replies()
            except Exception:
                pass

    @app.get("/api/email/tracks")
    def api_email_tracks():
        """查看当前所有邮件追踪记录"""
        return jsonify(_load_email_tracks())

    @app.post("/api/email/check-now")
    def api_email_check_now():
        """手动触发邮件回复检查"""
        _check_email_replies()
        return jsonify({"ok": True})

    @app.get("/api/config/profiles")
    def api_config_profiles():
        """扫描 config/claude/ 下 config.json.[xxx] / settings.json.[xxx] 变体文件"""
        # 优先用容器内路径 /config，否则用 HOST_CONFIG_ROOT
        config_root = app.config.get("CONFIG_ROOT", "/config")
        config_dir = os.path.join(config_root, "claude")
        # 正则匹配 config.json.<xxx> 和 settings.json.<xxx>，提取 <xxx> 后缀
        pattern = re.compile(r"^(?:config|settings)\.json\.(.+)$")
        profiles = set()
        try:
            for f in os.listdir(config_dir):
                m = pattern.match(f)
                if m:
                    profiles.add(m.group(1))
        except OSError:
            pass
        # 检测当前激活的是哪个变体（对比 config.json 和 config.json.xxx 内容是否一致）
        active = "unknown"
        config_path = os.path.join(config_dir, "config.json")
        if os.path.isfile(config_path):
            try:
                with open(config_path, "r", encoding="utf-8") as f:
                    current_content = f.read()
                for p in profiles:
                    variant_path = os.path.join(config_dir, f"config.json.{p}")
                    if os.path.isfile(variant_path):
                        with open(variant_path, "r", encoding="utf-8") as f:
                            if f.read() == current_content:
                                active = p
                                break
            except OSError:
                pass
        return jsonify({"profiles": sorted(profiles), "active": active})

    @app.post("/api/config/switch-profile")
    def api_config_switch_profile():
        """将 config.json.<profile> 和 settings.json.<profile> 复制替换到原文件"""
        data = request.get_json(silent=True) or {}
        profile = (data.get("profile") or "").strip()
        if not profile:
            return jsonify({"error": "Missing profile name"}), 400
        config_root = app.config.get("CONFIG_ROOT", "/config")
        config_dir = os.path.join(config_root, "claude")
        files = [
            ("config.json", f"config.json.{profile}"),
            ("settings.json", f"settings.json.{profile}"),
        ]
        for target, source in files:
            src = os.path.join(config_dir, source)
            dst = os.path.join(config_dir, target)
            if not os.path.isfile(src):
                return jsonify({"error": f"Source not found: {source}"}), 404
            try:
                with open(src, "r", encoding="utf-8") as f:
                    content = f.read()
                with open(dst, "w", encoding="utf-8") as f:
                    f.write(content)
            except OSError as e:
                return jsonify({"error": f"Failed to write {target}: {e}"}), 500
        return jsonify({"ok": True, "profile": profile})

    @app.get("/api/agents/<path:name>/git-commits")
    def api_git_commits(name):
        try:
            container = _require_managed(name)
            labels = ((container.attrs or {}).get("Config", {}) or {}).get("Labels", {}) or {}
            agent_type = labels.get("hermit.agent_type", "")
            project_path = project_path_for_agent_type(agent_type)
            cmd = f'cd {project_path} && git -c safe.directory=* rev-parse --short HEAD && git -c safe.directory=* log --format="%h %ad %s" --date=short -20'
            result = container.exec_run(["/bin/sh", "-lc", cmd], user=AGENT_RUNTIME_USER)
            output = result.output.decode("utf-8", errors="replace").strip()
            
            debug_log = "/logs/hermit/debug.log"
            with open(debug_log, "a", encoding="utf-8") as f:
                f.write(f"\n=== GIT COMMITS DEBUG ===\n")
                f.write(f"container: {name}\n")
                f.write(f"cmd: {cmd}\n")
                f.write(f"exit_code: {result.exit_code}\n")
                f.write(f"output:\n{output}\n")

            if result.exit_code != 0:
                return jsonify({"error": "项目不是 git 仓库"})
            
            lines = output.split("\n")
            current_commit = lines[0].strip()
            log_lines = lines[1:]

            # 远程仓库合规检查：卡片绑定 GitHub 远程时，仓库名必须以 harness 开头
            remote_cmd = (f'cd {project_path} && git -c safe.directory=* remote get-url origin 2>/dev/null || true')
            remote_res = container.exec_run(["/bin/sh", "-lc", remote_cmd], user=AGENT_RUNTIME_USER)
            remote_url = (remote_res.output or b"").decode("utf-8", errors="replace").strip()
            remote_repo = remote_url.rstrip("/").split("/")[-1] if remote_url else ""
            if remote_repo.endswith(".git"):
                remote_repo = remote_repo[:-4]
            remote_compliant = (remote_repo.startswith("harness") if remote_repo else None)
            
            commits = [{
                "hash": "__FORK__",
                "message": "****FORK****",
                "is_current": "",
            }]
            for line in log_lines:
                if line.strip() and len(line) >= 10:
                    parts = line.split(" ", 2)
                    if len(parts) >= 2:
                        commit_hash = parts[0]
                        date_str = parts[1]
                        message = parts[2] if len(parts) > 2 else ""
                        is_current = "✓" if commit_hash == current_commit else ""
                        commits.append({
                            "hash": commit_hash, 
                            "message": f"[{date_str}] {message}", 
                            "is_current": is_current
                        })
            return jsonify({"commits": commits, "remote_url": remote_url,
                            "remote_repo": remote_repo, "remote_compliant": remote_compliant})
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.post("/api/agents/<path:name>/git-reset")
    def api_git_reset(name):
        try:
            container = _require_managed(name)
            data = request.get_json() or {}
            commit_hash = data.get("commit_hash", "")
            hard_reset = bool(data.get("hard"))
            if not commit_hash:
                return jsonify({"error": "commit_hash is required"}), 400
            labels = ((container.attrs or {}).get("Config", {}) or {}).get("Labels", {}) or {}
            agent_type = labels.get("hermit.agent_type", "")
            project_path = project_path_for_agent_type(agent_type)

            if commit_hash == "__FORK__":
                try:
                    fork_name = data.get("fork_name") or None
                    payload = fork_agent(name, fork_name=fork_name)
                except ValueError as e:
                    return jsonify({"error": str(e)}), 400
                return jsonify({
                    "ok": True,
                    "mode": "fork",
                    "container_name": name,
                    "new_container": payload["container_name"],
                    "host_port": payload["host_port"],
                })

            if not COMMIT_HASH_PATTERN.fullmatch(commit_hash):
                return jsonify({"error": "invalid commit hash"}), 400

            git_action = "reset --hard" if hard_reset else "checkout"
            cmd = f"cd {project_path} && git -c safe.directory=* {git_action} {commit_hash} 2>&1 && sleep 5"
            result = container.exec_run(["/bin/sh", "-lc", cmd], user=AGENT_RUNTIME_USER)
            output = result.output.decode("utf-8", errors="replace").strip()
            if result.exit_code != 0:
                return jsonify({"error": output or f"git {git_action} failed"}), 400
            payload = recreate_agent(name)
            add_frpc_rule(payload["host_port"])
            scp_rules_to_container(payload["container_name"], project_path)
            return jsonify({
                "ok": True,
                "mode": "hard_reset" if hard_reset else "checkout",
                "container_name": name,
                "commit_hash": commit_hash,
                "git_output": output,
                "new_container": payload["container_name"],
            })
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    @app.post("/api/agents/<path:name>/recreate")
    def api_recreate_agent(name):
        try:
            container = docker_client_or_default().containers.get(name)
            if not is_managed(container):
                return jsonify({"error": "Only managed agents can be recreated"}), 400
            labels = ((container.attrs or {}).get("Config", {}) or {}).get("Labels", {}) or {}
            agent_type = labels.get("hermit.agent_type", "")
            body = request.get_json(silent=True) or {}
            payload = recreate_agent(name, body=body.get("params") if isinstance(body.get("params"), dict) else body)
            add_frpc_rule(payload["host_port"])
            import time
            time.sleep(8)
            if agent_type in ("claude", "ollama"):
                scp_rules_to_container(payload["container_name"], "/home/agent/.claude/workspace/project")
                project_path = "/home/agent/.claude/workspace/project"
            else:
                scp_rules_to_container(payload["container_name"], "/home/agent/.openclaw/workspace/project")
                project_path = "/home/agent/.openclaw/workspace/project"
            # 2026-10-28：重建也不再发初始消息（规范/终极目标改为每轮消息后缀，见 run_claude.js）
            return jsonify(payload)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        except docker.errors.APIError as e:
            return jsonify({"error": f"Docker API error: {str(e)}"}), 500
        except RuntimeError as e:
            return jsonify({"error": str(e)}), 409

    @app.post("/api/agents/restart")
    def api_restart_all_agents():
        restarted = []
        errors = {}
        for c in managed_containers():
            try:
                c.restart()
                restarted.append(c.name)
            except Exception as e:
                errors[c.name] = str(e)
        return jsonify({"ok": True, "restarted": restarted, "errors": errors, "restarted_at": now_iso()})

    @app.post("/api/agents/recreate")
    def api_recreate_all_agents():
        recreated = []
        errors = {}
        for c in managed_containers():
            try:
                labels = ((c.attrs or {}).get("Config", {}) or {}).get("Labels", {}) or {}
                agent_type = labels.get("hermit.agent_type", "")
                payload = recreate_agent(c.name)
                add_frpc_rule(payload["host_port"])
                if agent_type in ("claude", "ollama"):
                    scp_rules_to_container(payload["container_name"], "/home/agent/.claude/workspace/project")
                else:
                    scp_rules_to_container(payload["container_name"], "/home/agent/.openclaw/workspace/project")
                recreated.append(payload)
            except Exception as e:
                errors[c.name] = str(e)
        return jsonify({"ok": True, "recreated": recreated, "errors": errors, "recreated_at": now_iso()})

    def _tool_record_for_container(container_name):
        """面板「已注册」判定：先按派生名查，再按记录里的 container_name 兜底匹配。

        注册记录现在由容器自己提交（见 api_register_agent），容器可能用了别的 name，
        所以不能只看派生名。
        """
        record = tools_hub.get_tool_file(tools_hub.derive_tool_name(container_name))
        if record:
            return record
        for tool in tools_hub.list_tools_file():
            if tool.get("container_name") == container_name:
                return tool
        return None

    @app.post("/api/agents/<path:name>/register")
    def api_register_agent(name):
        """注册 = 给容器下达指令，让它按 Hub 规范把自己的接口文档提交到 19081 Hub。

        注意：这里**不再**由 control 拼一份固定记录写注册表。注册内容（功能性 API 清单 +
        /ask/claude 接口 + doc_md）必须由容器自己按真实情况生成并 POST 到 Hub，
        这样其他容器卡片才能照着文档真正调用它。control 只负责下指令与显示「已注册」状态。

        传 ?dry_run=1 只返回将要下达的指令、不真正下发（便于测试与排查）。
        """
        try:
            container = _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or (getattr(container, "labels", {}) or {})
        agent_type = labels.get("hermit.agent_type", "")
        port = container_host_port(container)
        tool_name = tools_hub.derive_tool_name(name)
        message = build_register_message(name, port, tool_name, agent_type)

        if (request.args.get("dry_run") or "").lower() in ("1", "true", "yes"):
            return jsonify({
                "ok": True, "dry_run": True, "container_name": name, "tool_name": tool_name,
                "host_port": port, "hub_api": HUB_API_URL, "message": message,
            })

        ok, err = _dispatch_to_agent(container, name, agent_type, message)
        if not ok:
            return jsonify({"error": err or "dispatch failed"}), 500
        return jsonify({
            "ok": True, "dispatched": True, "container_name": name, "tool_name": tool_name,
            "host_port": port, "hub_api": HUB_API_URL, "sent_at": now_iso(),
        })

    @app.delete("/api/agents/<path:name>/register")
    def api_unregister_agent(name):
        """取消注册：把该容器在 19081 Hub 上的记录移除（按记录里的真实 name 删）。"""
        record = _tool_record_for_container(name)
        removed = None
        if record and record.get("name"):
            removed = tools_hub.unregister_tool_file(record["name"])
        return jsonify({"ok": True, "removed": bool(removed), "tool_name": (record or {}).get("name", "")})

    @app.post("/api/agents/<path:name>/git-init")
    def api_git_init(name):
        """git init = 给容器下达指令，让它在项目目录建 git 仓库并做首次提交。

        面板版本下拉框显示「非Git项目」就是这张卡片从没建过仓库（多数卡片都没遵循规范），
        点一下就把这条初始化指令交给容器里的 agent 执行；control 不代跑 git 命令。

        传 ?dry_run=1 只返回将要下达的指令、不真正下发。
        """
        try:
            container = _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or (getattr(container, "labels", {}) or {})
        agent_type = labels.get("hermit.agent_type", "")
        message = build_git_init_message(name)

        if (request.args.get("dry_run") or "").lower() in ("1", "true", "yes"):
            return jsonify({"ok": True, "dry_run": True, "container_name": name, "message": message})

        ok, err = _dispatch_to_agent(container, name, agent_type, message)
        if not ok:
            return jsonify({"error": err or "dispatch failed"}), 500
        return jsonify({"ok": True, "dispatched": True, "container_name": name, "sent_at": now_iso()})

    @app.get("/api/agents/<path:name>/claudeagent")
    def api_get_claudeagent(name):
        """读取本卡片自己的注入文件 claudeagent.md（核心目标）。"""
        try:
            container = _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        labels = ((getattr(container, "attrs", {}) or {}).get("Config", {}) or {}).get("Labels", {}) or (getattr(container, "labels", {}) or {})
        path = ensure_agent_profile(name, container_host_port(container), labels.get("hermit.agent_type", ""))
        content = ""
        try:
            with open(path, "r", encoding="utf-8") as f:
                content = f.read()
        except OSError as e:
            return jsonify({"error": str(e)}), 500
        return jsonify({"ok": True, "container_name": name,
                        "path": "project/claudeagent.md", "content": content})

    @app.put("/api/agents/<path:name>/claudeagent")
    def api_put_claudeagent(name):
        """写入本卡片自己的注入文件（面板或卡片 agent 更新核心目标）。"""
        body = request.get_json(silent=True) or {}
        content = body.get("content")
        # 允许保存空内容（默认就是空文件）；只要求类型正确
        if not isinstance(content, str):
            return jsonify({"error": "content (string) is required"}), 400
        try:
            _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        path = _agent_profile_path(name)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            try:
                os.chown(path, AGENT_UID, AGENT_GID)
                os.chmod(path, 0o664)
            except Exception:
                pass
        except OSError as e:
            return jsonify({"error": str(e)}), 500
        return jsonify({"ok": True, "container_name": name, "path": "project/claudeagent.md",
                        "bytes": len(content.encode("utf-8"))})

    def _port_config_path(container_name):
        """容器工作目录下的 config/port.txt 路径。"""
        host_ws = app.config["HOST_WORKSPACES_ROOT"]
        return os.path.join(host_ws, container_name, "config", "port.txt")

    def _read_port_config(container_name):
        """读取容器端口配置列表，返回 [ "8083:19083", "8084:19084" ]。"""
        path = _port_config_path(container_name)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "r", encoding="utf-8") as f:
                lines = [l.rstrip() for l in f if l.strip()]
            return lines
        except Exception:
            return []

    def _write_port_config(container_name, ports):
        """写入端口配置到容器 config/port.txt。"""
        path = _port_config_path(container_name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for p in ports:
                f.write(p.strip() + "\n")
        # 同步到容器内
        try:
            container = docker_client_or_default().containers.get(container_name)
            content = "\n".join(ports) + "\n"
            import base64
            b64 = base64.b64encode(content.encode("utf-8")).decode("ascii")
            container.exec_run(
                ["sh", "-c", f"mkdir -p /home/agent/.claude/workspace/project/config && echo '{content}' > /home/agent/.claude/workspace/project/config/port.txt"],
                user=AGENT_RUNTIME_USER
            )
        except Exception:
            pass

    @app.get("/api/frpc/rules")
    def api_frpc_rules():
        """查看 appfrpc.ini（app 管理的段标题）与 frpc.ini 实际段的差异。"""
        try:
            sections = _frpc_sections(_frpc_read())
        except Exception as e:
            return jsonify({"ok": False, "error": str(e)}), 500
        managed = appfrpc_bootstrap_if_needed() or set()
        return jsonify({
            "ok": True,
            "manifest_path": _appfrpc_path(),
            "app_managed": sorted(managed),
            "frpc_sections": sections,
            "external": [s for s in sections if s not in managed],
            "missing_in_frpc": [s for s in sorted(managed) if s not in sections],
        })
    # ---------------- 端口变更任务（异步，避免 nginx 超时 502） ----------------
    _PORT_JOBS = {}
    _PORT_JOBS_LOCK = threading.Lock()

    def _job_set(name, **kw):
        with _PORT_JOBS_LOCK:
            job = _PORT_JOBS.setdefault(name, {"steps": []})
            steps = kw.pop("step", None)
            if steps:
                job.setdefault("steps", []).append(steps)
            job.update(kw)
            job["updated"] = time.time()
            return dict(job)

    def _job_get(name):
        with _PORT_JOBS_LOCK:
            job = _PORT_JOBS.get(name)
            return dict(job) if job else None

    def _apply_ports_job(name, old_raw_ports, old_hosts, new_hosts):
        """后台执行：frp 规则同步 → 容器重建；失败回滚 port.txt。"""
        try:
            frp = frpc_sync(add_ports=[h for h in new_hosts if h not in old_hosts],
                            remove_ports=[h for h in old_hosts if h not in new_hosts],
                            reason=f"ports:{name}")
            _job_set(name, frp=frp,
                     step=f"frpc: +{frp.get('added')} -{frp.get('removed')} ok={frp.get('ok')}")
            if not frp.get("ok"):
                try:
                    _write_port_config(name, old_raw_ports)
                except Exception:
                    pass
                _job_set(name, status="error", finished=time.time(),
                         error=f"frp 规则应用失败，已回滚端口配置（{frp.get('failed')}）")
                return
            _job_set(name, step="重建容器…")
            recreate_agent(name)
            _job_set(name, status="done", finished=time.time(), step="容器已重建")
            print(f"[ports] job done for {name}: {new_hosts}", flush=True, file=sys.stderr)
        except Exception as e:
            _job_set(name, status="error", finished=time.time(), error=str(e))
            print(f"[ports] job failed for {name}: {e}", flush=True, file=sys.stderr)
    @app.get("/api/agents/<path:name>/ports")
    def api_get_ports(name):
        """读取端口映射：主端口（8082:宿主）+ 附加端口（config/port.txt）+ 容器实际绑定。"""
        try:
            container = _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            # 重建窗口内容器短暂不存在：有任务就返回任务状态，别让前端轮询报 404
            job = _job_get(name)
            if job:
                return jsonify({"ok": True, "container": name, "service_port": SERVICE_PORT,
                                "primary": None, "extra": _read_port_config(name),
                                "bindings": [], "job": job, "recreating": True})
            return jsonify({"error": "Container not found"}), 404
        bindings = []
        try:
            raw = ((container.attrs or {}).get("HostConfig", {}) or {}).get("PortBindings", {}) or {}
            for cport, lst in raw.items():
                for b in (lst or []):
                    if isinstance(b, dict) and b.get("HostPort"):
                        bindings.append(f"{str(cport).split('/')[0]}:{b['HostPort']}")
        except Exception:
            pass
        primary_host = container_host_port(container)
        primary = None
        if primary_host:
            primary = {"container": SERVICE_PORT, "host": primary_host,
                       "mapping": f"{SERVICE_PORT}:{primary_host}"}
        return jsonify({"ok": True, "container": container.name, "service_port": SERVICE_PORT, "job": _job_get(container.name),
                        "primary": primary, "extra": _read_port_config(container.name),
                        "bindings": sorted(bindings)})
    @app.post("/api/agents/<path:name>/ports")
    def api_update_ports(name):
        """更新容器端口映射：写入 config/port.txt 并重建容器。"""
        try:
            container = _require_managed(name)
        except PermissionError as e:
            return jsonify({"error": str(e)}), 403
        except docker.errors.NotFound:
            return jsonify({"error": "Container not found"}), 404
        body = request.get_json(silent=True) or {}
        ports = body.get("ports") or []
        # 验证格式：container_port:host_port
        import re
        _PORT_RE = re.compile(r"^\d+:\d+$")
        for p in ports:
            if not _PORT_RE.match(str(p)):
                return jsonify({"error": f"Invalid format: {p} (expected container_port:host_port)"}), 400
        # 宿主端口不能被别的卡片占用，也不能和本卡主端口重复
        _used = {}
        for _c in display_containers():
            if _c.name == name:
                continue
            _hp = container_host_port(_c)
            if _hp:
                _used[int(_hp)] = _c.name
            for _item in _read_port_config(_c.name):
                try:
                    _used[int(str(_item).split(":")[1])] = _c.name
                except (ValueError, IndexError):
                    continue
        _self_primary = container_host_port(_require_managed(name))
        _seen = set()
        for p in ports:
            _hp = int(str(p).split(":")[1])
            if _hp in _seen:
                return jsonify({"error": f"重复的宿主端口: {_hp}"}), 400
            _seen.add(_hp)
            if _hp in _used:
                return jsonify({"error": f"宿主端口 {_hp} 已被 {_used[_hp]} 占用"}), 400
            if _self_primary and _hp == int(_self_primary):
                return jsonify({"error": f"宿主端口 {_hp} 是本卡主端口，不能重复映射"}), 400
        old_raw_ports = _read_port_config(name)
        old_extra_hosts = []
        for _p in old_raw_ports:
            try:
                old_extra_hosts.append(int(str(_p).split(":")[1]))
            except (ValueError, IndexError):
                pass
        _write_port_config(name, [str(p) for p in ports])
        # 解析出 host_port 列表用于重建
        extra_ports = []
        for p in ports:
            parts = str(p).split(":")
            if len(parts) == 2:
                extra_ports.append({"container": int(parts[0]), "host": int(parts[1])})
        _new_hosts = [p["host"] for p in extra_ports]
        _job_set(name, status="running", error=None, started=time.time(), finished=None,
                 frp=None, step="已写入端口配置")
        threading.Thread(target=_apply_ports_job,
                         args=(name, old_raw_ports, old_extra_hosts, _new_hosts),
                         daemon=True).start()
        return jsonify({"ok": True, "accepted": True,
                        "mappings": [f"{p['container']}:{p['host']}" for p in extra_ports],
                        "job": _job_get(name)}), 202
    @app.before_request
    def _ws_token_guard():
        """WebSocket 接口必须带 token：在握手之前就拦掉（否则会先回 101 再被踢）。

        flask_sock 的 upgrade 发生在路由函数里，所以要在 before_request 阶段拦，
        未授权的客户端拿到的是 401，而不是「握手成功然后断开」。
        """
        path = request.path or ""
        if path.startswith("/ws") and not ws_token_ok():
            return jsonify({"error": "unauthorized", "path": path}), 401
        return None

    @app.errorhandler(Exception)
    def _api_error_as_json(e):
        """所有 /api/* 的错误都用 JSON 返回，避免前端 JSON.parse 到 HTML 报 Unexpected token '<'。"""
        from werkzeug.exceptions import HTTPException
        is_http = isinstance(e, HTTPException)
        code = e.code if is_http else 500
        if request.path.startswith("/api/"):
            detail = getattr(e, "description", None) or str(e) or type(e).__name__
            print(f"[api-error] {request.method} {request.path} -> {code} {type(e).__name__}: {detail}",
                  flush=True, file=sys.stderr)
            return jsonify({"ok": False, "error": detail, "kind": type(e).__name__}), code
        if is_http:
            return e
        return "Internal Server Error", 500
    @app.after_request
    def _no_store_panel_assets(resp):
        # 面板脚本常改，别让浏览器缓存住旧版本
        try:
            if request.path.startswith("/static/ports.js"):
                resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
                resp.headers["Pragma"] = "no-cache"
        except Exception:
            pass
        return resp
    @app.get("/")
    def index():
        poll_ms = 5000
        html = f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Harness Control 19080</title>
    <style>
      :root {{
        --bg: #070A10;
        --panel: rgba(255,255,255,0.06);
        --line: rgba(255,255,255,0.14);
        --text: rgba(255,255,255,0.92);
        --muted: rgba(255,255,255,0.62);
        --ok: #3AE374;
        --warn: #FFC048;
        --bad: #FF4D4D;
        --shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0;
        color: var(--text);
        background:
          radial-gradient(1200px 700px at 20% -10%, rgba(58, 227, 116, 0.10), transparent 60%),
          radial-gradient(900px 600px at 110% 10%, rgba(255, 192, 72, 0.10), transparent 55%),
          radial-gradient(900px 700px at 55% 120%, rgba(124, 92, 255, 0.13), transparent 55%),
          var(--bg);
        font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
      }}
      header {{
        position: sticky;
        top: 0;
        z-index: 10;
        background: linear-gradient(to bottom, rgba(7,10,16,0.92), rgba(7,10,16,0.55));
        backdrop-filter: blur(14px);
        border-bottom: 1px solid var(--line);
      }}
      .wrap {{ padding: 16px 18px; max-width: 1440px; margin: 0 auto; }}
      h1 {{ margin: 0; font-size: 18px; }}
      .sub {{ margin-top: 8px; color: var(--muted); font-size: 12px; }}
      .panel {{
        margin-top: 14px;
        border: 1px solid rgba(255,255,255,0.13);
        border-radius: 14px;
        background: linear-gradient(180deg, rgba(255,255,255,0.08), rgba(255,255,255,0.03));
        box-shadow: var(--shadow);
        padding: 14px;
      }}
      .row {{ display:flex; gap:10px; flex-wrap:wrap; align-items:center; }}
      select, input, button {{
        border-radius: 10px;
        border: 1px solid rgba(255,255,255,0.16);
        background: rgba(0,0,0,0.30);
        color: var(--text);
        padding: 10px 12px;
        font-size: 12px;
        font-family: inherit;
      }}
      input {{ min-width: 220px; }}
      button {{ cursor: pointer; background: rgba(255,255,255,0.08); }}
      button:hover {{ background: rgba(255,255,255,0.12); }}
      .grid {{
        margin-top: 16px;
        display: flex;
        flex-direction: column;
        gap: 14px;
      }}
      .card {{
        border: 1px solid rgba(255,255,255,0.13);
        border-radius: 14px;
        overflow: hidden;
        background: linear-gradient(180deg, rgba(255,255,255,0.08), rgba(255,255,255,0.03));
        box-shadow: var(--shadow);
        transition: border-color 0.2s, box-shadow 0.2s;
      }}
      .card:focus-within {{
        outline: none;
      }}
      @keyframes card-blink {{
        0%, 100% {{ border-color: rgba(255,255,255,0.13); box-shadow: var(--shadow); }}
        50% {{ border-color: #FF6B6B; box-shadow: 0 0 16px rgba(255,107,107,0.6), var(--shadow); }}
      }}
      .card.blink-card {{
        animation: card-blink 1.2s ease-in-out infinite;
      }}
      .card.collapsed .card-body {{ display: none; }}
      .collapse-btn {{ background: none; border: none; color: #888; cursor: pointer; font-size: 12px; padding: 4px; }}
      .card-head {{
        display: flex;
        justify-content: space-between;
        gap: 10px;
        align-items: center;
        padding: 12px;
        border-bottom: 1px solid rgba(255,255,255,0.11);
      }}
      .status-light {{
        display: inline-block;
        width: 10px;
        height: 10px;
        border-radius: 50%;
        margin-left: 6px;
        cursor: pointer;
        transition: background 0.3s, box-shadow 0.3s;
        vertical-align: middle;
        flex-shrink: 0;
      }}
      .status-light.idle {{ background: #3AE374; box-shadow: 0 0 6px rgba(58,227,116,0.6); }}
      .status-light.thinking {{ background: #FFD700; box-shadow: 0 0 8px rgba(255,215,0,0.7); animation: pulse-thinking 0.8s ease-in-out infinite; }}
      .status-light.done {{ background: #FF6B6B; box-shadow: 0 0 10px rgba(255,107,107,0.7); }}
      .status-light.stuck {{ background: #FF3B30; box-shadow: 0 0 12px rgba(255,59,48,0.9); animation: pulse-thinking 1s ease-in-out infinite; }}
      .status-light.timeout {{ background: #FF3B30; box-shadow: 0 0 12px rgba(255,59,48,0.9); animation: pulse-thinking 1s ease-in-out infinite; }}
      .status-light.limit {{ background: #FF3B30; box-shadow: 0 0 12px rgba(255,59,48,0.9); animation: pulse-thinking 1s ease-in-out infinite; }}
      .alert-badge {{ display: inline-block; padding: 0 6px; border-radius: 8px; background: #ffebee; color: #c62828;
                      font-size: 11px; font-weight: 600; cursor: help; border: 1px solid #ffcdd2; }}
      @keyframes pulse-thinking {{
        0%, 100% {{ opacity: 1; }}
        50% {{ opacity: 0.4; }}
      }}
      .meta {{ color: var(--muted); font-size: 11px; }}
.cost-badge {{ display: inline-block; padding: 0 5px; border-radius: 8px; background: #e8f5e9; color: #2e7d32; font-size: 11px; cursor: help; }}
.git-remote-warn {{ color: #c62828; font-size: 11px; cursor: help; white-space: nowrap; }}
      .profile-popup {{
        position: fixed;
        z-index: 9999;
        background: #1a1a2e;
        border: 1px solid rgba(255,255,255,0.2);
        border-radius: 8px;
        box-shadow: 0 4px 20px rgba(0,0,0,0.6);
        min-width: 160px;
        overflow: hidden;
      }}
      .profile-popup div {{
        padding: 8px 14px;
        font-size: 12px;
        cursor: pointer;
        color: #ccc;
        border-bottom: 1px solid rgba(255,255,255,0.08);
      }}
      .profile-popup div:hover {{ background: rgba(58,227,116,0.15); color: #fff; }}
      .profile-popup div.active {{ color: #3AE374; font-weight: 600; }}
      .profile-popup .model-info {{
        padding: 8px 14px 6px 14px;
        cursor: default;
        max-width: 460px;
        border-bottom: 1px solid rgba(255,255,255,0.18);
      }}
      .profile-popup .model-info:hover {{ background: none; }}
      .profile-popup .model-info .row {{
        padding: 0;
        border-bottom: none;
        font-size: 11px;
        line-height: 1.5;
        cursor: default;
        color: #ddd;
        display: flex;
        gap: 6px;
      }}
      .profile-popup .model-info .row:hover {{ background: none; }}
      .profile-popup .model-info .row .k {{ color: var(--muted); min-width: 84px; flex: none; }}
      .profile-popup .model-info .row .v {{ word-break: break-all; }}
      .profile-popup .model-info .row.warn {{ color: #FFB86C; }}
      .profile-popup .model-info .row.warn .k {{ color: #FFB86C; }}
      .profile-popup .model-info .row.dim .k,
      .profile-popup .model-info .row.dim .v {{ color: #8b93a7; }}
      .profile-popup .model-info .sub {{
        padding: 7px 0 2px 0;
        border-bottom: none;
        font-size: 11px;
        font-weight: 600;
        color: #FFB86C;
      }}
      .profile-popup .model-info .sub:hover {{ background: none; }}
      .profile-popup .model-info .head {{
        padding: 0 0 4px 0;
        border-bottom: none;
        font-size: 12px;
        font-weight: 600;
        color: #3AE374;
      }}
      .profile-popup .model-info .head:hover {{ background: none; }}
      .profile-popup .model-hint {{
        padding: 6px 14px;
        font-size: 10px;
        color: var(--muted);
        cursor: default;
        border-bottom: 1px solid rgba(255,255,255,0.08);
      }}
      .profile-popup .model-hint:hover {{ background: none; }}
      .task-modal {{
        display: none; position: fixed; inset: 0; z-index: 10000;
        background: rgba(0,0,0,0.6); align-items: center; justify-content: center;
      }}
      .task-dialog {{
        width: min(860px, 92vw); max-height: 86vh; display: flex; flex-direction: column;
        background: #1a1a2e; border: 1px solid rgba(255,255,255,0.2); border-radius: 10px;
        box-shadow: 0 8px 40px rgba(0,0,0,0.7); padding: 12px 14px; gap: 8px;
      }}
      .task-head {{ display: flex; align-items: baseline; gap: 10px; flex-wrap: wrap; }}
      .task-head #task-title {{ font-size: 13px; font-weight: 600; color: #3AE374; }}
      .task-status {{ font-size: 11px; color: var(--muted); }}
      .task-dialog textarea {{
        flex: 1; min-height: 320px; resize: vertical; font-size: 12px; line-height: 1.5;
        font-family: Menlo, Monaco, "Courier New", monospace;
        background: #101024; color: #e6e6e6; border: 1px solid rgba(255,255,255,0.18);
        border-radius: 6px; padding: 10px;
      }}
      .task-actions {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }}
      .task-actions button {{ padding: 5px 14px; }}
      .task-hint {{ font-size: 11px; color: var(--muted); }}
      .param-grid {{
        display: grid; grid-template-columns: repeat(2, minmax(0, 1fr));
        gap: 10px 14px; overflow: auto; padding: 2px 0;
      }}
      .param-field {{ display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: var(--muted); }}
      .param-field.wide {{ grid-column: 1 / -1; }}
      .param-field input[type=text], .param-field input[type=number], .param-field select,
      .param-field textarea {{
        background: #101024; color: #e6e6e6; border: 1px solid rgba(255,255,255,0.18);
        border-radius: 6px; padding: 7px 9px; font-size: 12px; font-family: inherit;
      }}
      .param-field textarea {{ min-height: 64px; resize: vertical; font-family: Menlo, Monaco, "Courier New", monospace; }}
      .param-field .hint {{ color: #8b93a7; font-size: 10px; line-height: 1.4; }}
      .param-check {{ flex-direction: row; align-items: center; gap: 8px; color: var(--text); }}
      .param-check input {{ width: 16px; height: 16px; }}
      .cmd-bar .img-preview {{
        width: 56px; height: 56px; object-fit: cover; border-radius: 6px;
        border: 1px solid rgba(58,227,116,0.6); cursor: pointer;
      }}
      .cmd-bar .img-remove {{ background: #7f1d1d; border-color: #991b1b; }}
      .git-tools {{
        display: none;
        align-items: center;
        gap: 6px;
        flex-wrap: wrap;
        margin-left: 0;
      }}
      .actions {{ display:flex; flex-wrap:wrap; gap:8px; padding: 10px 12px; border-bottom: 1px solid rgba(255,255,255,0.08); }}
      /* 注册/端口按钮复用默认 button 样式，仅"已注册"态为绿色 */
      .register-btn[data-registered="1"] {{ background: #16a34a; color: #fff; border-color: #15803d; }}
      .register-btn[data-registered="1"]:hover {{ background: #15803d; }}
      .cmd-bar {{
        display: flex;
        gap: 8px;
        padding: 10px 12px;
        border-bottom: 1px solid rgba(255,255,255,0.08);
      }}
      .cmd-mode {{
        width: 110px;
      }}
      .cmd-input {{
        flex: 1;
        min-width: 120px;
      }}
      pre {{
        margin: 0;
        padding: 12px;
        height: calc(20 * 1.35em);
        overflow: auto;
        font-size: 12px;
        line-height: 1.35;
        white-space: pre-wrap;
        word-break: break-word;
      }}
      .status-running {{ color: var(--ok); }}
      .status-other {{ color: var(--warn); }}
      .small {{ color: var(--muted); font-size: 11px; margin-left: 8px; }}
    </style>
  <script src="/static/ports.js?v=4"></script>
</head>
  <body>
    <header>
      <div class="wrap">
        <div style="display:flex;align-items:center;gap:20px;margin-bottom:12px;">
          <h1 id="harnessLogo" style="margin:0;cursor:pointer;user-select:none;" title="点击切换配置模板">HARNESS</h1>
          <div style="display:flex;align-items:center;gap:6px;" title="思考程度：保存到配置，重启卡片后生效">
            <span style="font-size:12px;opacity:.85;">思考</span>
            <select id="thinkingLevel" style="padding:6px 8px;background:rgba(255,255,255,0.1);border:1px solid rgba(255,255,255,0.2);border-radius:4px;color:#fff;">
              <option value="high">高</option>
              <option value="medium">中</option>
              <option value="low">低</option>
            </select>
            <span id="thinkingHint" style="font-size:11px;opacity:.7;white-space:nowrap;"></span>
          </div>
          <span style="flex:1;"></span>
          <button id="createBtn" style="padding:6px 14px;background:#3AE374;color:#000;border:none;border-radius:4px;cursor:pointer;font-weight:600;">新建容器</button>
        </div>
        <div class="sub">新建 / 重建共用同一套参数：名称、镜像/分支、端口、挂载、CPU 限制、环境变量、HLS。容器名格式：端口号-名称。</div>
        <div class="panel">
          <div class="row">
            <span class="small" id="notice">R34 参数模型 v1 · CPU 默认 80% · HLS 默认全量</span>
          </div>
        </div>
      </div>
    </header>
    <main class="wrap">
      <div id="cards" class="grid"></div>
      <div id="container-modal" class="task-modal">
        <div class="task-dialog" style="max-width:780px;">
          <div class="task-head">
            <span id="param-title">新建容器</span>
            <span class="task-status" id="param-status"></span>
          </div>
          <div class="param-grid">
            <label class="param-field">名称
              <input id="paramName" type="text" placeholder="例如 writer（必填）" autocomplete="off">
            </label>
            <label class="param-field">类型 / 镜像
              <select id="paramType"></select>
              <input id="paramImage" type="text" placeholder="留空=按类型；可填 image:tag">
            </label>
            <label class="param-field">代码分支
              <input id="paramBranch" type="text" placeholder="留空=不改；重建时 git checkout">
              <span class="hint">只在重建时切换；失败会保留旧容器不动。</span>
            </label>
            <label class="param-field">端口
              <input id="paramPort" type="number" min="19081" max="19999" placeholder="留空=自动 19081+">
            </label>
            <label class="param-field">CPU 限制（%）
              <input id="paramCpu" type="number" min="0" max="100" value="80">
              <span class="hint">80 = NanoCpus 0.8 core；0 = 不限制；容器级硬限制。</span>
            </label>
            <label class="param-field param-check wide"><span style="white-space:nowrap;color:var(--text);">HLS 全量</span>
              <input id="paramHls" type="checkbox" checked>
              <span class="hint">写入 HLS_CRON_ENABLED=1 与 logs/hls_cron.json。</span>
            </label>
            <label class="param-field wide">挂载（每行 host:container[:ro|rw]）
              <textarea id="paramMounts" spellcheck="false" placeholder="C:\\data:/data:ro"></textarea>
            </label>
            <label class="param-field wide">环境变量（每行 KEY=VALUE）
              <textarea id="paramEnv" spellcheck="false" placeholder="FOO=bar"></textarea>
            </label>
          </div>
          <div class="task-actions">
            <button id="param-submit" style="background:#3AE374;color:#000;">创建</button>
            <button id="param-close">取消</button>
            <span class="task-hint">harness / hermit 同一套字段与校验 · v1</span>
          </div>
        </div>
      </div>
      <div id="task-modal" class="task-modal">
        <div class="task-dialog">
          <div class="task-head">
            <span id="task-title">任务 · claudeagent.md</span>
            <span id="task-status" class="task-status"></span>
          </div>
          <textarea id="task-text" spellcheck="false" placeholder="写这张卡片自己的核心目标 / 职责 / 对外接口。保存后 run_claude.js 会把它注入到每次 Claude 调用（含 /ask/claude）；留空则不注入。"></textarea>
          <div class="task-actions">
            <button id="task-save">保存</button>
            <button id="task-close">关闭</button>
            <span class="task-hint">Ctrl+S 保存 · Esc 关闭 · 编辑后 1.5 秒自动保存</span>
          </div>
        </div>
      </div>
    </main>
    <script>
      const cards = document.getElementById("cards");
      const paramType = document.getElementById("paramType");
      const createBtn = document.getElementById("createBtn");
      const notice = document.getElementById("notice");
      const tail = 20;

      const paramModal = document.getElementById("container-modal");
      const paramTitle = document.getElementById("param-title");
      const paramStatus = document.getElementById("param-status");
      const paramName = document.getElementById("paramName");
      const paramImage = document.getElementById("paramImage");
      const paramBranch = document.getElementById("paramBranch");
      const paramPort = document.getElementById("paramPort");
      const paramCpu = document.getElementById("paramCpu");
      const paramHls = document.getElementById("paramHls");
      const paramMounts = document.getElementById("paramMounts");
      const paramEnv = document.getElementById("paramEnv");
      const paramSubmit = document.getElementById("param-submit");
      let paramEditing = null;

      function paramsFromData(p) {{
        paramName.value = p.name || "";
        paramType.value = p.type || (paramType.options[0] && paramType.options[0].value) || "";
        paramImage.value = p.image || "";
        paramBranch.value = p.branch || "";
        paramPort.value = p.host_port || "";
        paramCpu.value = (p.cpu_percent === undefined || p.cpu_percent === null) ? 80 : p.cpu_percent;
        paramHls.checked = p.hls_enabled !== false;
        paramMounts.value = (p.mounts || []).map((m) => m.source + ":" + m.target + ":" + (m.mode || "rw")).join(String.fromCharCode(10));
        const env = p.env || {{}};
        paramEnv.value = Object.keys(env).map((k) => k + "=" + env[k]).join(String.fromCharCode(10));
      }}

      async function openParams(name) {{
        paramEditing = name || null;
        paramTitle.textContent = name ? ("重建容器 · " + name) : "新建容器";
        paramSubmit.textContent = name ? "应用参数并重建" : "创建";
        paramStatus.textContent = name ? "读取当前参数…" : "R34 参数模型 v1";
        paramsFromData({{ cpu_percent: 80, hls_enabled: true }});
        paramModal.style.display = "flex";
        if (!name) return;
        try {{
          const r = await fetch(`/api/agents/${{encodeURIComponent(name)}}/params`, {{ cache: "no-store" }});
          const d = await r.json();
          if (!r.ok) throw new Error(d.error || `HTTP ${{r.status}}`);
          paramsFromData(d.params || {{}});
          paramStatus.textContent = "参数模型 v" + (d.schema_version || 1);
        }} catch (e) {{
          paramStatus.textContent = "读取失败：" + e.message;
        }}
      }}

      function closeParams() {{
        paramModal.style.display = "none";
        paramEditing = null;
      }}

      function collectParams() {{
        const portText = paramPort.value.trim();
        return {{
          type: paramType.value,
          name: paramName.value.trim(),
          image: paramImage.value.trim(),
          branch: paramBranch.value.trim(),
          host_port: portText ? Number(portText) : null,
          cpu_percent: Number(paramCpu.value || 80),
          hls_enabled: !!paramHls.checked,
          mounts: paramMounts.value,
          env: paramEnv.value,
        }};
      }}

      paramSubmit.onclick = async () => {{
        const payload = collectParams();
        if (!payload.name) {{ paramStatus.textContent = "名称不能为空"; return; }}
        paramSubmit.disabled = true;
        paramStatus.textContent = paramEditing ? "重建中（会先切换分支，再删旧容器）…" : "创建中…";
        try {{
          const url = paramEditing
            ? `/api/agents/${{encodeURIComponent(paramEditing)}}/recreate`
            : "/api/agents";
          const r = await fetch(url, {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify(payload),
          }});
          const d = await r.json();
          if (!r.ok) throw new Error(d.error || `HTTP ${{r.status}}`);
          paramStatus.textContent = "完成：" + (d.container_name || "");
          closeParams();
          notice.textContent = (paramEditing ? "已重建 " : "已创建 ") + (d.container_name || "");
          await refreshCards();
        }} catch (e) {{
          paramStatus.textContent = "失败：" + e.message;
        }} finally {{
          paramSubmit.disabled = false;
        }}
      }};

      document.getElementById("param-close").onclick = closeParams;
      paramModal.addEventListener("click", (e) => {{ if (e.target === paramModal) closeParams(); }});

      function showModal(title, content) {{
        const overlay = document.createElement("div");
        overlay.style.cssText = "position:fixed;top:0;left:0;right:0;bottom:0;background:rgba(0,0,0,0.75);z-index:1000;display:flex;align-items:center;justify-content:center;";
        const box = document.createElement("div");
        box.style.cssText = "background:#1a1a2e;border:1px solid rgba(255,255,255,0.2);border-radius:12px;padding:24px;max-width:700px;width:90%;max-height:80vh;display:flex;flex-direction:column;";
        const header = document.createElement("div");
        header.style.cssText = "display:flex;justify-content:space-between;align-items:center;margin-bottom:16px;";
        const titleSpan = document.createElement("span");
        titleSpan.style.cssText = "font-size:18px;font-weight:bold;color:#fff;";
        titleSpan.textContent = title;
        const copyBtn = document.createElement("button");
        copyBtn.style.cssText = "padding:6px 12px;background:#3AE374;color:#000;border:none;border-radius:4px;cursor:pointer;font-weight:600;font-size:12px;";
        copyBtn.textContent = "复制";
        copyBtn.onclick = () => {{
          navigator.clipboard.writeText(content).then(() => {{
            copyBtn.textContent = "已复制!";
            copyBtn.style.background = "#666";
            setTimeout(() => {{ copyBtn.textContent = "复制"; copyBtn.style.background = "#3AE374"; }}, 1500);
          }});
        }};
        header.appendChild(titleSpan);
        header.appendChild(copyBtn);
        const contentDiv = document.createElement("div");
        contentDiv.style.cssText = "flex:1;overflow:auto;padding:16px;background:#0d0d1a;border-radius:8px;border:1px solid rgba(255,255,255,0.1);white-space:pre-wrap;word-break:break-word;max-height:60vh;font-size:13px;line-height:1.5;color:#e0e0e0;";
        contentDiv.textContent = content;
        box.appendChild(header);
        box.appendChild(contentDiv);
        overlay.appendChild(box);
        document.body.appendChild(overlay);
        overlay.onclick = (e) => {{ if (e.target === overlay) overlay.remove(); }};
      }};

      async function loadTypes() {{
        const res = await fetch("/api/agent-types", {{ cache: "no-store" }});
        const data = await res.json();
        paramType.innerHTML = "";
        for (const item of data.items || []) {{
          const op = document.createElement("option");
          op.value = item.value;
          op.textContent = item.label;
          paramType.appendChild(op);
        }}
      }}

      let profileData = {{ profiles: [], active: "" }};
      let gatewayData = {{ current: "", items: [] }};

      async function loadGatewayProfiles() {{
        try {{
          const res = await fetch("/api/llm-gateway/profiles", {{ cache: "no-store" }});
          const data = await res.json();
          gatewayData = data || gatewayData;
        }} catch(err) {{}}
      }}

      function showProfilePopup() {{
        // 移除已有 popup
        const old = document.querySelector(".profile-popup");
        if (old) {{ old.remove(); return; }}

        const h1 = document.getElementById("harnessLogo");
        const rect = h1.getBoundingClientRect();
        const popup = document.createElement("div");
        popup.className = "profile-popup";
        popup.style.top = (rect.bottom + 4) + "px";
        popup.style.left = rect.left + "px";

        // 2026-10-25：模型统一由 harness-llm-gateway 出口，这里点一下就换出口，立刻生效
        const head = document.createElement("div");
        head.style.cssText = "padding:6px 10px;color:#9ca3af;font-size:11px;border-bottom:1px solid #232a36;";
        head.textContent = "模型出口（harness-llm-gateway）· 切换立刻对所有卡片生效";
        popup.appendChild(head);

        const items = gatewayData.items || [];
        if (items.length === 0) {{
          const d = document.createElement("div");
          d.textContent = "网关未就绪（看容器 harness-llm-gateway）";
          d.style.cursor = "default";
          d.onclick = (e) => e.stopPropagation();
          popup.appendChild(d);
        }} else {{
          for (const it of items) {{
            const d = document.createElement("div");
            d.textContent = it.name + (it.active ? " [当前]" : "") + (it.model ? "  ·  " + it.model : "");
            if (it.active) d.className = "active";
            d.onclick = async (e) => {{
              e.stopPropagation();
              if (it.active) return;
              const confirmed = confirm(`把模型出口切到 "${{it.name}}"（${{it.model || ''}}）？所有卡片立刻生效。`);
              if (!confirmed) return;
              try {{
                const res = await fetch("/api/llm-gateway/profile", {{
                  method: "POST",
                  headers: {{ "Content-Type": "application/json" }},
                  body: JSON.stringify({{ profile: it.name }})
                }});
                const data = await res.json();
                if (data.ok) {{
                  alert("已切换出口：" + data.profile + "（" + (data.model || "") + "）");
                  popup.remove();
                  await loadGatewayProfiles();
                }} else {{
                  alert("切换失败: " + (data.error || "未知错误"));
                }}
              }} catch(err) {{ alert("请求失败: " + err.message); }}
            }};
            popup.appendChild(d);
          }}
        }}

        document.body.appendChild(popup);

        // 点击其他地方关闭
        const close = (e) => {{
          if (!popup.contains(e.target) && e.target !== h1) {{
            popup.remove();
            document.removeEventListener("click", close);
          }}
        }};
        setTimeout(() => document.addEventListener("click", close), 0);
      }}

      document.getElementById("harnessLogo").onclick = (e) => {{
        e.stopPropagation();
        showProfilePopup();
      }};

      function makeCard(item) {{
        const div = document.createElement("div");
        div.className = "card collapsed";
        div.dataset.name = item.container_name;
        div.setAttribute("tabindex", "-1");
        const stCls = item.status === "running" ? "status-running" : "status-other";
        const managed = !!item.managed;
        const sshPort = item.ssh_port;
        div.innerHTML = `
          <div class="card-head">
            <div style="display:flex;align-items:center;gap:8px;">
              <button class="collapse-btn" data-action="collapse">▶</button>
              <div style="display:flex;flex-direction:column;gap:2px;">
                <div style="display:flex;align-items:center;gap:8px;">
                  <span class="card-title" data-action="git-dropdown" style="cursor:pointer;color:#2196F3;font-weight:500;">${{item.container_name}}</span>
                  <div class="git-tools">
                    <select class="git-mode-select" data-action="git-mode" style="padding:2px 4px;font-size:11px;max-width:120px;">
                      <option value="checkout">git checkout</option>
                      <option value="reset-hard">git reset --hard</option>
                    </select>
                    <select class="git-select" data-action="git-select" style="padding:2px 4px;font-size:11px;max-width:220px;">
                      <option value="">加载中...</option>
                    </select>
                  </div>
                </div>
                <div class="meta">${{item.agent_type}} · ${{item.host_port}}:{SERVICE_PORT} · CPU ${{item.cpu_percent ? item.cpu_percent + '%' : '未限制'}} · HLS ${{item.hls_enabled ? '全量' : '关'}} · SSH:${{item.ssh_port}}<span class="cost-slot">${{badgeHtml(item)}}</span></div>
              </div>
            </div>
            <div class="meta ${{stCls}}" data-status="${{item.status}}" data-port="${{item.host_port}}" style="display:flex;align-items:center;gap:6px;">
              <span>${{item.status}}</span>
              <span class="status-light ${{item.state || 'idle'}}" data-action="reset-state" title="点击恢复空闲状态" style="display:inline-block;"></span>
            </div>
          </div>
          <div class="card-body">
          <div class="actions">
            <button data-action="ssh">SSH终端</button>
            <button data-action="switch-model" title="查看这张卡片当前用的模型（模型由 harness-llm-gateway 统一出口，点左上角 HARNESS 标题可切换）">查看模型</button>
            <button data-action="refresh">刷新日志</button>
            <button data-action="download">下载日志</button>
            <button data-action="recreate" title="打开统一参数卡片，编辑后重建">编辑/重建</button>
            <button data-action="cleanup-context">清理上下文</button>
            <button class="register-btn" data-action="register" data-registered="${{item.registered ? '1' : '0'}}">${{item.registered ? '已注册' : '注册'}}</button>
            <button class="port-btn" data-action="port" data-ports="${{(item.ports || []).join('\\n')}}">端口</button>
            <button class="task-btn" data-action="task" title="编辑这张卡片自己的注入文件 claudeagent.md（核心目标），保存后每次 Claude 调用都会带上它">任务</button>
          </div>
          <div class="cmd-bar">
            <textarea class="cmd-input" data-role="cmd-input" placeholder="输入对话内容（支持 Ctrl+V 粘贴图片、拖入图片、或点右侧「图片」选择）" style="flex:1; resize:vertical; min-height:60px;"></textarea>
            <button data-action="send">发送</button>
            <button data-action="pick-image" title="选择图片上传到该卡片（等价于粘贴/拖入）">图片</button>
            <input type="file" class="img-input" accept="image/*" style="display:none">
            <img class="img-preview" alt="待发送图片" title="待发送的图片（点右侧「移除图片」可取消）" style="display:none">
            <button class="img-remove" data-action="remove-image" style="display:none" title="移除待发送图片">移除图片</button>
          </div>
          <pre id="log-${{item.container_name}}" class="log-view"></pre>
          <iframe id="ssh-${{item.container_name}}" class="ssh-view" style="display:none; width:100%; height:400px; border:1px solid #ccc;" src="" allow="fullscreen"></iframe>
          </div>
        `;
        if (item.state === 'done') {{
          div.classList.add("blink-card");
        }}
        const collapseBtn = div.querySelector('.collapse-btn');
        const cardBody = div.querySelector('.card-body');
        collapseBtn.onclick = (e) => {{
          e.stopPropagation();
          const wasCollapsed = div.classList.contains("collapsed");
          if (wasCollapsed) {{
            handleCardExpand(div);
          }} else {{
            div.classList.add("collapsed");
            collapseBtn.textContent = "▶";
          }}
        }};
        
        // 状态灯点击：恢复空闲状态
        const statusLight = div.querySelector('.status-light');
        if (statusLight) {{
          statusLight.onclick = (e) => {{
            e.stopPropagation();
            statusLight.className = 'status-light idle';
            div.classList.remove("blink-card");
            fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/reset-state`, {{ method: 'POST' }});
          }};
        }}
        const logBox = div.querySelector("pre");
        // 日志按纯文本注入：卡片日志里常有 <title>/<meta> 等示例代码，
        // 拼进 innerHTML 会被浏览器当标签解析，还会吞掉后面的 <iframe>（SSH 面板随之消失）。
        logBox.textContent = item.logs || "";
        const sshIframe = div.querySelector("iframe");
        const sshBtn = div.querySelector('button[data-action="ssh"]');
        const cmdInput = div.querySelector('[data-role="cmd-input"]');
        let sshActive = false;
        let lastEnterTime = 0;
        cmdInput.addEventListener('keydown', (e) => {{
          if (e.key === 'Enter') {{
            const now = Date.now();
            if (now - lastEnterTime < 600) {{
              e.preventDefault();
              sendMessage();
              lastEnterTime = 0;
            }} else {{
              lastEnterTime = now;
            }}
          }}
        }});
        sshBtn.onclick = () => {{
          sshActive = !sshActive;
          sshBtn.style.fontWeight = sshActive ? "bold" : "";
          sshBtn.style.background = sshActive ? "#4caf50" : "";
          console.log('SSH button clicked, active:', sshActive, 'container:', item.container_name);
          if (sshActive) {{
            const url = `/api/agents/${{encodeURIComponent(item.container_name)}}/ssh-terminal`;
            console.log('Setting iframe src to:', url);
            sshIframe.style.display = "block";
            sshIframe.style.visibility = "visible";
            sshIframe.src = url;
            logBox.style.display = "none";
          }} else {{
            sshIframe.src = "";
            sshIframe.style.display = "none";
            sshIframe.style.visibility = "hidden";
            logBox.style.display = "block";
          }}
        }};
        div.querySelector('button[data-action="refresh"]').onclick = () => {{
          // 刷新日志 → 直接刷新整个页面，并在刷新后自动展开本卡片（用 URL hash 记名）
          const target = "#card=" + encodeURIComponent(item.container_name);
          if (location.hash !== target) location.hash = target;
          location.reload();
        }};
        div.querySelector('button[data-action="download"]').onclick = () => {{
          window.open(`/api/agents/${{encodeURIComponent(item.container_name)}}/logs/download?tail=500`, "_blank");
        }};
        div.querySelector('button[data-action="recreate"]').onclick = async () => {{
          if (!managed) return;
          await openParams(item.container_name);
        }};
        div.querySelector('button[data-action="switch-model"]').onclick = async (e) => {{
          e.stopPropagation();
          const btn = e.currentTarget;
          const old = document.querySelector(".model-popup");
          if (old) {{ old.remove(); return; }}

          btn.textContent = "检测中...";
          let modelInfo = null;
          try {{
            const r = await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/current-model`);
            modelInfo = await r.json();
          }} catch(err) {{}}
          btn.textContent = "查看模型";
          if (!modelInfo) modelInfo = {{}};
          const currentProfile = modelInfo.profile || "";

          const rect = btn.getBoundingClientRect();
          const popup = document.createElement("div");
          popup.className = "profile-popup model-popup";
          popup.style.top = (rect.bottom + 4) + "px";
          popup.style.left = rect.left + "px";

          // 头部：实际生效的模型（进程 env 优先）与文件里写的模型分层展示，不做域名猜测
          const infoBox = document.createElement("div");
          infoBox.className = "model-info";
          const addRow = (key, value, cls) => {{
            const row = document.createElement("div");
            row.className = "row" + (cls ? " " + cls : "");
            const k = document.createElement("span");
            k.className = "k";
            k.textContent = key;
            const v = document.createElement("span");
            v.className = "v";
            v.textContent = value;
            row.appendChild(k);
            row.appendChild(v);
            infoBox.appendChild(row);
          }};
          const head = document.createElement("div");
          head.className = "head";
          const gw = modelInfo.gateway || {{}};
          head.textContent = gw.ok
            ? ("当前出口模型：" + (gw.model || "未知"))
            : (modelInfo.in_sync === false ? "实际生效：" : "当前模型：")
              + (modelInfo.model_id || "未知（端点不在现有 profile 中）");
          infoBox.appendChild(head);
          if (gw.ok) {{
            addRow("出口 profile", gw.profile || "未知");
            addRow("上游端点", gw.base_url || "未知");
            addRow("网关", gw.name || "harness-llm-gateway");
          }}
          addRow("Provider", modelInfo.provider_name || "未知");
          addRow("生效端点", modelInfo.base_url || "未知");
          addRow("匹配 profile", modelInfo.profile_label || "无匹配（自定义或旧配置）");

          if (modelInfo.in_sync === false && modelInfo.configured) {{
            const sub = document.createElement("div");
            sub.className = "sub";
            sub.textContent = "文件里写的（重建容器后才生效）";
            infoBox.appendChild(sub);
            addRow("模型", (modelInfo.configured.model_id || "未知"), "dim");
            addRow("端点", (modelInfo.configured.base_url || "未知"), "dim");
            addRow("profile", (modelInfo.configured.profile_label || "无匹配"), "dim");
          }}
          for (const w of (modelInfo.warnings || [])) {{
            addRow("⚠", w, "warn");
          }}
          popup.appendChild(infoBox);

          const hint = document.createElement("div");
          hint.className = "model-hint";
          hint.textContent = modelInfo.source || "读自容器内 settings.json + config.json";
          popup.appendChild(hint);

          const profiles = profileData.profiles || [];
          if (profiles.length === 0) {{
            const d = document.createElement("div");
            d.textContent = "无可用模型";
            d.style.cursor = "default";
            popup.appendChild(d);
          }} else {{
            // 2026-10-25：卡片不再持有 API key，模型由 harness-llm-gateway 统一出口，
            // 这里只读展示（在面板点 HARNESS 标题可以切出口，切换立刻对所有卡片生效）。
            const d = document.createElement("div");
            d.className = "model-hint";
            d.textContent = "模型由 harness-llm-gateway 统一出口（点左上角 HARNESS 标题可切换，立刻生效）";
            popup.appendChild(d);
            for (const p of profiles) {{
              const it = document.createElement("div");
              it.textContent = p + (p === currentProfile ? " [出口 profile]" : "");
              it.style.cursor = "default";
              if (p === currentProfile) it.className = "active";
              popup.appendChild(it);
            }}
          }}

          document.body.appendChild(popup);

          const close = (e2) => {{
            if (!popup.contains(e2.target) && e2.target !== btn) {{
              popup.remove();
              document.removeEventListener("click", close);
            }}
          }};
          setTimeout(() => document.addEventListener("click", close), 0);
        }};
        div.querySelector('button[data-action="cleanup-context"]').onclick = async () => {{
          const r = await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/cleanup-context`, {{ method: "POST" }});
          if (!r.ok) {{
            const d = await r.json();
            logBox.textContent += `\nERROR: ${{d.error || `HTTP ${{r.status}}`}}\n`;
            return;
          }}
          const d = await r.json();
          logBox.textContent += `\n(上下文已清理) ${{d.output || ""}}\n`;
        }};
        
        const registerBtn = div.querySelector('.register-btn');
        if (registerBtn) {{
          registerBtn.title = "点击：向该容器下达注册指令（容器自己按 Hub 规范把接口文档提交到 19081 Hub）；Alt+点击：注销";
          registerBtn.onclick = async (e) => {{
            const wasRegistered = registerBtn.dataset.registered === '1';
            const url = `/api/agents/${{encodeURIComponent(item.container_name)}}/register`;

            // Alt+点击 = 注销（把 Hub 上该卡片的记录删掉）
            if (wasRegistered && e.altKey) {{
              if (!confirm(`注销 "${{item.container_name}}" 在 19081 Hub 上的注册记录？`)) return;
              const r = await fetch(url, {{ method: "DELETE" }});
              const d = await r.json();
              if (!r.ok) {{
                logBox.textContent += `\nERROR: ${{d.error || `HTTP ${{r.status}}`}}\n`;
                return;
              }}
              registerBtn.dataset.registered = '0';
              registerBtn.textContent = '注册';
              logBox.textContent += `\n[已注销] Hub 上的记录已移除（tool_name=${{d.tool_name || '-'}}）\n`;
              return;
            }}

            if (wasRegistered && !confirm(`"${{item.container_name}}" 已注册，重新下达指令让容器更新注册信息？`)) return;

            // 注册 = 给容器下达指令，由容器自己按 Hub 规范生成并提交注册信息
            const r = await fetch(url, {{ method: "POST" }});
            const d = await r.json();
            if (!r.ok) {{
              logBox.textContent += `\nERROR: ${{d.error || `HTTP ${{r.status}}`}}\n`;
              return;
            }}
            logBox.textContent += `\n[已下达注册指令] 容器正在按 Hub 规范整理并提交接口文档`
              + `（tool_name=${{d.tool_name}}, port=${{d.host_port}}）`
              + `\n  Hub 接口：${{d.hub_api}}\n  完成后本卡片会显示「已注册」\n`;
          }};
        }}

        // 「任务」按钮：打开 claudeagent.md 实时编辑器（本卡片自己的注入文件）
        const taskBtn = div.querySelector('.task-btn');
        if (taskBtn) {{
          taskBtn.onclick = (e) => {{
            e.stopPropagation();
            openTaskModal(item.container_name);
          }};
        }}

        const portBtn = div.querySelector('.port-btn');
        if (portBtn) {{
          portBtn.onclick = (e) => {{
            e.stopPropagation();
            if (window.openPortModal) window.openPortModal(item.container_name);
          }};
        }}
        const cardTitle = div.querySelector('.card-title');
        const gitSelect = div.querySelector('.git-select');
        const gitTools = div.querySelector('.git-tools');
        const gitModeSelect = div.querySelector('.git-mode-select');
        let gitInitSent = false;
        // 非 Git 项目 → 给容器下达 git init 指令（由容器自己建仓并首次提交）
        const gitInit = async () => {{
          if (gitInitSent) {{
            logBox.textContent += `\n[git init 指令已下达] 等容器做完，重新点标题刷新下拉框即可看到提交历史\n`;
            return;
          }}
          if (!confirm(`"${{item.container_name}}" 还不是 Git 仓库，向容器下达 git init 指令？`)) return;
          const r = await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/git-init`, {{ method: "POST" }});
          const d = await r.json();
          if (!r.ok) {{
            logBox.textContent += `\nERROR: ${{d.error || `HTTP ${{r.status}}`}}\n`;
            return;
          }}
          gitInitSent = true;
          logBox.textContent += `\n[已下达 git init 指令] 容器会在项目目录建仓 + 首次提交；完成后重新点标题刷新下拉框\n`;
        }};
        const loadGitCommits = async () => {{
          try {{
            const r = await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/git-commits`);
            const d = await r.json();
            if (d.error) {{
              // 不是 git 仓库：这一项本身就是可点的操作入口（点它 = 下达 git init 指令）
              gitSelect.innerHTML = '<option value="__GIT_INIT__">非Git项目 · 点击执行 git init</option>';
              gitSelect.dataset.gitInit = '1';
              const staleWarn = div.querySelector(".git-remote-warn");
              if (staleWarn) staleWarn.remove();
              return;
            }}
            delete gitSelect.dataset.gitInit;
            gitSelect.innerHTML = '<option value="">选择版本...</option>';
            (d.commits || []).forEach(c => {{
              const opt = document.createElement("option");
              opt.value = c.hash;
              opt.textContent = (c.is_current ? "✓ " : "") + c.message;
              gitSelect.appendChild(opt);
            }});
            // 远程仓库命名检查：卡片绑定 GitHub 远程时必须以 harness 开头
            let remoteWarn = div.querySelector(".git-remote-warn");
            if (d.remote_compliant === false) {{
              if (!remoteWarn) {{
                remoteWarn = document.createElement("span");
                remoteWarn.className = "git-remote-warn";
                gitSelect.insertAdjacentElement("afterend", remoteWarn);
              }}
              remoteWarn.textContent = "远程不合规";
              remoteWarn.title = "远程仓库 " + d.remote_repo + " 必须以 harness 开头；改名后执行 git remote set-url origin <新地址>";
            }} else if (remoteWarn) {{
              remoteWarn.remove();
            }}
          }} catch(e) {{
            console.error("Failed to load git commits:", e);
          }}
        }};
        
        cardTitle.onclick = () => {{
          if (gitTools.style.display === "none" || !gitTools.style.display) {{
            gitTools.style.display = "inline-flex";
            if (gitSelect.options.length <= 1) loadGitCommits();
          }} else {{
            gitTools.style.display = "none";
          }}
        }};
        
        // 「非Git项目」支持点击：单击 / 选择该项都触发 git init 指令
        gitSelect.onclick = () => {{
          if (gitSelect.dataset.gitInit === '1') gitInit();
        }};
        gitSelect.onchange = async () => {{
          if (gitSelect.dataset.gitInit === '1') {{ gitInit(); return; }}
          const hash = gitSelect.value;
          if (!hash) return;
          gitTools.style.display = "none";
          const isFork = hash === "__FORK__";
          const gitMode = gitModeSelect ? gitModeSelect.value : "checkout";
          const opLabel = isFork ? "fork" : (gitMode === "reset-hard" ? "git reset --hard" : "git checkout");
          const targetLabel = isFork ? item.container_name : hash.substring(0,7);
          
          // Fork 时弹出命名对话框
          let forkName = null;
          if (isFork) {{
            const defaultName = item.container_name.replace(/^\\d+-/, '');
            const input = prompt("请输入新容器名称：", defaultName);
            if (input === null || !input.trim()) {{
              gitSelect.value = "";
              return;
            }}
            forkName = input.trim();
          }}
          
          logBox.textContent += `\n[${{opLabel}} ${{targetLabel}}] 执行中...\n`;
          const body = isFork ? {{ commit_hash: hash, fork_name: forkName }} : {{ commit_hash: hash, hard: gitMode === "reset-hard" }};
          const r = await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/git-reset`, {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify(body),
          }});
          const d = await r.json();
          if (!r.ok) {{
            logBox.textContent += `ERROR: ${{d.error || `HTTP ${{r.status}}`}}\n`;
            gitSelect.value = "";
            return;
          }}
          if (d.mode === "fork") {{
            logBox.textContent += `[fork 完成] 新容器: ${{d.new_container}}\n`;
          }} else {{
            const doneLabel = d.mode === "hard_reset" ? "git reset --hard 完成" : "git checkout 完成";
            logBox.textContent += `[${{doneLabel}}] ${{d.git_output || ""}}\n[容器重建中] ${{d.new_container}}\n`;
          }}
          gitSelect.value = "";
          await refreshCards();
        }};
        
        // ---- 图片：选择文件 / 拖入 / 粘贴（粘贴必须弹框确认"是否上传剪切板中的图片"）----
        const imgInput = div.querySelector('.img-input');
        const imgPreview = div.querySelector('.img-preview');
        const imgRemove = div.querySelector('.img-remove');
        let hasImage = false;
        const setImagePending = (on, dataUrl) => {{
          hasImage = on;
          if (on) {{
            if (dataUrl) imgPreview.src = dataUrl;
            imgPreview.style.display = "block";
            imgRemove.style.display = "inline-block";
          }} else {{
            imgPreview.removeAttribute("src");
            imgPreview.style.display = "none";
            imgRemove.style.display = "none";
          }}
        }};
        const uploadImage = async (dataUrl, source) => {{
          try {{
            const r = await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/image`, {{
              method: "POST",
              headers: {{ "Content-Type": "application/json" }},
              body: JSON.stringify({{ img: dataUrl, filename: "tmp.png" }}),
            }});
            const d = await r.json();
            if (!r.ok) {{
              logBox.textContent += `\nERROR: ${{d.error || `HTTP ${{r.status}}`}}\n`;
              return;
            }}
            setImagePending(true, dataUrl);
            logBox.textContent += `\n[图片已上传] 来源=${{source}} · ${{d.filename}}（${{d.bytes}} 字节）→ ${{d.container_path}}`
              + `\n  点「发送」时 run_claude.js 会带 CLAUDE_IMG=1，把图片追加到消息里\n`;
            logBox.scrollTop = logBox.scrollHeight;
          }} catch (e) {{
            logBox.textContent += `\nERROR: ${{e}}\n`;
          }}
        }};
        const readAsDataUrl = (file, source) => {{
          const fr = new FileReader();
          fr.onload = () => uploadImage(String(fr.result), source);
          fr.readAsDataURL(file);
        }};
        cmdInput.addEventListener("paste", (e) => {{
          const items = (e.clipboardData && e.clipboardData.items) || [];
          for (const it of items) {{
            if (it.kind === "file" && it.type && it.type.indexOf("image/") === 0) {{
              const f = it.getAsFile();
              if (!f) continue;
              e.preventDefault();
              const mb = (f.size / 1048576).toFixed(2);
              if (confirm(`检测到剪切板中的图片（${{it.type}}，${{mb}} MB）\n是否上传到容器「${{item.container_name}}」？`)) {{
                readAsDataUrl(f, "粘贴");
              }} else {{
                logBox.textContent += `\n[已取消] 未上传剪切板中的图片\n`;
              }}
              return;
            }}
          }}
        }});
        div.querySelector('button[data-action="pick-image"]').onclick = (e) => {{ e.stopPropagation(); imgInput.click(); }};
        imgInput.onchange = () => {{
          const f = imgInput.files && imgInput.files[0];
          if (f) readAsDataUrl(f, "选择文件");
          imgInput.value = "";
        }};
        div.addEventListener("dragover", (e) => {{ e.preventDefault(); }});
        div.addEventListener("drop", (e) => {{
          const f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
          if (f && f.type && f.type.indexOf("image/") === 0) {{
            e.preventDefault();
            readAsDataUrl(f, "拖入");
          }}
        }});
        imgPreview.onclick = () => {{ logBox.textContent += `\n[提示] 这是待发送的图片；点「移除图片」可取消\n`; }};
        imgRemove.onclick = async (e) => {{
          e.stopPropagation();
          try {{ await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/image`, {{ method: "DELETE" }}); }} catch (err) {{}}
          setImagePending(false);
          logBox.textContent += `\n[图片已移除] 下次发送不带图片\n`;
        }};

        div.querySelector('button[data-action="send"]').onclick = () => sendMessage();
        
        const cardKey = `card_${{item.container_name}}`;
        if (!window.cardStates) window.cardStates = {{}};
        
        const formatTime = () => {{
          const d = new Date();
          return d.getFullYear() + "-" + String(d.getMonth()+1).padStart(2,"0") + "-" + String(d.getDate()).padStart(2,"0") + " " + String(d.getHours()).padStart(2,"0") + ":" + String(d.getMinutes()).padStart(2,"0") + ":" + String(d.getSeconds()).padStart(2,"0");
        }};
        
        const sendMessage = async () => {{
          const msg = (cmdInput.value || "").trim();
          if (!msg && !hasImage) return;
          window.cardStates[item.container_name] = logBox.textContent;
          window.cardStates[item.container_name] += "\\n" + formatTime() + " $ " + (msg || "(仅图片)") + "\\n";
          logBox.textContent = window.cardStates[item.container_name];
          logBox.scrollTop = logBox.scrollHeight;
          cmdInput.value = "";
          const withImage = hasImage;
          
          const r = await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/send-message`, {{
            method: "POST",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ message: msg, with_image: withImage }}),
          }});
          if (withImage) setImagePending(false);   // 图片已交给这次发送，避免下次重复带
          if (!r.ok) {{
            const d = await r.json();
            window.cardStates[item.container_name] += `ERROR: ${{d.error || `HTTP ${{r.status}}`}}\\n`;
          }}
          logBox.textContent = window.cardStates[item.container_name];
          logBox.scrollTop = logBox.scrollHeight;
          
          await new Promise(resolve => setTimeout(resolve, 3000));
          const logResp = await fetch(`/api/agents/${{encodeURIComponent(item.container_name)}}/logs?tail=500`, {{ cache: "no-store" }});
          if (logResp.ok) {{
            const logData = await logResp.json();
            if (logData.logs) {{
              window.cardStates[item.container_name] = logData.logs;
              logBox.textContent = window.cardStates[item.container_name];
              logBox.scrollTop = logBox.scrollHeight;
            }}
          }}
        }};
        if (!managed) {{
          cmdInput.disabled = true;
          cmdInput.placeholder = "该容器非19080创建（compose成员），默认只读显示";
          div.querySelector('button[data-action="recreate"]').disabled = true;
        }}
        return div;
      }}

      function badgeHtml(item) {{
        if (item.over_limit) {{
          return '<span class="alert-badge" title="今日花费已达上限，已停止接单（明天 00:00 恢复）">今日超限额' + item.daily_limit + '元</span>';
        }}
        if (item.stuck) {{
          var st = item.agent_state || {{}};
          return '<span class="alert-badge" title="无输出超时，已判定卡死（' + (st.at_text || '') + '）">卡死</span>';
        }}
        if (item.timed_out) {{
          var st2 = item.agent_state || {{}};
          return '<span class="alert-badge" title="单轮超过上限，已强制结束（' + (st2.at_text || '') + '）">超时' + (st2.timeout_hours || 48) + 'h</span>';
        }}
        if (!item.today_cost) return '';
        var u = item.today_usage || {{}};
        return '<span class="cost-badge" title="今日 API 花费（DeepSeek 分时价折算）：'
          + (u.turns || 0) + ' 轮 · 未命中 ' + (u.fresh || 0) + ' · 缓存 ' + (u.cached || 0)
          + ' · 输出 ' + (u.out || 0) + ' tokens">今日 ¥' + Number(item.today_cost).toFixed(2) + '</span>';
      }}

      // handleCardExpand: 统一展开卡片 + 如果之前是折叠状态则重置状态灯
      function handleCardExpand(card) {{
        const wasCollapsed = card.classList.contains("collapsed");
        card.classList.remove("collapsed");
        const btn = card.querySelector('.collapse-btn');
        if (btn) btn.textContent = '▼';
        
        if (wasCollapsed) {{
          // 重新打开 → 清除 done 闪烁、重置状态灯为 idle
          card.classList.remove("blink-card");
          const light = card.querySelector('.status-light');
          if (light) {{
            light.className = 'status-light idle';
          }}
          const name = card.dataset.name;
          if (name) {{
            fetch(`/api/agents/${{encodeURIComponent(name)}}/reset-state`, {{ method: 'POST' }});
          }}
        }}
      }}

      async function refreshCards() {{
        const res = await fetch(`/api/agents?tail=${{tail}}`, {{ cache: "no-store" }});
        const data = await res.json();
        
        // 避免粗暴清空重绘导致焦点丢失，我们采用替换卡片内容或只追加新卡片
        const existingNames = new Set(Array.from(cards.children).map(c => c.dataset.name));
        const newNames = new Set();

        for (const item of data.items || []) {{
          newNames.add(item.container_name);
          let card = document.querySelector(`.card[data-name="${{item.container_name}}"]`);
          if (!card) {{
            card = makeCard(item);
            card.dataset.name = item.container_name;
            cards.appendChild(card);
            const stDiv = card.querySelector('.meta[data-status]');
            if (stDiv && stDiv.dataset.status === 'running') {{
                const port = stDiv.dataset.port;
                stDiv.querySelector('span').innerHTML = `<a href="http://dimond.top:${{port}}" target="_blank" style="color:inherit;text-decoration:underline;" onclick="event.stopPropagation()">running</a>`;
            }}
          }} else {{
            // 更新状态和状态灯
            const st = card.querySelector('.meta[data-status]') || card.querySelector('.meta.status-running, .meta.status-other');
            if (st) {{
               st.className = `meta status-${{item.status === 'running' ? 'running' : 'other'}}`;
               st.dataset.status = item.status;
               st.dataset.port = item.host_port;
               const stSpan = st.querySelector('span');
               if (stSpan) {{
                 if (item.status === 'running') {{
                   stSpan.innerHTML = `<a href="http://dimond.top:${{item.host_port}}" target="_blank" style="color:inherit;text-decoration:underline;" onclick="event.stopPropagation()">running</a>`;
                 }} else {{
                   stSpan.textContent = item.status;
                 }}
               }}
            }}
            // 金额位：卡死/超限时替换成红色提示
            const costSlot = card.querySelector('.cost-slot');
            if (costSlot) costSlot.innerHTML = badgeHtml(item);
            // 状态灯：折叠卡片同步；卡死/超限时展开卡也强制同步（要亮红灯）
            const isCollapsed = card.classList.contains("collapsed");
            if (isCollapsed || item.state === 'stuck' || item.state === 'limit' || item.state === 'timeout') {{
              const light = card.querySelector('.status-light');
              if (light) {{
                const newState = item.state || 'idle';
                if (!light.classList.contains(newState)) {{
                  light.className = 'status-light ' + newState;
                }}
              }}
            }}
            // 闪烁同步服务器状态（所有卡片都同步，展开卡也能看到 thinking→done 变化）
            if (item.state === 'done') {{
              card.classList.add("blink-card");
            }} else {{
              card.classList.remove("blink-card");
            }}
            // 注册状态由容器自己异步提交到 Hub → 轮询里同步按钮（否则按钮状态会滞后）
            const regBtn = card.querySelector('.register-btn');
            if (regBtn) {{
              const want = item.registered ? '1' : '0';
              if (regBtn.dataset.registered !== want) {{
                regBtn.dataset.registered = want;
                regBtn.textContent = item.registered ? '已注册' : '注册';
              }}
            }}
            if (!window.cardStates || !window.cardStates[item.container_name]) {{
               const logBox = card.querySelector('pre');
               if (logBox) logBox.textContent = item.logs || "";
            }}
          }}
        }}
        
        // 移除已经不存在的容器
        for (const name of existingNames) {{
           if (!newNames.has(name)) {{
              const card = document.querySelector(`.card[data-name="${{name}}"]`);
              if (card) card.remove();
           }}
        }}
      }}

      createBtn.onclick = async () => {{
        await openParams(null);
      }};

      // 思考程度：高 / 中 / 低（写配置，不重启；卡片重启后生效）
      const thinkingSel = document.getElementById("thinkingLevel");
      const thinkingHint = document.getElementById("thinkingHint");
      async function loadThinkingLevel() {{
        try {{
          const res = await fetch("/api/thinking-level", {{ cache: "no-store" }});
          const d = await res.json();
          thinkingSel.value = d.level || "high";
          const pending = d.pending || [];
          if (pending.length) {{
            thinkingHint.textContent = pending.length + " 张卡待重启";
            thinkingHint.title = "重启这些卡片后换档：" + pending.join("、");
          }} else {{
            thinkingHint.textContent = "已生效";
            thinkingHint.title = "所有运行中的卡片都已使用该档位";
          }}
        }} catch (err) {{
          thinkingHint.textContent = "读取失败";
        }}
      }}
      thinkingSel.addEventListener("change", async () => {{
        thinkingHint.textContent = "保存中...";
        try {{
          const res = await fetch("/api/thinking-level", {{
            method: "PUT",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ level: thinkingSel.value }})
          }});
          const d = await res.json();
          if (!res.ok) throw new Error(d.error || "保存失败");
          thinkingHint.textContent = "已保存，重启卡片后生效";
          thinkingHint.title = d.note || "";
        }} catch (err) {{
          thinkingHint.textContent = "保存失败";
        }}
        loadThinkingLevel();
      }});

      (async () => {{
        await loadTypes();
        await loadThinkingLevel();
        await loadGatewayProfiles();
        try {{
          const res = await fetch("/api/config/profiles", {{ cache: "no-store" }});
          profileData = await res.json();
        }} catch(err) {{}}
        await refreshCards();
        setInterval(refreshCards, {poll_ms});
        
        
        let tabIndex = 0;
        // 「刷新日志」按钮用 #card=<name> 记名：刷新后自动展开（并滚动到）那张卡片
        (function expandCardFromHash() {{
          const m = /(?:^|[#&])card=([^&]+)/.exec(location.hash || "");
          if (!m) return;
          let want = "";
          try {{ want = decodeURIComponent(m[1]); }} catch (err) {{ want = m[1]; }}
          const target = document.querySelector(`.card[data-name="${{want}}"]`);
          if (!target) return;
          document.querySelectorAll('.card[data-name]').forEach((c) => {{
            if (c !== target) {{
              c.classList.add('collapsed');
              const b = c.querySelector('.collapse-btn');
              if (b) b.textContent = '▶';
            }}
          }});
          handleCardExpand(target);
          const msgInput = target.querySelector('.cmd-input');
          if (msgInput) msgInput.focus();
          target.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
        }})();
        document.addEventListener('keydown', (e) => {{
          if (e.key === 'Tab') {{
            e.preventDefault();
            const cardEls = Array.from(document.querySelectorAll('.card[data-name]'));
            if (!cardEls.length) return;
            
            const nextIndex = (tabIndex + 1) % cardEls.length;
            
            cardEls.forEach((card, i) => {{
              if (i !== nextIndex) {{
                card.classList.add('collapsed');
                const btn = card.querySelector('.collapse-btn');
                if (btn) btn.textContent = '▶';
              }}
            }});
            
            tabIndex = nextIndex;
            handleCardExpand(cardEls[tabIndex]);
            
            setTimeout(() => {{
              const msgInput = cardEls[tabIndex].querySelector('.cmd-input');
              if (msgInput) {{
                msgInput.focus();
                msgInput.scrollIntoView({{ behavior: 'smooth', block: 'center' }});
              }}
            }}, 100);
          }}
        }});
        document.addEventListener('click', (e) => {{
          const card = e.target.closest('.card[data-name]');
          if (!card) return;
          const cardEls = Array.from(document.querySelectorAll('.card[data-name]'));
          const clickedIndex = cardEls.indexOf(card);
          if (clickedIndex < 0) return;
          tabIndex = clickedIndex;
          cardEls.forEach((c, i) => {{
            if (i !== clickedIndex) {{
              c.classList.add('collapsed');
              const btn = c.querySelector('.collapse-btn');
              if (btn) btn.textContent = '▶';
            }}
          }});
          handleCardExpand(card);
        }});
      }})();

      // ---- 「任务」按钮：实时编辑 claudeagent.md（本卡片自己的注入文件）----
      const taskModal = document.getElementById("task-modal");
      const taskTitle = document.getElementById("task-title");
      const taskText = document.getElementById("task-text");
      const taskStatus = document.getElementById("task-status");
      let taskName = "";
      let taskTimer = null;

      async function openTaskModal(name) {{
        taskName = name;
        taskTitle.textContent = "任务 · claudeagent.md — " + name;
        taskStatus.textContent = "加载中...";
        taskModal.style.display = "flex";
        taskText.value = "";
        try {{
          const r = await fetch(`/api/agents/${{encodeURIComponent(name)}}/claudeagent`, {{ cache: "no-store" }});
          const d = await r.json();
          if (!r.ok) {{ taskStatus.textContent = "ERROR: " + (d.error || r.status); return; }}
          taskText.value = d.content || "";
          taskStatus.textContent = taskText.value
            ? ("已加载 " + taskText.value.length + " 字符 · 保存后每次 Claude 调用都会带上它")
            : "（空）写这张卡片自己的核心目标/职责/对外接口；留空则不注入";
          taskText.focus();
        }} catch (e) {{ taskStatus.textContent = "ERROR: " + e; }}
      }}

      async function saveTask() {{
        if (!taskName) return;
        try {{
          const r = await fetch(`/api/agents/${{encodeURIComponent(taskName)}}/claudeagent`, {{
            method: "PUT",
            headers: {{ "Content-Type": "application/json" }},
            body: JSON.stringify({{ content: taskText.value }}),
          }});
          const d = await r.json();
          if (!r.ok) {{ taskStatus.textContent = "ERROR: " + (d.error || r.status); return; }}
          taskStatus.textContent = "已保存 " + d.bytes + " 字节 · " + new Date().toLocaleTimeString()
            + " · 下次 Claude 调用即生效";
        }} catch (e) {{ taskStatus.textContent = "ERROR: " + e; }}
      }}

      function closeTaskModal() {{
        taskModal.style.display = "none";
        taskName = "";
      }}

      document.getElementById("task-save").onclick = saveTask;
      document.getElementById("task-close").onclick = closeTaskModal;
      taskModal.addEventListener("click", (e) => {{ if (e.target === taskModal) closeTaskModal(); }});
      taskText.addEventListener("input", () => {{
        taskStatus.textContent = "编辑中…（停笔 1.5 秒自动保存）";
        if (taskTimer) clearTimeout(taskTimer);
        taskTimer = setTimeout(saveTask, 1500);
      }});
      document.addEventListener("keydown", (e) => {{
        if (taskModal.style.display !== "flex") return;
        if (e.key === "Escape") closeTaskModal();
        if ((e.ctrlKey || e.metaKey) && (e.key === "s" || e.key === "S")) {{ e.preventDefault(); saveTask(); }}
      }});
    </script>
  </body>
</html>"""
        return make_response(html)

    # 启动邮件回复监控后台线程
    monitor_thread = threading.Thread(target=_email_monitor_loop, daemon=True)
    monitor_thread.start()

    # 今日花费刷新线程：每 5 分钟扫一遍各卡片今天的 usage（不占 /api/agents 请求路径）
    def _usage_refresh_loop():
        while True:
            try:
                for c in display_containers():
                    if getattr(c, "status", "") != "running":
                        continue
                    data = scan_card_usage(c, agent_type_of(c))
                    if data is None:
                        continue
                    data["updated_at"] = time.time()
                    with _USAGE_LOCK:
                        _USAGE_CACHE[c.name] = data
            except Exception as e:
                log.warning(f"[usage] refresh failed: {e}")
            time.sleep(USAGE_REFRESH_SECONDS)

    usage_thread = threading.Thread(target=_usage_refresh_loop, daemon=True)
    usage_thread.start()

    # 启动时对账 frpc 规则（只补不删，避免误删面板自身的 mac19080）
    threading.Thread(target=frpc_reconcile, args=('startup',), daemon=True).start()

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
