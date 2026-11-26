# 配置文件参考

本仓库所有本地配置均被 `.gitignore` 排除，且不包含任何 App Secret 或私钥。

---

## 1. `router/config.py`（Mac 端）

通过普通 `import config` 加载。多数地方通过 `common.setting(name, default)` 读取，但 `LARK_CLI`、`LARK_PROFILE`、`USER_OPEN_ID`、`APP_ID`、`CLAUDE`、`WORKDIR` 在部分模块直接访问属性，缺失会抛 `AttributeError`。离线测试加载的是 `router/config.example.py`，新增配置项必须同步写入模板。

自检脚本（`tools/preflight.py`、`tools/check_bot.py`）不执行 `config.py`，按字面量读取配置，另外认 `str(Path.home() / "a" / "b")` 这一种写法。`APP_ID`、`USER_OPEN_ID` 的值里含 `example`、`xxxx`、`<`、`your_` 的一律算未填；`LARK_PROFILE`、`LARK_CONFIG_DIR` 只检查非空，`LARK_CLI` 只由 check-bot 检查非空。

### 1.1 模板中的配置项（`router/config.example.py`）

| 名字 | 含义 | 示例 | 必填 | 使用方 |
|---|---|---|---|---|
| `LARK_CLI` | `lark-cli` 绝对路径（后台进程不走 shell PATH） | `"/opt/homebrew/bin/lark-cli"` | 是（字面量） | Mac 桥、会话脚本、check-bot |
| `LARK_PROFILE` | `lark-cli config init --name` 指定的 profile 名 | `"<PROFILE>"` | 是（非空字面量） | 同上 |
| `LARK_BRAND` | `"lark"`（Lark 国际版）或 `"feishu"`（飞书），默认 `"lark"`；决定连通性探测 `open.larksuite.com` 还是 `open.feishu.cn`，`push` 时一并写进服务器配置 | `"lark"` | 否（飞书租户必须改成 `"feishu"`） | `router/config.example.py` |
| `LARK_CONFIG_DIR` | 该 profile 对应的 `LARKSUITE_CLI_CONFIG_DIR` | `str(Path.home() / ".config" / "lark-bridge-cli")` 或绝对路径字面量 | 是 | 同上 |
| `APP_ID` | Mac 机器人 App ID（公开标识，不是 Secret） | `"<APP_ID>"` | 是（`cli_` 前缀真实字面量） | Mac 桥；`push` 时写入服务器 `MAC_APP_ID` |
| `USER_OPEN_ID` | 你在 Mac 机器人下的 `open_id`；私信只认它，建群时为群主 | `"<YOUR_OPEN_ID>"` | 是（`ou_` 前缀真实字面量） | Mac 桥 |
| `BOT_NAME` | 机器人显示名；未知机器人 open_id 时按此名识别 @；`push` 时写入服务器 `MAC_BOT_NAME` | `"<BOT_NAME>"` | 否（默认 `""`） | Mac 桥、服务器桥 |
| `CLAUDE` | `claude` 绝对路径 | `"/opt/homebrew/bin/claude"` | 是 | Mac 桥、`spawn_worker.py` |
| `WORKDIR` | 前台工作目录（`--resume` 与 `--frontdesk` 依赖固定路径） | `Path("<CODE_DIR>/frontdesk")` | 是 | Mac 桥、`ask.py`、`spawn_worker.py` |
| `PARENT_SESSION` | 可选：前台首轮从此会话 fork（`/new` 后不 fork） | `""` | 否 | Mac 前台（Claude） |
| `CLAUDE_PERMISSION_ARGS` | 每个 claude 进程的权限参数 | `["--dangerously-skip-permissions"]` | 否 | Mac；`push` 时复制到服务器 |
| `FRONTDESK_KIND` | Mac 前台默认引擎（`"claude"` 或 `"agy"`）；`state.json` 中 `/frontdesk` 的选择优先级更高 | `"claude"` | 否 | Mac 前台 |
| `AGY` | `agy` 绝对路径；Mac 上为空时，前台和 `/quota` 按同一规则找：先 PATH，再 `~/.local/bin/agy`（`router/common.py` `agy_path`）；服务器渲染出的 config 固定写 `~/.local/bin/agy` | `""` | 否 | Mac 前台、`quota.py` |
| `FRONTDESK_MODEL`、`FRONTDESK_EFFORT` | Claude 前台每轮的 `--model` / `--effort`，空则沿用 Claude Code 默认 | `"claude-opus-5-5"`, `"xhigh"` | 否 | 两边 |
| `FRONTDESK_AGY_MODEL`、`FRONTDESK_AGY_EFFORT` | agy 前台模型与强度 | `"gemini-4-neon"`, `"xhigh"` | 否 | Mac 前台 |
| `FRONTDESK_AGY_TIMEOUT` | agy 前台单轮最长秒数（`--print-timeout`）；Claude 前台不限时 | `7200` | 否 | Mac 前台 |
| `NEW_SESSION_MODEL`、`NEW_SESSION_EFFORT` | `spawn_session.py`（claude）和 `spawn_worker.py` 默认值 | `"claude-opus-5-5"`, `"xhigh"` | 否 | 两边 |
| `NEW_CODEX_MODEL`、`NEW_CODEX_EFFORT` | `--kind codex` 默认值 | `"gpt-6.2-astra"`, `"xhigh"` | 否 | 两边 |
| `NEW_AGY_MODEL`、`NEW_AGY_EFFORT` | `--kind agy` 默认值 | `"gemini-4-neon"`, `"xhigh"` | 否 | 两边 |
| `CODEX_EXTRA_ARGS` | codex 新会话额外参数（关闭启动更新提示） | `["-c", "check_for_update_on_startup=false"]` | 否 | 两边 |
| `AGY_EXTRA_ARGS` | agy 新会话额外参数 | `[]` | 否 | 两边 |
| `STYLE_SKIP_GROUPS` | 跳过设头像与打标签的群 key（如 `"w1/名字"`） | `()` | 否 | `group_style.py` |
| `WORKDOC_FOLDER_TOKEN` | 可选：工作文档默认建在此云盘文件夹下（`--parent-token`） | `""` | 否 | `workdoc.py` |
| `REDACT_FILES` | 额外本地密钥文件列表；其中 ≥ 8 字符的值外发前换为 `[已隐藏]` | `[]` | 否 | 所有外发消息 |
| `EXTRA_PATH` | 插入到两个 LaunchAgent `PATH` 最前面的目录列表 | `[]` | 否 | `autostart.py` |
| `FFMPEG` | `ffmpeg` 命令名或路径 | `"ffmpeg"` | 用语音时 | `voice.py` |
| `ASR_MODULE` | 语音转文字本地模块名（提供 `transcribe(wav_path) -> str`）；`""` 为关闭 | `""`（模板默认，关闭；启用时填 `"asr_local"`） | 否 | `voice.py` |
| `ASR_KEY_FILE` | 语音模块的 key 文件（chmod 600，同时参与外发精确脱敏） | `None` | 否 | `voice.py`、脱敏 |
| `ACCESS_GATE` | 可选的 SSH 访问控制配置（见第 4 节）；`{}` 表示普通 ssh | `{}` | 否 | Mac 远端；`push` 时复制到服务器 |
| `REMOTE_GROUPS` | 自动从 `clusters.json` 计算 Mac 负责建群的主机，无需手填 | 自动 | — | Mac 远端 |

### 1.2 模板里注释掉、一般不用填的可选配置项

| 名字 | 含义 |
|---|---|
| `FRONTDESK_MEMORY_DIR` | agy 前台合并的前台记忆目录（默认 `<HOME>/.claude/projects/<WORKDIR 中非字母数字换为 ->/memory`） |
| `USER_LARK_CONFIG_DIR` | 标签授权所在的 `lark-cli` 目录 |
| `DISPLAY_TZ` | `/quota` 显示重置时间所用的时区（IANA 名）；不设用本机时区，`push` 时写进服务器 config |

Mac 上一般不手设 `REMOTE_HOSTS`（若设置会覆盖 `clusters.json` 作为远端主机表）；`REMOTE_INPUT_DEFAULT` 不设等价于 `False`。

另有两个可选的本机规则文件（不进仓库，可以不建）：`router/ROUTER.local.md`（Mac 前台每轮读 `ROUTER.md` 后紧接着读它）和 `router/SERVER_ROUTER.local.md`（服务器前台读 `SERVER_ROUTER.md` 后读它，`server_deploy.py push` 会一起推到服务器）。

---

## 2. `herdr.local.json`

位于 `<CODE_DIR>/herdr.local.json`，从 `herdr.example.json` 复制：

```json
{
  "executable": "herdr",
  "session": "lark",
  "allowed_workspace_ids": ["w1"],
  "spawn_workspace_id": "w1",
  "spawn_cwd": "<HOME>/work"
}
```

| 字段 | 含义 | 必填 |
|---|---|---|
| `executable` | `herdr` 可执行文件路径，建议填绝对路径（缺省 `"herdr"`） | 否 |
| `session` | 桥专用的 herdr server 会话名；调用时强制设 `HERDR_SESSION=<session>` | 是 |
| `allowed_workspace_ids` | 允许桥读写的白名单工作区 ID 列表 | 是（非空） |
| `spawn_workspace_id` | `spawn_session.py` 新开标签页所在工作区，必须在白名单内（缺省白名单首项） | 否 |
| `spawn_cwd` | 新会话默认工作目录（缺省 `WORKDIR`，再缺省家目录） | 否 |

配置无效时返回错误码（`herdr_local_config_missing`、`herdr_local_config_invalid_json`、`herdr_local_config_incomplete`、`spawn_workspace_not_allowlisted`），桥会整体关闭会话群功能（日志 `groups disabled: <错误码>`），但私信前台照常运行。

---

## 3. `router/clusters.json`

Mac 与服务器共用同一份文件（Mac 放 `<CODE_DIR>/router/clusters.json`，`server_deploy.py push` 自动推送到服务器），不含任何凭据。直接从仓库里的 `router/clusters.example.json` 复制一份再修改：

```sh
cp router/clusters.example.json router/clusters.json
```

配置示例（按本文的主机名写；仓库里的 `router/clusters.example.json` 用的是 `node1`、`node2`、`gpu1` 等名字，`_doc` 是一组说明文字）：

```json
{
  "_doc": "说明文字；以 _ 开头的顶层键都被忽略",
  "cluster-a": {
    "hosts": {
      "server-a": {"ssh": "server-a", "hostname": "<server-a 的主机名>"},
      "server-b": {"ssh": "server-b", "hostname": "<server-b 的主机名>"},
      "server-c": {"ssh": "server-c", "hostname": "<server-c 的主机名>"}
    },
    "herdr_session": "{host}",
    "shared_home": true,
    "reach": {"server": "local", "mac": "ssh"},
    "groups_by": "server",
    "auto_group": ["server-b"]
  },
  "cluster-b": {
    "hosts": {
      "server-d": {"ssh": "server-d"},
      "server-e": {"ssh": "server-e"}
    },
    "herdr_session": "{host}",
    "shared_home": true,
    "reach": {"server": "ssh@server-a", "mac": "ssh"},
    "groups_by": "server",
    "auto_group": ["server-d", "server-e"]
  }
}
```

### 3.1 字段与校验规则

| 字段 | 含义 | 校验与说明 |
|---|---|---|
| 集群名（顶层键） | 也用作飞书「位置」标签名 | 匹配 `^[a-z][a-z0-9-]{0,31}$`，值须为对象（否则 `bad_cluster:<名>`）；`_` 开头跳过 |
| `hosts` | `{标签: {...}}`，标签用于群名、`--host`、`/group 标签/会话` | 非空对象（否则 `no_hosts:<集群>`）；标签全局唯一（否则 `duplicate_host:<标签>`） |
| `hosts.<标签>.ssh` | ssh 目标名，**Mac 与网关节点共用同一个名字** | 必填，匹配 `^[A-Za-z0-9][A-Za-z0-9.-]{0,62}$`（否则 `bad_host:<集群>/<标签>`） |
| `hosts.<标签>.hostname` | 可选；`reach.server == "local"` 集群节点靠它认出自己 | 填这台机器的主机名（服务器上 `python3 -c 'import socket; print(socket.gethostname())'` 的输出；缺省用标签本身）；服务器桥和 `clusters.py check` 统一按此比对：完全相同，或第一个点之前的短名相同，都算匹配 |
| `groups_by` | 群归哪一边管理 | 只能为 `"mac"` 或 `"server"`（否则 `bad_groups_by:<集群>`） |
| `reach` | 每边如何到达该集群：`local`、`ssh` 或 `ssh@<节点>` | `groups_by` 对应的一边必须有 reach（`owner_cannot_reach`）；`ssh@<节点>` 目标须为唯一 `local` 集群中的主机（`bad_gateway`）；`reach.server == "local"` 集群最多一个（`two_local_clusters`）。`cluster-b` 示例里的 `"mac": "ssh"` 只用于 Mac 跑 `clusters.py check` 时直连检查；Mac 连不到就删掉 `"mac"`，check 只经网关检查 |
| `auto_group` | 新会话自动建群的主机标签列表 | 元素须属于本集群（`bad_auto_group`）；**仅影响服务器桥**，Mac 侧会对所有 `groups_by: "mac"` 主机自动建群 |
| `herdr_session` | herdr 会话名模板（默认 `"{host}"`） | 仅被 `clusters.py check` 用来比对登录后的 `HERDR_SESSION`；远端脚本实际总用标签 |
| `shared_home` | 说明性字段 | 当前无代码读取 |
| `until` | 可选，说明性截止日期 | 仅被 `clusters.py list` 打印，无代码强制 |

没有 `router/clusters.json` 时：Mac 桥安全退化（不管任何远端，本机群照常）；服务器侧导入这些脚本本身不会报错，但 `server_bridge.py run` 打印提示后以退出码 2 结束，`server_deploy.py push` 渲染配置时报错。

改了 `router/clusters.json` 之后：Mac 桥在启动时读一次 `groups_by: mac` 的名单，需要重启 Mac 桥（有任务在跑时用 `router/restart_when_idle.sh`）；服务器侧要重新 `server_deploy.py push` 并重启节点。

常见服务器拓扑对应写法：

- **基本约束**：`clusters.json` 里最多一个集群的 `reach.server` 是 `local`，服务器桥就跑在这个集群的节点上（`router/clusters.py` `server_nodes`）。该集群有多台节点时必须共用 `/home`（锁、中转目录和部署都放在共用家目录里；`shared_home` 字段目前没有代码读取）。
- **只有一台服务器**：`cluster-a` 只写这一台，`reach.server` 为 `local`，并把它写进 `auto_group`（验收表里的 `server-b` 换成这台的标签）。没有故障切换，跳过「停掉主节点」那一项验收。
- **几台不共用 `/home` 的服务器**：选一台当 `local` 集群（只写它自己），其余写成另一个集群，`reach.server` 写 `ssh@<那台的标签>`（只能从那台 ssh 过去）或 `ssh`（服务器桥所在节点能直接 ssh）。
- **服务器桥所在的集群（`reach.server` 为 `local`）必须保留 `"mac": "ssh"`**：Mac 上的 `server_bot_setup.py`、`server_deploy.py` 只认 Mac 能 ssh 到的那些节点，Mac 前台往服务器派活、开会话也经它们中转（`router/server_bot_setup.py`、`router/clusters.py`）。经网关连的集群才可以去掉 `"mac"`。
- **完全不用服务器桥**：只建 Mac 机器人，集群写 `"groups_by": "mac"`、`"reach": {"mac": "ssh"}`，由 Mac 桥通过 ssh 管这些主机的会话群。不需要第二个飞书应用，服务器桥的章节和验收都跳过。

### 3.2 `clusters.py` 命令

```sh
.venv/bin/python router/clusters.py list              # 也可不带参数
.venv/bin/python router/clusters.py check <集群名>     # 在 Mac 上跑，只读
.venv/bin/python router/clusters.py sessions          # 服务器桥看到的会话（经 ssh 问服务器桥）
```

- `list`：每集群一行，例如 `cluster-a：server-a, server-b, server-c；群归 server；到达 {'server': 'local', 'mac': 'ssh'}；自动建群 ['server-b']`。
- `check <集群名>`：经 `ssh -o BatchMode=yes` 逐台检查主机名、`herdr/claude/python3`（`codex`、`agy`、`tmux` 为可选，只提示不算缺）、`herdr --version`、登录后 `$HERDR_SESSION`、家目录文件系统及飞书连通性（按 brand 测 `open.feishu.cn` 或 `open.larksuite.com`）；`ssh@<节点>` 集群还会从网关节点逐台试连（删掉 `reach.mac` 则只经网关检查）。通过末行打印 `== 结论：可以用。`（退出 0），缺项打印 `== 结论：还缺：…`（退出 1），集群不存在退出 2。

---

## 4. `ACCESS_GATE`（可选 SSH 访问控制钩子）

当你的 SSH 依赖需要本人批准的 ProxyCommand 助手时配置；不配置（`{}`）则按普通 ssh 断线退避重连。`server_deploy.py push` 会把 Mac 配置中的 `ACCESS_GATE` 原样复制到服务器 config。中性测试示例见 `tests/_bootstrap.py`。

| 键 | 含义 | 必填 |
|---|---|---|
| `name` | 通知中的称呼，默认 `SSH 访问控制` | 否 |
| `prefix` | ssh stderr 上拒绝提示行的固定开头 | `prefix` 与 `refused_exit` 至少填一个，否则视为未配 |
| `refused_exit` | 拒绝时的退出码（如 `126`），无前缀行时也判为拒绝 | 同上 |
| `refusals` | `[[种类, 关键词, ...], ...]`，行内包含全部小写关键词即归入该类（首条命中为准，未命中为 `refused`）。种类仅限：`blocked`、`no_access`、`renew_required`、`approval_required`、`confirmation_required`、`signed_out`、`client_outdated`、`refused` | 否 |
| `status_command` | 可选：打印含 `auth_time` JSON 的命令；**仅用于 Mac 连接**，每 120 秒轮询一次，`auth_time` 变化即重连（`renew_required` 类另每 30 分钟重试一次） | 否 |
| `renew_command` | 可选：私信服务器机器人 `/renew` 时在网关节点运行一次 | 否 |
| `renew_words` | 可选：除 `/renew` 外，私信里也当作「发起续期」的词 | 否 |
| `notices` | 可选：Mac 群内各类拒绝文案（占位符 `{host}`、`{line}`） | 否 |
| `server_notices` | 可选：服务器机器人私信各类拒绝文案（占位符 `{gw}`、`{host}`、`{again}`） | 否 |
| `renew_reply` | 可选：发完批准链接后的附言，默认「按提示批准后回我「好了」，我再连一次。」 | 否 |

---

## 5. 服务器自动生成的 `config.py`

由 `router/server_bridge.py` 的 `render_config` 生成并经 `server_deploy.py push` 写到 `~/.local/share/lark-bridge-server/router/config.py`（0600）。每次 `push` 都会重新生成该文件，手改会被覆盖，不要手写。可本地预览：

```sh
.venv/bin/python router/server_bridge.py render-config --app-id <SERVER_APP_ID> [--bot-name <显示名>]
```

主要自动生成字段：

| 字段 | 来源与说明 |
|---|---|
| `SERVER_NODES`、`NODE` | 来自 `clusters.safe_server_nodes()`；运行时用 `socket.gethostname()` 按同样规则（全名相同或短名相同）匹配当前节点（不匹配为空串） |
| `LARK_CLI`、`CLAUDE` | `<HOME>/.local/bin/lark-cli`、`<HOME>/.local/bin/claude` |
| `AGY` | `<HOME>/.local/bin/agy`（服务器前台切 agy 和 `/quota` 用） |
| `LARK_PROFILE`、`LARK_CONFIG_DIR` | `"lark-bridge-server"`、`<HOME>/.config/lark-bridge/lark-cli/<NODE 或 unknown>` |
| `APP_ID`、`MAC_APP_ID`、`MAC_BOT_NAME`、`BOT_NAME` | `<SERVER_APP_ID>`、Mac 的 `APP_ID`（用于防混用）、Mac 的 `BOT_NAME`、`server_deploy.py push --bot-name`（可选，最多 40 字，不含引号、反斜杠或换行；要填需每次 `push` 都带） |
| `USER_OPEN_ID` | 运行时读 `~/.config/lark-bridge/server-owner.json` 的 `open_id`，未配对为空 |
| `WORKDIR` | `<HOME>/lark-bridge-frontdesk` |
| 模型与权限参数 | 从 Mac `config.py` 复制 `FRONTDESK_MODEL`、`FRONTDESK_EFFORT`、`FRONTDESK_KIND`、`FRONTDESK_AGY_*`、`NEW_*`、`*_EXTRA_ARGS`、`CLAUDE_PERMISSION_ARGS`、`ACCESS_GATE` |
| `REMOTE_HOSTS`、`REMOTE_GROUPS` | 来自 `clusters.safe_owned_hosts("server")`、`clusters.safe_auto_group("server")` |
| `REMOTE_INPUT_DEFAULT` | `push` 带 `--input-open` 时为 `True`，否则 `False` |
| `FRONTDESK_NODE` | `--frontdesk-node`；未传时取网关节点，无网关时取节点名按字母排序的第一个 |
| `ASR_MODULE` | 固定 `""`（服务器不处理语音） |
