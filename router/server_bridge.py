#!/usr/bin/env python3
"""Server bridge: one process per login node of the server cluster (clusters.json, reach.server: local).

  server_bridge.py run --node NODE         the node process (its own herdr tab, a restart loop around it)
  server_bridge.py status                  nodes, heartbeats, leader (prints no secrets)
  server_bridge.py sessions                the server sessions the leader sees (for the front desk)
  server_bridge.py whoami                  this machine's node label (empty when it is not one of them)
  server_bridge.py render-config --app-id cli_x [--bot-name N]   the server's config.py (deploy step)

Every node holds its node lock, writes a heartbeat, stops any lark-cli event bus of its own while it does not lead,
and serves the agent connections the leader opens to it (server_relay.Relay). The node that wins the leader lock
connects to Lark as the server's own bot (never the Mac's: one app with two long connections gets each event
delivered to only one of them) and runs the group rules (groups.GroupManager) for the sessions of every node, through
remote_backend exactly as the Mac does for remote hosts, with server_relay in place of ssh.

Runs from its own deployed copy (~/.local/share/lark-bridge-server/router/ with the config.py render-config writes),
so groups.json and the other state files of the server live there, shared by the nodes, written by the leader only.
Step 1 (this file): locks, heartbeats, relay, leader election and the event loop. Step 2: the front desk for private
messages, pairing (the owner's open_id under the new app), deploy and keep-alive.
"""
import argparse
import codecs
import contextlib
import errno
import fcntl
import inspect
import io
import json
import os
import queue
import re
import selectors
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import access_gate  # noqa: E402
import common  # noqa: E402
import config  # noqa: E402
import frontdesk_engine as fde  # noqa: E402
import quoted  # noqa: E402
import remote  # noqa: E402
import remote_agent  # noqa: E402
import server_frontdesk_exec as sfx  # noqa: E402
import server_pairing  # noqa: E402
import server_relay as relay  # noqa: E402
from herdr_adapter import AdapterError  # noqa: E402

ROOT = relay.ROOT
STATE = HERE / "server_state.json"
SESSIONS = HERE / "server_sessions.json"   # what the leader sees, for the front desk (`server_bridge.py sessions`)
LEADERSHIP_FENCE_LOCK = "leadership-fence.lock"
STATE_MAX_BYTES = 16 * 1024 * 1024
HEARTBEAT_EVERY = 10
LEADER_POLL = 5
QUIESCE_TIMEOUT = 10.0
BUS_GIVE_UP = 600     # a node that went silent while its bus ran: after this long, assume the bus died with it
CATCHUP_EVERY = 5 * 60
PROGRESS_EVERY = 20 * 60
FS_GIVE_UP = 60       # the shared folder unreadable this long: step down (another node may be leading by now)
_APP_ID = re.compile(r"^cli_[A-Za-z0-9]{8,40}$")
_HOSTNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,62}$")
_NODE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class LeadershipLost(RuntimeError):
    """Raised when a fenced state write discovers this leader no longer owns the active epoch."""


class OwnerStateError(RuntimeError):
    """Raised when server-owner.json is unsafe, corrupt, or unreadable during leader initialization."""


class StateLoadError(RuntimeError):
    """Raised when an authoritative shared state snapshot is unsafe or corrupt during leader claim."""


@contextlib.contextmanager
def fence_lock(root):
    """Process-local mutex plus blocking cross-process flock on <root>/leadership-fence.lock."""
    root_p = Path(root)
    relay.private_dir(root_p)
    lock_path = root_p / LEADERSHIP_FENCE_LOCK
    with sfx.secure_file_lock(lock_path, shared=False, check_parent_private=True, create_parent=False):
        yield lock_path


class WorkerRegistry:
    """Tracked worker thread registry: rejects new spawns after closure and never holds its lock across join()."""

    def __init__(self):
        self._lock = threading.Lock()
        self._closed = False
        self._gen = 0
        self._threads = []

    def is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def generation(self) -> int:
        with self._lock:
            return self._gen

    def spawn(self, target, *, args=(), kwargs=None, name=None, daemon=True):
        with self._lock:
            if self._closed:
                return None
            self._threads = [t for t in self._threads if t.is_alive()]
            t = threading.Thread(target=target, args=args, kwargs=kwargs or {}, name=name, daemon=daemon)
            self._threads.append(t)
            t.start()
            return t

    def close(self) -> list:
        with self._lock:
            self._closed = True
            self._gen += 1
            return list(self._threads)

    def join_threads(self, threads, *, timeout=None) -> bool:
        cur = threading.current_thread()
        deadline = None if timeout is None else time.monotonic() + max(0.0, float(timeout))
        for t in threads:
            if t is cur or t.ident is None or not t.is_alive():
                continue
            if deadline is None:
                t.join()
            else:
                rem = max(0.0, deadline - time.monotonic())
                t.join(timeout=rem)
        return all(not t.is_alive() for t in threads if t is not cur and t.ident is not None)


def _call_bounded(fn, *args, timeout: float, **kwargs):
    """Call `fn(*args, timeout=timeout, **kwargs)` if `fn` accepts a `timeout` keyword (or `**kwargs`),
    otherwise call `fn(*args, **kwargs)` without masking internal TypeErrors."""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        accepts_timeout = (
            "timeout" in params
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        )
    except (TypeError, ValueError):
        accepts_timeout = False
    if accepts_timeout:
        return fn(*args, timeout=timeout, **kwargs)
    return fn(*args, **kwargs)


def _iter_consumer_lines(stream, stop_ev: threading.Event, poll_s: float = 0.02):
    """Yield text lines from consumer stdout without blocking indefinitely once `stop_ev` is set.
    Uses non-blocking os.read + selectors on real non-regular OS pipes with incremental UTF-8 +
    CR/LF/CRLF decoding and strict LF framing (preserving Unicode separators inside JSON strings),
    propagates real FD errors when not stopping, and preserves plain iterable compatibility for
    no-FD unit-test streams and regular files."""
    if stream is None:
        return
    has_fd = False
    fd = None
    fileno_fn = getattr(stream, "fileno", None)
    if callable(fileno_fn):
        try:
            fd = fileno_fn()
        except (AttributeError, io.UnsupportedOperation):
            has_fd = False
            fd = None
        except (OSError, ValueError):
            if stop_ev.is_set():
                return
            raise
        else:
            if isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0:
                has_fd = True
            else:
                if stop_ev.is_set():
                    return
                raise OSError(errno.EBADF, f"invalid consumer stdout fd: {fd!r}")
    if has_fd:
        try:
            is_reg = stat.S_ISREG(os.fstat(fd).st_mode)
        except OSError:
            if stop_ev.is_set():
                return
            raise
        if not is_reg:
            sel = None
            try:
                os.set_blocking(fd, False)
                sel = selectors.DefaultSelector()
                sel.register(fd, selectors.EVENT_READ)
            except (OSError, ValueError, KeyError):
                if sel is not None:
                    try:
                        sel.close()
                    except Exception:
                        pass
                if stop_ev.is_set():
                    return
                raise
            decoder = io.IncrementalNewlineDecoder(
                codecs.getincrementaldecoder("utf-8")("replace"),
                translate=True,
            )
            buf = ""
            try:
                while not stop_ev.is_set():
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        while not stop_ev.is_set():
                            try:
                                events = sel.select(timeout=poll_s)
                            except InterruptedError:
                                continue
                            except (OSError, ValueError):
                                if stop_ev.is_set():
                                    return
                                raise
                            if events:
                                break
                        continue
                    except InterruptedError:
                        continue
                    except OSError:
                        if stop_ev.is_set():
                            return
                        raise
                    if not chunk:
                        tail = decoder.decode(b"", final=True)
                        if tail:
                            buf += tail
                        while True:
                            nl = buf.find("\n")
                            if nl < 0:
                                break
                            line = buf[:nl + 1]
                            buf = buf[nl + 1:]
                            if stop_ev.is_set():
                                return
                            yield line
                        if buf:
                            if stop_ev.is_set():
                                return
                            yield buf
                        return
                    buf += decoder.decode(chunk, final=False)
                    while True:
                        nl = buf.find("\n")
                        if nl < 0:
                            break
                        line = buf[:nl + 1]
                        buf = buf[nl + 1:]
                        if stop_ev.is_set():
                            return
                        yield line
            finally:
                if sel is not None:
                    try:
                        sel.close()
                    except Exception:
                        pass
            return
    for line in stream:
        if stop_ev.is_set():
            return
        yield line


def _wait_consumer_interruptible(proc, stop_ev: threading.Event, poll_s: float = 0.02):
    """Wait for a consumer process to exit after stdout EOF while remaining interruptible by `stop_ev`.
    Returns the child exit code when it exits on its own, or None if interrupted by `stop_ev`."""
    if isinstance(proc, subprocess.Popen):
        while not stop_ev.is_set():
            try:
                return proc.wait(timeout=poll_s)
            except subprocess.TimeoutExpired:
                continue
        return None
    wait_fn = getattr(proc, "wait", None)
    if callable(wait_fn):
        try:
            sig = inspect.signature(wait_fn)
            params = sig.parameters
            accepts_timeout = (
                "timeout" in params
                or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            )
        except (TypeError, ValueError):
            accepts_timeout = False
        if accepts_timeout:
            while not stop_ev.is_set():
                try:
                    return wait_fn(timeout=poll_s)
                except subprocess.TimeoutExpired:
                    continue
            return None
        return wait_fn()
    poll_fn = getattr(proc, "poll", None)
    return poll_fn() if callable(poll_fn) else None


def _read_authoritative_snapshot(path: Path):
    """Securely read an authoritative JSON state snapshot. Returns (status, dict_or_None, reason).
    Missing file -> ('missing', {}, ''); unsafe/corrupt/non-object -> fail closed."""
    st, obj, reason = sfx.secure_read_json(
        Path(path),
        max_bytes=STATE_MAX_BYTES,
        max_depth=32,
        require_mode=None,
        check_parent_private=False,
    )
    if st == "missing":
        return "missing", {}, ""
    if st != "ok":
        return st, None, reason
    if not isinstance(obj, dict):
        return "invalid", None, "not_object"
    return "ok", obj, ""


def _write_leader_record_under_fence(root: Path, rec: dict) -> None:
    payload = (json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    sfx.secure_write_atomic(Path(root) / "leader.json", payload, mode=0o600, check_parent_private=True)


def _call_build(build_fn, transport, stop, log, owner, *, auto_start=False, commit_writer=None, defer_load=True):
    """Invoke `build_fn`, forwarding optional lifecycle kwargs only when the callable accepts them."""
    extra = {"auto_start": auto_start, "commit_writer": commit_writer, "defer_load": defer_load}
    try:
        sig = inspect.signature(build_fn)
    except (TypeError, ValueError):
        return build_fn(transport, stop, log, owner)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return build_fn(transport, stop, log, owner, **extra)
    accepted = {k: v for k, v in extra.items() if k in params}
    return build_fn(transport, stop, log, owner, **accepted)


# ------------------------------------------------------------------ locks
class Lock:
    """flock on the shared /home (works across the nodes on a shared file system that supports it: check yours)."""

    def __init__(self, path: Path):
        self.path, self.fd = Path(path), None

    def try_acquire(self) -> bool:
        if self.fd is not None:
            return True
        relay.private_dir(self.path.parent)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


def node_lock(root, node):
    return Lock(relay.node_dir(root, node) / "node.lock")


def leader_lock(root):
    return Lock(Path(root) / "leader.lock")


# ------------------------------------------------------------------ the node's own lark-cli event bus
def bus_pid_file(cfg_dir=None, app_id=None) -> Path:
    return Path(cfg_dir or common.setting("LARK_CONFIG_DIR")) / "events" / (app_id or common.setting("APP_ID")) / "bus.pid"


def bus_state(cfg_dir=None, app_id=None, proc="/proc") -> str:
    """"running" when this node's bus pid file names a live lark-cli process, else "stopped"."""
    try:
        pid = int(bus_pid_file(cfg_dir, app_id).read_text().split()[0])  # lark-cli 1.0.69: "<pid>\n<started at>"
        with open(f"{proc}/{pid}/cmdline", "rb") as f:
            return "running" if b"lark" in f.read() else "stopped"
    except (OSError, ValueError, IndexError):
        return "stopped"


def stop_bus(run=subprocess.run, log=common.log, timeout=None) -> bool:
    """Stop this node's bus for the server bot. --force: lark-cli keeps a bus running after its consumers are gone
    ("orphan bus", `event status --help`, 1.0.69), and it refuses or times out without it; this node's own consumer
    is always stopped first, and a node that does not lead never has one."""
    cfg = Path(common.setting("LARK_CONFIG_DIR"))
    if not (cfg / "config.json").exists():
        return True  # never configured on this node: nothing can be running
    if timeout is None:
        eff_timeout = QUIESCE_TIMEOUT
    else:
        eff_timeout = max(0.0, float(timeout))
        if eff_timeout <= 0.0:
            log("server: event stop skipped (shutdown deadline exhausted)")
            return False
    try:
        res = run([common.CLI, "--profile", common.PROFILE, "event", "stop", "--app-id", common.setting("APP_ID"),
                   "--force", "--json"], env=common.lark_env(), capture_output=True, text=True, timeout=eff_timeout)
        return res.returncode == 0
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"server: event stop failed: {type(exc).__name__}")
        return False


def others_quiet(root, me, nodes, now=None, give_up=BUS_GIVE_UP, stale=relay.STALE):
    """-> (quiet, waiting_for): may this node open the Lark connection? Not while another node's bus may run."""
    now = time.time() if now is None else now
    waiting = []
    for node in nodes:
        if node == me:
            continue
        hb = relay.read_heartbeat(root, node) or {}
        at = hb.get("at") if isinstance(hb.get("at"), (int, float)) else None
        fresh = at is not None and now - at < stale
        if fresh and hb.get("bus") != "stopped":
            waiting.append(node)
        elif not fresh and hb.get("bus") == "running" and at is not None and now - at < give_up:
            waiting.append(node)  # went silent while its bus ran: give it time to come back and stop it
    return not waiting, waiting


def ensure_profile(home=None, run=subprocess.run, log=common.log) -> str:
    """This node's lark-cli profile for the server bot, made from server-app.json. The secret goes to lark-cli on
    stdin only and nothing it prints is kept. -> "" when ready, else a short reason."""
    cfg_dir = Path(common.setting("LARK_CONFIG_DIR"))
    app_id = common.setting("APP_ID")
    cfg = common.read_json(cfg_dir / "config.json", {}) or {}
    if any(a.get("name") == common.PROFILE and a.get("appId") == app_id for a in cfg.get("apps") or []):
        return ""
    cred, why = remote_agent.load_credentials(str(home or Path.home()), "server")
    if why:
        return why
    if cred["app_id"] != app_id:
        return "server_app_mismatch"
    relay.private_dir(cfg_dir)
    try:
        res = run([common.CLI, "config", "init", "--app-id", app_id, "--app-secret-stdin", "--brand",
                   cred.get("brand") or "lark", "--name", common.PROFILE], input=cred["app_secret"] + "\n",
                  env=common.lark_env(), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return "lark_cli_init:" + type(exc).__name__
    finally:
        cred = None
    if res.returncode != 0:
        log(f"server: lark-cli config init failed (exit {res.returncode})")
        return f"lark_cli_init:exit{res.returncode}"
    return ""


# ------------------------------------------------------------------ the groups side, on the server
class NullAdapter:
    """No local herdr on the server side of the Composite: every session is a node's, through RemoteAdapter."""

    def list_agents(self):
        return []

    def bind(self, pane_id):
        raise AdapterError("not_expected_claude_agent")

    def _none(self, *a, **k):
        raise AdapterError("not_supported_here")

    status = read = prompt = send_keys = relaunch = type_text = resume_session = _none

    def read_for_trust(self, *a, **k):
        return None

    def argv_of(self, pid):
        return None

    def native_info(self, kind, pid, cwd=None):
        return None


CLUSTERS_AGREE_WAIT = 180  # s the leader waits for every live node's clusters.json hash to match its own


# ------------------------------------------------------------------ access-gate approvals for hosts outside this cluster
# The server side reaches other clusters only from its gateway node, with the person's own sign-in for the site's ssh
# access control there (access_gate.py, config.ACCESS_GATE). A refusal stops that host's link (remote.HostLink); the
# bot DMs the person the line as printed; the person's reply 「好了」 (or /approved) bumps this counter and each waiting
# link tries exactly once more. Nothing here starts an approval by itself: /renew runs the configured renew
# command once, only when the person asks for it.
APPROVED_WORDS = ("好了", "好了。", "批准了", "已批准", "/approved")


def approval_token(root=None) -> str:
    """The links' "whoami" on this side: a counter the person's reply bumps (no access-gate call at all)."""
    info = relay.read_json(Path(root or ROOT) / "approved.json") or {}
    return f"n{int(info.get('n') or 0)}"


def bump_approval(root=None) -> str:
    """The person replied 「好了」: lift every gateway pause and let each waiting link try once more."""
    root = Path(root or ROOT)
    for node in gateway_nodes():
        relay.Gate(root, node).clear()
    path = root / "approved.json"
    relay.private_dir(path.parent)
    n = int((relay.read_json(path) or {}).get("n") or 0) + 1
    relay.write_atomic(path, json.dumps({"n": n, "at": time.time()}).encode())
    return f"n{n}"


def gateway_nodes() -> list:
    return sorted(set(clusters.safe_gateways().values()))


def hosts_behind(node) -> list:
    gw = clusters.safe_gateways()
    return [lb for lb, t in clusters.safe_hosts("server").items() if gw.get(t) == node]


def paused_gateways(root=None) -> list:
    return [n for n in gateway_nodes() if relay.Gate(Path(root or ROOT), n).paused()]


def _gateway_name() -> str:
    return "、".join(sorted(set(clusters.safe_gateways().values()))) or "网关节点"


def server_notices() -> dict:
    """How the server bot words a gateway pause ({host}: the hosts behind it). The line the access gate printed
    follows the notice verbatim (gate_notice_text). config.ACCESS_GATE "server_notices" may word each kind ({gw}: the
    gateway node, {again}: the one-retry promise, {host})."""
    gw, g = _gateway_name(), access_gate.name()
    again = "批准后回我「好了」，我再试一次（只试这一次，不会自己重试）。"
    base = {
        "renew_required": f"⚠️ {gw} 上的{g}要求重新批准，{{host}} 暂时连不上，会话本身不受影响。"
                     f"回我 /renew，我在 {gw} 上发起一次续期，把批准链接原样发给你；{again}",
        "approval_required": f"⚠️ {g}需要你批准，{{host}} 暂时连不上。{again}",
        "confirmation_required": f"⚠️ {g}扣下了一个要你确认的操作，{{host}} 暂时连不上。{again}",
        "signed_out": f"⚠️ {gw} 上的{g}登录过期，{{host}} 暂时连不上。需要在电脑上 ssh {gw} 重新登录它；"
                         f"之后回我「好了」。",
        "client_outdated": f"⚠️ {gw} 上的{g}版本太旧，{{host}} 暂时连不上。需要在电脑上 ssh {gw} 更新它；之后回我「好了」。",
        "blocked": f"⛔ {g}报告账号或设备被冻结，已停止连接 {{host}}。请联系权限管理员；处理好后回我「好了」。",
        "no_access": f"⛔ {g}说你没有 {{host}} 的权限，已停止连接。拿到权限后回我「好了」。",
        "refused": f"⚠️ {g}拒绝了从 {gw} 连接 {{host}}。处理好后回我「好了」，我再试一次。",
    }
    out = {k: access_gate.notice("server_notices", k, v).replace("{gw}", gw).replace("{again}", again)
           for k, v in base.items()}
    out["disconnected"] = "⚠️ {host} 暂时失联，正在自动重连。"
    return out


def gate_notice_text(node, kind, line) -> str:
    notices = server_notices()
    text = notices.get(kind, notices["refused"]).format(host="、".join(hosts_behind(node)) or node, line="")
    return f"【{node} 网关】{text}" + (f"\n{access_gate.name()}原话：\n{line}" if line else "")


def build_groups(transport, stop, log=common.log, owner=None, *, auto_start: bool = True,
                 commit_writer=None, defer_load: bool = False):
    import cards
    import group_style
    import groups
    import remote_backend
    import testdirs
    hosts = dict(common.setting("REMOTE_HOSTS") or {})
    outside = {lb for lb in clusters.safe_hosts_external() if lb in hosts}
    if outside:  # one owner per host: only while every live node reads the same clusters.json
        off = relay.clusters_agree(transport.root, transport.nodes)
        deadline = time.time() + CLUSTERS_AGREE_WAIT
        while off and time.time() < deadline and not stop.is_set():
            stop.wait(10)
            off = relay.clusters_agree(transport.root, transport.nodes)
        if off:
            log(f"server: clusters.json differs on {', '.join(off)}: not owning {', '.join(sorted(outside))}")
            for lb in outside:
                hosts.pop(lb, None)
            outside = set()
    gateways = clusters.safe_gateways()

    def link(label, target, on_event, lg):
        # no access-gate call from here: "whoami" is the person's reply counter, and never a timed renewal retry
        gate = relay.gate_for(transport.root, gateways, target) if label in outside else None
        return remote.HostLink(label, target, on_event, lg, popen=transport.popen, whoami=approval_token,
                               renew_retry=None, gate=gate)
    owner = owner if owner is not None else (common.setting("USER_OPEN_ID") or "")
    backend = remote_backend.RemoteBackend(
        hosts, owner=owner, log=log, link_factory=link, run=transport.run,
        notices=server_notices(), fetch_here=outside,
        commit_writer=commit_writer, initial_state={} if defer_load else None,
    )
    if auto_start:
        backend.start(stop)
    adapter = remote_backend.CompositeAdapter(NullAdapter(), remote_backend.RemoteAdapter(backend))
    gm = groups.GroupManager(
        adapter, owner=owner, bot_name=common.setting("BOT_NAME", ""),
        send_card=common.send_card, patch_card=cards.patch,
        commit_writer=commit_writer, defer_load=defer_load,
    )
    gm.cleanup_test = lambda path, host=None: testdirs.cleanup(path, host, run=transport.run)
    gm.style = group_style.Style(log=log, commit_writer=commit_writer, initial_state={} if defer_load else None)
    return gm


MAC_BOT = str(common.setting("MAC_BOT_NAME") or "") or "Mac 上的机器人"
DM_HELP = (f"这是服务器上的机器人（管 clusters.json 里归它的那些服务器上的会话；Mac 本机的会话请找 {MAC_BOT}）。\n"
           "直接发任务：前台派给对应的会话，或新开一个。\n"
           "/ping 测试通路\n/status 前台当前任务\n/cancel 取消当前任务\n/new 下一条开新的前台会话\n"
           "/frontdesk 看前台引擎；/frontdesk agy 或 /frontdesk claude 切换（橙色卡片是 Claude，蓝色是 Gemini）\n"
           "/quota（或 /usage）查 Claude、Codex、Gemini 每周剩余额度\n"
           "底部菜单「模型」「额度」和这两个命令一样。\n"
           "/groups 列出会话群\n/group 机器名/会话名 给这个会话建群\n/ungroup 机器名/会话名 停用这个会话的群\n"
           "/renew 连别的集群要续期批准时，发起续期并把批准链接发给你\n"
           "/approved（或「好了」）批准完了，让被拒的连接再试一次\n"
           f"可以发图片和文件（用法和 {MAC_BOT} 一样）；暂不支持语音。")


class Leader:
    """The Lark side, on whichever node holds the lifetime election lock."""

    def __init__(self, me, nodes, root=ROOT, *, stop, transport, log=common.log, popen=subprocess.Popen,
                 build=build_groups, quiet=others_quiet, sleep=None, pairing=None, frontdesk=None,
                 home=None, state_path=None, sessions_path=None, groups_store=None, remote_state_path=None,
                 style_state_path=None, before_state_replace=None, before_group_replace=None,
                 quiesce_timeout=None):
        self.me, self.nodes, self.root, self.stop = me, list(nodes), Path(root), stop
        self.transport, self.log, self.popen, self.build, self.quiet = transport, log, popen, build, quiet
        self.wait = sleep or stop.wait
        self.pairing = pairing if pairing is not None else server_pairing.Desk(home=home, log=log)
        self.home = Path(home) if home is not None else Path(getattr(self.pairing, "home", Path.home()))
        self._state_path = Path(state_path) if state_path is not None else None
        self._sessions_path = Path(sessions_path) if sessions_path is not None else None
        self._groups_store = Path(groups_store) if groups_store is not None else None
        self._remote_state_path = Path(remote_state_path) if remote_state_path is not None else None
        self._style_state_path = Path(style_state_path) if style_state_path is not None else None
        self._before_state_replace = before_state_replace
        self._before_group_replace = before_group_replace
        self._quiesce_timeout = quiesce_timeout

        self.owner = ""
        self.state = {}
        self.seen = []
        self._groups_snapshot = {}
        self._remote_state_snapshot = {}
        self._style_state_snapshot = {}
        self.lock = threading.Lock()  # explicitly non-reentrant; order: Leader.lock -> GroupManager.lock -> fence
        self.work: "queue.Queue[dict]" = queue.Queue()
        self.gm = None
        self.consumer = None
        self._consumer_lock = threading.Lock()
        self._consumer_closed = False
        self._consumer_launching = False
        self._consumer_launch_done = threading.Event()
        self._consumer_launch_done.set()
        self._consumer_launchers = {}
        self._consumer_gen = 0
        self._consumer_active_gen = None
        self._consumer_handles = {}
        self._consumer_reapers = relay._PgidReaperPool()
        self._consumer_kill_grace_s = 3.0
        self.epoch = ""
        self._claimed = False
        self._closing = False
        self._workers = WorkerRegistry()
        self._quiesce_guard = threading.Lock()
        self._quiesce_started = False
        self._quiesce_done = threading.Event()
        self._quiesce_ok = True
        self._quiesce_exc = None
        self._quiesce_deadline = None
        self._quiesce_eff_timeout = None
        self._relay_obj = None
        self._stop_own_bus = None
        self._node_relay_drained = False
        self._node_transport_drained = False
        self._node_bus_stopped = False
        self.turns: "queue.Queue[dict]" = queue.Queue()
        self.desk = None
        self.dm_files = None
        self.dm_quotes = None
        self.frontdesk_factory = frontdesk
        self._catchup_cursors = self.state.setdefault("catchup", {})
        self._catchup_pending_since = self.state.get("catchup_pending_since")

        # Dormant initialization: securely reload owner under the separate pairing lock (outside state locks).
        self._reload_owner_dormant()

    def attach_node_shutdown(self, *, relay_obj=None, stop_own_bus=None) -> None:
        """Bind node-level Relay epoch drain and bus stop into this Leader's single quiesce barrier."""
        self._relay_obj = relay_obj
        self._stop_own_bus = stop_own_bus
        if relay_obj is not None and hasattr(relay_obj, "set_shutdown_timeout"):
            eff = QUIESCE_TIMEOUT if self._quiesce_timeout is None else max(0.0, float(self._quiesce_timeout))
            try:
                relay_obj.set_shutdown_timeout(eff)
            except Exception:
                pass

    def _sync_owner_globals(self, owner: str) -> None:
        self.owner = owner
        config.USER_OPEN_ID = owner
        common.USER_OPEN_ID = owner
        if self.gm is not None and hasattr(self.gm, "set_owner"):
            self.gm.set_owner(owner)

    def _reload_owner_dormant(self) -> None:
        ost, rec, reason = server_pairing.recover_and_read_owner(self.home)
        if ost == "ok":
            if reason == "residual_code_unsafe":
                self.log("server: unsafe residual pairing-code file left untouched while owner is already paired")
            self._sync_owner_globals(rec["open_id"])
            return
        if ost == "missing":
            self._sync_owner_globals("")
            return
        raise OwnerStateError(f"owner_file_{ost}:{reason}")

    def _resolve_state_path(self) -> Path:
        return self._state_path if self._state_path is not None else Path(STATE)

    def _resolve_sessions_path(self) -> Path:
        return self._sessions_path if self._sessions_path is not None else Path(SESSIONS)

    def _resolve_groups_store(self) -> Path:
        if self._groups_store is not None:
            return self._groups_store
        if self.gm is not None and getattr(self.gm, "store", None) is not None:
            return Path(self.gm.store)
        import groups
        return Path(groups.STORE)

    def _resolve_remote_state_path(self) -> Path:
        if self._remote_state_path is not None:
            return self._remote_state_path
        import remote_backend
        return Path(remote_backend.STATE)

    def _resolve_style_state_path(self) -> Path:
        if self._style_state_path is not None:
            return self._style_state_path
        import group_style
        return Path(group_style.STATE)

    # -------------------------------------------------- fenced state persistence
    def _commit_fenced(self, path: Path, payload_bytes: bytes, *, before_replace=None) -> None:
        """Acquire ONLY LEADERSHIP_FENCE_LOCK (never Leader.lock or GroupManager.lock), verify active epoch ownership,
        and atomically replace `path`. Raises LeadershipLost without retrying if not active owner."""
        if not self._claimed or not self.epoch:
            raise LeadershipLost("not_claimed")
        with fence_lock(self.root):
            st, rec, reason = relay.read_leader_status(self.root)
            if (st != "active" or not rec or rec.get("epoch") != self.epoch
                    or rec.get("node") != self.me or rec.get("pid") != os.getpid()):
                raise LeadershipLost(f"not_active_leader:{st}:{reason}")
            sfx.secure_write_atomic(
                Path(path), payload_bytes, mode=0o600, check_parent_private=False,
                reject_unsafe_existing=True, before_replace=before_replace,
            )

    def _fenced_json_writer(self, path: Path, payload: dict) -> None:
        """Commit hook for GroupManager, RemoteBackend, and Style. Must never acquire Leader.lock."""
        raw = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
        hook = self._before_group_replace if Path(path) == self._resolve_groups_store() else None
        self._commit_fenced(Path(path), raw, before_replace=hook)

    def _save_locked(self) -> None:
        """Assumes Leader.lock is ALREADY held. Snapshots state/seen and commits server_state.json under fence."""
        self.state["seen"] = self.seen[-2000:]
        raw = json.dumps(self.state, indent=2, ensure_ascii=False).encode("utf-8")
        self._commit_fenced(self._resolve_state_path(), raw, before_replace=self._before_state_replace)

    def save(self) -> None:
        with self.lock:
            self._save_locked()

    def accept(self, mid, *, chat_id: Optional[str] = None, create_ms: Optional[int] = None) -> bool:
        with self.lock:
            if self._closing or not mid:
                return False
            if not isinstance(self.state.get("catchup"), dict):
                self.state["catchup"] = {}
            self._catchup_cursors = self.state["catchup"]
            try:
                return common.claim_message_disposition(
                    self._catchup_cursors,
                    chat_id,
                    mid,
                    create_ms=create_ms,
                    disposition="uncertain",
                    state_lock=None,
                    persist_fn=self._save_locked,
                    seen=self.seen,
                    state_dict=self.state,
                )
            except LeadershipLost:
                self.stop.set()
                return False

    def finish_message(self, chat_id: Optional[str], mid: Optional[str], *, create_ms: Optional[int] = None) -> None:
        with self.lock:
            if self._closing or not mid or not self._claimed or not self.epoch:
                return
            if not isinstance(self.state.get("catchup"), dict):
                self.state["catchup"] = {}
            self._catchup_cursors = self.state["catchup"]
            try:
                common.finish_message_disposition(
                    self._catchup_cursors,
                    chat_id,
                    mid,
                    create_ms=create_ms,
                    disposition="done",
                    state_lock=None,
                    persist_fn=self._save_locked,
                )
            except LeadershipLost:
                self.stop.set()

    def claim(self) -> str:
        """Claim a fresh unique epoch under Leader.lock -> (GroupManager.lock) -> LEADERSHIP_FENCE_LOCK, write active
        v1 leader.json, and while still under the fence securely reload all authoritative snapshots."""
        new_epoch = f"{self.me}:{os.getpid()}:{uuid.uuid4().hex}"
        now_ts = time.time()
        with self.lock:
            gm_lock = getattr(self.gm, "lock", None) if self.gm is not None else None
            with (gm_lock if gm_lock is not None else contextlib.nullcontext()):
                with fence_lock(self.root):
                    active_rec = {
                        "version": relay.LEADER_VERSION,
                        "node": self.me,
                        "pid": os.getpid(),
                        "epoch": new_epoch,
                        "since": now_ts,
                        "active": True,
                    }
                    _write_leader_record_under_fence(self.root, active_rec)
                    self.epoch = new_epoch
                    self._claimed = True
                    try:
                        st_s, state_snap, why_s = _read_authoritative_snapshot(self._resolve_state_path())
                        if st_s not in ("ok", "missing"):
                            raise StateLoadError(f"server_state:{st_s}:{why_s}")
                        if ("seen" in state_snap and not isinstance(state_snap["seen"], list)
                                or "queued" in state_snap and not isinstance(state_snap["queued"], list)
                                or "catchup" in state_snap and not isinstance(state_snap["catchup"], dict)):
                            raise StateLoadError("server_state:invalid_fields")

                        st_g, groups_snap, why_g = _read_authoritative_snapshot(self._resolve_groups_store())
                        if st_g not in ("ok", "missing"):
                            raise StateLoadError(f"groups:{st_g}:{why_g}")
                        if ("groups" in groups_snap and not isinstance(groups_snap["groups"], dict)
                                or "resume_history" in groups_snap and not isinstance(groups_snap["resume_history"], list)):
                            raise StateLoadError("groups:invalid_fields")

                        st_r, remote_snap, why_r = _read_authoritative_snapshot(self._resolve_remote_state_path())
                        if st_r not in ("ok", "missing"):
                            raise StateLoadError(f"remote_state:{st_r}:{why_r}")

                        st_y, style_snap, why_y = _read_authoritative_snapshot(self._resolve_style_state_path())
                        if st_y not in ("ok", "missing"):
                            raise StateLoadError(f"group_style:{st_y}:{why_y}")
                    except Exception:
                        # Retire this exact newly written epoch before returning failure.
                        retired_rec = dict(active_rec, active=False, retired_at=time.time())
                        _write_leader_record_under_fence(self.root, retired_rec)
                        self._claimed = False
                        self.epoch = ""
                        if self.transport is not None:
                            self.transport.epoch = None
                        raise

                    self.state = state_snap
                    self.seen = list(state_snap.get("seen") or [])
                    if not isinstance(self.state.get("catchup"), dict):
                        self.state["catchup"] = {}
                    self._catchup_cursors = self.state["catchup"]
                    self._catchup_pending_since = self.state.get("catchup_pending_since")
                    self._groups_snapshot = groups_snap
                    self._remote_state_snapshot = remote_snap
                    self._style_state_snapshot = style_snap
                    if self.gm is not None:
                        if hasattr(self.gm, "set_catchup_state"):
                            self.gm.set_catchup_state(self._catchup_cursors, state_lock=self.lock,
                                                      persist_fn=self._persist_catchup)
                        if hasattr(self.gm, "load_snapshot"):
                            self.gm.load_snapshot(groups_snap)
                        backend = getattr(getattr(getattr(self.gm, "adapter", None), "remote", None), "backend", None)
                        if backend is not None and hasattr(backend, "reload_state"):
                            backend.reload_state(remote_snap)
                        style_obj = getattr(self.gm, "style", None)
                        if style_obj is not None and hasattr(style_obj, "reload_state"):
                            style_obj.reload_state(style_snap)
        if self.transport is not None:
            self.transport.epoch = self.epoch
        return self.epoch

    def still_leading(self) -> bool:
        if not self._claimed or not self.epoch:
            return False
        st, rec, _ = relay.read_leader_status(self.root)
        return (st == "active" and rec is not None and rec.get("epoch") == self.epoch
                and rec.get("node") == self.me and rec.get("pid") == os.getpid())

    # -------------------------------------------------- events
    def route(self, ev):
        if self._closing or self.stop.is_set():
            return "closing"
        mid = ev.get("message_id") or ev.get("id")
        ev_ms = common.event_create_ms(ev)
        if ev.get("chat_type") == "group":
            if self.gm and self.accept(mid, chat_id=ev.get("chat_id"), create_ms=ev_ms):
                self.work.put(ev)
            return "group"
        if ev.get("chat_type") != "p2p":
            return "ignored"
        sender = ev.get("sender_id")
        if not self.owner:
            if ev.get("message_type") not in (None, "text") or not self.accept(
                mid, chat_id=ev.get("chat_id"), create_ms=ev_ms
            ):
                return "not_owner"
            res = self.try_pairing(sender, ev.get("chat_id"), (ev.get("content") or "").strip())
            self.finish_message(ev.get("chat_id"), mid, create_ms=ev_ms)
            return res
        if sender != self.owner:
            return "not_owner"
        ev_chat = ev.get("chat_id")
        if ev_chat:
            with self.lock:
                if self._closing:
                    return "closing"
                old_chat = self.state.get("p2p_chat_id")
                if old_chat != ev_chat:
                    self.state["p2p_chat_id"] = ev_chat
                    try:
                        self._save_locked()
                    except LeadershipLost:
                        if old_chat is None:
                            self.state.pop("p2p_chat_id", None)
                        else:
                            self.state["p2p_chat_id"] = old_chat
                        self.stop.set()
                        return "lost_leadership"
        else:
            with self.lock:
                ev_chat = self.state.get("p2p_chat_id")
        if not self.accept(mid, chat_id=ev_chat, create_ms=ev_ms):
            return "seen"
        self.handle_dm(mid, ev.get("message_type"), (ev.get("content") or "").strip(), parent=ev.get("reply_to"))
        self.finish_message(ev_chat, mid, create_ms=ev_ms)
        return "dm"

    def try_pairing(self, sender, chat_id, text):
        # Pairing lock is acquired inside check_with_owner with NONE of the three state locks held.
        if hasattr(self.pairing, "check_with_owner"):
            outcome, reply, verified_owner = self.pairing.check_with_owner(sender, chat_id, text)
        else:
            outcome, reply = self.pairing.check(sender, chat_id, text)
            verified_owner = sender if outcome == "paired" else None
        if reply:
            common.send(reply, user_id=sender)
        if outcome == "security_error":
            self.log("server: pairing security file error; manual operator repair required")
            return "security_error"
        if outcome not in ("paired", "already_paired") or not verified_owner:
            if outcome == "wrong":
                self.log("server: a pairing code did not match (or the code is spent / expired)")
            return "not_owner"
        self.log("server: paired with the owner" if outcome == "paired" else "server: recovered committed owner")
        self._sync_owner_globals(verified_owner)
        if outcome == "paired" and chat_id and sender == verified_owner:
            with self.lock:
                old_chat = self.state.get("p2p_chat_id")
                self.state["p2p_chat_id"] = chat_id
                try:
                    self._save_locked()
                except LeadershipLost:
                    if old_chat is None:
                        self.state.pop("p2p_chat_id", None)
                    else:
                        self.state["p2p_chat_id"] = old_chat
                    self.stop.set()
                    return "lost_leadership"
        self.start_owner_side()
        if outcome == "already_paired" and sender != verified_owner:
            return "not_owner"
        return outcome

    def say(self, text, progress=False):
        common.send(text, user_id=self.owner, progress=progress)

    def desk_kind(self, running: bool = False) -> str:
        """The engine of the running turn (running=True and one runs), else the one the next turn uses."""
        desk = self.desk
        if running and desk is not None and getattr(desk, "busy", lambda: "")() and getattr(desk, "kind", None):
            return desk.kind
        return desk.current_kind() if desk is not None and hasattr(desk, "current_kind") else "claude"

    def say_fd(self, text, kind=None, progress=False, note=""):
        """A front desk message as a card in its engine's color, titled "Engine · Model" (frontdesk_engine), like the
        Mac's: the first part in the card, the rest as plain text; a refused card goes out as titled plain text."""
        import server_frontdesk
        kind = kind or self.desk_kind()
        model, effort = server_frontdesk.model_of(kind)
        card, rest, fallback = fde.card_parts(kind, model, effort, common.redact(text or ""), note=note)
        mid, err = common.send_card(card, user_id=self.owner)
        if mid:
            if rest:
                common.send(rest, user_id=self.owner, progress=progress)
            return
        self.log(f"server: front desk card refused ({common.redact(str(err))[:240]}); sent as text")
        common.send(fallback, user_id=self.owner, progress=progress)

    def send_quota(self, prefix=""):
        """/quota, /usage and the menu's 额度: weekly quota left on the CLIs as logged in here (quota.py; no model turn)."""
        import quota
        try:
            body = quota.text(quota.collect(), prefix=prefix)
        except Exception as exc:  # report and keep serving
            self.log(f"server: quota failed: {common.redact(repr(exc))}")
            self.say(prefix + f"额度没查到（{type(exc).__name__}）。")
            return
        mid, err = common.send_card(quota.card(body), user_id=self.owner)
        if not mid:
            self.log(f"server: quota card refused ({common.redact(str(err))[:240]}); sent as text")
            self.say("【每周剩余额度】\n" + body)

    def handle_dm(self, mid, mtype, text, prefix="", parent=None, *, caught_up=False):
        """One private message from the owner (live or caught up): bridge.py's commands, for the server. `parent` is the
        message it quotes (a reply): it goes to the front desk with the text (quoted.py)."""
        import attachments
        import rules
        raw = text.strip()
        menu = fde.menu_arg(raw) if mtype in (None, "text") else None
        if menu is not None:  # a bot menu click (action 「发送文字消息」) arrives as its label
            self.log(f"server: menu {raw!r} -> {menu[0]} {menu[1]}".rstrip())
            raw = f"{menu[0]} {menu[1]}".strip()
        head, _, arg = raw.partition(" ")
        cmd = head.lower()
        if caught_up and mtype in (None, "text", "post"):
            has_wait = bool(self.refused_hosts() or paused_gateways(self.root))
            refusal = rules.dm_catchup_refusal(
                head, arg, raw,
                renew_words=access_gate.renew_words(),
                approved_words=APPROVED_WORDS,
                has_approval_wait=has_wait,
            )
            if refusal:
                self.say(prefix + refusal)
                return
        if mtype == "audio":
            self.say(prefix + "服务器机器人暂不支持语音，请发文字。")
        elif mtype == "image":
            self.dm_files.on_image(mid, prefix)
        elif mtype == "file":
            self.dm_files.on_file(mid, prefix)
        elif mtype == "media":
            self.say(prefix + attachments.reason_text("file_refused:video"))
        elif raw.lower() in access_gate.renew_words():
            self.renew(prefix)
        elif raw.lower() == "/approved" or (raw in APPROVED_WORDS and (self.refused_hosts()
                                                                        or paused_gateways(self.root))):
            waiting = sorted(set(self.refused_hosts()) | {h for n in paused_gateways(self.root)
                                                           for h in hosts_behind(n)})
            if waiting:
                bump_approval(self.root)
                self.say(prefix + f"好，再试一次连接 {'、'.join(waiting)}（只试这一次）。")
            else:
                self.say(prefix + "现在没有在等批准的连接。")
        elif raw.lower() in ("/ping", "ping"):
            busy = self.desk.busy() if self.desk else ""
            self.say(prefix + f"pong：服务器桥正常，主节点是 {self.me}。" + ("前台有任务在跑。" if busy else "前台空闲。")
                     + ("" if self.gm else "（会话群还没启用）"))
        elif raw.lower() in ("/help", "help", "/?"):
            self.say(DM_HELP)
        elif cmd in ("/quota", "/usage"):
            self._workers.spawn(self.send_quota, args=(prefix,), name="quota")
        elif cmd == "/frontdesk":
            reply, new = self.desk.switch(arg, busy=not self.turns.empty())
            self.say_fd(prefix + reply, new or self.desk_kind(), note="前台已切换" if new else "当前前台")
        elif raw.lower() == "/status":
            self.say_fd(prefix + self.desk.status(self.turns.qsize()), self.desk_kind(running=True))
        elif raw.lower() == "/cancel":
            self.say(prefix + ("正在取消当前任务。" if self.desk.cancel() else "现在没有在跑的任务。"))
        elif raw.lower() == "/new":
            kind = self.desk.new() or self.desk_kind()
            self.say_fd(prefix + f"好，下一条消息开一个新的 {fde.LABEL.get(kind, kind)} 会话（不带之前的上下文；"
                        "另一个引擎的会话不动）。", kind)
        elif raw.lower() == "/groups":
            self.say(prefix + (self.gm.list_text() if self.gm else "会话群还没启用。"))
        elif cmd in ("/group", "/ungroup"):
            self.say(prefix + (self.gm.set_grouped(arg.strip(), cmd == "/group") if arg.strip() and self.gm
                               else f"用法：{cmd} 机器名/会话名"))
        elif mtype in quoted.CARD_TYPES:  # a forwarded card or chat record: waits for the user's words
            self.dm_quotes.on_card(mid, prefix)
        elif mtype not in (None, "text", "post"):
            self.say(prefix + f"目前支持文字、图片、文件和转发的卡片（收到的是 {mtype}），这条没有交给前台。")
        else:
            if mtype == "post":
                raw = rules.strip_image_placeholders(raw)
                if not raw:
                    self.dm_files.on_image(mid, prefix)
                    return
            body = self.dm_files.post(mid, raw, prefix) if mtype == "post" else self.dm_files.with_pending(raw)
            self.enqueue(self.dm_quotes.context(body, parent), mid, prefix)

    def refused_hosts(self) -> list:
        """Hosts whose link stopped on an access-gate refusal and waits for the person."""
        try:
            backend = self.gm.adapter.remote.backend
        except AttributeError:
            return []
        return sorted(lb for lb in backend.hosts if backend.link_state(lb).get("status") == "refused")

    def renew(self, prefix=""):
        """The person asked for it: the configured renew command once on the gateway node, its approval line(s) sent
        back exactly as printed (the URL and code are meant for the person). No waiting, no retries."""
        g = access_gate.name()
        try:
            res = self.transport.gate_command("renew", timeout=90)
            out = ((res.stdout or b"") + b"\n" + (res.stderr or b"")).decode("utf-8", "replace")
        except (ValueError, subprocess.TimeoutExpired, OSError) as exc:
            self.say(prefix + common.redact(f"没发起成：{type(exc).__name__} {exc}")[:300])
            return
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        shown = [ln for ln in lines if "http" in ln or access_gate.is_refusal_line(ln) or "code" in ln.lower()]
        if shown:
            self.say(prefix + f"{g}的批准请求（原样）：\n" + "\n".join(shown[:6]) + "\n" + access_gate.renew_reply())
        else:
            self.say(prefix + f"{g}没给出批准链接" + (f"，最后一行：{common.redact(lines[-1])[:200]}" if lines else "") + "。")

    def enqueue(self, text, mid, prefix="") -> bool:
        pending = self.turns.qsize() + (1 if self.desk and self.desk.busy() else 0)
        item = {"text": text, "mid": mid, "at": time.time()}
        with self.lock:  # on disk before the reply: a leader lost right here leaves it for the next one
            if self._closing or self.stop.is_set():
                return False
            queued = self.state.setdefault("queued", [])
            queued.append(item)
            try:
                self._save_locked()
            except LeadershipLost:
                queued.pop()
                self.stop.set()
                return False
        self.turns.put(item)
        self.say_fd(prefix + ("收到，开始处理。" if pending == 0 else f"收到，排在当前任务后面（前面还有 {pending} 个）。"),
                    self.desk_kind())  # the engine that will take it
        return True

    def turn_worker(self):
        while not self.stop.is_set():
            try:
                item = self.turns.get(timeout=0.5)
            except queue.Empty:
                continue
            with self.lock:
                if self._closing or self.stop.is_set():
                    return
                prev_turn = self.state.get("turn")
                prev_queued = list(self.state.get("queued") or [])
                self.state["turn"] = {"text": common.redact(item["text"])[:80], "at": item["at"], "mid": item.get("mid")}
                self.state["queued"] = [q for q in prev_queued if q.get("mid") != item.get("mid")]
                try:
                    self._save_locked()
                except LeadershipLost:
                    if prev_turn is None:
                        self.state.pop("turn", None)
                    else:
                        self.state["turn"] = prev_turn
                    self.state["queued"] = prev_queued
                    self.stop.set()
                    return
            done = threading.Event()

            def progress():
                while not done.wait(PROGRESS_EVERY):
                    if self.stop.is_set():
                        return
                    self.say_fd("还在处理中。\n" + self.desk.status(self.turns.qsize()), self.desk_kind(running=True),
                                progress=True)
            prog_thread = self._workers.spawn(progress, name="turn-progress")
            lost = False
            try:
                reply = self.desk.run(item["text"])
            except LeadershipLost:
                lost = True
                reply = ""
                self.stop.set()
            except Exception as exc:
                reply = f"运行出错：{type(exc).__name__}: {common.redact(str(exc))[:300]}"
                self.log(f"server: front desk error: {common.redact(repr(exc))}")
            finally:
                done.set()
                if prog_thread is not None and prog_thread is not threading.current_thread():
                    prog_thread.join()
            if lost or (self.stop.is_set() and getattr(self.desk, "cancelled", False)):
                return  # cut off by a leader change: the next leader tells the user (state["turn"] stays)
            with self.lock:
                finished_turn = self.state.pop("turn", None)
                try:
                    self._save_locked()
                except LeadershipLost:
                    if finished_turn is not None:
                        self.state["turn"] = finished_turn
                    self.stop.set()
                    return
            self.say_fd(reply, getattr(self.desk, "kind", None) or self.desk_kind())  # the engine that ran it

    def start_owner_side(self):
        """Groups, the front desk and private-message files: only once an owner is paired and claim succeeded."""
        if self._closing or self.stop.is_set() or self._workers.is_closed():
            return
        import attachments
        import server_frontdesk
        if self.gm is None:
            gm = _call_build(
                self.build, self.transport, self.stop, self.log, self.owner,
                auto_start=False, commit_writer=self._fenced_json_writer, defer_load=True,
            )
            if hasattr(gm, "load_snapshot") and self._groups_snapshot:
                gm.load_snapshot(self._groups_snapshot)
            if hasattr(gm, "set_owner"):
                gm.set_owner(self.owner)
            if hasattr(gm, "set_leader_check"):
                gm.set_leader_check(self.still_leading, LeadershipLost)
            if hasattr(gm, "set_catchup_state"):
                gm.set_catchup_state(self._catchup_cursors, state_lock=self.lock, persist_fn=self._persist_catchup)
            backend = getattr(getattr(getattr(gm, "adapter", None), "remote", None), "backend", None)
            if backend is not None:
                if hasattr(backend, "reload_state") and self._remote_state_snapshot:
                    backend.reload_state(self._remote_state_snapshot)
                backend.owner = self.owner
            style_obj = getattr(gm, "style", None)
            if style_obj is not None and hasattr(style_obj, "reload_state") and self._style_state_snapshot:
                style_obj.reload_state(self._style_state_snapshot)
            if self._closing or self.stop.is_set() or self._workers.is_closed():
                return
            self.gm = gm
            if backend is not None and hasattr(backend, "start"):
                backend.start(self.stop)
            try:
                self.gm.sync(force=True)
            except LeadershipLost:
                self.stop.set()
                return
            except Exception as exc:
                self.log(f"server: initial group sync error: {exc!r}")
            self._workers.spawn(self.group_loop, name="group-loop")
            self._workers.spawn(self.group_worker, name="group-worker")
        if self.desk is None:
            if self._closing or self.stop.is_set() or self._workers.is_closed():
                return
            node = common.setting("FRONTDESK_NODE") or self.me
            make = self.frontdesk_factory or (lambda: server_frontdesk.FrontDesk(
                self.state, self.save, server_frontdesk.spawner(self.transport, node, self.root), node=node,
                log=self.log, state_lock=self.lock, save_locked=self._save_locked))
            self.desk = make()
            self.dm_files = attachments.DmImages(attachments.images_of,
                                                 lambda text, mid, prefix="": self.enqueue(text, mid, prefix),
                                                 self.say, log=self.log)
            self.dm_quotes = quoted.DmQuotes(self.say, log=self.log)
            self._workers.spawn(self.turn_worker, name="turn-worker")
        with self.lock:
            cut = self.state.get("turn")
            if cut:
                self.state.pop("turn", None)
                try:
                    self._save_locked()
                except LeadershipLost:
                    self.state["turn"] = cut
                    self.stop.set()
                    return
            left = [q for q in self.state.get("queued") or [] if isinstance(q, dict) and q.get("text")]
        if cut:  # started by the last leader: whatever it did may have gone out; never run it again by itself
            self.say(f"换主节点的时候，前台正在处理「{cut.get('text')}」，被打断了（派出去的活送达未知，可以发 /groups "
                     f"或去对应群里看）。需要的话请再发一次。")
        if left:  # accepted but never started: safe to run now, in order
            self.say(f"换主节点前还有 {len(left)} 条没开始处理，现在接着处理。")
            for q in left:
                self.turns.put(q)

    def _persist_catchup(self) -> None:
        with self.lock:
            if not self._claimed or not self.epoch or self._closing:
                return
            try:
                self._save_locked()
            except LeadershipLost:
                self.stop.set()
                raise

    def _shared_catchup_floor(self, since) -> Optional[float]:
        with self.lock:
            cands = []
            if since is not None:
                cands.append(float(since))
            if self._catchup_pending_since is not None:
                cands.append(float(self._catchup_pending_since))
            if self.state.get("catchup_pending_since") is not None:
                cands.append(float(self.state["catchup_pending_since"]))
            if self.state.get("catchup_floor") is not None:
                cands.append(float(self.state["catchup_floor"]))
            return min(cands) if cands else None

    def _commit_catchup_complete(self, new_floor_sec: float) -> None:
        self._catchup_pending_since = None
        with self.lock:
            self.state.pop("catchup_pending_since", None)
            prev_floor = self.state.get("catchup_floor")
            eff = float(new_floor_sec)
            if isinstance(prev_floor, (int, float)) and not isinstance(prev_floor, bool):
                eff = max(eff, float(prev_floor))
            self.state["catchup_floor"] = eff
            if not isinstance(self.state.get("catchup"), dict):
                self.state["catchup"] = {}
            self._catchup_cursors = self.state["catchup"]
            common.prune_catchup_store(self._catchup_cursors, shared_floor_sec=eff, state_lock=None, persist_fn=None)
            self._save_locked()

    def catch_up_dm(self, since, *, max_pages: int = common.MAX_CATCHUP_PAGES,
                    shared_floor_sec: Optional[float] = None) -> common.CatchUpResult:
        """Private messages that arrived while no leader was connected (leader change, restart)."""
        sweep_start = time.time()
        now_ms = int(sweep_start * 1000)
        with self.lock:
            chat = self.state.get("p2p_chat_id")
            owner = self.owner
            if not isinstance(self.state.get("catchup"), dict):
                self.state["catchup"] = {}
            self._catchup_cursors = self.state["catchup"]
        if not chat or not since or not owner:
            return common.CatchUpResult(0, complete=True, stopped=False, through_ms=now_ms, pages=0)
        eff_floor = shared_floor_sec if shared_floor_sec is not None else self._shared_catchup_floor(since)

        def _on_item(item, mark=None):
            mid = item.get("message_id")
            if (item.get("sender") or {}).get("id") != owner or item.get("deleted") or not mid:
                return "skipped"
            created = int(item.get("create_time") or now_ms)
            if now_ms - created > 24 * 3600 * 1000:
                return "skipped"
            if not self.accept(mid, chat_id=chat, create_ms=created):
                if callable(mark):
                    mark("seen")
                return "skipped"
            if callable(mark):
                mark("uncertain", persist=True)
            stamp = time.strftime("%H:%M", time.localtime(created / 1000))
            self.handle_dm(mid, item.get("msg_type"), _render(item), prefix=f"补收：你 {stamp} 发的这条。",
                           parent=item.get("parent_id"), caught_up=True)
            if callable(mark):
                mark("done")
            return "handled"

        res = common.paginate_chat_messages(
            chat,
            float(since),
            now_sec=sweep_start,
            api_call=lambda p: common.api("GET", "/open-apis/im/v1/messages", params=p, timeout=60),
            on_item=_on_item,
            cursors=self._catchup_cursors,
            max_pages=max_pages,
            log_fn=self.log,
            state_lock=self.lock,
            persist_fn=self._persist_catchup,
            shared_floor_sec=eff_floor,
        )
        if not res.complete:
            self.log(f"server: DM catch-up incomplete: {res.error}")
        return res

    def group_worker(self):
        while not self.stop.is_set():
            try:
                ev = self.work.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                if not self.gm.handle(ev):
                    self.log(f"server: ignored group event in unknown chat (sender_type={ev.get('sender_type')})")
                mid = ev.get("message_id") or ev.get("id")
                if mid:
                    self.finish_message(ev.get("chat_id"), mid, create_ms=common.event_create_ms(ev))
            except LeadershipLost:
                self.log("server: group handle stopped after leadership loss")
                self.stop.set()
                return
            except Exception as exc:
                self.log(f"server: group handle error: {exc!r}")
                try:  # never silent: the person thinks it went in
                    if ev.get("chat_id"):
                        common.send(f"⚠️ 上面这条没有处理成功（桥内部错误：{type(exc).__name__}），没有打进会话，请重发一次。",
                                    chat_id=ev["chat_id"])
                except Exception:
                    pass

    def group_loop(self):
        while not self.stop.is_set():
            try:
                self.gm.sync()
                self.gm.tail()
                self.gm.asks()
            except LeadershipLost:
                self.log("server: group loop stopped after leadership loss")
                self.stop.set()
                return
            except Exception as exc:
                self.log(f"server: group loop error: {exc!r}")
            if self.stop.is_set():
                return
            self.gate_notices()
            self.stop.wait(2)

    def gate_notices(self):
        """Once per gateway pause: DM the person the line the access gate printed (then it is gone from disk)."""
        for node in gateway_nodes():
            try:
                got = relay.Gate(self.root, node).take_notice()
            except OSError as exc:
                self.log(f"server: gateway {node} state unreadable: {exc!r}")
                continue
            if got:
                self.log(f"server: gateway {node} paused ({got['kind']}): told the owner")
                self.say(gate_notice_text(node, got["kind"], got["line"]))

    def catch_up(self, since) -> common.CatchUpResult:
        sweep_ms = int(time.time() * 1000)
        eff_floor = self._shared_catchup_floor(since)
        results = []
        try:
            results.append(self.catch_up_dm(since, shared_floor_sec=eff_floor))
        except Exception as exc:
            self.log(f"server: DM catch-up error: {exc!r}")
            results.append(common.CatchUpResult(0, complete=False, error=type(exc).__name__))
        if self.gm and since:
            try:
                try:
                    results.append(self.gm.catch_up(int(since * 1000), self.accept, shared_floor_sec=eff_floor))
                except TypeError:
                    results.append(self.gm.catch_up(int(since * 1000), self.accept))
            except Exception as exc:
                self.log(f"server: group catch-up error: {exc!r}")
                results.append(common.CatchUpResult(0, complete=False, error=type(exc).__name__))
        return common.merge_catchup_results(results, sweep_ms)

    def write_sessions(self):
        """The sessions the leader sees, for the front desk (it cannot ask the leader directly)."""
        if not self.gm or not hasattr(self.gm, "adapter"):
            return
        import groups
        rows = []
        if hasattr(self.gm, "groups_snapshot"):
            groups_snap = self.gm.groups_snapshot()
        else:
            gm_lock = getattr(self.gm, "lock", None)
            with (gm_lock if gm_lock is not None else contextlib.nullcontext()):
                groups_snap = {k: dict(v) for k, v in (getattr(self.gm, "groups", None) or {}).items()
                               if isinstance(v, dict)}
        for a in self.gm.adapter.list_agents():
            key = f"{a.get('workspace_id')}/{a.get('name')}"
            g = groups_snap.get(key) or {}
            rows.append({"key": key, "node": a.get("workspace_id"), "kind": a.get("agent"),
                         "sid": (a.get("session_info") or {}).get("sessionId") or None, "cwd":
                         (a.get("session_info") or {}).get("cwd"), "status": a.get("agent_status"),
                         "bare": a.get("bare"), "group": g.get("status") or "none",
                         "input": groups.input_open(g) if g else None})
        raw = json.dumps({"at": time.time(), "leader": self.me, "sessions": rows},
                         indent=2, ensure_ascii=False).encode("utf-8")
        self._commit_fenced(self._resolve_sessions_path(), raw)

    def maintenance(self):
        if self._catchup_pending_since is not None:
            last_catch = float(self._catchup_pending_since)
            has_pending = True
        else:
            last_catch = time.time()
            has_pending = False
        fs_bad_since = None
        while not self.stop.wait(15):
            try:
                if not self.still_leading():
                    self.log("server: leader.json names another leader: stepping down")
                    self.stop.set()
                    break
                fs_bad_since = None
                with self.lock:
                    self.state["alive_at"] = time.time()
                    self._save_locked()
                if common.outbox_size():
                    common.flush_outbox()
                self.write_sessions()
                now_wall = time.time()
                if has_pending or now_wall - last_catch >= CATCHUP_EVERY:
                    cres = self.catch_up(last_catch)
                    if cres is None or getattr(cres, "complete", True):
                        through_ms = getattr(cres, "through_ms", None)
                        last_catch = (through_ms / 1000.0) if through_ms is not None else now_wall
                        has_pending = False
                        self._commit_catchup_complete(last_catch)
                    else:
                        has_pending = True
                        self._catchup_pending_since = float(last_catch)
                        with self.lock:
                            self.state["catchup_pending_since"] = float(last_catch)
                            self._save_locked()
            except LeadershipLost:
                self.log("server: leadership lost during maintenance save: stepping down")
                self.stop.set()
                break
            except OSError as exc:
                fs_bad_since = fs_bad_since or time.time()
                if time.time() - fs_bad_since > FS_GIVE_UP:
                    self.log(f"server: shared folder unreadable for {FS_GIVE_UP}s ({exc!r}): stepping down")
                    self.stop.set()
                    break
            except Exception as exc:
                self.log(f"server: maintenance error: {exc!r}")

    # -------------------------------------------------- lifecycle & quiescence
    def wait_for_quiet(self) -> bool:
        told = False
        while not self.stop.is_set():
            ok, waiting = self.quiet(self.root, self.me, self.nodes)
            if ok:
                return True
            if not told:
                self.log(f"server: waiting for the event bus of {', '.join(waiting)} to stop before connecting")
                told = True
            self.wait(5)
        return False

    def _consumer_pgid_of(self, proc):
        if isinstance(proc, subprocess.Popen):
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 1:
                try:
                    return os.getpgid(pid)
                except OSError:
                    return pid
        return None

    def _start_consumer_reaper(self, key: int, proc, pgid):
        def _on_consumer_done(_k, p, g, ok):
            if ok:
                for stream in (getattr(p, "stdout", None), getattr(p, "stderr", None)):
                    if stream is not None and hasattr(stream, "close"):
                        try:
                            stream.close()
                        except Exception:
                            pass
                with self._consumer_lock:
                    cur = self._consumer_handles.get(key)
                    if cur is not None and cur[0] is p and cur[1] == g:
                        del self._consumer_handles[key]
                    if self.consumer is p:
                        self.consumer = None

        return self._consumer_reapers.start_or_get(
            key, proc, pgid, grace_s=self._consumer_kill_grace_s, log=self.log,
            on_complete=_on_consumer_done, name=f"consumer-reaper-{key}",
        )

    def stop_consumer(self):
        """lark-cli is an npm wrapper (node -> binary): signal the whole process group, as bridge.py does."""
        with self._consumer_lock:
            self._consumer_active_gen = None
            procs = list(self._consumer_handles.values())
            if self.consumer is not None and id(self.consumer) not in self._consumer_handles:
                pgid = self._consumer_pgid_of(self.consumer)
                self._consumer_handles[id(self.consumer)] = (self.consumer, pgid)
                procs.append((self.consumer, pgid))
        for proc, pgid in procs:
            if proc is None:
                continue
            try:
                if proc.poll() is not None and (pgid is None or not relay._pgroup_alive(pgid)):
                    continue
            except Exception:
                pass
            if isinstance(proc, subprocess.Popen):
                gid = pgid if pgid is not None else self._consumer_pgid_of(proc)
                if gid is not None:
                    try:
                        if gid != os.getpgrp():
                            os.killpg(gid, signal.SIGTERM)
                            continue
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
            try:
                proc.terminate()
            except Exception:
                pass

    def _cleanup_late_consumer(self, proc, pgid) -> None:
        key = id(proc)
        with self._consumer_lock:
            cur = self._consumer_handles.get(key)
            still_tracked = (cur is not None and cur[0] is proc and cur[1] == pgid)
        if not still_tracked:
            return
        if isinstance(proc, subprocess.Popen):
            try:
                self._start_consumer_reaper(key, proc, pgid)
            except Exception as exc:
                self.log(f"server: late consumer reaper error: {exc!r}")
            return
        try:
            if proc.poll() is None:
                proc.terminate()
            if proc.poll() is not None:
                with self._consumer_lock:
                    cur = self._consumer_handles.get(key)
                    if cur is not None and cur[0] is proc and cur[1] == pgid:
                        del self._consumer_handles[key]
                    if self.consumer is proc:
                        self.consumer = None
        except Exception as exc:
            self.log(f"server: late consumer cleanup error: {exc!r}")

    def _reap_consumer(self, timeout=None) -> bool:
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))

        def _rem():
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        def _reap_snapshot():
            with self._consumer_lock:
                self._consumer_closed = True
                self._consumer_active_gen = None
                if self.consumer is not None and id(self.consumer) not in self._consumer_handles:
                    self._consumer_handles[id(self.consumer)] = (self.consumer, self._consumer_pgid_of(self.consumer))
                return (
                    list(self._consumer_handles.items()),
                    list(self._consumer_launchers.items()),
                    self._consumer_launching,
                )

        def _reap_handle_list(handles) -> bool:
            step_ok = True
            tasks = []
            non_popen = []
            for key, (proc, pgid) in handles:
                if proc is None:
                    with self._consumer_lock:
                        self._consumer_handles.pop(key, None)
                    continue
                if isinstance(proc, subprocess.Popen):
                    try:
                        tasks.append(self._start_consumer_reaper(key, proc, pgid))
                    except Exception as exc:
                        self.log(f"server: consumer reaper start error: {exc!r}")
                        step_ok = False
                else:
                    non_popen.append((key, proc, pgid))
            if tasks and not self._consumer_reapers.wait_all(tasks, deadline=deadline):
                step_ok = False
            for key, proc, pgid in non_popen:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                    rem = _rem()
                    if rem is None:
                        proc.wait()
                    else:
                        _call_bounded(proc.wait, timeout=rem)
                    if proc.poll() is None:
                        step_ok = False
                    else:
                        with self._consumer_lock:
                            cur = self._consumer_handles.get(key)
                            if cur is not None and cur[0] is proc and cur[1] == pgid:
                                del self._consumer_handles[key]
                            if self.consumer is proc:
                                self.consumer = None
                except Exception as exc:
                    self.log(f"server: consumer wait error: {exc!r}")
                    step_ok = False
            return step_ok

        ok = True
        handles, launchers, launching = _reap_snapshot()
        if not _reap_handle_list(handles):
            ok = False
        if launchers or launching:
            all_launchers_done = True
            cur_th = threading.current_thread()
            for _lgen, (lthread, lstarted, _ldone) in launchers:
                if lthread is cur_th:
                    continue
                if not lstarted.wait(timeout=_rem()):
                    all_launchers_done = False
                    continue
                if lthread.ident is not None:
                    lthread.join(timeout=_rem())
                    if lthread.is_alive():
                        all_launchers_done = False
            if not all_launchers_done:
                ok = False
            elif launching and not self._consumer_launch_done.wait(timeout=_rem()):
                ok = False
            late_handles, _, _ = _reap_snapshot()
            if late_handles and not _reap_handle_list(late_handles):
                ok = False
        with self._consumer_lock:
            alive_launchers = any(
                (not lstarted.is_set()) or (lthread.ident is not None and lthread.is_alive())
                for lthread, lstarted, _ldone in self._consumer_launchers.values()
            )
            return bool(
                ok and not self._consumer_launching
                and not self._consumer_launchers
                and not alive_launchers
                and not self._consumer_handles
                and not self._consumer_reapers.has_active()
            )

    def _retire_leader_record(self) -> None:
        if not self._claimed or not self.epoch:
            if self.transport is not None:
                self.transport.epoch = None
            return
        with fence_lock(self.root):
            st, rec, reason = relay.read_leader_status(self.root)
            if st == "active" and isinstance(rec, dict):
                if (rec.get("epoch") == self.epoch
                        and rec.get("node") == self.me
                        and rec.get("pid") == os.getpid()):
                    retired = {
                        "version": relay.LEADER_VERSION,
                        "node": self.me,
                        "pid": os.getpid(),
                        "epoch": self.epoch,
                        "since": rec["since"],
                        "active": False,
                        "retired_at": time.time(),
                    }
                    _write_leader_record_under_fence(self.root, retired)
                # Else: another verified valid active epoch holds leader.json; never overwrite it.
            elif st == "retired" and isinstance(rec, dict):
                # Verified valid retired record (already retired for this or a later epoch); never overwrite it.
                pass
            else:
                raise OSError(errno.EIO, f"leader_retire_unverified:{st}:{reason}")
        self._claimed = False
        if self.transport is not None:
            self.transport.epoch = None

    def quiesce(self, *, timeout=None, stop_bus_fn=None) -> bool:
        """Single idempotent shutdown barrier shared by Leader.run and run_node (normal and exceptional exits).
        Never holds Leader.lock, GroupManager.lock, backend/desk lock, registry lock, or fence while waiting/joining.
        Aggregates explicit stop/reap/join results across every component, Relay epoch connections, local Transport
        unreaped PGIDs, and own event bus; retires leader.json ONLY when every cleanup succeeded, and preserves
        failure across repeated calls."""
        with self._quiesce_guard:
            if self._quiesce_started:
                already = True
            else:
                self._quiesce_started = True
                already = False
        if already:
            self._quiesce_done.wait()
            if self._quiesce_exc is not None:
                raise self._quiesce_exc
            return self._quiesce_ok

        raw_timeout = self._quiesce_timeout if timeout is None else timeout
        eff_timeout = QUIESCE_TIMEOUT if raw_timeout is None else max(0.0, float(raw_timeout))
        deadline = time.monotonic() + eff_timeout
        self._quiesce_deadline = deadline
        self._quiesce_eff_timeout = eff_timeout
        if self._relay_obj is not None and hasattr(self._relay_obj, "set_shutdown_deadline"):
            try:
                self._relay_obj.set_shutdown_deadline(deadline)
            except Exception:
                pass

        def _rem() -> float:
            return max(0.0, deadline - time.monotonic())

        all_stopped = True
        retire_exc = None
        old_epoch = self.epoch or ""
        try:
            # 1. Close all admission and signal stop in parallel (brief individual locks only; no waits).
            self._closing = True
            self.stop.set()
            threads = self._workers.close()
            try:
                self.stop_consumer()
            except Exception as exc:
                all_stopped = False
                self.log(f"server: stop_consumer error during quiesce: {exc!r}")
            if self.desk is not None:
                try:
                    if hasattr(self.desk, "close"):
                        if self.desk.close() is False:
                            all_stopped = False
                    else:
                        self.desk.cancel()
                except Exception as exc:
                    all_stopped = False
                    self.log(f"server: desk close/cancel error during quiesce: {exc!r}")
            if self.gm is not None:
                backend = getattr(getattr(getattr(self.gm, "adapter", None), "remote", None), "backend", None)
                if backend is not None:
                    for lk in getattr(backend, "links", {}).values():
                        try:
                            if lk.close() is False:
                                all_stopped = False
                        except Exception as exc:
                            all_stopped = False
                            self.log(f"server: backend link close error during quiesce: {exc!r}")
            if self._relay_obj is not None and old_epoch and hasattr(self._relay_obj, "signal_cancel_epoch"):
                try:
                    self._relay_obj.signal_cancel_epoch(old_epoch)
                except Exception as exc:
                    all_stopped = False
                    self.log(f"server: relay signal_cancel_epoch error during quiesce: {exc!r}")

            # 2. Reap/stop/join every component under one shared monotonic deadline; continue all on any failure.
            try:
                if not _call_bounded(self._reap_consumer, timeout=_rem()):
                    all_stopped = False
                    self.log("server: consumer reap failed during quiesce")
            except Exception as exc:
                all_stopped = False
                self.log(f"server: consumer reap error during quiesce: {exc!r}")

            if self.dm_files is not None and hasattr(self.dm_files, "stop_and_join"):
                try:
                    if _call_bounded(self.dm_files.stop_and_join, timeout=_rem()) is False:
                        all_stopped = False
                        self.log("server: dm_files stop_and_join returned False during quiesce")
                except Exception as exc:
                    all_stopped = False
                    self.log(f"server: dm_files stop error during quiesce: {exc!r}")

            if self.dm_quotes is not None and hasattr(self.dm_quotes, "stop_and_join"):
                try:
                    if _call_bounded(self.dm_quotes.stop_and_join, timeout=_rem()) is False:
                        all_stopped = False
                        self.log("server: dm_quotes stop_and_join returned False during quiesce")
                except Exception as exc:
                    all_stopped = False
                    self.log(f"server: dm_quotes stop error during quiesce: {exc!r}")

            if self.gm is not None and hasattr(self.gm, "stop_and_join"):
                try:
                    gm_ok = _call_bounded(self.gm.stop_and_join, timeout=_rem())
                    if gm_ok is False:
                        all_stopped = False
                        self.log("server: gm stop_and_join returned False during quiesce")
                except Exception as exc:
                    all_stopped = False
                    self.log(f"server: gm stop error during quiesce: {exc!r}")

            try:
                if not self._workers.join_threads(threads, timeout=_rem()):
                    all_stopped = False
                    self.log("server: quiesce timed out with noncooperative worker still alive")
            except Exception as exc:
                all_stopped = False
                self.log(f"server: worker join error during quiesce: {exc!r}")

            if self.desk is not None and hasattr(self.desk, "stop_and_join"):
                try:
                    if not _call_bounded(self.desk.stop_and_join, timeout=_rem()):
                        all_stopped = False
                        self.log("server: frontdesk stop_and_join reported unfinished resources during quiesce")
                except Exception as exc:
                    all_stopped = False
                    self.log(f"server: frontdesk stop_and_join error during quiesce: {exc!r}")

            if self._relay_obj is not None:
                self._node_relay_drained = True
                if old_epoch and hasattr(self._relay_obj, "cancel_epoch"):
                    try:
                        if not bool(_call_bounded(self._relay_obj.cancel_epoch, old_epoch, timeout=_rem())):
                            all_stopped = False
                            self.log("server: relay cancel_epoch reported failure during quiesce")
                    except Exception as exc:
                        all_stopped = False
                        self.log(f"server: relay cancel_epoch error during quiesce: {exc!r}")
                if hasattr(self._relay_obj, "cleanup_ok"):
                    try:
                        if not bool(self._relay_obj.cleanup_ok):
                            all_stopped = False
                            self.log("server: relay cleanup_ok is False during quiesce")
                    except Exception as exc:
                        all_stopped = False
                        self.log(f"server: relay cleanup_ok check error during quiesce: {exc!r}")

            if self.transport is not None:
                self._node_transport_drained = True
                if hasattr(self.transport, "drain_connections"):
                    try:
                        if not bool(_call_bounded(self.transport.drain_connections, timeout=_rem())):
                            all_stopped = False
                            self.log("server: transport drain_connections reported unfinished connections during quiesce")
                    except Exception as exc:
                        all_stopped = False
                        self.log(f"server: transport drain_connections error during quiesce: {exc!r}")
                elif hasattr(self.transport, "retry_unreaped"):
                    try:
                        if not bool(_call_bounded(self.transport.retry_unreaped, timeout=_rem())):
                            all_stopped = False
                            self.log("server: local transport retry_unreaped reported remaining PGIDs during quiesce")
                    except Exception as exc:
                        all_stopped = False
                        self.log(f"server: local transport retry_unreaped error during quiesce: {exc!r}")
                if hasattr(self.transport, "cleanup_ok"):
                    try:
                        if not bool(self.transport.cleanup_ok):
                            all_stopped = False
                            self.log("server: local transport cleanup_ok is False during quiesce")
                    except Exception as exc:
                        all_stopped = False
                        self.log(f"server: local transport cleanup_ok check error during quiesce: {exc!r}")

            bus_fn = self._stop_own_bus if self._stop_own_bus is not None else stop_bus_fn
            if bus_fn is not None:
                self._node_bus_stopped = True
                try:
                    if not bool(_call_bounded(bus_fn, log=self.log, timeout=_rem())):
                        all_stopped = False
                        self.log("server: stop_own_bus returned False during quiesce")
                except Exception as exc:
                    all_stopped = False
                    self.log(f"server: stop_own_bus error during quiesce: {exc!r}")

            # 3. ONLY when every single component, PGID, relay epoch, transport, and bus stopped cleanly:
            #    write best-effort fenced final snapshots and retire leader.json.
            if all_stopped:
                if self._claimed:
                    try:
                        with self.lock:
                            self.state["alive_at"] = time.time()
                            self._save_locked()
                    except (LeadershipLost, OSError, PermissionError):
                        pass
                    if self.gm is not None:
                        try:
                            self.gm.save()
                        except (LeadershipLost, OSError, PermissionError):
                            pass
                        try:
                            self.write_sessions()
                        except (LeadershipLost, OSError, PermissionError):
                            pass
                try:
                    self._retire_leader_record()
                except Exception as exc:
                    retire_exc = exc
                    all_stopped = False
                    if self.transport is not None:
                        self.transport.epoch = None
                    raise
            else:
                if self.transport is not None:
                    self.transport.epoch = None
        finally:
            self._quiesce_ok = all_stopped and retire_exc is None
            self._quiesce_exc = retire_exc
            self._quiesce_done.set()
        return self._quiesce_ok

    def run(self) -> str:
        """Lead until stopped. -> reason it ended. Always quiesces in finally."""
        try:
            why = config_problem()
            if why:
                self.log(f"server: cannot lead: {why}")
                return why
            self.claim()
            if not self.wait_for_quiet():
                return "stopped"
            why = ensure_profile(log=self.log)
            if why:
                self.log(f"server: lark-cli profile not ready: {why}")
                return why
            if self.owner:
                self.start_owner_side()
            else:
                self.log("server: no owner paired yet: groups stay off, only pairing codes are read")
            with self.lock:
                alive_at = self.state.get("alive_at")
                pending_prev = self.state.get("catchup_pending_since")
            if alive_at and pending_prev:
                startup_since = min(float(alive_at), float(pending_prev))
            else:
                startup_since = pending_prev if pending_prev is not None else alive_at
            startup_res = self.catch_up(startup_since)
            if startup_since and startup_res is not None and not getattr(startup_res, "complete", True):
                self._catchup_pending_since = float(startup_since)
                with self.lock:
                    self.state["catchup_pending_since"] = float(startup_since)
                    self._save_locked()
            else:
                through_ms = getattr(startup_res, "through_ms", None)
                done_floor = (through_ms / 1000.0) if through_ms is not None else time.time()
                self._commit_catchup_complete(done_floor)
            self._workers.spawn(self.maintenance, name="maintenance")
            # stepping down or shutting down must not wait for the next event: end the consumer at once
            self._workers.spawn(lambda: (self.stop.wait(), self.stop_consumer()), name="stop-consumer")
            backoff = 10
            while not self.stop.is_set():
                log_path = HERE / f"consumer-{self.me}.log"
                cmd = [common.CLI, "--profile", common.PROFILE, "event", "consume",
                       "im.message.receive_v1", "--as", "bot", "--quiet", "--timeout", "6h"]
                env = common.lark_env()
                launch_done = threading.Event()
                lstarted = threading.Event()
                launch_res = {}
                cgen = 0

                def _launch_consumer(gen=None, lp=log_path, argv=cmd, lenv=env,
                                     ldone=launch_done, lres=launch_res):
                    proc = None
                    pgid = None
                    late_cancel = False
                    try:
                        with self._consumer_lock:
                            if self._consumer_closed or self.stop.is_set() or self._consumer_active_gen != gen:
                                lres["late_cancel"] = True
                                return
                        with common.open_private_append(lp) as err:
                            proc = self.popen(
                                argv, env=lenv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=err, text=True, start_new_session=True,
                            )
                            if proc is not None:
                                try:
                                    pgid = self._consumer_pgid_of(proc)
                                except Exception:
                                    pgid = None
                                # Register ownership immediately before exiting the log context so
                                # any close() or post-spawn exception still retains and reaps proc.
                                with self._consumer_lock:
                                    self._consumer_handles[id(proc)] = (proc, pgid)
                        with self._consumer_lock:
                            if self._consumer_closed or self.stop.is_set() or self._consumer_active_gen != gen:
                                late_cancel = True
                            else:
                                self.consumer = proc
                            lres["proc"] = proc
                            lres["pgid"] = pgid
                            lres["late_cancel"] = late_cancel
                        if late_cancel and proc is not None:
                            self._cleanup_late_consumer(proc, pgid)
                    except BaseException as exc:
                        lres["exc"] = exc
                        with self._consumer_lock:
                            if self._consumer_active_gen == gen:
                                self._consumer_active_gen = None
                            if proc is not None:
                                if id(proc) not in self._consumer_handles:
                                    self._consumer_handles[id(proc)] = (proc, pgid)
                                if self.consumer is proc:
                                    self.consumer = None
                        if proc is not None:
                            self._cleanup_late_consumer(proc, pgid)
                    finally:
                        with self._consumer_lock:
                            self._consumer_launchers.pop(gen, None)
                            self._consumer_launching = bool(self._consumer_launchers)
                            if not self._consumer_launching:
                                self._consumer_launch_done.set()
                        ldone.set()

                with self._consumer_lock:
                    if self._consumer_closed or self.stop.is_set():
                        break
                    self._consumer_gen += 1
                    cgen = self._consumer_gen
                    self._consumer_active_gen = cgen
                    lthread = threading.Thread(
                        target=_launch_consumer,
                        kwargs={"gen": cgen},
                        daemon=True,
                        name=f"consumer-launch-{cgen}",
                    )
                    self._consumer_launchers[cgen] = (lthread, lstarted, launch_done)
                    self._consumer_launching = True
                    self._consumer_launch_done.clear()
                try:
                    lthread.start()
                except Exception:
                    with self._consumer_lock:
                        self._consumer_launchers.pop(cgen, None)
                        if self._consumer_active_gen == cgen:
                            self._consumer_active_gen = None
                        self._consumer_launching = bool(self._consumer_launchers)
                        if not self._consumer_launching:
                            self._consumer_launch_done.set()
                    launch_done.set()
                    raise
                finally:
                    lstarted.set()

                while not self.stop.is_set():
                    if launch_done.wait(0.01):
                        break
                if self.stop.is_set():
                    break
                if "exc" in launch_res:
                    raise launch_res["exc"]
                if launch_res.get("late_cancel"):
                    break
                proc = launch_res.get("proc")
                pgid = launch_res.get("pgid")
                if proc is None:
                    break
                started = time.time()
                self.log(f"server: consumer started on {self.me}")
                for line in _iter_consumer_lines(proc.stdout, self.stop):
                    if self.stop.is_set():
                        break
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(ev, dict):
                        try:
                            self.route(ev)
                        except Exception as exc:
                            self.log(f"server: event error: {exc!r}")
                if self.stop.is_set():
                    break
                rc = _wait_consumer_interruptible(proc, self.stop)
                if self.stop.is_set() or rc is None:
                    break
                if proc.poll() is not None and (pgid is None or not relay._pgroup_alive(pgid)):
                    out_s = getattr(proc, "stdout", None)
                    if out_s is not None and hasattr(out_s, "close"):
                        try:
                            out_s.close()
                        except Exception:
                            pass
                    with self._consumer_lock:
                        cur = self._consumer_handles.get(id(proc))
                        if cur is not None and cur[0] is proc and cur[1] == pgid:
                            del self._consumer_handles[id(proc)]
                        if self.consumer is proc:
                            self.consumer = None
                alive = time.time() - started
                backoff = 10 if alive > 600 else min(backoff * 2, 300)
                self.log(f"server: consumer exited (code {rc}) after {alive:.0f}s; again in {backoff}s")
                self.wait(backoff)
            return "stopped"
        finally:
            quiesced = False
            try:
                quiesced = self.quiesce(stop_bus_fn=stop_bus)
            finally:
                if not getattr(self, "_node_bus_stopped", False):
                    try:
                        q_dl = getattr(self, "_quiesce_deadline", None)
                        rem = 0.0 if q_dl is not None and time.monotonic() >= q_dl else (
                            max(0.0, q_dl - time.monotonic()) if q_dl is not None else QUIESCE_TIMEOUT
                        )
                        _call_bounded(stop_bus, log=self.log, timeout=rem)
                    except Exception as exc:
                        self.log(f"server: stop_bus error: {exc!r}")
            if not quiesced:
                self.log("server: leader did not reach full quiescence")


def _render(item) -> str:
    """Text of a message from the history API (bridge.py's render)."""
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


# ------------------------------------------------------------------ the node process
def this_node(nodes_by_host=None) -> str:
    table = nodes_by_host or common.setting("SERVER_NODES") or {}
    return clusters.node_for_host(table, socket.gethostname())


def config_problem() -> str:
    """Why this deployment must not connect to Lark at all ("" when it may)."""
    app_id = common.setting("APP_ID") or ""
    if not _APP_ID.match(app_id):
        return "no_app_id"
    if app_id and app_id == common.setting("MAC_APP_ID"):
        return "mac_app_id"  # would split the Mac bot's events with the Mac bridge
    if not common.setting("SERVER_NODES"):
        return "no_nodes"
    return ""


def run_node(me, root=ROOT, *, stop=None, log=common.log, leader_factory=Leader, relay_factory=relay.Relay,
             bus=bus_state, stop_own_bus=stop_bus, heartbeat_every=HEARTBEAT_EVERY, leader_poll=LEADER_POLL,
             leader_cooldown=300) -> int:
    nodes = list(common.setting("SERVER_NODES") or {})
    if me not in nodes:
        log(f"server: {me} is not one of {nodes}")
        return 2
    stop = stop or threading.Event()
    mine = node_lock(root, me)
    if not mine.try_acquire():
        log(f"server: another process already runs as {me}")
        return 3
    status = {"leader": False}
    relay_obj = None
    transport = None
    relay_thread = None
    heartbeat_thread = None
    relay_stop = threading.Event()
    node_rc = 0
    last_quiesce_deadline = None
    try:
        stop_own_bus(log=log)  # a bus a crashed process of this node left behind
        relay_obj = relay_factory(root, me, log=log)
        if hasattr(relay_obj, "set_shutdown_timeout"):
            try:
                relay_obj.set_shutdown_timeout(QUIESCE_TIMEOUT)
            except Exception:
                pass
        relay_thread = threading.Thread(target=relay_obj.serve, args=(relay_stop,), daemon=True, name="relay")
        relay_thread.start()

        def beat():
            while not stop.is_set():
                try:
                    state = bus()
                    if state == "running" and not status["leader"]:
                        stop_own_bus(log=log)
                        state = bus()
                    relay.write_heartbeat(root, me, leader=status["leader"], bus=state,
                                          clusters=relay.clusters_hash())
                except Exception as exc:
                    log(f"server: heartbeat error: {exc!r}")
                stop.wait(heartbeat_every)
        heartbeat_thread = threading.Thread(target=beat, daemon=True, name="heartbeat")
        heartbeat_thread.start()
        lead = leader_lock(root)
        transport = relay.Transport(root, me, nodes)
        problem = config_problem()
        if problem:  # keep serving this node's sessions; another node (or a fixed config) leads
            log(f"server: {me} will not lead: {problem}")
        not_before = 0.0
        while not stop.is_set():
            if not problem and time.time() >= not_before and lead.try_acquire():
                status["leader"] = True
                log(f"server: {me} leads")
                inner = threading.Event()
                fwd_done = threading.Event()

                def _forward_stop():
                    while not fwd_done.is_set():
                        if stop.wait(0.02):
                            inner.set()
                            return
                fwd_thread = threading.Thread(target=_forward_stop, daemon=True, name="stop-fwd")
                fwd_thread.start()
                leader_obj = None
                quiesced = True
                why = "stopped"
                try:
                    leader_obj = leader_factory(me, nodes, root, stop=inner, transport=transport, log=log)
                    if hasattr(leader_obj, "attach_node_shutdown"):
                        leader_obj.attach_node_shutdown(relay_obj=relay_obj, stop_own_bus=stop_own_bus)
                    why = leader_obj.run()
                except Exception as exc:
                    why = f"crash:{exc!r}"
                finally:
                    inner.set()
                    fwd_done.set()
                    fwd_thread.join()
                    old_epoch = getattr(leader_obj, "epoch", "") if leader_obj is not None else ""
                    if leader_obj is not None and hasattr(leader_obj, "quiesce"):
                        try:
                            quiesced = bool(leader_obj.quiesce())
                        except Exception as exc:
                            log(f"server: quiesce failed: {exc!r}")
                            quiesced = False
                            if not why.startswith("crash:"):
                                why = f"crash:{exc!r}"
                    q_deadline = getattr(leader_obj, "_quiesce_deadline", None) if leader_obj is not None else None
                    if q_deadline is None:
                        raw_qt = getattr(leader_obj, "_quiesce_timeout", None) if leader_obj is not None else None
                        eff_qt = QUIESCE_TIMEOUT if raw_qt is None else max(0.0, float(raw_qt))
                        q_deadline = time.monotonic() + eff_qt
                    last_quiesce_deadline = q_deadline

                    def _inner_rem() -> float:
                        return max(0.0, q_deadline - time.monotonic())

                    if not getattr(leader_obj, "_node_relay_drained", False):
                        if old_epoch and hasattr(relay_obj, "cancel_epoch"):
                            try:
                                if not bool(_call_bounded(relay_obj.cancel_epoch, old_epoch, timeout=_inner_rem())):
                                    quiesced = False
                                    log("server: relay cancel_epoch returned failure")
                            except Exception as exc:
                                quiesced = False
                                log(f"server: relay cancel_epoch error: {exc!r}")
                        if hasattr(relay_obj, "cleanup_ok"):
                            try:
                                if not bool(relay_obj.cleanup_ok):
                                    quiesced = False
                                    log("server: relay cleanup_ok is False")
                            except Exception as exc:
                                quiesced = False
                                log(f"server: relay cleanup_ok error: {exc!r}")
                    if not getattr(leader_obj, "_node_transport_drained", False):
                        if hasattr(transport, "drain_connections"):
                            try:
                                if not bool(_call_bounded(transport.drain_connections, timeout=_inner_rem())):
                                    quiesced = False
                                    log("server: transport drain_connections returned failure")
                            except Exception as exc:
                                quiesced = False
                                log(f"server: transport drain_connections error: {exc!r}")
                        elif hasattr(transport, "retry_unreaped"):
                            try:
                                if not bool(_call_bounded(transport.retry_unreaped, timeout=_inner_rem())):
                                    quiesced = False
                                    log("server: transport retry_unreaped returned failure")
                            except Exception as exc:
                                quiesced = False
                                log(f"server: transport retry_unreaped error: {exc!r}")
                        if hasattr(transport, "cleanup_ok"):
                            try:
                                if not bool(transport.cleanup_ok):
                                    quiesced = False
                                    log("server: transport cleanup_ok is False")
                            except Exception as exc:
                                quiesced = False
                                log(f"server: transport cleanup_ok error: {exc!r}")
                    status["leader"] = False
                    transport.epoch = None
                    if not getattr(leader_obj, "_node_bus_stopped", False):
                        try:
                            if not bool(_call_bounded(stop_own_bus, log=log, timeout=_inner_rem())):
                                quiesced = False
                                log("server: stop_own_bus returned failure")
                        except Exception as exc:
                            quiesced = False
                            log(f"server: stop_own_bus error: {exc!r}")
                    if quiesced:
                        lead.release()
                    else:
                        log(f"server: {me} failed to quiesce cleanly; holding leader lock until process exit")
                log(f"server: {me} stopped leading ({why})")
                if not quiesced or why.startswith("crash:") or (why == "stopped" and not stop.is_set()):
                    node_rc = 1  # stepped down, crashed, or noncooperative worker: fail node under supervision
                    break
                if why != "stopped":
                    last_quiesce_deadline = None
                    not_before = time.time() + leader_cooldown  # e.g. lark-cli not set up yet: not in a tight loop
            stop.wait(leader_poll)
    finally:
        outer_deadline = (
            last_quiesce_deadline if last_quiesce_deadline is not None
            else (time.monotonic() + QUIESCE_TIMEOUT)
        )
        if relay_obj is not None and hasattr(relay_obj, "set_shutdown_deadline"):
            try:
                relay_obj.set_shutdown_deadline(outer_deadline)
            except Exception:
                pass
        relay_stop.set()
        stop.set()
        outer_join_deadline = max(outer_deadline, time.monotonic() + 0.05)
        if relay_thread is not None and relay_thread.ident is not None:
            relay_thread.join(timeout=max(0.0, outer_join_deadline - time.monotonic()))
            if relay_thread.is_alive():
                node_rc = 1
                log("server: relay thread did not exit within shutdown deadline")
        if heartbeat_thread is not None and heartbeat_thread.ident is not None:
            heartbeat_thread.join(timeout=max(0.0, outer_join_deadline - time.monotonic()))
            if heartbeat_thread.is_alive():
                node_rc = 1
                log("server: heartbeat thread did not exit within shutdown deadline")
        if relay_obj is not None and hasattr(relay_obj, "cleanup_ok") and not bool(relay_obj.cleanup_ok):
            node_rc = 1
        if transport is not None and hasattr(transport, "cleanup_ok") and not bool(transport.cleanup_ok):
            node_rc = 1
        mine.release()
    return node_rc


def sessions_text(path=None) -> str:
    data = common.read_json(path or SESSIONS, {}) or {}
    rows = data.get("sessions") or []
    if not isinstance(data.get("at"), (int, float)):
        return "还没有会话列表（服务器桥的主节点还没写过）。"
    age = time.time() - data["at"]
    lines = [f"服务器上的会话（主节点 {data.get('leader')}，{age:.0f} 秒前）："]
    for r in rows:
        bits = [r.get("kind") or "claude", r.get("status") or "unknown"]
        if r.get("bare"):
            bits.append("裸 ssh：只能 /move-herdr")
        bits.append("群：" + {"active": "有", "none": "没有"}.get(r.get("group"), str(r.get("group"))))
        if r.get("input") is not None:
            bits.append("可派活" if r["input"] else "只出不进（群主发 /input on 才能派活）")
        lines.append(f"- {r.get('key')}  {r.get('cwd') or ''}  （{'，'.join(bits)}）")
    if not rows:
        lines.append("（没有）")
    if age > 120:
        lines.append("\n⚠️ 列表已经超过 2 分钟没更新，主节点可能在换班。")  # a paragraph, not part of the last item
    return "\n".join(lines)


def status_text(root=ROOT) -> str:
    lines = []
    st, info, _ = relay.read_leader_status(root)
    active_node = info.get("node") if st == "active" and isinstance(info, dict) else None
    for node in common.setting("SERVER_NODES") or {}:
        hb = relay.read_heartbeat(root, node) or {}
        age = time.time() - hb["at"] if isinstance(hb.get("at"), (int, float)) else None
        mark = "（主）" if active_node == node and hb.get("leader") else ""
        lines.append(f"{node}{mark}：" + ("没有心跳" if age is None else
                                          f"心跳 {age:.0f} 秒前，事件总线 {hb.get('bus')}，pid {hb.get('pid')}"))
    return "\n".join(lines)


# ------------------------------------------------------------------ the server's config.py and execution manifest
_TOOL_DEFAULTS = {"LARK_CLI": "lark-cli", "CLAUDE": "claude", "AGY": "agy"}
_SERVER_WORKDIR_EXPR = "~/lark-bridge-frontdesk"


def _normalize_server_tool_settings(tools: dict = None) -> dict:
    """Single source of normalized path expressions for server config.py and frontdesk-exec.json."""
    import server_frontdesk_exec as sfx
    exprs = {"WORKDIR": _SERVER_WORKDIR_EXPR}
    for key, name in _TOOL_DEFAULTS.items():
        value = (tools or {}).get(key)
        if value is None:
            exprs[key] = f"~/.local/bin/{name}"
        else:
            if (not isinstance(value, str) or not value.startswith("/")
                    or not sfx.validate_manifest_path(value)
                    or "'" in value or '"' in value or "\\" in value):
                raise ValueError("tools")
            exprs[key] = value
    return exprs


def _format_config_path_expr(expr: str, *, as_str: bool = True) -> str:
    if expr.startswith("~/"):
        rel = expr[2:]
        return f'str(_HOME / "{rel}")' if as_str else f'_HOME / "{rel}"'
    return repr(expr) if as_str else f"Path({expr!r})"


def _tool_paths(tools: dict = None, *, normalized: dict = None) -> dict:
    """Format the normalized tool path expressions for server config.py."""
    exprs = normalized if normalized is not None else _normalize_server_tool_settings(tools)
    return {key: _format_config_path_expr(exprs[key], as_str=True) for key in _TOOL_DEFAULTS}


def default_frontdesk_node(nodes: dict) -> str:
    """The gateway node when there is one (the front desk's turns, spawns and access-gate calls stay there), else the
    first node."""
    gw = sorted(set(clusters.safe_gateways().values()) & set(nodes or {}))
    return gw[0] if gw else (sorted(nodes)[0] if nodes else "")


def local_tz_name(localtime: str = "/etc/localtime") -> str:
    """This machine's IANA time zone name ("Region/City") from the /etc/localtime link; "" when it can't be told."""
    real = os.path.realpath(localtime)
    if "zoneinfo/" not in real:
        return ""
    name = real.split("zoneinfo/", 1)[1]
    return name if re.match(r"^[A-Za-z_]+(/[A-Za-z0-9_+-]+){0,2}$", name) else ""


def render_config(app_id: str, nodes: dict, bot_name: str = "", mac=None, input_default: bool = False,
                  frontdesk_node: str = "", tools: dict = None, with_manifest: bool = False):
    """config.py (and when with_manifest=True, paired frontdesk-exec.json dict) of the deployed copy on the server.
    Nothing secret: the App Secret stays in server-app.json and lark-cli's own store; the owner's open_id under the
    new app comes from secure promotion-time reading of server-owner.json."""
    import server_frontdesk_exec as sfx
    mac = mac or __import__("config")
    mac_app = str(getattr(mac, "APP_ID", "") or "")
    if not _APP_ID.match(app_id or "") or app_id == mac_app:
        raise ValueError("app_id")
    if not nodes or not all(_NODE.match(n) and _HOSTNAME.match(h) for n, h in nodes.items()):
        raise ValueError("nodes")
    frontdesk_node = frontdesk_node or default_frontdesk_node(nodes)
    if frontdesk_node not in nodes or not isinstance(input_default, bool):
        raise ValueError("frontdesk_node")
    if bot_name and (len(bot_name) > 40 or any(c in bot_name for c in "\\'\"\n\r")):
        raise ValueError("bot_name")
    keep = {k: getattr(mac, k) for k in ("FRONTDESK_MODEL", "FRONTDESK_EFFORT", "NEW_SESSION_MODEL",
                                         "NEW_SESSION_EFFORT", "NEW_CODEX_MODEL", "NEW_CODEX_EFFORT",
                                         "NEW_AGY_MODEL", "NEW_AGY_EFFORT", "CODEX_EXTRA_ARGS", "AGY_EXTRA_ARGS",
                                         "CLAUDE_PERMISSION_ARGS", "FRONTDESK_KIND", "FRONTDESK_AGY_MODEL",
                                         "FRONTDESK_AGY_EFFORT", "FRONTDESK_AGY_TIMEOUT", "LARK_BRAND") if hasattr(mac, k)}
    copied = "".join(f"{k} = {v!r}\n" for k, v in keep.items())
    tz = str(getattr(mac, "DISPLAY_TZ", "") or "") or local_tz_name()
    gate = getattr(mac, "ACCESS_GATE", None)
    gate = gate if isinstance(gate, dict) else {}
    norm = _normalize_server_tool_settings(tools)
    paths = _tool_paths(normalized=norm)
    workdir_expr = _format_config_path_expr(norm["WORKDIR"], as_str=False)
    manifest = {
        "version": sfx.MANIFEST_VERSION,
        "claude_bin": norm["CLAUDE"],
        "agy_bin": norm["AGY"],
        "workdir": norm["WORKDIR"],
        "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
    }
    ok, manifest, why = sfx.validate_manifest(manifest)
    if not ok:
        raise ValueError(f"manifest:{why}")
    config_text = f'''"""Settings of the server bridge, written by server_bridge.py render-config. Nothing secret here:
the App Secret is in ~/.config/lark-bridge/server-app.json (server_bot_setup.py) and lark-cli's own store."""
import socket as _socket
from pathlib import Path

_HOME = Path.home()
# Hosts, owners and how they are reached come from clusters.json next to this file (template: clusters.example.json)
import clusters as _clusters
SERVER_NODES = _clusters.safe_server_nodes()  # node label -> hostname (the cluster this bridge runs on)
NODE = _clusters.node_for_host(SERVER_NODES, _socket.gethostname())

# Lark: the server's own bot, never the Mac's (MAC_APP_ID is refused)
LARK_CLI = {paths["LARK_CLI"]}
LARK_PROFILE = "lark-bridge-server"
LARK_CONFIG_DIR = str(_HOME / ".config/lark-bridge/lark-cli" / (NODE or "unknown"))  # one per node: bus.sock
APP_ID = {app_id!r}
MAC_APP_ID = {mac_app!r}
MAC_BOT_NAME = {str(getattr(mac, "BOT_NAME", "") or "")!r}  # how the Mac's bot is called in this bot's replies
USER_OPEN_ID = ""  # loaded securely from ~/.config/lark-bridge/server-owner.json on leader promotion and helper startup
BOT_NAME = {bot_name!r}

# Claude Code and the other agents on the nodes
CLAUDE = {paths["CLAUDE"]}
AGY = {paths["AGY"]}  # the agy front desk (/frontdesk agy) and /quota
WORKDIR = {workdir_expr}
DISPLAY_TZ = {tz!r}  # times shown to the user (/quota) in the user's own time zone, not the server's
PARENT_SESSION = ""
{copied}
# Sessions: every host whose groups this bot owns (clusters.json groups_by: server). This cluster's nodes are reached
# through server_relay, the others over ssh from their gateway node (reach.server: ssh@<node>), never both
# bridges for one host.
REMOTE_HOSTS = _clusters.safe_owned_hosts("server")
# Hosts whose new sessions get groups by themselves (auto_group); others only by /group in a DM.
REMOTE_GROUPS = _clusters.safe_auto_group("server")
# Groups take no input until the owner sends /input on (the default for remote groups). True: input open from the start.
REMOTE_INPUT_DEFAULT = {input_default!r}
FRONTDESK_NODE = {frontdesk_node!r}  # where the front desk's claude -p turns run (server_frontdesk.py)
WORKDOC_FOLDER_TOKEN = ""
REDACT_FILES = []
FFMPEG = "ffmpeg"
ASR_MODULE = ""  # voice messages are not handled on the server
# The site's ssh access control (access_gate.py), copied from the Mac's local config: {{}} = plain ssh
ACCESS_GATE = {gate!r}
'''
    return (config_text, manifest) if with_manifest else config_text


import clusters  # noqa: E402
CLUSTER_NODES = clusters.safe_server_nodes()  # {node: hostname}, from clusters.json ({} without a usable one)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--node", required=True)
    sub.add_parser("status")
    sub.add_parser("sessions")
    sub.add_parser("whoami")
    sub.add_parser("mac-request", help="the Mac front desk's request on stdin (remote_agent server_request only)")
    c = sub.add_parser("render-config")
    c.add_argument("--app-id", required=True)
    c.add_argument("--bot-name", default="")
    a = ap.parse_args(argv)
    if a.cmd == "render-config":
        sys.stdout.write(render_config(a.app_id, CLUSTER_NODES, a.bot_name))
        return 0
    if a.cmd == "status":
        print(status_text())
        return 0
    if a.cmd == "sessions":
        print(sessions_text())
        return 0
    if a.cmd == "whoami":
        print(this_node())
        return 0
    if a.cmd == "mac-request":
        import server_macdesk
        try:
            payload = json.loads(sys.stdin.read() or "{}")
            out = server_macdesk.handle(payload)
        except Exception as exc:
            out = {"ok": False, "reason": f"mac_request_error:{type(exc).__name__}"}
            common.log(f"server: mac-request error: {exc!r}")
        print(json.dumps(out, ensure_ascii=False))
        return 0
    why = clusters.problem()
    if why:  # never guess which hosts this bot owns: two owners would split groups
        msg = clusters.MISSING_HINT.format(why=why)
        print(msg, file=sys.stderr)
        common.log(f"server: not starting: {msg}")
        return 2
    actual = this_node()
    if actual != a.node:
        print(f"这台机器是 {actual or '（不在 SERVER_NODES 里）'}，不是 {a.node}。")
        return 2
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGHUP, lambda *_: stop.set())
    return run_node(a.node, stop=stop)


if __name__ == "__main__":
    sys.exit(main())
