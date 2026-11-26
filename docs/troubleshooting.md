# 常见坑与排查手册

以下问题均来自实际运行经验与代码约束，按主题归类并注明源码模块。

---

## 1. 飞书应用与长连接

1. **同一应用开两条长连接会两边丢消息**
   - 原因：飞书长连接是集群模式，不广播，事件随机分给其中一条连接。
   - 处理：Mac 和服务器必须用两个独立应用；服务器多节点也只让主节点连飞书（`router/server_bot_setup.py`、`router/server_bridge.py`）。
2. **`lark-cli` 连续调用撞 HTTP 429**
   - 原因：`lark-cli` 每次调用都会换 tenant token，容易触发 `failed to parse TAT response (HTTP 429)`。
   - 处理：桥内部自动退避，最多试 4 次（间隔 5/10/15 秒，幂等键不变）；不要在短时间内密集手动调用 `lark-cli`（`router/common.py`）。
3. **`lark-cli event consume` 后台立即退出**
   - 原因：不设 `--timeout` 时 `lark-cli` 把 stdin EOF 当退出信号。
   - 处理：桥已使用 `--timeout 6h` 循环拉起，手动测试请务必带 `--timeout`（`router/bridge.py`）。
4. **`lark-cli` 子进程残留占管道**
   - 原因：`lark-cli` 是 npm 包装脚本（node → 二进制），只杀外层进程会留下真进程。
   - 处理：桥把接收进程放在独立进程组整组发信号；手动杀进程时也要按进程组清理（`router/bridge.py`）。
5. **`lark-cli` 的 `bus.pid` 是两行，且可能留下孤儿总线**
   - 原因：`lark-cli 1.0.69` 的 `bus.pid` 格式为 `<pid>\n<启动时间>`，消费者退掉后总线可能仍驻留。
   - 处理：服务器桥只读第一词，并用 `event stop --force` 清理孤儿总线（`router/server_bridge.py`）。
6. **私信补收失效或漏单**
   - 原因：私信补收依赖 `p2p_chat_id`，它只在收到第一条实时私信后记录；且补收每次只拉第一页 50 条（`router/bridge.py`）。
7. **outbox 补发与连通性探测地址不匹配，或 `clusters.py check` 误报飞书不通**
   - 原因：连通性探测按 brand 选择（飞书 `open.feishu.cn`，Lark `open.larksuite.com`）；如果 `LARK_BRAND`（或初始化时的 `--brand`）与实际租户不符，探测会失败。此外 `clusters.py check` 的飞书连通性只认 HTTP 200 或 404（`router/netcheck.py`、`router/clusters.py`）。
   - 处理：先确认 `LARK_BRAND` 和 `--brand` 一致；若显示「还缺」而你确定网络是通的，在那台主机上手动运行 `curl -sI https://open.larksuite.com/`（飞书用 `https://open.feishu.cn/`）查看返回码，再把结果报告给用户。
8. **多人群里群主不 `@` 的语音也可能被处理**
   - 原因：群内真人数有 5 分钟缓存，且查询失败按 1 人处理（`router/groups.py`）。

---

## 2. 配置、环境与进程管理

9. **`config.py` 自检报未填**
   - 原因：`tools/preflight.py` 和 `tools/check_bot.py` 不执行 `config.py`，按字面量读配置（另认 `str(Path.home() / "a" / "b")` 这一种写法，所以模板里的 `LARK_CONFIG_DIR` 写法会被当成已填）；值里含 `example`、`xxxx`、`<`、`your_` 的一律算没填，包括模板里的 `APP_ID = "cli_example0000"` 和 `USER_OPEN_ID` 示例值。
   - 处理：把关键项全部换成真实字面量（`LARK_CONFIG_DIR` 也可用上述 `Path.home()` 写法）。
10. **后台进程找不到 `lark-cli`、`claude`、`herdr` 或 `ffmpeg`**
    - 原因：LaunchAgent 不走你的交互式 shell PATH。
    - 处理：`LARK_CLI`、`CLAUDE`、`herdr.local.json` 的 `executable` 均填绝对路径；额外目录加到 `config.EXTRA_PATH` 并重新执行 `autostart.py install`（`router/autostart.py`）。
11. **语音 key 放环境变量读不到**
    - 原因：桥启动时会把进程环境替换为白名单（`router/envpolicy.py`、`router/service.py`）。
    - 处理：把 key 写入 `chmod 600` 文件并配置 `ASR_KEY_FILE`。
12. **会话群整体不工作，日志报 `groups disabled: …`**
    - 原因：`herdr.local.json` 缺失、JSON 损坏、字段不全或 `spawn_workspace_id` 不在白名单。
    - 处理：补全 `herdr.local.json` 再重启；安装 LaunchAgent 前也必须先建好该文件（`router/bridge.py`、`router/autostart.py`）。
13. **Claude 会话建不出群**
    - 原因：Claude 会话必须**同时**在白名单工作区且登记在 `router/sessions_registry.txt`（Codex/agy 自动登记）；同名会话出现在多个工作区且未写 `工作区/名字` 也不建群；名字不要含 `|`（`router/groups.py`）。
14. **在前台一轮里直接运行 `stop.sh` / `start.sh` 失败或自杀**
    - 原因：`stop.sh` 检测到有工作子进程时会拒绝停止（`work_child_running_refusing_stop`），强杀则会把当前前台轮次一并终止。
    - 处理：使用 `nohup <CODE_DIR>/router/restart_when_idle.sh >/dev/null 2>&1 &`（`router/bridge.py`、`router/service.py`）。
15. **脚本直接执行报 `Permission denied`**
    - 原因：`router/` 和 `tools/` 下能直接运行的脚本都有执行位，`ROUTER.md` 里统一写 `python3 BRIDGE/xxx.py`；文档统一写 `python3 router/xxx.py`，两种写法都能用。
    - 处理：统一用 `.venv/bin/python router/xxx.py` 或 `python3 router/xxx.py` 运行。
16. **新 clone 运行 `./check.sh` 或 `./check-bot.sh` 的行为**
    - 说明：没有 `router/config.py` 时，`./check.sh` 提示 `router/config.py (copy router/config.example.py and fill it in)`，不报错退出；没有 `vendor/` 或 `upstream/` 时，`upstream_files_unchanged` 标为 skipped 并算通过（`tools/preflight.py`）。`./check-bot.sh` 读取仓库里的 `docs/lark-permissions-full.json` 与 `docs/lark-permissions-dm.json`；读应用信息观察到不需要额外权限；失败时只打印 `application_info_request_failed_exit_<N>`，不带 lark-cli 的原始报错，要看开通链接得手动跑一次同样的 `lark-cli api GET /open-apis/application/v6/applications/<APP_ID> --as bot` 请求（`tools/check_bot.py`）。
17. **Mac 睡眠、合盖或断网后 Mac 桥停摆**
    - 原因：LaunchAgent 登录后才跑，`caffeinate -is` 只防空闲睡眠不防合盖。期间私信、本机群、Mac 直连远端群和 Mac 跨桥派活均停止，服务器桥管的群不受影响（`router/autostart.py`、`router/service.py`）。
18. **TUN + fake-ip 代理下误判网络连通**
    - 原因：fake-ip 代理下 DNS 和 TCP 连接永远显示「通」。
    - 处理：桥只认真实 HTTPS 往返，Mac 需能直通或代理访问飞书开放平台与 `api.anthropic.com`（`router/netcheck.py`、`router/bridge.py`、`router/groups.py`）。

---

## 3. Claude Code、模型切换与会话接回

19. **两处同时 `--resume` 同一会话号导致记录写花**
    - 原因：共用 `/home` 时不同节点都能 resume 同一会话，桥拦不住人工双开。
    - 处理：绝不手动在另一处 `--resume` 正在运行的会话（`router/groups.py`、`router/remote_agent.py`）。
20. **`--resume` 找不到原会话**
    - 原因：`--resume` 按当前目录对应的项目路径定位会话。
    - 处理：不要改动 `WORKDIR` 和会话目录（`router/bridge.py`、`router/spawn_worker.py`）。
21. **新会话首次启动卡在提示或选项菜单上**
    - 原因：桥只会自动回答新会话的「信任此文件夹」提示，且只对 `spawn_session.py` 开的会话（`router/groups.py` `trust_dialog_folder`、`router/spawned.json`）；登录、确认 bypass 模式等其他首次提示桥不处理；手动开的会话确认信任前不会生成会话文件，且 Claude Code 2.x 光标默认停在「No, exit」。
    - 处理：在 Mac 和每台要开会话的服务器上，先（**需要人操作**）在终端里用桥会用的参数各手动运行一次、把出现的提示都确认掉再退出：`claude --dangerously-skip-permissions`（来自 `config.py` 的 `CLAUDE_PERMISSION_ARGS`），要开 Codex 会话时 `codex --dangerously-bypass-approvals-and-sandbox`，要开 agy 会话时 `agy --dangerously-skip-permissions`。手动开的会话遇信任提示需在终端自行确认。万一群里的会话卡在选项菜单上，群里发 `@机器人 <序号>` 选（数字菜单直接选；带 `❯` 光标、没有序号的菜单按显示顺序数）。
22. **输入以 `!` 开头触发 shell 模式**
    - 原因：Claude Code 输入框把行首 `!` 当 shell 模式前缀。
    - 处理：桥已自动把行首 `!` 替换为全角「！」，并移除 post 中的图片占位符（`router/rules.py`）。
23. **跨会话 `SendMessage` 被卡住等批准**
    - 原因：不同会话权限模式不一致时会弹出交互审批，手机无法确认。
    - 处理：桥启动的会话统一使用 bypass 参数（`router/config.example.py`）。
24. **误用 Claude Code 原生 `/model`、`/effort` 污染全局默认值**
    - 原因：Claude Code 2.1.330 的 `/model`、`/effort` 会写入 `~/.claude/settings.json`。
    - 处理：始终用桥的 `/model`、`/effort` 命令；重开要求会话是从窗格里的 shell 启动（否则报 `no_shell_in_pane`）（`router/remote_agent.py`、`router/herdr_adapter.py`）。
25. **Mac 重启接回把已手动 `/exit` 的会话重新拉起**
    - 原因：Claude Code 2.1.330 的 `/exit` 不一定写入会话记录，已退出判断可能漏判。

---

## 4. 远端服务器与服务器桥

26. **共用 `/home` 多节点 herdr 互相争抢**
    - 原因：默认会话的 socket 和布局都在 `/home` 下。
    - 处理：每台主机按主机名设置独立的 `HERDR_SESSION=<标签>`。
27. **共用 `/home` 上 `~/.claude/sessions/<pid>.json` 跨节点撞 pid**
    - 处理：桥已按 `pidDomain`（`linux:<machine-id>:<pidns>`）过滤别台节点的文件，并记录 pid + 内核启动时间防文件丢失（`router/remote_agent.py`）。
28. **`clusters.json` 缺失、损坏或修改后未生效**
    - 现象：没有 `router/clusters.json` 时，Mac 桥安全退化（不管任何远端，本机群照常）；服务器侧导入这些脚本本身不会报错，但 `server_bridge.py run` 打印提示后以退出码 2 结束，`server_deploy.py push` 渲染配置（`render_config`）时报错。服务器各节点哈希不一致时，主节点放弃接管集群外主机。
    - 处理：改完 `clusters.json` 后，Mac 桥在启动时读一次 `groups_by: mac` 的名单，需要重启 Mac 桥（有任务在跑时用 `router/restart_when_idle.sh`）；服务器侧必须重新 `server_deploy.py push` 并重启节点（`router/clusters.py`、`router/server_bridge.py`、`router/server_deploy.py`）。
29. **服务器节点 `whoami` 为空，`run-node.sh` 退出 2**
    - 原因：`clusters.json` 里的 `hostname` 与本机主机名不一致。
    - 处理：`hostname` 填服务器上 `python3 -c 'import socket; print(socket.gethostname())'` 的输出（服务器桥和 `clusters.py check` 统一按此比对，`router/server_bridge.py`、`router/clusters.py`）。
30. **网关节点连不上集群外主机**
    - 原因：`hosts.<标签>.ssh` 两边共用。
    - 处理：确保 Mac 和网关节点的 `~/.ssh/config` 都能解析同一个 `ssh` 名（`router/clusters.py`）。
31. **`server_deploy.py push` 后旧代码仍在运行**
    - 原因：`push` 只原子替换磁盘文件，不重启正在运行的节点进程（旧主节点向新从节点发旧载荷时中转会自动剥离并按本地部署副本执行）。
    - 处理：在节点上运行 `pkill -TERM -u "$(id -u)" -f '^python3 server_bridge.py run --node <节点>$'`（或 `kill -TERM <pid>`），`run-node.sh` 会在 10 秒后重新拉起（退出码 2 或 3 时不重启）。不要在 herdr 标签页里按 Ctrl-C，否则连外层 bash 循环一起退出，需要重跑 `server_deploy.py keepalive` 或手动重跑 `run-node.sh`（`router/server_keepalive.py`）。
32. **远端群连 `/exit` 也被拦**
    - 原因：`_remote_gate` 把 `/exit` 归为写操作，未开 `/input on` 一律拒绝（`router/groups.py`）。
33. **远端群提示 `draft_in_input_box` 拒绝打字**
    - 原因：一轮刚开始就 `/esc` 会把 prompt 退回输入框成为草稿。
    - 处理：群主发 `/discard` 清空草稿后重发（`router/remote_agent.py`、`router/groups.py`）。
34. **断线或重启期间发到远端群的消息没有执行**
    - 原因：为防止过时写操作误触发，远端群补收到的写操作一律不执行（`router/groups.py`）。
35. **tmux 窗格丢按键或拒写**
    - 原因：tmux 复制模式会拒绝写入；tmux `escape-time` 500 ms 会把紧跟 Esc 的按键吞成 Alt+键（桥已在 Esc 后固定停 0.6 秒，`router/remote_agent.py`）。
36. **Mac 上运行 `remote_lark_setup.py` 未传 `--host` 报错**
    - 原因：默认取 `REMOTE_HOSTS` 第一项，Mac 上该值通常为空，必须显式传 `--host <标签>`（`router/remote_lark_setup.py`）。
37. **终端里能 ssh，但桥连不上服务器（报 `Permission denied (publickey)`）**
    - 原因：Mac 桥启动时把环境换成白名单（`router/envpolicy.py`），白名单里没有 `SSH_AUTH_SOCK`；前台、`ask.py`、`spawn_session.py --host` 和远端连接都继承这个环境，且固定使用 `ssh -o BatchMode=yes <ssh名> -- …`（`router/remote.py`），既不能问口令也用不了 ssh-agent。网关节点经 `@reboot` cron 启动时同样没有 ssh-agent。macOS 的 `UseKeychain yes` 在 `BatchMode=yes` 下是否生效未确认。
    - 处理：给这些服务器单独生成一把无口令私钥，在 `~/.ssh/config` 对应 Host 块写 `IdentityFile <这把私钥>` 和 `IdentitiesOnly yes`（有 SSH 访问控制助手或证书时按环境说明做，**需要人操作**）；用模拟桥环境的命令验证（`env -i` 设与 LaunchAgent 相同的 `PATH` 及 `EXTRA_PATH`，加 `-o BatchMode=yes -o ControlMaster=no -o ControlPath=none`，见 [docs/setup-server.md](setup-server.md#14-桥连服务器用的-ssh-密钥与验证需要人操作)），打印出对方主机名才算可用。
