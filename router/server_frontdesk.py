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
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import common
import envpolicy
import frontdesk_engine as fde
import remote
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


def spawner(transport, node, root=relay.ROOT, log_path=None):
    """argv, cwd -> a process object with .stdout (bytes lines), .wait(), .kill(): local on node, else the relay."""
    def spawn(argv, cwd):
        if node == transport.me:
            err = open(log_path or HERE / "frontdesk_stderr.log", "a")
            try:
                Path(cwd).mkdir(mode=0o700, parents=True, exist_ok=True)
                proc = subprocess.Popen(argv, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=err, env=envpolicy.clean_env(), start_new_session=True)
            finally:
                err.close()
            proc.kill = lambda p=proc: _killpg(p)
            return proc
        if not relay.alive(root, node):
            raise FrontDeskDown(node)
        # the node starts its own deployed server_frontdesk_exec.py (a fixed entrypoint); only the request travels
        proc = relay.FsProcess(root, node, poll_every=transport.poll_every, spec={"kind": "frontdesk"},
                               epoch=getattr(transport, "epoch", None))
        hello = json.dumps({"op": "hello", "mode": "frontdesk_turn", "argv": argv, "cwd": str(cwd)}) + "\n"
        proc.stdin.write(hello.encode())
        proc.stdin.close()
        return proc
    return spawn


def _killpg(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass


class FrontDesk:
    """One headless turn at a time (bridge.Runner, for the server). state is the leader's shared dict: the session ids
    live in state["frontdesk"] ("session_id" for Claude, "agy_conversation_id" for agy, "frontdesk_kind" the owner's
    choice) so the next leader resumes the same front desk."""

    def __init__(self, state: dict, save, spawn, *, node="", log=common.log, clock=time.time):
        self.state, self.save, self.spawn, self.node, self.log, self.clock = state, save, spawn, node, log, clock
        self.desk = state.setdefault("frontdesk", {"session_id": None, "fresh_next": False})
        self.lock = threading.Lock()
        self.proc, self.started, self.cancelled = None, None, False
        self.preview, self.turn, self.kind = "", None, None  # kind: the engine of the running (or last) turn

    @property
    def last_text(self):
        return self.turn.last_text if self.turn else ""

    @property
    def last_tool(self):
        return self.turn.last_tool if self.turn else ""

    def current_kind(self) -> str:
        """The engine the next turn uses (a /frontdesk switch during a turn applies to the next one)."""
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

    def status(self, queued: int) -> str:
        with self.lock:
            if not self.proc:
                kind = self.current_kind()
                return (f"空闲（前台在 {self.node}，{fde.LABEL[kind]}）。排队 {queued} 条。"
                        f"会话：{fde.session_of(self.desk, kind) or '（下一条开新会话）'}")
            mins = (self.clock() - self.started) / 60
            nxt = self.current_kind()
            switch = f"（这一轮做完后换成 {fde.LABEL[nxt]}）" if nxt != self.kind else ""
            return (f"正在处理（{mins:.0f} 分钟，在 {self.node}，{fde.LABEL[self.kind]}{switch}）：{self.preview}\n"
                    f"最近动作：{self.last_tool or '—'}\n最近说的：{self.last_text[-300:] or '—'}\n排队 {queued} 条。")

    def busy(self) -> str:
        with self.lock:
            return self.preview if self.proc else ""

    def cancel(self) -> bool:
        with self.lock:
            if not self.proc:
                return False
            self.cancelled = True
            self.proc.kill()
            return True

    def new(self) -> str:
        """The current engine's next turn starts a new session; the other engine's session is kept. -> that engine."""
        kind = self.current_kind()
        self.desk[fde.STATE_KEY[kind]] = None
        self.desk["fresh_next"] = True
        self.save()
        return kind

    def switch(self, arg: str, busy: bool) -> tuple:
        """/frontdesk [claude|agy] (owner only, checked by the caller) -> (reply, new kind or None)."""
        reply, new = fde.switch_text(self.desk, arg, busy=busy or bool(self.busy()), default=default_kind())
        if new:
            self.desk["frontdesk_kind"] = new
            self.save()
            self.log(f"server front desk: engine -> {new} (from the owner)")
        return reply, new

    def command(self, text: str) -> list:
        return self.engine(self.current_kind()).command(text, self.desk)

    def run(self, text: str, _retried: bool = False) -> str:
        kind = self.current_kind()  # read once: a switch during this turn applies to the next one
        eng = self.engine(kind)
        key = fde.STATE_KEY[kind]
        prompt = eng.prepare(self.desk, text)  # agy: writes the rules file into the (shared) front desk folder
        cmd = eng.command(prompt, self.desk)
        turn = fde.Turn(resume=self.desk.get(key))
        self.desk["fresh_next"] = False
        try:
            proc = self.spawn(cmd, workdir())
        except FrontDeskDown as exc:
            return (f"前台所在的 {exc} 现在没有响应（它的本机进程不在了），这条没有处理。"
                    "等它恢复后请再发一次；会话群不受影响。")
        with self.lock:
            self.proc, self.started, self.cancelled = proc, self.clock(), False
            self.preview, self.turn, self.kind = text[:80], turn, kind
        local_agy = kind != "claude" and isinstance(proc, subprocess.Popen)
        if local_agy:  # through the relay the exec entrypoint writes this record on the node itself
            common.write_json(RECORD, {"pid": proc.pid, "kind": kind, "cwd": str(workdir()), "comm": "agy",
                                       "host": socket.gethostname(), "session": turn.resume})
        bad = None
        try:
            for raw in iter(proc.stdout.readline, b""):
                ev = fde.parse_line(raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)
                if ev is None:
                    continue
                if ev.get("type") == "bridge_error":
                    bad = ev.get("code")
                    continue
                with self.lock:
                    eng.on_event(ev, turn)
                if turn.session_id and turn.session_id != self.desk.get(key):
                    self.desk[key] = turn.session_id
                    self.save()
                    self.log(f"server front desk: {kind} session -> {turn.session_id}")
            rc = proc.wait()
        finally:
            with self.lock:
                self.proc = None
                cancelled = self.cancelled
            if local_agy:
                try:
                    RECORD.unlink()
                except OSError:
                    pass
        if cancelled:
            return "已取消当前任务。"
        if not _retried and getattr(eng, "retry_once", None) and eng.retry_once(turn):
            self.log(f"server front desk: {kind} conversation did not start; retrying once")
            return self.run(text, _retried=True)
        reply, line = eng.outcome(turn, rc, f"（{bad}）" if bad else "")
        self.log(f"server front desk: {line}")
        return reply
