"""Front desk of the server bot: private messages to the server's own bot become headless agent turns.

Same design as the Mac front desk (bridge.Runner): one dedicated session, each message one print-mode turn in the
front desk's folder (config.WORKDIR), the final reply sent back as a private message; /status, /cancel and /new act
on it. The engine is switchable like the Mac's (frontdesk_engine.py): Claude Code by default, agy after the owner's
/frontdesk agy; each engine keeps its own session id in state["frontdesk"], so switching back resumes where it left
off and the Claude session is never written by agy. The rules differ only in scope (SYSTEM, SERVER_ROUTER.md): the
server's sessions only, through ask.py, spawn_session.py --host <node> and `server_bridge.py sessions`.

The turns run on one fixed node (config.FRONTDESK_NODE, the gateway node by default), so the front desk's own long jobs stay in one
place. When the leader is another node, the turn goes through the shared-folder relay with server_frontdesk_exec.py
as the payload; the session itself is on the shared /home either way.
"""
import copy
import os
import re
import threading
import time
from pathlib import Path

import common
import frontdesk_engine as fde
import server_relay as relay

HERE = common.HERE
EXEC = HERE / "server_frontdesk_exec.py"
PROGRESS_EVERY = 20 * 60
RECORD = HERE / "frontdesk.process.json"  # identity.py: the running agy turn's pid is the front desk (on its host)


def default_kind() -> str:
    return str(common.setting("FRONTDESK_KIND", "") or "claude")


def agy_binary() -> str:
    return common.agy_path()


def model_of(kind: str) -> tuple:
    """(model id, effort) that engine's turns are started with (empty: the CLI's own default)."""
    if kind == "agy":
        return (common.setting("FRONTDESK_AGY_MODEL", "") or "gemini-4-neon",
                common.setting("FRONTDESK_AGY_EFFORT", "") or "xhigh")
    return common.setting("FRONTDESK_MODEL") or "", common.setting("FRONTDESK_EFFORT") or ""


def workdir() -> Path:
    return Path(common.setting("WORKDIR") or Path.home() / "lark-bridge-frontdesk")

HOSTS_TEXT = "、".join(common.setting("REMOTE_HOSTS") or {}) or "clusters.json 里归这个机器人的主机"
MAC_BOT = str(common.setting("MAC_BOT_NAME") or "") or "Mac 上的机器人"
SYSTEM = (
    "你现在通过 Lark 被用户远程指挥：用户在手机上给服务器上的机器人发私信，每条消息是你的一轮，你这一轮的最终回复"
    "会原样转成 Lark 私信发给用户。要求："
    "1) 回复写给手机看：先给结论，短句，少用宽表格，不贴大段日志；细节写进文件，回复里给路径。"
    "2) 这是无人值守的 print 模式，不能用 AskUserQuestion，也没有人批准权限；需要用户决定的事，在最终回复里直接问，"
    "用户会在 Lark 回复，回复会作为下一轮进来。"
    "3) 长任务（几十分钟以上）先说明计划，用 nohup/setsid 脱管跑，再报告怎么查进度；不要让这一轮阻塞几个小时，"
    "期间用户发来的消息会排队等待。"
    "4) 不打印任何 key 或凭据。"
    f"5) 你是服务器（{HOSTS_TEXT}，见 clusters.json）上的 Lark 前台路由：用户发来的任务不要自己做，按 {HERE / 'SERVER_ROUTER.md'} "
    "派给服务器上对应的会话或新开会话；只有问进度、简单问题和通道本身的事自己答。每轮先读 SERVER_ROUTER.md、同目录的 SERVER_ROUTER.local.md（有就读）、"
    f"登记表 {HERE / 'sessions_registry.txt'}，再运行 `python3 {HERE / 'server_bridge.py'} sessions` 看在线会话。"
    f"6) Mac 上的会话（{MAC_BOT} 管的那些）这里看不到也派不了；用户问到时，请他去私信 {MAC_BOT}。"
    "7) 不要自己改服务器桥的代码，也不要自己重启它（会连这一轮一起打断）；需要时告诉用户。"
)


class FrontDeskDown(RuntimeError):
    pass


def _exec_script(exec_path=None) -> Path:
    if exec_path is not None:
        return Path(exec_path)
    default_exec = common.HERE / "server_frontdesk_exec.py"
    return EXEC if EXEC != default_exec else (HERE / "server_frontdesk_exec.py")


def spawner(transport, node, root=relay.ROOT, log_path=None, exec_path=None):
    """req -> a process object with .stdin, .stdout, .wait(), .kill(): local fixed executor on node, else relay."""
    def spawn(req):
        fde.encode_request(req)  # fail closed on malformed requests before touching transport/process
        cfg_fd_node = str(common.setting("FRONTDESK_NODE") or "")
        nodes = list(getattr(transport, "nodes", None) or (common.setting("SERVER_NODES") or {}))
        if not cfg_fd_node or cfg_fd_node != node or (nodes and node not in nodes):
            return fde.RefusedProcess("frontdesk_node_mismatch", rc=125)
        if node == transport.me:
            ok, why = relay.authorize_local_frontdesk(root, transport, node, req)
            if not ok:
                return fde.RefusedProcess(why or "unauthorized", rc=125)
            errlog = Path(log_path or HERE / "frontdesk_stderr.log")
            return fde.spawn_local_executor(_exec_script(exec_path), errlog)
        if not relay.alive(root, node):
            raise FrontDeskDown(node)
        # the node starts its own deployed server_frontdesk_exec.py (a fixed entrypoint); only the v1 request travels
        fp = relay.FsProcess(
            root, node, poll_every=getattr(transport, "poll_every", relay.POLL),
            spec={"version": 1, "kind": "frontdesk"},
            epoch=getattr(transport, "epoch", None),
            owner_node=getattr(transport, "me", None),
            on_unconfirmed=getattr(transport, "_record_unconfirmed_remote", None),
            on_confirmed=getattr(transport, "_clear_confirmed_remote", None),
        )
        tracker = getattr(transport, "_track_remote_proc", None)
        if callable(tracker):
            tracker(fp)
        return fp
    return spawn


class FrontDesk:
    """One headless turn at a time (bridge.Runner, for the server). state is the leader's shared dict: the session ids
    live in state["frontdesk"] ("session_id" for Claude, "agy_conversation_id" for agy, "frontdesk_kind" the owner's
    choice) so the next leader resumes the same front desk."""

    def __init__(self, state: dict, save, spawn, *, node="", log=common.log, clock=time.time,
                 state_lock=None, save_locked=None):
        self.state, self.save, self.spawn, self.node, self.log, self.clock = state, save, spawn, node, log, clock
        self._state_lock = state_lock if state_lock is not None else threading.RLock()
        self._save_locked_fn = save_locked
        with self._state_lock:
            self.desk = state.setdefault("frontdesk", {"session_id": None, "fresh_next": False})
        self.lock = threading.Lock()
        self.proc, self.started, self.cancelled = None, None, False
        self.preview, self.turn, self.kind = "", None, None  # kind: the engine of the running (or last) turn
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

    def _save_state_locked(self) -> None:
        """Persist state while self._state_lock is held (never called while holding self.lock)."""
        if self._save_locked_fn is not None:
            self._save_locked_fn()
        else:
            self.save()

    def _session_gen_of_locked(self, kind: str) -> int:
        gens = self.desk.get("session_gen")
        if isinstance(gens, dict):
            try:
                return int(gens.get(kind) or 0)
            except (TypeError, ValueError):
                return 0
        return 0

    def _fresh_gen_locked(self) -> int:
        try:
            return int(self.desk.get("fresh_gen") or 0)
        except (TypeError, ValueError):
            return 0

    @property
    def last_text(self):
        return self.turn.last_text if self.turn else ""

    @property
    def last_tool(self):
        return self.turn.last_tool if self.turn else ""

    def current_kind(self) -> str:
        """The engine the next turn uses (a /frontdesk switch during a turn applies to the next one)."""
        with self._state_lock:
            return fde.current_kind(self.desk, default_kind())

    def engine(self, kind: str):
        wd = workdir()
        memory = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(wd)) / "memory"
        model, effort = model_of("agy")
        return fde.engine_for(
            kind,
            claude=dict(binary=str(common.setting("CLAUDE", "claude")), parent_session="", system=SYSTEM,
                        perm_args=list(common.setting("CLAUDE_PERMISSION_ARGS", ["--dangerously-skip-permissions"])),
                        model_args=common.model_args(common.setting("FRONTDESK_MODEL"),
                                                     common.setting("FRONTDESK_EFFORT"))),
            agy=dict(binary=agy_binary(), model=model, effort=effort, system=SYSTEM, workdir=wd, router_dir=HERE,
                     memory_dir=memory, timeout_s=int(common.setting("FRONTDESK_AGY_TIMEOUT", 2 * 3600)),
                     router_md="SERVER_ROUTER.md", sessions_line=fde.SERVER_SESSIONS_LINE))

    def _is_gen_cancelled_locked(self, gen: int) -> bool:
        return self._closed or (gen in self._cancelled_gens) or (self._active_gen != gen)

    def _is_gen_cancelled(self, gen: int) -> bool:
        with self.lock:
            return self._is_gen_cancelled_locked(gen)

    def status(self, queued: int) -> str:
        with self.lock:
            busy = bool(self.proc or self._launching)
            started = self.started
            cur_kind = self.kind
            preview = self.preview
            last_tool = self.last_tool
            last_text = self.last_text
        with self._state_lock:
            nxt = fde.current_kind(self.desk, default_kind())
            sid = fde.session_of(self.desk, nxt)
        if not busy:
            return (f"空闲（前台在 {self.node}，{fde.LABEL[nxt]}）。排队 {queued} 条。"
                    f"会话：{sid or '（下一条开新会话）'}")
        mins = (self.clock() - (started or self.clock())) / 60
        cur_kind = cur_kind or nxt
        switch = f"（这一轮做完后换成 {fde.LABEL[nxt]}）" if nxt != cur_kind else ""
        return (f"正在处理（{mins:.0f} 分钟，在 {self.node}，{fde.LABEL[cur_kind]}{switch}）：{common.redact(preview)}\n"
                f"最近动作：{common.redact(last_tool) or '—'}\n最近说的：{common.redact(last_text)[-300:] or '—'}\n排队 {queued} 条。")

    def busy(self) -> str:
        with self.lock:
            return self.preview if (self.proc or self._launching) else ""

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
        """Irreversibly close turn admission and invalidate/cancel any launching or running turn."""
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

    def stop_and_join(self, timeout: float = 10.0) -> bool:
        """Close admission, cancel any active/launching turn, wait until idle, join tracked escalation
        threads within one monotonic deadline, and return True only when all frontdesk resources are confirmed stopped."""
        eff = 10.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + eff
        self.close()
        idle = self._idle_ev.wait(timeout=max(0.0, deadline - time.monotonic()))
        with self.lock:
            esc_threads = list(self._escalate_threads)
        cur = threading.current_thread()
        esc_ok = True
        still_alive = []
        for th in esc_threads:
            if th is not cur and th.ident is not None and th.is_alive():
                th.join(timeout=max(0.0, deadline - time.monotonic()))
                if th.is_alive():
                    esc_ok = False
                    still_alive.append(th)
        with self.lock:
            self._escalate_threads = [
                th for th in self._escalate_threads
                if th.is_alive() or th in still_alive
            ]
            if not idle or not esc_ok:
                self._last_cleanup_ok = False
            return bool(idle and esc_ok and self._last_cleanup_ok and self.proc is None and self._active_gen is None)

    def new(self) -> str:
        """The current engine's next turn starts a new session; the other engine's session is kept. -> that engine."""
        with self._state_lock:
            kind = fde.current_kind(self.desk, default_kind())
            self.desk[fde.STATE_KEY[kind]] = None
            self.desk["fresh_next"] = True
            gens = self.desk.get("session_gen")
            if not isinstance(gens, dict):
                gens = {}
                self.desk["session_gen"] = gens
            gens[kind] = self._session_gen_of_locked(kind) + 1
            self.desk["fresh_gen"] = self._fresh_gen_locked() + 1
            self._save_state_locked()
            return kind

    def switch(self, arg: str, busy: bool) -> tuple:
        """/frontdesk [claude|agy] (owner only, checked by the caller) -> (reply, new kind or None)."""
        is_busy = bool(busy) or bool(self.busy())
        with self._state_lock:
            reply, new = fde.switch_text(self.desk, arg, busy=is_busy, default=default_kind())
            if new:
                self.desk["frontdesk_kind"] = new
                self._save_state_locked()
        if new:
            self.log(f"server front desk: engine -> {new} (from the owner)")
        return reply, new

    def request(self, text: str) -> dict:
        with self._state_lock:
            kind = fde.current_kind(self.desk, default_kind())
            snap = dict(self.desk)
        return self.engine(kind).build_request(text, snap)

    def command(self, text: str) -> list:
        with self._state_lock:
            kind = fde.current_kind(self.desk, default_kind())
            snap = dict(self.desk)
        return self.engine(kind).command(text, snap)

    def run(self, text: str, _retried: bool = False) -> str:
        with self._state_lock:
            kind = fde.current_kind(self.desk, default_kind())  # frozen for this entire turn (including one agy retry)
            desk_snap = dict(self.desk)
            start_sgen = self._session_gen_of_locked(kind)
            start_fgen = self._fresh_gen_locked()
        with self.lock:
            if self._closed:
                self.cancelled = True
                return "已取消当前任务。"
            self._turn_gen += 1
            gen = self._turn_gen
            self._active_gen = gen
            self._launching = True
            self.cancelled = False
            self.preview = common.redact(text)[:80]
            self.started = self.clock()
            self._idle_ev.clear()
            self.kind = kind

        try:
            max_attempts = 1 if _retried else 2
            if self._is_gen_cancelled(gen):
                return "已取消当前任务。"
            eng = self.engine(kind)
            key = fde.STATE_KEY[kind]
            was_fresh = bool(desk_snap.get("fresh_next"))
            resume_id = None if was_fresh else desk_snap.get(key)
            req = eng.build_request(text, desk_snap)
            payload = fde.encode_request(req)
            fresh_cleared = False

            for attempt in range(max_attempts):
                if self._is_gen_cancelled(gen):
                    return "已取消当前任务。"
                with self.lock:
                    self._launching = True
                turn = fde.Turn(resume=resume_id)
                if self._is_gen_cancelled(gen):
                    return "已取消当前任务。"

                proc = None
                pgid = None
                stderr_thread = None
                stderr_stop = None
                err_tail_box = None
                stdin_thread = None
                write_err_box = []
                bad = None
                rc = None
                normal_exit = False
                saw_engine_event = False
                done_ev = threading.Event()
                try:
                    try:
                        proc = self.spawn(copy.deepcopy(req))
                    except FrontDeskDown as exc:
                        if self._is_gen_cancelled(gen):
                            return "已取消当前任务。"
                        return (f"前台所在的 {exc} 现在没有响应（它的本机进程不在了），这条没有处理。"
                                "等它恢复后请再发一次；会话群不受影响。")
                    pgid = getattr(proc, "_managed_pgid", None)
                    if pgid is None:
                        pgid = fde.managed_pgid(proc)
                    stderr_thread = getattr(proc, "_stderr_thread", None)
                    stderr_stop = getattr(proc, "_stderr_stop", None)
                    err_tail_box = getattr(proc, "_stderr_tail_box", None)
                    with self.lock:
                        if self._is_gen_cancelled_locked(gen):
                            return "已取消当前任务。"
                        self.proc, self._proc_pgid, self._proc_done = proc, pgid, done_ev
                        self._launching = False
                        self.started = self.clock()
                        self.preview, self.turn, self.kind = common.redact(text)[:80], turn, kind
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
                            with self._state_lock:
                                if self._fresh_gen_locked() == start_fgen and self.desk.get("fresh_next"):
                                    self.desk["fresh_next"] = False
                                    self._save_state_locked()
                            fresh_cleared = True
                        with self.lock:
                            eng.on_event(ev, turn)
                        if turn.session_id:
                            updated_sid = False
                            with self._state_lock:
                                if (self._session_gen_of_locked(kind) == start_sgen
                                        and turn.session_id != self.desk.get(key)):
                                    self.desk[key] = turn.session_id
                                    self._save_state_locked()
                                    updated_sid = True
                            if updated_sid:
                                self.log(f"server front desk: {kind} session -> {turn.session_id}")
                    if not self._is_gen_cancelled(gen):
                        rc = proc.wait()
                        normal_exit = True
                finally:
                    cancelled = self._is_gen_cancelled(gen)
                    if proc is not None:
                        with self.lock:
                            esc_threads = list(self._escalate_threads)
                            self._escalate_threads = []
                        try:
                            turn_cleanup_ok = fde.cleanup_frontdesk_turn(
                                proc, stderr_thread, None, RECORD,
                                pgid=pgid, err_stop=stderr_stop,
                                force_kill=cancelled or not normal_exit,
                                stdin_thread=stdin_thread,
                                escalate_threads=esc_threads,
                                done_ev=done_ev,
                            )
                        except Exception:
                            turn_cleanup_ok = False
                        finally:
                            if stderr_stop is not None:
                                stderr_stop.set()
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
                    not saw_engine_event and (rc == 125 or bool(write_err_box))
                )
                if was_fresh and not fresh_cleared and not rejected_before_launch:
                    with self._state_lock:
                        if self._fresh_gen_locked() == start_fgen and self.desk.get("fresh_next"):
                            self.desk["fresh_next"] = False
                            self._save_state_locked()
                    fresh_cleared = True
                if not bad and write_err_box:
                    bad = write_err_box[0]
                if (attempt == 0 and not _retried and not bad and not write_err_box
                        and getattr(eng, "retry_once", None) and eng.retry_once(turn)):
                    if self._is_gen_cancelled(gen):
                        return "已取消当前任务。"
                    self.log(f"server front desk: {kind} conversation did not start; retrying once")
                    continue
                err_tail = f"（{bad}）" if bad else (err_tail_box[-1] if (turn.result is None and err_tail_box) else "")
                reply, line = eng.outcome(turn, rc, err_tail)
                self.log(f"server front desk: {common.redact(line)}")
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
