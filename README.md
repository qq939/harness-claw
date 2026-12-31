# HARNESS · 容器卡片控制平面

把每张「容器卡片」当成一个独立的小项目来跑：一个 Docker 容器 + 一个 Claude Code 代理 + 一个面板入口。
面板负责建卡、切模型、下发指令、看日志、看花费；卡片负责真正干活。

- 面板：<http://dimond.top:19080/>
- 容器内固定端口 **8082**（卡片自己的 web app / `/ask/claude`）
- 卡片端口从 **19081** 递增，容器名格式 `<端口>-<名字>`，例如 `19091-picturetext`
- 远端域名 `hermit.dimond.top` / `dimond.top` 指向同一台机器（frp 内网穿透）

---

## 一、30 秒跑起来

```bash
git clone https://github.com/qq939/harness-claw.git
cd harness-claw

# 1) 写配置（见第二节）：至少要有 config/claude/config.json + settings.json
cp config/claude/examples/config.json.bak      config/claude/config.json
cp config/claude/examples/settings.json.bak    config/claude/settings.json
# 编辑上面的文件，把 ANTHROPIC_AUTH_TOKEN 换成你自己的 key

# 2) 起控制平面
docker compose -f docker-compose.yml up -d control-19080

# 3) 打开面板建卡
#    http://localhost:19080/
```

Windows 下用 `.\docker-compose.ps1 up -d control-19080`（脚本会把 `PWD` 设成自身目录再调 compose，
避免相对挂载路径解析错）。

---

## 二、怎么配配置文件（重点）

所有跟模型、端点、密钥有关的配置都在 **`config/claude/`** 下，一套配置 = **两个文件**：

| 文件 | 作用 | 关键字段 |
|------|------|----------|
| `settings.json` | 注入到容器进程的环境变量（决定 Claude Code 连谁、用什么模型） | `env.ANTHROPIC_BASE_URL`、`env.ANTHROPIC_MODEL`、`env.ANTHROPIC_AUTH_TOKEN`、`env.CLAUDE_CODE_EFFORT_LEVEL` |
| `config.json` | Claude Code 自己的 provider 定义（决定「模型名 → 端点」的映射与展示名） | `claude.providers.<id>.settingsConfig.env.*` |

### 2.1 现成的模板

`config/claude/examples/` 里放的是**脱敏后的 `.bak` 模板**（key 是假的），可以直接复制改名：

```
config.json.bak                        ← 默认配置（DeepSeek Flash）
config.json.deepseek.bak
config.json.deepseek-flash.bak
config.json.localqwen.bak              ← 本地 llama.cpp（http://host.docker.internal:8000）
config.json.minimax.bak
config.json.minimax-m2.7-highspeed.bak
config.json.webqwen.bak
settings.json.bak
settings.json.<profile>.bak            ← 与上面一一对应
```

复制方式（例：加一个新模型 `my-model`）：

```bash
cp config/claude/examples/config.json.my-model.bak  config/claude/config.json.my-model
cp config/claude/examples/settings.json.my-model.bak config/claude/settings.json.my-model
```

> **注意**：`.bak` 文件不会被平台加载，平台只读 `config.json*` / `settings.json*`（无后缀，或 `.deepseek` 等 profile 后缀）。
> 把 `.bak` 改名成正式文件才是生效路径。

### 2.2 一个 provider 长什么样

`config.json` 里 `claude.providers` 的每一项就是一个「模型档位」：

```json
{
  "claude": {
    "providers": {
      "7ba4c425-...": {
        "name": "DeepSeek-V4.1-Flash",
        "settingsConfig": {
          "env": {
            "ANTHROPIC_AUTH_TOKEN": "sk-你的key",
            "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
            "ANTHROPIC_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_SONNET_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "deepseek-flash",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL": "deepseek-flash"
          }
        },
        "websiteUrl": "https://platform.deepseek.com",
        "category": "cn_official"
      }
    }
  }
}
```

必填三件套：

1. `ANTHROPIC_BASE_URL` —— 端点（Anthropic 兼容格式）
   - DeepSeek：`https://api.deepseek.com/anthropic`
   - MiniMax：`https://api.minimax.cn/anthropic`
   - 本地 llama.cpp：`http://host.docker.internal:8000`（卡片里用 `host.docker.internal` 指宿主机）
2. `ANTHROPIC_MODEL` —— 模型 id（服务端真实模型名）
3. `ANTHROPIC_AUTH_TOKEN` —— 你的 key

另外三个 `ANTHROPIC_DEFAULT_*_MODEL` 是给 Claude Code 的「子模型别名」，一般和主模型填同一个即可
（否则 Claude Code 内部会拿别名去请求服务端不存在的模型）。

### 2.3 `settings.json` 里能调什么

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://api.deepseek.com/anthropic",
    "ANTHROPIC_MODEL": "deepseek-flash",
    "ANTHROPIC_AUTH_TOKEN": "sk-你的key",
    "API_TIMEOUT_MS": "3000000",
    "CLAUDE_CODE_EFFORT_LEVEL": "high",          // low | medium | high（思考档位）
    "CLAUDE_CODE_TRUST_ALL": "true",
    "CLAUDE_CODE_SKIP_ONBOARDING": "true",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"
  },
  "permissions": { "defaultMode": "bypassPermissions" },
  "systemPrompts": { "override": "本项目非回合对话模式……" }
}
```

| 键 | 说明 |
|----|------|
| `ANTHROPIC_*` | 见上 |
| `CLAUDE_CODE_EFFORT_LEVEL` | 思考档位 `low` / `medium` / `high`。**必须是单数**，写成 `..._LEVELS`（复数）CLI 不认 |
| `API_TIMEOUT_MS` | 请求超时（毫秒），长任务建议调大 |
| `CLAUDE_CODE_TRUST_ALL` / `SKIP_ONBOARDING` | 免掉交互式引导 |
| `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC` | 关掉遥测类请求 |
| `systemPrompts.override` | 覆盖系统提示词（平台级，注入每张卡） |

### 2.4 profile（多模型切换）

后缀就是 profile 名：

```
config.json.deepseek-flash   +  settings.json.deepseek-flash   → profile "deepseek-flash"
config.json.minimax          +  settings.json.minimax          → profile "minimax"
```

面板卡片上的「切换模型」按钮会把你选中的 profile 这一对文件写进容器，然后**重启卡片**生效。
新增一个 profile 就是在 `config/claude/` 下加一对同名文件即可。

### 2.5 改完怎么生效

- **新建卡片**：直接生效。
- **已有卡片**：改 `config.json*` / `settings.json*` 后需要**重建**卡片（面板「重建」按钮）。
  原因：容器进程环境变量是**创建时**注入的，`docker restart` 不会重新注入。
- 面板右上角的「思考 高/中/低」也是同一套机制：写配置 → 卡片重启后生效。

### 2.6 harness-llm-gateway 出口 profile（含 hy4）

卡片不持 key：卡片里的 `ANTHROPIC_BASE_URL` 指向 `http://harness-llm-gateway:8080`，
`ANTHROPIC_AUTH_TOKEN=agent`（假 token，只是网关的入口口令），真实 key 只在网关容器里。

- 容器 `harness-llm-gateway`（compose 服务 `llm-gateway`）：只在 docker 内网可达，不发布端口。
- 配置 `config/llm-gateway/providers.json`（宿主挂载进 `/config`，被 `.gitignore` 忽略，**不要提交**）。
  **改完不用重启**：网关每次请求都重读该文件。
- 查看/切换出口（面板 HARNESS 菜单调的就是这几个接口）：
  `GET /health`、`GET /admin/profiles?token=agent`、`POST /admin/profile {"profile":"hy4"}`
- 切换**立即生效且所有卡片跟随**；卡片请求里带的 model 会被改写成当前 profile 的 `model`。

profile 字段（`api_key` 是真 key 或假 token，本表不写值）：

| profile | base_url | model | 鉴权字段 |
|---|---|---|---|
| deepseek | https://api.deepseek.com/anthropic | deepseek-v4-flash | api_key |
| deepseek-flash / default | https://api.deepseek.com/anthropic | deepseek-flash | api_key |
| localqwen | http://host.docker.internal:8000 | qwen3.8-27b | api_key |
| minimax / minimax-m2.7-highspeed / minimax-m3.1-flash | https://api.minimax.cn/anthropic | MiniMax-M3 / MiniMax-M2.7-highspeed / MiniMax-M3.1-Flash | api_key |
| webqwen | http://dimond.top:21234 | qwen/qwen3.8-27b | api_key |
| gemini | https://generativelanguage.googleapis.com/v1beta/openai | gemini-omni-1.2-flash | api_key |
| hy4 | http://19117-hy4-reverse-proxy:8082 | hy4flash-free | api_key = `agent`（即 19117 的 caller token） |

`hy4` 接的是卡片 `19117-hy4-reverse-proxy`（WorkBuddy Flash 反代），注意：

- 上游真 token（WorkBuddy 登录态 JWT）只在 19117 卡片内的 `proxy/config.json`（卡片仓库 `.gitignore`），
  网关 profile 里只放假 token `agent`，仓库里不出现任何真 key。
- 19117 反代已实现 Anthropic Messages 完整转换：请求侧转发 `tools` / `tool_choice` / `system` /
  `image` / `tool_result`；上游 `tool_choice` 只接受字符串（`auto` / `none` / `required`），
  客户端传对象形式会自动降级；响应侧 SSE 事件顺序完整：
  `message_start → content_block_start → content_block_delta* → content_block_stop → message_delta → message_stop`。
- 工具调用输出 `tool_use` 块 + `input_json_delta`，结束时 `stop_reason=tool_use`；
  非流式 `POST /v1/messages` 同样返回完整 `content` 块（text / thinking / tool_use）。
- `reasoning_content` 默认不拼进 `content`；需要思考块时请求带 `thinking:{"type":"enabled"}`，
  或在 19117 面板打开 `include_thinking`。
- **上游渠道校验（11128）**：WorkBuddy 模型服务端会把 Claude Code 请求里出现的
  `github.com/anthropics/claude-code`、`claude.com/claude-code` 判定为"非官方渠道"并返回
  `code=11128 Illegal API invocation from an unapproved channel`。19117 默认把这些链接换成
  中性链接（`strip_claude_code_identity`，默认 true；在 `proxy/config.json` 设 false 可关闭）。
  实测：同一份完整 system + 17 个 tools + `max_tokens=21333`，只替换该链接即从 400 变 200。
- **工具配对（11148）**：Anthropic 的 `tool_result` 落在 user 消息里，转换时若先塞一个空的
  user 再塞 `tool`，上游会报 `code=11148 tool calls and tool results do not match`；
  19117 已改为先 `tool` 后正文，空正文不产生空 user 消息。

- **模型 ID 固定为 `hy4flash-free`**：对外只暴露这一个 ID，真正打到哪个模型由 19117 面板
  「供应商」页点选决定（Hy4 / MiniMax-M4 / GLM-5.4 / DeepSeek-V4.1 / Kimi-K3 等 25 个可选）。
  `GET /v1/models` 也只返回这一条（附 `actual_model` 说明当前实际模型）；
  请求带其它不认识的 model（如 Claude Code 固定发的 `claude-sonnet-4-5`）同样回退到面板选中的模型。
  在面板换模型不影响任何已接入客户端，下次请求即生效。

直接接入（不走网关）时统一用：

```
Base URL   http://dimond.top:19117
OpenAI     POST /v1/chat/completions
Anthropic  POST /v1/messages
模型 ID    hy4flash-free（固定；实际模型在 19117 面板选）
调用 token agent（x-api-key / Bearer / ?token）
实时指标   GET  /api/events (SSE)
```

注意：经 `harness-llm-gateway` 时，网关会把请求里的 `model` 改写成当前 profile 的 `model`，
绕过了 19117 的别名转接；这是网关层的既有行为。

结论：hy4 可以作为卡片的 Claude Code 出口（模型由 19117 面板统一决定）；实际工具调用效果取决于
所选模型自身能力。上游 WorkBuddy token 约 30 天过期，到期需在 19117 面板重新抓取。

> 2026-12-07 实测：`19088-test` 里 `claude -p`（Claude Code 2.0.69）经网关 `profile=hy4` 已能
> 正常走通——纯问答返回「收到」，带 `--allowedTools Bash` 的任务实际执行了 Bash 并列出了目录文件。
> 此前 100% 复现的 11128 / 11148 不再出现。

### 2.7 安全提醒

- `config/claude/config.json*` 与 `settings.json*` **已被 `.gitignore` 忽略**，不要把带真 key 的文件提交到仓库。
- 仓库里只提供 `config/claude/examples/*.bak`（key 是假的）作为模板。
- key 一旦进过公开仓库的历史，**删除文件不等于失效**，必须去控制台吊销并换新 key。

---

## 三、目录结构

```
control/app.py            面板（Flask）：建卡/切模型/下发指令/日志/花费/思考档位
config/rules/             平台级注入：CLAUDE.md（约定）、systemreadme.md（项目说明）、run_claude.js（唯一调用入口）
config/claude/            模型配置（settings.json / config.json + examples 模板）
agents/claude/            卡片镜像（sshd + Claude Code + watchdog）
agents/ssh-gateway/       网页版 SSH 网关
tools/                    挂进每张卡片的工具（hub / email / obs / github / localqwen …）
tools/nas/                绿联 NAS（192.168.0.201 / .202）上的 OCS + SSH 运维容器 + frp 部署脚本与踩坑记录
tools/ocs-app/            安卓 App（WebView 壳，无地址栏；接收分享后批量上传到 OCS）
workspaces/<卡片名>/       卡片工作目录（宿主机挂载，重建不丢）
logs/<卡片名>/             卡片日志
test_*.py                 端到端校验脚本（直接 `py -3 test_xxx.py` 跑）
```

## 四、常用命令

```bash
# 起 / 更新控制平面
docker compose -f docker-compose.yml build control-19080
docker compose -f docker-compose.yml up -d control-19080

# 看某张卡的状态与今天花了多少钱
curl -s http://localhost:19080/api/agents | python -m json.tool | head -40

# 跑全部自检
for f in test_*.py; do echo "== $f"; py -3 "$f"; done
```

## 五、约定

- **建卡必须同时具备 webapp（人用的页面）和 api（程序调用的接口）**，缺一不算完成：
  `GET /` 是能操作的 HTML 页面，`GET /api/...` 是结构化 JSON 接口，页面按钮直接调同一套 api；
  `GET /health` 返回 `{"ok": true}`；写操作带 token（默认 `agent`）。
- 远程仓库名必须以 `harness` 开头（`harness-xxx`）。
- 每张卡片的项目目录必须是 git 仓库，每次对话后提交。
- 每张卡片的对外能力注册到 **19081 Hub**，供别的卡片调用。
- 卡片对外接口统一走 `http://dimond.top:<卡片端口>`。

## 五·补、Agent 超时与「两种死法」

单轮对话上限由 `config/rules/run_claude.js` 的 `CLAUDE_TIMEOUT_HOURS`（默认 **48**）决定；
改完把新文件拷进各卡 `project/` 下一条消息即生效，不用重启。

杀进程有三种，日志里能分开：

| 日志 | 含义 | 判据 |
|---|---|---|
| `[TIMEOUT] Claude process killed after Nh（已运行 Xs…)` | 超时杀 | X ≈ N 小时 |
| `[OOM] … cgroup oom_kill a->b` | 容器内存超限 | b > a（卡片设了 `--memory` 才会） |
| `[KILLED] … cgroup oom_kill 没变` | 非容器 OOM | 多半是宿主机（Docker VM）内存不足被内核杀，或外部 kill -9 |
| 光秃秃一行 `Killed` | 通常是 **agent 自己跑的 bash 命令**被工具超时 SIGKILL，`bash` 打印的 | 不是 agent 进程死 |
| `[STUCK] 已 N 分钟没有输出…仅标记卡死、不杀进程` | **卡死**：连续 `CLAUDE_IDLE_MARK_MINUTES`（默认 60）没有输出 | 面板金额处显示「卡死」+ 红灯，**进程不杀** |

`run_claude.js` 每轮都会写 `logs/agent_state.json`（running / stuck / timeout / oom / killed / done），
面板据此显示状态；**卡死**和**超限**都会让卡片金额位置变红并亮红灯。

卡死**只标记不杀**（CPU 判据不成立：卡住的进程照样烧 CPU，所以只看“有没有输出”）；
真正终止只有两种：`CLAUDE_TIMEOUT_HOURS`（默认 48h）和 `CARD_DAILY_LIMIT`（默认 10 元/天）。
某个卡片确实想“卡死就杀”，给它设 `CLAUDE_IDLE_KILL_MINUTES`（默认 0 = 不杀）。

**熔断**：每张卡片每天花费上限 `CARD_DAILY_LIMIT`（默认 10 元）。达到后：
面板金额处显示「今日超限额10元」+ 红灯，`POST /api/agents/<卡>/send-message` 直接 403（次日 00:00 自动恢复）。

一键判定：`py -3 tools/diag/kill_reason.py 19109`（查容器 cgroup `oom_kill`、`docker inspect`、
日志取证，并列出卡片 app 自带的强杀点）。

**注意**：卡片自己的 web app 里可能还有更短的上限（例如 `server.js` 里
`setTimeout(() => child.kill('SIGKILL'), 10*60*1000)`）。这种会先于 `run_claude.js` 的 48h 生效，
排查长时间任务被中断时一定要先扫一遍（`kill_reason.py` 会把它们列出来）。


## 六、安全须知（重要）

面板与卡片端口都通过 frp 暴露在公网，**默认没有任何鉴权**。这意味着：

- 面板能读所有卡片日志、能给任意卡片下发指令（等于在卡片里执行命令）。
- 面板的「SSH 终端」(`/ws/ssh?container=<卡片>`) 会用内置的 `agent/agent` 直接登进卡片。
- 网页版 WebShell（19087）同理。

建议：

1. 给面板 / WebShell 加一层 Basic Auth 或反向代理鉴权。
2. 把卡片 sshd 的 `PasswordAuthentication` 关掉，只用公钥（`authorized_keys`）。
3. 定期检查 `docker logs hermit-control-19080` 里的访问记录与卡片里的 `~/.bash_history`。

## 七、宿主机 SSH（给 agent 用）

宿主机 `hermit.dimond.top`（Windows）走已有的 frp SSH 通道，agent 用公钥直连：

| 入口 | 说明 |
| --- | --- |
| `dimond.top:19022` | frp `[ssh]` → `host.docker.internal:22`，**agent 走这个** |
| `127.0.0.1:22` | 本机直连 |

账号 `qq939` / `jiang`，私钥 `~/.ssh/hermit_agent`。授权的两把公钥：

```
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOxkOJyvWXGXoLvyZIxCwB/c/dD6879Cpv7EFl8PI1AU harness-agent@hermit
ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIEiKs4bL6Qxj97ClbAgTAIMGoyUk1rkLFeqv05+oIDeS hatch
```

**Windows 的坑**：账号只要在 Administrators 组，sshd 就**只认**
`%ProgramData%\ssh\administrators_authorized_keys`，会完全忽略 `~/.ssh/authorized_keys`；
而那个文件必须是 SYSTEM + Administrators 独占 ACL，否则 sshd 静默跳过，日志里只表现为
`Permission denied (publickey)`。所以装 key 必须管理员权限：

```powershell
powershell -ExecutionPolicy Bypass -File tools\ssh\install_agent_keys.ps1
```

脚本会自动 UAC 提权、幂等可重跑，`-DryRun` 只打印不改。验证：

```powershell
ssh -i ~/.ssh/hermit_agent -p 19022 jiang@dimond.top "hostname; whoami"
# gpu
# jiang
```

frp 侧规则（`frp/frpc-harness.ini`，改完 `docker restart hermit-frpc`）：

```ini
[ssh]
type = tcp
local_ip = host.docker.internal
local_port = 22
remote_port = 19022
```

> 注：不需要再单开 18022 之类的端口，19022 这一条就是宿主机的 SSH 入口。
> 2026-12-31 起 hermit-claw 只管理 harness 自己的 frpc（`frp/frpc-harness.ini` + compose 容器 `hermit-frpc`，端口 `<20000`）；2xxxx 端口由 harmony 的 `frpc-harmony.ini` / `harmony-frpc` 管理。
## 端口映射（面板「端口」按钮）

每张卡片除了默认的 `8082:<宿主端口>`，还可以加映射（例如把容器内 8080 暴露到宿主机 19112）。

- 点卡片上的「端口」：弹窗列出 `主端口 8082:19xxx`（不可删）和所有附加映射（可逐条删除）
- 输入 `容器端口:宿主机端口` 后点「添加」，再「保存并重建」→ 写 `workspaces/<卡片>/config/port.txt` 并重建容器
- 接口：`GET /api/agents/<name>/ports`（读）、`POST /api/agents/<name>/ports`（`{"ports":["8080:19112"]}`，写 + 重建）
- 要让新端口公网可达，还需在宿主机 `frp/frpc-harness.ini` 加一条 `[harness-19112] → remote_port=19112` 并重启 `hermit-frpc`（2xxxx 端口写到 harmony 的 `frpc-harmony.ini`）
### frp 规则归属（appfrpc.ini）

`frp/frpc-harness.ini` 旁边有一个 `appfrpc.ini`，只记录**段标题**：

```ini
# appfrpc.ini — control 自动维护：下列段由 app 管理，其余段为 frpc-harness.ini 原有
[harness-19080]
[harness-19081]
...
```

- 列在 `appfrpc.ini` 里的段 ← app 创建/管理（命名约定 `[harness-<宿主端口>]`），可增删改
- 不在里面的段（`[common]`、`[ssh]` 等）← frpc-harness.ini 原有，app 只读，删除请求会被拒绝
- 旧命名 `[mac<端口>]` 会在下次同步时自动迁移成 `[harness-<端口>]`
- 查询：`GET /api/frpc/rules` → `{app_managed, external, missing_in_frpc}`
- 写入：原子替换 + 保留 5 份备份；重启后按端口验证 `start proxy success`，未生效自动回滚
