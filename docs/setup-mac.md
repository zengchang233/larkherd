# Mac 端搭建指南

本文覆盖在 Mac 上从零搭好 Mac 机器人、Mac 桥、前台、专用 herdr 会话、自检、常驻及可选能力（语音、群样式与单聊菜单）的全部步骤。未特别说明时，命令均在 Mac 的 `<CODE_DIR>` 目录下运行。前置工具安装方式见 [README 各工具怎么装](../README.md#各工具怎么装)。

---

## 第 1 阶段：创建飞书应用与取 open_id

### 1.1 在开发者后台创建应用（需要人操作）

开发者后台地址：飞书 `https://open.feishu.cn/app`，Lark 国际版 `https://open.larksuite.com/app`（应用页为 `…/app/<APP_ID>/baseinfo`）。

1. 创建企业自建应用。
2. 在「添加应用能力」里启用「机器人」。
3. 在「权限管理」→「批量导入/导出权限」中导入以下 18 项应用身份（tenant）权限。只测试私信时可以先开前 3 项。
4. 在「事件与回调」里把订阅方式设为「使用长连接接收事件」，添加事件 `im.message.receive_v1`（不需要公网回调地址）。如果保存时提示未检测到连接，先做完下面第 2 阶段和第 1.2 节的 `event consume`，再回来保存。保存事件订阅之后，要再发布一个新版本才生效（`check-bot.sh` 看的是线上版本的事件订阅）。
5. 将应用可用范围设为包含你自己（以及需要拉进会话群的人），创建版本并发布；需要管理员审批的权限在审批通过后生效。

18 项 tenant 权限 JSON（直接导入）：

```json
{
  "scopes": {
    "tenant": [
      "im:message.p2p_msg:readonly",
      "im:message:send_as_bot",
      "im:message:readonly",
      "im:chat:create",
      "im:chat:update",
      "im:chat:delete",
      "im:chat:read",
      "im:chat.members:read",
      "im:message.group_at_msg:readonly",
      "im:message.group_at_msg.include_bot:readonly",
      "im:message.group_msg",
      "im:message.reactions:write_only",
      "im:message:update",
      "im:chat.top_notice:write_only",
      "docx:document",
      "docs:permission.member:create",
      "docs:document.media:upload",
      "board:whiteboard:node:create"
    ],
    "user": []
  }
}
```

权限与能力对照：

| 能力 | 对应权限 |
|---|---|
| 收私信、机器人回复、按 id 取消息与补收 | `im:message.p2p_msg:readonly`、`im:message:send_as_bot`、`im:message:readonly` |
| 创建、改名、解散会话群 | `im:chat:create`、`im:chat:update`、`im:chat:delete` |
| 查群信息与群成员 | `im:chat:read`、`im:chat.members:read` |
| 收群内对机器人的 @（含其他机器人 @） | `im:message.group_at_msg:readonly`、`im:message.group_at_msg.include_bot:readonly` |
| 群历史消息、群主不 @ 的斜杠命令 | `im:message.group_msg`（读取群内所有消息，较敏感，可能需要管理员审批） |
| 「已送达」OK 表情 | `im:message.reactions:write_only` |
| 更新卡片、群置顶 | `im:message:update`、`im:chat.top_notice:write_only` |
| 创建和编辑工作文档 | `docx:document` |
| 给本人和群授权文档 | `docs:permission.member:create` |
| 往文档上传图片和附件 | `docs:document.media:upload` |
| 在文档中创建画板 | `board:whiteboard:node:create` |

补充说明：

- 如果应用已开通 `im:chat`，它覆盖解散群、置顶和查成员，在 `im:chat:delete`、`im:chat.top_notice:write_only`、`im:chat.members:read` 无法单独开通时有 `im:chat` 也可行（实测经验，**未在代码确认**）。
- **群头像**：另需 tenant 权限 `im:resource:upload`（不开启则跳过头像功能，不影响其他功能）。
- **飞书标签（用户身份）**：另需用户身份权限 `im:feed_group_v1:read` 和 `im:feed_group_v1:write`，并在运行桥的机器上为该机器人做一次 `lark-cli auth login`（未授权时标签自动跳过，头像不受影响）。`auth login` 具体参数以 `lark-cli auth login --help` 为准。
- 记下 `<APP_ID>`（`cli_` 开头，公开标识）。`<APP_SECRET>` 只在初始化 `lark-cli` 时粘贴一次。

### 1.2 获取 `<YOUR_OPEN_ID>`（需要人操作）

`open_id` 是人在某个应用下的标识（`ou_` 开头），同一个人在不同应用下不同。

方式一（推荐，顺便让后台的长连接校验通过）：先完成下面第 2 阶段的 `lark-cli` profile 初始化，然后在终端运行（具体参数以 `lark-cli event consume --help` 为准）：

```sh
export LARKSUITE_CLI_CONFIG_DIR=<HOME>/.config/lark-bridge-cli
lark-cli --profile <PROFILE> event consume im.message.receive_v1 --as bot --timeout 5m
```

在手机飞书给 Mac 机器人发一句话，输出里的 `sender_id` 即 `<YOUR_OPEN_ID>`，看到事件后按 Ctrl-C 退出。

方式二：在开发者后台 API 调试台选择该应用，找一个带 `user_id_type` 参数的接口并设为 `open_id`，点击「复制 open_id」选择自己。

---

## 第 2 阶段：clone、虚拟环境与 lark-cli profile

### 2.1 clone 仓库

```sh
git clone <REPO_URL> <CODE_DIR>
cd <CODE_DIR>
```

公开仓库顶层仅允许 `router tools tests assets scripts docs frontdesk README.md .gitignore check.sh test.sh check-bot.sh herdr.example.json LICENSE *.example.json`。`frontdesk/` 由 `frontdesk/.gitkeep` 建出。

`<CODE_DIR>` 建议放在 `~/work` 这类普通目录，不要放在 macOS 的「文稿」「桌面」「下载」里。桥由 LaunchAgent 在后台拉起，这几个目录受 macOS 隐私保护，后台进程访问可能被拦。

### 2.2 创建 venv

```sh
python3 -m venv .venv
.venv/bin/python --version      # 预期 Python 3.9 或更高
```

不需要 `pip install`：桥只使用 Python 标准库，仓库没有 requirements 文件。`check.sh`、`test.sh`、`check-bot.sh` 优先调用 `.venv/bin/python`，没有 `.venv` 时自动改用系统的 `python3`；`router/start.sh`、`stop.sh`、`restart_when_idle.sh` 优先使用 `${BRIDGE_PYTHON:-<CODE_DIR>/.venv/bin/python}`，不存在时同样回退到 `python3`。

### 2.3 初始化 lark-cli profile（需要人操作粘贴 Secret）

```sh
export LARKSUITE_CLI_CONFIG_DIR=<HOME>/.config/lark-bridge-cli     # 就是 config.LARK_CONFIG_DIR，单独一个目录
lark-cli config init --help                                       # 先看本机版本支持的参数
lark-cli config init --app-id <APP_ID> --app-secret-stdin --brand feishu --name <PROFILE>
# 从标准输入读 Secret：粘贴后回车，若未立即结束再按 Ctrl-D
```

- `--brand`：飞书填 `feishu`，Lark 国际版填 `lark`。后面 `router/config.py` 里的 `LARK_BRAND` 要填同一个值（模板默认 `"lark"`）。
- 上述四个参数已在 `lark-cli 1.0.69` 验证，其他参数以 `--help` 为准。
- 成功标准：`$LARKSUITE_CLI_CONFIG_DIR/config.json` 存在，其中 `apps` 有一项 `name` 等于 `<PROFILE>` 且 `appId` 等于 `<APP_ID>`。
- 以后在终端手动执行 `lark-cli` 时，都要先设置同样的 `LARKSUITE_CLI_CONFIG_DIR` 并带 `--profile <PROFILE>`。桥内部调用时会自动清理继承的 `LARK*`、`FEISHU*` 变量再设为该目录。

---

## 第 3 阶段：编写 `router/config.py`

从模板复制：

```sh
cp router/config.example.py router/config.py
```

逐项填写核心配置（全部字段见 [配置参考](config.md#1-routerconfigpymac-端)）：

```python
LARK_CLI = "/opt/homebrew/bin/lark-cli"             # `which lark-cli` 的结果，绝对路径
LARK_PROFILE = "<PROFILE>"
LARK_CONFIG_DIR = "<HOME>/.config/lark-bridge-cli"  # 或保持模板的 str(Path.home() / ".config" / "lark-bridge-cli")
APP_ID = "<APP_ID>"
USER_OPEN_ID = "<YOUR_OPEN_ID>"
BOT_NAME = "<BOT_NAME>"
CLAUDE = "/opt/homebrew/bin/claude"                 # `which claude`，绝对路径
WORKDIR = Path("<CODE_DIR>/frontdesk")              # 模板里是 Path.home() / "lark-cc-bridge" / "frontdesk"，按实际 clone 位置改
```

注意事项：

- 自检脚本（`tools/preflight.py`、`tools/check_bot.py`）不执行 `config.py`，按字面量读取配置，另外认 `str(Path.home() / "a" / "b")` 这一种写法，因此模板里的 `LARK_CONFIG_DIR` 写法会被当成已填。不要写其他运行时表达式。
- `APP_ID`、`USER_OPEN_ID` 的值里含 `example`、`xxxx`、`<`、`your_` 的一律算没填（`LARK_PROFILE`、`LARK_CONFIG_DIR` 只检查非空）。模板自带的 `APP_ID = "cli_example0000"` 和 `USER_OPEN_ID` 示例值会被自检报成未填，必须换成真实值。
- 模板已包含 Mac 前台切换 agy 的配置项（`FRONTDESK_KIND`、`AGY`、`FRONTDESK_AGY_MODEL`、`FRONTDESK_AGY_EFFORT`、`FRONTDESK_AGY_TIMEOUT`），按需修改即可。
- `router/config.py` 不放任何秘密，且已被 `.gitignore` 排除。
- 本机的具体主机名、会话名和个人约定可以写在同目录的 `router/ROUTER.local.md`（不进仓库，可选，可以不建）；仓库里的 `router/ROUTER.md` 只保留通用规则。

---

## 第 4 阶段：专用 herdr 会话与前台目录

### 4.1 启动专用 herdr server 并建白名单工作区

桥使用独立的 herdr 会话名（例如 `lark`），与你日常的默认会话隔开。

1. 启动 herdr server（若直接安装第 6 阶段的 LaunchAgent 会自动拉起，但 `autostart.py install` 要求先有 `herdr.local.json`）：
   ```sh
   HERDR_SESSION=lark herdr server
   ```
   参考服务器端检查方式，`HERDR_SESSION=lark herdr status server` 输出 `status: running` 即表示运行中。
2. 创建白名单工作区并查出 `workspace_id`：
   ```sh
   mkdir -p <HOME>/work
   HERDR_SESSION=lark herdr workspace create --cwd <HOME>/work --label work --no-focus
   HERDR_SESSION=lark herdr workspace list        # 看 workspace_id，例如 w1
   ```
   工作区 ID 由 herdr 分配，以 `workspace list` 输出为准。
3. 复制并编写 `<CODE_DIR>/herdr.local.json`（已被 `.gitignore` 排除）：
   ```sh
   cp herdr.example.json herdr.local.json
   ```
   仓库版模板内容：
   ```json
   {
     "executable": "herdr",
     "session": "lark",
     "allowed_workspace_ids": ["w1"],
     "spawn_workspace_id": "w1",
     "spawn_cwd": "<HOME>/work"
   }
   ```
   建议把 `executable` 改成 `which herdr` 的绝对路径，避免后台进程找不到可执行文件。
4. 本地查看该会话可使用 `herdr --session lark`（远端用法为 `herdr --remote <host> --session <host>`）。

### 4.2 确认前台工作目录

`WORKDIR` 目录必须存在且后续不要更改路径：Claude Code 的 `--resume` 按当前目录查找会话，`ask.py --frontdesk` 检测到调用者来自 agent 会话时也靠 cwd 等于 `WORKDIR` 识别前台。如不存在则创建：

```sh
mkdir -p <CODE_DIR>/frontdesk
```

---

## 第 5 阶段：只读自检与离线测试

### 5.1 `./check.sh`（只读自检）

```sh
./check.sh            # 调用 .venv/bin/python（无 .venv 时用 python3）运行 tools/preflight.py
./check.sh --json     # 完整 JSON
./check.sh --require-config   # 还有未填项时也返回 1
```

检查内容：Python ≥ 3.9、当前 shell 的 PATH 中存在 `herdr` 和 `lark-cli`、9 个 herdr 子命令 `--help` 可跑、`config.py` 关键字段。不运行 Claude，不发消息。

- 新 clone 还没有 `router/config.py` 时，会提示 `router/config.py (copy router/config.example.py and fill it in)`，不报错退出。
- 仓库里没有 `vendor/upstream-files.sha256.json` 或 `upstream/` 时，`upstream_files_unchanged` 标为 skipped 并算通过，不再报错。
- 全部通过时每条检查行以 `OK` 开头、`Pending bridge fields: none`、退出码 0；最后两行 `Claude setup: …` 和 `Use check-bot.sh …` 是固定说明。
- 注意：`./check.sh` 检查的是当前 shell 的 PATH，而不是 LaunchAgent 的 PATH。

### 5.2 `./test.sh`（离线测试）

```sh
./test.sh             # cd <CODE_DIR>; PYTHONDONTWRITEBYTECODE=1 <python> -m unittest discover -s tests -v
```

测试不读取真实 `config.py` 和 `clusters.json`（由 `tests/_bootstrap.py` 替换为 `config.example.py` 和 `tests/clusters.test.json`），不联网。退出码 0、输出里有 `Ran N tests` 和 `OK` 即通过。

### 5.3 `./check-bot.sh`（只读核对机器人后台配置）

```sh
./check-bot.sh                    # 运行 tools/check_bot.py
./check-bot.sh --output <文件>     # 另存选定的非秘密字段
```

使用 `config.py` 中的配置以机器人身份查询应用元数据和线上版本 `event_infos`，不发消息也不走 OAuth。通过标准：输出 JSON 中 `dm_required_scopes_present: true`、`required_unmatched_scopes: []`、`message_receive_event_subscribed: true`、`event_subscription_verification: "verified_current_online_version"`。

- `tools/check_bot.py` 读取仓库里的 `docs/lark-permissions-full.json`（18 项）与 `docs/lark-permissions-dm.json`（前 3 项）。
- 读应用信息观察到不需要额外权限。脚本不转出 lark-cli 的原始报错，失败时只打印 `{"ok": false, "error": "application_info_request_failed_exit_<N>"}`；要看完整报错（含开通权限的链接），在终端手动跑一次同样的请求：`LARKSUITE_CLI_CONFIG_DIR=<LARK_CONFIG_DIR> <LARK_CLI> --profile <PROFILE> api GET /open-apis/application/v6/applications/<APP_ID> --as bot --params '{"lang":"zh_cn"}' --json`。

---

## 第 6 阶段：启动桥、联调与 LaunchAgent 常驻

### 6.1 手动启停与查看状态

```sh
router/start.sh                         # = service.py start
.venv/bin/python router/service.py status
router/stop.sh                          # = service.py stop
```

预期输出：

- `start`：stdout 输出 `{"status": "started", "pid": N, "keep_awake": true, "delivery_verified": false}`；已在运行时 `{"status": "already_running", "pid": N}`；装了自启后通过 launchd 启动输出 `{"status": "started", "pid": N, "via": "launchd", "delivery_verified": false}`。出错时 stderr 输出 `{"ok": false, "error": "<code>"}` 并退出 1（如 `bridge_exited_during_start_check_bridge_out`，此时查看 `router/bridge.out`）。
- `router/bridge.log`：应看到 `bridge up (pid N), bus was running: False, groups: True`（之前手动跑过 `event consume` 留下了事件总线时是 `True`，也算正常） 与 `consumer started (pid M)`。若出现 `groups disabled: …`，检查 `herdr.local.json`。
- `status`：`{"running": true, "pid": N}`。
- `stop`：`{"status": "stopped", "pid": N}`；若前台一轮等工作子进程仍在跑，会拒绝并报 `work_child_running_refusing_stop`。

### 6.2 首条消息联调（需要人操作）

1. 在手机飞书私信 Mac 机器人 `/ping`。预期回复 `pong：通路正常。当前空闲。`（不含「（会话群未启用）」）。
2. 发送一句普通任务。预期先回复回执卡片，随后收到前台回复卡片（Claude 为橙色、标题带模型名）。

### 6.3 安装 LaunchAgent 登录自启

也可以在仓库根目录用统一入口 `install.py` 一次完成工具检查、配置检查和登录自启安装，并用 `--check` 验证（再运行一次即升级，已加载且未变的 LaunchAgent 不会改动）：

```sh
python3 install.py --platform mac --dry-run
python3 install.py --platform mac
python3 install.py --platform mac --check
```

- **前提与 profile 检查**：运行前仍需手动完成飞书应用创建、`lark-cli config init`（要粘贴 App Secret，**需要人操作**）、获取 `<YOUR_OPEN_ID>`（`install.py` 不去取，示例值会被报成没填）以及填好 `router/config.py` 和 `herdr.local.json`。`install.py` 会只读检查 `lark-cli` 的 `config.json` 里的 `name` 和 `appId`，profile 不在就停下并给出要运行的命令：`LARKSUITE_CLI_CONFIG_DIR=<LARK_CONFIG_DIR> lark-cli config init --app-id <APP_ID> --app-secret-stdin --brand <LARK_BRAND> --name <LARK_PROFILE>`。
- **桥用的 Python（不用手建 `.venv`）**：按顺序定为 `BRIDGE_PYTHON` 环境变量 → 已装 LaunchAgent 里写的可用 Python（沿用以免改 plist 导致重启桥） → `<CODE_DIR>/.venv/bin/python`；不存在时自动运行 `python3 -m venv --without-pip .venv`（桥只用标准库，不装任何包；手动建了也没关系）。`--dry-run` 会列出「桥用的 Python：会新建：…venv…」。登录自启没起来时会报 ❌ 并以退出码 1 结束（例如 `❌ 登录自启：bridge 没起来（Bootstrap failed: 5）`）。
- **前台执行清单**：install.py 按 `router/config.py` 里的 `CLAUDE`、`AGY`、`WORKDIR` 写出 `router/frontdesk-exec.json`（权限 0600，含本机路径，不进仓库），前台每一轮都要读它。只更新代码不会生成这个文件，所以升级后也要再运行一次 `install.py --platform mac`；缺了它前台回私信会报 `manifest_missing`。
- **`--check` 预期 6 行全是 ✅**（缺 Python 时第 3 行写 `不存在：再运行一次 install.py --platform mac 会建 .venv`；缺前台执行清单时第 4 行写 `manifest_missing（前台每一轮都要它：再运行一次 install.py --platform mac 会写好）`）：

```
✅ 工具：齐了
✅ 配置：填好了
✅ 桥用的 Python：<CODE_DIR>/.venv/bin/python
✅ 前台执行清单：有
✅ 登录自启：herdr running；bridge running
✅ 桥：在跑（pid N）
```

如需直接用 `autostart.py` 安装，按下面步骤操作：

先确保 `herdr.local.json` 已就位，并先 `router/stop.sh` 停掉 6.1 手动启动的桥（否则 launchd 拉起的 `service.py run` 发现桥已在跑会直接以 0 退出，bridge 项不会是 `running`）；4.1 手动起的 `herdr server` 也先结束：在它的终端里按 Ctrl-C，或运行 `HERDR_SESSION=lark herdr server stop`（这时 LaunchAgent 还没装，可以这样停；装好之后就不要再对 `lark` 会话执行 `herdr server stop`）。再执行：

```sh
.venv/bin/python router/autostart.py install     # 写两个 plist 并加载
.venv/bin/python router/autostart.py status      # 无参数也是 status
.venv/bin/python router/autostart.py uninstall
```

工作区不会丢：它按 herdr 会话名存在 `~/.config/herdr/sessions/<会话名>/session.json`，与是谁起的 server 无关。server 正常停止时保存一次，再起来时按它恢复工作区和标签页。因此 4.1 手动起 `herdr server` 建好白名单工作区、再停掉交给 LaunchAgent，只要 `HERDR_SESSION` 一样，工作区（如 `w1`）仍在，`herdr.local.json` 不用改。恢复出来的是空的 shell 窗格，里面原来的 claude、codex、agy 不会自己回来，需按会话号接回（resume）。装好自启后仍可执行 `HERDR_SESSION=lark herdr workspace list` 核对；列表为空时按 4.1 建一个。

会在 `<HOME>/Library/LaunchAgents/<label>.plist` 写入并加载两个服务（先 herdr 后 bridge；已加载的先 `launchctl bootout` 再 `bootstrap`）：

| Label | ProgramArguments | 环境变量 | WorkingDirectory | 日志 |
|---|---|---|---|---|
| `local.lark-cc-bridge.herdr` | `[<herdr.local.json 的 executable 或 herdr>, "server"]` | `PATH`、`LANG=en_US.UTF-8`、`HOME`、`HERDR_SESSION=<session>` | `<HOME>` | `router/herdr-server.out` |
| `local.lark-cc-bridge.bridge` | `[<BRIDGE_PYTHON 或 <CODE_DIR>/.venv/bin/python>, "-u", "<CODE_DIR>/router/service.py", "run"]` | `PATH`、`LANG=en_US.UTF-8`、`HOME` | `<CODE_DIR>/router` | `router/bridge.out` |

服务属性：

- `RunAtLoad: true`、`KeepAlive: {"SuccessfulExit": false}`（崩溃自动拉起，正常退出如 `/stop` 不拉起）、`ThrottleInterval: 30`、`ProcessType: Interactive`。对 `local.lark-cc-bridge.herdr` 来说，手动执行 `herdr server stop` 属于正常退出，LaunchAgent 不会自动拉起（要再手动起，或重新登录 / 重启 Mac 时自动起）；因此不要对 `lark` 会话执行 `herdr server stop`，做实验请用别的会话名。
- `PATH` 固定为 `config.EXTRA_PATH` + `<HOME>/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin`。修改 `EXTRA_PATH` 后需重新运行 `autostart.py install`。
- 成功标准：`autostart.py status` 中两个 label 均为 `installed: true`、`loaded: true`、`state: running` 且有 `pid`。
- 运行条件：LaunchAgent 登录后才运行，Mac 需保持登录、接电源、不合盖；桥运行期间会附带 `caffeinate -is -w <桥 pid>` 防止空闲睡眠。

---

## 第 7 阶段：可选能力

### 7.1 语音转文字（`ASR_MODULE`）

语音处理链路：下载 `.opus` 到 `router/voice/<mid>.opus` → `ffmpeg -loglevel error -y -i <opus> -ac 1 -ar 16000 <wav>` → `importlib.import_module(config.ASR_MODULE).transcribe(Path(wav))`。

配置方法：

1. 自行编写本地模块 `router/asr_local.py`（提供 `transcribe(wav_path) -> str`）。该文件名已被 `.gitignore`、导出同步脚本和 `server_deploy.py push` 排除。
2. 在 `router/config.py` 中设置 `ASR_MODULE = "asr_local"`、`FFMPEG = "ffmpeg"`（若 `ffmpeg` 不在默认 LaunchAgent PATH，把目录加到 `EXTRA_PATH` 并重装 LaunchAgent）。
3. 语音服务的密钥放入 `chmod 600` 文件并填到 `ASR_KEY_FILE`。不要依赖环境变量，因为桥启动时会把进程环境替换为白名单；桥外发文字前会自动将 `ASR_KEY_FILE` 中 ≥ 8 字符的值替换为 `[已隐藏]`。
4. 自测命令：
   ```sh
   .venv/bin/python router/voice.py --file <音频文件>
   .venv/bin/python router/voice.py <message_id>
   ```
5. 未配置 `ASR_MODULE` 时，发语音会回复「语音转文字失败（RuntimeError），请再录一次或改发文字。」。`router/voice/` 下的音频文件没有自动清理逻辑。

### 7.2 群头像与飞书标签

1. （**需要人操作**）在开发者后台为机器人补开 `im:resource:upload`（群头像）以及用户身份权限 `im:feed_group_v1:read`、`im:feed_group_v1:write`（标签）。
2. 如需标签，在本机为该 profile 做一次用户授权（**需要人操作**，具体参数以 `lark-cli auth login --help` 为准）：
   ```sh
   LARKSUITE_CLI_CONFIG_DIR=<HOME>/.config/lark-bridge-cli lark-cli --profile <PROFILE> auth login --help
   ```
3. 为已有会话群补设头像和标签：
   ```sh
   .venv/bin/python router/group_style.py backfill --dry-run
   .venv/bin/python router/group_style.py backfill
   .venv/bin/python router/group_style.py tags
   ```
   `backfill` 每行输出一个 JSON `{"group", "tags", "avatar"}`。开了 `im:resource:upload` 时正常输出 `avatar: "ok"`，没开可跳过头像；未授权标签时 `tags: "skipped: no user authorization"`，不影响头像。

### 7.3 单聊快捷菜单（可选，需要人操作）

可在开发者后台给 Mac 机器人配底部单聊菜单，手机一点即发对应指令：

1. 打开应用的「机器人」→ 单聊菜单，添加菜单项，动作选「发送文字消息」。
2. 菜单项的发送文字必须与下表完全一致（不分大小写）：

| 菜单发送文字 | 等价私信命令 |
|---|---|
| `当前模型` | `/frontdesk` |
| `切到 Claude` | `/frontdesk claude` |
| `切到 Gemini` | `/frontdesk agy` |
| `额度` / `查询额度` / `剩余额度` | `/quota` |

3. 飞书限制：切换式菜单最多 3 个一级 × 5 个二级，悬浮式最多 5 × 10，每项最多 60 个字符。
4. 改完需创建并发布新版本才会生效。
