# 安全修复交接与实机上线清单（Handoff）

本文档面向下游公开仓库维护者与实机部署操作者，汇总四批安全与可靠性修复（Batch 1 / 2A / 2B / 2C）的最终边界变化、公开仓同步项、真实 Mac 与 Linux 多节点实机冒烟与升级/回滚步骤、人工核查事项，以及全量测试期望变更与离线验收矩阵。

> 本文档严格脱敏，不包含真实凭据、本机私有路径或内部主机名；示例一律使用占位符（如 `<APP_ID>`、`<USER_OPEN_ID>`、`<NODE>`、`<HOST>`）。

---

## 1. 下游公开仓（`larkherd`）同步清单（衔接 `FUT-1`）

本仓已完成代码与离线回归验收，未直接修改独立的公开导出仓库 `larkherd`。执行下游同步时请按以下两项核对并更新：

### 1.1 更新下游 `docs/security.md` 以严格对齐当前实现

对照本仓 [docs/security.md](security.md) 与最终代码，下游 `docs/security.md` 需补齐以下已落地边界说明：

1. **群权限、终端输入与历史补收重放边界**（对应 `router/rules.py`、`router/groups.py`、`router/herdr_adapter.py`、`router/remote_backend.py`、`router/remote_agent.py`、`router/bridge.py`、`router/server_bridge.py`）：
   - 本机群非群主同事仅可发送纯文本任务，不可读取 `/status`、`/screen`、`/help`，不可发图片/文件/语音，不可执行按键、菜单确认或 `/type`。
   - `/type` 严禁以 `!` 开头（防进入 shell 模式）、严禁 `/model`、`/effort`、任意斜杠命令以及换行/制表符/控制字符；菜单选择（`_choose`）、`/type`（含延时后步骤）、`_auto_trust`、普通/退出提示（`_deliver` / `exit`）以及排队控制（`/discard`、`/move-herdr`、`/model`、`/effort`）均在 `GroupManager.lock` 外完成全部适配器状态检查、抓屏、载荷组装、附件准备及服务器中转预检（`server_relay.Transport.run()` 的门禁检查、输入分帧/落盘、授权与载荷准备），并将 `write_guard` 透传至 `HerdrAdapter`、`RemoteAdapter`、`CompositeAdapter`、`RemoteBackend.write()` 以及 `server_relay.Transport.run()` 的实际本机子进程拉起（`local_popen`）或远端中转目录原子发布（`FsProcess` `os.rename`）边界持锁重验群活跃状态、当前群主、规范绑定代际（`_binding_gen`）、输入策略与主节点领导权；`_deliver()`、`_do_switch()` 与 `_do_move()` 的结果提交阶段均携带完整生命周期代际（`_group_incarnation`、`_group_rev`、`_binding_gen`、`session_id`、群主与领导权）校验，确保重绑/切换/失主后旧完成绝不污染新会话状态；对单 `Enter` 确认与多步导航均强制核验目标光标位置（光标缺失或漂移一律 fail-closed 拒发）；`/type` 按阶段校验菜单契约：在按数字选中自定义选项前强制核验原始编号选项列表与唯一 `Type something` 行（绝不对被替换/移动/重复的编号选项做归一化），仅在进入合法内联输入或保留同一问题指纹（`question_sha`）的自由输入过渡后，对结构化识别的自定义输入行及其续行做值归一化（绝不剥离含用户输入或粘贴占位词的提问/上下文行）。
   - 自动信任目录（`_auto_trust`）要求逐字完整语法匹配官方信任对话框（拒绝拼装/换行伪造/未知尾部）、核验 `spawned.json` 来源与工作目录一致，并将 `trust` 模式 `expected_menu` 透传至适配器逐按键校验直至确认前。
   - 历史补收（`catch_up` / `catch_up_dm`）在远端群拒绝全部写操作与权限变更（如 `/input on`、`/bots off`、任务），在本机群拒绝 `/exit`、`/keys`、`/type`、菜单确认与控制命令，在双桥私信（DM）拒绝 `/new`、`/cancel`、`/stop`、`/group`、`/ungroup`、`/frontdesk <engine>`、菜单切引擎、`/approved`、`APPROVED_WORDS` 与 `renew_words`（仅放行普通任务与只读查询命令）；双桥实时收件（DM 与群消息）与历史补收共用同一持久化消息处置台账（`state.json` / 围栏保护的 `server_state.json` 中的 `catchup[chat_id].dispositions`），在副作用前落盘 `"uncertain"` 并在完成后更新为 `"done"`，且仅在全量聚合补收水位（`catchup_floor`）推进后才按时间边界淘汰旧条目，确保超 2000 条实时消息、跨群长时失败重试、大重叠与进程/切主重启均不重复执行。
   - 测试注入默认关闭，需在 `router/config.py` 显式配置 `ENABLE_TEST_INJECTION = True` 才启用；`REMOTE_INPUT_DEFAULT` 缺省为 `False`（远端群默认只出不进）。
2. **凭据、清单文件与私有权限边界**（对应 `router/common.py`、`router/install_mac.py`、`router/server_install.py`、`router/server_frontdesk_exec.py`、`router/server_pairing.py`、`router/service.py`、`router/spawn_worker.py`、`router/notify.py`、`router/workdoc.py`）：
   - Mac 与服务器前台均通过同目录固定执行器 `router/server_frontdesk_exec.py` 搭配 `router/frontdesk-exec.json`（`0600`）运行，读取受 `router/frontdesk-exec.lock` 保护，执行边界不动态导入 `router/config.py`。
   - 进程身份记录 `router/frontdesk.process.json`（`0600`）写入四元组（`pid`、`starttime`、`nonce`、`role`）；`router/bridge.out`、`router/consumer_stderr.log`、`boot.sh` 与 LaunchAgent 日志均以 `O_NOFOLLOW` + `0600` 打开。
   - 临时任务目录 `router/.tmp-tasks/`、`router/notify-files/`（单文件 `<= 1 MiB`、禁符号链接）、`router/workdocs/`、`router/grouplog/`、`router/inbox/` 与中转目录均强制属主私有 `0700`/文件 `0600`。
   - 配对码（`server-pairing.json`）严格执行 1800 秒 TTL、单次消费与 fail-closed 属主校验；访问控制门禁 `server_relay.Gate.paused()` 遇 `OSError`、损坏 JSON 或不安全权限一律 fail-closed（返回真值阻止继续连接），按请求发起时间与 `Gate.clear()` 时间戳拦截过期拒绝，且 `remote.HostLink.run()` 在入场/拒绝前预先采集批准基线与清门时间戳并传入 `_await_person()`，避免通知或等待前完成批准导致唤醒丢失。
3. **进程树身份核验、围栏锁与非幂等写策略**（对应 `router/identity.py`、`router/envpolicy.py`、`router/server_relay.py`、`router/server_bridge.py`、`router/server_link.py`、`router/ask.py`、`router/spawn_session.py`）：
   - `router/identity.py` 拒绝可伪造环境变量与裸 TTY 回退，macOS 使用 locale 无关的 UTC `ctime` 核对 `procStart`，Linux 使用 `/proc/<pid>/stat`；`router/service.py` 的 `process_signature()` 固定 `LC_ALL=C` / `LANG=C` 防止区域切换误判进程身份。
   - `router/spawn_worker.py`（`--task -`）、`router/spawn_session.py`（`--stdin-json`）与 `router/notify.py`（`--file` 或标准输入）均支持经标准输入或私有文件传参，降低敏感正文暴露到命令行 `argv` 的风险；`router/ask.py` 强制核验 `identity.calling_session()` 与 `--frontdesk` 四元组进程记录。
   - 服务器主节点围栏严格遵守锁顺序 `Leader.lock -> GroupManager.lock -> LEADERSHIP_FENCE_LOCK`，退位静默（`quiesce`）在确认所有子进程组（PGID）、消费进程、中转连接与本地事件总线退出后才退役 `leader.json`。
   - `router/server_link.py` 对非幂等写请求（`ask`、`spawn`、`resume` 及未知类型）在超时或缺失结果时直接返回显式「送达未知（`delivery_unknown: True`）」，绝不自动切到备用节点重发；仅只读 `sessions` / `history` 允许跨节点容灾重试。
4. **外发脱敏、并发锁与可靠性边界**（对应 `router/common.py`、`router/transcript.py`、`router/remote.py`、`router/levels.py`、`router/quota.py`、`router/registry.py`、`router/group_style.py`）：
   - 外发文本、卡片与流式 stderr 均经单源脱敏（精确值 `REDACT_FILES`/`ASR_KEY_FILE` + 正则 + 跨块/多行 PEM 块遮蔽）后落盘或外发；回合归属使用脱敏前双摘要（`prompt_full_sha256` + `probe_sha256`），其中含附件的远端提示在 `remote_agent.send()` 扩展远端路径并返回实际提交摘要前以在途占位符（`digest_pending`）标记，并发到达的完成回合先以脱敏 `deferred_turn` 持久落盘暂缓归属，待阶段 3 按完整生命周期令牌写入精确扩展摘要后按严格提交顺序（FIFO）完成归属与投递（对未送达、未知结果、生命周期重绑与进程重启显式清理未决占位并释放暂缓回合，且完整保留全摘要冲突拒绝语义）。
   - `common.flush_outbox()` 与 `common._outbox_add()` 分离排空锁与队列锁，网络发送全程无队列锁且按稳定条目 ID 合并期间新入队消息，采用原子容量准入（`OUTBOX_MAX_ITEMS`）且绝不静默淘汰任何已确认入队的未送达条目（满载或写盘失败时若发送结果含歧义如 `timeout`/网络错误/未分类 CLI 错误则返回 `status="uncertain"` 且 `ambiguous=True` 防止盲目重试，仅具正向零副作用溯源的错误如 `NoEffectError` 本地校验、`TAT response (HTTP 429/5xx)` 或经完整响应一致性校验的飞书业务错误码拒收返回 `status="rejected"` 由调用方保留恢复权），仅具正向零副作用溯源（`common.is_definite_no_effect_error()`；原始非 JSON CLI stderr、响应解码错误如 `unexpected end of JSON input`、任何含成功状态/返回投递证据与错误共存的矛盾响应如 `code: 0`/`data.message_id` 搭配嵌套错误或 stdout/stderr 冲突，以及未分类失败一律默认 `AmbiguousError` 歧义且不触发 `tat_transient` 重试）才允许回退纯文本发送，连续 3 次非可重试拒绝在移出主队列前先持久化至诊断台账 `outbox-rejected.json`；`workdoc.py` 全部写命令（含 `quote`、`link`、`ref`、`table`、`chart`、`attach`、`image`、`init`、`card`、`task`、`drop`）统一在单次 `state_lock` 事务内完成读取、文档变更与权威重载刷新，防止并发线程/进程丢更新。
   - `GroupManager.sync()` 采用单调发现代次（`_sync_gen`/`_committed_sync_gen`）与按群生命周期代数（`_group_incarnation`/`_group_rev`），将 `argv_of`、注册表、尾读器附着与重启恢复检查移出 `GroupManager.lock` 执行，提交时拒绝被更新发现超越的过期批次及并发关闭/重开/重绑冲突，且绝不在锁内回退阻塞 I/O；身份未变时保留规范 `Binding` 实例仅在真实身份/生命周期变更时递增 `_binding_gen`；`exit()` 与失联清理在触发点签发生命周期绑定解散令牌并在 `finalize()` 持锁核验（配合独立 `closing_attempt` 令牌支持失败重试），阻断旧退出误解散已重绑或重开的会话群。
   - `GroupManager.tail()` 引入持久化待投递批次（`pending_batch` 及多批排队 `pending_batches_extra`）、脱敏活跃追踪器检查点（`tracker_state`，覆盖 Claude `TurnTracker`、Codex `CodexTracker` 与 agy `AgyTracker`）、本地描述符一致的 `transcript.Tail` 文件代数（`fgen`，基于单次打开 FD 的 `fstat` + 前 256 字节 SHA-256，防离线/在线 inode 替换、头覆写或截断误恢复旧活跃回合）、带原子重置代次与不可变重置边界（`_reset_offset`/`_reset_id`/`_reset_seq`）溯源的 `read_envelope()`/`fence_state()`/`commit_advance_checkpoint()`（`RemoteTail.read()` 在 `tail.lock` 内原子更新临时游标但保持 `_reset_offset` 不变，确保读后未应用期间并发维护 `save()` 仅落盘安全重置边界而绝不越过未应用记录丢回合；`GroupManager.save()` 统一在保存前与保存后实施双重重置围栏并在写盘期间遇重置时立即执行纠偏重写；同时 `RemoteTail.on_event()` 与 `RemoteBackend.on_event()` 均在彻底释放 `RemoteTail.lock` 与 `RemoteBackend.lock` 之后才按单调序列（`reset_seq`）执行重置观测器将 `(reset_id, reset_offset, reset_fgen, reset_seq)` 持久写入受主节点围栏保护的 `groups.resets.json`，彻底消除与附着态 `Leader.claim()`/`reload_state()` 间的锁序反转；`groups.resets.json` 的读写与更新均采用显式受检 fail-closed 契约（区分真实缺失 `ENOENT` 与不可读/符号链接/损坏 JSON/非法结构）：任何更新期读错、写盘失败或失主拒绝均将最新观测重置及其首次捕获的因果前驱（`predecessor_known`/`predecessor_reset_id`）保留于叶锁待发布表（`_pending_reset_publishes`）并向上传播错误、阻塞依赖该重置的 `save()`/`tail()` 检查点与批次发布且绝不标记该重置代次已同步；轮询内发生重置台账发布失败时，`tail()` 先将已抽出的完成回合（含常规与被并发重置取代分支）保留至未发布 `pending_batch`（并将未完成回合进展保留至 `_unpersisted_tracker_progress`）再执行可能失败的台账/检查点写盘，确保在台账与批次双重落盘成功前绝不外发也绝不推进 EOF 游标，待存储恢复可读可写后先刷盘最新待发布重置再保留同重置批次/活跃追踪器状态完成投递与检查点推进；附着态 `load_snapshot()` 在主节点围栏内保持只读（不获取 `_reset_ledger_lock` / `file_lock`）同时为经核验的同一活跃流保留本机尚未落盘的完成输出批次，并在落盘/外发前及批次晋升时按逐条源字节位置溯源（`FileTail`/`RemoteTail`/`transcript.Tail` 透传的 `item_ends`/`entry_ends` 映射至输出项 `source_end`/`source_entry_count`/`source_flush` 与 `(transcript, session_id, fgen, reset_id)` 归属键，绝不按回复文本相等去重）与权威快照已提交游标和在先批次对账：已被同流同重置权威游标覆盖（含相等与超越边界）或与快照批次重叠的输出在任何外部发送前即退役/裁剪（完整保留权威快照的 `done`/`uncertain`/`attempting`/`pending` 处置态，并将同源附着尾读器对齐至权威游标），未覆盖输出及已被截断取代的重置前完成输出按序排入 `pending_batches_extra` 并在首次外部投递前将全部排队批次持久落盘（同 ID 去重且仅在真实会话/生命周期变更时清理旧流状态），同时保留 `_pending_reset_publishes` 与已确认权威前驱（`_authoritative_reset_id`）；跨写者刷新 `groups.resets.json` 与对账严格执行因果前驱条件比较并替换（CAS）：仅当磁盘权威记录仍停留在待发布重置的前驱（或同写者更早序列）时才允许覆盖发布；若另一权威主节点已推进至新重置，则丢弃过期的本机待发布重置并将群检查点与滞后附着尾读器（`tail_stale`）一致对账至权威重置，同时完整保留本机已完成的输出批次（标 `stream_reset=True` 不回退检查点），若前驱未知（启动台账读错期间产生本机重置）则对其他写者记录一律 fail-closed 拒绝覆盖；恢复阶段先采样各活跃尾读器的原子 `(reset_epoch, reset_id, reset_seq)` 再读台账，并在 `RemoteTail`/`transcript.Tail` 的 `reconcile_reset()` 锁内执行原子比较并应用（CAS）且使过期读信封失效，若同重置对账被接受并推进了尾读器运行态代次（`applied_epoch`），则原子清除 `_tracker_batch_applied` 并将仍有效的同重置/同 `fgen` 留存批次的运行态代次归属重绑至 `applied_epoch`（提交时通过 `commit_advance_checkpoint()` 原子推进游标、裁剪分段/合并重放队列并恢复 `tracker_state_after`，而重置前批次保持仅输出归属且任何真正更新的重置仍被拒绝）；若恢复期间出现更新的活跃重置则拒绝旧快照并重试加载，仅记录 `reconcile_reset()` 实际应用返回的代次且过滤已过期的远端回刷请求，使重启或快照加载即便在纠偏重写前中断、遭遇瞬时读错、多主交替切主或并发二次重置也能一致恢复重置后记录）以及结构化投递回执（`common.SendReceipt` 含 `delivered`/`queued`/`rejected`/`uncertain` 与 `ambiguous` 标志）：读出新回合/模型核实提示或空闲 `flush()` / `deferred_turn` 升级后先在锁内登记未发布批次（`_unpublished_batch_ids`）并强制将 `pending_batch` 及全部排队 `pending_batches_extra` 持久落盘至 `groups.json` 后才允许进入 `Poster` 外发或后台查重发送（初始或升级保存失败时下次轮询先补发持久化再外发，确保每条 `attempting` 记录跨崩溃重启均有稳定批次归属）；每次外部投递前由 `Poster` 在 `grouplog/<chat>.json["attempting"]` 持久写入发送尝试记录，`Poster.post()` 与 `Poster._record()` 仅在具备正向零副作用溯源（`common.is_definite_no_effect_error(err)` 为真，如经 `lark()` 全字段一致性校验的非矛盾飞书业务错误码 `NoEffectError` 或本地校验错误）时才允许卡片降级纯文本或 `patch_card` 失败改开新卡（对 `timeout`/`EOF`/原始 CLI 响应解码错误/含成功码或投递证据与错误共存的矛盾响应/`5xx`/未分类 `AmbiguousError` 一律保留 `attempting` 并返回 `uncertain` 隔离，绝不换幂等键降级重发）；`Poster` 仅在整条输出全部落达或被 `OUTBOX` 同幂等键持久接管（`rcpt.durable`）时才记录 `delivered` 台账并清除 `attempting`（长卡片+续文若续文失败则仅记录 `:card` 而不标顶层已送达并返回 `uncertain`）；仅已证实零外部副作用且非歧义的 `rejected`（0 落达、0 入队、未落达卡片、`not ambiguous`）清除 `attempting` 并退回可重试态；对 `uncertain`（部分分片成功、卡片/更新歧义、超时或原始 CLI/矛盾响应遇 `OUTBOX` 拒收或发送中途崩溃留存 `attempting`）在写 `grouplog["uncertain"]` 前先粘滞留存完整脱敏正文与分片回执至 `pending_batch` 项（绝不退回 `pending` 自动重发），随后持久隔离至 `grouplog/<chat>.json["uncertain"]` 与 `g["uncertain_outputs"]`（首写或次写失败均仅重试持久化而不重发），隔离持久化成功后释放 `pending_batch` 让后续独立回合正常推进，并在 `/status` 提示异常条数、提供仅群主可用的 `/uncertain` 查看与 `/uncertain ack <ID>` / `/uncertain clear` 人工核实归档路径；远端批次完成时经 `RemoteTail.commit_advance_checkpoint()` 按读取代次原子清理或按连续字节区间裁剪多分段重放队列（遇不连续重叠 fail-closed 丢弃并回刷远端游标），同 `fgen` 尾部截断的 `reset` 事件立即清除已提交水位且阻止旧批次覆盖重置后的流状态；`_remote_notice`、`_note_model`、`_resume_all`（透传 `write_guard` 进 `HerdrAdapter.resume_session()` 分别保护 `tab create` 与 `agent start`，并在非失主撤销时清理新建标签页，配合阶段 5 完成令牌防陈旧回写）与 `_ask`/`_ask_remote` 全程在锁外执行网络发送、目录/进程存活探测与会话拉起。
   - `transcript.Tail.read()` 跳过超 4 MiB 单行并续读后续记录；`entry_time()` 支持 9 位纳秒 ISO 时间戳；`AgyTracker` 在模型产出下一条正常响应时清除已处理的旧工具报错，`GroupManager` 空闲收尾等待阈值调整为 `300s` 且在非重置的转录偏移增长时重置计时；`remote.HostLink.run_once()` 在写入初始化字节前同步完成非阻塞与 selector 准备，并将原生管道与 `FsProcess._Err` 排空线程的任何设置/selector/读取异常转为显式错误并主动终止子进程以解除主循环阻塞；`levels.near_same()` 引入最小长度与比例阈值防误吞短回复；`quota.codex_from_rpc()` 使用原始字节缓冲配合 `select` 避免多行响应假阻塞；全仓代码保持 Python >= 3.9 兼容。
   - **已知未阻塞且已记录的 P2 边界（按用户决策暂不做进一步复杂化）**：(1) 同一会话在多节点反复切主且游标字节偏移未变时，若前任保留了已由继任者通过空闲 `flush` 结案的旧活跃追踪器，再次切回可能多发一次该条回复；(2) 单条未发布本地批次在连续两次切主水合裁剪后，剩余输出项的相对条数计数需后续再归零基准化；(3) 不含 `item_ends` 的旧版远端流协议在跨节点轮询重切分且部分重叠时，仍可能按整批末端保底重发已覆盖前缀。上述三项均不涉及权限、安全越界或数据丢失，仅在罕见多重故障/反复切主组合下可能出现单条重复展示。

### 1.2 评审 `scripts/sync-export.sh` 与 `scripts/export-exclude.txt`

1. **本地 Git Hooks 策略评审（`scripts/sync-export.sh` 第 80 行）**：
   - 当前脚本使用 `git -c core.hooksPath=/dev/null commit` 跳过仓库本地 hooks。下游维护者需确认：公开导出仓是否需要保留 `core.hooksPath=/dev/null`（仅依赖脚本内第 3/4 步 `scripts/blockscan.py`、`scripts/secretscan.py`、`gitleaks`/`trufflehog` 拦截），或改为允许本地 pre-commit 安全钩子运行以避免与组织级合规策略冲突。
2. **`scripts/export-exclude.txt` 与 `scripts/sync-export.sh` 残留检测正则补全建议**：
   - 建议在 `scripts/export-exclude.txt` 增补以下本轮新增/活跃的本地运行态路径，确保 `rsync` 永不导出：
     - `router/frontdesk-exec.json`
     - `router/frontdesk-exec.lock`
     - `router/frontdesk.process.json`（已被 `router/*.process.json` 覆盖，建议显式列出并在 `sync-export.sh` 第 59 行 `leftover` 正则中一并拦截 `frontdesk-exec\.json$`）
     - `router/.prev-*/`（`router/server_install.py` 安装备份目录）
     - `router/.tmp-tasks/`（`router/spawn_worker.py` 私有任务暂存目录）
     - `router/notify-files/`（`router/notify.py` 私有附件暂存目录）
     - `router/groups.resets.json`（持久流重置失效台账）与 `router/outbox-rejected.json`（永久拒绝诊断台账）
     - `router/install.lock` 与 `router/outbox.json.drain.lock`（已被 `*.lock` 覆盖，可一并核验）
   - 确认 `docs/` 继续整体排除，仅同步白名单权限清单 `docs/lark-permissions-full.json` 与 `docs/lark-permissions-dm.json`（本交接文档与 `docs/plan-*.md` 不导出至公开仓）。

---

## 2. 真实 Mac 与 Linux 多节点实机冒烟与分阶段升级/回滚清单（衔接 `FUT-4`）

离线单测无法覆盖真实外部二进制协议、共享存储语义与多机网络时延。上线前请在维护窗口按以下阶段逐项实测：

### 2.1 升级前备份与基线检查

1. 在 Mac 与每台 Linux 节点分别备份运行态文件（确保备份目录权限 `0700`）：
   - `router/groups.json`、`router/groups.resets.json`、`router/state.json`、`router/server_state.json`、`router/remote_state.json`、`router/group_style.json`、`router/outbox.json`、`router/outbox-rejected.json`、`router/sessions_registry.txt`
   - `router/config.py`、`router/clusters.json`、`herdr.local.json`、`router/frontdesk-exec.json`（若已存在）
2. 核查凭据目录与文件权限：`~/.config/lark-bridge` 为 `0700`，其下 `server-app.json`、`app.json`、`server-owner.json` 均为 `0600` 且非符号链接。

### 2.2 阶段 A：Mac 本机预检、清单补建与 CLI 协议冒烟

1. **补建并校验 `router/frontdesk-exec.json`**：
   - 先执行只读检查：`python3 install.py --platform mac --check`
   - 确认输出中 `frontdesk-exec.json` 与 `router/config.py` 的 `CLAUDE`、`AGY`、`WORKDIR` AST 路径一致且权限为 `0600`；若旧部署尚未生成该清单，先 `--dry-run` 预演后执行 `python3 install.py --platform mac`（调用 `router/install_mac.py` 补建）。
2. **macOS `procStart` 与进程身份实测**：
   - 在 `LANG=zh_CN.UTF-8` 与 `LC_ALL=C` 两种终端环境下分别运行 `python3 router/service.py status`，确认 `process_signature()` 返回一致结果且不误报 `pid_identity_changed_refusing_control`。
   - 从真实前台或会话终端调用 `router/identity.py` / `router/notify.py` / `router/ask.py --frontdesk`，确认 macOS UTC `ctime` `procStart` 精确匹配运行中进程。
3. **本机已安装 CLI 协议核验**：
   - `lark-cli`：核验 `event consume im.message.receive_v1 --as bot --quiet`、`GET /open-apis/im/v1/messages` 升序分页（`has_more`/`page_token`）及 JSON 2.0 卡片发送/更新（`PATCH`）。
   - `claude`：核验 `claude -p /usage --no-session-persistence --strict-mcp-config --output-format json` 返回 `num_turns=0`、以及 `--system-prompt-file` / `--setting-sources project` 兼容当前安装版本。
   - `codex`：核验 `codex app-server` JSON-RPC 连续多行输出时 `python3 router/quota.py` 秒级返回不超时。
   - `agy`：核验 `agy -p /usage` 制表符输出及 9 位纳秒 `created_at` 时间戳解析。
   - `herdr`：核验 `agent list`、`agent prompt`、`agent send-keys`、`pane send-text`、`pane capture` 返回结构与菜单识别正常。

### 2.3 阶段 B：Linux 多节点集群分阶段升级与共享文件系统实测

1. **干跑与备节点先行**：
   - 在 Mac 侧先执行干跑检查：`python3 router/server_deploy.py push --app-id <APP_ID> --dry-run`（或节点本机 `python3 install.py --platform linux --dry-run`）。
   - 优先部署备节点，确认 `router/server_install.py` 生成备份目录 `router/.prev-<stamp>/`，并同时落盘 `router/frontdesk-exec.json`（`0600`）与 `router/config.py`（`0600`）。
   - 在目标节点独立目录执行隔离自检，确认 `router/remote_agent.py`、`router/server_frontdesk_exec.py`、`router/server_install.py` 在 `python3 -I -B` 下零外部依赖可加载。
2. **受控主备切换与围栏验证**：
   - 优雅停止旧主节点，观察新节点完成 `wait_for_quiet()` 后写入 v1 格式 `leader.json`（含唯一 `epoch`）并接管 `groups.json`、`remote_state.json` 与 `server_state.json`。
   - 检查旧主节点彻底退出消费进程与子进程组（无残留 `lark-cli` 或孤儿远端 `ssh`）。
3. **共享文件系统语义压测（NFS / GPFS / 共享 `/home`）**：
   - **跨节点锁互斥**：两节点并发竞争 `leader.lock`、`frontdesk-exec.lock`、`workdocs/*.lock` 与 `outbox.json.lock`，确认底层共享文件系统支持跨节点 `fcntl.flock`（若 NFSv3 未启 `lockd` 或共享盘不支持跨机 `flock`，必须先修复存储挂载参数再启用多活备节点）。
   - **原子替换与可见性延迟**：在一节点执行 `os.replace` + `fsync` 更新 `leader.json`、`gateways/<NODE>.json`、`approved.json`，在另一节点确认元数据与内容可见延迟远小于心跳超时 `STALE` 与 `FS_GIVE_UP`。
   - **只读/断链 fail-closed**：模拟门禁文件不可读（临时权限或挂载抖动），确认 `server_relay.Gate.paused()` 返回真值阻止外发连接而非放行。

### 2.4 阶段 C：端到端线上冒烟核验项

- 私信：`/ping`、`/status`、`/quota`、`/groups`、`/frontdesk`（查当前与切引擎）、`/new`、普通任务与图片/文件附件。
- 会话群：本机群任务派发、回复卡片（绿/红/灰合并）、菜单确认、`/model` 与 `/effort`、远端群默认只出不进与 `/input on` 后群主独占派活。
- 补收与断线恢复：短暂停桥 1–2 分钟期间发送普通任务 + 控制命令（如 `/new`、`/exit`、`/input on`），重启后确认普通任务补收执行、历史控制命令被安全拒绝并提示；确认发送失败消息进入 `outbox.json` 并在网络恢复后自动重发且不阻塞新消息。
- 门禁与送达未知：触发或模拟访问控制拒绝，确认仅发一次通知、回复「好了」或 `/approved` 后清除门禁且早于清门时间的旧在途拒绝不会重新锁门；验证远端写请求（`ask`/`spawn`）超时返回「送达未知」且不跨节点重复派活。

### 2.5 阶段 D：回滚步骤与 `groups.json` 注意事项

1. **Linux 服务端回滚**：
   - 停止当前节点桥进程并等待静默退出。
   - 调用 `router/server_install.py` 回滚逻辑（基于 `router/.prev-<stamp>/` 在 `install.lock -> frontdesk-exec.lock` 锁序下同步恢复代码、`config.py` 与 `frontdesk-exec.json`）。
   - `groups.json` 兼容说明：本轮升级会将旧 `pending` 条目补充双摘要字段（`prompt_full_sha256`、`probe_sha256`）并新增 `turn_gen`/`net_retry_turn_gen`/`pending_batch`/`pending_batches_extra`/`tracker_state` 等可选字段，旧版本读取时忽略未知键；但如回滚至不识别 `closing` 状态或需要完全还原旧快照，应使用阶段 2.1 的 `groups.json` 与 `server_state.json` 备份覆盖后再启动旧版。
2. **Mac 本机回滚**：
   - 运行 `python3 router/service.py stop`（确认无运行中任务子进程）。
   - 切回上一已验证提交（或恢复备份目录），按需恢复 `router/groups.json` 与 `router/state.json`，执行 `python3 router/service.py start` 与 `python3 router/service.py status` 复核。

---

## 3. 用户人工核查清单

以下两项涉及本仓之外的外部站点或公开仓库运营决策，需由用户本人人工核查并执行：

1. **外部已发布 `claude.ai` 旧版手册/Artifact 页面核查**：
   - 逐一检查此前对外分享过的旧版安装手册、架构说明或故障排查页面：
     - 是否残留已被本轮废弃的旧描述（例如「远端代理仅只读」「允许同事在群内查 `/status`」「旧版直连无需 `frontdesk-exec.json`」等）。
     - 是否包含私有本地路径、个人用户名、内部集群主机名或示例凭据格式。
   - 对过时或含敏感上下文的外部页面执行下架、取消公开分享，或按本轮最新安全边界脱敏改写后重新发布。
2. **下游 `larkherd` 仓库 README 访客徽章去留决策**：
   - 核查下游公开仓 `README.md` / `README.en.md` 中是否存在第三方访客计数徽章外链图片。
   - 权衡可观测性与隐私暴露（外部徽章服务会记录访问者 IP 与 Referer）：若追求零外部追踪，请直接移除徽章外链；若决定保留，请在 README 或隐私说明中明确标注。
3. **本机未入库运行配置人工抽检**：
   - 人工确认本机与服务器上的真实 `router/config.py`、`router/clusters.json`、`herdr.local.json` 与 `~/.config/lark-bridge/*` 均未误加入任何 Git 暂存区，且权限保持 `0600`/`0700`。

---

## 4. 全部 4 个批次（Batch 1 / 2A / 2B / 2C）有意变更的既有测试期望清单与最终离线验证矩阵

### 4.1 既有测试文件有意期望变更清单

下列既有测试文件中的断言变更均对应本轮主动收紧的安全、隔离或跨平台契约，无任何为迁就回归缺陷而放松断言的情况：

| 批次 | 既有测试文件 | 有意变更内容与安全/可靠性依据 |
|---|---|---|
| Batch 1 | `tests/test_layer2.py` | 本机群非群主同事执行 `/status`、`/screen`、`/help`、按键/菜单由放行改为拒绝（仅群主可用）；`pending` 队列升级为双摘要结构并保留脱敏前匹配。 |
| Batch 1 | `tests/test_levels.py` | 补齐 `levels.judge` 在干净隔离 cwd、私有 `--system-prompt-file`、`--strict-mcp-config`、`--setting-sources project` 下运行及外发脱敏断言。 |
| Batch 1 | `tests/test_remote.py` | 远端 Claude 绑定来源校验与实时刷新断言更新；对齐 `remote_agent.py` 投影双摘要与受控写入路径。 |
| Batch 1 | `tests/test_frontdesk_engine.py` | 前台调用增加 `--system-prompt-file`、环境变量白名单与并发脱敏流式 stderr 排空断言。 |
| Batch 1 | `tests/test_server_frontdesk_switch.py` | 适配前台执行器严格参数白名单与脱敏/取消生命周期断言。 |
| Batch 2A | `tests/test_clusters_step2.py` | 对齐中转 `spec.json` v1 协议、`leader.json` epoch 围栏校验、固定入口拒绝任意脚本与 `Transport` 授权断言。 |
| Batch 2A | `tests/test_group_style.py` | 适配 `group_style.Style` 围栏写入回调与锁序约束。 |
| Batch 2A | `tests/test_install.py` | 增加 `frontdesk-exec.json` 校验与安全安装检查断言。 |
| Batch 2A | `tests/test_layer2.py` | 适配 `GroupManager` 延迟加载快照（`defer_load`/`load_snapshot`）与围栏提交写入器。 |
| Batch 2A | `tests/test_remote.py` | 同步清理文档字符串/路径引用更新后的测试期望。 |
| Batch 2A | `tests/test_server_bridge.py` | 全面更新 `Leader` 配对校验、`claim` 围栏、静默退位 `quiesce`、受控消费者启停与 `leader.json` v1 退役断言。 |
| Batch 2A | `tests/test_server_deploy.py` | 适配 `server_install.py` 整包预检、AST 路径一致性与 `frontdesk-exec.json` 同步提交契约。 |
| Batch 2A | `tests/test_server_frontdesk_switch.py` | 适配 `server_frontdesk_exec.py` 清单驱动执行、取消与清理确认语义。 |
| Batch 2A | `tests/test_server_step2.py` | 对齐服务器前台/中转固定入口、配对属主文件与围栏状态读写断言。 |
| Batch 2A | `tests/test_frontdesk_engine.py` | 补充前台运行器在围栏/取消与清单路径下的兼容断言。 |
| Batch 2B | `tests/test_attachments.py` | 对齐附件暂存原子事务、权限校验与失败回滚行为。 |
| Batch 2B | `tests/test_clusters_step2.py` | 对齐 `stdin` 传参、私有文件权限与中转清理确认断言。 |
| Batch 2B | `tests/test_frontdesk_engine.py` | 适配 Mac 前台强制走同目录 `server_frontdesk_exec.py` + `frontdesk-exec.json` 清单及四元组进程记录。 |
| Batch 2B | `tests/test_install.py` | 补充 `install.py --platform mac --check` 对 `frontdesk-exec.json` 缺失/不一致时的校验断言。 |
| Batch 2B | `tests/test_layer2.py` | 对齐逐字信任对话框解析、来源核验与无跟随私有目录权限断言。 |
| Batch 2B | `tests/test_reboot.py` | 对齐保守自动续跑、续跑队列重验与边界防循环断言。 |
| Batch 2B | `tests/test_server_bridge.py` | 适配消费日志私有权限与消费进程启动/清理断言。 |
| Batch 2B | `tests/test_server_frontdesk_switch.py` | 适配跨引擎切换期间的取消与状态重验断言。 |
| Batch 2B | `tests/test_server_step2.py` | 适配 `frontdesk-exec.json` 强制校验与隔离环境策略断言。 |
| Batch 2B | `tests/test_switch.py` | 适配模型/推理强度切换重启时的参数白名单与队列重验断言。 |
| Batch 2B | `tests/test_testdirs.py` | 适配测试工作目录 `O_NOFOLLOW` 路径检查与私有权限断言。 |
| Batch 2C | `tests/test_reboot.py` | `HerdrDownTests` 不再硬编码 macOS `launchctl kickstart`，改为按 `platforms.current()` 校验对应平台提示并新增模拟 Linux 与 macOS 双平台专项测试。 |
| Batch 2C | `tests/test_layer2.py` / `tests/test_switch.py` | `FakeAdapter.send_keys`/`type_text` 接受适配器级 `require_blocked`/`expected_menu` 参数；`FrontdeskExitTests` 桩 `finalize` 接受生命周期绑定 `auth_token` 关键字参数。 |

### 4.2 本轮新增安全与可靠性专项回归套件

| 批次 | 新增测试文件 | 覆盖重点 |
|---|---|---|
| Batch 1 | `tests/test_security_group_auth.py` | 群权限矩阵、`/type` 注入拦截、附件/富文本拒绝、历史补收重放拦截与 `herdr` 边界。 |
| Batch 1 | `tests/test_security_identity_cli.py` | 进程树身份验证、反环境变量伪造、反 TTY 回退、CLI 凭据与权限隔离。 |
| Batch 1 | `tests/test_security_redaction_attribution.py` | 单源脱敏、流式 stderr 跨块/多行 PEM 遮蔽、双摘要回合归属与防 60 字符前缀碰撞。 |
| Batch 2A | `tests/test_security_server_hardening.py` | `server_frontdesk_exec.py` 清单边界、中转授权、epoch 围栏、异步 stdin、PGID 回收、退位静默与配对 TTL。 |
| Batch 2B | `tests/test_security_stdin_env_perms.py` | 全路径 stdin 传参、环境白名单、`O_NOFOLLOW`/私有权限与日志防符号链接劫持。 |
| Batch 2B | `tests/test_security_terminal_resume.py` | 逐字信任块语法、来源绑定、附件暂存回滚、队列续跑重验与重启保护。 |
| Batch 2B | `tests/test_identity_procstart.py` | macOS UTC `ctime` `procStart` 解析与多 locale 稳定性。 |
| Batch 2C | `tests/test_security_concurrency_outbox.py` | `GroupManager`/`BotLimiter`/双桥状态并发锁、适配器级 `expected_menu` 单 `Enter` 光标核验与缺失光标 fail-closed（本地 `HerdrAdapter` 与远端 tmux/herdr `remote_agent`）、`/type` 分阶段菜单校验（选号前拒绝替换/移位/重复编号选项；输入后仅归一化自定义输入行及其续行并保护含用户输入/粘贴词的提问与上下文行）、锁外菜单抓屏与提示预检（本地 `HerdrAdapter.prompt`、远端 `RemoteAdapter.prompt`/`RemoteBackend.write` 及服务器 `server_relay.Transport.run` 门禁/分帧/授权/载荷预检）与 `local_popen`/`FsProcess` 原子发布边界 `write_guard` 持锁重验、`_deliver`/`_do_switch`/`_do_move` 全代际生命周期绑定完成校验、含附件远端提示的在途 `digest_pending` + `deferred_turn` 暂缓归属（快速回复/并发提交 FIFO/全摘要冲突拒绝/未送达/未知结果/同会话重绑/重启清理不卡流）、排队 `/discard`/`/move-herdr`/`/model` 复验、版本化 `sync` 防旧批覆盖与并发开关重绑、生命周期绑定 `exit`/`finalize` 防误解散与失败重试、`tail` 持久化 `pending_batch` 发布前置门禁（覆盖初始创建、空闲 `flush()`、延迟升级与后台 `notify.py` 查重路径，防保存失败后无主外发并在崩溃重启后零重发）、`common.SendReceipt` 结构化投递回执（`delivered`/`queued`/`rejected`/`uncertain` 与 `ambiguous` 标志）、正向零副作用错误溯源（`NoEffectError`/`AmbiguousError`，覆盖真实 `lark()`/`api()`/`_send_one()`/`send_card()`/`cards.patch()`/`send()`/`Poster` 全路径：原始 CLI 响应解码失败如 `unexpected end of JSON input`、含 `code: 0`/`data.message_id`/`ok: true` 或 stdout/stderr 冲突及 `code: 500` vs 嵌套业务码的矛盾响应、未分类 stderr、SDK/5xx 封装及超时遇 `OUTBOX` 满载/写盘失败均保持 `uncertain` 隔离不换键降级不重试，而经全字段一致性校验的结构化飞书业务错误码 `230099`、本地校验与无矛盾 `TAT 429/5xx` 可安全降级或排空后同键重试）、外发前持久 `grouplog["attempting"]` 尝试态与粘滞 `uncertain_record` 留存（首写 `grouplog` 失败、次写 `groups.json` 失败、卡片+续文部分失败与中途崩溃重启均零重发仅重试持久化）、`uncertain` 持久双台账隔离释放流活性与 `/status`/`/uncertain` 人工归档路径、无静默淘汰 `OUTBOX` 容量准入与 `outbox-rejected.json` 永久拒绝诊断台账、`seed`/`delivered` 台账防 `done` 落盘前崩溃重发、三引擎脱敏 `tracker_state` 检查点跨重启恢复与本地 `Tail` 描述符一致 `fgen` 替换/截断失效清理、`RemoteTail` 原子 `read_envelope()`/`fence_state()`/`commit_advance_checkpoint()`/`reconcile_reset()` 游标与不可变重置边界 `_reset_offset`（防读后未应用期间并发维护 `save()` 越过未应用记录丢回合）、统一 `GroupManager.save()` 保存前后双重重置围栏与受检 fail-closed `groups.resets.json` 流重置失效台账（覆盖末次维护写盘遇重置、纠偏写盘中断/失败、瞬时读错后联动游标+追踪器+待投递批次一致恢复、更新期读错/写错/失主留存 `_pending_reset_publishes` 阻塞依赖检查点发布并待健康重试先刷盘新重置再对账、轮询内重置台账写失败保留已抽出完成回合（常规/被重置取代分支）与未完成回合进度（落盘前零外发零推进 EOF，恢复后补投且重启零重复）、附着态 `load_snapshot()` 为经核验的同一活跃流保留未发布完成输出批次，并在外发前及批次晋升时按逐条源字节位置溯源（`item_ends`/`entry_ends` -> `source_end`/`source_entry_count`/`source_flush`）与权威已提交游标和在先批次对账（覆盖相等/超越边界切主不重发、不同批次 ID 重叠与轮询重切分按源粒度合并并保留快照处置态、不同源位置同文本回复不误删、被截断重置前完成输出与重置后批次共存按序排入 `pending_batches_extra` 并在首次外发前全量落盘、同 ID 去重、会话变更清理）并跨写者实例保留未发布重置归属及因果前驱（围栏内只读不拿台账锁，按因果前驱条件 CAS 判定：磁盘仍停留在前驱时拒绝前任较旧台账回滚较新重置，而另一权威主节点已推进至更新重置时丢弃过期本机待发布重置并将检查点与滞后附着尾读器 `tail_stale` 一致对账至权威重置同时保留本机已完成输出，未知前驱遇其他写者记录一律 fail-closed 拒绝覆盖，同时保留常规前任切主恢复），同重置对账推进尾读器运行态代次后原子重绑有效同重置留存批次代次归属、清除 `_tracker_batch_applied` 并在提交时恢复追踪器快照与通过 `commit_advance_checkpoint()` 裁剪分段/合并重放队列（真正更新的重置仍使旧批次失效）、恢复期并发新重置比较并应用 CAS 围栏与过期读信封/回刷过滤、损坏/符号链接不覆写其他流记录、单调 `reset_seq` 防乱序覆盖、真实 `Leader.claim()` 与 `RemoteBackend.on_event('reset')` 跨锁无死锁交错、二次重置与合法重置后恢复及失主禁写）、同 `fgen` 截断清零水位与多分段连续重放前缀裁剪（不连续重叠 fail-closed）、`HerdrAdapter.resume_session` 锁外 `_reusable` 探测后对 `tab create`/`agent start` 分步加护与撤销清理标签页、锁外 `_remote_notice`/`_note_model`/`_ask`、`/new` 代际防覆写、消费者 FD 回收、无阻塞 `flush_outbox`、跨线程/跨进程 `workdoc` 全事务锁与 `Agent.emit` 写锁。 |
| Batch 2C | `tests/test_security_reliability_catchup.py` | `Tail` 跳过 >4 MiB 行、9 位纳秒 ISO 解析、三引擎追踪器边界、双 stderr 有界排空与 `HostLink` stderr 排空线程错误监督/主动解阻（原生管道与 `FsProcess` 代理）、`signed_out` 与预采批准基线重连、`Gate` fail-closed 与清门时间戳、双桥统一实时+历史持久化处置台账（超 2000 条实时消息不重放、交错收件、切主重启）、跨群聚合补收水位淘汰保护、DM 历史重放拦截、基于 `turn_gen` 的延迟断网报错隔离、`server_link` 送达未知不重试、`near_same`/`LC_ALL=C`/`quota` RPC。 |
| Batch 2C | `tests/test_security_handoff_and_hygiene.py` | 交接文档 4 章节与代码引用一致性、零敏感词/私有路径/内部主机名扫描、本仓卫生复核、3 份独立脚本 `python3 -I -B` 隔离零本地导入校验、多版本受支持 Python（3.9 / 3.12 / 3.14）全模块导入校验与模拟 Linux 平台离线兼容核验。 |

### 4.3 最终离线验证矩阵

| 验证项 | 执行命令 | 期望通过标准 |
|---|---|---|
| 全量离线测试（macOS 原生，Python 3.9 / 3.12 / 3.14） | `./test.sh` 及分别使用 Python 3.9、3.12、3.14 执行 `python -m unittest discover -s tests` | 全部受支持 Python 版本退出码 `0`，全量测试 100% 通过，零失败、零错误 |
| 模拟 Linux 平台全量离线测试 | 将 `platforms.current` 缺省固定为 `"linux"`（保留显式平台参数测试）后执行全量 `unittest discover -s tests` | 退出码 `0`，全部测试套件（含 `tests/test_reboot.py`）100% 通过 |
| 3 份独立单文件零本地导入隔离检验 | 复制 `router/remote_agent.py`、`router/server_frontdesk_exec.py`、`router/server_install.py` 至空临时目录分别执行 `python3 -I -B` 加载 | 3 份均返回退出码 `0`；负向对照（尝试导入仓库本地模块）明确失败 |
| 静态密钥与敏感信息扫描 | `python3 scripts/secretscan.py router && python3 scripts/secretscan.py tests && python3 scripts/secretscan.py docs && python3 scripts/secretscan.py scripts`（导出仓全量由 `scripts/sync-export.sh` 执行 `secretscan.py`） | 退出码 `0`，零命中（`0 hits`） |
| 交接文档与仓库卫生自动校验 | `python3 -m unittest tests/test_security_handoff_and_hygiene.py` | 退出码 `0`，4 章节完整、引用全存在、零真实密钥/本机用户名路径/内部主机名 |
| 语法与差异格式检查 | `python3 -m py_compile router/*.py tests/*.py` 与 `git diff --check` | 退出码 `0`，零语法错误与空白格式警告 |
