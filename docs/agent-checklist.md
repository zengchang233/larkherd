# 给 coding agent 的复现清单

本清单供只在本地拥有本仓库代码与文档、没有任何外部上下文的 coding agent（如 Claude Code）按顺序执行。

执行规则：

- 严格按顺序逐项完成，每完成一项核对「通过标准」再进入下一项。
- 标有 **需要人操作** 的步骤必须停下来，向用户说明要做的动作和需要的输入，等人完成后继续。
- 不要把任何 App Secret 写入 `router/config.py`、日志、命令行参数或仓库文件。
- 所有 `router/*.py` 命令一律用 `.venv/bin/python router/xxx.py` 或 `python3 router/xxx.py` 运行，不依赖文件执行位。

---

## 阶段一：Mac 基础环境与代码准备

- [ ] **Mac 端**（缺工具时按 [README 各工具怎么装](../README.md#各工具怎么装) 安装，交互登录 **需要人操作**）：检查工具版本、路径与登录状态。
  - 命令：
    ```sh
    python3 --version
    which lark-cli claude herdr node
    lark-cli --version
    herdr --version
    claude --version
    ```
    如需使用 Codex、agy 或语音，同时检查 `which codex agy ffmpeg`。
  - 通过标准：Python ≥ 3.9，`lark-cli`（实测 1.0.69）、`herdr`（实测 0.9.5）、`claude`（实测 2.1.330）均可执行并记下绝对路径；已由人（**需要人操作**）在终端用桥会使用的参数各手动运行一次并确认掉登录、bypass 模式等首次提示后退出：`claude --dangerously-skip-permissions`（对应 `config.py` 的 `CLAUDE_PERMISSION_ARGS`），要用 Codex 时 `codex --dangerously-bypass-approvals-and-sandbox`，要用 agy 时 `agy --dangerously-skip-permissions`（桥只对 `spawn_session.py` 开的会话自动回答「信任此文件夹」，不处理其他首次提示；若群内会话卡在选项菜单，发 `@机器人 <序号>` 选，无序号带 `❯` 光标的按显示顺序数）。
- [ ] **Mac 端**：clone 仓库并进入目录（若已在仓库内跳过 clone）。
  - 说明：`<CODE_DIR>` 建议放在 `~/work` 这类普通目录，不要放在 macOS 的「文稿」「桌面」「下载」里。桥由 LaunchAgent 在后台拉起，这几个目录受 macOS 隐私保护，后台进程访问可能被拦。
  - 命令：
    ```sh
    git clone <REPO_URL> <CODE_DIR>
    cd <CODE_DIR>
    ```
  - 通过标准：`<CODE_DIR>/router/` 和 `<CODE_DIR>/tests/` 存在。
- [ ] **Mac 端**：创建项目虚拟环境（无需 `pip install`）。
  - 命令：
    ```sh
    python3 -m venv .venv
    .venv/bin/python --version
    ```
  - 通过标准：输出 `Python 3.9` 或更高版本。
- [ ] **Mac 端**：确认前台目录存在。
  - 命令：
    ```sh
    mkdir -p <CODE_DIR>/frontdesk
    ```
  - 通过标准：`<CODE_DIR>/frontdesk` 目录存在。
- [ ] **Mac 端**：运行离线测试验证代码基线。
  - 命令：
    ```sh
    ./test.sh
    ```
  - 通过标准：退出码 0，输出里有 `Ran N tests` 和 `OK`。

---

## 阶段二：Mac 机器人应用与本机配置

- [ ] **需要人操作（浏览器 / 开发者后台）**：创建第一个飞书应用（Mac 机器人）。
  - 操作：按 [Mac 端搭建指南](setup-mac.md#第-1-阶段创建飞书应用与取-open_id) 创建企业自建应用、启用机器人、导入 18 项 tenant 权限（要头像再加 `im:resource:upload`，要标签再加 `im:feed_group_v1:read` 和 `im:feed_group_v1:write`）、按需配置单聊快捷菜单、发布版本并完成管理员审批。
  - 通过标准：人提供 `<APP_ID>`（`cli_` 开头）、`<BOT_NAME>`，并准备好 `<APP_SECRET>` 供下一步粘贴。
- [ ] **Mac 端 + 需要人操作（粘贴 Secret）**：初始化 `lark-cli` 独立 profile。
  - 命令：
    ```sh
    export LARKSUITE_CLI_CONFIG_DIR=<HOME>/.config/lark-bridge-cli
    lark-cli config init --help
    lark-cli config init --app-id <APP_ID> --app-secret-stdin --brand feishu --name <PROFILE>
    ```
    （Lark 国际版将 `--brand feishu` 换为 `--brand lark`；这里选的品牌，后面 `router/config.py` 的 `LARK_BRAND` 和 `server_bot_setup.py --brand` 都要用同一个；由人粘贴 `<APP_SECRET>` 并回车，若未立即结束再按 Ctrl-D。）
  - 通过标准：`<HOME>/.config/lark-bridge-cli/config.json` 存在，其中 `apps` 包含 `name == "<PROFILE>"` 且 `appId == "<APP_ID>"`。
- [ ] **Mac 端 + 需要人操作（开发者后台保存长连接并手机发消息）**：启动一次事件监听，保存长连接并获取 `<YOUR_OPEN_ID>`。
  - 命令（先看 `lark-cli event consume --help`，收到一条后按 Ctrl-C）：
    ```sh
    export LARKSUITE_CLI_CONFIG_DIR=<HOME>/.config/lark-bridge-cli
    lark-cli --profile <PROFILE> event consume im.message.receive_v1 --as bot --timeout 5m
    ```
  - 人操作：在开发者后台「事件与回调」选择「使用长连接接收事件」并订阅 `im.message.receive_v1`、保存并发布；随后在手机飞书给 Mac 机器人发一句话。
  - 通过标准：终端输出 JSON 事件，记下其中的 `sender_id`（`ou_` 开头）作为 `<YOUR_OPEN_ID>`。
- [ ] **Mac 端**：创建并填写 `router/config.py`。
  - 命令：
    ```sh
    cp router/config.example.py router/config.py
    ```
  - 编辑内容：按 [Mac 端搭建指南](setup-mac.md#第-3-阶段编写-routerconfigpy) 填入绝对路径 `LARK_CLI`、`CLAUDE`（如需 agy 前台可填 `AGY`），以及 `LARK_PROFILE`、`LARK_CONFIG_DIR`（字符串字面量或模板的 `str(Path.home() / ...)` 写法）、`APP_ID`、`USER_OPEN_ID`、`BOT_NAME`、`LARK_BRAND`（飞书填 `"feishu"`，Lark 国际版保持默认 `"lark"`，和上一步的 `--brand` 一致）和 `WORKDIR = Path("<CODE_DIR>/frontdesk")`。
  - 通过标准：`LARK_CLI`、`LARK_PROFILE`、`LARK_CONFIG_DIR`、`APP_ID`、`USER_OPEN_ID` 均已替换为真实值，不含 `example`、`xxxx`、`<`、`your_`。
- [ ] **Mac 端**：启动专用 herdr server、建立白名单工作区并写 `herdr.local.json`。
  - 命令（工作区 ID 以 `workspace list` 输出为准）：
    ```sh
    HERDR_SESSION=lark herdr server
    ```
    （在另一终端或后台启动后执行：）
    ```sh
    mkdir -p <HOME>/work && HERDR_SESSION=lark herdr workspace create --cwd <HOME>/work --label work --no-focus
    HERDR_SESSION=lark herdr workspace list
    cp herdr.example.json herdr.local.json
    ```
  - 编辑 `herdr.local.json`：把 `executable` 改为 `which herdr` 绝对路径，`session` 填 `"lark"`，`allowed_workspace_ids` 和 `spawn_workspace_id` 填上一步查到的 workspace_id（如 `"w1"`），`spawn_cwd` 填 `"<HOME>/work"`。
  - 通过标准：`herdr.local.json` 为合法 JSON，`spawn_workspace_id` 在 `allowed_workspace_ids` 内。
- [ ] **Mac 端**：运行只读自检 `./check.sh` 与 `./check-bot.sh`。
  - 命令：
    ```sh
    ./check.sh
    ./check-bot.sh
    ```
  - 通过标准：
    - `./check.sh` 每条检查行以 `OK` 开头（最后两行 `Claude setup: …`、`Use check-bot.sh …` 是固定说明；无 `vendor/` 或 `upstream/` 时 `upstream_files_unchanged` 标为 skipped 并算通过），`Pending bridge fields: none`，退出码 0。
    - `./check-bot.sh` 输出 `dm_required_scopes_present: true`、`required_unmatched_scopes: []`、`message_receive_event_subscribed: true`、`event_subscription_verification: "verified_current_online_version"`。（`check-bot.sh` 看的是线上版本的事件订阅；在开发者后台保存事件订阅后要再发布一个新版本才生效，未发布时请由人（**需要人操作**）发布新版本后再测。读应用信息观察到不需要额外权限。若输出 `{"ok": false, "error": "application_info_request_failed_exit_<N>"}`，按 [Mac 端搭建指南 5.3 节](setup-mac.md#53-check-botsh只读核对机器人后台配置) 的命令手动跑一次同样的请求，看 lark-cli 的完整报错和开通链接，再请人开通。）

---

## 阶段三：Mac 桥启动、验收与常驻

- [ ] **Mac 端**：启动 Mac 桥并检查日志。
  - 命令：
    ```sh
    router/start.sh
    .venv/bin/python router/service.py status
    ```
  - 通过标准：`start.sh` stdout 为 `{"status": "started", "pid": ..., "keep_awake": true, "delivery_verified": false}`；`status` 为 `{"running": true, "pid": ...}`；`router/bridge.log` 中出现 `bridge up (pid ...), bus was running: ..., groups: True` 与 `consumer started (pid ...)`。
- [ ] **需要人操作（手机飞书）**：验证私信通道、前台卡片、状态与图片。
  - 操作：
    1. 私信 Mac 机器人 `/ping`。通过标准：回复 `pong：通路正常。当前空闲。`，末尾无「（会话群未启用）」。
    2. 私信一句普通任务。通过标准：先回回执卡片，随后收到前台回复卡片（Claude 为橙色、标题带模型名）。
    3. 私信 `/status` 和 `/frontdesk`。通过标准：`/status` 显示引擎与会话号，`/frontdesk` 返回当前引擎卡片（Claude）。
    4. 私信一张图片，2 分钟内再发「这张图里是什么」。通过标准：先回「📎 收到图片…」，随后收到对图片的回答。
- [ ] **Mac 端 + 需要人操作（手机飞书）**：验证额度查询 `/quota`。
  - 命令（Mac 端预检，可选）：
    ```sh
    python3 router/quota.py
    ```
  - 人操作：手机私信 Mac 机器人 `/quota`。
  - 通过标准：返回 Claude、Codex、Gemini 三段每周剩余额度；没装或查不到的工具在那一段写「查不到：<原因>」（例如 `FileNotFoundError`），算通过；不跑模型、不打印凭据。
- [ ] **（装了 `agy` 时）需要人操作（手机飞书）**：验证前台引擎切换。
  - 操作：
    1. 私信 Mac 机器人 `/frontdesk agy`，再发一句话。
    2. 私信 Mac 机器人 `/frontdesk claude`，再发一句话。
  - 通过标准：切到 `agy` 后回复卡片是蓝色、标题带 Gemini 模型名；切回 `claude` 后回复卡片是橙色，且接着原来的 Claude 对话。
- [ ] **需要人操作（手机飞书）**：验证新建 Claude 会话群、群命令、换模型与退出。
  - 操作：
    1. 私信 Mac 机器人「新开一个会话做 X」。通过标准：约 10 秒内建出「`<名字> · <标题>`」群，你是群主，群内贴帮助与灰色记录，一轮做完贴绿色结果卡。
    2. 群里发 `/status`（不 `@`）。通过标准：返回状态、模型、会话号和屏幕最后 12 行。
    3. 群里发 `@机器人 回复 hi`。通过标准：8 秒内原消息出现 OK 表情，随后贴出绿色结果卡。
    4. 群里发 `/model sonnet`。通过标准：依次出现「🔄 切到 …」「✅ 已重开（会话号不变…）」，下一轮结束后出现「✅ 核实：这一轮实际用的是 …」。
    5. 群里发 `/exit`。通过标准：群解散，私信收到「【名字】已结束（…）。」及恢复命令。
- [ ] **（装了 `codex` 时）需要人操作（手机飞书）**：验证 Codex 会话。
  - 操作：
    1. 私信 Mac 机器人时把要求写明确，例如「用 spawn_session.py --kind codex 在 `<目录>` 新开一个叫 codex-test 的会话」。
    2. 在新群里发 `/model`（不带参数）。
    3. 如后面还要验收 `group_style.py backfill`，留一个会话群不 `/exit`；否则测完在群里发 `/exit`。
  - 通过标准：建群且群名带「（codex）」，一轮结束贴绿色结果卡；`/model` 列出 Codex 的可选值；在 Mac 上核对 `router/sessions_registry.txt` 多了该会话、`router/bridge.log` 有对应日志。
- [ ] **（装了 `agy` 时）需要人操作（手机飞书）**：验证 agy 会话。
  - 操作：
    1. 私信 Mac 机器人「用 agy 新开一个会话做 X」（前台调 `python3 router/spawn_session.py --kind agy ...`）。
    2. 测完在群里发 `/exit`。
  - 通过标准：建群且群名带「（agy）」，一轮结束贴绿色结果卡。
- [ ] **Mac 端 + 需要人操作（注销重登）**：安装 LaunchAgent 常驻。先运行 `router/stop.sh` 停掉手动启动的桥，并结束阶段二手动启动的 `HERDR_SESSION=lark herdr server`，再执行下面的命令。
  - 命令：
    ```sh
    .venv/bin/python router/autostart.py install
    .venv/bin/python router/autostart.py status
    HERDR_SESSION=lark herdr workspace list
    ```
    若 `workspace list` 里没有白名单工作区，按阶段二建一个；ID 变化则同步更新 `herdr.local.json` 并重启桥。
  - 通过标准：`local.lark-cc-bridge.herdr` 和 `local.lark-cc-bridge.bridge` 均显示 `installed: true`、`loaded: true`、`state: running` 且有 `pid`；人注销重登录后私信 `/ping` 仍正常。
- [ ] **Mac 端（可选，需要人操作授权标签）**：补全已有群头像和标签。
  - 操作：`group_style.py backfill` 只处理状态为 active 的会话群（`router/group_style.py` `backfill`），做此项前要留一个会话群不 `/exit`。只有开了 `im:resource:upload` 才验收 `avatar: "ok"`，没开可跳过此项（不影响其他功能）。如需标签，先由人按 `lark-cli auth login --help` 完成用户身份授权；再执行：
    ```sh
    .venv/bin/python router/group_style.py backfill --dry-run
    .venv/bin/python router/group_style.py backfill
    ```
  - 通过标准：开了 `im:resource:upload` 时每个群输出 `avatar: "ok"`；已授权标签时 `tags` 为标签列表，否则为 `skipped: no user authorization`。
- [ ] **Mac 端（可选）**：配置语音转文字 `ASR_MODULE`。
  - 操作（**需要人操作**：由人提供语音服务模块和它的 key）：自备 `router/asr_local.py` 提供 `transcribe(wav_path) -> str`，key 存入 `0600` 文件并填 `ASR_KEY_FILE`，配置 `ASR_MODULE = "asr_local"` 与 `FFMPEG`（不在默认 LaunchAgent PATH 时加入 `EXTRA_PATH` 并重跑 `autostart.py install`）。
  - 验证命令：
    ```sh
    .venv/bin/python router/voice.py --file <音频文件>
    ```
  - 通过标准：返回正确转写文本；之后 `router/stop.sh` 再 `router/start.sh` 重启桥（装了自启时 start.sh 走 launchd），私信语音才会用上新配置。

---

## 阶段四：远端服务器与服务器桥（按需执行）

仅使用 Mac 本机时跳过本阶段。若远端服务器完全不用服务器桥（集群全部写 `"groups_by": "mac"`、`"reach": {"mac": "ssh"}`），完成本阶段 `clusters.json`、`clusters.py check` 和 `remote_lark_setup.py` 后，跳过后面的服务器机器人与服务器桥步骤。

- [ ] **Mac 端 + 网关节点（配置无口令私钥或访问控制时需要人操作）**：确认桥环境下的 SSH 无口令、无 ssh-agent 登录，且两边 `ssh` 名一致。
  - 原因与准备：Mac 桥环境白名单（`router/envpolicy.py`）没有 `SSH_AUTH_SOCK`，固定走 `ssh -o BatchMode=yes <ssh名> -- …`（`router/remote.py`），前台、`ask.py`、`spawn_session.py --host` 和远端连接都继承这个环境，既不能输口令也用不了 ssh-agent；网关节点经 `@reboot` cron 启动时同样没有 agent。由人（**需要人操作**）确保 Mac 与网关节点（`server-a`）的 `~/.ssh/config` 都用相同的 `ssh` 名（如 `server-a`、`server-b`、`server-c`、`server-d`、`server-e`），并为这些主机单独配无口令私钥，在对应 Host 块写 `IdentityFile <这把私钥>` 和 `IdentitiesOnly yes`（所在环境有 SSH 访问控制助手或证书的按环境说明做，有 `ACCESS_GATE` 时在网关节点以本人设备登录完成）。macOS 的 `UseKeychain yes` 在 `BatchMode=yes` 下是否可用未确认，只认下面验证命令的结果。
  - 验证命令（逐台验证，`<ssh名>` 填 `clusters.json` 里的 `ssh` 字段而非标签；`config.py` 设了 `EXTRA_PATH` 的加在 `PATH` 最前面；普通终端能 ssh 不代表桥里也能）：
    ```sh
    env -i HOME="$HOME" USER="$USER" LANG=en_US.UTF-8 PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" ssh -o BatchMode=yes -o ControlMaster=no -o ControlPath=none <ssh名> -- hostname
    ```
    若有经网关连的集群外主机，也在网关节点上用同样不带 `SSH_AUTH_SOCK`、带 `-o BatchMode=yes -o ControlMaster=no -o ControlPath=none` 的命令验证到各外部主机。
  - 通过标准：命令打印出对方主机名；报 `Permission denied (publickey)` 说明桥用不了这把钥匙，必须先处理再继续。
- [ ] **服务器各节点**（缺工具按 [README 各工具怎么装](../README.md#各工具怎么装) 安装，交互登录与首次提示确认 **需要人操作**）：确认远端依赖、首次运行确认、PATH 检查并按主机名设置 `HERDR_SESSION`。
  - 操作：
    1. 核对 `cluster-a` 各节点具备 `python3`（≥ 3.9）、`<HOME>/.local/bin/lark-cli`（及 `node` 在 `~/.local/bin` 或 PATH）、`<HOME>/.local/bin/claude`、`herdr`（PATH 或 `~/.local/bin/herdr`）、`crontab`（以及可选的 `codex`、`agy`、`tmux`）。在每台要开会话的服务器上，由人（**需要人操作**）先用桥会使用的参数各手动运行一次并确认首次提示后退出：`claude --dangerously-skip-permissions`，要用 Codex 时 `codex --dangerously-bypass-approvals-and-sandbox`，要用 agy 时 `agy --dangerously-skip-permissions`。
    2. 先备份再在 `~/.bashrc` 和 `~/.zshrc` 顶部（「非交互 shell 直接 return」之前）添加按 `hostname -s` 导出 `HERDR_SESSION` 的 `case` 语句。再在 Mac 上运行 `ssh <主机> -- command -v herdr`：能打印路径就行；找不到则在对应主机 rc 的「非交互直接 return」之前加 `export PATH="$HOME/.local/bin:$PATH"`。
    3. **若有经网关连的集群（`cluster-b`）**：在目标主机先备份登录 shell 的 rc，在「非交互直接 return」之前按主机名设好 `HERDR_SESSION=<标签>`；运行 `HERDR_SESSION=<标签> herdr` 进去，按 `ctrl+b`、松开、按 `q` 脱离让 server 留在后台；再运行 `HERDR_SESSION=<标签> herdr workspace list`，列表为空就建一个 `HERDR_SESSION=<标签> herdr workspace create --cwd ~ --label work`（没有工作区会报 `no_herdr_workspace`；这类主机没有保活，重启后 **需要人操作** 再按后两步起一次 herdr）。
  - 通过标准：登录各节点后 `echo $HERDR_SESSION` 等于对应主机标签；`ssh <主机> -- command -v herdr` 输出路径；`cluster-b` 目标主机 `HERDR_SESSION=<标签> herdr workspace list` 输出至少一个工作区。
- [ ] **Mac 端**：编写 `router/clusters.json` 并执行只读检查。
  - 命令：
    ```sh
    cp router/clusters.example.json router/clusters.json
    ```
  - 编辑内容：按 [配置参考](config.md#3-routerclustersjson) 修改 `router/clusters.json`。`reach.server == "local"` 集群中每台主机的 `hostname` 填该机 `python3 -c 'import socket; print(socket.gethostname())'` 的输出。若 `cluster-b` 不能从 Mac 直连，删掉 `reach` 里的 `"mac"`，让 `check` 只经网关检查。若改动影响了 `groups_by: mac`，记得重启 Mac 桥（有任务在跑时用 `router/restart_when_idle.sh`）。
  - 验证命令：
    ```sh
    .venv/bin/python router/clusters.py list
    .venv/bin/python router/clusters.py check cluster-a
    ```
    （如有 `cluster-b`，同样执行 `.venv/bin/python router/clusters.py check cluster-b`。）
  - 补充核对：
    - `clusters.py check` 的飞书连通性只认 HTTP 200 或 404。若显示「还缺」但确定网络通畅，在对应主机上手动运行 `curl -sI https://open.larksuite.com/`（飞书用 `https://open.feishu.cn/`）查看返回码，并把结果报告给用户。
    - 若 `reach.server == "local"` 的集群有多台共用 `/home` 节点，必须手动验证跨节点 `flock`（`clusters.py check` 不自动检查，详见 [远端服务器与服务器桥](setup-server.md#51-架构选举与共享目录中转)）：在节点 1 持锁 60 秒，60 秒内在节点 2 加非阻塞排他锁，节点 2 报 `BlockingIOError` 才可用多节点；若也打印 `locked`，只能改为单节点。
  - 通过标准：`list` 每集群输出一行；`check` 末行输出 `== 结论：可以用。` 且退出码 0（`codex`、`agy`、`tmux` 为可选，未装只提示不算缺）；多节点共用 `/home` 时跨节点 `flock` 验证通过。
- [ ] **若存在 `groups_by: "mac"` 的主机（Mac 端 + 需要人操作粘贴 Mac 机器人 Secret）**：给主机存 Mac 机器人凭据。
  - 命令：
    ```sh
    .venv/bin/python router/remote_lark_setup.py --host <标签> --no-browser
    ```
  - 通过标准：主机 `~/.config/lark-bridge/app.json`（0600）写入成功。
- [ ] **需要人操作（浏览器 / 开发者后台）**：创建第二个飞书应用（服务器机器人）。
  - 操作：与 Mac 机器人相同步骤创建全新企业自建应用、开启机器人与相同权限、配置长连接订阅 `im.message.receive_v1` 并发布。不得复用 Mac 机器人的 `<APP_ID>`。
  - 注意：若后台保存「使用长连接接收事件」时提示未检测到连接，先跳过，等后面的 `push` 和 `keepalive` 完成（主节点会起 `event consume`）后，再回后台保存事件订阅并发布新版本，然后再配对。
  - 通过标准：人提供新的 `<SERVER_APP_ID>` 和对应 App Secret。
- [ ] **Mac 端 + 需要人操作（粘贴 Secret）**：写入服务器机器人凭据并拿到配对码。
  - 命令：
    ```sh
    .venv/bin/python router/server_bot_setup.py --app-id <SERVER_APP_ID>
    ```
    （飞书国内版加 `--brand feishu`，默认 `lark`，和 `LARK_BRAND` 一致；不自动开浏览器加 `--no-browser`。）
  - 通过标准：输出「✅ 配好了。新机器人的凭据存在服务器上你家目录的 …」并打印 8 位配对码（30 分钟有效）。
- [ ] **Mac 端**：推送服务器桥代码与渲染配置。
  - 命令：
    ```sh
    .venv/bin/python router/server_deploy.py push --app-id <SERVER_APP_ID> [--bot-name <服务器机器人显示名>] --dry-run
    .venv/bin/python router/server_deploy.py push --app-id <SERVER_APP_ID> [--bot-name <服务器机器人显示名>]
    ```
    （按需附加 `--frontdesk-node server-a`、`--input-open`、`--host server-a`。`--bot-name` 只在 `server_deploy.py push` 上有，`server_bot_setup.py` 没有；填与开发者后台应用名一字不差的显示名，最多 40 字，不能有引号、反斜杠或换行；可以不填，只在桥未知机器人 open_id 时用来认群里的 @，第一次建群后会自动学到。每次 `push` 都会重新生成服务器 `config.py`，手改会被覆盖，要填 `--bot-name` 就每次都带。）
  - 通过标准：正式 `push` 输出 `{"ok": true, "files": <文件个数>, "replaced": <被替换的文件数>, "backup": ".prev-<时间>" 或 null}`，退出码 0（`--dry-run` 只打印文件数和渲染配置）。
- [ ] **Mac 端**：在各节点启动保活与 `@reboot` 任务。
  - 命令：
    ```sh
    .venv/bin/python router/server_deploy.py keepalive --hosts server-a,server-b,server-c
    ```
  - 通过标准：每台节点 JSON 均为 `"ok": true`（已在跑时 `"boot"` 里为 `"already": true`），`"cron"` 里 `"added": true`（已有这一行时 `"added": false`），退出码 0。
- [ ] **需要人操作（手机飞书）**：完成服务器机器人配对并验证 `/ping`。
  - 操作：
    1. 私信服务器机器人 8 位配对码（过期可用 `.venv/bin/python router/server_bot_setup.py --pair` 重取）。通过标准：回复「配对好了：…」。
    2. 私信服务器机器人 `/ping`。通过标准：回复 `pong：服务器桥正常，主节点是 server-?。前台空闲。`。
- [ ] **服务器任一节点**：检查节点集群状态与主节点唯一性。
  - 命令：
    ```sh
    python3 ~/.local/share/lark-bridge-server/router/server_bridge.py status
    ```
  - 通过标准：每个节点「心跳 N 秒前」（N < 90），恰好一个标「（主）」，且只有主节点的事件总线是 `running`。
- [ ] **服务器 `server-b` + 需要人操作（手机飞书）**：端到端验收远端会话群与跨桥派活。
  - 操作：
    1. 服务器桥启动满 60 秒后，在任一服务器节点运行以下命令，确认目标主机（此处为 `server-b`；只有一台服务器时换成那台的标签，并确保已写进 `clusters.json` 的 `auto_group`）的 `state` 为 `connected`（`server_bridge.py status` 不看主机连接，`clusters.py sessions` 无会话时只显示「（没有）」；须先确认已连上，否则第一次扫到时已在跑的会话会被记作基线，不自动建群）：
       ```sh
       python3 -c 'import json,os,time;d=json.load(open(os.path.expanduser("~/.local/share/lark-bridge-server/router/remote-links.json")));print(int(time.time()-d["updated"]),"秒前");[print(k,v.get("state"),v.get("connects"),v.get("disconnects")) for k,v in d["hosts"].items()]'
       ```
       看到该主机为 `connected` 后，再（**需要人操作**）在 `server-b`（位于 `auto_group`；不在 `auto_group` 的主机需私信服务器机器人 `/group <标签>/<名字>`）的 herdr 里启动一个 Claude Code 会话（例如在 Mac 运行 `herdr --remote server-b --session server-b` 新开标签页，执行 `claude`；手动开的会话不会自动回答信任提示，新目录要在终端里选「Yes, I trust this folder」）。通过标准：服务器机器人自动建群（群名 `<主机标签>/<会话名> · <目录名>`，默认只出不进）。
    2. 人在群里发 `/input on`，再发 `@服务器机器人 回复 hi`。通过标准：消息打进终端并贴回绿色结果卡。
    3. 人私信 Mac 机器人时把要求写明确，例如「用 ask.py 让 `server-b/<名字>` 回一句 hi」（不要在 Claude Code 等 agent 会话里直接跑 `ask.py --frontdesk`，进程树里检测到 agent 会话且 cwd 不是 `WORKDIR` 会报 `--frontdesk 只能由 Lark 前台调用`）。通过标准：服务器群出现灰色派活记录并贴回结果卡；前台侧 `ask.py` 输出（可让前台在回复里贴出）包含 `"via_server": true` 且 `outcome` 为 `delivered`（未开 input 时为 `refused:remote_read_only`）；目标属于 `groups_by: "server"` 时，Mac 的 `ask.py` 直接经 ssh 交给服务器，不写 Mac 的 `router/asks/`，派活记录在服务器 `~/.local/share/lark-bridge-server/router/asks/done/`。
- [ ] **服务器主节点 + 需要人操作（手机飞书）**：验证停主节点与故障切换（只有一台服务器时没有故障切换，跳过此项）。
  - 命令（在当前主节点执行，不要在 herdr 标签页里按 Ctrl-C，否则连外层 `run-node.sh` 循环一起退出，需要重跑 `server_deploy.py keepalive` 或在标签页重跑 `run-node.sh`）：
    ```sh
    pkill -TERM -u "$(id -u)" -f '^python3 server_bridge.py run --node <节点>$'
    ```
    （或对那个 `server_bridge.py run` 的 python 进程执行 `kill -TERM <pid>`。）
  - 随后在任一节点运行：
    ```sh
    python3 ~/.local/share/lark-bridge-server/router/server_bridge.py status
    ```
    待新主节点长连接恢复后，由人在手机私信服务器机器人 `/ping`。
  - 通过标准：另一台节点 5 秒内抢锁接任主节点（备用节点每 5 秒试一次锁），接任后再过 20–40 秒长连接恢复（这段时间发的消息可能收不到）；原主节点的 `run-node.sh` 在 10 秒后重新拉起（退出码 2 或 3 除外）；`status` 显示新主节点；私信 `/ping` 返回新主节点名。
- [ ] **服务器节点 + 需要人操作（重启节点）**：验证服务器节点重启自启（`@reboot`）。
  - 操作：重启一台运行服务器桥的节点（例如一台从节点）；等机器开机 1–2 分钟后，在任一节点运行：
    ```sh
    python3 ~/.local/share/lark-bridge-server/router/server_bridge.py status
    ```
  - 通过标准：被重启节点的服务器桥自动拉起并恢复心跳（N < 90）。（可选：只有用户有权限、也愿意重启服务器时才做，没有就跳过这一项并在报告里注明。`boot.sh` 和 `run-node.sh` 开头已补 `export PATH="$HOME/.local/bin:$PATH"`，但真实重启后的自启还没验证过，见 [README 哪些功能还在做](../README.md#哪些功能还在做)；不重启时至少确认 `crontab -l` 里有 `@reboot …/boot.sh # lark-bridge-server` 这一行。如节点重启后未自启，检查 `~/.local/share/lark-bridge-server/boot.log` 并向用户报告。）
- [ ] **（仅配了 `ACCESS_GATE` 时，需要人操作；没有访问控制工具即普通 ssh 时，`router/config.py` 保持 `ACCESS_GATE = {}`，跳过此项即 README 验收第 30 项）**：验证访问控制拒绝与恢复。
  - 操作：触发一次访问控制拒绝，查看服务器机器人私信，按提示处理后回复「好了」。
  - 通过标准：服务器机器人仅私信一次「【server-a 网关】…」和原话；回复「好了」后只再试一次连接。
