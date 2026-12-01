# 日常使用与会话工具手册

本文涵盖 Mac 机器人私信命令、单聊菜单、额度查询、会话群交互与命令表、三级消息卡片、模型切换、重启接回、附件限制以及供前台和任务会话调用的全部脚本。

---

## 1. Mac 机器人私信命令与前台引擎

### 1.1 私信命令

命令会先 `.strip().lower()` 处理。前台的回复、回执和 `/frontdesk` 的回答均为卡片，按引擎配色（Claude 橙色、Gemini 蓝色），标题带模型名（取自 `FRONTDESK_MODEL` / `FRONTDESK_AGY_MODEL`）：

| 输入 | 行为 |
|---|---|
| `/ping`、`ping` | 回复 `pong：通路正常。当前空闲。`／`当前有任务在跑。`（会话群未启用时末尾附加「（会话群未启用）」） |
| `/help`、`help`、`/?` | 发送帮助信息（含 `/frontdesk`、`/quota` 及图片、文件、语音用法） |
| `/status` | 空闲显示排队数、前台引擎和会话号；忙碌显示已运行分钟数、引擎、前 80 字、最近动作、最近 300 字和排队数 |
| `/cancel` | 向当前前台轮次的进程组发送 `SIGTERM`，回「正在取消当前任务。」 |
| `/new` | 清空**当前引擎**的会话号，下一条消息开新会话（不影响另一个引擎保存的会话号） |
| `/frontdesk` | 不带参数查看当前引擎与会话号；`/frontdesk agy`（也认 `gemini`、`neon`）或 `/frontdesk claude` 切换，当前轮次结束后生效 |
| `/quota`、`/usage` | 查本机 Claude、Codex、Gemini（agy）每周剩余额度，不跑模型（没装的那家如实说明） |
| `/groups` | 列出会话群（含群分享链接和工作文档链接，停用的标「（已停用）」） |
| `/group 会话名` | 为该会话建群或恢复转发；未登记则自动登记再同步 |
| `/ungroup 会话名` | 将群设为 paused，停止转发 |
| `/stop` | 取消当前任务，回复「远程通道已关闭。回到电脑后可以重新启动。」并干净退出（LaunchAgent 不会自动拉起） |
| 语音 | 后台转写后回复「听到的是：「…」」再排队 |
| 图片 | 立即下载，等待 2 分钟内的下一条文字合并交给前台 |
| 文件 | 仅记录 `lark-file:<消息 id>` 引用不立即下载，等待 2 分钟 |
| 转发的卡片 / 聊天记录 | 读取原文，与 10 分钟内你发送的下一条文字一起交给前台；如果 3 秒内没等到文字，先回复「📎 收到转发的「…」」 |
| 引用回复 | 把被引用消息的原文附在你的话后面，一起交给前台（标明仅作参考资料，每条最多 4000 字，密钥打码） |
| 视频（media） | 回复「暂不支持视频，这条没有转交。」 |
| 其余文字 / post | 排队交给前台执行一轮 |

### 1.2 单聊快捷菜单（可选）

如在开发者后台配置了单聊菜单（动作选「发送文字消息」，配置方法见 [Mac 端搭建指南](setup-mac.md#73-单聊快捷菜单可选需要人操作)），点菜单项等于发出以下文字（不分大小写）：

- `当前模型` → `/frontdesk`
- `切到 Claude` → `/frontdesk claude`
- `切到 Gemini` → `/frontdesk agy`
- `额度` / `查询额度` / `剩余额度` → `/quota`

### 1.3 额度查询机制

`/quota`（或 `/usage`）不跑模型，分别调用：`claude -p /usage --output-format json`、`codex app-server`（读 rate limits）、`agy -p /usage`。每个工具都在干净环境、空临时目录里运行，不读、不打印任何凭据，不改工具自身设置。在 Mac 终端也可以单独运行预览输出：

```sh
python3 router/quota.py
```

### 1.4 前台排队、重试与双引擎

- **排队与进度**：一次只执行一轮；每 20 分钟发一次「还在处理中。」+ 状态。
- **API 断网重试**：若回复以 `API Error` 开头且含网络错误字样，每 30 秒探测 `https://api.anthropic.com/`（任意 HTTP 状态即算连通），通后自动重做，最多 3 次。
- **Claude 引擎**：每轮先读 `router/ROUTER.md`、`router/ROUTER.local.md`（本机规则，有就读）和 `router/sessions_registry.txt`；禁止在轮次里直接跑 `stop.sh`/`start.sh`，需要重启时用 `nohup <CODE_DIR>/router/restart_when_idle.sh >/dev/null 2>&1 &`。
- **agy 引擎**：由于 agy 没有 `--append-system-prompt`，桥每轮前把通道规则、Claude 前台的记忆、`frontdesk/AGENTS.local.md`（本机规则，可选）和 `frontdesk/agy-notes.md` 写入 `frontdesk/GEMINI.md`（控制在 22,000 字节内）；第一次接手会读 `frontdesk/HANDOFF-frontdesk.md`（可选，不存在就跳过）。这些文件都在 `frontdesk/` 里，不进仓库。Claude 与 agy 的会话号分开保存在 `state.json` 的 `session_id` 和 `agy_conversation_id`，切回去接着原来的对话。

---

## 2. 会话群生命周期与消息规则

### 2.1 会话如何拿到群

- 桥每 60 秒（或检测到 `router/sync.now` 时立即）扫描白名单工作区内的 `claude`、`codex`、`agy` 会话。
- **建群条件**：Claude 会话需**同时**在白名单工作区且登记在 `router/sessions_registry.txt`（格式：`名字 | 目录或仓库 | 在做什么 | 更新时间`，`#` 开头为注释，名字不可含 `|`）；Codex 与 agy 在白名单工作区会自动登记。同名会话出现在多个工作区且登记表未写 `工作区/名字` 时不建群。
- **群属性与命名**：私有群，你是群主，机器人是管理员。群名格式为 `<name> · <title>`（远端为 `<主机>/<name>`，非 claude 加「（codex）」「（agy）」，截断至 60 字）。会话 `/rename` 改名或 `/clear` 换会话号时自动沿用原群。
- **群头像与标签**：头像按种类取 `assets/avatars/claude.png`、`codex.png`、`gemini.png`（首次上传后缓存 `image_key` 至 `router/group_style.json`）。飞书标签按种类（`Claude`/`Codex`/`Gemini`）和位置（`本机` 或 `clusters.json` 集群名）归类，复用同名标签且从不修改你的其他标签。

### 2.2 群消息路由规则

- 忽略机器人自己的消息。
- 图片、文件和语音只接收群主发来的；图片和文件缓存 10 分钟，与群主下一条 `@` 任务合并；视频拒收。
- **不 `@` 机器人**：仅两类消息有效——群主发的 `/` 开头命令，或群主发语音且群内真人数 ≤ 1（真人数缓存 5 分钟，查询失败按 1 人计）。
- **`@` 机器人**：以 `/` 开头的视为命令；可解析为菜单选项数字（「2」「选2」「第2项」「选第二项」）的视为选菜单；其余视为任务。
- **谁能做什么**：所有命令（含 `/status`、`/screen`、`/help`、`/uncertain`）、按键、菜单选择、`/type` 和附件都只认群主本人，其他人发送会收到「这个命令只有群主本人能用」。本机群里的同事只能 `@机器人` 发纯文字任务；其他机器人也只能派纯文字任务，且受限流约束（10 分钟内超过 8 次会暂停 30 分钟，群主发 `/bots on` 可提前恢复）。远端群默认只出不进（仅输出，不接收输入），开启 `/input on` 后也只认群主本人。
- 非群主派发的任务在输入终端前，会自动加上「【来自 `<名字>`】」前缀；消息开头的 `!` 会自动替换为全角「！」，以防触发 Claude Code shell 模式。
- 含控制字符（换行和制表符除外）的消息会被直接拒绝，不会输入终端。

### 2.3 群命令完整表

群主发斜杠命令不用 `@`；`@机器人` 发任务或选菜单时要 `@`。

| 命令 | 作用 | 谁能用 |
|---|---|---|
| `@机器人 <任务>` | 作为任务打进终端 | 群主；本机群的同事和其他机器人只能发纯文字 |
| `@机器人 2` | 卡在菜单上时选第 N 项 | 仅群主 |
| `/status` | 状态、最近一轮实际模型与强度、会话号 + 屏幕最后 12 行；有送达不确定的输出时提示条数 | 仅群主 |
| `/screen` | 返回整屏（45 行） | 仅群主 |
| `/help` | 重贴群帮助 | 仅群主 |
| `/esc` / `/enter` | 发送 Esc / Enter | 仅群主 |
| `/keys <键…>` | 发送按键串，仅允许 `up down left right enter esc tab shift+tab space backspace y n 1-9`（含别名 `escape`、`return`、`spc`） | 仅群主 |
| `/type <内容>` | 菜单里选「N. Type something」项并输入自定义文本回车；不能以 `!` 开头，不能是斜杠命令，不能带换行、制表符或控制字符 | 仅群主 |
| `/compact`、`/clear` 及其他未知 `/xxx` | 原样打进会话（卡在菜单上时改为贴菜单） | 仅群主 |
| `//xxx` | 把 `/xxx` 原样发给会话本身（`//model`、`//effort` 直接拒绝） | 仅群主 |
| `/bots on`、`/bots off` | 开关其他机器人派活 | 仅群主 |
| `/model [名字]`、`/effort [级别]` | 查看或以同一会话号安全重开切换模型/强度（见 2.5） | 仅群主 |
| `/uncertain`、`/uncertain ack <ID>`、`/uncertain clear` | 查看送达不确定的输出；核对聊天记录后归档单条或全部（见 2.4） | 仅群主 |
| `/input on`、`/input off` | 仅远端群：开关群主向远端终端输入 | 仅群主 |
| `/discard` | 仅远端群：清空远端输入框残留草稿 | 仅群主 |
| `/move-herdr` | 仅远端裸 ssh 会话：搬进该服务器 herdr | 仅群主 |
| `/exit` | 优雅退出会话（最多等 20 秒）并解散群 | 仅群主 |

### 2.4 三级消息卡片、菜单与送达确认

| 级别 | 样式 | @ 规则 | 场景 |
|---|---|---|---|
| 🔴 要你处理（action） | 红色卡片「🔴 要你处理 · `<会话>`」 | @ 群主（及非群主派活人） | 等选菜单、会话消失、报错、回复以「需要你：」开头 |
| 🟢 结果（result） | 绿色卡片「🟢 结果 · `<会话>`」 | 不 @ 群主，只 @ 派活同事 | 一轮最终回复 |
| ⚪ 记录（record） | 无标题灰色小字卡（5 分钟内连续记录最多合并 8 行） | 不 @ | 派活转贴、系统提示、进度 |
| 直接回答（reply） | 普通 markdown 文本 | 可 @ | 对 `/status` 等即时命令的回复 |

- 单卡正文上限 8000 字，超出部分以纯文本续发。
- 卡片采用飞书卡片 JSON 2.0：Markdown 的标题、表格、代码块、列表和引用都能正常显示。一张卡片最多支持 5 张表格，多出的表格会显示为代码块。通过接口读取群里卡片的原文时，要带上 `card_msg_content_type=user_card_content`，否则只会读回一张占位图。
- 每个菜单只发一次：倒计时、秒数、token 数这类跳动的内容不算变化。如果会话一直停留在菜单上，但菜单内容发生了变化，重发间隔会从 15 秒起逐次翻倍，最长 5 分钟；到点照常发送，不会丢失。在群里回复菜单后，下一个菜单会立即发出。
- 若本轮 `notify.py` 已发过同内容，桥先按相似度（≥ 0.85）去重，拿不准时调用无状态 `claude-haiku-5-5` 判定，避免重复刷屏。
- **送达确认**：文字任务打进终端后 8 秒内在会话记录中看到才给原消息加 OK 表情，未看到会发警告提示你先发 `/screen` 确认。按键类立刻加 OK。
- **送达不确定的输出**：往群里发结果时，若遇到超时、响应前后矛盾这类无法确认是否发出的情况，桥（桥接程序）不会换方式重发（以免同一条发两遍），而是先把这条输出隔离起来，并在 `/status` 中提示条数。群主发 `/uncertain` 查看，核对聊天记录后用 `/uncertain ack <ID>` 归档单条，或用 `/uncertain clear` 全部归档。
- **自动信任文件夹**：仅对 `spawn_session.py` 30 分钟内新开的会话自动选择「Yes, I trust this folder」，且屏幕内容必须是官方信任对话框的完整原文（拼接、伪造换行或多出未知内容都不算），`spawned.json` 记录的来源和目录也要一致；其他菜单一律发送红色卡片等你选择。

### 2.5 `/model` 与 `/effort` 取值及重开机制

禁止转发 Claude Code 自己的 `/model` 和 `/effort`（因为 Claude Code 2.1.330 会写入 `~/.claude/settings.json` 污染全局默认值）。桥的 `/model`、`/effort` 会等会话空闲后用原会话号安全退出并重开，下一轮跑完自动核实实际使用的模型。

| 种类 | 别名 → 模型 ID | 允许完整 ID 正则 | effort 取值 |
|---|---|---|---|
| `claude` | `opus→claude-opus-5-5`、`fable→claude-fable-5-2`、`sonnet→claude-sonnet-5-5`、`haiku→claude-haiku-5-5` | `^claude-[a-z]+(?:-\d+){1,3}(?:\[1m\])?$` | `low medium high xhigh max` |
| `codex` | `astra→gpt-6.2-astra`、`sol→gpt-6.2-sol`、`terra→gpt-6.1-terra`、`luna→gpt-6-luna` | `^gpt-[a-z0-9][a-z0-9.\-]{0,40}$` | `low medium high xhigh max ultra` |
| `agy` | `neon→gemini-4-neon`、`carbon→gemini-4-carbon`、`argon→gemini-4-argon`、`hydrogen→gemini-4-hydrogen`、`flash→gemini-3.8-flash` | `^gemini-[a-z0-9][a-z0-9.\-]{0,40}$`（尾部 `-low/-medium/-high/-xhigh` 拆为 effort） | neon、hydrogen：`low medium high xhigh`；carbon、argon、flash：`low medium high` |

重开拒绝条件：输入框有草稿（`draft_in_input_box`）、Claude 有后台任务（排队 30 秒重试）、窗格里不是从 shell 启动（`no_shell_in_pane`）、命令行不可读或含未知参数。

### 2.6 会话消失、Mac 重启接回与消息补收补发

- **消失与解散**：会话丢失超过 90 秒贴红卡，30 分钟未恢复则解散群，并私信最后结论、工作文档链接和 `cd <cwd> && claude --resume <sid>` 恢复命令。重开中（120 秒）、退出中（60 秒）和远端主机离线不计为消失。
- **Mac 重启自动接回**：每次开机执行一次（首次运行只记录开机时间，从下次重启起生效；开机超过 12 小时后才启动桥不接回）。满足条件的本机 active 会话自动在 herdr 新标签页以原会话号接回，并群内通知加私信汇总。
- **补收**：启动时、每 5 分钟、或睡眠唤醒（墙钟与单调时钟差 > 120 秒）时，会补收漏掉的消息。每页拉取 50 条，每轮最多翻 20 页，未收完的在下一轮从断点接着收（私信补收需先收到过至少一条实时私信以记录 `p2p_chat_id`）。实时收到的消息和补收的消息共用一份处理记录，同一条不会执行两次。
- **补收时不补执行的内容**：本机群只补执行普通任务和只读查询（`/status`、`/screen`、`/help`，以及不带参数的 `/model`、`/effort`、`/uncertain`）；断线期间发的按键、菜单选择、`/type` 和其他控制命令不补执行，桥会提示你先查看 `/status` 再重发。远端群只补执行只读查询，任务也不补。私信里的 `/new`、`/cancel`、`/stop`、`/group`、`/ungroup`、`/approved`、`/frontdesk <引擎>`、续期命令和批准确认不补执行。
- **补发**：发送失败的消息会进入 `router/outbox.json`（最多 500 条；队列满时也不会悄悄丢弃已排队的消息）。系统每 15 秒按 brand（平台品牌）探测对应开放平台（飞书 `open.feishu.cn`，Lark `open.larksuite.com`），确认可达后按顺序补发。同一条消息被飞书明确拒收满 3 次后，会移至 `router/outbox-rejected.json`，方便排查。

---

## 3. 图片、文件与语音限制

| 限制项 | 规则 |
|---|---|
| 单个文件 | ≤ 100 MB（飞书机器人上限） |
| 单张图片 | 远端主机自下载强制 ≤ 10 MB；本机下载不查大小 |
| Mac 前台转交服务器的副本 | 图片和文件均 ≤ 10 MB |
| 每条附件数量 | 最多 9 个 |
| 本地保留期 | 7 天（每次下载自动清理 7 天前目录） |
| 拒收扩展名 | `exe msi msp dll scr com cpl sys drv bat cmd ps1 psm1 vbs vbe jse wsf wsh hta lnk app dmg pkg mpkg deb rpm apk aab ipa appimage snap so dylib jar` |
| 拒收视频 | 飞书视频消息，以及 `mp4 mov mkv webm avi wmv flv m4v mpg mpeg 3gp rmvb rm f4v` |
| 二进制魔数拦截 | 文件头为 `MZ`、ELF、Mach-O 的文件一律拒收，不看扩展名 |

---

## 4. 会话工具命令参考

所有 `router/*.py` 脚本一律通过 `.venv/bin/python router/xxx.py` 或 `python3 router/xxx.py` 运行，不依赖文件执行位。

### 4.1 `ask.py`（跨会话派活与退出）

```
python3 router/ask.py [-h] [--from SENDER] --to TO [--info] [--frontdesk]
                      [--quote QUOTE] [--file IMAGE] [--exit] [--wait WAIT]
                      [text]
  python3 router/ask.py --from A --to B "任务"          post 【来自 A】… in B's group and type it into B's terminal
  python3 router/ask.py --from A --to B --info "通知"   only post it in B's group
  python3 router/ask.py --frontdesk --to B --quote "用户原话" "派活说明"
  python3 router/ask.py --frontdesk --exit --to B --quote "用户原话"
  --frontdesk           前台派活：群里先贴用户原话
  --quote QUOTE         用户原话（原文，不要改写）；配合 --frontdesk
  --file, --image IMAGE 附件（可多次，最多 9 个）：桥下载到 router/inbox 里的图片或文件，或前台私信里收到的 lark-file:<消息 id>
  --exit                前台专用：照群里 /exit 的流程退出并解散群，不往会话里打任何任务
  --wait WAIT
```

按进程树核验调用者身份：`--from` 只能写自己；`--frontdesk` 在进程树里找得到调用它的 Claude/agent 会话时，要求其工作目录必须是 `config.WORKDIR`（因此在 Claude Code 等 agent 里直接跑会被拒「--frontdesk 只能由 Lark 前台调用」，人在普通终端里跑不会被拒）。输出单行 JSON `{"ok", "request", "outcome"}`。

### 4.2 `spawn_session.py`（新开会话、接回已关闭的旧会话）

```
python3 router/spawn_session.py [-h] [--title TITLE] [--task TASK] [--name NAME]
                                [--cwd CWD] [--quote QUOTE]
                                [--kind {claude,codex,agy}] [--host HOST]
                                [--model MODEL] [--effort EFFORT]
                                [--resume 会话号或旧会话名] [--history]
                                [--query QUERY] [--limit LIMIT]
  --quote QUOTE         用户原话（原文），群里会先贴这一段
  --kind {claude,codex,agy}  会话种类，默认 claude（--resume 时按原会话）
  --host HOST           开在指定主机的 herdr 里（默认本机）
  --model MODEL         模型；默认 claude-opus-5-5 / gpt-6.2-astra / gemini-4-neon（见 config.py）
  --effort EFFORT       推理强度；默认 xhigh（codex 可选 low..ultra，agy 的 Neon 可选 low..xhigh）
  --resume 会话号或旧会话名  按原会话号恢复一个已关闭的会话（新群）
  --history             列出可恢复的已关闭会话（只读）
  --query QUERY         --history 的关键词（空格隔开，都要出现）
  --limit LIMIT         --history 最多列几条
```

`--name` 匹配 `[a-z][a-z0-9_-]{0,31}`（默认 `s<月日>-<时分秒>`）。在服务器上运行必须加 `--host`。herdr 未就绪或失败时退出码 3 并提示 `fallback: "<CODE_DIR>/router/spawn_worker.py"`。新开会话必须给 `--title` 和 `--task`。

**接回已关闭的旧会话**（会话 `/exit` 或消失后群已解散）：

- 平时不用自己敲命令：私信前台「把上次关掉的那个……接着做」就行。前台会先查历史，再按原会话号恢复；同一个目录或同一类任务有几个候选、拿不准时，会先把候选列给你确认。
- `--history [--query '<关键词>'] [--host <机器名>]`（只读）：列出可恢复的已关闭会话，新的在前。每条有会话名、标题、群名、目录、种类、会话号、关闭时间和打码后的摘要，默认 20 条。测试会话不列，会话号还开着群的也不列。
- `--resume <会话号或旧会话名> --quote '<原话>' --task "<任务>" [--host <机器名>]`：在 herdr 新标签页里用原目录、原会话号、原名字和原启动参数接回，会话自己的上下文都在；桥给它建一个新群，任务随后打进去。`--title` 不给就沿用原来的任务名；`--model` / `--effort` 只改这一次启动；不能再给 `--name`、`--cwd`、`--kind`。服务器上的会话，新群照样只出不进，你发 `/input on` 后任务才打进去。
- 恢复不了时退出码 4，`error` 里写原因：会话号还有群开着、有进程在用这个会话号（不能两处同时写）、原目录或会话记录文件不在了、测试会话、没有关闭记录等。不会改开一个新会话来代替。
- 会话退出后，登记表那一行保留原来的任务名，后面标「（已退出，群已解散）」。

### 4.3 `spawn_worker.py`（无 herdr 时的后台 worker）

```
python3 router/spawn_worker.py [-h] [--name NAME] [--task TASK] [--model MODEL]
                               [--effort EFFORT] [--list]
  --model MODEL    模型，默认 config.NEW_SESSION_MODEL
  --effort EFFORT  推理强度 low/medium/high/xhigh/max，默认 config.NEW_SESSION_EFFORT
```

后台在 `WORKDIR` 运行无头 Claude，完成后通过 `python3 router/notify.py --from <name> --dm` 私信回传结果。同名再次调用会续接同一个 worker。

### 4.4 `notify.py`（会话主动发消息）

```
python3 router/notify.py [-h] --from SENDER [--file FILE] [--dm] [--progress] [text]
  --from SENDER  your session name, e.g. proj-a
  --dm           always send as a private message
  --progress     中途进度：群里显示成灰色「记录」小字，连着的几条合成一条
```

有群发群，无群或加 `--dm` 发私信；正文以「需要你：」开头发红卡并 @ 你，`--progress` 发灰卡，其余发绿卡。

### 4.5 `workdoc.py`（工作文档与置顶卡片）

```
  python3 router/workdoc.py init  --session S --spec spec.json        create doc, send + pin card, rename group
  python3 router/workdoc.py card  --session S [--goal ..] [--summary ..] [--status 进行中|等你拍板|暂停|完成] [--title ..] [--origin ..]
  python3 router/workdoc.py task add --session S "子任务"            | task done|undo|rm --session S N
  python3 router/workdoc.py quote --session S "原话" --source "谁，日期"
  python3 router/workdoc.py link  --session S "标题" URL | ref --session S "说明或路径" | attach --session S FILE
  python3 router/workdoc.py table --session S --name N --file F (csv/tsv/json/md) | chart --session S --name N --mermaid F
  python3 router/workdoc.py image --session S --name N --file F | drop --session S --name N
  python3 router/workdoc.py show  --session S
```

`--session` 必须为调用者自身会话名。建文档失败时自动降级为只维护群置顶卡片（颜色：进行中 blue、等你拍板 orange、暂停 grey、完成 green）。

### 4.6 `fetch_file.py`（下载私信文件引用）

```
python3 router/fetch_file.py [-h] ref [ref ...]
    python3 router/fetch_file.py lark-file:om_xxx [lark-file:om_yyy ...]
```

仅在需要于 Mac 本机阅读内容时调用；派给远端会话直接把 `lark-file:` 引用传给 `ask.py --file`。post 中的第 n 个文件记作 `lark-file:<消息 id>:<n>`。

### 4.7 `testdirs.py`（测试会话临时目录）

```
python3 router/testdirs.py [-h] {make,cleanup,forget} ...
    python3 router/testdirs.py make lark-file-test               -> {"ok": true, "path": "/private/tmp/lark-bridge-tests-<uid>/..."}
    python3 router/testdirs.py make lark-test --host host-b
    python3 router/testdirs.py cleanup <path> [--host host-b]   (normally automatic: groups.GroupManager.finalize)
    python3 router/testdirs.py forget <path>... [--host host-b] drop ~/.claude.json entries of folders that are gone
```

测试目录位于 `/tmp/lark-bridge-tests-<uid>/`，该目录会话的红卡自动降级为灰色记录且不 @，群结束时自动清理目录、会话记录、`~/.claude.json` 条目及 herdr 标签页。

### 4.8 其他辅助工具

- `python3 router/quota.py`：查看本机 Claude、Codex、Gemini（agy）每周剩余额度，输出与手机 `/quota` 一致。
- `python3 router/group_style.py {backfill [--dry-run], tags}`：批量补设群头像和标签，查看标签名。
- `python3 router/service.py {start, stop, status, restart-when-idle, run}`：管理 Mac 桥进程；`restart-when-idle` 等待连续 30 秒无工作子进程（最多 4 小时）后重启。
- `python3 router/inject.py {enable --hours N, disable, send ...}`：默认关闭的测试注入口（最多开启 4 小时），注入事件走真实群路由规则，不进前台私信。
- `python3 router/remote.py probe [host …]` / `python3 router/remote.py trial --hours 26 [host …]`：只读探查远端可发现的会话。
