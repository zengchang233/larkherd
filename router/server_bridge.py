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
import fcntl
import json
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import access_gate  # noqa: E402
import common  # noqa: E402
import config  # noqa: E402
import frontdesk_engine as fde  # noqa: E402
import quoted  # noqa: E402
import remote  # noqa: E402
import remote_agent  # noqa: E402
import server_pairing  # noqa: E402
import server_relay as relay  # noqa: E402
from herdr_adapter import AdapterError  # noqa: E402

ROOT = relay.ROOT
STATE = HERE / "server_state.json"
SESSIONS = HERE / "server_sessions.json"   # what the leader sees, for the front desk (`server_bridge.py sessions`)
HEARTBEAT_EVERY = 10
LEADER_POLL = 5
BUS_GIVE_UP = 600     # a node that went silent while its bus ran: after this long, assume the bus died with it
CATCHUP_EVERY = 5 * 60
PROGRESS_EVERY = 20 * 60
FS_GIVE_UP = 60       # the shared folder unreadable this long: step down (another node may be leading by now)
_APP_ID = re.compile(r"^cli_[A-Za-z0-9]{8,40}$")
_HOSTNAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.\-]{0,62}$")
_NODE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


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


def stop_bus(run=subprocess.run, log=common.log) -> bool:
    """Stop this node's bus for the server bot. --force: lark-cli keeps a bus running after its consumers are gone
    ("orphan bus", `event status --help`, 1.0.69), and it refuses or times out without it; this node's own consumer
    is always stopped first, and a node that does not lead never has one."""
    cfg = Path(common.setting("LARK_CONFIG_DIR"))
    if not (cfg / "config.json").exists():
        return True  # never configured on this node: nothing can be running
    try:
        res = run([common.CLI, "--profile", common.PROFILE, "event", "stop", "--app-id", common.setting("APP_ID"),
                   "--force", "--json"], env=common.lark_env(), capture_output=True, text=True, timeout=30)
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


def build_groups(transport, stop, log=common.log, owner=None):
    import cards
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
    owner = owner or common.setting("USER_OPEN_ID") or ""
    backend = remote_backend.RemoteBackend(hosts, owner=owner, log=log, link_factory=link, run=transport.run,
                                           notices=server_notices(), fetch_here=outside)
    backend.start(stop)
    adapter = remote_backend.CompositeAdapter(NullAdapter(), remote_backend.RemoteAdapter(backend))
    gm = groups.GroupManager(adapter, owner=owner, bot_name=common.setting("BOT_NAME", ""),
                             send_card=common.send_card, patch_card=cards.patch)
    gm.cleanup_test = lambda path, host=None: testdirs.cleanup(path, host, run=transport.run)
    import group_style
    gm.style = group_style.Style(log=log)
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
    """The Lark side, on whichever node holds the leader lock."""

    def __init__(self, me, nodes, root=ROOT, *, stop, transport, log=common.log, popen=subprocess.Popen,
                 build=build_groups, quiet=others_quiet, sleep=None, pairing=None, frontdesk=None):
        self.me, self.nodes, self.root, self.stop = me, list(nodes), Path(root), stop
        self.transport, self.log, self.popen, self.build, self.quiet = transport, log, popen, build, quiet
        self.wait = sleep or stop.wait
        self.owner = common.setting("USER_OPEN_ID") or ""
        self.state = common.read_json(STATE, {}) or {}
        self.seen = list(self.state.get("seen") or [])
        self.lock = threading.Lock()
        self.work: "queue.Queue[dict]" = queue.Queue()
        self.gm = None
        self.consumer = None
        self.epoch = f"{me}:{os.getpid()}:{int(time.time())}"
        self.pairing = pairing or server_pairing.Desk()
        self.turns: "queue.Queue[dict]" = queue.Queue()
        self.desk = None
        self.dm_files = None
        self.dm_quotes = None
        self.frontdesk_factory = frontdesk

    # -------------------------------------------------- bookkeeping shared with the next leader
    def save(self):
        self.state["seen"] = self.seen[-2000:]
        common.write_json(STATE, self.state)

    def accept(self, mid) -> bool:
        with self.lock:
            if not mid or mid in self.seen:
                return False
            self.seen.append(mid)
            self.save()
            return True

    def claim(self):
        relay.private_dir(self.root)
        relay.write_atomic(self.root / "leader.json", json.dumps({"node": self.me, "pid": os.getpid(),
                                                                  "epoch": self.epoch, "since": time.time()}).encode())

    def still_leading(self) -> bool:
        info = relay.read_json(self.root / "leader.json")
        return isinstance(info, dict) and info.get("epoch") == self.epoch

    # -------------------------------------------------- events
    def route(self, ev):
        mid = ev.get("message_id") or ev.get("id")
        if ev.get("chat_type") == "group":
            if self.gm and self.accept(mid):
                self.work.put(ev)
            return "group"
        if ev.get("chat_type") != "p2p":
            return "ignored"
        sender = ev.get("sender_id")
        if not self.owner:
            if ev.get("message_type") not in (None, "text") or not self.accept(mid):
                return "not_owner"
            return self.try_pairing(sender, ev.get("chat_id"), (ev.get("content") or "").strip())
        if sender != self.owner:
            return "not_owner"
        if ev.get("chat_id") and self.state.get("p2p_chat_id") != ev["chat_id"]:
            self.state["p2p_chat_id"] = ev["chat_id"]
            self.save()
        if not self.accept(mid):
            return "seen"
        self.handle_dm(mid, ev.get("message_type"), (ev.get("content") or "").strip(), parent=ev.get("reply_to"))
        return "dm"

    def try_pairing(self, sender, chat_id, text):
        outcome, reply = self.pairing.check(sender, chat_id, text)
        if reply:
            common.send(reply, user_id=sender)
        if outcome != "paired":
            if outcome == "wrong":
                self.log("server: a pairing code did not match (or the code is spent / expired)")
            return "not_owner"
        self.log("server: paired with the owner")
        self.owner = sender
        config.USER_OPEN_ID = common.USER_OPEN_ID = sender  # attachments.py and send() defaults read these
        if chat_id:
            self.state["p2p_chat_id"] = chat_id
            self.save()
        self.start_owner_side()
        return "paired"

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
        self.log(f"server: front desk card refused ({str(err)[:240]}); sent as text")
        common.send(fallback, user_id=self.owner, progress=progress)

    def send_quota(self, prefix=""):
        """/quota, /usage and the menu's 额度: weekly quota left on the CLIs as logged in here (quota.py; no model turn)."""
        import quota
        try:
            body = quota.text(quota.collect(), prefix=prefix)
        except Exception as exc:  # report and keep serving
            self.log(f"server: quota failed: {exc!r}")
            self.say(prefix + f"额度没查到（{type(exc).__name__}）。")
            return
        mid, err = common.send_card(quota.card(body), user_id=self.owner)
        if not mid:
            self.log(f"server: quota card refused ({str(err)[:240]}); sent as text")
            self.say("【每周剩余额度】\n" + body)

    def handle_dm(self, mid, mtype, text, prefix="", parent=None):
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
            threading.Thread(target=self.send_quota, args=(prefix,), daemon=True).start()  # ~10 s: off the loop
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
            self.say(prefix + f"没发起成：{type(exc).__name__} {exc}"[:300])
            return
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        shown = [ln for ln in lines if "http" in ln or access_gate.is_refusal_line(ln) or "code" in ln.lower()]
        if shown:
            self.say(prefix + f"{g}的批准请求（原样）：\n" + "\n".join(shown[:6]) + "\n" + access_gate.renew_reply())
        else:
            self.say(prefix + f"{g}没给出批准链接" + (f"，最后一行：{lines[-1][:200]}" if lines else "") + "。")

    def enqueue(self, text, mid, prefix=""):
        pending = self.turns.qsize() + (1 if self.desk and self.desk.busy() else 0)
        item = {"text": text, "mid": mid, "at": time.time()}
        with self.lock:  # on disk before the reply: a leader lost right here leaves it for the next one
            self.state.setdefault("queued", []).append(item)
            self.save()
        self.turns.put(item)
        self.say_fd(prefix + ("收到，开始处理。" if pending == 0 else f"收到，排在当前任务后面（前面还有 {pending} 个）。"),
                    self.desk_kind())  # the engine that will take it

    def turn_worker(self):
        while not self.stop.is_set():
            try:
                item = self.turns.get(timeout=1)
            except queue.Empty:
                continue
            done = threading.Event()

            def progress():
                while not done.wait(PROGRESS_EVERY):
                    self.say_fd("还在处理中。\n" + self.desk.status(self.turns.qsize()), self.desk_kind(running=True),
                                progress=True)
            threading.Thread(target=progress, daemon=True).start()
            with self.lock:
                self.state["turn"] = {"text": item["text"][:80], "at": item["at"], "mid": item.get("mid")}
                self.state["queued"] = [q for q in self.state.get("queued") or [] if q.get("mid") != item.get("mid")]
                self.save()
            try:
                reply = self.desk.run(item["text"])
            except Exception as exc:
                reply = f"运行出错：{type(exc).__name__}: {str(exc)[:300]}"
                self.log(f"server: front desk error: {exc!r}")
            done.set()
            if self.stop.is_set() and self.desk.cancelled:
                return  # cut off by a leader change: the next leader tells the user (state["turn"] stays)
            self.state.pop("turn", None)
            self.save()
            self.say_fd(reply, getattr(self.desk, "kind", None) or self.desk_kind())  # the engine that ran it

    def start_owner_side(self):
        """Groups, the front desk and private-message files: only once an owner is paired."""
        import attachments
        import server_frontdesk
        if self.gm is None:
            self.gm = self.build(self.transport, self.stop, self.log, self.owner)
            try:
                self.gm.sync(force=True)
            except Exception as exc:
                self.log(f"server: initial group sync error: {exc!r}")
            threading.Thread(target=self.group_loop, daemon=True).start()
            threading.Thread(target=self.group_worker, daemon=True).start()
        if self.desk is None:
            node = common.setting("FRONTDESK_NODE") or self.me
            make = self.frontdesk_factory or (lambda: server_frontdesk.FrontDesk(
                self.state, self.save, server_frontdesk.spawner(self.transport, node, self.root), node=node,
                log=self.log))
            self.desk = make()
            self.dm_files = attachments.DmImages(attachments.images_of,
                                                 lambda text, mid, prefix="": self.enqueue(text, mid, prefix),
                                                 self.say, log=self.log)
            self.dm_quotes = quoted.DmQuotes(self.say, log=self.log)
            threading.Thread(target=self.turn_worker, daemon=True).start()
        cut = self.state.get("turn")
        if cut:  # started by the last leader: whatever it did may have gone out; never run it again by itself
            self.state.pop("turn", None)
            self.save()
            self.say(f"换主节点的时候，前台正在处理「{cut.get('text')}」，被打断了（派出去的活送达未知，可以发 /groups "
                     f"或去对应群里看）。需要的话请再发一次。")
        left = [q for q in self.state.get("queued") or [] if isinstance(q, dict) and q.get("text")]
        if left:  # accepted but never started: safe to run now, in order
            self.say(f"换主节点前还有 {len(left)} 条没开始处理，现在接着处理。")
            for q in left:
                self.turns.put(q)

    def catch_up_dm(self, since):
        """Private messages that arrived while no leader was connected (leader change, restart)."""
        chat = self.state.get("p2p_chat_id")
        if not chat or not since or not self.owner:
            return
        params = {"container_id_type": "chat", "container_id": chat, "start_time": str(int(since) - 30 * 60),
                  "sort_type": "ByCreateTimeAsc", "page_size": 50}
        ok, data, err = common.api("GET", "/open-apis/im/v1/messages", params=params, timeout=60)
        if not ok:
            self.log(f"server: DM catch-up failed: {err}")
            return
        now_ms = int(time.time() * 1000)
        for item in (data or {}).get("items") or []:
            mid = item.get("message_id")
            if (item.get("sender") or {}).get("id") != self.owner or item.get("deleted") or not self.accept(mid):
                continue
            created = int(item.get("create_time") or now_ms)
            if now_ms - created > 24 * 3600 * 1000:
                continue
            stamp = time.strftime("%H:%M", time.localtime(created / 1000))
            self.handle_dm(mid, item.get("msg_type"), _render(item), prefix=f"补收：你 {stamp} 发的这条。",
                           parent=item.get("parent_id"))

    def group_worker(self):
        while not self.stop.is_set():
            try:
                ev = self.work.get(timeout=1)
            except queue.Empty:
                continue
            try:
                if not self.gm.handle(ev):
                    self.log(f"server: ignored group event in unknown chat (sender_type={ev.get('sender_type')})")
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
            except Exception as exc:
                self.log(f"server: group loop error: {exc!r}")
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

    def catch_up(self, since):
        try:
            self.catch_up_dm(since)
        except Exception as exc:
            self.log(f"server: DM catch-up error: {exc!r}")
        if self.gm and since:
            try:
                self.gm.catch_up(int(since * 1000), self.accept)
            except Exception as exc:
                self.log(f"server: group catch-up error: {exc!r}")

    def write_sessions(self):
        """The sessions the leader sees, for the front desk (it cannot ask the leader directly)."""
        if not self.gm:
            return
        import groups
        rows = []
        for a in self.gm.adapter.list_agents():
            key = f"{a.get('workspace_id')}/{a.get('name')}"
            g = self.gm.groups.get(key) or {}
            rows.append({"key": key, "node": a.get("workspace_id"), "kind": a.get("agent"),
                         "sid": (a.get("session_info") or {}).get("sessionId") or None, "cwd":
                         (a.get("session_info") or {}).get("cwd"), "status": a.get("agent_status"),
                         "bare": a.get("bare"), "group": g.get("status") or "none",
                         "input": groups.input_open(g) if g else None})
        common.write_json(SESSIONS, {"at": time.time(), "leader": self.me, "sessions": rows})

    def maintenance(self):
        last_catch, fs_bad_since = time.time(), None
        while not self.stop.wait(15):
            try:
                if not self.still_leading():
                    self.log("server: leader.json names another leader: stepping down")
                    self.stop.set()
                    break
                fs_bad_since = None
                self.state["alive_at"] = time.time()
                self.save()
                if common.outbox_size():
                    common.flush_outbox()
                self.write_sessions()
                if time.time() - last_catch >= CATCHUP_EVERY:
                    self.catch_up(last_catch)
                    last_catch = time.time()
            except OSError as exc:
                fs_bad_since = fs_bad_since or time.time()
                if time.time() - fs_bad_since > FS_GIVE_UP:
                    self.log(f"server: shared folder unreadable for {FS_GIVE_UP}s ({exc!r}): stepping down")
                    self.stop.set()
                    break
            except Exception as exc:
                self.log(f"server: maintenance error: {exc!r}")

    # -------------------------------------------------- lifecycle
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

    def stop_consumer(self):
        """lark-cli is an npm wrapper (node -> binary): signal the whole process group, as bridge.py does."""
        proc = self.consumer
        if proc and proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, TypeError):
                proc.terminate()

    def run(self) -> str:
        """Lead until stopped. -> reason it ended."""
        why = config_problem()
        if why:
            self.log(f"server: cannot lead: {why}")
            return why
        self.claim()
        if self.transport is not None:  # relayed connections carry it; nodes end them once another leader claims
            self.transport.epoch = self.epoch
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
        self.catch_up(self.state.get("alive_at"))
        threading.Thread(target=self.maintenance, daemon=True).start()
        # stepping down or shutting down must not wait for the next event: end the consumer at once
        threading.Thread(target=lambda: (self.stop.wait(), self.stop_consumer()), daemon=True).start()
        backoff = 10
        while not self.stop.is_set():
            with open(HERE / f"consumer-{self.me}.log", "a") as err:
                self.consumer = self.popen([common.CLI, "--profile", common.PROFILE, "event", "consume",
                                            "im.message.receive_v1", "--as", "bot", "--quiet", "--timeout", "6h"],
                                           env=common.lark_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                           stderr=err, text=True, start_new_session=True)
            started = time.time()
            self.log(f"server: consumer started on {self.me}")
            for line in self.consumer.stdout:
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
            rc = self.consumer.wait()
            alive = time.time() - started
            backoff = 10 if alive > 600 else min(backoff * 2, 300)
            self.log(f"server: consumer exited (code {rc}) after {alive:.0f}s; again in {backoff}s")
            self.wait(backoff)
        self.stop_consumer()
        if self.desk:
            self.desk.cancel()  # a turn cut off here is announced by the next leader (state["turn"])
        stop_bus(log=self.log)
        self.state["alive_at"] = time.time()
        self.save()
        if self.gm:
            self.gm.save()
        return "stopped"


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
    try:
        stop_own_bus(log=log)  # a bus a crashed process of this node left behind
        relay_obj = relay_factory(root, me, log=log)
        threading.Thread(target=relay_obj.serve, args=(stop,), daemon=True, name="relay").start()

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
        threading.Thread(target=beat, daemon=True, name="heartbeat").start()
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
                threading.Thread(target=lambda: (stop.wait(), inner.set()), daemon=True).start()
                try:
                    why = leader_factory(me, nodes, root, stop=inner, transport=transport, log=log).run()
                except Exception as exc:
                    why = f"crash:{exc!r}"
                status["leader"] = False
                transport.epoch = None
                stop_own_bus(log=log)
                lead.release()
                log(f"server: {me} stopped leading ({why})")
                if why.startswith("crash:") or (why == "stopped" and not stop.is_set()):
                    return 1  # stepped down or crashed: a fresh process (the restart loop) and a fair election
                if why != "stopped":
                    not_before = time.time() + leader_cooldown  # e.g. lark-cli not set up yet: not in a tight loop
            stop.wait(leader_poll)
        return 0
    finally:
        mine.release()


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
    info = relay.read_json(Path(root) / "leader.json") or {}
    for node in common.setting("SERVER_NODES") or {}:
        hb = relay.read_heartbeat(root, node) or {}
        age = time.time() - hb["at"] if isinstance(hb.get("at"), (int, float)) else None
        mark = "（主）" if info.get("node") == node and hb.get("leader") else ""
        lines.append(f"{node}{mark}：" + ("没有心跳" if age is None else
                                          f"心跳 {age:.0f} 秒前，事件总线 {hb.get('bus')}，pid {hb.get('pid')}"))
    return "\n".join(lines)


# ------------------------------------------------------------------ the server's config.py
_TOOL_DEFAULTS = {"LARK_CLI": "lark-cli", "CLAUDE": "claude", "AGY": "agy"}


def _tool_paths(tools: dict = None) -> dict:
    """The config lines for lark-cli, claude and agy: ~/.local/bin/<name> unless an absolute path was found for it
    (install_linux.py looks them up on PATH)."""
    out = {}
    for key, name in _TOOL_DEFAULTS.items():
        value = (tools or {}).get(key)
        if value is not None and (not isinstance(value, str) or not value.startswith("/") or "\n" in value
                                  or "'" in value or '"' in value or "\\" in value):
            raise ValueError("tools")
        out[key] = repr(value) if value else f'str(_HOME / ".local/bin/{name}")'
    return out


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
                  frontdesk_node: str = "", tools: dict = None) -> str:
    """config.py of the deployed copy on the server. Nothing secret: the App Secret stays in server-app.json and
    lark-cli's own store; the owner's open_id under the new app comes from pairing (server-owner.json). Site values
    the Mac's local config holds (the Mac bot's app id, the optional ACCESS_GATE) are copied in, so the repository
    holds none of them."""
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
    paths = _tool_paths(tools)
    return f'''"""Settings of the server bridge, written by server_bridge.py render-config. Nothing secret here:
the App Secret is in ~/.config/lark-bridge/server-app.json (server_bot_setup.py) and lark-cli's own store."""
import json as _json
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
try:
    USER_OPEN_ID = _json.loads((_HOME / ".config/lark-bridge/server-owner.json").read_text()).get("open_id") or ""
except (OSError, ValueError, AttributeError):
    USER_OPEN_ID = ""  # not paired yet
BOT_NAME = {bot_name!r}

# Claude Code and the other agents on the nodes
CLAUDE = {paths["CLAUDE"]}
AGY = {paths["AGY"]}  # the agy front desk (/frontdesk agy) and /quota
WORKDIR = _HOME / "lark-bridge-frontdesk"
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
