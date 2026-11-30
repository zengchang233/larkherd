#!/usr/bin/env python3
"""Lark remote control for Claude Code: talk to Claude Code from the Lark app on your phone.

First layer (private messages): the bot receives your private messages in real time (`lark-cli event consume
im.message.receive_v1`). Each message becomes one headless Claude Code turn: `claude -p` resuming one dedicated
session (the "front desk"). The final reply goes back to you as a private message. The front desk routes tasks to
other sessions (ROUTER.md): SendMessage to an existing one, spawn_session.py (new herdr tab + its own group), or
spawn_worker.py when herdr is unavailable.

Second layer (groups.py, only when ../herdr.local.json is valid): one Lark group per registered session in an
allowlisted herdr workspace. @bot in the group types into that session's terminal; each finished turn is posted back.

Only private messages from config.USER_OPEN_ID are accepted as front-desk turns; group messages are accepted only in
groups this bridge created, under the rules in rules.py. Children never inherit the launching session's identity
(envpolicy.py). Messages are de-duplicated by message_id; sends carry fixed idempotency keys and wait in outbox.json
while the network is down; missed messages are caught up at start, every 5 minutes and after the Mac wakes.
DM commands: /ping /status /cancel /new /frontdesk [claude|agy] /quota (/usage) /groups /group 名 /ungroup 名 /stop /help
The front desk engine is switchable (frontdesk_engine.py): Claude Code by default, agy (Gemini) on request. Its
replies, acks and /frontdesk answers are cards colored by engine (orange Claude, blue Gemini) and titled with the
model; the bot's DM quick menu (labels 当前模型 / 切到 Claude / 切到 Gemini, action "send text") maps to /frontdesk.
"""
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import attachments  # noqa: E402
import common  # noqa: E402
import config  # noqa: E402
import envpolicy  # noqa: E402
import frontdesk_engine as fde  # noqa: E402  (claude / agy front desk turns)
import inject  # noqa: E402
import netcheck  # noqa: E402
import quoted  # noqa: E402  (quoted and forwarded messages in the private chat)
import rules  # noqa: E402
import service  # noqa: E402  (process identity helpers only; service never imports bridge)
import voice  # noqa: E402  (Lark voice message -> ASR transcript)
from common import log  # noqa: E402

CLI = config.LARK_CLI
PROFILE = config.LARK_PROFILE
APP_ID = config.APP_ID
CONSUMER_RECORD = HERE / "consumer.process.json"
CLAUDE = common.setting("CLAUDE", "claude")
USER_OPEN_ID = config.USER_OPEN_ID
PARENT_SESSION = common.setting("PARENT_SESSION", "")
WORKDIR = Path(common.setting("WORKDIR", Path.home()))  # --resume looks up sessions by cwd: keep it fixed
PERM_ARGS = list(common.setting("CLAUDE_PERMISSION_ARGS", ["--dangerously-skip-permissions"]))
STATE = HERE / "state.json"
FRONTDESK_KIND = common.setting("FRONTDESK_KIND", "claude")  # default engine; the user switches with /frontdesk
AGY = common.agy_path()
AGY_MODEL = common.setting("FRONTDESK_AGY_MODEL", "gemini-4-neon")
AGY_EFFORT = common.setting("FRONTDESK_AGY_EFFORT", "xhigh")
AGY_TIMEOUT = int(common.setting("FRONTDESK_AGY_TIMEOUT", 2 * 3600))  # agy --print-timeout; claude turns have none
FRONTDESK_RECORD = HERE / "frontdesk.process.json"  # identity.py: the running agy turn's pid is the front desk
PROGRESS_EVERY = 20 * 60
CARD_TEXT_LIMIT = 8000  # as levels.py: one card stays well under Lark's 30 KB; the rest follows as plain text
CATCHUP_EVERY = 5 * 60
NET_REDO_MAX = 3

SYSTEM = (
    "你现在通过 Lark 被用户远程指挥：用户在手机上给机器人发私信，每条消息是你的一轮，你这一轮的最终回复会原样"
    "转成 Lark 私信发给用户。要求："
    "1) 回复写给手机看：先给结论，短句，少用宽表格，不贴大段日志；细节写进文件，回复里给路径。"
    "2) 这是无人值守的 print 模式，不能用 AskUserQuestion，也没有人批准权限；需要用户决定的事，在最终回复里直接问，"
    "用户会在 Lark 回复，回复会作为下一轮进来。"
    "3) 长任务（几十分钟以上）先说明计划，用 nohup/setsid 脱管跑，再报告怎么查进度；不要让这一轮阻塞几个小时，"
    "期间用户发来的消息会排队等待。"
    "4) 不打印任何 key 或凭据。"
    "5) 用户也可能发语音，进来的是 ASR 转写，可能有同音错字或漏字，按意思理解；拿不准的关键词在回复里确认。"
    f"6) 你是 Lark 前台路由：用户发来的任务不要自己做，按 {HERE / 'ROUTER.md'} 派给对应的会话或新开会话；"
    f"只有问进度、简单问题和通道本身的事自己答。每轮先读 ROUTER.md、同目录的 ROUTER.local.md（本机的具体名字，有就读）和登记表 {HERE / 'sessions_registry.txt'}。"
    f"7) 不要在这一轮里直接跑 stop.sh/start.sh 重启桥（会连这一轮一起杀掉）；要重启就 "
    f"`nohup {HERE / 'restart_when_idle.sh'} >/dev/null 2>&1 &`，它等桥空闲再换。"
)

HELP = ("远程通道命令：\n/ping 测试通路\n/status 查看当前任务\n/cancel 取消当前任务\n/new 下一条消息开新会话（不带之前的上下文）\n/frontdesk 看前台引擎；/frontdesk agy 或 /frontdesk claude 切换\n/quota（或 /usage）查 Claude、Codex、Gemini 每周剩余额度\n"
        "/groups 列出会话群和工作文档\n/group 会话名 给这个会话建群或恢复转发\n/ungroup 会话名 停用这个会话的群\n"
        "/stop 关闭这个服务\n可以直接发语音：我先转成文字回给你，再交给前台处理。\n"
        "可以发图片：先发图，再发文字说要做什么，2 分钟内的下一条文字会带上图一起交给前台。\n"
        "也可以发文件（PDF、Word、Excel、PPT、Markdown、JSON、压缩包、代码等，最大 100MB），用法和图片一样；"
        "不收可执行程序和安装包，暂不支持视频。\n"
        "其余消息都会交给前台处理，处理完我把回复发回来。前台的回复是卡片：橙色是 Claude，蓝色是 Gemini（agy），"
        "标题写着当前模型。\n底部菜单（在开发者后台配好以后）：模型（当前模型 / 切到 Claude / 切到 Gemini）、额度。")


def lark_env() -> dict:
    return common.lark_env()


def load_state() -> dict:
    return common.read_json(STATE, {"session_id": None, "seen": [], "fresh_next": False})


def save_state(state: dict) -> None:
    common.write_json(STATE, state)


def send(text: str, progress: bool = False) -> None:
    common.send(text, user_id=USER_OPEN_ID, progress=progress)


def send_quota(prefix: str = "") -> None:
    """/quota, /usage and the menu's 额度: weekly quota left on claude, codex and agy (quota.py; no model turn)."""
    import quota
    try:
        body = quota.text(quota.collect(), prefix=prefix)
    except Exception as exc:  # report and keep serving
        log(f"quota failed: {exc!r}")
        send(prefix + f"额度没查到（{type(exc).__name__}）。")
        return
    mid, err = common.send_card(quota.card(body), user_id=USER_OPEN_ID)
    if not mid:
        log(f"quota card refused ({common.redact(str(err))[:240]}); sent as text")
        send("【每周剩余额度】\n" + body)


def fd_model(kind: str) -> tuple:
    """(model id, effort) the bridge passes to that engine's command line (empty: the CLI's own default)."""
    if kind == "agy":
        return AGY_MODEL, AGY_EFFORT
    return common.setting("FRONTDESK_MODEL") or "", common.setting("FRONTDESK_EFFORT") or ""


def send_fd(text: str, kind: str, progress: bool = False, note: str = "") -> None:
    """A front desk message as a card in that engine's color, titled "Engine · Model" (frontdesk_engine.reply_card).
    Like the group cards: the first CARD_TEXT_LIMIT characters in the card, the rest as plain text after it; a refused
    card goes out as plain text with the title in front (which also queues it in the outbox when the network is down)."""
    model, effort = fd_model(kind)
    text = common.redact(text or "")
    note = common.redact(note or "")
    head, rest = text[:CARD_TEXT_LIMIT], text[CARD_TEXT_LIMIT:]
    mid, err = common.send_card(fde.reply_card(kind, model, effort, head + ("\n\n……（续下条）" if rest else ""),
                                               note=note), user_id=USER_OPEN_ID)
    if mid:
        if rest:
            send(rest, progress=progress)
        return
    log(f"front desk card refused ({common.redact(str(err))[:240]}); sent as text")
    send(f"【{fde.title(kind, model)}】\n{text}", progress=progress)


def is_api_net_error(reply: str) -> bool:
    head = (reply or "").lstrip()
    if head.startswith("（出错）"):
        head = head[4:].lstrip()
    if not head.startswith("API Error"):
        return False
    return any(tok.lower() in head.lower() for tok in ("ENOTFOUND", "ECONNRESET", "ECONNREFUSED", "ETIMEDOUT",
                                                       "EAI_AGAIN", "socket hang up", "fetch failed",
                                                       "Connection error", "network"))


class Runner:
    """One front desk turn at a time (claude or agy, frontdesk_engine.py); /status and /cancel act on the running one."""

    def __init__(self, state: dict):
        self.state = state
        self.lock = threading.Lock()
        self.proc = None
        self.started = None
        self.prompt_preview = ""
        self.turn = None
        self.kind = None
        self.cancelled = False
        self._proc_pgid = None
        self._proc_done = None
        self._launching = False
        self._turn_gen = 0
        self._active_gen = None
        self._cancelled_gens = set()
        self._closed = False
        self._escalate_threads = []
        self._idle_ev = threading.Event()
        self._idle_ev.set()
        self._last_cleanup_ok = True

    def _is_gen_cancelled_locked(self, gen: int) -> bool:
        return self._closed or (gen in self._cancelled_gens) or (self._active_gen != gen)

    def _is_gen_cancelled(self, gen: int) -> bool:
        with self.lock:
            return self._is_gen_cancelled_locked(gen)

    @property
    def last_text(self):
        return self.turn.last_text if self.turn else ""

    @property
    def last_tool(self):
        return self.turn.last_tool if self.turn else ""

    def current_kind(self) -> str:
        return fde.current_kind(self.state, FRONTDESK_KIND)

    def engine(self, kind: str = None):
        memory = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(WORKDIR)) / "memory"
        return fde.engine_for(
            kind or self.current_kind(),
            claude=dict(binary=CLAUDE, perm_args=PERM_ARGS, system=SYSTEM, parent_session=PARENT_SESSION,
                        model_args=common.model_args(common.setting("FRONTDESK_MODEL"),
                                                     common.setting("FRONTDESK_EFFORT"))),
            agy=dict(binary=AGY, model=AGY_MODEL, effort=AGY_EFFORT, system=SYSTEM, workdir=WORKDIR, router_dir=HERE,
                     memory_dir=common.setting("FRONTDESK_MEMORY_DIR", "") or memory, timeout_s=AGY_TIMEOUT))

    def status(self, queued: int) -> str:
        with self.lock:
            if not self.proc and not self._launching:
                kind = self.current_kind()
                sid = fde.session_of(self.state, kind)
                return f"空闲。排队 {queued} 条。前台：{fde.LABEL[kind]}。会话：{sid or '（下一条开新会话）'}"
            mins = (time.time() - (self.started or time.time())) / 60
            cur_kind = self.kind or self.current_kind()
            nxt = self.current_kind()
            switch = f"（这一轮做完后换成 {fde.LABEL[nxt]}）" if nxt != cur_kind else ""
            return (f"正在处理（{mins:.0f} 分钟，{fde.LABEL[cur_kind]}{switch}）：{common.redact(self.prompt_preview)}\n"
                    f"最近动作：{common.redact(self.last_tool) or '—'}\n最近说的：{common.redact(self.last_text)[-300:] or '—'}\n排队 {queued} 条。")

    def cancel(self) -> bool:
        with self.lock:
            if self._active_gen is None and self.proc is None:
                return False
            if self._active_gen is not None:
                self._cancelled_gens.add(self._active_gen)
            self.cancelled = True
            proc = self.proc
            pgid = getattr(self, "_proc_pgid", None)
            done_ev = getattr(self, "_proc_done", None)
        if proc is not None:
            th = fde.cancel_process_group(proc, pgid=pgid, done_ev=done_ev)
            if th is not None:
                with self.lock:
                    self._escalate_threads.append(th)
        return True

    def close(self) -> bool:
        with self.lock:
            self._closed = True
            if self._active_gen is not None:
                self._cancelled_gens.add(self._active_gen)
            self.cancelled = True
            proc = self.proc
            pgid = getattr(self, "_proc_pgid", None)
            done_ev = getattr(self, "_proc_done", None)
        if proc is not None:
            th = fde.cancel_process_group(proc, pgid=pgid, done_ev=done_ev)
            if th is not None:
                with self.lock:
                    self._escalate_threads.append(th)
        return True

    def request(self, text: str) -> dict:
        return self.engine().build_request(text, self.state)

    def command(self, text: str) -> list:
        return self.engine().command(text, self.state)

    @classmethod
    def _drain_stderr(cls, stream, errlog: Path, tail_box: list, *, line_max: int = 16384, overlap: int = 2048,
                      stop_ev: threading.Event = None) -> None:
        common.drain_stderr_to_log(stream, errlog, tail_box, line_max=line_max, overlap=overlap, stop_ev=stop_ev)

    def _exec_script(self) -> Path:
        return Path(HERE) / "server_frontdesk_exec.py"

    def run(self, text: str, _retried: bool = False) -> str:
        with self.lock:
            if self._closed:
                self.cancelled = True
                return "已取消当前任务。"
            self._turn_gen += 1
            gen = self._turn_gen
            self._active_gen = gen
            self._launching = True
            self.cancelled = False
            self.prompt_preview = common.redact(text)[:80]
            self.started = time.time()
            self._idle_ev.clear()
            kind = self.current_kind()  # frozen for this entire turn (including one agy retry)
            state_snap = dict(self.state)
            self.kind = kind

        try:
            max_attempts = 1 if _retried else 2
            if self._is_gen_cancelled(gen):
                return "已取消当前任务。"
            eng = self.engine(kind)
            key = fde.STATE_KEY[kind]
            was_fresh = bool(state_snap.get("fresh_next"))
            resume_id = None if was_fresh else state_snap.get(key)
            req = eng.build_request(text, state_snap)
            payload = fde.encode_request(req)
            errlog = HERE / ("claude_stderr.log" if kind == "claude" else "agy_stderr.log")
            fresh_cleared = False

            for attempt in range(max_attempts):
                if self._is_gen_cancelled(gen):
                    return "已取消当前任务。"
                with self.lock:
                    self._launching = True
                turn = fde.Turn(resume=resume_id)
                if self._is_gen_cancelled(gen):
                    return "已取消当前任务。"
                err_tail_box = []
                err_thread = None
                err_stop = threading.Event()
                stdin_thread = None
                write_err_box = []
                bad = None
                normal_exit = False
                saw_engine_event = False
                done_ev = threading.Event()
                proc = None
                pgid = None
                try:
                    # Run strictly through the fixed sibling executor (reads sibling frontdesk-exec.json and publishes 4-tuple record)
                    proc = subprocess.Popen(
                        [sys.executable or "python3", "-u", str(self._exec_script())],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        start_new_session=True, env=envpolicy.clean_env(),
                    )
                    pgid = fde.managed_pgid(proc)
                    with self.lock:
                        if self._is_gen_cancelled_locked(gen):
                            return "已取消当前任务。"
                        self.proc, self._proc_pgid, self._proc_done = proc, pgid, done_ev
                        self._launching = False
                        self.started = time.time()
                        self.prompt_preview, self.turn, self.kind = common.redact(text)[:80], turn, kind
                    if getattr(proc, "stderr", None) is not None:
                        t = threading.Thread(target=self._drain_stderr, args=(proc.stderr, errlog, err_tail_box),
                                             kwargs={"stop_ev": err_stop}, daemon=True, name=f"stderr-{kind}")
                        t.start()
                        err_thread = t
                    if self._is_gen_cancelled(gen):
                        return "已取消当前任务。"
                    stdin_thread, write_err_box = fde.start_stdin_writer(
                        proc, payload, cancelled_fn=lambda: self._is_gen_cancelled(gen),
                    )
                    for line in fde.iter_proc_stdout_lines(proc, cancelled_fn=lambda: self._is_gen_cancelled(gen)):
                        ev = fde.parse_line(line)
                        if ev is None:
                            continue
                        if ev.get("type") == "bridge_error":
                            bad = ev.get("code")
                            continue
                        saw_engine_event = True
                        if was_fresh and not fresh_cleared:
                            self.state["fresh_next"] = False
                            fresh_cleared = True
                        with self.lock:
                            eng.on_event(ev, turn)
                        if turn.session_id and turn.session_id != self.state.get(key):
                            self.state[key] = turn.session_id
                            save_state(self.state)
                            log(f"{kind} session -> {turn.session_id}")
                    if not self._is_gen_cancelled(gen):
                        proc.wait()
                        normal_exit = True
                finally:
                    cancelled = self._is_gen_cancelled(gen)
                    if proc is not None:
                        with self.lock:
                            esc_threads = list(self._escalate_threads)
                            self._escalate_threads = []
                        try:
                            turn_cleanup_ok = fde.cleanup_frontdesk_turn(
                                proc, err_thread, None, FRONTDESK_RECORD,
                                pgid=pgid, err_stop=err_stop,
                                force_kill=cancelled or not normal_exit,
                                stdin_thread=stdin_thread,
                                escalate_threads=esc_threads,
                                done_ev=done_ev,
                            )
                        except Exception:
                            turn_cleanup_ok = False
                        finally:
                            err_stop.set()
                            done_ev.set()
                            with self.lock:
                                if not turn_cleanup_ok:
                                    self._last_cleanup_ok = False
                                if self.proc is proc:
                                    self.proc = None
                                    self._proc_pgid = None
                                    self._proc_done = None
                if cancelled:
                    return "已取消当前任务。"
                rejected_before_launch = (bad in fde.PRE_LAUNCH_ERROR_CODES) or (
                    not saw_engine_event and (proc.returncode == 125 or bool(write_err_box))
                )
                if was_fresh and not fresh_cleared and not rejected_before_launch:
                    self.state["fresh_next"] = False
                if not bad and write_err_box:
                    bad = write_err_box[0]
                err_tail = f"（{bad}）" if bad else (err_tail_box[-1] if (turn.result is None and err_tail_box) else "")
                if (attempt == 0 and not _retried and not bad and not write_err_box
                        and getattr(eng, "retry_once", None) and eng.retry_once(turn)):
                    if self._is_gen_cancelled(gen):
                        return "已取消当前任务。"
                    log(f"{kind}: the conversation did not start ({common.redact(str((turn.result or {}).get('error')))[:80]}); retrying once")
                    continue
                reply, line = eng.outcome(turn, proc.returncode, err_tail)
                log(line)
                return reply
            return "已取消当前任务。"
        finally:
            with self.lock:
                esc_left = list(self._escalate_threads)
                self._escalate_threads = []
            cur = threading.current_thread()
            for th in esc_left:
                if th is not cur and th.ident is not None and th.is_alive():
                    th.join(timeout=5.0)
                    if th.is_alive():
                        with self.lock:
                            self._last_cleanup_ok = False
            with self.lock:
                self._launching = False
                if self._active_gen == gen:
                    self._active_gen = None
                self._cancelled_gens.discard(gen)
                self._idle_ev.set()


def poll_injected(enabled_flag, accept_fn, put_fn, log_fn=log, pending_fn=None) -> int:
    """Poll test-injected group events only when the read-only startup switch is literally True; deduplicate via accept."""
    if enabled_flag is not True:
        return 0
    queued = 0
    for ev in (pending_fn or inject.pending)():
        if accept_fn(ev.get("message_id")):
            log_fn(f"injected test event {ev.get('message_id')} ({ev.get('message_type')}) into {ev.get('chat_id')}")
            put_fn(ev)
            queued += 1
    return queued


def build_groups(stop: threading.Event):
    """GroupManager when herdr.local.json is valid; otherwise None (private messages keep working)."""
    try:
        import groups
        import herdr_config
        cfg = herdr_config.load()
        adapter = herdr_config.adapter(cfg, resolver=groups._sid_resolver)
    except Exception as exc:  # missing/invalid config: groups stay off
        log(f"groups disabled: {exc}")
        return None
    try:
        import remote_backend  # remote tmux sessions (REMOTE_GROUPS in config.py); output only for now
        adapter = remote_backend.build(adapter, stop, log=log)
    except Exception as exc:
        log(f"remote groups disabled: {exc!r}")

    def transcribe(mid):
        return voice.transcribe_message(mid)
    import cards
    import group_style
    gm = groups.GroupManager(adapter, bot_name=common.setting("BOT_NAME", ""), transcribe=transcribe,
                             send_card=common.send_card, patch_card=cards.patch)
    gm.style = group_style.Style()
    return gm


def main() -> None:
    state = load_state()
    runner = Runner(state)
    work: "queue.Queue[dict]" = queue.Queue()
    group_work: "queue.Queue[dict]" = queue.Queue()
    stop = threading.Event()
    gm = build_groups(stop)

    def redo_on_network_error(item, reply):
        """A turn that never reached the API is redone (max 3) once api.anthropic.com answers again."""
        attempts = 0
        while is_api_net_error(reply) and attempts < NET_REDO_MAX and not stop.is_set():
            attempts += 1
            log(f"turn hit a network error; waiting for api.anthropic.com (redo {attempts})")
            while not stop.is_set() and not netcheck.api_reachable():
                stop.wait(30)
            if stop.is_set():
                break
            sent = time.strftime("%m-%d %H:%M", time.localtime(item.get("at") or time.time()))
            note = (f"（通道说明：上一轮没连上 API，现在重做。用户原消息发送于 {sent}。请接着做，不要重复已经做完的部分；"
                    "如果这条已经过时或有风险，先在回复里问用户。）\n\n")
            reply = runner.run(note + item["text"])
        return reply

    def worker():
        while not stop.is_set():
            try:
                item = work.get(timeout=1)
            except queue.Empty:
                continue
            text = item["text"]
            log(f"run: {common.redact(text)[:100]!r}")
            done = threading.Event()

            def progress():
                while not done.wait(PROGRESS_EVERY):
                    send_fd("还在处理中。\n" + runner.status(work.qsize()), runner.kind or runner.current_kind(),
                            progress=True)
            threading.Thread(target=progress, daemon=True).start()
            try:
                reply = runner.run(text)
                reply = redo_on_network_error(item, reply)
            except Exception as exc:  # report and keep serving
                reply = f"运行出错：{type(exc).__name__}: {common.redact(str(exc))[:300]}"
                log(f"run error: {common.redact(repr(exc))}")
            done.set()
            send_fd(reply, runner.kind or runner.current_kind())  # the engine that ran this turn

    threading.Thread(target=worker, daemon=True).start()

    status = subprocess.run([CLI, "--profile", PROFILE, "event", "status", "--json"], env=lark_env(),
                            capture_output=True, text=True, timeout=60)
    try:
        bus_was_running = any(a.get("app_id") == APP_ID and a.get("running") for a in json.loads(status.stdout).get("apps", []))
    except ValueError:
        bus_was_running = True  # unknown: never stop a bus we may not own
    seen = list(state.get("seen") or [])
    seen_lock = threading.Lock()
    backoff = 10
    consumer = None

    def stop_consumer():
        """lark-cli is an npm wrapper (node run.js -> lark-cli binary): signal the whole process group, or the
        binary survives the wrapper, keeps our stdout pipe open and the main loop never returns."""
        if consumer and consumer.poll() is None:
            try:
                os.killpg(consumer.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                consumer.terminate()

    def shutdown(*_):
        stop.set()
        stop_consumer()
    signal.signal(signal.SIGTERM, shutdown)

    def accept(mid):
        nonlocal seen
        with seen_lock:
            if not mid or mid in seen:
                return False
            seen = (seen + [mid])[-2000:]
            state["seen"] = seen
            save_state(state)
            return True

    def enqueue(text, mid, prefix=""):
        pending = work.qsize() + (1 if runner.proc else 0)
        work.put({"text": text, "mid": mid, "at": time.time()})
        send_fd(prefix + ("收到，开始处理。" if pending == 0 else f"收到，排在当前任务后面（前面还有 {pending} 个）。"),
                runner.current_kind())  # the engine that will take it (a pending switch applies to queued messages)

    def handle_voice(mid, prefix=""):
        try:
            heard = voice.transcribe_message(mid)
        except Exception as exc:  # report and keep serving
            log(f"voice failed {mid}: {exc!r}")
            send(prefix + f"语音转文字失败（{type(exc).__name__}），请再录一次或改发文字。")
            return
        if not heard:
            send(prefix + "这条语音没听出内容，请再说一次或改发文字。")
            return
        log(f"voice {mid}: {common.redact(heard)[:60]!r}")
        enqueue(heard, mid, prefix=prefix + f"听到的是：「{heard}」\n")

    dm_images = attachments.DmImages(attachments.images_of, lambda text, mid, prefix="": enqueue(text, mid, prefix),
                                     send, log=log)
    dm_quotes = quoted.DmQuotes(send, log=log)

    def handle(mid, mtype, text, prefix="", parent=None):
        """One accepted private message from the user (live, or caught up). False after /stop. `parent` is the message
        it quotes (a reply): it goes to the front desk with the text (quoted.py)."""
        log(f"message {mid} ({mtype}): {common.redact(text)[:60]!r}")
        raw = text.strip()
        cmd = raw.lower()
        head, _, arg = raw.partition(" ")
        menu = fde.menu_arg(raw) if mtype in (None, "text") else None
        if menu is not None:  # a bot menu click (action 「发送文字消息」) arrives as its label
            log(f"menu {raw!r} -> {menu[0]} {menu[1]}".rstrip())
            head, arg = menu
            cmd = head if not arg else cmd
        if mtype == "audio":
            threading.Thread(target=handle_voice, args=(mid, prefix), daemon=True).start()
        elif mtype == "image":
            dm_images.on_image(mid, prefix)  # downloads now, waits for the next text
        elif mtype == "file":
            dm_images.on_file(mid, prefix)  # looked up only, downloaded when someone needs it
        elif mtype == "media":
            send(prefix + attachments.reason_text("file_refused:video"))
        elif cmd in ("/ping", "ping"):
            send(prefix + "pong：通路正常。" + ("当前有任务在跑。" if runner.proc else "当前空闲。")
                 + ("" if gm else "（会话群未启用）"))
        elif cmd in ("/help", "help", "/?"):
            send(HELP)
        elif cmd in ("/quota", "/usage"):
            threading.Thread(target=send_quota, args=(prefix,), daemon=True).start()  # ~10 s: off the event loop
        elif cmd == "/status":
            send_fd(prefix + runner.status(work.qsize()), (runner.kind if runner.proc else None) or runner.current_kind())
        elif cmd == "/cancel":
            send(prefix + ("正在取消当前任务。" if runner.cancel() else "现在没有在跑的任务。"))
        elif cmd == "/new":
            kind = runner.current_kind()
            state[fde.STATE_KEY[kind]] = None
            state["fresh_next"] = True
            save_state(state)
            send_fd(prefix + f"好，下一条消息开一个新的 {fde.LABEL[kind]} 会话（不带之前的上下文；另一个引擎的会话不动）。",
                    kind)
        elif head.lower() == "/frontdesk":
            reply, new = fde.switch_text(state, arg, busy=bool(runner.proc) or not work.empty(), default=FRONTDESK_KIND)
            if new:
                state["frontdesk_kind"] = new
                save_state(state)
                log(f"front desk engine -> {new} (from the user)")
            send_fd(prefix + reply, new or runner.current_kind(), note="前台已切换" if new else "当前前台")
        elif cmd == "/groups":
            send(prefix + (gm.list_text() if gm else "会话群没有启用（缺少有效的 herdr.local.json）。"))
        elif head.lower() in ("/group", "/ungroup"):
            if not gm:
                send(prefix + "会话群没有启用（缺少有效的 herdr.local.json）。")
            elif not arg.strip():
                send(prefix + f"用法：{head.lower()} 会话名")
            else:
                send(prefix + gm.set_grouped(arg.strip(), head.lower() == "/group"))
        elif cmd == "/stop":
            runner.cancel()
            send(prefix + "远程通道已关闭。回到电脑后可以重新启动。")
            shutdown()
            return False
        elif mtype in quoted.CARD_TYPES:  # a forwarded card or chat record: waits for the user's words
            dm_quotes.on_card(mid, prefix)
        elif mtype not in (None, "text", "post"):
            send(prefix + f"目前支持文字、图片、文件、语音和转发的卡片（收到的是 {mtype}），这条没有交给前台。")
        else:
            if mtype == "post":
                raw = rules.strip_image_placeholders(raw)
                if not raw:  # pictures only: wait for the words, as with an image message
                    dm_images.on_image(mid, prefix)
                    return True
            body = dm_images.post(mid, raw, prefix) if mtype == "post" else dm_images.with_pending(raw)
            enqueue(dm_quotes.context(body, parent), mid, prefix=prefix)
        return True

    def render(item):
        try:
            c = json.loads((item.get("body") or {}).get("content") or "{}")
        except ValueError:
            return ""
        if item.get("msg_type") == "text":
            return c.get("text") or ""
        if item.get("msg_type") == "post":
            parts = [c.get("title") or ""] + [e.get("text") or "" for para in c.get("content") or [] for e in para or []]
            return "\n".join(x for x in parts if x)
        return ""

    def catch_up_dm(since):
        """Private messages sent while the bridge was down or asleep; looks 30 minutes further back."""
        chat = state.get("p2p_chat_id")
        if not chat or not since:
            return True
        params = {"container_id_type": "chat", "container_id": chat, "start_time": str(int(since) - 30 * 60),
                  "sort_type": "ByCreateTimeAsc", "page_size": 50}
        ok, data, err = common.api("GET", "/open-apis/im/v1/messages", params=params, timeout=60)
        if not ok:
            log(f"catch-up failed: {err}")
            return True
        now_ms = int(time.time() * 1000)
        for item in (data or {}).get("items") or []:
            mid = item.get("message_id")
            if (item.get("sender") or {}).get("id") != USER_OPEN_ID or item.get("deleted") or not accept(mid):
                continue
            created = int(item.get("create_time") or now_ms)
            if now_ms - created > 24 * 3600 * 1000:
                log(f"caught up {mid} but older than 24h: not executed")
                continue
            log(f"caught up {mid}")
            stamp = time.strftime("%H:%M", time.localtime(created / 1000))
            if not handle(mid, item.get("msg_type"), render(item), prefix=f"补收：你 {stamp} 发的这条。",
                          parent=item.get("parent_id")):
                return False
        return True

    def catch_up_all(since):
        if not catch_up_dm(since):
            stop.set()
            return
        if gm:
            try:
                gm.catch_up(int(since * 1000), accept)
            except Exception as exc:
                log(f"group catch-up error: {exc!r}")

    def maintenance():
        """Outbox resend, periodic catch-up, wake-from-sleep detection."""
        last_wall, last_mono = time.time(), time.monotonic()
        last_catch = time.time()
        while not stop.wait(15):
            wall, mono = time.time(), time.monotonic()
            slept = (wall - last_wall) - (mono - last_mono) > 120
            last_wall, last_mono = wall, mono
            try:
                if common.outbox_size() and netcheck.lark_reachable():
                    n = common.flush_outbox()
                    if n:
                        log(f"outbox: resent {n}")
                if slept or wall - last_catch >= CATCHUP_EVERY:
                    if slept:
                        log("woke from sleep: catching up")
                    catch_up_all(last_catch)
                    last_catch = wall
            except Exception as exc:
                log(f"maintenance error: {exc!r}")

    test_injection_enabled = common.setting("ENABLE_TEST_INJECTION", False) is True

    def group_loop():
        while not stop.is_set():
            try:
                poll_injected(test_injection_enabled, accept, group_work.put, log)
                gm.sync()
                gm.tail()
                gm.asks()
            except Exception as exc:
                log(f"group loop error: {exc!r}")
            stop.wait(2)

    def group_worker():
        while not stop.is_set():
            try:
                ev = group_work.get(timeout=1)
            except queue.Empty:
                continue
            try:
                if not gm.handle(ev):
                    log(f"ignored group event in unknown chat (sender_type={ev.get('sender_type')})")
            except Exception as exc:
                log(f"group handle error: {exc!r}")

    if service.reap_recorded_group(CONSUMER_RECORD):
        log("stopped the consumer a crashed bridge left behind")
    log(f"bridge up (pid {os.getpid()}), bus was running: {bus_was_running}, groups: {bool(gm)}")
    if gm:
        try:
            gm.sync(force=True)  # bind live sessions first, or caught-up group messages find no terminal
        except Exception as exc:
            log(f"initial group sync error: {exc!r}")
    catch_up_all(state.get("last_down"))
    threading.Thread(target=maintenance, daemon=True).start()
    if gm:
        threading.Thread(target=group_loop, daemon=True).start()
        threading.Thread(target=group_worker, daemon=True).start()
    while not stop.is_set():
        # An unbounded consume exits on stdin EOF; a bounded one (--timeout) does not, and the loop restarts it.
        with common.open_private_append(HERE / "consumer_stderr.log") as err_fh:
            consumer = subprocess.Popen([CLI, "--profile", PROFILE, "event", "consume", "im.message.receive_v1", "--as", "bot",
                                         "--quiet", "--timeout", "6h"], env=lark_env(), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=err_fh, text=True,
                                        start_new_session=True)
        try:
            service.record_group(CONSUMER_RECORD, consumer.pid)
        except Exception as exc:
            log(f"consumer record failed: {exc!r}")
        log(f"consumer started (pid {consumer.pid})")
        started = time.time()
        for line in consumer.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if stop.is_set():  # shutting down: leave the rest to the next start's catch-up
                break
            mid = ev.get("message_id") or ev.get("id")
            if ev.get("chat_type") == "group":
                if gm and accept(mid):
                    group_work.put(ev)
                elif not gm:
                    log("ignored group event: groups disabled")
                continue
            if ev.get("chat_type") != "p2p" or ev.get("sender_id") != USER_OPEN_ID:
                log(f"ignored event: chat_type={ev.get('chat_type')} sender_type={ev.get('sender_type')}")
                continue
            if ev.get("chat_id") and state.get("p2p_chat_id") != ev.get("chat_id"):
                state["p2p_chat_id"] = ev["chat_id"]
                save_state(state)
            if not accept(mid):
                continue
            if not handle(mid, ev.get("message_type"), (ev.get("content") or "").strip(), parent=ev.get("reply_to")):
                break
        if stop.is_set():
            break
        rc = consumer.wait()
        alive = time.time() - started
        backoff = 10 if alive > 600 else min(backoff * 2, 300)  # quick crash loops would hit the tenant-token 429
        log(f"consumer exited (code {rc}) after {alive:.0f}s; restarting in {backoff}s")
        stop.wait(backoff)
    stop_consumer()
    try:
        CONSUMER_RECORD.unlink()
    except FileNotFoundError:
        pass
    if not bus_was_running:
        subprocess.run([CLI, "--profile", PROFILE, "event", "stop", "--app-id", APP_ID, "--json"], env=lark_env(),
                       capture_output=True, text=True, timeout=30)
    state["last_down"] = int(time.time())
    save_state(state)
    if gm:
        gm.save()
    log("bridge down")


if __name__ == "__main__":
    main()
