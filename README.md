# larkherd：飞书（Lark）远程指挥 AI 编程会话桥

在手机飞书（Lark）上指挥 Mac 和 Linux 服务器上的 Claude Code、Codex、agy 会话。每个任务会话对应一个飞书私有群，私信机器人则由前台路由把任务派给已有会话或新开会话。

本文面向两类读者：

- 自己动手搭建的同事：先看本文要点，再按需要进入 `docs/` 各篇操作。
- 负责照文档搭建的 coding agent（如 Claude Code）：直接按 [给 agent 的复现清单](docs/agent-checklist.md) 逐项执行，遇到标注「需要人操作」的步骤停下来请人完成。

## 术语与占位符约定

首次出现的术语含义如下：

- **桥（bridge）**：常驻在 Mac 或服务器上的 Python 进程，负责在飞书与终端 AI 会话之间双向转发消息。
- **前台（frontdesk）**：接管私信的无头 AI 会话，负责读取路由规则，把任务派给已有会话或新开会话，简单问题直接回答。
- **会话群**：飞书里与单个 AI 会话一一对应的私有群，你是群主，机器人是管理员。
- **herdr**：多工作区、多标签页的终端会话管理器，桥通过它的命令行发现会话、输入任务和读取屏幕。
- **open_id**：你在某个飞书应用下的用户标识（`ou_` 开头），同一个人在不同应用下不同，不能混用。
- **长连接**：飞书开放平台的事件推送方式，由本机主动连向飞书，不需要公网回调地址。
- **LaunchAgent**：macOS 的用户级后台常驻机制，用户登录后自动拉起进程。
- **ACCESS_GATE**：可选的 SSH 访问控制钩子，用于适配需要本人手动批准的 SSH 代理环境，不配时走普通 ssh。

文档和命令统一使用以下占位符与中性主机名，搭建时替换为你自己的值：

| 占位符 / 名字 | 含义 |
|---|---|
| `<REPO_URL>` | 本仓库的 git 地址 |
| `<CODE_DIR>` | 仓库 clone 到的目录 |
| `<HOME>` | 家目录 |
| `<APP_ID>` / `<APP_SECRET>` | Mac 机器人（第一个飞书应用）的 App ID / App Secret |
| `<SERVER_APP_ID>` | 服务器机器人（第二个飞书应用）的 App ID |
| `<YOUR_OPEN_ID>` | 你在 Mac 机器人应用下的 open_id（`ou_` 开头） |
| `<PROFILE>` | Mac 上 `lark-cli` 的 profile 名（等于 `config.LARK_PROFILE`） |
| `<BOT_NAME>` | 机器人在飞书里显示的名字 |
| `server-a`、`server-b`、`server-c` | 集群 `cluster-a` 的三台登录节点：共用 `/home`，运行服务器桥 |
| `server-d`、`server-e` | 集群 `cluster-b`：服务器桥经网关节点（本文为 `server-a`）通过 ssh 连接 |
| Mac 机器人 / 服务器机器人 | 两个独立的飞书应用 |

## 总体架构与消息流转

整套系统由两个独立的飞书应用驱动：Mac 机器人负责 Mac 本机会话、Mac 前台以及 `groups_by: "mac"` 的远端主机；服务器机器人负责 `groups_by: "server"` 的集群主机。

必须使用两个独立应用。飞书长连接采用集群模式而不广播，同一个应用开两条长连接时，事件只随机投给其中一条，两边都会丢消息。代码在配置凭据、渲染服务器配置和主节点选举时都会拒绝服务器复用 Mac 机器人的 App ID。

```mermaid
flowchart TB
    Phone["手机飞书（Lark）"]

    subgraph Feishu["飞书开放平台（长连接）"]
        MacApp["Mac 机器人（应用 1：#lt;APP_ID#gt;）"]
        SrvApp["服务器机器人（应用 2：#lt;SERVER_APP_ID#gt;）"]
    end

    subgraph Mac["你的 Mac"]
        MacBridge["Mac 桥（router/bridge.py）"]
        MacFD["Mac 前台（Claude / agy，目录 config.WORKDIR）"]
        MacHerdr["专用 herdr 会话（例 lark / 白名单 w1）"]
        MacBridge --> MacFD
        MacBridge <--> MacHerdr
    end

    subgraph ClusterA["集群 cluster-a（共用 /home）"]
        NodeA["server-a（登录节点 / 网关）"]
        NodeB["server-b（登录节点）"]
        NodeC["server-c（登录节点）"]
        Shared["共享目录 ~/.cache/lark-bridge/server/（锁与中转）"]
        SrvFD["服务器前台（FRONTDESK_NODE，默认网关节点）"]
        NodeA <--> Shared
        NodeB <--> Shared
        NodeC <--> Shared
        NodeA --> SrvFD
    end

    subgraph ClusterB["集群 cluster-b"]
        NodeD["server-d（herdr / tmux）"]
        NodeE["server-e（herdr / tmux）"]
    end

    Phone <--> MacApp
    Phone <--> SrvApp
    MacApp <-->|"长连接"| MacBridge
    SrvApp <-->|"仅主节点连一条长连接（主节点由选举产生，图中假设为 server-a）"| NodeA
    MacBridge -.->|"groups_by: mac 时 ssh 长连接"| ClusterA
    MacFD -.->|"Mac 前台经 ssh 派活"| NodeA
    NodeA <-->|"ssh@server-a"| NodeD
    NodeA <-->|"ssh@server-a"| NodeE
```

### Mac 本机消息流转

1. 手机私信 Mac 机器人，Mac 桥校验 `chat_type == "p2p"` 且 `sender_id == USER_OPEN_ID`，其余丢弃。
2. 私信入队，一次只跑一轮前台。前台的回执、回复和 `/frontdesk` 回答都是卡片，按引擎配色（Claude 橙色、Gemini 蓝色），标题带模型名（取自 `FRONTDESK_MODEL` / `FRONTDESK_AGY_MODEL`）。私信 `/frontdesk agy` / `/frontdesk claude` 可切换引擎，`/quota` 可查本机三家模型每周剩余额度。
3. 前台每轮先读 `router/ROUTER.md`、`router/ROUTER.local.md`（有就读）和登记表，按规则派活（`python3 router/ask.py --frontdesk`）或新开会话（`python3 router/spawn_session.py`）。新开会话在 herdr 里建标签页，约 10 秒内建群并把任务打进去。
4. 会话每完成一轮，桥读取会话记录（transcript），以绿色「结果」卡片贴回对应群。
5. 你在群里 `@机器人` 发送任务直接打进终端；群主发 `/` 开头的命令不用 `@`。

```mermaid
sequenceDiagram
    participant U as 手机飞书（群主）
    participant MB as Mac 桥
    participant FD as Mac 前台
    participant S as 任务会话（herdr）
    participant G as 会话群

    U->>MB: 私信任务
    MB-->>U: 回执卡片（收到，开始处理）
    MB->>FD: 无头会话一轮（claude -p / agy -p）
    alt 派给已有会话
        FD->>MB: ask.py --frontdesk --to 会话名
        MB->>G: 贴灰色原话记录
        MB->>S: 打进终端
    else 新开会话
        FD->>S: spawn_session.py 开 herdr 标签页
        MB->>G: 约 10 秒内自动建群
        MB->>S: 打进首个任务
    end
    FD-->>MB: 返回前台摘要
    MB-->>U: 回复卡片（Claude 橙 / Gemini 蓝）
    S-->>MB: 本轮结束（读 transcript）
    MB->>G: 贴绿色「结果」卡片
    U->>G: "@机器人 继续" 或 "/status"
    G->>MB: 收到群事件
    MB->>S: 打进终端（8 秒内确认加 OK 表情）
```

### 远端会话的两种管法

| 维度 | Mac 直连（`groups_by: "mac"`） | 服务器桥（`groups_by: "server"`） |
|---|---|---|
| 谁建群、贴回复 | Mac 桥（Mac 机器人） | 服务器桥主节点（服务器机器人） |
| 连接方式 | Mac 对每台主机维持一条 ssh 长连接，远端脚本走 stdin，不安装 | 主节点经共享目录中转到本集群各节点；集群外主机从网关节点 ssh |
| Mac 睡眠时 | 这些群全停，醒后补贴回复，期间输入不补执行 | 不受影响；只有「从 Mac 前台往服务器派活/开会话」需要 Mac 醒着 |
| 远端取图/文件凭据 | Mac 机器人凭据存到服务器 `~/.config/lark-bridge/app.json`（`remote_lark_setup.py`） | 服务器机器人凭据 `~/.config/lark-bridge/server-app.json`（`server_bot_setup.py`） |

每个集群的群只归 `groups_by` 指定的一边管理，不会两边重复贴消息。详细流程见 [远端服务器与服务器桥](docs/setup-server.md)。

## 前置条件

### 飞书应用与权限（需要人操作）

Mac 机器人和服务器机器人是两个独立的企业自建应用，后台配置基本一致：

1. 在飞书开放平台（`https://open.feishu.cn/app`）或 Lark 国际版（`https://open.larksuite.com/app`）创建企业自建应用。
2. 在「添加应用能力」里启用「机器人」。
3. 在「权限管理」导入 18 项应用身份（tenant）权限；若需要群头像，另加 `im:resource:upload`；若需要飞书标签，另加用户身份权限 `im:feed_group_v1:read` 和 `im:feed_group_v1:write`。
4. 在「事件与回调」选择「使用长连接接收事件」，订阅 `im.message.receive_v1`（不需要公网回调地址）。
5. 可选：在「机器人」→ 单聊菜单配快捷按钮（见 [Mac 端搭建指南](docs/setup-mac.md#73-单聊快捷菜单可选需要人操作)）。
6. 可用范围包含你自己，创建版本并发布，等待管理员审批生效。

完整的 18 项权限 JSON、逐项用途和 `open_id` 获取方式见 [Mac 端搭建指南](docs/setup-mac.md#第-1-阶段创建飞书应用与取-open_id)。

> 注意：`docs/lark-permissions-full.json`（18 项）与 `docs/lark-permissions-dm.json`（前 3 项）已在仓库里，`./check-bot.sh` 可直接读取。

### 各工具怎么装

只列官方渠道，具体命令以各工具官方文档为准。服务器桥写死调用 `~/.local/bin/lark-cli` 和 `~/.local/bin/claude`（见 `router/server_bridge.py` 的 `render_config`）。

| 工具 | Mac | 服务器（Linux） |
|---|---|---|
| `herdr` | 官方：`curl -fsSL https://herdr.dev/install.sh \| sh`（也支持 Homebrew、mise、Nix）；装好后运行 `herdr --version` | 同左；服务器桥和远端脚本在 `PATH` 或 `~/.local/bin/herdr` 里找 |
| `node` + `lark-cli` | `brew install node`，再 `npm i -g @larksuite/cli` | node 装进家目录（例如官方二进制包解压到 `~/.local/opt/`，把 `node`、`npm` 链接进 `~/.local/bin`），再 `npm i -g --prefix ~/.local @larksuite/cli`，得到 `~/.local/bin/lark-cli` |
| Claude Code | 按 Claude Code 官方文档安装（Homebrew 或官方安装脚本），装好后交互运行一次 `claude` 登录 | 官方安装脚本装到 `~/.local/bin/claude`，交互运行一次 `claude` 登录 |
| `codex`（可选） | 按 Codex CLI 官方文档安装（例如 `npm i -g @openai/codex`），交互运行一次 `codex` 登录 | 同左，要在 `PATH` 或 `~/.local/bin` 里 |
| `agy`（可选，Antigravity CLI） | 官方安装脚本 `https://antigravity.google/cli/install.sh`：先 `curl -fsSL https://antigravity.google/cli/install.sh -o agy-install.sh` 读一遍，再 `sh agy-install.sh`，装到 `~/.local/bin/agy`（脚本会往 `~/.bashrc`、`~/.profile`、`~/.zshrc` 加 `~/.local/bin` 的 PATH 行，已有可删）；运行 `agy` 登录（需要人操作）；Mac 上 `config.AGY` 为空时前台与 `/quota` 先查 PATH 再查 `~/.local/bin/agy` | 同左，共用 `/home` 装一次即可；无图形界面也可登录（需要人操作）：ssh 进去直接运行 `agy`，打开打印的网址用有 Gemini 订阅的 Google 账号登录，把码粘回终端，凭据存在 `~/.gemini/antigravity-cli/`，共用 `/home` 只登一次；服务器配置固定写 `AGY = ~/.local/bin/agy` |
| `ffmpeg`（可选，语音） | `brew install ffmpeg` | 不需要 |
| `tmux`（可选） | 不需要 | 系统包管理器安装；只有会话开在 tmux 里时桥才用，herdr 会话不用 |

### 实测版本

以下是实际验证通过的系统与工具版本：

| 工具 | Mac | 服务器 | 说明 |
|---|---|---|---|
| macOS | 27.2 | — | LaunchAgent 常驻 |
| 服务器系统 | — | Ubuntu 24.04 | |
| Python | 项目内 `.venv`（任意 python3 ≥ 3.9，实测 3.9.6） | 系统 python3 ≥ 3.9（实测 3.12.3） | 桥只用标准库，无需 `pip install`；远端脚本兼容 3.8+ |
| `lark-cli`（`@larksuite/cli`） | 1.0.69 | 1.0.69 | 依赖 node |
| node | v26.7.0 | 24.21.0 | `lark-cli` 依赖 |
| `herdr` | 0.9.5 | 0.9.5 | 适配器按 0.9.x 编写 |
| Claude Code | 2.1.330 | 2.1.332 | 需支持 `claude -p`、`--resume`、`--output-format stream-json` |
| `codex`（codex-cli） | 0.172.0 | 0.162.1 | 仅开 Codex 会话时需要 |
| `agy`（Antigravity CLI） | 自动更新（不写死版本） | 自动更新（不写死版本） | 仅开 agy 会话或切 agy 前台时需要 |
| `ffmpeg` | 9.0.2 | — | 仅启用语音转文字时需要 |
| `tmux` | 未装 | 有 | 服务器上作为 herdr 之外的后备 |
| `crontab` | — | 有 | 服务器桥用 `@reboot` 自启 |
| `gh` | 有 | — | 仅维护者同步仓库时使用 |

## 配置文件怎么填

本地配置文件全部被 `.gitignore` 排除，不存任何 App Secret（App Secret 只留在 `lark-cli` 存储或服务器 0600 凭据文件里）。

1. **`router/config.py`**（从 `router/config.example.py` 复制）：
   - 必填项：`LARK_CLI`（绝对路径）、`LARK_PROFILE`、`LARK_CONFIG_DIR`、`APP_ID`、`USER_OPEN_ID`、`CLAUDE`（绝对路径）、`WORKDIR`（建议 `Path("<CODE_DIR>/frontdesk")`）；飞书租户还要把 `LARK_BRAND` 改成 `"feishu"`（模板默认 `"lark"`，要和 `lark-cli config init --brand` 一致）。
   - 自检不执行 `config.py`，按字面量读取，另外认 `str(Path.home() / "a" / "b")` 这一种写法（所以模板里的 `LARK_CONFIG_DIR` 写法会被当成已填）。值里含 `example`、`xxxx`、`<`、`your_` 的一律算没填，模板自带的 `APP_ID = "cli_example0000"` 和 `USER_OPEN_ID` 示例值必须换成真实值。
   - 模板已包含 Mac 前台引擎配置项：`FRONTDESK_KIND`、`AGY`、`FRONTDESK_AGY_MODEL`、`FRONTDESK_AGY_EFFORT`、`FRONTDESK_AGY_TIMEOUT`。
2. **`herdr.local.json`**（放在 `<CODE_DIR>/`，从 `herdr.example.json` 复制）：
   - 指定桥专用的 `session`（例如 `"lark"`）和 `allowed_workspace_ids`（例如 `["w1"]`），`executable` 建议填 `which herdr` 的绝对路径。
3. **`router/clusters.json`**（从仓库里的 `router/clusters.example.json` 复制再改，Mac 与服务器共用同一份）：
   - 声明每个集群的 `hosts`、`groups_by`（`"mac"` 或 `"server"`）、`reach`（`"local"`、`"ssh"` 或 `"ssh@<网关节点>"`）和 `auto_group`。
   - 改完后：Mac 桥在启动时读一次 `groups_by: mac` 的名单，需要重启 Mac 桥（有任务在跑时用 `router/restart_when_idle.sh`）；服务器侧要重新 `server_deploy.py push` 并重启节点。
4. **可选本机规则文件**：仓库里的 `router/ROUTER.md`、`router/SERVER_ROUTER.md` 只写通用规则；本机具体主机名、会话名和个人约定可写在同目录的 `router/ROUTER.local.md`、`router/SERVER_ROUTER.local.md`（不进仓库，可不建）。`server_deploy.py push` 会把 `SERVER_ROUTER.md`、`SERVER_ROUTER.local.md`、`clusters.json` 一起推到服务器。
5. **服务器 `config.py`**：不要手写，由 `server_deploy.py push` 从 Mac 配置和 `clusters.json` 自动渲染生成。

全部配置字段、校验规则和可选的 `ACCESS_GATE` 写法见 [配置参考](docs/config.md)。

## 启动与常驻

### Mac 端

在 `<CODE_DIR>` 下先建好虚拟环境、初始化 `lark-cli` profile、填好配置并跑离线测试，然后启动并装常驻：

```sh
./test.sh
router/start.sh
.venv/bin/python router/service.py status
```

登录自启（先确保 `herdr.local.json` 已存在，并先 `router/stop.sh` 停掉上面手动启动的桥、结束手动起的 `herdr server`）：

```sh
.venv/bin/python router/autostart.py install
.venv/bin/python router/autostart.py status
```

这会安装并加载 `local.lark-cc-bridge.herdr` 和 `local.lark-cc-bridge.bridge` 两个 LaunchAgent。完整步骤见 [Mac 端搭建指南](docs/setup-mac.md)。

### 服务器端（第二个机器人）

在 Mac 的 `<CODE_DIR>` 下按顺序执行（第一条需要人粘贴服务器机器人的 App Secret；飞书国内版加 `--brand feishu`，默认 `lark`，和 Mac `config.py` 的 `LARK_BRAND` 保持一致）：

```sh
.venv/bin/python router/server_bot_setup.py --app-id <SERVER_APP_ID>
.venv/bin/python router/server_deploy.py push --app-id <SERVER_APP_ID> [--bot-name <服务器机器人显示名>] [--frontdesk-node server-a] [--input-open] [--host server-a] [--dry-run]
.venv/bin/python router/server_deploy.py keepalive [--hosts server-a,server-b,server-c] [--no-cron]
```

随后在飞书里把 8 位配对码私信给服务器机器人（需要人操作）。完整部署、节点选举和跨集群网关说明见 [远端服务器与服务器桥](docs/setup-server.md)。

## 验收清单

按顺序执行下列检查，全部通过即完成端到端验收。只用 Mac 本机时做到第 18 项即可；远端都走 `groups_by: "mac"`、不部署服务器桥时，再做第 19 项（`clusters.py check`）。只有一台服务器时，把表里的 `server-b` 换成那台的标签，并把它写进 `clusters.json` 的 `auto_group`。

| # | 执行内容（命令或飞书消息） | 通过标准 |
|---|---|---|
| 1 | Mac 终端：`./test.sh` | 退出码 0，输出里有 `Ran N tests` 和 `OK`（离线，不依赖真实 config） |
| 2 | Mac 终端：`./check.sh` | 每条检查行以 `OK` 开头（最后两行是固定说明，不算检查；无 `vendor/` 或 `upstream/` 时 `upstream_files_unchanged` 标为 skipped 并算通过），`Pending bridge fields: none`，退出码 0 |
| 3 | Mac 终端：`./check-bot.sh` | JSON 输出中 `dm_required_scopes_present: true`、`required_unmatched_scopes: []`、`message_receive_event_subscribed: true`、`event_subscription_verification: "verified_current_online_version"` |
| 4 | Mac 终端：`router/start.sh`，查看 `router/bridge.log` | stdout 输出 `{"status": "started", ...}`；日志出现 `bridge up (...), groups: True` 与 `consumer started` |
| 5 | 手机私信 Mac 机器人（需要人操作）：`/ping` | 回复 `pong：通路正常。当前空闲。`，且末尾没有「（会话群未启用）」 |
| 6 | 手机私信 Mac 机器人（需要人操作）：发一句普通任务 | 先回橙色回执卡片，随后收到前台回复卡片（Claude 橙色，标题带模型名） |
| 7 | 手机私信 Mac 机器人（需要人操作）：`/status`、`/frontdesk`、`/quota` | `/status` 显示引擎和会话号；`/frontdesk` 返回当前引擎卡片；`/quota` 返回 Claude、Codex、Gemini 三段额度（没装或查不到的工具会在那一段写「查不到：<原因>」，如 `FileNotFoundError`，算通过） |
| 8 | （装了 `agy` 时）手机私信 Mac 机器人（需要人操作）：`/frontdesk agy`，发一句话，再 `/frontdesk claude` 并发一句话 | 切到 agy 后回复卡片为蓝色、标题带 Gemini 模型名；切回 Claude 后回复卡片为橙色 |
| 9 | 手机私信 Mac 机器人（需要人操作）：发一张图片，2 分钟内再发「这张图里是什么」 | 先回「📎 收到图片…」，随后收到对图片内容的回答 |
| 10 | 手机私信 Mac 机器人（需要人操作）：「新开一个会话做 X」（触发前台调 `spawn_session.py`） | herdr 多一个标签页；约 10 秒内建群「`<名字> · <标题>`」，你是群主；群内贴帮助与灰色「前台派活」记录；本轮结束后贴绿色「结果」卡 |
| 11 | 手机在会话群里发送（需要人操作）：`/status`（不 `@`） | 回复状态、最近一轮模型、会话号和屏幕最后 12 行 |
| 12 | 手机在会话群里发送（需要人操作）：`@机器人 回复 hi` | 8 秒内原消息出现 OK 表情，随后贴出绿色结果卡 |
| 13 | 手机在会话群里发送（需要人操作）：`/model sonnet` | 依次贴出「🔄 切到 …」「✅ 已重开（会话号不变…）」，下一轮结束后贴「✅ 核实：这一轮实际用的是 …」 |
| 14 | 手机在会话群里发送（需要人操作）：`/exit` | 群解散；私信收到「【名字】已结束（…）。」及恢复命令 |
| 15 | （装了 `codex` 时）手机私信 Mac 机器人（需要人操作），把要求写明确，例如「用 spawn_session.py --kind codex 在 `<目录>` 新开一个叫 codex-test 的会话」；群里发 `/model` | 建群且群名带「（codex）」，一轮结束贴绿色结果卡；群里不带参数的 `/model` 列出 Codex 可选值；Mac 上核对 `router/sessions_registry.txt` 多了该会话、`router/bridge.log` 有对应日志 |
| 16 | （装了 `agy` 时）手机私信 Mac 机器人（需要人操作）：「用 agy 新开一个会话做 X」 | 建群且群名带「（agy）」，一轮结束贴绿色结果卡 |
| 17 | Mac 终端：先 `router/stop.sh` 停掉第 4 项手动启动的桥并结束手动起的 `herdr server`，再 `.venv/bin/python router/autostart.py install`、`status`，并注销重登（需要人操作） | 两个 label 均为 `loaded: true`、`state: running`；重登录后私信 `/ping` 正常 |
| 18 | （开了 `im:resource:upload` 时）Mac 终端：`.venv/bin/python router/group_style.py backfill`（只处理状态为 active 的会话群，做此项前留一个群不 `/exit`） | 每个 active 群输出 `avatar: "ok"`（未开该权限可跳过此项，不影响其他功能）；已授权标签时 `tags` 为标签名列表，未授权时为 `skipped: no user authorization` |
| 19 | Mac 终端：`.venv/bin/python router/clusters.py list`；`.venv/bin/python router/clusters.py check cluster-a` | `list` 每个集群输出一行；`check` 末行输出 `== 结论：可以用。` 且退出码 0（`codex`、`agy`、`tmux` 为可选，未装只提示不算缺） |
| 20 | Mac 终端（需要人粘贴 Secret）：`.venv/bin/python router/server_bot_setup.py --app-id <SERVER_APP_ID>` | 输出「✅ 配好了。…」并显示 8 位配对码 |
| 21 | Mac 终端：`.venv/bin/python router/server_deploy.py push ...` | 打印 `{"ok": true, "files": <文件个数>, "replaced": <被替换的文件数>, "backup": ".prev-<时间>" 或 null}`，退出码 0 |
| 22 | Mac 终端：`.venv/bin/python router/server_deploy.py keepalive` | 每台节点返回 `"ok": true`（已在跑时 `"boot"` 里 `"already": true`），`"cron"` 里 `"added": true`（已有这一行时 `"added": false`） |
| 23 | 手机私信服务器机器人（需要人操作）：发送 8 位配对码 | 回复「配对好了：…」 |
| 24 | 手机私信服务器机器人（需要人操作）：`/ping` | 回复 `pong：服务器桥正常，主节点是 server-?。前台空闲。` |
| 25 | 任一节点终端：`python3 ~/.local/share/lark-bridge-server/router/server_bridge.py status` | 每个节点显示「心跳 N 秒前」（N < 90），恰好一个标「（主）」，仅主节点事件总线为 `running` |
| 26 | 服务器桥启动 60 秒后，在任一服务器节点查 `~/.local/share/lark-bridge-server/router/remote-links.json`（命令见 [docs/setup-server.md](docs/setup-server.md#55-服务器文件布局与状态检查)），确认 `server-b` 的 `state` 为 `connected`（`server_bridge.py status` 不看主机连接，`clusters.py sessions` 无会话时只显示「（没有）」；须先确认已连上，避免已在跑的会话被记作基线）；再（需要人操作）在 `server-b` 的 herdr 里开一个 claude 会话（例如 `herdr --remote server-b --session server-b` 新开标签页执行 `claude`，终端里选「Yes, I trust this folder」；`server-b` 须在 `auto_group` 中）；手机在新群里发送（需要人操作）：`/input on`，再发 `@机器人 ...` | `remote-links.json` 中 `server-b` 为 `connected`；开会话后服务器机器人自动建群（群名 `<主机标签>/<会话名> · <目录名>`，默认只出不进）；群主发 `/input on` 后 `@机器人 ...` 能打进终端并贴回结果卡 |
| 27 | 手机私信 Mac 机器人（需要人操作），把要求写明确，例如「用 ask.py 让 `server-b/<名字>` 回一句 hi」（由前台调用 `python3 router/ask.py --frontdesk --to server-b/<名字> ...`；不要在 Claude Code 等 agent 终端里直接跑） | 服务器群出现灰色派活记录并贴回结果卡；前台侧 `ask.py` 输出包含 `"via_server": true`（开 input 时 outcome 为 `delivered`，未开时为 `refused:remote_read_only`）；目标属于 `groups_by: "server"` 时，Mac 的 `ask.py` 直接经 ssh 交给服务器，不写 Mac 的 `router/asks/`，派活记录在服务器 `~/.local/share/lark-bridge-server/router/asks/done/` |
| 28 | （只有一台服务器时没有故障切换，跳过此项）在当前主节点运行 `pkill -TERM -u "$(id -u)" -f '^python3 server_bridge.py run --node <节点>$'`（或 `kill -TERM <pid>`），待长连接恢复后手机私信服务器机器人 `/ping`（需要人操作） | 另一台节点 5 秒内接任主节点（每 5 秒试一次锁），接任后再过 20–40 秒长连接恢复（这 20–40 秒内发的消息可能收不到）；原主节点 `run-node.sh` 10 秒后重新拉起；`status` 显示新主节点；私信 `/ping` 返回新主节点名 |
| 29 | 可选，需要人操作且要有重启权限：重启一台服务器节点，等开机后在任一节点运行 `server_bridge.py status`；不能重启就跳过，只确认 `crontab -l` 里有 `@reboot …/boot.sh # lark-bridge-server` | 重启后的节点自动拉起服务器桥并恢复心跳（真实重启还没验证过，见「哪些功能还在做」） |
| 30 | （配了 `ACCESS_GATE`；没有访问控制工具即普通 ssh 时，`config.py` 保持 `ACCESS_GATE = {}` 并跳过此项）触发一次访问控制拒绝，手机查看服务器机器人私信并回「好了」（需要人操作） | 服务器机器人私信一次「【server-a 网关】…」及原话；回「好了」后只再试一次 |

## 常见坑

高频问题摘录如下，完整 37 条排查项见 [常见坑与排查](docs/troubleshooting.md)：

- **桥连服务器用的 ssh 私钥不能带口令，也不能依赖 ssh-agent**：Mac 桥的环境白名单（`router/envpolicy.py`）没有 `SSH_AUTH_SOCK`，且固定用 `ssh -o BatchMode=yes`（`router/remote.py`）；网关节点经 `@reboot` cron 启动时也没有 agent。给桥用的私钥必须无口令且不靠 agent，并需用模拟桥环境的命令验证通过（见 [远端服务器与服务器桥](docs/setup-server.md#14-桥连服务器用的-ssh-密钥与验证需要人操作)）。
- **不要让两个桥共用同一个飞书应用**：两条长连接会随机分走事件，两边都丢消息。
- **不要在两处同时 `--resume` 同一个会话号**：共用 `/home` 时桥拦不住两个进程同时写同一份会话记录。
- **共用 `/home` 的节点必须按主机名设置 `HERDR_SESSION`**：否则多台登录节点的 herdr 默认会话互相争抢。
- **`router/config.py` 工具用绝对路径，不要留模板示例值**：后台 LaunchAgent 不走 shell PATH；值里含 `example`、`xxxx`、`<`、`your_` 会被自检判未填。
- **改完 `router/clusters.json` 两边都要生效**：Mac 桥在启动时读一次 `groups_by: mac` 的名单，需要重启 Mac 桥（有任务时用 `router/restart_when_idle.sh`）；服务器侧要重新 `server_deploy.py push` 并重启节点。
- **不要用 Claude Code 原生 `/model`、`/effort`**：会改写 `~/.claude/settings.json` 影响所有新会话默认值。请直接用桥的 `/model`、`/effort` 命令。
- **远端群默认只出不进，输入框有草稿会拒打字**：群主需发 `/input on` 才能输入或 `/exit`；被 `/esc` 留下草稿时发 `/discard` 清空。
- **不要在前台会话里直接运行 `stop.sh` / `start.sh`**：会把自己这一轮一起杀掉，请改用 `restart_when_idle.sh`。
- **调用脚本的写法**：文档统一用 `.venv/bin/python router/xxx.py` 或 `python3 router/xxx.py`；能直接运行的脚本也有执行位。

## 安全注意事项

完整安全模型见 [安全说明](docs/security.md)，上线前必须明确以下边界：

- **bypass 权限范围**：桥启动的 Claude Code（`--dangerously-skip-permissions`）、Codex（`--dangerously-bypass-approvals-and-sandbox`）、agy（`--dangerously-skip-permissions`）和前台均跳过审批。任何被你允许在群里派活的人或机器人，实质上都能以你的账号在该机器上执行命令。
- **身份与默认只读**：私信只认 `USER_OPEN_ID`（Mac）或配对后的 `open_id`（服务器）；远端群默认只出不进，开启后仍只认群主本人；会话侧脚本按进程树校验身份。
- **凭据不进代码与配置**：Mac 机器人 Secret 存在 `lark-cli` 存储里（跑过 `remote_lark_setup.py` 的话，服务器 `~/.config/lark-bridge/app.json` 也有一份，0600）；服务器机器人 Secret 存在服务器 `~/.config/lark-bridge/server-app.json`（0600）以及主节点据此初始化的 lark-cli 存储（`~/.config/lark-bridge/lark-cli/<节点>`）里，经 ssh stdin 传入，Mac 不留副本；所有外发文本自动脱敏。
- **不绕过访问控制**：配置 `ACCESS_GATE` 时，桥从不自动批准或绕过，只通知你本人处理。
- **共享 `/home` 边界**：`0600` 权限仅隔离其他普通用户，机器管理员/root 仍可读你的凭据和会话记录。

## 哪些功能还在做

截至 2026-11-26，以下项目仍在开发中或未验证：

- **服务器真实重启后的自启**：cron 下 `PATH` 只有 `/usr/bin:/bin`，`boot.sh` 和 `run-node.sh` 已在开头补上 `export PATH="$HOME/.local/bin:$PATH"`，并在模拟 cron 环境里验证过；机器真实重启后的自启还没验证过。
- **服务器前台跟随主节点**：当前固定运行在 `FRONTDESK_NODE`（默认网关节点）。
- **多网关支持**：当前 `/renew` 要求恰好只有一个网关节点。
- **凭据与 bypass 会话隔离**：计划将机器人凭据与 bypass 会话分离到不同账号或沙盒。
- **无共享 `/home` 集群支持**：当前锁、中转和部署均假定本集群共用 `/home`（`shared_home` 字段暂无代码读取）。
- **支持带口令的 ssh 私钥 + ssh-agent**：需要把 `SSH_AUTH_SOCK` 加进环境白名单（`router/envpolicy.py`），目前没有改，还在讨论。

## 文档索引

| 文档 | 内容 |
|---|---|
| [docs/agent-checklist.md](docs/agent-checklist.md) | 给 coding agent 的逐项复现清单（按步骤打勾，标明机器、命令、通过标准与「需要人操作」） |
| [docs/setup-mac.md](docs/setup-mac.md) | Mac 端从零搭建：飞书应用、18 项权限、lark-cli、herdr、自检、常驻、语音、单聊菜单与头像标签 |
| [docs/setup-server.md](docs/setup-server.md) | 远端服务器与服务器桥：HERDR_SESSION、三种开法、部署、配对、主节点选举、跨集群网关与 ACCESS_GATE |
| [docs/config.md](docs/config.md) | 配置参考：`router/config.py`、`herdr.local.json`、`router/clusters.json`、`ACCESS_GATE`、服务器自动生成配置 |
| [docs/usage.md](docs/usage.md) | 日常使用手册：私信与群命令全表、单聊菜单、额度查询、三级消息卡片、模型切换、重启接回、附件限制与全部会话工具 |
| [docs/troubleshooting.md](docs/troubleshooting.md) | 常见坑完整排查手册（全部 37 条，附模块出处） |
| [docs/security.md](docs/security.md) | 安全模型、权限隔离、凭据管理与外发脱敏说明 |

## 维护者：仓库同步脚本

仓库维护者使用 `scripts/sync-export.sh` 从私有源码目录同步代码到公开仓库（源码目录只读）：

```sh
scripts/sync-export.sh --src <桥的源码目录> --blocklist <本地禁词清单> [--message "提交说明"] [--dry-run] [--no-push]
```

也可用环境变量 `LCB_SRC`、`LCB_BLOCKLIST` 替代两个必填参数，`-h` / `--help` 查看说明。`--src` 必须是含 `router/` 的目录且不能是仓库自身；禁词清单必须放在仓库外部。

脚本按顺序执行六步，任一步失败即中止提交：

1. `rsync -a --delete --exclude-from=scripts/export-exclude.txt <src>/ <repo>/`：同步代码，排除 venv、日志、本地配置（`config.py`、`herdr.local.json`、`clusters.json`、`asr_local.py`）、运行状态目录、凭据文件，以及仓库自身维护的 overlay（`/scripts/`、`/.gitignore`、`/*.example.json`、`docs/`、`README.md`、`frontdesk/` 等）；rsync 之后（非 `--dry-run`）再从源码目录复制 `docs/lark-permissions-full.json`、`docs/lark-permissions-dm.json` 到仓库 `docs/`。
2. 顶层白名单与泄露检查：顶层只允许 `router tools tests assets scripts docs frontdesk README.md .gitignore check.sh test.sh check-bot.sh herdr.example.json LICENSE` 及 `*.example.json`（`LICENSE` 目前还没有，开源时再加），并禁止出现待提交的本地状态或配置文件。
3. 禁词扫描：`python3 scripts/blockscan.py --blocklist <清单> <repo>`（不分大小写，`re:` 开头为正则，`#` 为注释；不打印命中原文；可加 `--summary` 仅看计数）。
4. 密钥扫描：`python3 scripts/secretscan.py <repo>`（已安装 `gitleaks` 或 `trufflehog` 时一并运行）。
5. 离线测试：`PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q`，结束后清理 `__pycache__`。
6. `git add -A` 并在有改动时以仓库本地身份提交（附 `Co-Authored-By` 行），未指定 `--no-push` 时 `git push origin HEAD`；`--dry-run` 仅打印 `git status --short` 而不提交。
