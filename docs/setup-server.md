# 远端服务器与服务器桥指南

本文说明如何在 Linux 服务器上准备环境、选择 Mac 直连或服务器桥模式，以及从零部署第二个机器人（服务器桥）、配置跨集群网关和 `ACCESS_GATE`。

---

## 1. 服务器前置准备

### 1.1 必装工具与系统要求

各工具官方安装方式见 [README 各工具怎么装](../README.md#各工具怎么装)。

- `python3` ≥ 3.9（位于非交互 PATH，远端脚本以 `python3 -u -c …` 启动；远端脚本本身兼容 3.8+，只用标准库）。
- `node` + `lark-cli`（服务器桥固定调用 `<HOME>/.local/bin/lark-cli`，建议将 `node`、`npm` 链接到 `~/.local/bin`，再用 `npm i -g --prefix ~/.local @larksuite/cli` 安装）。
- `claude`（服务器桥固定调用 `<HOME>/.local/bin/claude`，装好后需交互运行一次 `claude` 完成登录）。
- `herdr` 0.9.5（位于 `~/.local/bin/herdr` 或 PATH）。
- `crontab`（服务器桥 `@reboot` 自启）。
- `tmux` 可选：只有会话开在 tmux 里时桥才用它（只认默认 server `/tmp/tmux-<uid>/default`），herdr 会话不用；没装时 `clusters.py check` 只提示，不算缺。
- 如需开 Codex / agy 会话，在 PATH 或 `~/.local/bin/` 下安装 `codex` / `agy` 并各自交互登录一次，否则开对应会话时报 `not_installed:<种类>`。
- 系统需具备 `/etc/machine-id` 和 `/proc/self/ns/pid`（用于计算主机域 `linux:<machine-id>:<pidns>`，否则报 `no_host_domain`）。
- 服务器能访问飞书开放平台（连通性探测按 brand 选择：飞书测 `open.feishu.cn`，Lark 国际版测 `open.larksuite.com`）。
- 若环境有 SSH 访问控制（`ACCESS_GATE`），**需要人操作**：在网关节点（`server-a`）以本人设备身份登录好访问控制，不要拷贝他人登录，不要用机器身份。

### 1.2 按主机名设置 `HERDR_SESSION`

多台登录节点共用 `/home` 时，herdr 默认会话的 socket 和布局都在家目录里，各节点会互相抢占。因此每台主机必须使用以自己标签命名的会话（如 `HERDR_SESSION=server-b` → `~/.config/herdr/sessions/server-b/`）。

桥和保活脚本内部会自动清理继承的 `HERDR_*` 并设为对应主机标签，不依赖 shell 配置。下面这段 rc 配置供人手动运行 `herdr`、`herdr --remote` 和 `clusters.py check` 使用。

先备份 `~/.bashrc` 与 `~/.zshrc`，再把以下片段放到文件开头、「非交互 shell 直接 return」那一行之前：

```sh
case "$(hostname -s)" in
  <server-a 的短主机名>) export HERDR_SESSION=server-a ;;
  <server-b 的短主机名>) export HERDR_SESSION=server-b ;;
  <server-c 的短主机名>) export HERDR_SESSION=server-c ;;
esac
```

从 Mac 打开某台服务器的 herdr：

```sh
herdr --remote server-b --session server-b
```

`herdr --remote` 窗口在 ssh 断开后不会自动重连，重新运行该命令即可，服务器上的会话本身不受影响。

非交互 shell 的 `PATH` 说明：

- 桥本身不依赖它：远端代理找 `herdr` 时先看 `~/.local/bin/herdr`；开会话前找 `claude`、`codex`、`agy` 也会看 `~/.local/bin`；`clusters.py check` 同样会退到 `~/.local/bin`；`boot.sh`、`run-node.sh` 会自己把 `~/.local/bin` 加进 `PATH`。herdr 里开的会话跑在交互 shell 里，会读 rc。
- `herdr --remote` 在对方那边怎么调起 `herdr` 未确认。在 Mac 上检查一次：
  ```sh
  ssh <主机> -- command -v herdr
  ```
  能打印路径即可；找不到时，再在该主机的 rc 里「非交互直接 return」之前加 `export PATH="$HOME/.local/bin:$PATH"`。

### 1.3 经网关连的集群（`cluster-b`）主机准备

`cluster-b` 这类经网关节点 ssh 连接的主机**没有保活，也没有 `@reboot` 自启**，按以下三步准备：

1. 先备份这台主机登录 shell 的 rc，在「非交互直接 return」之前按主机名设好 `HERDR_SESSION=<标签>`（并将 `herdr` 装在 `~/.local/bin`）。
2. 运行 `HERDR_SESSION=<标签> herdr` 进去，再按 `ctrl+b`、松开、按 `q` 脱离，让 server 留在后台。
3. 运行 `HERDR_SESSION=<标签> herdr workspace list`。列表为空就建一个：
   ```sh
   HERDR_SESSION=<标签> herdr workspace create --cwd ~ --label work
   ```
   全新会话名第一次起无界面 server 时，工作区列表是空的，不会自动建。

说明：

- `spawn_session.py --host` 在那台主机开会话时，用工作区列表里的第一个，不一定叫 `w1`；一个工作区都没有时报 `no_herdr_workspace`。
- 主机重启后没有保活，**需要人操作**按第 2、3 步再起一次 herdr。

### 1.4 桥连服务器用的 SSH 密钥与验证（需要人操作）

结论：桥连服务器既不能输口令，也用不了 ssh-agent，给桥用的私钥必须不用口令就能读出来。私钥带口令、靠 agent 解锁时，桥连不上服务器。

原因：

- Mac 桥启动时会把进程环境替换为白名单（`router/envpolicy.py`），白名单里没有 `SSH_AUTH_SOCK`；前台和它运行的 `ask.py`、`spawn_session.py --host`、桥自己的远端连接都继承这个环境。ssh 命令固定为 `ssh -o BatchMode=yes <ssh名> -- …`（`router/remote.py`），不能交互问口令。
- 服务器桥所在的节点（网关节点）去连集群外主机时，进程由 herdr 标签页或 `@reboot` cron 启动，cron 启动的一定没有 agent。因此网关节点上连外部主机的密钥，同样要不用口令、不用 agent。

配置与验证（**需要人操作**）：

- 推荐做法：给这些服务器单独生成一把无口令密钥，只用在这些主机上；在 `~/.ssh/config` 对应的 Host 块里写 `IdentityFile <这把私钥>` 和 `IdentitiesOnly yes`。所在环境有 SSH 访问控制助手或证书的，按环境的说明做。
- macOS 的 `UseKeychain yes` 在 `BatchMode=yes` 下会不会去钥匙串取口令，未确认；只有下面这条验证命令通过才算可用。
- 在 Mac 上运行以下验证命令，模拟桥的环境（普通终端里能 ssh 不代表桥里也能）：
  ```sh
  env -i HOME="$HOME" USER="$USER" LANG=en_US.UTF-8 PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin" ssh -o BatchMode=yes -o ControlMaster=no -o ControlPath=none <ssh名> -- hostname
  ```
  - `<ssh名>` 填 `clusters.json` 里该主机的 `ssh` 字段（不是标签）。
  - `PATH` 与 LaunchAgent 一致；`config.py` 设了 `EXTRA_PATH` 的，把它也加在 `PATH` 最前面，否则装在这些目录里的 `ProxyCommand` 助手会找不到，造成假失败。
  - `-o ControlMaster=no -o ControlPath=none` 防止借用终端里已有的 ssh 主连接，造成假成功。
  - 通过标准：打印出对方主机名；报 `Permission denied (publickey)` 说明桥用不了这把钥匙。
- 有经网关连的集群外主机时，也在网关节点上用同样不带 `SSH_AUTH_SOCK`、带 `-o BatchMode=yes -o ControlMaster=no -o ControlPath=none` 的命令验证到各外部主机，打印出对方主机名才算通过。

---

## 2. 远端会话的三种开法与 `/move-herdr`

| 开法 | 能否建群 | 能否往里打字 | 说明 |
|---|---|---|---|
| 服务器自己的 herdr（推荐） | 能（Claude / Codex / agy） | `/input on` 后能 | 窗格 id 带 `h:` 前缀（如 `h:w1:p2`），群内记为 `<标签>:<窗格>` |
| tmux（默认 server） | 仅 Claude | `/input on` 后能 | 经命名缓冲 `paste-buffer` 写入，确认出现后再按 Enter，8 秒内在记录中核对 |
| 裸 ssh 窗口（不在 herdr/tmux） | 能（标为 bare） | 永远不能，`/input on` 也开不了 | ssh 断开即退出；群内会贴红色提醒引导使用 `/move-herdr` |

### 在群里把裸 ssh 会话搬进 herdr

群主在对应群里发送 `/move-herdr`（不需 `@`，也认 `move_herdr`、`moveherdr`）：

1. 若本轮尚未做完，桥会回复「⏳ 它这一轮还没做完，等这一轮做完再搬，搬的时候会说。」，每 20 秒重试一次，3 小时后放弃。
2. 本轮结束后，主机端核对裸会话 pid、启动时间与会话记录，确保目标节点有 herdr 工作区，依次用 `SIGTERM`（10 秒）→ `SIGHUP`（5 秒）→ `SIGKILL`（3 秒）结束旧进程（若旧进程未退出报 `old_process_still_running`，或另有进程占用会话号报 `session_held_elsewhere`），再用原会话号在 herdr 新开标签页接回（claude 用 `--resume`，codex 用 `resume <id>`，agy 用 `--conversation=<id>`），只自动回答信任文件夹提示。
3. 成功后群里贴「✅ 已搬到 {host} 的 herdr（窗格 {pane}）… 还是这个群；要在群里派活，发 /input on。」。

手动搬迁备选：在原 ssh 窗口等本轮结束并 `/exit`，在 Mac 运行 `herdr --remote <标签> --session <标签>` 新开标签页，`cd <cwd>`，执行：

- Claude：`claude -n <名字> --resume <会话号>`（带上原来的 `--model`、`--effort`）
- Codex：`codex resume <会话号> --dangerously-bypass-approvals-and-sandbox`
- agy：`agy --conversation=<会话号> --dangerously-skip-permissions`

90 秒内重新接回的会话不会触发「找不到会话」红卡。

---

## 3. 远端写入闸门、草稿清理与附件下载

### 3.1 `/input on|off` 与写入闸门

远端群默认「只出不进」。所有写操作（任务、按键、`/type`、图片、文件、`/exit`、`/discard`、原样转发、带参数的 `/model` 和 `/effort`）都要经过唯一写入闸门 `_remote_gate`：

```mermaid
flowchart TD
    In["群内写操作消息"] --> C1{"是否补收消息？"}
    C1 -->|"是"| Deny1["拒绝执行（断线重启期间不补执行）"]
    C1 -->|"否"| C2{"是否裸 ssh 会话？"}
    C2 -->|"是"| Deny2["拒绝（提示 /move-herdr）"]
    C2 -->|"否"| C3{"是否已开 /input on？"}
    C3 -->|"否"| Deny3["拒绝（提示群主发 /input on）"]
    C3 -->|"是"| C4{"发送者是否群主本人？"}
    C4 -->|"否"| Deny4["拒绝（远端会话只认群主本人）"]
    C4 -->|"是"| C5{"输入框有无草稿？"}
    C5 -->|"有"| Deny5["拒绝（draft_in_input_box，发 /discard 清理）"]
    C5 -->|"无"| OK["打进远端终端并 8 秒内核对"]
```

- 群主发 `/input on` 开放输入，`/input off` 恢复只出不进；服务器部署时加 `push --input-open` 可将默认改为一开始可输入。
- 非前台的其他会话永远不能向远端群派活（`refused:remote_only_owner_or_frontdesk`）。
- 若用 `/esc` 打断刚开始的一轮导致输入框残留草稿，后续派活会被 `draft_in_input_box` 拒绝，群主发 `/discard` 清空即可。

### 3.2 远端取图片和文件

- 本集群节点直接下载：桥只传消息 id、file_key 和日期，服务器用本地凭据换 token，下载到 `~/.lark-inbox/<YYYYMMDD>/`（目录 0700、文件 0600，保留 7 天，单个图片 ≤ 10 MB，单个文件 ≤ 100 MB）。凭据路径由 `LARK_BRIDGE_CRED` 决定：值为 `server` 时读 `~/.config/lark-bridge/server-app.json`，否则读 `~/.config/lark-bridge/app.json`。
- 集群外主机（`cluster-b`）：主机上不放机器人凭据，由服务器桥主节点先下载到 `~/.cache/lark-bridge/server/transit/<id>`（用完删除），再经网关节点 ssh 送到主机的 `~/.lark-inbox/`（每个 ≤ 10 MB，最多 9 个）。

### 3.3 新目录信任文件夹

- 通过 `python3 router/spawn_session.py --host` 新开的会话，主机端与桥端都会在确认目录一致且屏幕确实为信任对话框时自动选择「Yes, I trust this folder」（适配 Claude Code 2.x 默认停在「No, exit」以及 agy 延后渲染）。
- 在终端手动开启的会话需要人在终端自行选择，选完约 10 秒后桥接上。

---

## 4. 模式一：Mac 直连远端（`groups_by: "mac"`）

适用于不想在服务器运行第二个机器人的集群。

- **连接机制**：Mac 对每台主机维持一条固定 ssh 长连接 `ssh -o BatchMode=yes <ssh 名> -- python3 -u -c '<固定引导程序>'`，远端脚本经 stdin 发送（zlib + sha256 校验，标记 `LARKAGENT1`），不在主机安装。复用你的 `~/.ssh/config`，不加 `-A/-R/-J`，每个 ssh 跑在独立会话中以避免桥退出时带断你自己的 ControlMaster 连接。
- **心跳与退避**：本地每 60 秒 ping，180 秒无输出断开；远端每 5 秒扫描、60 秒心跳，180 秒未收到 ping 退出。断线退避 5、15、60、300 秒（连上超过 600 秒重置）。普通断线 90 秒后才在群里提示。
- **首连行为**：首次连上一台主机时，已在运行的会话不会自动建群，桥会私信你一份名单，需要哪个发 `/group <标签>/名字`；之后新开的会话自动建群（只出不进）。
- **配置远端取图凭据（需要人操作粘贴 Mac 机器人 Secret）**：
  ```sh
  .venv/bin/python router/remote_lark_setup.py --host <标签> [--no-browser]
  ```
  把 Mac 机器人 App ID 和 Secret 写入主机 `~/.config/lark-bridge/app.json`（0600）。共用 `/home` 的主机配置一次即可。Mac 上未手动设 `REMOTE_HOSTS` 时必须显式传入 `--host`。

---

## 5. 模式二：服务器桥（第二个机器人，`groups_by: "server"`）

### 5.1 架构、选举与共享目录中转

`cluster-a` 的每台登录节点各跑一个 `server_bridge.py run --node <标签>` 进程，全部共用 `/home` 上的 `~/.cache/lark-bridge/server/`（要求共享文件系统支持跨节点 `flock`，请自行验证）。

跨节点文件锁（`flock`）验证办法：在两台节点上同时对共用家目录里的同一个文件加非阻塞排他锁，第二个应该失败（`clusters.py check` 不自动检查跨节点锁：它从 Mac 分别连每台，节点之间不能互连，没法在两台上同时持锁）：

```sh
# 节点 1（保持 60 秒）
python3 -c 'import fcntl,os,time; f=open(os.path.expanduser("~/.flocktest"),"w"); fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB); print("locked"); time.sleep(60)'
# 60 秒内在节点 2
python3 -c 'import fcntl,os; f=open(os.path.expanduser("~/.flocktest"),"w"); fcntl.flock(f, fcntl.LOCK_EX|fcntl.LOCK_NB); print("locked")'
# 节点 2 报 BlockingIOError 才对；也打印 locked 说明跨节点锁不可用，这时只能用单节点
rm -f ~/.flocktest
```

```mermaid
flowchart TB
    SrvBot["服务器机器人（#lt;SERVER_APP_ID#gt;）"]

    subgraph Cache["共享目录 ~/.cache/lark-bridge/server/"]
        Lock["leader.lock + leader.json（含 epoch）"]
        Nodes["nodes/<节点>/node.lock + heartbeat.json + conn/#lt;id#gt;/"]
        Gate["gateways/<节点>.json（访问控制暂停状态）"]
    end

    subgraph ClusterA["cluster-a 登录节点"]
        A["server-a（假设抢到主节点锁，也是网关）"]
        B["server-b（从节点，停掉事件总线）"]
        C["server-c（从节点，停掉事件总线）"]
    end

    subgraph ClusterB["cluster-b（reach.server: ssh@server-a）"]
        D["server-d"]
        E["server-e"]
    end

    SrvBot <-->|"唯一长连接"| A
    A <--> Lock
    A <--> Nodes
    B <--> Nodes
    C <--> Nodes
    A <--> Gate
    A <-->|"ssh（用 server-a 的 ~/.ssh/config）"| D
    A <-->|"ssh（用 server-a 的 ~/.ssh/config）"| E
```

核心机制：

- **节点锁与主节点锁**：每个节点占自己的 `nodes/<节点>/node.lock` 并每 10 秒写 `heartbeat.json`（含 `clusters.json` 的 sha256 前 12 位；超 90 秒无心跳视为进程不在）。抢到 `leader.lock` 的节点写 `leader.json`（含 `epoch = <节点>:<pid>:<时间>`），每 15 秒核对自己仍是主节点，否则下台；共享目录 60 秒不可读也会下台。
- **防双长连接**：节点启动先执行 `lark-cli --profile lark-bridge-server event stop --app-id <SERVER_APP_ID> --force --json` 清理孤儿总线；从节点在心跳里发现自己有总线也会立即停掉。新主节点连飞书前会等待其他活节点的总线全部 `stopped`（正常切主约 20–40 秒，失联节点最多等 600 秒）。
- **`clusters.json` 一致性**：主节点接管集群外主机前最多等 180 秒确认所有活节点的 `clusters.json` 哈希一致，不一致则放弃接管这些主机并记录日志。
- **共享目录中转（节点间无需互相 ssh）**：主节点在目标节点的 `conn/<id>/`（0700）写 `spec.json` 和输入，目标节点每 0.25 秒轮询认领（20 秒无人认领判定节点离线）。入口固定为部署目录里的 `remote_agent.py`、`server_frontdesk_exec.py`、`ssh`（经网关）或 `gate`（仅允许 config 里的 `status`/`renew`），从不执行调用方传入的任意代码，旧 `epoch` 请求一律以 `stale_leader` 拒绝。

### 5.2 从零部署顺序

下面的步骤 2–4（写入凭据、推代码、启动保活）也可以在 Mac 的 `<CODE_DIR>` 中用统一入口一条命令完成（先完成 Mac 部分，再依次执行 `server_bot_setup.py`、`server_deploy.py push`、`server_deploy.py keepalive`；期间仍**需要人操作**在本终端粘贴服务器机器人的 App Secret；`<集群名>` 必须是 `router/clusters.json` 中 `reach.server` 为 `local` 的集群，否则报错并给出正确集群名；可按需加 `--bot-name`、`--frontdesk-node`、`--input-open`、`--brand lark|feishu`、`--skip-bot-setup`、`--dry-run`；已在跑的节点不会被重启，要让新代码生效按安静窗口先非主节点、最后主节点逐台重启；这条路径的三步顺序和参数只在单元测试里核对过）：

```sh
python3 install.py --platform mac --server <集群名> --app-id <SERVER_APP_ID>
```

也可以按下面分步在 Mac 的 `<CODE_DIR>` 中执行（前提：`router/clusters.json` 已配好且 `clusters.py check` 通过）：

1. **创建第二个飞书应用（需要人操作）**：在开发者后台新建企业自建应用并发布，权限与长连接设置同 [Mac 端搭建指南](setup-mac.md#第-1-阶段创建飞书应用与取-open_id)（要群头像加 `im:resource:upload`，要标签再加两个用户身份权限）。记下 `<SERVER_APP_ID>`，绝对不能等于 Mac 机器人的 `<APP_ID>`。若保存长连接时提示未检测到连接，等第 4 步 keepalive 后主节点的接收进程起来，再回后台保存事件订阅并发布版本。
2. **存凭据并拿配对码（需要人操作粘贴 Secret）**：
   ```sh
   .venv/bin/python router/server_bot_setup.py --app-id <SERVER_APP_ID>
   ```
   详细参数见 5.3 节。成功后屏幕打印 8 位配对码（30 分钟有效）。
3. **推代码和渲染服务器 config**：
   ```sh
   .venv/bin/python router/server_deploy.py push --app-id <SERVER_APP_ID> [--bot-name <服务器机器人显示名>] [--frontdesk-node server-a] [--input-open] [--host server-a] [--dry-run]
   ```
   共用 `/home` 时推一次所有节点即共享。哪些主机自动建群由 `clusters.json` 的 `auto_group` 决定（没有 `--groups` 参数）。
4. **每台节点启动保活与开机自启**：
   ```sh
   .venv/bin/python router/server_deploy.py keepalive [--hosts server-a,server-b,server-c] [--no-cron]
   ```
5. **完成配对（需要人操作）**：在手机飞书里给服务器机器人发私信，内容就是第 2 步显示的 8 位数字。服务器桥跑起来后会回复「配对好了：…」。
6. **可选：标签授权（需要人操作）**：标签授权固定走 `FRONTDESK_NODE` 目录，所有节点的用户身份标签调用都用它。只有当过主节点的节点才会在自己目录里做过 `config init`；如果 `FRONTDESK_NODE` 从没当过主节点，那里还没有 profile，先在 `FRONTDESK_NODE` 上跑一次初始化（只建 profile、不启事件总线；Secret 从 `server-app.json` 经 stdin 交给 `lark-cli`，只打印 `ok` 或原因；未在服务器实测确认）：
   ```sh
   cd ~/.local/share/lark-bridge-server/router && python3 -c 'import server_bridge as s; print(s.ensure_profile() or "ok")'
   ```
   确认有 profile 后，再在 `FRONTDESK_NODE` 上做一次用户授权（具体参数以 `lark-cli auth login --help` 为准）：
   ```sh
   LARKSUITE_CLI_CONFIG_DIR=<HOME>/.config/lark-bridge/lark-cli/<FRONTDESK_NODE> lark-cli --profile lark-bridge-server auth login --help
   ```

### 5.3 `server_bot_setup.py` 与配对码机制

```
usage: server_bot_setup.py [-h] [--app-id APP_ID] [--host {server-a,server-b,server-c}]
                           [--brand {feishu,lark}] [--no-browser] [--pair]
  --app-id APP_ID       新机器人的 App ID（cli_ 开头）
  --no-browser          不自动打开开发者后台
  --pair                只换一个新的配对码（凭据已经配好时）
```

- `--brand` 默认 `lark`（飞书国内版请传 `--brand feishu`，和 Mac `config.py` 的 `LARK_BRAND` 一致）；`--host` 默认网关节点（无网关时为本集群节点名按字母排序的第一个）。
- 拒绝传入 Mac 机器人的 App ID。Secret 经本机格式校验后只走 ssh stdin，服务器向飞书换 token 校验通过才写入 `~/.config/lark-bridge/server-app.json`（0600），Mac 上不留副本。
- 配对码为 8 位数字、30 分钟有效、总共最多 5 次尝试、同一发送者两次回复间隔 ≥ 10 秒。服务器上只存加盐 SHA-256 哈希（`~/.config/lark-bridge/server-pairing.json`）。
- 配对成功后服务器写入 `~/.config/lark-bridge/server-owner.json` 并删除配对文件，主节点无需重启即开启会话群与前台。

### 5.4 `server_deploy.py push`、`keepalive` 与重启节点

```
usage: server_deploy.py push [-h] --app-id APP_ID [--bot-name BOT_NAME]
                             [--input-open]
                             [--frontdesk-node {,server-a,server-b,server-c}]
                             [--host {server-a,server-b,server-c}] [--dry-run]
  --input-open          服务器上的群一开始就能派活（默认只出不进）
usage: server_deploy.py keepalive [-h] [--hosts HOSTS] [--no-cron]
```

- `push` 打包 `router/*.py`（排除 `config.py`、`asr_local.py`）、存在时的 `SERVER_ROUTER.md` / `SERVER_ROUTER.local.md` / `clusters.json` 及三个头像，校验 tar 长度与 sha256，预编译所有 `.py` 和渲染出的 `config.py` 无语法错误后原子替换到 `~/.local/share/lark-bridge-server/router/`，旧文件备份至 `router/.prev-<时间>/`，并生成 `run-node.sh` 与 `boot.sh`（0700）。
- 服务器的 `config.py` 每次 `push` 都会重新生成，手改会被覆盖。
- `--bot-name` 是 `server_deploy.py push` 的参数（`server_bot_setup.py` 没有这个参数）：填服务器机器人在飞书里显示的名字，和开发者后台的应用名一字不差，最多 40 字，不能有引号、反斜杠或换行。作用很小，只在桥还不知道机器人 open_id 时用来认出群里的 @，第一次建群后会自动学到 open_id；可以不填，但每次 `push` 会重新生成 `config.py`，要填就每次都带。
- **`push` 不重启正在运行的节点进程**。需要重启某台节点上的服务器桥（或做停主节点故障切换验收）时，在该节点运行：
  ```sh
  pkill -TERM -u "$(id -u)" -f '^python3 server_bridge.py run --node <节点>$'
  ```
  （或对那个 python 进程执行 `kill -TERM <pid>`。）之后 `run-node.sh` 记一行退出码，10 秒后重新拉起；停的是主节点时，另一台节点 5 秒内抢锁接任（备用节点每 5 秒试一次锁），接任后接收飞书消息的长连接还要再过 20–40 秒才恢复，这段时间发的消息可能收不到。退出码为 2（配置不对）或 3（本机已有一份在跑）时循环结束不再重启。不要在 herdr 标签页里按 Ctrl-C：那样会让 python 和外层 bash 循环一起退出，之后需要重跑 `server_deploy.py keepalive` 或在标签页里手动重跑 `run-node.sh`。
- `keepalive` 在每台节点上：若节点锁已被占用，这台节点返回 `{"boot": {"ok": true, "node": "<节点>", "already": true}, "cron": {…}, "ok": true}`；否则确保 `HERDR_SESSION=<节点>` 的无界面 `herdr server` 运行（`herdr status server` 显示 `status: running`），创建标签页「`lark-bridge 服务器桥`」执行 `run-node.sh`；未加 `--no-cron` 时写入一行 `@reboot <HOME>/.local/share/lark-bridge-server/boot.sh # lark-bridge-server`（保留原有 crontab 条目）。
- 服务器 `@reboot` 注意事项：服务器重启时 `@reboot` 跑 `boot.sh`；herdr 没在跑就起一个无界面 server（按 `~/.config/herdr/sessions/<会话名>/session.json` 恢复工作区；一个工作区都没有就自己建一个，标签 `lark-bridge`），然后开服务器桥的标签页。恢复出来的是空的 shell 窗格，原来的 claude、codex、agy 会话需按会话号接回。cron 默认 `PATH` 只有 `/usr/bin:/bin`，`boot.sh` 和 `run-node.sh` 开头都有 `export PATH="$HOME/.local/bin:$PATH"`，`server_keepalive.py` 启动 herdr 时也把 `~/.local/bin` 和配置里 `lark-cli`、`claude`、`agy` 所在的目录放在 `PATH` 最前面（模拟 cron 环境验证过）；机器真实重启后的自启尚未验证（见 [README 哪些功能还在做](../README.md#哪些功能还在做)）。

### 5.5 服务器文件布局与状态检查

| 路径 | 用途 |
|---|---|
| `~/.local/share/lark-bridge-server/router/` | 部署代码、渲染的 `config.py`（0600）、`SERVER_ROUTER.md`、`SERVER_ROUTER.local.md`、`clusters.json`、`groups.json`、`server_state.json`、`server_sessions.json`、`bridge.log`、`consumer-<节点>.log` 等 |
| `~/.local/share/lark-bridge-server/` | `run-node.sh`、`boot.sh`、`boot.log`、`herdr-<节点>.log` |
| `~/.cache/lark-bridge/server/` | `leader.lock`、`leader.json`、`approved.json`、`nodes/<节点>/`、`gateways/<节点>.json`、`incoming/<rid>/`、`transit/<id>/` |
| `~/.config/lark-bridge/` | `server-app.json`（0600）、`server-owner.json`、`server-pairing.json`（配对后删）、`lark-cli/<节点>/`（每节点独立，因事件总线 unix socket 不能跨机） |
| `<HOME>/lark-bridge-frontdesk` | 服务器前台工作目录 |

在任一节点查看集群状态：

```sh
python3 ~/.local/share/lark-bridge-server/router/server_bridge.py status
```

每个节点输出一行：`{节点}（主）：心跳 N 秒前，事件总线 {bus}，pid {pid}` 或 `没有心跳`。

`server_bridge.py status` 只列各节点心跳，不看主机连接；`clusters.py sessions` 只列会话，主机上没有会话时只显示「（没有）」，看不出连没连上。确认服务器桥是否已经连上某台主机，要看主节点每 60 秒写一次的 `~/.local/share/lark-bridge-server/router/remote-links.json`（服务器桥刚启动的头 60 秒还没有这个文件）：

- 顶层 `updated` 是写入时间；`hosts` 里每台主机有 `state`（`connected` 已连上、`connecting`、`disconnected`、`refused:<种类>` 被访问控制拦下），以及 `connects`、`disconnects`、`connected_since`。
- 在任一服务器节点运行以下命令查看，看到目标主机是 `connected` 就可以开会话了：
  ```sh
  python3 -c 'import json,os,time;d=json.load(open(os.path.expanduser("~/.local/share/lark-bridge-server/router/remote-links.json")));print(int(time.time()-d["updated"]),"秒前");[print(k,v.get("state"),v.get("connects"),v.get("disconnects")) for k,v in d["hosts"].items()]'
  ```
- 同目录的 `bridge.log` 只记录失败（`<主机>: disconnected (...) ; reconnecting in Ns`、`<主机>: access gate refused (...)`），连上不记。

### 5.6 服务器上手动开会话的命名与基线规则

- **会话名与群名**：有 `-n` 用 `-n` 的名字；没有则用 herdr 给该 agent 起的名字；都没有就是 `claude-<会话号前 6 位>`（codex、agy 同理，开头换成种类名）。同一台主机重名时，后面再加 `-<会话号前 6 位>`。群名格式为 `<主机标签>/<会话名> · <目录名>`（目录名是会话所在目录的最后一段）。
- **基线机制**：服务器桥第一次扫到一台主机时，已经在跑的会话只记作基线，不自动建群（每台主机只做一次，记在状态文件里，重启桥也不重做）。仅在第一次扫到时该主机已有会话在跑，才会私信一条「自动接入已开启」和名单；一个会话都没有就不发。
- **验收与自动建群**：验收前先按 5.5 节查看 `~/.local/share/lark-bridge-server/router/remote-links.json`，确认这台主机的 `state` 为 `connected` 后再开新会话（`clusters.py sessions` 在无会话时只显示「（没有）」，看不出连没连上）。只有 `clusters.json` 里 `auto_group` 列出的主机，新会话才自动建群；其他主机的会话私信服务器机器人 `/group <标签>/<名字>`。手动开的会话不会自动回答「信任此文件夹」，**需要人操作**在终端里选「Yes, I trust this folder」。

---

## 6. 服务器前台、跨桥派活与集群外网关

### 6.1 服务器机器人私信命令

仅响应已配对本人的私信。服务器前台每轮先读 `SERVER_ROUTER.md` 和 `SERVER_ROUTER.local.md`（有就读）：

| 输入 | 行为 |
|---|---|
| `/ping`、`ping` | 回复 `pong：服务器桥正常，主节点是 {节点}。前台空闲。`／`前台有任务在跑。` |
| `/help`、`help`、`/?` | 发送服务器机器人帮助 |
| `/status` | 显示前台所在节点、空闲/繁忙状态、排队数与会话号 |
| `/cancel` | 取消当前一轮前台任务 |
| `/new` | 下一条消息开启新的服务器前台会话 |
| `/frontdesk`、`/frontdesk agy`、`/frontdesk claude` | 查看或切换服务器前台引擎（卡片橙色是 Claude，蓝色是 Gemini） |
| `/quota`、`/usage` | 查服务器上 Claude、Codex、Gemini 每周剩余额度（单聊菜单「额度」等同） |
| `/groups` | 列出会话群 |
| `/group 主机/会话名`、`/ungroup 主机/会话名` | 为指定远端会话建群或停用转发 |
| `/renew`（及 `ACCESS_GATE.renew_words` 里的词） | 在网关节点执行一次 `ACCESS_GATE.renew_command`，把含 `http`、拒绝前缀或 `code` 的行（最多 6 行）原样发回 |
| `/approved` 或「好了」「好了。」「批准了」「已批准」 | 有主机被拒或网关暂停时：清掉暂停，令等待中的连接各再试一次；没有时 `/approved` 回「现在没有在等批准的连接。」，「好了」等词当普通话交给前台 |
| 语音 | 回复「服务器机器人暂不支持语音，请发文字。」 |
| 图片 / 文件 | 和 Mac 一样先收下，等下一条文字一起交给前台 |
| 转发的卡片 / 聊天记录、引用回复 | 和 Mac 一样，把原文附在你的话后面交给前台（见 [使用手册 1.1](usage.md#11-私信命令)） |
| 文字 / post | 排队交给服务器前台（跑在 `FRONTDESK_NODE`，默认网关节点） |

换主节点时：已排队但未开始的私信由新主节点接着处理；被打断的正在执行的一轮不会自动重跑，新主节点会发私信说明并请你按需重发。

在服务器上列出所有可见会话：

```sh
python3 ~/.local/share/lark-bridge-server/router/server_bridge.py sessions
```

### 6.2 Mac 前台经 ssh 往服务器派活

在 Mac 上，当目标主机属于 `groups_by: "server"` 时：

- `python3 router/ask.py --frontdesk --to <主机>/<名字> ...`
- `python3 router/spawn_session.py --host <主机> ...`
- `python3 router/clusters.py sessions`

会自动按 `clusters.entry_targets()` 顺序（网关节点排第一）通过 ssh 交给服务器桥的 `server_bridge.py mac-request` 处理；`ask.py`、`spawn_session.py` 输出的 JSON 包含 `"via_server": true` 和 `"via": "<ssh 名>"`（`clusters.py sessions` 只打印会话列表文字）。

限制与行为：

- 仅 `--frontdesk` 派活支持转交，普通 `--from` 不转交。
- 服务器侧校验：会话列表需在 180 秒内更新（否则 `session_list_stale`）、目标群需为 active（否则 `no_group`）、群未开 `/input on` 时直接拒绝不排队（`refused:remote_read_only`）。
- 附件转发：`lark-file:` 引用先在 Mac 下载（服务器机器人看不到 Mac 机器人私聊），每份 ≤ 10 MB、最多 9 个、校验 sha256；`spawn` 不收附件（`spawn_takes_no_files`）。

### 6.3 经网关连第二个集群（`cluster-b`）与 `ACCESS_GATE` 处理

在 `clusters.json` 中为 `cluster-b` 配置 `"reach": {"server": "ssh@server-a"}` 后，即使主节点在 `server-b` 或 `server-c`，也会经共享目录中转由 `server-a` 发起 ssh。如果 Mac 无法直连 `cluster-b`，删掉 `reach` 里的 `"mac"`，`clusters.py check` 会只经网关检查。`/renew` 目前要求集群配置中恰好只有一个网关节点（否则 `no_single_gateway`）。

若配置了 `ACCESS_GATE` 且连接被拒绝：

1. 网关写入暂停文件 `~/.cache/lark-bridge/server/gateways/<节点>.json`（重启后仍保留），停止通过该网关发起新 ssh。
2. 服务器机器人只私信你一次：「【{节点} 网关】<通知>」及访问控制原话。
3. **需要人操作**：若为 `renew_required` 类，私信 `/renew` 获取链接并按提示批准；若为 `signed_out` / `client_outdated`，在电脑上 `ssh <网关>` 重新登录或更新。
4. **需要人操作**：处理完成后私信服务器机器人「好了」或 `/approved`。桥清除网关暂停并将 `approved.json` 计数器加一，每条等待中的连接最多约 2 分钟内（120 秒轮询周期）只再试**一次**。服务器侧不会自动重试或自己批准。

---

## 7. 只装 Linux（不需要 Mac）

不需要 Mac，只建一个飞书机器人。它在 Linux 上直接跑服务器桥（`server_bridge.py`），把这台机器当成单节点集群，前台也跑在这台机器上（目录 `~/lark-bridge-frontdesk`，Claude 或 agy）。

### 7.1 安装命令与参数

在 Linux 机器上 `git clone` 仓库后，在仓库根目录运行：

```sh
python3 install.py --platform linux --app-id <APP_ID> --dry-run
python3 install.py --platform linux --app-id <APP_ID>
```

App Secret 从 stdin 读取：终端里是看不见输入的提示，也可用管道传入，不接受写在命令行上（**需要人操作**）。

可用参数：

| 参数 | 说明 |
|---|---|
| `--app-id <APP_ID>` | 这台 Linux 机器人的 App ID |
| `--node <节点名>` | 本机节点名（默认由主机名得出） |
| `--cluster <集群名>` | 集群名（默认同节点名） |
| `--bot-name <显示名>` | 机器人显示名 |
| `--brand lark\|feishu` | 飞书或 Lark 国际版；默认为空（再装时不带就沿用已存凭据里的，从没存过当作 `lark`；`--brand feishu` 会写进服务器 config 的 `LARK_BRAND`） |
| `--input-open` | 会话群一开始就能派活（默认只出不进） |
| `--no-autostart` | 不安装重启后自动拉起 |
| `--no-start` | 装完先不启动 |
| `--pair` | 只换一个新的配对码 |
| `--dry-run` | 只说要做什么，不改任何东西 |
| `--check` | 只报告装了什么、在不在跑，不改任何东西 |

### 7.2 安装执行的七个步骤

再运行一次时，已完成的步骤会自动跳过：

1. **检查工具**：python3 ≥ 3.9、`lark-cli`、`herdr`，`claude` 和 `agy` 至少一个，以及 `crontab` 或 `systemd --user`。缺什么就列出官方安装方法，不自动下载。
2. **机器人凭据**：向飞书核对 App ID 和 Secret，存入 `~/.config/lark-bridge/server-app.json`（权限 0600）。
3. **生成 `router/clusters.json`**：把这台机器写成单节点集群；已有且包含这台就沿用；已有但不包含这台就停下，不覆盖用户的文件。
4. **生成服务器 `config.py`**：`lark-cli`、`claude`、`agy` 填找到的绝对路径；代码装到 `~/.local/share/lark-bridge-server/router/`（与从 Mac 推代码时的位置一致）。
5. **重启后自启**：这台机器开了 linger（`loginctl enable-linger`）就用 `systemd --user`（单元名 `lark-bridge-server.service`），没开就写一行 `@reboot` crontab。已经用 cron 装过、后来又开了 linger 的机器，再运行一次仍用 cron，不会再加一份 systemd（免得重启后起两份）。若重启后的 `PATH` 里找不到 `herdr` 或 `python3`，或者 `python3` 低于 3.9，安装时会提示并给出 `ln -s` 命令。安装全程不用 sudo（开 linger 通常需要管理员）。
6. **现在启动**：`herdr server` 没在跑才起一个无界面的（绝不停止或重启已有的 `herdr server`），再在单独的标签页里起自动重启循环。
7. **认主人（需要人操作）**：打印 8 位配对码（30 分钟有效），在手机飞书里私信发给这个机器人，收到「配对好了：…」即完成。

### 7.3 文件位置、验证与升级

- **文件位置**：代码与渲染配置在 `~/.local/share/lark-bridge-server/router/`，机器人凭据在 `~/.config/lark-bridge/server-app.json`（0600），前台目录在 `~/lark-bridge-frontdesk`。
- **离线预检**：`tools/preflight.py --platform linux`（或 `./check.sh --platform linux`）在 Linux 上不要求 Mac 的 `router/config.py`。
- **状态验证**：
  ```sh
  python3 install.py --platform linux --check
  ```
  装好后预期 6 行全是 ✅（开了 linger 的机器第 4 行为 `✅ 重启后自动拉起：systemd --user（lark-bridge-server.service）`；心跳超过 60 秒算没在跑）：
  ```
  ✅ 代码和配置在 ~/.local/share/lark-bridge-server/router/
  ✅ 机器人凭据：<APP_ID>（~/.config/lark-bridge/server-app.json）
  ✅ 已配对主人
  ✅ 重启后自动拉起：crontab @reboot
  ✅ 节点：<节点名>（主）：心跳 N 秒前，事件总线 running，pid N
  ✅ 可以开会话了：在 HERDR_SESSION=<节点名> 的 herdr 里新开的会话会自动建群
  ```
  最后一行读的是 `baseline_done`，用于判断能不能开会话；还没好时显示 `❌ 先别开会话：桥还没拿到这台的第一份会话列表（启动后约 1 分钟）…`。
- **升级**：`git pull` 后再运行一次 `python3 install.py --platform linux`，在跑的桥不会被重启。只有装进去的文件真的变了，才会提示 `⚠️ 在跑的桥还是旧代码`，并给出命令：
  ```sh
  pkill -TERM -u "$(id -u)" -f '^python3 server_bridge.py run --node <节点名>$'
  ```
  等空闲时（前台没在处理任务）再运行；重启循环在旧进程退出 10 秒后用新代码拉起。单节点时大约 30–60 秒收不到新消息（旧进程收到 SIGTERM 后约 17 秒退干净，加重启循环的 10 秒，新进程当上主节点后约 14 秒事件总线才连上）；新进程会从上次在线的时间补收私信和群消息，不会丢，只是晚到。

### 7.4 注意事项、限制与验证情况

- **herdr 会话名**：桥只看得到这台机器上 herdr 会话「`<节点名>`」里的会话（`HERDR_SESSION=<节点名>`）。用户自己默认的 herdr 会话它看不到，也不会去动。要让桥接管一个会话，需在这个 herdr 会话里打开（例如 `HERDR_SESSION=<节点名> herdr`）。
- **什么时候可以开会话（基线说明）**：桥拿到这台机器的第一份会话列表时，正在跑的会话都算「开启前就在跑」，不会自动建群；要给它们建群，私信机器人 `/group <节点名>/<会话名>` 补建。基线记在 `~/.local/share/lark-bridge-server/router/remote_state.json` 的 `<节点名>.baseline_done` 里，只在第一次装好启动时发生一次；以后重启或升级，桥停着的那段时间里新开的会话照样会自动建群。判断能不能开会话看 `python3 install.py --platform linux --check` 的最后一行；`remote-links.json` 里也有本机这一项，但它 60 秒才写一次，不要用它判断。
- **主机名限制**：主机名带下划线，或超过 63 个字符而且短主机名也不行时，桥认不出这台机器，`install.py` 一开始就停下，不存凭据也不写 `clusters.json`。主机名太长但短主机名能用时，用短主机名。
- **功能差异**：只装 Linux 时没有语音消息，也没有 `spawn_worker.py`（服务器桥本身没有这两样）。
- **单机限制**：第一版只支持单台 Linux。共享 `/home` 的多节点集群和经网关连集群外主机放在第二步；当前要用需手写 `router/clusters.json`，并按第 5 节的从 Mac 部署流程执行。
- **验证情况**：
  - 在真实的 Ubuntu 24.04 上用临时 HOME 隔离验证过：依赖检测、节点名、自启方式判断为 cron、装代码（config 里是找到的绝对路径）、起隔离的 herdr 和重启循环、单节点当上主节点、没有凭据时报 `no_lark_credentials` 退出、`--check`、`preflight --platform linux`。之后为审阅意见做的修改只有单元测试覆盖。
  - 只在单元测试里验证过：用真实机器人核对凭据、配对、收发消息；`systemd --user` 分支；真机写 crontab；Mac 的 `--server` 三步；新建 `.venv`。
  - Mac 的 `--check` 6 行在真实的 Mac 上跑过。
