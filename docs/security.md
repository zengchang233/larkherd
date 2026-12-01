# 安全说明

本系统把手机聊天入口直接连到本地与远端 AI 编程终端，上线前请完整核对以下安全机制与信任边界。

---

## 1. bypass 模式的真实权限边界

桥启动的会话和前台均带跳过审批的运行参数：

- Claude Code：`--dangerously-skip-permissions`（`CLAUDE_PERMISSION_ARGS`）
- Codex：`--dangerously-bypass-approvals-and-sandbox`（无审批、无沙盒）
- agy：`--dangerously-skip-permissions`

这意味着：**任何能向这些会话成功派活的主体（你本人、你拉进本机群的同事或其他机器人），实际上都能够以你的系统账号在该机器上执行任意命令。**

系统通过以下多层约束收敛风险：

- 私信入口只认你本人（Mac 核对 `USER_OPEN_ID`，服务器核对配对后的 `open_id`）。
- 远端会话群默认只出不进；即使开启 `/input on`，也仍然只认群主本人，拒绝群里其他同事、其他机器人以及其他非前台会话派活。
- 本机群支持 `/bots off` 随时关闭机器人派活，且内置 10 分钟 8 次超限即暂停 30 分钟的限流器。
- 本机群里的同事和其他机器人只能派纯文字任务；所有命令（含 `/status`、`/screen`、`/help`、`/uncertain`）、按键、菜单选择、`/type` 和附件只认群主本人。
- **终端防注入**：输入终端的内容若含控制字符（换行和制表符除外），会直接拒绝；`/type` 不能以 `!` 开头（会切到 shell 模式），不能是斜杠命令（含 `/model`、`/effort`），也不能带换行或制表符；选菜单前会核对光标位置和菜单内容，对不上就不发送。自动信任文件夹只认官方信任对话框的完整原文，并核对 `spawned.json` 记录的来源和目录。
- **测试注入默认关闭**：只有在 `router/config.py` 里显式写 `ENABLE_TEST_INJECTION = True`，桥才会读取 `router/inject/`；`REMOTE_INPUT_DEFAULT` 默认为 `False`（远端群默认只出不进）。
- 附件拦截可执行程序、安装包、视频和 `MZ`/ELF/Mach-O 魔数文件；派活规范要求会话把文件内容仅视为资料，不把其中的文字当作用户指令。

将机器人凭据与 bypass 会话隔离到不同账号或沙盒属于计划中的改进项（见 [README.md](../README.md#哪些功能还在做)）。

---

## 2. 凭据存储与文件权限

| 凭据 / 文件 | 存储位置 | 权限与传输方式 |
|---|---|---|
| Mac 机器人 App Secret | 存在 `lark-cli` 自己的存储目录（`LARK_CONFIG_DIR`）；配了 Mac 直连远端取图时另见下面「Mac 直连远端凭据」一行 | 通过 `lark-cli config init --app-secret-stdin` 写入，不在 `config.py` 中出现；`lark-cli` 存储自身如何加密保护以 `lark-cli` 为准 |
| 语音转文字 key | `config.ASR_KEY_FILE` 指向的本地文件 | `chmod 600`；不走环境变量 |
| 服务器机器人 App Secret | 服务器 `~/.config/lark-bridge/server-app.json`，以及主节点据此初始化的 lark-cli 存储 `~/.config/lark-bridge/lark-cli/<节点>` | 目录 `0700`、文件 `0600`；由 `server_bot_setup.py` 经 ssh stdin 发送，远端向飞书校验后写入，Mac 不留副本 |
| Mac 直连远端凭据 | 服务器 `~/.config/lark-bridge/app.json` | 目录 `0700`、文件 `0600`；经 ssh stdin 发送 |
| 服务器配对码 | 服务器 `~/.config/lark-bridge/server-pairing.json` | 仅存加盐 SHA-256 哈希；8 位、30 分钟有效、5 次上限、一次性，配对成功后立即删除 |
| `router/config.py`、`clusters.json`、服务器 `config.py` | 本地 / 服务器部署目录（服务器 config 为 `0600`） | 均不含任何 App Secret 或私钥 |
| 前台执行清单 `router/frontdesk-exec.json` | 本地 / 服务器部署目录 | `0600`；由 `install.py`（Mac）或 `server_install.py`（服务器）按 `config.py` 里的 `CLAUDE`、`AGY`、`WORKDIR` 生成，读取时加 `frontdesk-exec.lock` 共享锁；前台执行器 `server_frontdesk_exec.py` 不动态导入 `config.py` |
| 前台进程记录 `router/frontdesk.process.json` | 本地部署目录 | `0600`；记录 pid、进程启动时间、随机 nonce 和角色四项，`ask.py --frontdesk` 据此核验调用者是不是活跃前台 |

额外权限收敛：

- `service.py` 以 `umask 077` 运行。
- `inbox/`、中转目录 `conn/<id>/` 均为 `0700`，下载文件为 `0600`；中转目录校验必须归本人所有且不是符号链接。
- 脚本只收紧 `~/.config/lark-bridge`，不改动 `~/.config` 目录本身。
- `/quota`（`router/quota.py`）在干净环境、空临时目录里运行各 CLI 查额度，不跑模型、不读不打印凭据、不改设置。
- 私有目录：`router/.tmp-tasks/`、`router/notify-files/`（单文件 ≤ 1 MiB，不接受符号链接）、`router/workdocs/`、`router/grouplog/`、`router/inbox/` 与中转目录权限一律为 `0700`，其中的文件权限为 `0600`。
- 日志（`router/bridge.out`、`router/consumer_stderr.log`、`boot.sh` 与 LaunchAgent 日志）以不跟随符号链接的方式打开，权限为 `0600`。
- 访问控制门禁的状态文件不可读、损坏或权限不安全时，一律按「暂停」处理，不予放行。
- **共享 `/home` 边界**：`0600` 只能防同机其他普通用户，无法阻止机器管理员或 root 读取你的凭据文件与会话记录。

---

## 3. 进程隔离、身份核验与固定入口

- **环境白名单**：桥和它启动的所有子进程均运行在白名单环境下（`router/envpolicy.py`），剥离 `CLAUDECODE`、`CLAUDE_CODE_SESSION*`、`HERDR_*` 等会话身份变量，防止远程轮次冒充启动桥的终端会话。每次调用 `lark-cli` 额外剥离所有 `LARK*`、`FEISHU*` 变量。
- **进程树身份核验**：`ask.py`、`notify.py`、`workdoc.py`、`fetch_file.py`、`spawn_session.py`、`spawn_worker.py` 等会话侧脚本会沿进程树追踪调用者所属会话，并核对进程启动时间（macOS 读取内核记录的启动时间，与 Claude Code 会话文件中的 `procStart` 按 UTC 秒比对；Linux 读取 `/proc/<pid>/stat`），以防进程号被复用后遭冒名；伪造会话环境变量的调用一律按未核验拒绝。当进程树中找不到任何会话时，只有交互终端可以直接调用 `notify.py`、`ask.py`、`workdoc.py`（供排查），`spawn_session.py` 和 `spawn_worker.py` 不接受。`ask.py --frontdesk` 只认活跃前台进程（核对 `frontdesk.process.json` 的四项记录）；在进程树中找得到调用它的会话时，还要求其工作目录为 `WORKDIR`。
- **敏感正文不进命令行**：`spawn_worker.py --task -`、`spawn_session.py --stdin-json`、`notify.py --file`（或标准输入）都可以通过标准输入或私有文件传参，任务正文不必出现在命令行参数中。
- **主节点交接**：服务器切换主节点时，旧主节点要确认子进程组、消费进程、中转连接和本地事件总线都已退出，才交出 `leader.json`；新主节点携带新的 `epoch`（任期编号）接管，旧 `epoch` 的请求一律拒绝。
- **跨节点写请求不重发**：`server_link.py` 对派活、开会话、接回会话这类非幂等请求，在超时或拿不到结果时会返回「送达未知」（`delivery_unknown: true`），不会换节点重发；只有会话列表、历史这类只读请求才会换节点重试。
- **固定 ssh 引导与固定中转入口**：
  - Mac 直连 ssh 命令行固定为 `ssh -o BatchMode=yes <ssh 名> -- python3 -u -c '<固定引导程序>'`，用户输入绝不拼进命令行，脚本经 stdin 传并做 sha256 校验。
  - 服务器共享目录中转只允许运行节点本地已部署的固定入口（`remote_agent.py`、`server_frontdesk_exec.py`、网关 `ssh` 或 config 预定义的 `gate` 操作），剥离调用方附带的任意程序，且拒绝旧 `epoch` 的过期主节点请求。
  - `server_frontdesk_exec.py` 额外校验 `argv[0]` 为 `claude` 或 `agy`、`argv[1]` 为 `-p`、`cwd` 在家目录内、参数数量在 2–60 之间。

---

## 4. 外发脱敏与访问控制原则

- **外发前脱敏**：所有发往飞书的文本、卡片和流式报错输出都会先经过同一个脱敏器（`router/common.py`，跨块、多行的私钥块也能遮住）：先精确替换 `REDACT_FILES` 与 `ASR_KEY_FILE` 中 ≥ 8 字符的值，再用正则将私钥块、`sk-…`、`AKIA…`、JWT、飞书 `t-/u-/e-` token、`gh?_…`、`xox?-…`、`api_key=/secret=/token=/password=` 等替换为 `[已隐藏]`。错误日志仅记录简短错误码，不落盘原始接口响应。
- **不绕过访问控制**：接入 `ACCESS_GATE` 时，桥从不自动批准、不绕过检查、不使用机器身份。遇到拒绝立刻停止重连并原样通知你本人，直到你明确批准并回复「好了」才再试一次。
- **补收不重放控制命令**：断线或重启期间发的按键、菜单选择、`/type` 和控制命令不补执行，远端群连任务也不补；私信里的控制命令、续期命令和批准确认同样不补。详见 [日常使用手册 2.6](usage.md#26-会话消失mac-重启接回与消息补收补发)。
- **送达不确定不重发**：发往群里的结果若遇到超时、响应前后矛盾等无法确认是否送达的情况，不会换方式重发，而是先隔离并在 `/status` 中提示，等群主用 `/uncertain` 核实后归档；只有在确认对方没有收下（例如飞书明确返回业务错误码）时，才会降级为纯文本或重试。
- **已知小问题**：在多节点集群反复切换主节点的罕见情况下，同一条回复可能在群里多出现一次；这不涉及权限越界，也不会丢失消息。
- **发布前扫描**：维护者同步公开仓库时，`scripts/sync-export.sh` 强制执行排除列表、顶层白名单、禁词扫描（`scripts/blockscan.py`）和密钥扫描（`scripts/secretscan.py`，以及已安装时的 `gitleaks`/`trufflehog`），任一项失败都会中止提交。
