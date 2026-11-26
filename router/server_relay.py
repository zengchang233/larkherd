"""Pipes between the server nodes through the shared /home.

The nodes cannot ssh to each other, but they share /home (a shared file system where flock works across nodes:
check yours). The leader talks to the remote agent on another node exactly as the Mac talks to it over ssh: the same
bootstrap and payload on stdin (remote.BOOT / remote.payload), the same JSON lines back. Only the pipe differs: a
connection is a folder.

  ~/.cache/lark-bridge/server/nodes/<node>/conn/<id>/
      in        bytes the leader appends (what ssh stdin would carry)
      in.eof    the leader closed stdin
      kill      the leader wants the process gone
      claimed   the node started the process ({"pid": relay pid})
      out, err  the process's stdout / stderr, appended by the node
      exit      {"rc": n}, written last (tmp + rename), so out and err are complete once it exists
  ~/.cache/lark-bridge/server/nodes/<node>/heartbeat.json   {"node", "pid", "at", "leader", "bus"} every 10 s

Leader side: Transport.popen (Popen-shaped, for remote.HostLink) and Transport.run (subprocess.run-shaped, for
RemoteBackend.write and testdirs.one_shot). Both take the ssh argv remote.command(node) builds and refuse anything
else; the leader's own node gets a plain local child, no folder. Node side: Relay runs what arrives in its own node's
folder, and nothing else. Every folder is 0700 and must be ours and not a link: whatever lands in it gets run.
"""
import errno
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import access_gate  # noqa: E402
import envpolicy  # noqa: E402
import remote  # noqa: E402
import remote_agent  # noqa: E402

ROOT = Path.home() / ".cache" / "lark-bridge" / "server"
POLL = 0.25          # how often each side looks at the shared files
CLAIM_WAIT = 20      # a node that has not picked a connection up by then is not serving
STALE = 90           # a heartbeat older than this: the node's process is gone
GC_AGE = 600         # finished connections nobody collected are removed after this


# ------------------------------------------------------------------ folders and small files
def private_dir(path: Path) -> Path:
    """Create (0700) or accept an existing real directory owned by us; never follow a link."""
    path = Path(path)
    if path.is_symlink():
        raise OSError(errno.ELOOP, "link", str(path))
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if st.st_uid != os.getuid():
        raise OSError(errno.EPERM, "owner", str(path))
    if st.st_mode & 0o077:
        os.chmod(path, 0o700)
    return path


def is_private_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    import stat
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077


def node_dir(root: Path, node: str) -> Path:
    return Path(root) / "nodes" / node


def write_atomic(path: Path, data: bytes):
    tmp = Path(str(path) + f".{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def append(path: Path, data: bytes):
    """Open, append, close: the close is what makes the bytes visible to a reader on another node."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        while data:
            n = os.write(fd, data)
            data = data[n:]
    finally:
        os.close(fd)


def read_bytes(path: Path) -> bytes:
    try:
        return Path(path).read_bytes()
    except OSError:
        return b""


def read_from(path: Path, offset: int, limit: int = 1 << 20) -> bytes:
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            return f.read(limit)
    except FileNotFoundError:
        return b""


def read_json(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def touch(path: Path):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)


# ------------------------------------------------------------------ heartbeats
def write_heartbeat(root: Path, node: str, **info):
    d = private_dir(node_dir(root, node))
    write_atomic(d / "heartbeat.json", json.dumps(dict(info, node=node, pid=os.getpid(), at=time.time())).encode())


def read_heartbeat(root: Path, node: str):
    return read_json(node_dir(root, node) / "heartbeat.json")


def relay_node() -> str:
    """This machine's node label (config.NODE on the server), "" elsewhere."""
    try:
        import common
        return common.setting("NODE") or ""
    except Exception:
        return ""


def clusters_hash() -> str:
    """Short hash of the clusters.json this node reads (heartbeats carry it; the leader owns hosts outside the server cluster
    only while every live node agrees)."""
    import hashlib
    try:
        return hashlib.sha256((HERE / "clusters.json").read_bytes()).hexdigest()[:12]
    except OSError:
        return "missing"


def clusters_agree(root: Path, nodes, now: float = None) -> list:
    """-> live nodes whose heartbeat shows another (or no) clusters hash than this node's; [] when all agree."""
    mine, off = clusters_hash(), []
    for n in nodes:
        hb = read_heartbeat(root, n)
        if isinstance(hb, dict) and (now or time.time()) - float(hb.get("at") or 0) < STALE and \
                hb.get("clusters") != mine:
            off.append(n)
    return off


# ------------------------------------------------------------------ the gateway pause (access-control approvals)
class Gate:
    """One gateway node's pause, on the shared disk so it survives restarts and holds for every process (the
    leader's links and writes, front desk spawns, Mac requests). Set by the first access-gate refusal seen through
    that gateway; cleared only by the person's 「好了」 (server_bridge.bump_approval). While paused nothing new is
    ssh'd through it, so no new approval request is ever started by the bridge. The printed line is kept only until
    the leader has DMed it (take_notice), then dropped: approval codes do not stay on disk or in logs."""

    def __init__(self, root: Path, node: str):
        self.path = Path(root) / "gateways" / f"{node}.json"
        self.node = node

    def _update(self, fn):
        import fcntl
        private_dir(self.path.parent)
        lock = self.path.with_suffix(".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            cur = read_json(self.path) or {}
            new, out = fn(dict(cur))
            if new != cur:
                write_atomic(self.path, json.dumps(new).encode())
            return out
        finally:
            os.close(fd)

    def state(self) -> dict:
        return read_json(self.path) or {}

    def paused(self):
        """-> the refusal kind while paused, else None."""
        return self.state().get("paused")

    def pause(self, kind, line) -> bool:
        """-> True when this refusal paused it (the first one); later ones change nothing."""
        def fn(cur):
            if cur.get("paused"):
                return cur, False
            return dict(cur, paused=kind, line=str(line or "")[:600], noticed=False, since=time.time()), True
        return self._update(fn)

    def take_notice(self):
        """For the leader: {"kind", "line"} once per pause (then the line is dropped from disk), else None."""
        def fn(cur):
            if not cur.get("paused") or cur.get("noticed"):
                return cur, None
            out = {"kind": cur["paused"], "line": cur.get("line") or ""}
            return dict(cur, noticed=True, line=""), out
        return self._update(fn)

    def clear(self) -> bool:
        def fn(cur):
            if not cur.get("paused"):
                return cur, False
            return {"paused": None, "cleared": time.time(), "last": cur.get("paused")}, True
        return self._update(fn)


def gate_for(root: Path, gateways: dict, target: str):
    node = (gateways or {}).get(target)
    return Gate(root, node) if node else None


def gate_check(root: Path, gateways: dict, target: str, rc: int, stderr) -> None:
    """After an ssh through a gateway: an access-gate refusal pauses that gateway (access_gate.py)."""
    gate = gate_for(root, gateways, target)
    if gate is None:
        return
    err = stderr.decode("utf-8", "replace") if isinstance(stderr, (bytes, bytearray)) else str(stderr or "")
    kind, line = remote.classify(rc, err)
    if kind in remote.STOP_RETRYING:
        gate.pause(kind, line)


class GatePaused(OSError):
    pass


def leader_epoch(root: Path):
    info = read_json(Path(root) / "leader.json")
    return info.get("epoch") if isinstance(info, dict) else None


def alive(root: Path, node: str, now: float = None, stale: float = STALE) -> bool:
    hb = read_heartbeat(root, node) or {}
    return isinstance(hb.get("at"), (int, float)) and (now if now is not None else time.time()) - hb["at"] < stale


# ------------------------------------------------------------------ what runs on a node
# Fixed entrypoints only: a connection folder names WHAT to run (spec.json: a kind, and for ssh a
# target), never code. The node starts its own deployed copy of the program; any agent payload a leader-side caller
# writes first (remote.payload, as for ssh) is stripped before it reaches the folder, and for ssh to a host outside
# its cluster the node prepends the payload of ITS OWN deployed remote_agent.py.
ENTRYPOINTS = {"agent": "remote_agent.py", "frontdesk": "server_frontdesk_exec.py"}


def entry_argv(kind="agent"):
    return ["python3", "-u", str(HERE / ENTRYPOINTS[kind])]


def agent_argv():
    return entry_argv("agent")


def known_payloads() -> dict:
    """{payload bytes: kind} of the programs a caller may have put in front of its stdin (remote.payload)."""
    return {remote.payload((HERE / f).read_bytes()): k for k, f in ENTRYPOINTS.items()}


def strip_payload(data: bytes, known: dict):
    """The caller's copy of a program in front of its stdin is dropped, never run (the node starts its own deployed
    entrypoint). -> (kind, the rest): kind names the program when it is one of ours as deployed now, "other" for a
    well-formed payload of another version (a caller still running code from before a deploy; otherwise a write could be
    refused right after a push), ("refused", b"") for a malformed one, (None, data) when there is none."""
    if not data.startswith(remote.MAGIC.encode()):
        return None, data
    for blob, kind in known.items():
        if data.startswith(blob):
            return kind, data[len(blob):]
    head, nl, rest = data.partition(b"\n")
    parts = head.split()
    if not nl or len(parts) != 3 or parts[0] != remote.MAGIC.encode() or not parts[1].isdigit() or \
            len(parts[2]) != 64 or len(rest) < int(parts[1]):
        return "refused", b""
    return "other", rest[int(parts[1]):]


def agent_env(base=None):
    """What the agent would get over ssh: the user's own environment, without the herdr / Claude identity of the tab
    the node process runs in, and with the server bot's credentials chosen for downloads (remote_agent.CRED_ENV)."""
    base = os.environ if base is None else base
    env = {k: v for k, v in base.items()
           if not k.startswith(envpolicy.IDENTITY_PREFIXES) and k not in ("TMUX", "TMUX_PANE")}
    env[remote_agent.CRED_ENV] = "server"
    return env


def ssh_env(base=None):
    """The user's own environment for an ssh this node starts to a host outside its cluster (the user's own
    ~/.ssh/config does the rest), without the herdr / Claude identity of the tab the node process runs in."""
    base = os.environ if base is None else base
    return {k: v for k, v in base.items()
            if not k.startswith(envpolicy.IDENTITY_PREFIXES) and k not in ("TMUX", "TMUX_PANE")}


# Access-gate commands a gateway node may run for the leader (config.ACCESS_GATE, access_gate.command): the person's
# status, and a renewal the person asked for in a DM (/renew). Nothing else, never a login, never a confirmation.
GATE_OPS = ("status", "renew")


def target_of(cmd, nodes) -> str:
    """The node an ssh argv from remote.command() addresses. Anything else is refused: no free commands."""
    kind, node, _ = route(cmd, nodes, {})
    return node


def route(cmd, nodes, gateways):
    """-> ("agent", node, None) for the agent on a server node, ("ssh", gateway node, target) for the agent on a host
    outside the server cluster that only that node reaches (clusters.json reach.server: ssh@<node>). Only the constant
    agent command remote.command() builds is accepted; anything else is refused: no free commands."""
    if not isinstance(cmd, (list, tuple)) or len(cmd) != 6:
        raise ValueError("not_an_agent_command")
    if list(cmd) != remote.command(cmd[3]):
        raise ValueError("not_an_agent_command")
    if cmd[3] in nodes:
        return "agent", cmd[3], None
    if cmd[3] in (gateways or {}) and gateways[cmd[3]] in nodes:
        return "ssh", gateways[cmd[3]], cmd[3]
    raise ValueError("not_an_agent_command")


# ------------------------------------------------------------------ leader side
class _In:
    def __init__(self, proc):
        self.proc = proc
        self.first = True

    def write(self, data: bytes):
        if self.proc.stdin_closed:
            raise ValueError("stdin closed")
        data = bytes(data)
        if self.first:  # the caller's copy of the program never goes into the folder (fixed entrypoints)
            self.first = False
            kind, data = strip_payload(data, self.proc.known)
            if kind == "refused":
                self.proc.kill()
                raise ValueError("unknown payload")
        if data:
            append(self.proc.dir / "in", data)
        return len(data)

    def flush(self):
        pass

    def close(self):
        if not self.proc.stdin_closed:
            self.proc.stdin_closed = True
            try:
                touch(self.proc.dir / "in.eof")
            except OSError:
                pass


class _Out:
    def __init__(self, proc, name):
        self.proc, self.name, self.offset, self.buf = proc, name, 0, b""

    def _pull(self):
        chunk = read_from(self.proc.dir / self.name, self.offset)
        self.offset += len(chunk)
        self.buf += chunk
        return bool(chunk)

    def readline(self) -> bytes:
        while True:
            self._pull()
            nl = self.buf.find(b"\n")
            if nl >= 0:
                line, self.buf = self.buf[:nl + 1], self.buf[nl + 1:]
                return line
            if self.proc.poll() is not None:
                while self._pull():
                    pass
                nl = self.buf.find(b"\n")
                if nl >= 0:
                    line, self.buf = self.buf[:nl + 1], self.buf[nl + 1:]
                    return line
                line, self.buf = self.buf, b""
                return line
            self.proc.sleep(self.proc.poll_every)

    def read(self) -> bytes:
        out = []
        while True:
            line = self.readline()
            if not line:
                return b"".join(out)
            out.append(line)

    def __iter__(self):
        return iter(self.readline, b"")


class _Err:
    def __init__(self, proc):
        self.proc = proc

    def read(self) -> bytes:
        data = read_from(self.proc.dir / "err", 0) + self.proc.note.encode()
        if self.proc.returncode is not None:
            self.proc.cleanup()
        return data


class FsProcess:
    """One connection to the agent on another node, shaped like the subprocess.Popen remote.HostLink expects."""

    def __init__(self, root: Path, node: str, *, poll_every=POLL, clock=time.time, sleep=time.sleep,
                 claim_wait=CLAIM_WAIT, stale=STALE, initial: bytes = b"", eof: bool = False, spec: dict = None,
                 known: dict = None, epoch: str = None):
        self.root, self.node, self.clock, self.sleep = Path(root), node, clock, sleep
        self.known = known if known is not None else known_payloads()
        kind, initial = strip_payload(initial, self.known)
        if kind == "refused":
            raise ValueError("unknown payload")
        # who opened it: the node kills the process when this owner is gone (a dead or replaced leader)
        spec = dict(spec or {"kind": "agent"}, owner={"node": relay_node(), "pid": os.getpid(), "epoch": epoch})
        self.poll_every, self.claim_wait, self.stale = poll_every, claim_wait, stale
        self.returncode, self.pid, self.note, self.stdin_closed = None, None, "", False
        conns = private_dir(node_dir(root, node) / "conn")
        cid = time.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:10]
        tmp = conns / f".{cid}"
        tmp.mkdir(mode=0o700)
        with open(tmp / "in", "wb") as f:
            f.write(initial)
        os.chmod(tmp / "in", 0o600)
        # what the node runs (Relay._argv checks it against its own allowlist); always present
        write_atomic(tmp / "spec.json", json.dumps(spec).encode())
        if eof:
            touch(tmp / "in.eof")
            self.stdin_closed = True
        os.rename(tmp, conns / cid)  # the node only looks at complete folders
        self.dir, self.cid, self.started = conns / cid, cid, clock()
        self.stdin, self.stdout, self.stderr = _In(self), _Out(self, "out"), _Err(self)

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        done = read_json(self.dir / "exit")
        if isinstance(done, dict) and isinstance(done.get("rc"), int):
            self.returncode = done["rc"]
        elif not (self.dir / "claimed").exists():
            if self.clock() - self.started > self.claim_wait:
                self._fail(f"relay: {self.node} 的本机进程没有接这个连接（{self.claim_wait} 秒内）")
        elif not alive(self.root, self.node, self.clock(), self.stale):
            self._fail(f"relay: {self.node} 的本机进程已经 {self.stale} 秒没有心跳")
        return self.returncode

    def _fail(self, note):
        self.note = note + "\n"
        self.returncode = 255
        self.kill()

    def wait(self, timeout=None):
        deadline = None if timeout is None else self.clock() + timeout
        while self.poll() is None:
            if deadline is not None and self.clock() >= deadline:
                raise subprocess.TimeoutExpired("fs-relay", timeout)
            self.sleep(self.poll_every)
        return self.returncode

    def kill(self):
        try:
            touch(self.dir / "kill")
        except OSError:
            pass

    terminate = kill

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)


class _StripIn:
    def __init__(self, raw, known):
        self.raw, self.known, self.first = raw, known, True

    def write(self, data):
        data = bytes(data)
        if self.first:
            self.first = False
            kind, data = strip_payload(data, self.known)
            if kind == "refused":
                raise ValueError("unknown payload")
        return self.raw.write(data) if data else 0

    def flush(self):
        return self.raw.flush()

    def close(self):
        return self.raw.close()


class _Stripped:
    """A local child started from its fixed entrypoint, Popen-shaped for remote.HostLink."""

    def __init__(self, proc, known):
        self._p = proc
        self.stdin = _StripIn(proc.stdin, known) if proc.stdin is not None else None
        self.stdout, self.stderr, self.pid = proc.stdout, proc.stderr, proc.pid

    @property
    def returncode(self):
        return self._p.returncode

    def poll(self):
        return self._p.poll()

    def wait(self, timeout=None):
        return self._p.wait(timeout)

    def kill(self):
        return self._p.kill()

    def terminate(self):
        return self._p.terminate()


class Transport:
    """remote.HostLink's popen and RemoteBackend's run on a server node: local child for this node, FsProcess for
    the others. Only the agent bootstrap is ever run (target_of)."""

    def __init__(self, root: Path, me: str, nodes, *, local_popen=subprocess.Popen, local_run=subprocess.run,
                 poll_every=POLL, clock=time.time, sleep=time.sleep, claim_wait=CLAIM_WAIT, env=None, gateways=None,
                 epoch=None):
        self.root, self.me, self.nodes = Path(root), me, list(nodes)
        self.epoch = epoch  # the leader's epoch once it leads: nodes drop connections of a leader that is gone
        self.known = known_payloads()
        self.local_popen, self.local_run = local_popen, local_run
        self.poll_every, self.clock, self.sleep, self.claim_wait = poll_every, clock, sleep, claim_wait
        self.env = env or agent_env
        if gateways is None:
            import clusters
            gateways = clusters.safe_gateways()
        self.gateways = dict(gateways)  # {ssh target outside the server cluster: the one node that reaches it}

    def gate(self, target):
        return gate_for(self.root, self.gateways, target)

    def _check_gate(self, target):
        gate = self.gate(target) if target else None
        if gate is not None and gate.paused():
            raise GatePaused(f"gateway_paused:{gate.paused()}")

    def popen(self, cmd, stdin=None, stdout=None, stderr=None, start_new_session=False, **_):
        kind, node, target = route(cmd, self.nodes, self.gateways)
        self._check_gate(target)
        if node == self.me:
            if kind == "agent":  # this node's own deployed agent; the caller's payload is stripped on the way in
                proc = self.local_popen(agent_argv(), stdin=stdin, stdout=stdout, stderr=stderr, env=self.env(),
                                        cwd=str(Path.home()), start_new_session=True)
                return _Stripped(proc, self.known)
            return self.local_popen(list(cmd), stdin=stdin, stdout=stdout, stderr=stderr, env=ssh_env(),
                                    cwd=str(Path.home()), start_new_session=True)
        return FsProcess(self.root, node, poll_every=self.poll_every, clock=self.clock, sleep=self.sleep,
                         claim_wait=self.claim_wait, known=self.known, epoch=self.epoch,
                         spec={"kind": "ssh", "target": target} if target else {"kind": "agent"})

    def run(self, cmd, input=None, capture_output=True, timeout=None, start_new_session=False, **_):
        """subprocess.run-shaped. Through a paused gateway: a refusal result (rc 125), nothing is started."""
        kind, node, target = route(cmd, self.nodes, self.gateways)
        try:
            self._check_gate(target)
        except GatePaused as exc:
            return subprocess.CompletedProcess(cmd, 125, b"", f"relay: {exc}\n".encode())
        if node == self.me:
            if kind == "agent":
                got, rest = strip_payload(input or b"", self.known)
                if got == "refused":
                    raise ValueError("unknown payload")
                return self.local_run(agent_argv(), input=rest, capture_output=True, timeout=timeout,
                                      env=self.env(), cwd=str(Path.home()), start_new_session=True)
            res = self.local_run(list(cmd), input=input, capture_output=True, timeout=timeout, env=ssh_env(),
                                 cwd=str(Path.home()), start_new_session=True)
        else:
            res = self._remote_run(cmd, node, input, timeout,
                                   {"kind": "ssh", "target": target} if target else {"kind": "agent"})
        if target:
            gate_check(self.root, self.gateways, target, res.returncode, res.stderr)
        return res

    def gate_command(self, op, timeout=90):
        """One allowlisted access-gate command (op "status" or "renew") on the gateway node, where the person's own
        sign-in for the gate is used. The argv comes from that node's config.ACCESS_GATE, never from a request."""
        cmd = access_gate.command(op) if op in GATE_OPS else None
        if not cmd:
            raise ValueError("gate_command_not_allowed")
        nodes = sorted(set(self.gateways.values()))
        if len(nodes) != 1 or nodes[0] not in self.nodes:
            raise ValueError("no_single_gateway")
        if nodes[0] == self.me:
            return self.local_run(cmd, capture_output=True, timeout=timeout, env=ssh_env(), cwd=str(Path.home()),
                                  start_new_session=True)
        return self._remote_run(cmd, nodes[0], b"", timeout, {"kind": "gate", "op": op})

    def _remote_run(self, cmd, node, input, timeout, spec):
        proc = FsProcess(self.root, node, poll_every=self.poll_every, clock=self.clock, sleep=self.sleep,
                         claim_wait=self.claim_wait, initial=input or b"", eof=True, spec=spec, known=self.known,
                         epoch=self.epoch)
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise subprocess.TimeoutExpired(cmd, timeout)
        out = proc.stdout.read()
        err = proc.stderr.read()
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


# ------------------------------------------------------------------ node side
class Relay:
    """Runs the agent for each connection that lands in this node's folder, pumping the files both ways."""

    def __init__(self, root: Path, me: str, *, argv=agent_argv, env=agent_env, popen=subprocess.Popen,
                 poll_every=POLL, sleep=time.sleep, clock=time.time, log=None, gc_age=GC_AGE, gateways=None):
        self.root, self.me = Path(root), me
        self.argv, self.env, self.popen = argv, env, popen
        if gateways is None:
            import clusters
            gateways = clusters.safe_gateways()
        self.external = {t for t, n in gateways.items() if n == me}  # the hosts only this node may ssh to
        self.poll_every, self.sleep, self.clock, self.gc_age = poll_every, sleep, clock, gc_age
        self.log = log or (lambda msg: None)
        self.active = set()
        self.lock = threading.Lock()

    def conns(self) -> Path:
        return private_dir(node_dir(self.root, self.me) / "conn")

    def scan(self):
        """Start new connections, collect finished ones, close the ones a previous relay left running."""
        base = self.conns()
        for entry in sorted(os.listdir(base)):
            if entry.startswith("."):
                if self.clock() - _mtime(base / entry) > self.gc_age:  # a leader died while creating it
                    shutil.rmtree(base / entry, ignore_errors=True)
                continue
            d = base / entry
            with self.lock:
                if entry in self.active:
                    continue
            if not is_private_dir(d):
                self.log(f"relay {self.me}: skipped {entry}: not a private folder of ours")
                continue
            if (d / "exit").exists():
                if self.clock() - _mtime(d / "exit") > self.gc_age:
                    shutil.rmtree(d, ignore_errors=True)
                continue
            claimed = read_json(d / "claimed")
            if claimed is not None:  # a previous relay of this node started it and is gone with it
                if claimed.get("pid") != os.getpid():
                    write_atomic(d / "exit", json.dumps({"rc": 255, "why": "relay_restarted"}).encode())
                continue
            with self.lock:
                self.active.add(entry)
            threading.Thread(target=self._serve, args=(entry,), daemon=True, name=f"relay-{entry}").start()

    def serve(self, stop: threading.Event):
        while not stop.is_set():
            try:
                self.scan()
            except Exception as exc:  # keep serving
                self.log(f"relay {self.me}: scan error {exc!r}")
            stop.wait(self.poll_every)

    def _serve(self, entry):
        d = self.conns() / entry
        try:
            write_atomic(d / "claimed", json.dumps({"pid": os.getpid(), "at": self.clock()}).encode())
            argv, env, prefix, why = self._argv(d)
            if not why and self.clock() - _mtime(d / "spec.json") > CLAIM_WAIT * 3:
                why = "expired"  # opened long ago by a caller that has given up on it by now
            if why:
                self.log(f"relay {self.me}: refused connection {entry}: {why}")
                append(d / "err", f"relay: refused ({why})\n".encode())
                write_atomic(d / "exit", json.dumps({"rc": 125}).encode())
                return
            try:
                proc = self.popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, env=env, cwd=str(Path.home()),
                                  start_new_session=True)
            except OSError as exc:
                append(d / "err", f"relay: could not start the agent ({type(exc).__name__})\n".encode())
                write_atomic(d / "exit", json.dumps({"rc": 127}).encode())
                return
            if prefix:  # ssh to a host outside the server cluster: this node's own copy of the agent goes first
                try:
                    proc.stdin.write(prefix)
                    proc.stdin.flush()
                except (OSError, ValueError):
                    pass
            pumps = [threading.Thread(target=self._pump_out, args=(proc.stdout, d / "out"), daemon=True),
                     threading.Thread(target=self._pump_out, args=(proc.stderr, d / "err"), daemon=True)]
            for t in pumps:
                t.start()
            self._pump_in(proc, d)
            rc = proc.wait()
            for t in pumps:
                t.join(30)
            spec = read_json(d / "spec.json") or {}
            if spec.get("kind") == "ssh":  # an access-gate refusal pauses this gateway (no new approvals after it)
                gate_check(self.root, {spec.get("target"): self.me}, spec.get("target"), rc,
                           read_bytes(d / "err")[-4000:])
            write_atomic(d / "exit", json.dumps({"rc": rc}).encode())
        except Exception as exc:
            self.log(f"relay {self.me}: connection {entry} failed: {exc!r}")
            try:
                write_atomic(d / "exit", json.dumps({"rc": 255, "why": type(exc).__name__}).encode())
            except OSError:
                pass
        finally:
            with self.lock:
                self.active.discard(entry)

    def _argv(self, d):
        """-> (argv, env, stdin prefix, None) for what this connection may run here, or (None, None, b"", why).
        Fixed entrypoints of this node's deployed copy only; the spec names a kind (and an allowlisted target)."""
        spec = read_json(d / "spec.json")
        if not isinstance(spec, dict):
            return None, None, b"", "no_spec"
        owner = spec.get("owner") or {}
        if owner.get("epoch") and owner["epoch"] != leader_epoch(self.root):
            return None, None, b"", "stale_leader"
        kind = spec.get("kind")
        if kind == "agent":
            return self.argv(), self.env(), b"", None
        if kind == "frontdesk":
            return entry_argv("frontdesk"), self.env(), b"", None
        if kind == "ssh":
            target = spec.get("target")
            if not isinstance(target, str) or target not in self.external:
                return None, None, b"", "target_not_reached_from_here"
            if Gate(self.root, self.me).paused():
                return None, None, b"", "gateway_paused"
            return remote.command(target), ssh_env(), remote.payload((HERE / ENTRYPOINTS["agent"]).read_bytes()), None
        if kind == "gate":
            op = spec.get("op")
            cmd = access_gate.command(op) if op in GATE_OPS else None
            if not self.external or not cmd:
                return None, None, b"", "gate_command_not_allowed"
            return cmd, ssh_env(), b"", None
        return None, None, b"", "bad_spec"

    def _owner_gone(self, d) -> bool:
        """The leader (or process) that opened this connection is gone or replaced: end what it started."""
        owner = (read_json(d / "spec.json") or {}).get("owner") or {}
        if owner.get("epoch") and owner["epoch"] != leader_epoch(self.root):
            return True
        node, pid = owner.get("node"), owner.get("pid")
        if node and node != self.me:
            return not alive(self.root, node, self.clock())
        if node == self.me and isinstance(pid, int):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except PermissionError:
                pass
        return False

    def _pump_in(self, proc, d):
        offset, closed, checked = 0, False, self.clock()
        while proc.poll() is None:
            if (d / "kill").exists():
                _kill_group(proc)
                break
            if self.clock() - checked > 5:
                checked = self.clock()
                if self._owner_gone(d):
                    self.log(f"relay {self.me}: owner of {d.name} is gone, ending it")
                    _kill_group(proc)
                    break
            if not closed:
                chunk = read_from(d / "in", offset)
                if chunk:
                    offset += len(chunk)
                    try:
                        proc.stdin.write(chunk)
                        proc.stdin.flush()
                    except (OSError, ValueError):
                        closed = True
                    continue
                if (d / "in.eof").exists() and not read_from(d / "in", offset):
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                    closed = True
            self.sleep(self.poll_every)
        if not closed:
            try:
                proc.stdin.close()
            except OSError:
                pass

    @staticmethod
    def _pump_out(stream, path):
        fd = stream.fileno()
        try:
            while True:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    return
                if not chunk:
                    return
                append(path, chunk)
        finally:
            stream.close()


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass


def _mtime(path: Path) -> float:
    try:
        return os.lstat(path).st_mtime
    except OSError:
        return 0.0
