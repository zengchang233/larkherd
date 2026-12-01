<div align="center">

# larkherd

Control a group of AI coding sessions (Claude Code, Codex, agy) on Mac and Linux from Lark (Feishu) on your phone, with one group per session.

[![Visitors](https://visitor-badge.laobi.icu/badge?page_id=zengchang233.larkherd)](https://github.com/zengchang233/larkherd)
[![Stars](https://img.shields.io/github/stars/zengchang233/larkherd?style=flat&logo=github)](https://github.com/zengchang233/larkherd/stargazers)
[![Last commit](https://img.shields.io/github/last-commit/zengchang233/larkherd)](https://github.com/zengchang233/larkherd/commits/main)
![Python](https://img.shields.io/badge/python-3.9%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey)
![Agents](https://img.shields.io/badge/agents-Claude%20Code%20%7C%20Codex%20%7C%20agy-8A2BE2)
![herdr](https://img.shields.io/badge/herdr-0.9.x-orange)

[简体中文](README.md) · **English**

</div>

The detailed guides under docs/ are in Chinese; commands and file names in them are the same.

## What it does

- Direct-message the bot to assign work. The front desk follows routing rules to dispatch to an existing session or start a new one, and answers simple questions directly.
- Each task session maps to a private Lark group. After each turn completes, the bridge posts a result card back to the group.
- In a session group, `@bot` sends a task directly into the terminal. The group owner can send commands starting with `/` without `@`.
- Supports Claude Code, Codex, and agy AI coding sessions on both Mac and Linux.
- Direct-message `/quota` to check weekly remaining quotas across all three providers, and `/frontdesk` to switch the front desk engine (Claude / agy).
- Use `/model` and `/effort` in a group to switch the model and reasoning effort safely without modifying global defaults.

This document is for two audiences:

- People setting it up manually: read the key points here, then open the relevant guides under `docs/`.
- Coding agents (such as Claude Code) following the docs: follow the [agent reproduction checklist](docs/agent-checklist.md) step by step, and stop to ask the user whenever a step is marked (human action needed).

## Quick start

Choose your setup mode first:

| Mode | Bots | Machines needed | Notes |
|---|---|---|---|
| Mac only | 1 (Mac bot) | Mac only | No server needed, no `router/clusters.json` needed |
| Linux only | 1 (this Linux machine's own bot) | One Linux machine only | No Mac needed |
| Both | 2 (Mac bot + Server bot) | Mac + Linux server | Full setup; the two bots must be two separate Lark apps |

Installing on both requires two separate apps: Lark long connections run in cluster mode, so if two receivers connect for the same app, each event is delivered to only one receiver at random and both sides drop messages. Installing on only one side requires one bot.

### Step 0: Create a Lark app (human action needed)

Prepare 1 or 2 custom enterprise Lark apps depending on your setup mode, grant permissions, configure long connection to subscribe to `im.message.receive_v1`, and publish a version. See [Lark apps and permissions](#lark-apps-and-permissions-human-action-needed).

### Mac only

1. Install python3 ≥ 3.9, `herdr`, and `lark-cli` (see [Installing tools](#installing-tools)), create a profile with `lark-cli config init` (enter App Secret via stdin; human action needed; if you skip this, `install.py` stops and prints the command to run), and obtain `<YOUR_OPEN_ID>` (see [Mac setup guide](docs/setup-mac.md)).
2. Clone the repository (no need to create `.venv` manually; `install.py` creates it automatically; the bridge uses only the Python standard library and installs no packages, and creating it manually is also fine):
   ```sh
   git clone <REPO_URL> <CODE_DIR>
   cd <CODE_DIR>
   ```
3. Dry-run first, then install:
   ```sh
   python3 install.py --platform mac --dry-run
   python3 install.py --platform mac
   ```
   On the first run without `router/config.py`, it copies `router/config.example.py` and lists the required fields. Fill in `router/config.py`, copy `herdr.example.json` to `herdr.local.json` and fill it in, then run `python3 install.py --platform mac` again to finish login autostart setup.
4. Verify:
   ```sh
   python3 install.py --platform mac --check
   ```
   All 6 lines should show ✅:
   ```
   ✅ 工具：齐了
   ✅ 配置：填好了
   ✅ 桥用的 Python：<CODE_DIR>/.venv/bin/python
   ✅ 前台执行清单：有
   ✅ 登录自启：herdr running；bridge running
   ✅ 桥：在跑（pid N）
   ```
   These lines confirm that required tools are present, configuration is filled in, the bridge's Python is `<CODE_DIR>/.venv/bin/python`, the front desk execution manifest (前台执行清单) exists, login autostart (`herdr` and `bridge`) is running, and the bridge process is running with its PID.

### Linux only

1. Make sure the machine has python3 ≥ 3.9, `lark-cli`, `herdr`, at least one of `claude` or `agy`, and `crontab` or `systemd --user` (for missing tools, see [Installing tools](#installing-tools)). Run `claude` or `agy` interactively once to log in (human action needed).
2. Clone the repository, dry-run first, then install (paste the App Secret via stdin when prompted; human action needed):
   ```sh
   git clone <REPO_URL> <CODE_DIR>
   cd <CODE_DIR>
   python3 install.py --platform linux --app-id <APP_ID> --dry-run
   python3 install.py --platform linux --app-id <APP_ID>
   ```
3. Pair (human action needed): direct-message the 8-digit pairing code printed in the terminal (valid for 30 minutes) to this bot from Lark on your phone. Pairing is complete when it replies `配对好了：…` (pairing complete: ...).
4. Verify:
   ```sh
   python3 install.py --platform linux --check
   ```
   All 6 lines should show ✅ (on machines with linger enabled, line 4 is `✅ 重启后自动拉起：systemd --user（lark-bridge-server.service）` — reboot autostart via `systemd --user`):
   ```
   ✅ 代码和配置在 ~/.local/share/lark-bridge-server/router/
   ✅ 机器人凭据：<APP_ID>（~/.config/lark-bridge/server-app.json）
   ✅ 已配对主人
   ✅ 重启后自动拉起：crontab @reboot
   ✅ 节点：<节点名>（主）：心跳 N 秒前，事件总线 running，pid N
   ✅ 可以开会话了：在 HERDR_SESSION=<节点名> 的 herdr 里新开的会话会自动建群
   ```
   These lines confirm that code and config are in `~/.local/share/lark-bridge-server/router/`, bot credentials match `<APP_ID>` (`~/.config/lark-bridge/server-app.json`), the owner is paired, reboot autostart (`crontab @reboot`) is set up, the primary node heartbeat, event bus, and PID are running, and you are ready to start sessions (new sessions in herdr with `HERDR_SESSION=<节点名>` auto-create groups).
   The last line tells you whether you can start sessions and turns ✅ about 1 minute after first startup. Sessions already running before it turns ✅ will not auto-create groups; to create a group for one retroactively, DM the bot `/group <节点名>/<会话名>`.

### Both

1. Complete the "Mac only" prerequisites, prepare `<SERVER_APP_ID>` for the second Lark app (human action needed), configure `router/clusters.json` on Mac, and verify `clusters.py check` passes (see [Remote servers and server bridge](docs/setup-server.md)).
2. Under `<CODE_DIR>` on Mac, dry-run first, then install (`<cluster-name>` must be a cluster in `router/clusters.json` with `reach.server` set to `local`; paste the server bot's App Secret in this terminal when prompted; human action needed; pass `--skip-bot-setup` if the server bot is already configured):
   ```sh
   python3 install.py --platform mac --server <cluster-name> --app-id <SERVER_APP_ID> --dry-run
   python3 install.py --platform mac --server <cluster-name> --app-id <SERVER_APP_ID>
   ```
3. Pair (human action needed): direct-message the 8-digit pairing code to the server bot from Lark on your phone.
4. Verify: run `python3 install.py --platform mac --check` on Mac, and run `python3 ~/.local/share/lark-bridge-server/router/server_bridge.py status` on any server node.

Running `install.py` again performs an upgrade (run `git pull` first on Linux): completed steps are skipped automatically, and loaded unchanged LaunchAgents and running server bridges are not restarted. On Mac, also run `python3 install.py --platform mac` again after updating the code: the front desk reads its execution manifest `router/frontdesk-exec.json` on every turn. install.py writes it from `router/config.py`; updating the code alone does not create it, and without it the front desk answers direct messages with `manifest_missing`. On Linux, if the installed files changed, it prints `⚠️ 在跑的桥还是旧代码` (warning: the running bridge is still on old code) and gives a `pkill -TERM` command. Run that command when the front desk is idle; the restart loop starts the new code 10 seconds after the old process exits (see [Remote servers and server bridge: Linux only](docs/setup-server.md#7-只装-linux不需要-mac)).

## Let your coding agent install it

Copy the block below and send it to your coding agent (such as Claude Code or Codex), replacing the setup mode in angle brackets with your choice:

```text
Please install and configure larkherd for me.

1. Repository URL: https://github.com/zengchang233/larkherd.git (public repository).
2. Read README.md and docs/agent-checklist.md in full first, and follow the checklist strictly step by step.
3. Setup mode for this run: <Mac only / Linux only / Both>.
4. Before running install.py, run it with --dry-run first and show me the planned steps for confirmation.
5. Whenever a step is marked "需要人操作" (human action needed), stop immediately, tell me what I need to do, and wait for my confirmation before continuing.
6. Never put App Secret or open_id in command-line arguments, logs, repository files, or chat replies.
7. Do not stop or restart any existing herdr sessions on the local machine or servers.
8. After installation, run python3 install.py --platform <mac|linux> --check and paste the full output.
```

## Daily usage

### Common DM commands

| Command | Behavior |
|---|---|
| `/ping` | Replies `pong：通路正常。当前空闲。` (pong: channel OK, currently idle) / `当前有任务在跑。` (a task is currently running). The server bot returns the primary node name and front desk status |
| `/status` | When idle, shows queue count, front desk engine, and session ID. When busy, shows elapsed minutes, engine, first 80 characters, recent action, last 300 characters, and queue count |
| `/new` | Clears the current engine's session ID so the next message starts a new session (does not affect the saved session ID of the other engine) |
| `/cancel` | Sends `SIGTERM` to the process group of the current front desk turn and replies `正在取消当前任务。` (canceling the current task) |
| `/frontdesk` | Without arguments, shows the current engine and session ID. `/frontdesk agy` or `/frontdesk claude` switches engines after the current turn finishes |
| `/quota` | Checks local weekly remaining quotas for Claude, Codex, and Gemini (agy) without running a model (reports truthfully if a tool is not installed) |
| `/groups` | Lists session groups (with group share links and working doc links; disabled ones are marked `（已停用）` (disabled)) |

### Common session group commands

| Command | Behavior |
|---|---|
| `@bot <task>` | Sends the task directly into the terminal (when stuck at a menu, the owner sends `@bot 2` to pick item N); in local groups, colleagues and other bots can only send plain-text tasks |
| `/status` | Status, actual model and effort of the last turn, session ID, and the last 12 lines of the screen (owner only, no `@` needed) |
| `/screen` | Returns the full screen (45 lines) (owner only, no `@` needed) |
| `/model` | Views or safely reopens the session with the same session ID to switch models (owner only, no `@` needed) |
| `/uncertain` | Lists outputs whose delivery is uncertain and that were not resent automatically; after checking, archive them with `/uncertain ack <ID>` or `/uncertain clear` (owner only, no `@` needed) |
| `/exit` | Gracefully exits the session (waits up to 20 seconds) and dissolves the group (owner only, no `@` needed) |

To pick up a session you already closed, just DM the front desk, e.g. 「把上次关掉的那个……接着做」 (continue the one I closed last time). The front desk takes it up again under its original session ID in a new group, with the session's own context intact; when it is not sure which one you mean, it lists the candidates for you to confirm first (see [guide 4.2](docs/usage.md#42-spawn_sessionpy新开会话接回已关闭的旧会话)).

For the full command reference, card rules, and session tools, see [Daily usage and session tools guide](docs/usage.md).

## Terms and placeholders

Key terms used in this document:

- **bridge**: A long-running Python process on Mac or a server that forwards messages both ways between Lark and terminal AI sessions.
- **front desk**: A headless AI session handling DMs. It reads routing rules, dispatches tasks to existing sessions or starts new ones, and answers simple questions directly.
- **session group**: A private Lark group mapped one-to-one to a single AI session. You are the group owner and the bot is an admin.
- **herdr**: A multi-workspace, multi-tab terminal session manager. The bridge uses its CLI to discover sessions, send input, and read screen output.
- **open_id**: Your user identifier under a specific Lark app (starts with `ou_`). The same person has different values under different apps, so they cannot be mixed.
- **long connection**: Lark Open Platform's event push mechanism where the local machine connects outbound to Lark, requiring no public callback URL.
- **LaunchAgent**: macOS's user-level background daemon mechanism that starts processes automatically upon login.
- **ACCESS_GATE**: An optional SSH access-control hook for SSH proxy environments that require manual user approval. When unset, standard ssh is used.

The docs and commands use the following placeholders and neutral host names. Replace them with your own values during setup:

| Placeholder / Name | Meaning |
|---|---|
| `<REPO_URL>` | Git URL of this repository |
| `<CODE_DIR>` | Directory where the repository is cloned |
| `<HOME>` | Home directory |
| `<APP_ID>` / `<APP_SECRET>` | App ID / App Secret of the Mac bot (first Lark app); for Linux only, this Linux machine's own bot |
| `<SERVER_APP_ID>` | App ID of the server bot (second Lark app) |
| `<YOUR_OPEN_ID>` | Your open_id under the Mac bot app (starts with `ou_`) |
| `<PROFILE>` | `lark-cli` profile name on Mac (equals `config.LARK_PROFILE`) |
| `<BOT_NAME>` | Display name of the bot in Lark |
| `server-a`, `server-b`, `server-c` | Three login nodes of cluster `cluster-a`: share `/home` and run the server bridge |
| `server-d`, `server-e` | Cluster `cluster-b`: reached by the server bridge via ssh through a gateway node (`server-a` in this doc) |
| Mac bot / Server bot | Two separate Lark apps |

## Architecture and message flow

When installed on both sides, the system is driven by two separate Lark apps: the Mac bot handles local Mac sessions, the Mac front desk, and remote hosts with `groups_by: "mac"`; the server bot handles cluster hosts with `groups_by: "server"`. Mac-only or Linux-only setups need only one bot.

Installing on both sides requires two separate apps. Lark long connections work in cluster mode rather than broadcasting: if two long connections are opened for the same app, events are routed randomly to one of them and both sides drop messages. The code rejects reusing the Mac bot's App ID for the server during credential setup, server config rendering, and primary node election.

```mermaid
flowchart TB
    Phone["Mobile Lark"]

    subgraph Feishu["Lark Open Platform (long connection)"]
        MacApp["Mac bot (App 1: #lt;APP_ID#gt;)"]
        SrvApp["Server bot (App 2: #lt;SERVER_APP_ID#gt;)"]
    end

    subgraph Mac["Your Mac"]
        MacBridge["Mac bridge (router/bridge.py)"]
        MacFD["Mac front desk (Claude / agy, dir config.WORKDIR)"]
        MacHerdr["Dedicated herdr session (e.g. lark / allowlist w1)"]
        MacBridge --> MacFD
        MacBridge <--> MacHerdr
    end

    subgraph ClusterA["Cluster cluster-a (shared /home)"]
        NodeA["server-a (login node / gateway)"]
        NodeB["server-b (login node)"]
        NodeC["server-c (login node)"]
        Shared["Shared dir ~/.cache/lark-bridge/server/ (locks and relay)"]
        SrvFD["Server front desk (FRONTDESK_NODE, default gateway node)"]
        NodeA <--> Shared
        NodeB <--> Shared
        NodeC <--> Shared
        NodeA --> SrvFD
    end

    subgraph ClusterB["Cluster cluster-b"]
        NodeD["server-d (herdr / tmux)"]
        NodeE["server-e (herdr / tmux)"]
    end

    Phone <--> MacApp
    Phone <--> SrvApp
    MacApp <-->|"Long connection"| MacBridge
    SrvApp <-->|"Single long connection from primary node only (elected; shown as server-a)"| NodeA
    MacBridge -.->|"SSH long connection when groups_by: mac"| ClusterA
    MacFD -.->|"Mac front desk dispatches via SSH"| NodeA
    NodeA <-->|"ssh@server-a"| NodeD
    NodeA <-->|"ssh@server-a"| NodeE
```

### Mac local message flow

1. You DM the Mac bot from your phone. The Mac bridge checks `chat_type == "p2p"` and `sender_id == USER_OPEN_ID`, dropping everything else.
2. DMs are queued and run one front desk turn at a time. Front desk receipts, replies, and `/frontdesk` answers are cards colored by engine (orange for Claude, blue for Gemini), with the model name in the title (from `FRONTDESK_MODEL` / `FRONTDESK_AGY_MODEL`). DM `/frontdesk agy` / `/frontdesk claude` to switch engines, and `/quota` to check local weekly remaining quotas for all three providers.
3. On each turn, the front desk reads `router/ROUTER.md`, `router/ROUTER.local.md` (if present), and the registry, then dispatches work (`python3 router/ask.py --frontdesk`) or starts a new session (`python3 router/spawn_session.py`). A new session opens a tab in herdr, creates a group within about 10 seconds, and sends the initial task.
4. When a session completes a turn, the bridge reads its transcript and posts a green `结果` (Result) card back to the corresponding group.
5. In the group, `@bot` sends a task directly into the terminal. The group owner can send commands starting with `/` without `@`.

```mermaid
sequenceDiagram
    participant U as Mobile Lark (owner)
    participant MB as Mac bridge
    participant FD as Mac front desk
    participant S as Task session (herdr)
    participant G as Session group

    U->>MB: DM task
    MB-->>U: Receipt card (received, processing)
    MB->>FD: Headless session turn (claude -p / agy -p)
    alt Dispatch to existing session
        FD->>MB: ask.py --frontdesk --to session-name
        MB->>G: Post gray original-message record
        MB->>S: Type into terminal
    else Start new session
        FD->>S: spawn_session.py opens herdr tab
        MB->>G: Auto-create group within ~10s
        MB->>S: Send initial task
    end
    FD-->>MB: Return front desk summary
    MB-->>U: Reply card (Claude orange / Gemini blue)
    S-->>MB: Turn finished (read transcript)
    MB->>G: Post green Result card
    U->>G: "@bot continue" or "/status"
    G->>MB: Receive group event
    MB->>S: Type into terminal (OK reaction within 8s)
```

### Two ways to manage remote sessions

| Aspect | Mac direct (`groups_by: "mac"`) | Server bridge (`groups_by: "server"`) |
|---|---|---|
| Who creates groups and posts replies | Mac bridge (Mac bot) | Server bridge primary node (Server bot) |
| Connection method | Mac maintains one persistent ssh connection per host; remote script runs via stdin with no installation | Primary node relays through the shared directory to nodes in the same cluster; hosts outside the cluster are reached via ssh from the gateway node |
| When Mac sleeps | All these groups pause; replies catch up on wake, but inputs sent while asleep are not replayed | Unaffected; only dispatching/spawning from the Mac front desk to servers requires Mac to be awake |
| Remote image/file fetch credentials | Mac bot credentials stored on server at `~/.config/lark-bridge/app.json` (`remote_lark_setup.py`) | Server bot credentials stored at `~/.config/lark-bridge/server-app.json` (`server_bot_setup.py`) |

Each cluster's groups are managed only by the side specified in `groups_by`, so messages are never posted twice. See [Remote servers and server bridge](docs/setup-server.md) for details.

## Prerequisites

### Lark apps and permissions (human action needed)

The Mac bot and server bot are two separate custom enterprise apps with essentially the same console setup:

1. Create a custom enterprise app on the Feishu Open Platform (`https://open.feishu.cn/app`) or Lark International (`https://open.larksuite.com/app`).
2. Under "Add Features", enable "Bot".
3. Under "Permissions & Scopes", import the 18 app-identity (tenant) permissions. If you want group avatars, also add `im:resource:upload`. If you want Lark tags, also add user-identity permissions `im:feed_group_v1:read` and `im:feed_group_v1:write`.
4. Under "Events & Callbacks", choose "Receive events through persistent connection" (long connection) and subscribe to `im.message.receive_v1` (no public callback URL needed).
5. Optional: configure quick-action buttons under "Bot" -> single-chat menu (see [Mac setup guide](docs/setup-mac.md#73-单聊快捷菜单可选需要人操作)).
6. Include yourself in the availability scope, create and publish a version, and wait for admin approval to take effect.

For the complete 18-permission JSON, per-scope explanations, and how to get `open_id`, see [Mac setup guide](docs/setup-mac.md#第-1-阶段创建飞书应用与取-open_id).

> Note: `docs/lark-permissions-full.json` (18 scopes) and `docs/lark-permissions-dm.json` (first 3 scopes) are included in the repository and read directly by `./check-bot.sh`.

### Installing tools

Only official channels are listed; refer to each tool's official docs for exact commands. When pushing code from Mac, the server bridge hardcodes `~/.local/bin/lark-cli` and `~/.local/bin/claude` (see `render_config` in `router/server_bridge.py`). For Linux-only installs, `install.py` writes the absolute paths found on the machine into the config. `install.py` only checks for tools and does not download them.

| Tool | Mac | Server (Linux) |
|---|---|---|
| `herdr` | Official: `curl -fsSL https://herdr.dev/install.sh \| sh` (also supports Homebrew, mise, Nix); run `herdr --version` after installing | Same; the server bridge and remote script look in `PATH` or `~/.local/bin/herdr` |
| `node` + `lark-cli` | `brew install node`, then `npm i -g @larksuite/cli` | Install node into home directory (e.g. extract official tarball to `~/.local/opt/` and symlink `node` and `npm` into `~/.local/bin`), then `npm i -g --prefix ~/.local @larksuite/cli` to get `~/.local/bin/lark-cli` |
| Claude Code | Install per Claude Code official docs (Homebrew or official install script), then run `claude` interactively once to log in | Official install script installs to `~/.local/bin/claude`; run `claude` interactively once to log in |
| `codex` (optional) | Install per Codex CLI official docs (e.g. `npm i -g @openai/codex`), then run `codex` interactively once to log in | Same; must be in `PATH` or `~/.local/bin` |
| `agy` (optional, Antigravity CLI) | Official install script `https://antigravity.google/cli/install.sh`: download and inspect with `curl -fsSL https://antigravity.google/cli/install.sh -o agy-install.sh`, then run `sh agy-install.sh` to install to `~/.local/bin/agy` (the script adds `~/.local/bin` to `PATH` in `~/.bashrc`, `~/.profile`, `~/.zshrc`; remove duplicates if already present); run `agy` to log in (human action needed); on Mac, when `config.AGY` is empty, the front desk and `/quota` check `PATH` first, then `~/.local/bin/agy` | Same; on shared `/home`, install once. Works headless too (human action needed): ssh in, run `agy`, open the printed URL with a Google account that has a Gemini subscription, and paste the code back into the terminal; credentials are saved in `~/.gemini/antigravity-cli/`, so log in once for shared `/home`; server config fixes `AGY = ~/.local/bin/agy` |
| `ffmpeg` (optional, voice) | `brew install ffmpeg` | Not needed |
| `tmux` (optional) | Not needed | Install via system package manager; used by the bridge only for sessions running in tmux, not for herdr sessions |

### Tested versions

Verified OS and tool versions:

| Tool | Mac | Server | Notes |
|---|---|---|---|
| macOS | 27.2 | — | LaunchAgent daemon |
| Server OS | — | Ubuntu 24.04 | |
| Python | Project `.venv` (any python3 ≥ 3.9; tested 3.9.6) | System python3 ≥ 3.9 (tested 3.12.3) | Bridge uses stdlib only, no `pip install`; remote script supports 3.8+ |
| `lark-cli` (`@larksuite/cli`) | 1.0.69 | 1.0.69 | Requires node |
| node | v26.7.0 | 24.21.0 | Required by `lark-cli` |
| `herdr` | 0.9.5 | 0.9.5 | Adapter written for 0.9.x |
| Claude Code | 2.1.330 | 2.1.332 | Must support `claude -p`, `--resume`, `--output-format stream-json` |
| `codex` (codex-cli) | 0.172.0 | 0.162.1 | Only needed for Codex sessions |
| `agy` (Antigravity CLI) | Auto-updated (not pinned) | Auto-updated (not pinned) | Only needed for agy sessions or agy front desk |
| `ffmpeg` | 9.0.2 | — | Only needed for voice transcription |
| `tmux` | Not installed | Present | Fallback to herdr on servers |
| `crontab` | — | Present | Server bridge uses `@reboot` for autostart |
| `gh` | Present | — | Used only by maintainers when syncing the repo |

## Configuration files

All local configuration files are ignored by `.gitignore` and store no App Secrets (App Secrets stay in `lark-cli` storage or in server 0600 credential files).

1. **`router/config.py`** (copied from `router/config.example.py`):
   - Required fields: `LARK_CLI` (absolute path), `LARK_PROFILE`, `LARK_CONFIG_DIR`, `APP_ID`, `USER_OPEN_ID`, `CLAUDE` (absolute path), `WORKDIR` (recommended `Path("<CODE_DIR>/frontdesk")`). For Feishu tenants, also change `LARK_BRAND` to `"feishu"` (template default is `"lark"`; must match `lark-cli config init --brand`).
   - Self-check does not execute `config.py`; it parses literals and also recognizes `str(Path.home() / "a" / "b")` (so the template's `LARK_CONFIG_DIR` counts as filled). Any value containing `example`, `xxxx`, `<`, or `your_` is treated as unfilled, so template values like `APP_ID = "cli_example0000"` and `USER_OPEN_ID` must be replaced with real values.
   - The template already includes Mac front desk engine settings: `FRONTDESK_KIND`, `AGY`, `FRONTDESK_AGY_MODEL`, `FRONTDESK_AGY_EFFORT`, `FRONTDESK_AGY_TIMEOUT`.
2. **`herdr.local.json`** (placed in `<CODE_DIR>/`, copied from `herdr.example.json`):
   - Specifies the bridge's dedicated `session` (e.g. `"lark"`) and `allowed_workspace_ids` (e.g. `["w1"]`). Set `executable` to the absolute path from `which herdr`.
3. **`router/clusters.json`** (copied from `router/clusters.example.json` and edited; shared by Mac and servers):
   - Declares each cluster's `hosts`, `groups_by` (`"mac"` or `"server"`), `reach` (`"local"`, `"ssh"`, or `"ssh@<gateway-node>"`), and `auto_group`.
   - After editing: the Mac bridge reads the `groups_by: mac` host list once at startup, so restart the Mac bridge (use `router/restart_when_idle.sh` if tasks are running). On the server side, re-run `server_deploy.py push` and restart nodes.
4. **Optional local routing rules**: `router/ROUTER.md` and `router/SERVER_ROUTER.md` in the repo hold generic rules only. Put local host names, session names, and personal conventions in `router/ROUTER.local.md` and `router/SERVER_ROUTER.local.md` in the same directory (not tracked in git; optional). `server_deploy.py push` pushes `SERVER_ROUTER.md`, `SERVER_ROUTER.local.md`, and `clusters.json` together to the server.
5. **Server `config.py`**: Do not write this by hand. `server_deploy.py push` renders it automatically from the Mac config and `clusters.json`.

For all config fields, validation rules, and optional `ACCESS_GATE` setup, see [Configuration reference](docs/config.md).

## Starting and keeping it running

Using `install.py` at the repository root is recommended for both initial install and upgrades (Mac only: `python3 install.py --platform mac`; Linux only: `python3 install.py --platform linux --app-id <APP_ID>`; both: `python3 install.py --platform mac --server <cluster-name> --app-id <SERVER_APP_ID>`; supports `--dry-run` and `--check`). The individual commands below still work on their own.

### Mac

Under `<CODE_DIR>`, create the virtual environment, initialize the `lark-cli` profile, fill in config, run offline tests, then start and install autostart:

```sh
./test.sh
router/start.sh
.venv/bin/python router/service.py status
```

Login autostart (make sure `herdr.local.json` exists, run `router/stop.sh` to stop the manually started bridge above, and stop any manually started `herdr server`):

```sh
.venv/bin/python router/autostart.py install
.venv/bin/python router/autostart.py status
```

This installs and loads two LaunchAgents: `local.lark-cc-bridge.herdr` and `local.lark-cc-bridge.bridge`. See [Mac setup guide](docs/setup-mac.md) for the full procedure.

### Server (second bot)

Run these in order under `<CODE_DIR>` on Mac (the first command prompts you to paste the server bot's App Secret; add `--brand feishu` for Feishu China—default is `lark`—matching `LARK_BRAND` in Mac `config.py`):

```sh
.venv/bin/python router/server_bot_setup.py --app-id <SERVER_APP_ID>
.venv/bin/python router/server_deploy.py push --app-id <SERVER_APP_ID> [--bot-name <server-bot-display-name>] [--frontdesk-node server-a] [--input-open] [--host server-a] [--dry-run]
.venv/bin/python router/server_deploy.py keepalive [--hosts server-a,server-b,server-c] [--no-cron]
```

Then DM the 8-digit pairing code to the server bot in Lark (human action needed). For full deployment, primary election, and cross-cluster gateway details, see [Remote servers and server bridge](docs/setup-server.md).

### Linux only (no Mac needed)

After cloning the repository on the Linux machine, run from the repo root (paste App Secret via stdin when prompted; human action needed):

```sh
python3 install.py --platform linux --app-id <APP_ID> --dry-run
python3 install.py --platform linux --app-id <APP_ID>
```

DM the printed 8-digit pairing code to this bot (human action needed). After receiving `配对好了：…`, verify:

```sh
python3 install.py --platform linux --check
```

To upgrade, run `git pull` and then `python3 install.py --platform linux` again; the running bridge is not restarted. Only if the installed files actually changed does it print `⚠️ 在跑的桥还是旧代码` (warning: the running bridge is still on old code) and give a `pkill -TERM` command. Run that command when the front desk is idle, and the restart loop starts the new code 10 seconds after the old process exits. For all flags, autostart methods, and caveats, see [Remote servers and server bridge: Linux only](docs/setup-server.md#7-只装-linux不需要-mac).

## Acceptance checklist

Run these checks in order; passing all of them completes end-to-end verification. For Mac-only setups, stop at item 18. If all remote hosts use `groups_by: "mac"` without the server bridge, add item 19 (`clusters.py check`). For Linux-only setups, replace item 1 with running `./test.sh` on Linux, run `python3 install.py --platform linux --check`, and then run the server-bot items (item 23 pairing, item 24 `/ping`, item 25 `server_bridge.py status`). If you only have one server, replace `server-b` in the table with that server's label and list it in `auto_group` in `clusters.json`.

| # | Action (command or Lark message) | Pass criteria |
|---|---|---|
| 1 | Mac terminal: `./test.sh` | Exit code 0; output contains `Ran N tests` and `OK` (offline, does not rely on real config) |
| 2 | Mac terminal: `./check.sh` | Every check line starts with `OK` (the last two lines are fixed notes, not checks; without `vendor/` or `upstream/`, `upstream_files_unchanged` is marked skipped and passes), `Pending bridge fields: none`, exit code 0 |
| 3 | Mac terminal: `./check-bot.sh` | JSON output has `dm_required_scopes_present: true`, `required_unmatched_scopes: []`, `message_receive_event_subscribed: true`, `event_subscription_verification: "verified_current_online_version"` |
| 4 | Mac terminal: `router/start.sh`, inspect `router/bridge.log` | stdout prints `{"status": "started", ...}`; log shows `bridge up (...), groups: True` and `consumer started` |
| 5 | Phone DM to Mac bot (human action needed): `/ping` | Replies `pong：通路正常。当前空闲。` without `（会话群未启用）` (session groups not enabled) at the end |
| 6 | Phone DM to Mac bot (human action needed): send a normal task | First receives an orange receipt card, then a front desk reply card (Claude orange, with model name in title) |
| 7 | Phone DM to Mac bot (human action needed): `/status`, `/frontdesk`, `/quota` | `/status` shows engine and session ID; `/frontdesk` returns the current engine card; `/quota` returns Claude, Codex, and Gemini quota sections (missing or unreadable tools show `查不到：<原因>` (unable to check: `<reason>`), e.g. `FileNotFoundError`, which counts as a pass) |
| 8 | (If `agy` is installed) Phone DM to Mac bot (human action needed): `/frontdesk agy`, send a message, then `/frontdesk claude` and send a message | After switching to agy, reply card is blue with Gemini model name in title; after switching back to Claude, reply card is orange |
| 9 | Phone DM to Mac bot (human action needed): send an image, then within 2 minutes ask "What is in this image" | First replies `📎 收到图片…` (image received...), then answers with the image contents |
| 10 | Phone DM to Mac bot (human action needed): "Start a new session to do X" (triggers front desk to call `spawn_session.py`) | A new tab opens in herdr; within ~10 seconds a group named `<name> · <title>` is created with you as owner; help text and a gray `前台派活` (front desk dispatch) record are posted; a green `结果` card is posted when the turn ends |
| 11 | Phone in session group (human action needed): `/status` (no `@`) | Replies with status, last-turn model, session ID, and the last 12 lines of the screen |
| 12 | Phone in session group (human action needed): `@bot reply hi` | An OK reaction appears on your message within 8 seconds, followed by a green result card |
| 13 | Phone in session group (human action needed): `/model sonnet` | Posts `🔄 切到 …` (switching to ...), then `✅ 已重开（会话号不变…）` (reopened with the same session ID...), and after the next turn posts `✅ 核实：这一轮实际用的是 …` (verified: this turn actually used ...) |
| 14 | Phone in session group (human action needed): `/exit` | Group is dissolved; DM receives `【名字】已结束（…）。` ([name] ended (...).) with the resume command |
| 15 | (If `codex` is installed) Phone DM to Mac bot (human action needed) with explicit instructions, e.g. "Use spawn_session.py --kind codex to start a session named codex-test in `<dir>`"; then send `/model` in the group | Group is created with `（codex）` in its name and posts a green result card after the turn; bare `/model` in the group lists Codex options; on Mac, `router/sessions_registry.txt` includes the session and `router/bridge.log` has matching entries |
| 16 | (If `agy` is installed) Phone DM to Mac bot (human action needed): "Start a new session with agy to do X" | Group is created with `（agy）` in its name and posts a green result card after the turn |
| 17 | Mac terminal: run `router/stop.sh` to stop the bridge started in item 4 and stop manually started `herdr server`, then run `.venv/bin/python router/autostart.py install` and `status`, then log out and back in (human action needed) | Both labels show `loaded: true` and `state: running`; DM `/ping` works after logging back in |
| 18 | (If `im:resource:upload` is enabled) Mac terminal: `.venv/bin/python router/group_style.py backfill` (processes active session groups only; keep one group open before `/exit`) | Each active group outputs `avatar: "ok"` (skip if this scope is not enabled; other features are unaffected); `tags` is a list of tag names if authorized, or `skipped: no user authorization` otherwise |
| 19 | Mac terminal: `.venv/bin/python router/clusters.py list`; `.venv/bin/python router/clusters.py check cluster-a` | `list` prints one line per cluster; `check` ends with `== 结论：可以用。` (conclusion: ready to use) and exit code 0 (`codex`, `agy`, `tmux` are optional and reported as notes, not missing) |
| 20 | Mac terminal (human pastes Secret): `.venv/bin/python router/server_bot_setup.py --app-id <SERVER_APP_ID>` | Prints `✅ 配好了。…` (configured...) and shows an 8-digit pairing code |
| 21 | Mac terminal: `.venv/bin/python router/server_deploy.py push ...` | Prints `{"ok": true, "files": <file-count>, "replaced": <replaced-count>, "backup": ".prev-<timestamp>" or null}` with exit code 0 |
| 22 | Mac terminal: `.venv/bin/python router/server_deploy.py keepalive` | Each node returns `"ok": true` (`"already": true` under `"boot"` if already running) and `"added": true` under `"cron"` (`"added": false` if the entry already exists) |
| 23 | Phone DM to server bot (human action needed): send the 8-digit pairing code | Replies `配对好了：…` |
| 24 | Phone DM to server bot (human action needed): `/ping` | Replies `pong：服务器桥正常，主节点是 server-?。前台空闲。` (pong: server bridge OK, primary node is server-?, front desk idle) |
| 25 | Terminal on any node: `python3 ~/.local/share/lark-bridge-server/router/server_bridge.py status` | Each node shows `心跳 N 秒前` (heartbeat N seconds ago) with N < 90, exactly one is marked `（主）` (primary), and only the primary node has event bus `running` |
| 26 | 60 seconds after the server bridge starts, check `~/.local/share/lark-bridge-server/router/remote-links.json` on any server node (command in [docs/setup-server.md](docs/setup-server.md#55-服务器文件布局与状态检查)) to confirm `server-b` has `state` set to `connected` (`server_bridge.py status` does not check host connections, and `clusters.py sessions` only prints `（没有）` (none) when there are no sessions; confirm connected first so already-running sessions are not recorded as baseline); then (human action needed) start a claude session in herdr on `server-b` (e.g. open a tab in `herdr --remote server-b --session server-b`, run `claude`, choose "Yes, I trust this folder"; `server-b` must be in `auto_group`); in the new group on phone (human action needed), send `/input on`, then `@bot ...` | `server-b` is `connected` in `remote-links.json`; starting the session makes the server bot auto-create a group (`<host-label>/<session-name> · <dir-name>`, read-only by default); after owner sends `/input on`, `@bot ...` types into the terminal and posts a result card |
| 27 | Phone DM to Mac bot (human action needed) with explicit instructions, e.g. "Use ask.py to tell `server-b/<name>` to reply hi" (so the front desk runs `python3 router/ask.py --frontdesk --to server-b/<name> ...`; do not run directly inside an agent terminal such as Claude Code) | The server group shows a gray dispatch record and posts a result card; on the front desk side, `ask.py` output includes `"via_server": true` (`outcome` is `delivered` when input is on, `refused:remote_read_only` when off); for targets under `groups_by: "server"`, Mac's `ask.py` forwards directly over ssh without writing to Mac's `router/asks/`, and the dispatch record is written to `~/.local/share/lark-bridge-server/router/asks/done/` on the server |
| 28 | (Skip if you have only one server, as there is no failover) On the current primary node, run `pkill -TERM -u "$(id -u)" -f '^python3 server_bridge.py run --node <node>$'` (or `kill -TERM <pid>`); after the long connection recovers, DM `/ping` to the server bot from phone (human action needed) | Another node takes over as primary within 5 seconds (lock retried every 5 seconds), and the long connection recovers 20–40 seconds later (messages sent during those 20–40 seconds may be missed); `run-node.sh` restarts the old primary after 10 seconds; `status` shows the new primary; DM `/ping` returns the new primary node name |
| 29 | Optional, (human action needed) and requires reboot permission: reboot one server node, then run `server_bridge.py status` on any node after it boots; if you cannot reboot, skip and only confirm `crontab -l` contains `@reboot …/boot.sh # lark-bridge-server` | The rebooted node restarts the server bridge and resumes heartbeats automatically (not yet verified on a real reboot; see "Work in progress") |
| 30 | (When `ACCESS_GATE` is configured; if using plain ssh with no access gate, leave `ACCESS_GATE = {}` in `config.py` and skip) Trigger one access-gate denial, check the server bot DM on your phone, and reply `好了` (done) (human action needed) | Server bot DMs `【server-a 网关】…` ([server-a gateway] ...) with the raw output once; after replying `好了`, it retries once |

## Common pitfalls

Top issues are summarized below. See all 37 items in [Common pitfalls and troubleshooting](docs/troubleshooting.md):

- **The ssh private key used by the bridge cannot have a passphrase and cannot rely on ssh-agent**: The Mac bridge environment allowlist (`router/envpolicy.py`) excludes `SSH_AUTH_SOCK` and always passes `ssh -o BatchMode=yes` (`router/remote.py`); the gateway node started via `@reboot` cron also has no agent. The key used by the bridge must be passphrase-free and independent of ssh-agent, and verified under the simulated bridge environment (see [Remote servers and server bridge](docs/setup-server.md#14-桥连服务器用的-ssh-密钥与验证需要人操作)).
- **Do not share one Lark app across two bridges**: Two long connections split events at random and both sides drop messages.
- **Do not run `--resume` on the same session ID in two places at once**: On shared `/home`, the bridge cannot prevent two processes from writing to the same transcript simultaneously.
- **Nodes sharing `/home` must set `HERDR_SESSION` per hostname**: Otherwise default herdr sessions on different login nodes collide.
- **Use absolute paths for tools in `router/config.py` and remove all template placeholders**: Background LaunchAgents do not inherit shell `PATH`; values containing `example`, `xxxx`, `<`, or `your_` fail the self-check.
- **Changes to `router/clusters.json` must be applied on both sides**: The Mac bridge loads the `groups_by: mac` list once on startup and needs a restart (use `router/restart_when_idle.sh` when tasks are running); on the server side, re-run `server_deploy.py push` and restart nodes.
- **Do not use Claude Code's native `/model` or `/effort`**: They overwrite `~/.claude/settings.json` and affect defaults for all new sessions. Use the bridge's `/model` and `/effort` commands instead.
- **Remote groups are read-only by default, and typing is blocked when the input box has a draft**: The owner must send `/input on` before sending input or `/exit`; if `/esc` leaves a draft in the input box, send `/discard` to clear it.
- **Do not run `stop.sh` / `start.sh` from inside a front desk session**: It kills the current turn as well. Use `restart_when_idle.sh` instead.
- **How to invoke scripts**: Docs use `.venv/bin/python router/xxx.py` or `python3 router/xxx.py`; directly runnable scripts also have the executable bit set.

## Security notes

See [Security notes](docs/security.md) for the full security model. Understand these boundaries before going live:

- **Bypass permission scope**: Claude Code (`--dangerously-skip-permissions`), Codex (`--dangerously-bypass-approvals-and-sandbox`), agy (`--dangerously-skip-permissions`), and the front desk all run with approvals bypassed. Anyone or any bot allowed to dispatch tasks in a group can effectively run commands as your user on that machine.
- **Identity and group permissions**: DMs accept only `USER_OPEN_ID` (Mac) or the paired `open_id` (server). In local groups, colleagues and other bots can only send plain-text tasks; every command, key press, menu choice, `/type`, and attachment is accepted from the group owner only. Remote groups are read-only by default, and even after input is enabled, only the group owner is accepted. Session-side scripts verify identity through the process tree; forged session environment variables do not count.
- **No credentials in code or config**: The Mac bot Secret lives in `lark-cli` storage (and in `~/.config/lark-bridge/app.json` with mode 0600 on the server if `remote_lark_setup.py` was run). The server bot Secret lives in `~/.config/lark-bridge/server-app.json` (0600) on the server and in the lark-cli store initialized from it by the primary node (`~/.config/lark-bridge/lark-cli/<node>`), passed over ssh stdin with no copy kept on Mac. All outbound text is automatically redacted.
- **Never bypass access control**: When `ACCESS_GATE` is configured, the bridge never auto-approves or bypasses it; it only notifies you to handle it manually.
- **Shared `/home` boundary**: `0600` permissions isolate other regular users only; machine administrators and root can still read your credentials and session transcripts.

## Work in progress

As of 2026-11-27, the following items are still in progress or unverified:

- **Autostart after a real server reboot**: Under cron, `PATH` is only `/usr/bin:/bin`. Both `boot.sh` and `run-node.sh` prepend `export PATH="$HOME/.local/bin:$PATH"` and were verified in a simulated cron environment, but autostart after an actual machine reboot has not yet been verified.
- **Server front desk following the primary node**: Currently pinned to `FRONTDESK_NODE` (defaults to the gateway node).
- **Multiple gateways**: `/renew` currently requires exactly one gateway node.
- **Isolating credentials from bypass sessions**: Planned separation of bot credentials and bypass sessions into different accounts or sandboxes.
- **Clusters without shared `/home`**: Locking, relaying, and deployment currently assume shared `/home` across a cluster (`shared_home` is not yet read by code).
- **Passphrase-protected ssh keys + ssh-agent**: Requires adding `SSH_AUTH_SOCK` to the environment allowlist (`router/envpolicy.py`), which is not changed yet and still under discussion.
- **Multi-node and gateway support for Linux-only installs**: The first version supports a single Linux machine only. Shared-`/home` multi-node clusters and gateway access to external clusters are planned for phase two (for now, write `router/clusters.json` manually and use the deploy-from-Mac workflow in [Remote servers and server bridge](docs/setup-server.md)).
- **A few parts of per-platform installation are only covered by unit tests so far**: credential check, pairing, and sending/receiving messages with a real bot (Linux only); the `systemd --user` branch; writing crontab on a real machine; the three Mac `--server` steps; and creating a new `.venv`. The remaining Linux-only steps have been verified on a real Ubuntu 24.04 machine with an isolated temporary HOME, and Mac `--check` has been run on a real Mac.

## Documentation index

| Document | Contents |
|---|---|
| [docs/agent-checklist.md](docs/agent-checklist.md) | Step-by-step checklist for coding agents (checkable items with machine, command, pass criteria, and (human action needed) markers) |
| [docs/setup-mac.md](docs/setup-mac.md) | Mac setup from scratch: Lark app, 18 scopes, lark-cli, herdr, self-check, autostart, voice, DM menu, avatars, and tags |
| [docs/setup-server.md](docs/setup-server.md) | Remote servers and server bridge: HERDR_SESSION, three startup modes, deployment, pairing, primary election, cross-cluster gateway, and ACCESS_GATE |
| [docs/config.md](docs/config.md) | Configuration reference: `router/config.py`, `herdr.local.json`, `router/clusters.json`, `ACCESS_GATE`, and auto-generated server config |
| [docs/usage.md](docs/usage.md) | Daily usage guide: full DM and group command tables, DM menu, quota check, three-tier message cards, model switching, restart recovery, attachment limits, and all session tools |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Full troubleshooting manual (all 37 pitfalls with module references) |
| [docs/security.md](docs/security.md) | Security model, permission boundaries, credential management, and outbound redaction |

## Maintainers: repository sync script

Maintainers use `scripts/sync-export.sh` to sync code from the private source directory to the public repository (source directory is read-only):

```sh
scripts/sync-export.sh --src <bridge-src-dir> --blocklist <local-blocklist> [--message "commit message"] [--dry-run] [--no-push]
```

Environment variables `LCB_SRC` and `LCB_BLOCKLIST` can replace the two required arguments; use `-h` / `--help` for usage. `--src` must contain `router/` and cannot be the repository itself; the blocklist must live outside the repository.

The script runs six steps in order and aborts the commit if any step fails:

1. `rsync -a --delete --exclude-from=scripts/export-exclude.txt <src>/ <repo>/`: syncs code while excluding venv, logs, local configs (`config.py`, `herdr.local.json`, `clusters.json`, `asr_local.py`), runtime state directories, credential files, and repo-maintained overlays (`/scripts/`, `/.gitignore`, `/*.example.json`, `docs/`, `README.md`, `frontdesk/`, etc.). After rsync (when not `--dry-run`), copies `docs/lark-permissions-full.json` and `docs/lark-permissions-dm.json` from the source directory into `docs/`.
2. Top-level allowlist and leak check: top-level allows only `router tools tests assets scripts docs frontdesk README.md README.en.md install.py .gitignore check.sh test.sh check-bot.sh herdr.example.json LICENSE` and `*.example.json` (`LICENSE` is not present yet and will be added on open-sourcing), and forbids any staged local state or config files.
3. Blocklist scan: `python3 scripts/blockscan.py --blocklist <blocklist> <repo>` (case-insensitive, `re:` prefix for regex, `#` for comments; does not print matched text; pass `--summary` for counts only).
4. Secret scan: `python3 scripts/secretscan.py <repo>` (also runs `gitleaks` or `trufflehog` if installed).
5. Offline tests: `PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -q`, then cleans up `__pycache__`.
6. `git add -A`, commits with the repo's local identity (including a `Co-Authored-By` line) when there are changes, and runs `git push origin HEAD` unless `--no-push` is set. `--dry-run` only prints `git status --short` without committing.
