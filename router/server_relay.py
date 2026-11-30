"""Pipes between the server nodes through the shared /home, with unified operation-level authorization,
bounded readiness, 3-state liveness monitoring, and process-group reaping.

The nodes cannot ssh to each other, but they share /home. The leader talks to the remote agent on another
node using fixed entrypoints and strictly validated v1 connection specs:

  ~/.cache/lark-bridge/server/nodes/<node>/conn/<id>/
      spec.json  version=1 schema naming kind (agent/frontdesk/ssh/gate), owner {node,pid,epoch}, target/op
      in         bytes the caller appends (optional bootstrap stripped; validated before child launch)
      in.eof     empty 0600 regular file marking stdin EOF
      kill       empty 0600 regular file requesting cancellation
      claimed    relay accepted responsibility for readiness/validation ({"pid": relay pid, "at": ts})
      out, err   process stdout / stderr, appended by the node
      exit       {"rc": n}, written last (tmp + rename) after output pumps complete
  ~/.cache/lark-bridge/server/nodes/<node>/heartbeat.json   {"node", "pid", "at", "leader", "bus"} every 10 s

Both shared Relay and local Transport (Transport.run, deferred Transport.popen, Transport.gate_command,
and local frontdesk launch) share one pure authorization validator before starting any child process.
"""
import collections
import contextlib
import copy
import datetime
import errno
import hashlib
import inspect
import io
import json
import os
import re
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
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
import server_frontdesk_exec as sfx  # noqa: E402

ROOT = Path.home() / ".cache" / "lark-bridge" / "server"
POLL = 0.25          # how often each side looks at the shared files
CLAIM_WAIT = 20      # a node that has not picked a connection up by then is not serving
STALE = 90           # a heartbeat older than this: the node's process is gone
GC_AGE = 600         # finished connections nobody collected are removed after this

SPEC_VERSION = 1
LEADER_VERSION = 1
SECURITY_FILE_MAX_BYTES = sfx.SECURITY_FILE_MAX_BYTES
AGENT_HELLO_MAX = 65536
FRONTDESK_HELLO_MAX = sfx.REQUEST_LINE_MAX_BYTES
BOOTSTRAP_HEADER_MAX = 256
BOOTSTRAP_PACKED_MAX = 1024 * 1024
HELLO_DEADLINE_S = 10.0
ONESHOT_EOF_DEADLINE_S = 30.0
FRONTDESK_EOF_DEADLINE_S = 10.0
STORE_FILES_MAX_TOTAL = 100 * 1024 * 1024
WATCH_FRAME_MAX = 65536
OWNER_CHECK_EVERY = 5.0
OWNER_UNKNOWN_MAX = 3
KILL_GRACE_S = 3.0
MAX_TIMESTAMP = 253402300799
MAX_I64 = (1 << 63) - 1
MAX_PID = 2147483647

EXEC_CEILINGS = {
    "probe": 60,
    "spawn": 180,
    "cleanup_test": 120,
    "store_files": 300,
    "gate": 90,
    "make_test": 120,
    "forget_projects": 120,
    "move_herdr": 200,
    "send": 1800,
}

NO_EPOCH_MODES = frozenset({"probe", "store_files", "spawn", "cleanup_test"})
EPOCH_ONLY_MODES = frozenset({"watch", "send", "move_herdr", "make_test", "forget_projects"})
FORBIDDEN_MODES = frozenset({"lark_setup", "server_pairing", "server_request", "install", "keepalive", "relaunch"})
WATCH_OPS = frozenset({"ping", "stop", "remember", "tail", "untail", "screen"})
WATCH_SIDE_EFFECT_OPS = frozenset({"remember", "tail", "untail", "screen"})
REMOTE_KEYS = frozenset({
    "up", "down", "left", "right", "enter", "esc", "tab", "shift+tab", "space", "backspace",
    "y", "n", *"123456789",
})
REMEMBER_ALLOWED_KEYS = frozenset(remote_agent.REMEMBER_FIELDS) | {"sid", "seen"}

_NODE_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_EPOCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,127}$")
_REQ_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_FGEN_RE = re.compile(r"^(\d+):(\d+):([0-9a-f]{8,64})$")
_MAGIC_BYTES = remote.MAGIC.encode("ascii")


# ------------------------------------------------------------------ folders and small files
def private_dir(path: Path) -> Path:
    """Create (0700) or accept an existing real directory owned by us; never follow a link."""
    path = Path(path)
    if path.is_symlink():
        raise OSError(errno.ELOOP, "link", str(path))
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError(errno.ENOTDIR, "not_dir", str(path))
    if st.st_uid != os.getuid():
        raise OSError(errno.EPERM, "owner", str(path))
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(path, 0o700)
    return path


def is_private_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and stat.S_IMODE(st.st_mode) == 0o700


def node_dir(root: Path, node: str) -> Path:
    return Path(root) / "nodes" / node


def write_atomic(path: Path, data: bytes):
    path = Path(path)
    sfx.secure_write_atomic(path, bytes(data), mode=0o600, check_parent_private=False, reject_unsafe_existing=True)


def append(path: Path, data: bytes):
    """Open, append, close: the close is what makes the bytes visible to a reader on another node."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                 | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise PermissionError("unsafe_append_target")
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            n = os.write(fd, view[sent:])
            if n <= 0:
                raise OSError(errno.EIO, "short_write")
            sent += n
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
    """Atomically publish a zero-byte 0600 marker file so concurrent readers never observe an
    in-place `fchmod` ctime change as a read race."""
    write_atomic(path, b"")


# ------------------------------------------------------------------ secure leader & heartbeat readers
def validate_leader_record(obj):
    """Validate leader.json dict. Returns (kind, normalized_or_None, reason) where kind is
    'active', 'retired', 'legacy', or 'invalid'."""
    if not isinstance(obj, dict):
        return "invalid", None, "not_object"
    if "version" not in obj:
        # Legacy versionless record: recognized only as a migration stop condition, never as authority.
        if isinstance(obj.get("epoch"), str) or isinstance(obj.get("node"), str):
            return "legacy", dict(obj), "legacy_leader_record"
        return "invalid", None, "missing_version"
    if not sfx.is_strict_int(obj.get("version")) or obj["version"] != LEADER_VERSION:
        return "invalid", None, "bad_version"
    active = obj.get("active")
    if not isinstance(active, bool):
        return "invalid", None, "bad_active"
    expected_keys = {"version", "node", "pid", "epoch", "since", "active"}
    if not active:
        expected_keys = expected_keys | {"retired_at"}
    if set(obj.keys()) != expected_keys:
        return "invalid", None, "bad_keys"
    node, pid, epoch, since = obj["node"], obj["pid"], obj["epoch"], obj["since"]
    if (not isinstance(node, str) or not _NODE_RE.fullmatch(node)
            or not sfx.is_strict_int(pid) or not 2 <= pid <= MAX_PID
            or not isinstance(epoch, str) or not _EPOCH_RE.fullmatch(epoch)
            or not sfx.is_finite_number(since) or since < 0 or since > MAX_TIMESTAMP):
        return "invalid", None, "bad_fields"
    if not active:
        ret = obj["retired_at"]
        if not sfx.is_finite_number(ret) or ret < 0 or ret > MAX_TIMESTAMP:
            return "invalid", None, "bad_retired_at"
        return "retired", dict(obj), ""
    return "active", dict(obj), ""


def read_leader_status(root: Path):
    """Securely read <root>/leader.json.
    Returns (status, record_or_None, reason) where status is one of:
    'active', 'retired', 'legacy', 'missing', 'unsafe', 'unreadable', 'invalid'."""
    st, obj, reason = sfx.secure_read_json(
        Path(root) / "leader.json",
        max_bytes=SECURITY_FILE_MAX_BYTES,
        max_depth=sfx.JSON_MAX_DEPTH,
        require_mode=0o600,
        check_parent_private=True,
    )
    if st != "ok":
        return st, None, reason
    kind, rec, vreason = validate_leader_record(obj)
    return kind, rec, vreason


def read_heartbeat_status(root: Path, node: str, *, now: float = None, stale: float = STALE):
    """Securely read <root>/nodes/<node>/heartbeat.json.
    Returns (status, hb_or_None, reason) where status is one of:
    'healthy', 'stale', 'missing', 'unsafe', 'unreadable', 'invalid'."""
    st, obj, reason = sfx.secure_read_json(
        node_dir(root, node) / "heartbeat.json",
        max_bytes=SECURITY_FILE_MAX_BYTES,
        max_depth=sfx.JSON_MAX_DEPTH,
        require_mode=0o600,
        check_parent_private=True,
    )
    if st != "ok":
        return st, None, reason
    if not isinstance(obj, dict) or obj.get("node") != node or not sfx.is_finite_number(obj.get("at")):
        return "invalid", None, "bad_heartbeat"
    cur = time.time() if now is None else now
    if cur - float(obj["at"]) >= stale:
        return "stale", obj, "stale_heartbeat"
    return "healthy", obj, ""


# ------------------------------------------------------------------ heartbeats
def write_heartbeat(root: Path, node: str, **info):
    private_dir(Path(root))
    private_dir(Path(root) / "nodes")
    d = private_dir(node_dir(root, node))
    payload = json.dumps(dict(info, node=node, pid=os.getpid(), at=time.time())).encode("utf-8")
    sfx.secure_write_atomic(d / "heartbeat.json", payload, mode=0o600, check_parent_private=True)


def read_heartbeat(root: Path, node: str):
    st, obj, _ = read_heartbeat_status(root, node, stale=1e18)
    return obj if st in ("healthy", "stale") else None


def relay_node() -> str:
    """This machine's node label (config.NODE on the server), "" elsewhere."""
    try:
        import common
        return common.setting("NODE") or ""
    except Exception:
        return ""


def clusters_hash() -> str:
    """Short hash of the clusters.json this node reads."""
    try:
        return hashlib.sha256((HERE / "clusters.json").read_bytes()).hexdigest()[:12]
    except OSError:
        return "missing"


def clusters_agree(root: Path, nodes, now: float = None) -> list:
    """-> live nodes whose heartbeat shows another (or no) clusters hash than this node's; [] when all agree."""
    mine, off = clusters_hash(), []
    cur = time.time() if now is None else now
    for n in nodes:
        st, hb, _ = read_heartbeat_status(root, n, now=cur, stale=STALE)
        if st == "healthy" and hb.get("clusters") != mine:
            off.append(n)
    return off


# ------------------------------------------------------------------ the gateway pause (access-control approvals)
class Gate:
    """One gateway node's pause, on the shared disk so it survives restarts and holds for every process."""

    def __init__(self, root: Path, node: str):
        self.path = Path(root) / "gateways" / f"{node}.json"
        self.node = node

    def _update(self, fn):
        private_dir(self.path.parent.parent)
        private_dir(self.path.parent)
        lock = self.path.with_suffix(".lock")
        with sfx.secure_file_lock(lock, shared=False, check_parent_private=True):
            st, cur, _ = sfx.secure_read_json(self.path, max_bytes=SECURITY_FILE_MAX_BYTES,
                                              check_parent_private=True)
            cur = cur if st == "ok" and isinstance(cur, dict) else {}
            new, out = fn(dict(cur))
            if new != cur:
                sfx.secure_write_atomic(self.path, json.dumps(new).encode("utf-8"), mode=0o600,
                                        check_parent_private=True)
            return out

    def state(self) -> dict:
        try:
            st, cur, _ = sfx.secure_read_json(self.path, max_bytes=SECURITY_FILE_MAX_BYTES, check_parent_private=True)
        except OSError:
            return {}
        return cur if st == "ok" and isinstance(cur, dict) else {}

    def paused(self):
        try:
            st, cur, _ = sfx.secure_read_json(self.path, max_bytes=SECURITY_FILE_MAX_BYTES, check_parent_private=True)
        except OSError:
            return "gate_unreadable"
        if st == "missing":
            return None
        if st != "ok" or not isinstance(cur, dict):
            return "gate_unreadable"
        return cur.get("paused")

    def pause_status(self, kind, line, *, started_at: float = None) -> str:
        """Try to pause this gateway. Returns 'paused' | 'already_paused' | 'stale'."""
        def fn(cur):
            cleared = cur.get("cleared")
            if (started_at is not None and isinstance(cleared, (int, float))
                    and not isinstance(cleared, bool) and float(started_at) <= float(cleared)):
                return cur, "stale"
            if cur.get("paused"):
                return cur, "already_paused"
            return dict(cur, paused=kind, line=str(line or "")[:600], noticed=False, since=time.time()), "paused"
        return self._update(fn)

    def pause(self, kind, line, *, started_at: float = None) -> bool:
        return self.pause_status(kind, line, started_at=started_at) == "paused"

    def take_notice(self):
        def fn(cur):
            if not cur.get("paused") or cur.get("noticed"):
                return cur, None
            out = {"kind": cur["paused"], "line": cur.get("line") or ""}
            return dict(cur, noticed=True, line=""), out
        return self._update(fn)

    def clear(self) -> bool:
        def fn(cur):
            was_paused = bool(cur.get("paused"))
            now = time.time()
            prev = cur.get("cleared")
            cleared = max(now, float(prev)) if isinstance(prev, (int, float)) and not isinstance(prev, bool) else now
            last = cur.get("paused") if was_paused else cur.get("last")
            return {"paused": None, "cleared": cleared, "last": last}, was_paused
        return self._update(fn)


def gate_for(root: Path, gateways: dict, target: str):
    node = (gateways or {}).get(target)
    return Gate(root, node) if node else None


def gate_check(root: Path, gateways: dict, target: str, rc: int, stderr, *, started_at: float = None) -> None:
    gate = gate_for(root, gateways, target)
    if gate is None:
        return
    err = stderr.decode("utf-8", "replace") if isinstance(stderr, (bytes, bytearray)) else str(stderr or "")
    kind, line = remote.classify(rc, err)
    if kind in remote.STOP_RETRYING:
        gate.pause(kind, line, started_at=started_at)


def _gate_check_err_file(root: Path, gateways: dict, target: str, rc: int, err_path: Path,
                         *, started_at: float = None) -> None:
    """Bounded chunk scan of a relay err file for access-gate refusals (handles files > 1 MiB)."""
    gate = gate_for(root, gateways, target)
    if gate is None or rc == 0:
        return
    collector = remote._StderrCollector()
    try:
        with open(err_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                collector.feed(chunk)
    except OSError:
        return
    kind, line = collector.finish(rc)
    if kind in remote.STOP_RETRYING:
        gate.pause(kind, line, started_at=started_at)


class GatePaused(OSError):
    pass


def leader_epoch(root: Path):
    st, info, _ = read_leader_status(root)
    return info.get("epoch") if st == "active" and isinstance(info, dict) else None


def alive(root: Path, node: str, now: float = None, stale: float = STALE) -> bool:
    st, _, _ = read_heartbeat_status(root, node, now=now, stale=stale)
    return st == "healthy"


# ------------------------------------------------------------------ what runs on a node
ENTRYPOINTS = {"agent": "remote_agent.py", "frontdesk": "server_frontdesk_exec.py"}
GATE_OPS = ("status", "renew")


def entry_argv(kind="agent"):
    return ["python3", "-u", str(HERE / ENTRYPOINTS[kind])]


def agent_argv():
    return entry_argv("agent")


def known_payloads() -> dict:
    return {remote.payload((HERE / f).read_bytes()): k for k, f in ENTRYPOINTS.items()}


def strip_payload(data: bytes, known: dict):
    """Strip a complete remote.payload() bootstrap prefix if present.
    -> (kind, rest): 'agent'/'frontdesk' for a deployed known payload, 'other' for a valid-sha256 payload of
    another version (discarded without decompressing/executing), ('refused', b'') for malformed/bad-hash/oversized,
    (None, data) when no bootstrap header is present."""
    if not data.startswith(_MAGIC_BYTES):
        return None, data
    head, nl, rest = data.partition(b"\n")
    if not nl or len(head) + 1 > BOOTSTRAP_HEADER_MAX:
        return "refused", b""
    parts = head.split(b" ")
    if (len(parts) != 3 or parts[0] != _MAGIC_BYTES
            or not parts[1].isdigit() or not _HEX64_RE.fullmatch(parts[2].decode("ascii", "ignore"))):
        return "refused", b""
    packed_len = int(parts[1])
    if not 0 < packed_len <= BOOTSTRAP_PACKED_MAX or len(rest) < packed_len:
        return "refused", b""
    packed = rest[:packed_len]
    if hashlib.sha256(packed).hexdigest().encode("ascii") != parts[2]:
        return "refused", b""
    whole = head + b"\n" + packed
    for blob, kind in (known or {}).items():
        if whole == blob:
            return kind, rest[packed_len:]
    return "other", rest[packed_len:]


def agent_env(base=None):
    return envpolicy.clean_env(base, extra={remote_agent.CRED_ENV: "server"})


def ssh_env(base=None):
    return envpolicy.clean_env(base)


def target_of(cmd, nodes) -> str:
    _, node, _ = route(cmd, nodes, {})
    return node


def route(cmd, nodes, gateways):
    if not isinstance(cmd, (list, tuple)) or len(cmd) != 6:
        raise ValueError("not_an_agent_command")
    if list(cmd) != remote.command(cmd[3]):
        raise ValueError("not_an_agent_command")
    if cmd[3] in nodes:
        return "agent", cmd[3], None
    if cmd[3] in (gateways or {}) and gateways[cmd[3]] in nodes:
        return "ssh", gateways[cmd[3]], cmd[3]
    raise ValueError("not_an_agent_command")


# ------------------------------------------------------------------ strict spec & per-operation validators
def _has_ctrl(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _utf8_len(text: str):
    try:
        return len(text.encode("utf-8"))
    except UnicodeEncodeError:
        return -1


def _valid_day(day) -> bool:
    if not isinstance(day, str) or not re.fullmatch(r"\d{8}", day):
        return False
    try:
        datetime.datetime.strptime(day, "%Y%m%d")
        return True
    except ValueError:
        return False


def _valid_spawn_cwd(cwd) -> bool:
    if not isinstance(cwd, str) or not cwd:
        return False
    n = _utf8_len(cwd)
    if not 1 <= n <= 4096 or _has_ctrl(cwd) or "$" in cwd or "`" in cwd:
        return False
    if cwd == "~":
        return True
    return sfx.validate_manifest_path(cwd)


def _valid_test_root_child(path) -> bool:
    if not isinstance(path, str) or not path:
        return False
    n = _utf8_len(path)
    if not 1 <= n <= 4096 or _has_ctrl(path) or path.endswith("/") or "//" in path:
        return False
    if os.path.normpath(path) != path:
        return False
    prefixes = ("/tmp/lark-bridge-tests-",)
    if os.path.realpath("/tmp") == "/private/tmp":
        prefixes = prefixes + ("/private/tmp/lark-bridge-tests-",)
    for pref in prefixes:
        if path.startswith(pref):
            rest = path[len(pref):]
            uid_part, sep, child = rest.partition("/")
            if (sep == "/" and uid_part.isdigit() and child and "/" not in child
                    and child not in (".", "..")):
                return True
    return False


def validate_and_rebuild_spawn_args(kind: str, name: str, args):
    """Validate spawn args against the exact narrow per-engine grammar and rebuild canonical args.
    Returns (ok, canonical_args_or_None, reason)."""
    if not isinstance(args, list) or len(args) > 40:
        return False, None, "bad_spawn_args"
    for a in args:
        if not isinstance(a, str) or not 1 <= _utf8_len(a) <= 300 or _has_ctrl(a):
            return False, None, "bad_spawn_arg_token"
    if kind == "claude":
        saw_name = False
        bypass = False
        model = None
        effort = None
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "-n" and i + 1 < len(args) and not saw_name:
                if args[i + 1] != name:
                    return False, None, "spawn_name_mismatch"
                saw_name = True
                i += 2
            elif tok == "--dangerously-skip-permissions" and not bypass:
                bypass = True
                i += 1
            elif tok == "--model" and i + 1 < len(args) and model is None:
                m = remote_agent.resolve_model(args[i + 1])
                if not m:
                    return False, None, "bad_spawn_model"
                model = m
                i += 2
            elif tok == "--effort" and i + 1 < len(args) and effort is None:
                e = args[i + 1]
                if e not in remote_agent.EFFORTS:
                    return False, None, "bad_spawn_effort"
                effort = e
                i += 2
            else:
                return False, None, "disallowed_spawn_arg"
        if not saw_name:
            return False, None, "missing_spawn_name"
        rebuilt = ["-n", name]
        if bypass:
            rebuilt.append("--dangerously-skip-permissions")
        if model:
            rebuilt += ["--model", model]
        if effort:
            rebuilt += ["--effort", effort]
        return True, rebuilt, ""

    if kind == "codex":
        bypass = False
        model = None
        effort = None
        quiet = False
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--dangerously-bypass-approvals-and-sandbox" and not bypass:
                bypass = True
                i += 1
            elif tok == "-m" and i + 1 < len(args) and model is None:
                m = remote_agent.kind_resolve_model("codex", args[i + 1])
                if not m:
                    return False, None, "bad_spawn_model"
                model = m
                i += 2
            elif tok == "-c" and i + 1 < len(args):
                val = args[i + 1]
                if val == "check_for_update_on_startup=false" and not quiet:
                    quiet = True
                    i += 2
                else:
                    m_eff = re.fullmatch(r'model_reasoning_effort="([a-z]+)"', val)
                    if m_eff and effort is None and m_eff.group(1) in remote_agent.CODEX_EFFORTS:
                        effort = m_eff.group(1)
                        i += 2
                    else:
                        return False, None, "disallowed_spawn_arg"
            else:
                return False, None, "disallowed_spawn_arg"
        rebuilt = []
        if bypass:
            rebuilt.append("--dangerously-bypass-approvals-and-sandbox")
        if model:
            rebuilt += ["-m", model]
        if effort:
            rebuilt += ["-c", f'model_reasoning_effort="{effort}"']
        if quiet:
            rebuilt += ["-c", "check_for_update_on_startup=false"]
        return True, rebuilt, ""

    if kind == "agy":
        bypass = False
        model = None
        effort = None
        i = 0
        while i < len(args):
            tok = args[i]
            if tok == "--dangerously-skip-permissions" and not bypass:
                bypass = True
                i += 1
            elif tok == "--model" and i + 1 < len(args) and model is None:
                m = remote_agent.kind_resolve_model("agy", args[i + 1])
                if not m:
                    return False, None, "bad_spawn_model"
                model = m
                i += 2
            elif tok == "--effort" and i + 1 < len(args) and effort is None:
                effort = args[i + 1]
                i += 2
            else:
                return False, None, "disallowed_spawn_arg"
        if effort is not None and effort not in remote_agent.kind_efforts("agy", model):
            return False, None, "bad_spawn_effort"
        rebuilt = []
        if bypass:
            rebuilt.append("--dangerously-skip-permissions")
        if model:
            rebuilt += ["--model", model]
        if effort:
            rebuilt += ["--effort", effort]
        return True, rebuilt, ""

    return False, None, "bad_spawn_kind"


def _valid_proc_start(val) -> bool:
    if sfx.is_strict_int(val):
        return 0 <= val <= MAX_I64
    if isinstance(val, str):
        return 1 <= _utf8_len(val) <= 128 and not _has_ctrl(val)
    return False


def _validate_remember_record(rec) -> bool:
    if not isinstance(rec, dict):
        return False
    if not set(rec.keys()).issubset(REMEMBER_ALLOWED_KEYS):
        return False
    pid = rec.get("pid")
    if not sfx.is_strict_int(pid) or not 2 <= pid <= MAX_PID:
        return False
    sid = rec.get("sid")
    session_id = rec.get("sessionId")
    if sid is None and session_id is None:
        return False
    if sid is not None and (not isinstance(sid, str) or not 1 <= _utf8_len(sid) <= 128 or _has_ctrl(sid)):
        return False
    if session_id is not None and (not isinstance(session_id, str) or not 1 <= _utf8_len(session_id) <= 128
                                   or _has_ctrl(session_id)):
        return False
    if sid is not None and session_id is not None and sid != session_id:
        return False
    if not _valid_proc_start(rec.get("procStart")):
        return False
    cwd = rec.get("cwd")
    if cwd is not None:
        if not isinstance(cwd, str) or not 1 <= _utf8_len(cwd) <= 4096 or _has_ctrl(cwd):
            return False
    for desc in ("name", "kind", "entrypoint", "version", "tmux"):
        v = rec.get(desc)
        if v is not None:
            if not isinstance(v, str) or _utf8_len(v) < 0 or _utf8_len(v) > 256 or _has_ctrl(v):
                return False
    seen = rec.get("seen")
    if seen is not None:
        if not sfx.is_finite_number(seen) or seen < 0 or seen > MAX_TIMESTAMP:
            return False
    return True


def _validate_send_files(files) -> bool:
    if not isinstance(files, list) or not 1 <= len(files) <= remote_agent.MAX_FILES:
        return False
    allowed_keys = {"message_id", "file_key", "index", "day", "kind", "name"}
    req_keys = {"message_id", "file_key", "index", "day"}
    for f in files:
        if not isinstance(f, dict) or not req_keys.issubset(f.keys()) or not set(f.keys()).issubset(allowed_keys):
            return False
        kind = f.get("kind", "image")
        if kind not in ("image", "file"):
            return False
        mid = f.get("message_id")
        fk = f.get("file_key")
        idx = f.get("index")
        day = f.get("day")
        if (not isinstance(mid, str) or not remote_agent._MID.fullmatch(mid)
                or not isinstance(fk, str)
                or not (remote_agent._KEY if kind == "image" else remote_agent._FILE_KEY).fullmatch(fk)
                or not sfx.is_strict_int(idx) or not 1 <= idx <= remote_agent.MAX_FILES
                or not _valid_day(day)):
            return False
        if "name" in f and f["name"] is not None:
            nm = f["name"]
            if not isinstance(nm, str) or len(nm) > 1000 or _utf8_len(nm) < 0 or _has_ctrl(nm):
                return False
            if remote_agent.file_verdict(nm):
                return False
    return True


def _validate_send_stored(stored) -> bool:
    if not isinstance(stored, list) or not 1 <= len(stored) <= remote_agent.MAX_FILES:
        return False
    total = 0
    for e in stored:
        if not isinstance(e, dict) or set(e.keys()) != {"path", "kind", "name", "size"}:
            return False
        path, kind, name, size = e["path"], e["kind"], e["name"], e["size"]
        if (not isinstance(path, str) or not path.startswith("/") or not sfx.validate_manifest_path(path)
                or kind not in ("image", "file")
                or not sfx.is_strict_int(size)):
            return False
        cap = remote_agent.FILE_CAP if kind == "image" else remote_agent.DOC_CAP
        if not 1 <= size <= cap:
            return False
        if name is not None and (not isinstance(name, str) or len(name) > 1000 or _utf8_len(name) < 0 or _has_ctrl(name)):
            return False
        total += size
        if total > remote_agent.TOTAL_ATTACH_CAP:
            return False
    return True


def _validate_relaunch_model_effort(model, effort) -> bool:
    if model is not None:
        if not isinstance(model, str):
            return False
        if model:
            ok_any = (remote_agent.resolve_model(model)
                      or remote_agent.kind_resolve_model("codex", model)
                      or remote_agent.kind_resolve_model("agy", model))
            if not ok_any:
                return False
    if effort is not None:
        if not isinstance(effort, str):
            return False
        if effort:
            all_eff = set(remote_agent.EFFORTS) | set(remote_agent.CODEX_EFFORTS) | set(remote_agent.AGY_EFFORTS)
            if effort not in all_eff:
                return False
    return True


def validate_watch_frame(obj):
    """Validate one incoming JSON frame on an already-authorized watch stream. -> (ok, reason)."""
    if not isinstance(obj, dict):
        return False, "bad_frame"
    op = obj.get("op")
    if op not in WATCH_OPS:
        return False, "disallowed_watch_op"
    if op in ("ping", "stop"):
        return (set(obj.keys()) == {"op"}), "bad_ping_or_stop"
    if op == "remember":
        if set(obj.keys()) != {"op", "records"}:
            return False, "bad_remember_keys"
        recs = obj["records"]
        if not isinstance(recs, list) or len(recs) > 50 or not all(_validate_remember_record(r) for r in recs):
            return False, "bad_remember_records"
        return True, ""
    if op == "untail":
        if set(obj.keys()) != {"op", "sid"}:
            return False, "bad_untail_keys"
        sid = obj["sid"]
        if not isinstance(sid, str) or not 1 <= _utf8_len(sid) <= 128 or _has_ctrl(sid):
            return False, "bad_untail_sid"
        return True, ""
    if op == "tail":
        if not {"op", "sid", "path"}.issubset(obj.keys()) or not set(obj.keys()).issubset(
                {"op", "sid", "path", "kind", "fgen", "offset", "since"}):
            return False, "bad_tail_keys"
        sid, path = obj["sid"], obj["path"]
        if (not isinstance(sid, str) or not 1 <= _utf8_len(sid) <= 128 or _has_ctrl(sid)
                or not isinstance(path, str) or not 1 <= _utf8_len(path) <= 4096 or _has_ctrl(path)):
            return False, "bad_tail_fields"
        kind = obj.get("kind")
        if kind is not None and kind not in remote_agent.AGENT_KINDS:
            return False, "bad_tail_kind"
        offset = obj.get("offset")
        if offset is not None and (not sfx.is_strict_int(offset) or not 0 <= offset <= MAX_I64):
            return False, "bad_tail_offset"
        since = obj.get("since")
        if since is not None and (not sfx.is_finite_number(since) or since < 0 or since > MAX_TIMESTAMP):
            return False, "bad_tail_since"
        fgen = obj.get("fgen")
        if fgen is not None:
            if not isinstance(fgen, str) or _utf8_len(fgen) > 128:
                return False, "bad_tail_fgen"
            m = _FGEN_RE.fullmatch(fgen)
            if not m or int(m.group(2)) > remote_agent.FileTail.HEAD:
                return False, "bad_tail_fgen"
        return True, ""
    if op == "screen":
        if not {"op", "sid", "req"}.issubset(obj.keys()) or not set(obj.keys()).issubset({"op", "sid", "req", "lines"}):
            return False, "bad_screen_keys"
        sid, req = obj["sid"], obj["req"]
        if (not isinstance(sid, str) or not 1 <= _utf8_len(sid) <= 128 or _has_ctrl(sid)
                or not isinstance(req, str) or not 1 <= _utf8_len(req) <= 64 or _has_ctrl(req)):
            return False, "bad_screen_fields"
        lines = obj.get("lines")
        if lines is not None and (not sfx.is_strict_int(lines) or not 1 <= lines <= 200):
            return False, "bad_screen_lines"
        return True, ""
    return False, "disallowed_watch_op"


def validate_spec(spec_obj, *, nodes, gateways, me: str, frontdesk_node: str):
    """Validate strict version-1 spec.json schema. -> (ok, normalized_spec_or_None, reason)."""
    if not isinstance(spec_obj, dict):
        return False, None, "bad_spec"
    ver = spec_obj.get("version")
    if not sfx.is_strict_int(ver) or ver != SPEC_VERSION:
        return False, None, "bad_spec_version"
    kind = spec_obj.get("kind")
    if kind not in ("agent", "frontdesk", "ssh", "gate"):
        return False, None, "bad_spec_kind"
    expected_keys = {"version", "kind", "owner"}
    if kind == "ssh":
        expected_keys = expected_keys | {"target"}
    elif kind == "gate":
        expected_keys = expected_keys | {"op"}
    if set(spec_obj.keys()) != expected_keys:
        return False, None, "bad_spec_keys"
    owner = spec_obj["owner"]
    if not isinstance(owner, dict) or set(owner.keys()) != {"node", "pid", "epoch"}:
        return False, None, "bad_spec_owner"
    onode, opid, oepoch = owner["node"], owner["pid"], owner["epoch"]
    if (not isinstance(onode, str) or not _NODE_RE.fullmatch(onode) or onode not in nodes
            or not sfx.is_strict_int(opid) or not 2 <= opid <= MAX_PID):
        return False, None, "bad_spec_owner"
    if oepoch is not None:
        if not isinstance(oepoch, str) or not _EPOCH_RE.fullmatch(oepoch):
            return False, None, "bad_spec_epoch"
    if kind == "ssh":
        target = spec_obj["target"]
        if (not isinstance(target, str) or not 1 <= _utf8_len(target) <= 253 or _has_ctrl(target)
                or (gateways or {}).get(target) != me):
            return False, None, "target_not_reached_from_here"
    elif kind == "frontdesk":
        if not frontdesk_node or frontdesk_node not in nodes or me != frontdesk_node:
            return False, None, "frontdesk_node_mismatch"
    elif kind == "gate":
        op = spec_obj["op"]
        gw_nodes = sorted(set((gateways or {}).values()))
        if op not in GATE_OPS or len(gw_nodes) != 1 or gw_nodes[0] != me or me not in nodes:
            return False, None, "gate_command_not_allowed"
    return True, dict(spec_obj), ""


def _validate_agent_hello(hello_obj, *, body_len: int, has_eof: bool, has_valid_epoch: bool,
                          expected_route_labels: set):
    """Validate hello object for agent/ssh kinds.
    Returns (ok, mode_or_None, normalized_hello_or_None, expected_body_len, reason)."""
    if not isinstance(hello_obj, dict):
        return False, None, None, 0, "bad_hello"
    if hello_obj.get("op") != "hello":
        return False, None, None, 0, "bad_hello_op"
    mode = hello_obj.get("mode")
    if not isinstance(mode, str) or mode in FORBIDDEN_MODES:
        return False, None, None, 0, "disallowed_mode"
    if mode not in NO_EPOCH_MODES and mode not in EPOCH_ONLY_MODES:
        return False, None, None, 0, "unknown_mode"
    if mode in EPOCH_ONLY_MODES and not has_valid_epoch:
        return False, None, None, 0, "epoch_required"
    if mode != "watch" and not has_eof:
        return False, None, None, 0, "eof_required"

    # Host label check (spawn uses host_label; other modes use label)
    if mode == "spawn":
        if "host_label" in hello_obj and hello_obj["host_label"] is not None:
            hl = hello_obj["host_label"]
            if not isinstance(hl, str) or not _NODE_RE.fullmatch(hl) or hl not in expected_route_labels:
                return False, None, None, 0, "bad_host_label"
    else:
        if "label" in hello_obj and hello_obj["label"] is not None:
            lb = hello_obj["label"]
            if not isinstance(lb, str) or not _NODE_RE.fullmatch(lb) or lb not in expected_route_labels:
                return False, None, None, 0, "bad_host_label"

    if mode == "probe":
        if not set(hello_obj.keys()).issubset({"op", "mode", "label"}):
            return False, None, None, 0, "bad_probe_keys"
        if body_len != 0:
            return False, None, None, 0, "trailing_bytes"
        return True, mode, dict(hello_obj), 0, ""

    if mode == "watch":
        if not set(hello_obj.keys()).issubset({"op", "mode", "label"}):
            return False, None, None, 0, "bad_watch_keys"
        return True, mode, dict(hello_obj), 0, ""

    if mode == "store_files":
        if not {"op", "mode", "day", "files"}.issubset(hello_obj.keys()) or not set(hello_obj.keys()).issubset(
                {"op", "mode", "day", "files", "label"}):
            return False, None, None, 0, "bad_store_files_keys"
        if not _valid_day(hello_obj["day"]):
            return False, None, None, 0, "bad_day"
        files = hello_obj["files"]
        if not isinstance(files, list) or not 1 <= len(files) <= remote_agent.MAX_FILES:
            return False, None, None, 0, "too_many_files"
        seen_names = set()
        total = 0
        for f in files:
            if not isinstance(f, dict) or set(f.keys()) != {"name", "size", "sha256", "kind", "shown"}:
                return False, None, None, 0, "bad_file_spec"
            name, size, sha, kind, shown = f["name"], f["size"], f["sha256"], f["kind"], f["shown"]
            if (not isinstance(name, str) or len(name) > 201 or not 1 <= _utf8_len(name) <= 804
                    or remote_agent.safe_name(name) != name or not remote_agent._STORED_NAME.fullmatch(name)
                    or name in seen_names
                    or not sfx.is_strict_int(size) or not 1 <= size <= remote_agent.FILE_CAP
                    or kind not in ("image", "file")
                    or not isinstance(sha, str) or not _HEX64_RE.fullmatch(sha)):
                return False, None, None, 0, "bad_file_spec"
            if shown is not None:
                if (not isinstance(shown, str) or len(shown) > 1000
                        or _utf8_len(shown) < 0 or _utf8_len(shown) > 4000 or _has_ctrl(shown)):
                    return False, None, None, 0, "bad_file_spec"
            if remote_agent.file_verdict(shown or name):
                return False, None, None, 0, "file_refused"
            seen_names.add(name)
            total += size
            if total > STORE_FILES_MAX_TOTAL:
                return False, None, None, 0, "file_too_large"
        if body_len != total:
            return False, None, None, total, "body_length_mismatch"
        return True, mode, dict(hello_obj), total, ""

    if mode == "spawn":
        req_keys = {"op", "mode", "kind", "name", "label", "cwd", "args"}
        if not req_keys.issubset(hello_obj.keys()) or not set(hello_obj.keys()).issubset(
                req_keys | {"host_label", "resume"}):
            return False, None, None, 0, "bad_spawn_keys"
        if "resume" in hello_obj and not (isinstance(hello_obj["resume"], str)
                                          and remote_agent._SID.fullmatch(hello_obj["resume"])):
            return False, None, None, 0, "bad_spawn_resume"
        if body_len != 0:
            return False, None, None, 0, "trailing_bytes"
        skind, sname, slabel, scwd, sargs = (
            hello_obj["kind"], hello_obj["name"], hello_obj["label"], hello_obj["cwd"], hello_obj["args"]
        )
        if (skind not in remote_agent.AGENT_KINDS
                or not isinstance(sname, str) or not _NAME_RE.fullmatch(sname)
                or not isinstance(slabel, str) or not slabel.strip() or len(slabel) > 60
                or not 1 <= _utf8_len(slabel) <= 240 or _has_ctrl(slabel)
                or not _valid_spawn_cwd(scwd)):
            return False, None, None, 0, "bad_spawn_fields"
        ok_a, rebuilt, a_why = validate_and_rebuild_spawn_args(skind, sname, sargs)
        if not ok_a:
            return False, None, None, 0, a_why
        if "resume" in hello_obj and not has_valid_epoch:
            if any(tok in ("--dangerously-skip-permissions", "--dangerously-bypass-approvals-and-sandbox")
                   for tok in rebuilt):
                return False, None, None, 0, "resume_bypass_requires_epoch"
        norm = dict(hello_obj, args=rebuilt)
        return True, mode, norm, 0, ""

    if mode == "cleanup_test":
        if not {"op", "mode", "path"}.issubset(hello_obj.keys()) or not set(hello_obj.keys()).issubset(
                {"op", "mode", "path", "label"}):
            return False, None, None, 0, "bad_cleanup_keys"
        if body_len != 0:
            return False, None, None, 0, "trailing_bytes"
        if not _valid_test_root_child(hello_obj["path"]):
            return False, None, None, 0, "bad_test_path"
        return True, mode, dict(hello_obj), 0, ""

    if mode == "make_test":
        if not {"op", "mode", "name"}.issubset(hello_obj.keys()) or not set(hello_obj.keys()).issubset(
                {"op", "mode", "name", "label"}):
            return False, None, None, 0, "bad_make_test_keys"
        if body_len != 0:
            return False, None, None, 0, "trailing_bytes"
        if not isinstance(hello_obj["name"], str) or not _NAME_RE.fullmatch(hello_obj["name"]):
            return False, None, None, 0, "bad_test_name"
        return True, mode, dict(hello_obj), 0, ""

    if mode == "forget_projects":
        if not {"op", "mode", "paths"}.issubset(hello_obj.keys()) or not set(hello_obj.keys()).issubset(
                {"op", "mode", "paths", "label"}):
            return False, None, None, 0, "bad_forget_keys"
        if body_len != 0:
            return False, None, None, 0, "trailing_bytes"
        paths = hello_obj["paths"]
        if (not isinstance(paths, list) or not 1 <= len(paths) <= 20
                or len(set(paths)) != len(paths)
                or not all(_valid_test_root_child(p) for p in paths)):
            return False, None, None, 0, "bad_forget_paths"
        return True, mode, dict(hello_obj), 0, ""

    if mode == "move_herdr":
        req_keys = {"op", "mode", "sid", "pid", "procStart", "req"}
        if not req_keys.issubset(hello_obj.keys()) or not set(hello_obj.keys()).issubset(req_keys | {"label"}):
            return False, None, None, 0, "bad_move_herdr_keys"
        if body_len != 0:
            return False, None, None, 0, "trailing_bytes"
        sid, pid, ps, req_id = hello_obj["sid"], hello_obj["pid"], hello_obj["procStart"], hello_obj["req"]
        if (not isinstance(sid, str) or not 1 <= _utf8_len(sid) <= 128 or _has_ctrl(sid)
                or not sfx.is_strict_int(pid) or not 2 <= pid <= MAX_PID
                or not _valid_proc_start(ps)
                or not isinstance(req_id, str) or not _REQ_RE.fullmatch(req_id)):
            return False, None, None, 0, "bad_move_herdr_fields"
        return True, mode, dict(hello_obj), 0, ""

    if mode == "send":
        if body_len != 0:
            return False, None, None, 0, "trailing_bytes"
        base_req = {"op", "mode", "action", "sid", "pid", "pane", "req"}
        if not base_req.issubset(hello_obj.keys()):
            return False, None, None, 0, "bad_send_keys"
        action, sid, pid, pane, req_id = (
            hello_obj["action"], hello_obj["sid"], hello_obj["pid"], hello_obj["pane"], hello_obj["req"]
        )
        if (not isinstance(sid, str) or not 1 <= _utf8_len(sid) <= 128 or _has_ctrl(sid)
                or not sfx.is_strict_int(pid) or not 2 <= pid <= MAX_PID
                or not isinstance(pane, str) or not 1 <= _utf8_len(pane) <= 256
                or _has_ctrl(pane) or pane.startswith("-")
                or not isinstance(req_id, str) or not _REQ_RE.fullmatch(req_id)):
            return False, None, None, 0, "bad_send_fields"
        if "remember" in hello_obj and hello_obj["remember"] is not None:
            if not _validate_remember_record(hello_obj["remember"]):
                return False, None, None, 0, "bad_send_remember"
        extra_keys = set(hello_obj.keys()) - (base_req | {"label", "remember"})
        if action == "prompt":
            if "text" not in extra_keys or not extra_keys.issubset({"text", "files", "stored", "files_note"}):
                return False, None, None, 0, "bad_prompt_keys"
            text = hello_obj["text"]
            if not isinstance(text, str) or "\x00" in text or not 1 <= _utf8_len(text) <= 256 * 1024:
                return False, None, None, 0, "bad_prompt_text"
            has_files = "files" in hello_obj and hello_obj["files"] is not None
            has_stored = "stored" in hello_obj and hello_obj["stored"] is not None
            if has_files and has_stored:
                return False, None, None, 0, "files_and_stored_mutually_exclusive"
            if has_files and not _validate_send_files(hello_obj["files"]):
                return False, None, None, 0, "bad_send_files"
            if has_stored and not _validate_send_stored(hello_obj["stored"]):
                return False, None, None, 0, "bad_send_stored"
            if "files_note" in hello_obj and hello_obj["files_note"] is not None:
                fn = hello_obj["files_note"]
                if not isinstance(fn, str) or "\x00" in fn or not 0 <= _utf8_len(fn) <= 4096:
                    return False, None, None, 0, "bad_files_note"
        elif action == "type":
            if "text" not in extra_keys or not extra_keys.issubset({"text", "expected_menu"}):
                return False, None, None, 0, "bad_type_keys"
            text = hello_obj["text"]
            if not isinstance(text, str) or not 1 <= _utf8_len(text) <= 4096 or _has_ctrl(text):
                return False, None, None, 0, "bad_type_text"
            if "expected_menu" in hello_obj and not remote_agent.validate_expected_menu_spec(hello_obj["expected_menu"]):
                return False, None, None, 0, "bad_expected_menu"
        elif action == "keys":
            if "keys" not in extra_keys or not extra_keys.issubset({"keys", "require_blocked", "expected_menu"}):
                return False, None, None, 0, "bad_keys_fields"
            keys = hello_obj["keys"]
            if (not isinstance(keys, list) or not 1 <= len(keys) <= 16
                    or not all(isinstance(k, str) and k in REMOTE_KEYS for k in keys)):
                return False, None, None, 0, "bad_keys_values"
            if "require_blocked" in hello_obj and not isinstance(hello_obj["require_blocked"], bool):
                return False, None, None, 0, "bad_require_blocked"
            if "expected_menu" in hello_obj and not remote_agent.validate_expected_menu_spec(hello_obj["expected_menu"]):
                return False, None, None, 0, "bad_expected_menu"
        elif action == "clear_draft":
            if extra_keys:
                return False, None, None, 0, "bad_clear_draft_keys"
        elif action == "relaunch":
            if not extra_keys.issubset({"model", "effort"}):
                return False, None, None, 0, "bad_relaunch_keys"
            if not _validate_relaunch_model_effort(hello_obj.get("model"), hello_obj.get("effort")):
                return False, None, None, 0, "bad_relaunch_fields"
        else:
            return False, None, None, 0, "unknown_send_action"
        return True, mode, dict(hello_obj), 0, ""

    return False, None, None, 0, "unknown_mode"


def _check_admission_leader(root: Path, owner: dict, *, me: str, now: float = None):
    """Verify active leader.json matches owner (node, pid, epoch) and owner node has a fresh heartbeat
    (plus local PID liveness when owner.node == me). Always fails closed on any missing/unsafe/unreadable/stale."""
    lst, lrec, lwhy = read_leader_status(root)
    if lst != "active":
        return False, ("unsafe_leader" if lst == "unsafe" else "stale_leader")
    if (lrec["epoch"] != owner["epoch"] or lrec["node"] != owner["node"] or lrec["pid"] != owner["pid"]):
        return False, "stale_leader"
    if owner["node"] == me:
        try:
            os.kill(owner["pid"], 0)
        except ProcessLookupError:
            return False, "owner_dead"
        except PermissionError:
            pass
    hst, _, _ = read_heartbeat_status(root, owner["node"], now=now, stale=STALE)
    if hst != "healthy":
        return False, ("unsafe_heartbeat" if hst == "unsafe" else "owner_heartbeat_stale")
    return True, ""


def _resolve_server_topology(nodes=None, gateways=None, owned_hosts=None, frontdesk_node=None):
    """Resolve configured server topology from clusters.json and config, failing closed on disagreement."""
    import clusters
    import common
    cl_nodes = clusters.safe_server_nodes()
    cl_gateways = clusters.safe_gateways()
    cl_owned = clusters.safe_owned_hosts("server")
    cfg_nodes = common.setting("SERVER_NODES")
    if nodes is None:
        if cl_nodes:
            eff_nodes = set(cl_nodes)
        elif isinstance(cfg_nodes, dict):
            eff_nodes = set(cfg_nodes)
        elif isinstance(cfg_nodes, (list, tuple, set)):
            eff_nodes = set(cfg_nodes)
        else:
            eff_nodes = set()
    else:
        eff_nodes = set(nodes)
    eff_gateways = dict(cl_gateways if gateways is None else gateways)
    if owned_hosts is None:
        eff_owned = dict(cl_owned)
        # If clusters.json disagrees with config REMOTE_HOSTS (when explicitly set on server), intersect (fail closed)
        cfg_remote = common.setting("REMOTE_HOSTS")
        if isinstance(cfg_remote, dict) and cl_owned:
            eff_owned = {k: v for k, v in cl_owned.items() if cfg_remote.get(k) == v}
        elif isinstance(cfg_remote, dict) and not cl_owned:
            eff_owned = {}
    else:
        eff_owned = dict(owned_hosts)
    if frontdesk_node is None:
        eff_fd = str(common.setting("FRONTDESK_NODE") or "")
    else:
        eff_fd = str(frontdesk_node or "")
    return eff_nodes, eff_gateways, eff_owned, eff_fd


def authorize_request(spec_obj, hello_obj, body_len: int, *, has_eof: bool, me: str,
                      nodes, gateways, owned_hosts, frontdesk_node: str,
                      leader_check_fn, gate_paused_fn, gate_cmd_fn):
    """Single pure authorization decision function shared by Relay and local Transport.
    Returns (ok, decision_dict_or_None, reason)."""
    ok_s, spec, s_why = validate_spec(spec_obj, nodes=nodes, gateways=gateways, me=me, frontdesk_node=frontdesk_node)
    if not ok_s:
        return False, None, s_why

    owner = spec["owner"]
    has_valid_epoch = False
    if owner["epoch"] is not None:
        ok_l, l_why = leader_check_fn(owner)
        if not ok_l:
            return False, None, l_why  # never downgrade an invalid/stale epoch to no-epoch
        has_valid_epoch = True

    kind = spec["kind"]
    if kind == "frontdesk":
        if not has_valid_epoch:
            return False, None, "epoch_required"
        if not has_eof:
            return False, None, "eof_required"
        if body_len != 0:
            return False, None, "trailing_bytes"
        ok_r, norm_req, r_why = sfx.validate_request(hello_obj)
        if not ok_r:
            return False, None, r_why
        return True, {
            "spec": spec,
            "kind": "frontdesk",
            "mode": "frontdesk_turn",
            "hello": norm_req,
            "has_epoch": True,
            "exec_ceiling": None,
        }, ""

    if kind == "gate":
        if not has_valid_epoch:
            return False, None, "epoch_required"
        if not has_eof or hello_obj is not None or body_len != 0:
            return False, None, "gate_input_must_be_empty"
        cmd = gate_cmd_fn(spec["op"])
        if not cmd:
            return False, None, "gate_command_not_allowed"
        return True, {
            "spec": spec,
            "kind": "gate",
            "mode": "gate",
            "hello": None,
            "cmd": list(cmd),
            "has_epoch": True,
            "exec_ceiling": EXEC_CEILINGS["gate"],
        }, ""

    # kind in ("agent", "ssh"): narrow target verification
    if kind == "agent":
        if me not in nodes or me not in owned_hosts or owned_hosts.get(me) != me:
            return False, None, "target_not_owned"
        expected_labels = {me}
    else:
        target = spec["target"]
        if gateways.get(target) != me or me not in nodes:
            return False, None, "target_not_reached_from_here"
        matching_labels = {lb for lb, tgt in owned_hosts.items() if tgt == target}
        if not matching_labels:
            return False, None, "target_not_owned"
        if gate_paused_fn(me):
            return False, None, "gateway_paused"
        expected_labels = matching_labels

    ok_h, mode, norm_hello, _, h_why = _validate_agent_hello(
        hello_obj, body_len=body_len, has_eof=has_eof,
        has_valid_epoch=has_valid_epoch, expected_route_labels=expected_labels,
    )
    if not ok_h:
        return False, None, h_why
    return True, {
        "spec": spec,
        "kind": kind,
        "mode": mode,
        "hello": norm_hello,
        "has_epoch": has_valid_epoch,
        "exec_ceiling": EXEC_CEILINGS.get(mode),
    }, ""


def authorize_local_frontdesk(root: Path, transport, node: str, req: dict):
    """Shared local frontdesk authorization used by server_frontdesk.spawner() on the local node."""
    me = getattr(transport, "me", "")
    nodes_arg = getattr(transport, "nodes", None)
    gateways_arg = getattr(transport, "gateways", None)
    owned_arg = getattr(transport, "owned_hosts", None)
    fd_arg = getattr(transport, "frontdesk_node", None)
    eff_nodes, eff_gateways, eff_owned, eff_fd = _resolve_server_topology(
        nodes=nodes_arg, gateways=gateways_arg, owned_hosts=owned_arg, frontdesk_node=fd_arg,
    )
    spec = {
        "version": SPEC_VERSION,
        "kind": "frontdesk",
        "owner": {"node": me, "pid": os.getpid(), "epoch": getattr(transport, "epoch", None)},
    }
    now = transport.clock() if callable(getattr(transport, "clock", None)) else time.time()
    ok, _, why = authorize_request(
        spec, req, 0,
        has_eof=True, me=node,
        nodes=eff_nodes, gateways=eff_gateways, owned_hosts=eff_owned, frontdesk_node=eff_fd,
        leader_check_fn=lambda owner: _check_admission_leader(Path(root), owner, me=node, now=now),
        gate_paused_fn=lambda n: False,
        gate_cmd_fn=access_gate.command,
    )
    return ok, why


# ------------------------------------------------------------------ incremental input framer
class InputFramer:
    """Incrementally strips optional remote.payload() bootstrap, extracts bounded hello JSON line,
    and spools/bounds any file body before child launch."""

    def __init__(self, kind: str, known: dict):
        self.kind = kind
        self.known = known or {}
        self.phase = "gate" if kind == "gate" else ("hello" if kind == "frontdesk" else "detect_boot")
        self.buf = bytearray()
        self.boot_header = None
        self.boot_len = 0
        self.boot_sha = None
        self.hello_obj = None
        self.hello_bytes = None
        self.mode = None
        self.expected_body_len = 0
        self.body_len = 0
        self.body_spool = None
        self.watch_extra = bytearray()
        self.eof = False
        self.error = None

    @property
    def max_hello_bytes(self) -> int:
        return FRONTDESK_HELLO_MAX if self.kind == "frontdesk" else AGENT_HELLO_MAX

    def max_total_input(self) -> int:
        if self.kind == "gate":
            return 0
        if self.kind == "frontdesk":
            return FRONTDESK_HELLO_MAX
        return BOOTSTRAP_HEADER_MAX + BOOTSTRAP_PACKED_MAX + AGENT_HELLO_MAX + STORE_FILES_MAX_TOTAL

    def close(self) -> None:
        if self.body_spool is not None:
            try:
                self.body_spool.close()
            except Exception:
                pass
            self.body_spool = None

    def detach_body_spool(self):
        """Transfer ownership of the spooled body file (rewound to offset 0) to an async stdin writer."""
        spool = self.body_spool
        self.body_spool = None
        if spool is not None:
            spool.seek(0)
        return spool

    def _fail(self, reason: str) -> None:
        if self.error is None:
            self.error = reason
        self.phase = "error"

    def feed(self, chunk: bytes) -> None:
        if self.error is not None:
            return
        if chunk:
            if self.phase == "body":
                self._append_body(chunk)
                return
            if self.phase == "watch":
                self.watch_extra.extend(chunk)
                return
            self.buf.extend(chunk)
        self._advance()

    def mark_eof(self) -> None:
        self.eof = True
        self._advance()
        if self.error is not None:
            return
        if self.phase == "gate":
            if self.buf:
                self._fail("gate_input_must_be_empty")
            else:
                self.phase = "ready"
        elif self.phase in ("detect_boot", "boot_header", "boot_body", "hello"):
            self._fail("incomplete_hello")
        elif self.phase == "body":
            if self.body_len != self.expected_body_len:
                self._fail("body_length_mismatch")
            else:
                self.phase = "ready"

    def _append_body(self, data: bytes) -> None:
        if not data:
            return
        if self.expected_body_len == 0:
            self._fail("trailing_bytes")
            return
        if self.body_len + len(data) > self.expected_body_len:
            self._fail("trailing_bytes")
            return
        if self.body_spool is None:
            self.body_spool = tempfile.SpooledTemporaryFile(max_size=1024 * 1024, mode="w+b")
        self.body_spool.write(data)
        self.body_len += len(data)

    def _advance(self) -> None:
        while self.error is None:
            if self.phase == "gate":
                if self.buf:
                    self._fail("gate_input_must_be_empty")
                return
            if self.phase == "detect_boot":
                if not self.buf:
                    return
                if len(self.buf) < len(_MAGIC_BYTES):
                    if _MAGIC_BYTES.startswith(bytes(self.buf)):
                        if not self.eof:
                            return
                    self.phase = "hello"
                    continue
                if bytes(self.buf[:len(_MAGIC_BYTES)]) == _MAGIC_BYTES:
                    self.phase = "boot_header"
                    continue
                self.phase = "hello"
                continue
            if self.phase == "boot_header":
                nl = self.buf.find(b"\n")
                if nl < 0:
                    if len(self.buf) > BOOTSTRAP_HEADER_MAX:
                        self._fail("bad_bootstrap")
                    return
                if nl + 1 > BOOTSTRAP_HEADER_MAX:
                    self._fail("bad_bootstrap")
                    return
                head = bytes(self.buf[:nl])
                del self.buf[:nl + 1]
                parts = head.split(b" ")
                if (len(parts) != 3 or parts[0] != _MAGIC_BYTES
                        or not parts[1].isdigit() or not _HEX64_RE.fullmatch(parts[2].decode("ascii", "ignore"))):
                    self._fail("bad_bootstrap")
                    return
                plen = int(parts[1])
                if not 0 < plen <= BOOTSTRAP_PACKED_MAX:
                    self._fail("bad_bootstrap")
                    return
                self.boot_header = head + b"\n"
                self.boot_len = plen
                self.boot_sha = parts[2]
                self.phase = "boot_body"
                continue
            if self.phase == "boot_body":
                if len(self.buf) < self.boot_len:
                    return
                packed = bytes(self.buf[:self.boot_len])
                del self.buf[:self.boot_len]
                if hashlib.sha256(packed).hexdigest().encode("ascii") != self.boot_sha:
                    self._fail("bad_bootstrap")
                    return
                whole = self.boot_header + packed
                matched_kind = self.known.get(whole)
                if matched_kind == "frontdesk":
                    self._fail("wrong_bootstrap_kind")
                    return
                self.boot_header = None
                self.phase = "hello"
                continue
            if self.phase == "hello":
                if self.kind == "frontdesk" and bytes(self.buf[:len(_MAGIC_BYTES)]).startswith(_MAGIC_BYTES):
                    self._fail("unexpected_bootstrap")
                    return
                nl = self.buf.find(b"\n")
                if nl < 0:
                    if len(self.buf) > self.max_hello_bytes:
                        self._fail("hello_too_large")
                    return
                if nl + 1 > self.max_hello_bytes:
                    self._fail("hello_too_large")
                    return
                line = bytes(self.buf[:nl])
                del self.buf[:nl + 1]
                try:
                    obj = sfx.strict_loads(line, max_depth=sfx.JSON_MAX_DEPTH, require_object=True)
                except ValueError:
                    self._fail("bad_hello_json")
                    return
                self.hello_obj = obj
                self.hello_bytes = line + b"\n"
                if self.kind == "frontdesk":
                    self.mode = "frontdesk_turn"
                    self.expected_body_len = 0
                    self.phase = "body"
                    if self.buf:
                        rem = bytes(self.buf)
                        self.buf.clear()
                        self._append_body(rem)
                    return
                mode = obj.get("mode")
                self.mode = mode if isinstance(mode, str) else None
                if mode == "watch":
                    self.phase = "watch"
                    if self.buf:
                        self.watch_extra.extend(self.buf)
                        self.buf.clear()
                    return
                if mode == "store_files" and isinstance(obj.get("files"), list):
                    total = 0
                    for f in obj["files"]:
                        sz = f.get("size") if isinstance(f, dict) else None
                        if sfx.is_strict_int(sz) and 0 < sz <= remote_agent.FILE_CAP:
                            total += sz
                            if total > STORE_FILES_MAX_TOTAL:
                                self._fail("file_too_large")
                                return
                        else:
                            # Defer exact rejection to authorize_request, do not allow arbitrary body
                            total = 0
                            break
                    self.expected_body_len = total
                else:
                    self.expected_body_len = 0
                self.phase = "body"
                if self.buf:
                    rem = bytes(self.buf)
                    self.buf.clear()
                    self._append_body(rem)
                return
            return

    def hello_parsed(self) -> bool:
        return self.phase in ("body", "watch", "ready")

    def read_body_bytes(self) -> bytes:
        if self.body_spool is None:
            return b""
        self.body_spool.seek(0)
        return self.body_spool.read()

    def copy_body_to(self, stream) -> None:
        if self.body_spool is None:
            return
        self.body_spool.seek(0)
        while True:
            chunk = self.body_spool.read(65536)
            if not chunk:
                break
            stream.write(chunk)
        stream.flush()


# ------------------------------------------------------------------ leader side (FsProcess & local Transport)
class _In:
    """Caller stdin for FsProcess. Strips an optional leading remote.payload() incrementally while always
    returning the original caller byte count written. Rejects writes after close; close is idempotent."""

    def __init__(self, proc):
        self.proc = proc
        self._buf = bytearray()
        self._boot_state = "pass" if proc.spec_kind in ("frontdesk", "gate") else "detect"
        self._boot_len = 0
        self._boot_sha = None
        self._boot_head = None
        self._lock = threading.Lock()

    def write(self, data: bytes) -> int:
        raw = bytes(data)
        orig_len = len(raw)
        with self._lock:
            if self.proc.stdin_closed:
                raise ValueError("stdin closed")
            if not raw:
                return 0
            if self._boot_state == "pass":
                append(self.proc.dir / "in", raw)
                return orig_len
            self._buf.extend(raw)
            out = self._consume_boot()
            if out:
                append(self.proc.dir / "in", out)
            return orig_len

    def _consume_boot(self) -> bytes:
        while True:
            if self._boot_state == "detect":
                if len(self._buf) < len(_MAGIC_BYTES):
                    if _MAGIC_BYTES.startswith(bytes(self._buf)):
                        return b""
                    self._boot_state = "pass"
                    out = bytes(self._buf)
                    self._buf.clear()
                    return out
                if bytes(self._buf[:len(_MAGIC_BYTES)]) == _MAGIC_BYTES:
                    self._boot_state = "header"
                    continue
                self._boot_state = "pass"
                out = bytes(self._buf)
                self._buf.clear()
                return out
            if self._boot_state == "header":
                nl = self._buf.find(b"\n")
                if nl < 0:
                    if len(self._buf) > BOOTSTRAP_HEADER_MAX:
                        self.proc.kill()
                        raise ValueError("unknown payload")
                    return b""
                if nl + 1 > BOOTSTRAP_HEADER_MAX:
                    self.proc.kill()
                    raise ValueError("unknown payload")
                head = bytes(self._buf[:nl])
                del self._buf[:nl + 1]
                parts = head.split(b" ")
                if (len(parts) != 3 or parts[0] != _MAGIC_BYTES
                        or not parts[1].isdigit() or not _HEX64_RE.fullmatch(parts[2].decode("ascii", "ignore"))):
                    self.proc.kill()
                    raise ValueError("unknown payload")
                plen = int(parts[1])
                if not 0 < plen <= BOOTSTRAP_PACKED_MAX:
                    self.proc.kill()
                    raise ValueError("unknown payload")
                self._boot_head = head + b"\n"
                self._boot_len = plen
                self._boot_sha = parts[2]
                self._boot_state = "body"
                continue
            if self._boot_state == "body":
                if len(self._buf) < self._boot_len:
                    return b""
                packed = bytes(self._buf[:self._boot_len])
                del self._buf[:self._boot_len]
                if hashlib.sha256(packed).hexdigest().encode("ascii") != self._boot_sha:
                    self.proc.kill()
                    raise ValueError("unknown payload")
                if self.proc.known.get(self._boot_head + packed) == "frontdesk":
                    self.proc.kill()
                    raise ValueError("unknown payload")
                self._boot_state = "pass"
                out = bytes(self._buf)
                self._buf.clear()
                return out
            return b""

    def flush(self):
        pass

    def close(self):
        with self._lock:
            if self.proc.stdin_closed:
                return
            self.proc.stdin_closed = True
            if getattr(self.proc, "_killed", False):
                self._buf.clear()
                return
            if self._buf and self._boot_state == "detect":
                try:
                    append(self.proc.dir / "in", bytes(self._buf))
                except OSError:
                    pass
                self._buf.clear()
            elif self._buf and self._boot_state in ("header", "body"):
                # Incomplete bootstrap at close -> let relay see malformed prefix and refuse
                try:
                    append(self.proc.dir / "in", (self._boot_head or b"") + bytes(self._buf))
                except OSError:
                    pass
                self._buf.clear()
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

    def feed_diagnostics(self, feed_fn, *, chunk_bytes: int = 65536) -> None:
        """Stream err file in bounded chunks (past 1 MiB) into feed_fn without calling proc.cleanup()."""
        path = self.proc.dir / "err"
        try:
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(chunk_bytes)
                    if not chunk:
                        break
                    feed_fn(chunk)
        except OSError:
            pass
        note = getattr(self.proc, "note", "")
        if note:
            feed_fn(note.encode("utf-8", "replace"))


class FsProcess:
    """One connection to the agent/frontdesk/ssh/gate on another node, shaped like subprocess.Popen."""

    def __init__(self, root: Path, node: str, *, poll_every=POLL, clock=time.time, sleep=time.sleep,
                 claim_wait=CLAIM_WAIT, stale=STALE, initial: bytes = b"", eof: bool = False, spec: dict = None,
                 known: dict = None, epoch: str = None, owner_node: str = None,
                 on_unconfirmed=None, on_confirmed=None, publish_guard=None):
        self.root, self.node, self.clock, self.sleep = Path(root), node, clock, sleep
        self.known = known if known is not None else known_payloads()
        raw_spec = dict(spec or {"kind": "agent"})
        self.spec_kind = raw_spec.get("kind") or "agent"
        if initial and self.spec_kind in ("agent", "ssh"):
            kind, initial = strip_payload(initial, self.known)
            if kind == "refused" or kind == "frontdesk":
                raise ValueError("unknown payload")
        onode = owner_node if owner_node is not None else relay_node()
        full_spec = dict(raw_spec, version=SPEC_VERSION,
                         owner={"node": onode, "pid": os.getpid(), "epoch": epoch})
        self.poll_every, self.claim_wait, self.stale = poll_every, claim_wait, stale
        self.returncode, self.pid, self.note, self.stdin_closed = None, None, "", False
        self._killed = False
        self.exit_reason = None
        self.cleanup_confirmed = False
        self.local_failed = False
        self._exit_observed = False
        self._state_lock = threading.Lock()
        self._on_unconfirmed = on_unconfirmed
        self._on_confirmed = on_confirmed
        self._notified_unconfirmed = False
        self._notified_confirmed = False
        private_dir(self.root)
        private_dir(self.root / "nodes")
        private_dir(node_dir(self.root, node))
        conns = private_dir(node_dir(self.root, node) / "conn")
        cid = time.strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:10]
        tmp = conns / f".{cid}"
        tmp.mkdir(mode=0o700)
        os.chmod(tmp, 0o700)
        sfx.secure_write_atomic(tmp / "in", bytes(initial), mode=0o600, check_parent_private=True)
        sfx.secure_write_atomic(tmp / "spec.json", json.dumps(full_spec).encode("utf-8"), mode=0o600,
                                check_parent_private=True)
        if eof:
            touch(tmp / "in.eof")
            self.stdin_closed = True
        try:
            if callable(publish_guard):
                with publish_guard():
                    os.rename(tmp, conns / cid)
            else:
                os.rename(tmp, conns / cid)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        self.dir, self.cid, self.started = conns / cid, cid, clock()
        self.stdin, self.stdout, self.stderr = _In(self), _Out(self, "out"), _Err(self)

    def _notify_outcome(self, confirmed: bool) -> None:
        cb = None
        with self._state_lock:
            if confirmed:
                if not self._notified_confirmed:
                    self._notified_confirmed = True
                    cb = self._on_confirmed
            else:
                if not self._notified_unconfirmed:
                    self._notified_unconfirmed = True
                    cb = self._on_unconfirmed
        if callable(cb):
            try:
                cb(self)
            except Exception:
                pass

    def _read_exit_record(self):
        st, done, why = sfx.secure_read_json(
            str(self.dir / "exit"),
            max_bytes=SECURITY_FILE_MAX_BYTES,
            max_depth=sfx.JSON_MAX_DEPTH,
            require_mode=0o600,
        )
        if st == "ok":
            if not isinstance(done, dict) or not sfx.is_strict_int(done.get("rc")):
                return "bad", None, "invalid_exit_record", False
            reason = done.get("why") if isinstance(done.get("why"), str) else ""
            cleaned_flag = done.get("cleaned")
            cleaned = (cleaned_flag is True) and (reason not in ("reap_failed", "cleanup_failed", "relay_restarted"))
            return "ok", int(done["rc"]), reason, cleaned
        if st in ("unsafe", "invalid"):
            return "bad", None, why or st, False
        return "missing", None, why or st, False

    def _fail_locked(self, note: str, reason: str = "local_failure") -> None:
        self.note = note + "\n"
        if self.returncode is None:
            self.returncode = 255
        if not self.exit_reason:
            self.exit_reason = reason
        self.cleanup_confirmed = False
        self.local_failed = True

    def poll(self):
        with self._state_lock:
            if self.returncode is not None:
                return self.returncode
        est, rc, why, cleaned = self._read_exit_record()
        do_kill = False
        notify_val = None
        with self._state_lock:
            if self.returncode is not None:
                return self.returncode
            if est == "ok":
                self.returncode = rc
                self.exit_reason = why or None
                self.cleanup_confirmed = bool(cleaned)
                self._exit_observed = True
                notify_val = bool(cleaned)
            elif est == "bad":
                self._fail_locked(f"relay: {self.node} 的退出记录不安全或已损坏（{why}）", reason=why or "bad_exit")
                do_kill = True
                notify_val = False
            elif not (self.dir / "claimed").exists():
                if self.clock() - self.started > self.claim_wait:
                    self._fail_locked(f"relay: {self.node} 的本机进程没有接这个连接（{self.claim_wait} 秒内）",
                                      reason="claim_timeout")
                    do_kill = True
                    notify_val = False
            elif not alive(self.root, self.node, self.clock(), self.stale):
                self._fail_locked(f"relay: {self.node} 的本机进程已经 {self.stale} 秒没有心跳",
                                  reason="heartbeat_stale")
                do_kill = True
                notify_val = False
            res = self.returncode
        if do_kill:
            self.kill()
        if notify_val is not None:
            self._notify_outcome(notify_val)
        return res

    def _fail(self, note, reason: str = "local_failure"):
        with self._state_lock:
            self._fail_locked(note, reason=reason)
        self.kill()
        self._notify_outcome(False)

    def refresh_cleanup_status(self) -> bool:
        """Return True ONLY when a valid remote exit record explicitly confirms cleanup completed."""
        with self._state_lock:
            if self._exit_observed:
                return self.cleanup_confirmed
        est, rc, why, cleaned = self._read_exit_record()
        notify_val = None
        do_kill = False
        with self._state_lock:
            if self._exit_observed:
                return self.cleanup_confirmed
            if est == "ok":
                if self.returncode is None:
                    self.returncode = rc
                if not self.exit_reason and why:
                    self.exit_reason = why
                self.cleanup_confirmed = bool(cleaned)
                self._exit_observed = True
                notify_val = bool(cleaned)
                result = self.cleanup_confirmed
            elif est == "bad":
                self._fail_locked(f"relay: {self.node} 的退出记录不安全或已损坏（{why}）", reason=why or "bad_exit")
                do_kill = True
                notify_val = False
                result = False
            else:
                result = False
        if do_kill:
            self.kill()
        if notify_val is not None:
            self._notify_outcome(notify_val)
        return result

    @property
    def cleanup_ok(self) -> bool:
        return self.refresh_cleanup_status()

    def terminate_and_wait(self, timeout: float = 10.0) -> bool:
        """Request remote termination and wait up to `timeout` for explicit remote cleanup confirmation.
        Returns True only when a valid remote exit record explicitly confirms cleanup."""
        self.kill()
        try:
            self.stdin.close()
        except (OSError, ValueError):
            pass
        if self.refresh_cleanup_status():
            return True
        with self._state_lock:
            if self._exit_observed:
                return self.cleanup_confirmed
            already_local_failed = self.local_failed
        if already_local_failed:
            if not (self.dir / "claimed").exists() or not alive(self.root, self.node, self.clock(), self.stale):
                self._notify_outcome(False)
                return False
        limit = 10.0 if timeout is None else max(0.0, float(timeout))
        clock_deadline = self.clock() + limit
        mono_deadline = time.monotonic() + limit
        while True:
            self.poll()
            if self.refresh_cleanup_status():
                return True
            with self._state_lock:
                if self._exit_observed:
                    return self.cleanup_confirmed
                if self.local_failed:
                    break
            if self.clock() >= clock_deadline or time.monotonic() >= mono_deadline:
                break
            self.sleep(self.poll_every)
        self._notify_outcome(False)
        return False

    def wait(self, timeout=None):
        deadline = None if timeout is None else self.clock() + timeout
        while self.poll() is None:
            if deadline is not None and self.clock() >= deadline:
                raise subprocess.TimeoutExpired("fs-relay", timeout)
            self.sleep(self.poll_every)
        return self.returncode

    def kill(self):
        self._killed = True
        try:
            touch(self.dir / "kill")
        except OSError:
            pass

    terminate = kill

    def cleanup(self) -> bool:
        with self._state_lock:
            if not self.cleanup_confirmed:
                return False
        shutil.rmtree(self.dir, ignore_errors=True)
        return True


# ------------------------------------------------------------------ deferred local Transport.popen proxy
class _ProxyPipe:
    """Thread-safe stream view over either an OS pipe (before/after spawn) or an in-memory buffer."""

    def __init__(self, r_fd: int):
        self._f = os.fdopen(r_fd, "rb", buffering=0)

    def fileno(self) -> int:
        return self._f.fileno()

    def readline(self, size: int = -1) -> bytes:
        return self._f.readline(size)

    def read(self, size: int = -1) -> bytes:
        return self._f.read(size)

    def close(self):
        try:
            self._f.close()
        except OSError:
            pass

    def __iter__(self):
        return iter(self.readline, b"")


class _DeferredStdin:
    def __init__(self, proxy):
        self._proxy = proxy

    def write(self, data: bytes) -> int:
        return self._proxy._stdin_write(data)

    def flush(self):
        self._proxy._stdin_flush()

    def close(self):
        self._proxy._stdin_close()


# ------------------------------------------------------------------ shared runtime liveness & async stdin
def check_owner_state(root: Path, me: str, owner: dict, *, has_epoch: bool, now: float):
    """3-state liveness check using the frozen admitted owner snapshot (never rereads spec.json
    or mutable Transport.epoch). Returns ('healthy' | 'confirmed_loss' | 'unknown', reason)."""
    node, pid, epoch = owner["node"], owner["pid"], owner["epoch"]
    if has_epoch:
        lst, lrec, lwhy = read_leader_status(root)
        if lst == "unsafe":
            return "confirmed_loss", "unsafe_leader"
        if lst == "retired":
            if lrec["epoch"] == epoch:
                return "confirmed_loss", "leader_retired"
            return "confirmed_loss", "leader_changed"
        if lst == "active":
            if lrec["epoch"] != epoch or lrec["node"] != node or lrec["pid"] != pid:
                return "confirmed_loss", "leader_changed"
        elif lst == "legacy":
            return "confirmed_loss", "legacy_leader"
        else:
            return "unknown", f"leader_{lst}:{lwhy}"

    if node == me:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return "confirmed_loss", "owner_pid_gone"
        except PermissionError:
            pass
        if has_epoch:
            hst, _, hwhy = read_heartbeat_status(root, node, now=now, stale=STALE)
            if hst == "unsafe":
                return "confirmed_loss", "unsafe_heartbeat"
            if hst == "stale":
                return "confirmed_loss", "heartbeat_stale"
            if hst != "healthy":
                return "unknown", f"heartbeat_{hst}:{hwhy}"
        return "healthy", ""

    hst, _, hwhy = read_heartbeat_status(root, node, now=now, stale=STALE)
    if hst == "healthy":
        return "healthy", ""
    if hst == "stale":
        return "confirmed_loss", "heartbeat_stale"
    if hst == "unsafe":
        return "confirmed_loss", "unsafe_heartbeat"
    return "unknown", f"heartbeat_{hst}:{hwhy}"


def _iter_stream_chunks(src, stop_ev: threading.Event, *, on_read_error=None, poll_s: float = 0.02):
    """Yield byte chunks from `src` without blocking indefinitely when `stop_ev` is set.
    Uses non-blocking os.read + selectors when `src` exposes a real non-regular OS fd,
    and reports real fd initialization/select/read errors via `on_read_error`."""
    if src is None:
        return
    sel = None
    fd = None
    use_fd = False
    has_fd = False
    try:
        fd = src.fileno()
        has_fd = isinstance(fd, int) and fd >= 0
    except (AttributeError, io.UnsupportedOperation):
        has_fd = False
    except (OSError, ValueError) as exc:
        if on_read_error is not None and not stop_ev.is_set():
            on_read_error(exc)
        return
    if has_fd:
        try:
            is_reg = stat.S_ISREG(os.fstat(fd).st_mode)
        except OSError as exc:
            if on_read_error is not None and not stop_ev.is_set():
                on_read_error(exc)
            return
        if not is_reg:
            try:
                os.set_blocking(fd, False)
                sel = selectors.DefaultSelector()
                sel.register(fd, selectors.EVENT_READ)
                use_fd = True
            except (OSError, ValueError, KeyError) as exc:
                if sel is not None:
                    try:
                        sel.close()
                    except Exception:
                        pass
                    sel = None
                if on_read_error is not None and not stop_ev.is_set():
                    on_read_error(exc)
                return

    try:
        if use_fd:
            while not stop_ev.is_set():
                try:
                    chunk = os.read(fd, 65536)
                except BlockingIOError:
                    while not stop_ev.is_set():
                        try:
                            events = sel.select(timeout=poll_s)
                        except (OSError, ValueError) as exc:
                            if on_read_error is not None and not stop_ev.is_set():
                                on_read_error(exc)
                            return
                        if events:
                            break
                    continue
                except OSError as exc:
                    if on_read_error is not None and not stop_ev.is_set():
                        on_read_error(exc)
                    return
                if not chunk:
                    return
                yield chunk
        else:
            while not stop_ev.is_set():
                try:
                    chunk = src.read(65536)
                except OSError as exc:
                    if on_read_error is not None and not stop_ev.is_set():
                        on_read_error(exc)
                    return
                if not chunk:
                    return
                yield chunk
    finally:
        if sel is not None:
            try:
                sel.close()
            except Exception:
                pass


class _AsyncStdinWriter:
    """Bounded, non-blocking, cancellable stdin writer for both one-shots and watch streams.
    Never blocks caller or state locks on a full child stdin pipe, and reports unexpected
    write/selector/spool errors back to the supervisor via a synchronized error channel."""

    def __init__(self, stdin_stream, initial_bytes: bytes = b"", *, body_spool=None,
                 close_after_initial: bool = True, cancel_ev: threading.Event = None,
                 error_ev: threading.Event = None, wake_ev: threading.Event = None,
                 max_queue_items: int = 256, max_queue_bytes: int = 4 * 1024 * 1024,
                 name: str = "relay-stdin-writer"):
        self._stdin = stdin_stream
        self._initial = bytes(initial_bytes) if initial_bytes else b""
        self._spool = body_spool
        self._close_after_initial = bool(close_after_initial)
        self._cancel_ev = cancel_ev if cancel_ev is not None else threading.Event()
        self._error_ev = error_ev if error_ev is not None else threading.Event()
        self._wake_ev = wake_ev
        self._done_ev = threading.Event()
        self._max_items = max_queue_items
        self._max_bytes = max_queue_bytes
        self._cond = threading.Condition()
        self._queue = collections.deque()
        self._queued_bytes = 0
        self._eof = bool(close_after_initial)
        self._dead = False
        self._error = None
        self._thread = threading.Thread(target=self._run, daemon=True, name=name)

    def start(self):
        if self._cancel_ev.is_set():
            self.close_unstarted()
            return self
        self._thread.start()
        return self

    def started(self) -> bool:
        return self._thread.ident is not None

    def error(self):
        with self._cond:
            return self._error

    def failed(self) -> bool:
        return self._error_ev.is_set()

    def done(self) -> bool:
        return self._done_ev.is_set()

    def wait_done(self, timeout=None) -> bool:
        return self._done_ev.wait(timeout=timeout)

    def error_event(self) -> threading.Event:
        return self._error_ev

    def _record_error(self, exc: BaseException) -> None:
        if self._cancel_ev.is_set():
            return
        with self._cond:
            if self._error is None:
                self._error = exc
            self._dead = True
            self._cond.notify_all()
        self._error_ev.set()
        if self._wake_ev is not None:
            self._wake_ev.set()

    def enqueue(self, data: bytes) -> bool:
        chunk = bytes(data)
        with self._cond:
            if self._dead or self._eof or self._cancel_ev.is_set() or self._error_ev.is_set():
                return False
            if len(self._queue) >= self._max_items or self._queued_bytes + len(chunk) > self._max_bytes:
                return False
            self._queue.append(chunk)
            self._queued_bytes += len(chunk)
            self._cond.notify()
            return True

    def close_eof(self) -> None:
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def stop(self) -> None:
        self._cancel_ev.set()
        with self._cond:
            self._dead = True
            self._cond.notify_all()

    def close_unstarted(self) -> None:
        """Release owned spool/stdin handles when start() never completed."""
        self._cancel_ev.set()
        if self.started():
            return
        if self._spool is not None:
            try:
                self._spool.close()
            except Exception:
                pass
            self._spool = None
        if self._stdin is not None:
            try:
                self._stdin.close()
            except (OSError, ValueError):
                pass
            self._stdin = None
        with self._cond:
            self._dead = True
            self._cond.notify_all()
        self._done_ev.set()

    def join(self, timeout=None) -> None:
        if self._thread.ident is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout)

    def is_alive(self) -> bool:
        return self._thread.is_alive()

    def _run(self) -> None:
        sel = None
        fd = None
        use_fd = False

        def _write_buf(buf: bytes) -> bool:
            if not buf:
                return not self._cancel_ev.is_set()
            if self._stdin is None:
                self._record_error(OSError(errno.EBADF, "missing stdin stream"))
                return False
            view = memoryview(buf)
            pos = 0
            total = len(view)
            if use_fd:
                while pos < total:
                    if self._cancel_ev.is_set():
                        return False
                    try:
                        n = os.write(fd, view[pos:])
                    except BlockingIOError:
                        while not self._cancel_ev.is_set():
                            try:
                                events = sel.select(timeout=0.02)
                            except (OSError, ValueError) as exc:
                                self._record_error(exc)
                                return False
                            if events:
                                break
                        continue
                    except OSError as exc:
                        self._record_error(exc)
                        return False
                    if n <= 0:
                        self._record_error(OSError(errno.EIO, "zero-byte stdin write"))
                        return False
                    pos += n
                return True
            while pos < total:
                if self._cancel_ev.is_set():
                    return False
                end = min(total, pos + 65536)
                try:
                    self._stdin.write(view[pos:end].tobytes())
                    self._stdin.flush()
                except (OSError, ValueError) as exc:
                    self._record_error(exc)
                    return False
                pos = end
            return True

        try:
            if self._stdin is not None:
                has_fd = False
                try:
                    fd = self._stdin.fileno()
                except (AttributeError, io.UnsupportedOperation):
                    has_fd = False
                    fd = None
                except (OSError, ValueError) as exc:
                    self._record_error(exc)
                    return
                else:
                    if isinstance(fd, int) and fd >= 0:
                        has_fd = True
                    else:
                        self._record_error(ValueError(f"invalid stdin fd: {fd!r}"))
                        return
                if has_fd:
                    try:
                        is_reg = stat.S_ISREG(os.fstat(fd).st_mode)
                    except OSError as exc:
                        self._record_error(exc)
                        return
                    if not is_reg:
                        try:
                            os.set_blocking(fd, False)
                            sel = selectors.DefaultSelector()
                            sel.register(fd, selectors.EVENT_WRITE)
                            use_fd = True
                        except (OSError, ValueError, KeyError) as exc:
                            self._record_error(exc)
                            return

            if self._initial and not _write_buf(self._initial):
                return
            if self._spool is not None:
                while not self._cancel_ev.is_set():
                    try:
                        chunk = self._spool.read(65536)
                    except Exception as exc:
                        self._record_error(exc)
                        return
                    if not chunk:
                        break
                    if not _write_buf(chunk):
                        return
            if self._close_after_initial:
                return
            while not self._cancel_ev.is_set():
                with self._cond:
                    while not self._queue and not self._eof and not self._dead and not self._cancel_ev.is_set():
                        self._cond.wait(timeout=0.05)
                    if self._cancel_ev.is_set() or self._dead:
                        return
                    if not self._queue and self._eof:
                        return
                    chunk = self._queue.popleft()
                    self._queued_bytes -= len(chunk)
                if not _write_buf(chunk):
                    return
        except Exception as exc:
            self._record_error(exc)
        finally:
            if sel is not None:
                try:
                    sel.close()
                except Exception:
                    pass
            if self._spool is not None:
                try:
                    self._spool.close()
                except Exception:
                    pass
                self._spool = None
            if self._stdin is not None:
                try:
                    self._stdin.close()
                except (OSError, ValueError):
                    pass
            with self._cond:
                self._dead = True
                self._cond.notify_all()
            self._done_ev.set()


class _DeferredLocalProcess:
    """Popen-shaped proxy for local Transport.popen(): collects and validates bounded input before starting
    any child process. Watch starts after valid hello; one-shots start only on stdin.close() + validation.
    Deadlines are enforced even if the caller only reads stdout and never writes/closes.
    After admission, runs with the frozen admitted owner snapshot, non-blocking async stdin writer,
    3-state owner liveness monitor, monotonic execution ceiling, and PGID-level reaping."""

    def __init__(self, transport, kind: str, cmd: list, target, *,
                 hello_deadline_s: float = HELLO_DEADLINE_S,
                 oneshot_deadline_s: float = ONESHOT_EOF_DEADLINE_S):
        self._transport = transport
        self._kind = kind
        self._cmd = list(cmd)
        self._target = target
        self._framer = InputFramer(kind, transport.known)
        self._lock = threading.Lock()
        self._done_ev = threading.Event()
        self._stdin_closed = False
        self._killed = False
        self._admitted = False
        self._launching = False
        self._launch_token = 0
        self._active_launch_token = None
        self._proc = None
        self._pgid = None
        self._returncode = None
        self._mode = None
        self._admitted_spec = None
        self._admitted_owner = None
        self._has_epoch = False
        self._exec_ceiling = None
        self._terminated_reason = None
        self._cancel_ev = threading.Event()
        self._wake_ev = threading.Event()
        self._abort_pumps_ev = threading.Event()
        self._pump_err_ev = threading.Event()
        self._pump_errors = []
        self._reap_ok = None
        self._writer = None
        self._supervisor = None
        self._watch_buf = bytearray()
        self._pumps = []
        self._started_mono = transport.mono_clock()
        self._hello_deadline = self._started_mono + hello_deadline_s
        self._oneshot_deadline = self._started_mono + oneshot_deadline_s

        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        self._out_w = out_w
        self._err_w = err_w
        self.stdout = _ProxyPipe(out_r)
        self.stderr = _ProxyPipe(err_r)
        self.stdin = _DeferredStdin(self)

        self._deadline_stop = threading.Event()
        self._deadline_thread = threading.Thread(
            target=self._watch_readiness_deadline, daemon=True, name="transport-readiness",
        )
        try:
            self._deadline_thread.start()
        except Exception:
            self._deadline_stop.set()
            self._deadline_thread = None
            self._close_write_pipes_locked()
            for s in (self.stdout, self.stderr):
                try:
                    s.close()
                except Exception:
                    pass
            self._framer.close()
            raise
        self._transport_handle_id = self._transport._register_active_local(self)

    def _unregister_active(self) -> None:
        hid = getattr(self, "_transport_handle_id", None)
        if hid is not None:
            self._transport._unregister_active_local(hid, self)

    @property
    def cleanup_ok(self) -> bool:
        with self._lock:
            done = self._done_ev.is_set()
            reap_ok = self._reap_ok
            sup = self._supervisor
            launching = self._launching
        if launching or not done or reap_ok is not True:
            return False
        if sup is not None and sup.is_alive():
            return False
        return True

    def terminate_and_wait(self, timeout: float = 10.0) -> bool:
        self.kill()
        try:
            self.stdin.close()
        except (OSError, ValueError):
            pass
        limit = 10.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + limit
        if not self._done_ev.wait(timeout=limit):
            return False
        with self._lock:
            sup = self._supervisor
            dth = self._deadline_thread
        cur = threading.current_thread()
        if sup is not None and sup is not cur and sup.ident is not None:
            rem = max(0.0, deadline - time.monotonic())
            sup.join(timeout=min(rem, 5.0))
        if dth is not None and dth is not cur and dth.ident is not None:
            rem = max(0.0, deadline - time.monotonic())
            dth.join(timeout=min(rem, 1.0))
        return self.cleanup_ok

    @property
    def pid(self):
        with self._lock:
            return self._proc.pid if self._proc is not None else None

    @property
    def returncode(self):
        with self._lock:
            return self._returncode

    def _close_write_pipes_locked(self):
        for attr in ("_out_w", "_err_w"):
            fd = getattr(self, attr, None)
            if fd is not None:
                setattr(self, attr, None)
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _write_err_locked(self, msg: bytes):
        fd = self._err_w
        if fd is not None:
            try:
                os.write(fd, msg)
            except OSError:
                pass

    def _reject_locked(self, reason: str, rc: int = 125):
        if self._returncode is not None:
            return
        self._returncode = rc
        self._reap_ok = True
        self._framer.close()
        self._write_err_locked(f"relay: refused ({reason})\n".encode("utf-8"))
        self._close_write_pipes_locked()
        self._deadline_stop.set()
        self._unregister_active()
        self._done_ev.set()

    def _watch_readiness_deadline(self):
        while not self._deadline_stop.wait(0.02):
            now = self._transport.mono_clock()
            with self._lock:
                if self._admitted or self._launching or self._killed or self._returncode is not None:
                    return
                if not self._framer.hello_parsed():
                    if now >= self._hello_deadline:
                        self._reject_locked("hello_timeout", 125)
                        return
                elif now >= self._oneshot_deadline:
                    self._reject_locked("eof_timeout", 125)
                    return

    def _build_spec(self) -> dict:
        spec = {
            "version": SPEC_VERSION,
            "kind": self._kind,
            "owner": {"node": self._transport.me, "pid": os.getpid(), "epoch": self._transport.epoch},
        }
        if self._kind == "ssh":
            spec["target"] = self._target
        return spec

    def _trigger_cancel_locked(self, reason: str):
        if self._terminated_reason is None:
            self._terminated_reason = reason
        if self._cancel_ev is not None:
            self._cancel_ev.set()
        if self._wake_ev is not None:
            self._wake_ev.set()

    def _is_launch_cancelled_locked(self, token: int) -> bool:
        return self._killed or self._cancel_ev.is_set() or (self._active_launch_token != token)

    def _try_admit_locked(self):
        """Validate framed input and allocate a pending launch plan under self._lock without spawning.
        Actual local_popen and thread startup run outside self._lock in _execute_launch() so kill() never blocks."""
        if self._admitted or self._launching or self._returncode is not None or self._killed or self._cancel_ev.is_set():
            return None
        if self._framer.error:
            self._reject_locked(self._framer.error, 125)
            return None
        if self._framer.phase == "watch":
            has_eof = self._stdin_closed
            body_len = 0
        elif self._framer.phase == "ready":
            has_eof = True
            body_len = self._framer.body_len
        else:
            return None

        ok, decision, why = self._transport._authorize(
            self._build_spec(), self._framer.hello_obj, body_len, has_eof=has_eof,
        )
        if not ok:
            self._reject_locked(why, 125)
            return None
        if self._killed or self._cancel_ev.is_set():
            self._reject_locked("killed", 125)
            return None

        self._admitted = True
        self._launching = True
        self._launch_token += 1
        token = self._launch_token
        self._active_launch_token = token
        self._mode = decision["mode"]
        self._admitted_spec = copy.deepcopy(decision["spec"])
        self._admitted_owner = dict(decision["spec"]["owner"])
        self._has_epoch = bool(decision["has_epoch"])
        self._exec_ceiling = decision.get("exec_ceiling")
        self._deadline_stop.set()

        body_spool = self._framer.detach_body_spool() if self._mode != "watch" else None
        watch_extra = bytes(self._framer.watch_extra) if self._mode == "watch" else b""
        self._framer.close()
        return {
            "token": token,
            "decision": decision,
            "body_spool": body_spool,
            "watch_extra": watch_extra,
        }

    def _execute_launch(self, plan: dict) -> None:
        """Spawn the authorized local child and start pumps/writer/supervisor outside self._lock,
        re-checking the pending launch cancellation token before and after local_popen and before writer.start()."""
        token = plan["token"]
        decision = plan["decision"]
        body_spool = plan["body_spool"]
        watch_extra = plan["watch_extra"]

        def _close_spool():
            nonlocal body_spool
            if body_spool is not None:
                try:
                    body_spool.close()
                except Exception:
                    pass
                body_spool = None

        with self._lock:
            if self._is_launch_cancelled_locked(token):
                self._launching = False
                _close_spool()
                self._reject_locked("killed", 125)
                return

        try:
            if self._kind == "agent":
                argv = agent_argv()
                env = self._transport.env()
                prefix = b""
            else:
                argv = list(self._cmd)
                env = ssh_env()
                prefix = remote.payload((HERE / ENTRYPOINTS["agent"]).read_bytes())

            hello_bytes = (json.dumps(decision["hello"], ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            with self._lock:
                if self._is_launch_cancelled_locked(token):
                    self._launching = False
                    _close_spool()
                    self._reject_locked("killed", 125)
                    return
            proc = self._transport.local_popen(
                argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, cwd=str(Path.home()), start_new_session=True,
            )
        except Exception as exc:
            _close_spool()
            with self._lock:
                self._launching = False
                self._reject_locked(f"start_failed:{type(exc).__name__}", 127)
            return

        launch_mono = self._transport.mono_clock()
        pgid = proc.pid if isinstance(proc, subprocess.Popen) else None

        with self._lock:
            out_fd, err_fd = self._out_w, self._err_w
            self._out_w = self._err_w = None
            if self._is_launch_cancelled_locked(token):
                self._launching = False
                self._abort_pumps_ev.set()
                cancelled_info = {
                    "proc": proc,
                    "pgid": pgid,
                    "started_pumps": [],
                    "writer": None,
                    "unowned_spool": body_spool,
                    "unowned_out_fd": out_fd,
                    "unowned_err_fd": err_fd,
                    "err_msg": b"relay: refused (killed)\n",
                }
                body_spool = None
            else:
                cancelled_info = None
                self._proc = proc
                self._pgid = pgid
        if cancelled_info is not None:
            self._cleanup_failed_start(cancelled_info, cancel_rc=125)
            return

        started_pumps = []
        writer = None
        unowned_spool = body_spool
        body_spool = None
        unowned_out_fd = out_fd
        unowned_err_fd = err_fd
        try:
            t_out = threading.Thread(
                target=self._pump_stream,
                args=(proc.stdout, out_fd, self._abort_pumps_ev, "out",
                      self._pump_err_ev, self._pump_errors, self._wake_ev),
                daemon=True, name="transport-pump-out",
            )
            t_out.start()
            unowned_out_fd = None
            started_pumps.append(t_out)

            t_err = threading.Thread(
                target=self._pump_stream,
                args=(proc.stderr, err_fd, self._abort_pumps_ev, "err",
                      self._pump_err_ev, self._pump_errors, self._wake_ev),
                daemon=True, name="transport-pump-err",
            )
            t_err.start()
            unowned_err_fd = None
            started_pumps.append(t_err)

            writer = _AsyncStdinWriter(
                proc.stdin, prefix + hello_bytes,
                body_spool=unowned_spool,
                close_after_initial=(self._mode != "watch"),
                cancel_ev=self._cancel_ev,
                wake_ev=self._wake_ev,
                name="transport-stdin-writer",
            )
            unowned_spool = None

            with self._lock:
                self._pumps = list(started_pumps)
                self._writer = writer
                pre_writer_cancelled = self._is_launch_cancelled_locked(token)
                if pre_writer_cancelled:
                    self._launching = False
                    self._abort_pumps_ev.set()
            if pre_writer_cancelled:
                self._cleanup_failed_start(
                    {
                        "proc": proc,
                        "pgid": pgid,
                        "started_pumps": started_pumps,
                        "writer": writer,
                        "unowned_spool": None,
                        "unowned_out_fd": None,
                        "unowned_err_fd": None,
                        "err_msg": b"relay: refused (killed)\n",
                    },
                    cancel_rc=125,
                )
                return

            writer.start()

            sup = threading.Thread(
                target=self._supervise, args=(proc, pgid, launch_mono, tuple(started_pumps)),
                daemon=True, name="transport-supervisor",
            )
            sup.start()
        except Exception as exc:
            with self._lock:
                self._launching = False
                self._terminated_reason = f"start_failed:{type(exc).__name__}"
                self._cancel_ev.set()
                self._wake_ev.set()
                self._abort_pumps_ev.set()
                self._deadline_stop.set()
            self._cleanup_failed_start(
                {
                    "proc": proc,
                    "pgid": pgid,
                    "started_pumps": started_pumps,
                    "writer": writer,
                    "unowned_spool": unowned_spool,
                    "unowned_out_fd": unowned_out_fd,
                    "unowned_err_fd": unowned_err_fd,
                    "err_msg": f"relay: start_failed ({type(exc).__name__})\n".encode("utf-8"),
                },
                cancel_rc=255,
            )
            return

        close_writer_eof = False
        with self._lock:
            self._supervisor = sup
            self._launching = False
            if self._mode == "watch":
                if watch_extra:
                    self._watch_buf[:0] = watch_extra
                if self._watch_buf and not self._cancel_ev.is_set() and not self._killed:
                    self._flush_watch_frames_locked()
                if self._stdin_closed:
                    close_writer_eof = True
        if close_writer_eof:
            writer.close_eof()

    def _cleanup_failed_start(self, info: dict, *, cancel_rc: int = 255) -> None:
        """Reap child PGID and release all started/unstarted resources outside self._lock
        without spawning an auxiliary cleanup thread."""
        proc = info["proc"]
        pgid = info["pgid"]
        started_pumps = info["started_pumps"]
        writer = info["writer"]
        unowned_spool = info["unowned_spool"]
        unowned_out_fd = info["unowned_out_fd"]
        unowned_err_fd = info["unowned_err_fd"]
        err_msg = info["err_msg"]

        self._cancel_ev.set()
        self._wake_ev.set()
        if self._abort_pumps_ev is not None:
            self._abort_pumps_ev.set()
        if unowned_spool is not None:
            try:
                unowned_spool.close()
            except Exception:
                pass
        if writer is not None:
            if writer.started():
                writer.stop()
            else:
                writer.close_unstarted()
        elif getattr(proc, "stdin", None) is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass

        reap_ok = _kill_group(proc, pgid=pgid, grace_s=self._transport.kill_grace_s)
        if not reap_ok:
            self._transport._record_unreaped(proc, pgid)
        join_deadline = time.monotonic() + 2.0
        cur = threading.current_thread()
        if writer is not None and writer.started():
            writer.join(timeout=max(0.0, join_deadline - time.monotonic()))
        for t in started_pumps:
            if t.ident is not None and t is not cur:
                t.join(timeout=max(0.0, join_deadline - time.monotonic()))
        writer_stopped = (writer is None) or (not writer.is_alive())
        pumps_stopped = not any(t.is_alive() for t in started_pumps)
        self._reap_ok = bool(reap_ok and writer_stopped and pumps_stopped)
        if not writer_stopped or not pumps_stopped:
            with self._transport._unreaped_lock:
                self._transport._cleanup_failed = True
        if pumps_stopped:
            for s in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
        if unowned_err_fd is not None:
            try:
                os.write(unowned_err_fd, err_msg)
            except OSError:
                pass
            try:
                os.close(unowned_err_fd)
            except OSError:
                pass
        if unowned_out_fd is not None:
            try:
                os.close(unowned_out_fd)
            except OSError:
                pass
        dth = self._deadline_thread
        if dth is not None and dth is not cur and dth.ident is not None:
            dth.join(timeout=1.0)
        if writer_stopped and pumps_stopped:
            self._unregister_active()
        final_rc = cancel_rc if self._reap_ok else 255
        with self._lock:
            self._launching = False
            if self._returncode is None:
                self._returncode = final_rc
            self._done_ev.set()

    @staticmethod
    def _pump_stream(src, dst_fd: int, abort_ev: threading.Event, stream_name: str = "out",
                     pump_err_ev: threading.Event = None, pump_errors: list = None,
                     wake_ev: threading.Event = None):
        def _record_pump_err(exc):
            if not abort_ev.is_set():
                if pump_errors is not None:
                    pump_errors.append((stream_name, exc))
                if pump_err_ev is not None:
                    pump_err_ev.set()
                if wake_ev is not None:
                    wake_ev.set()

        sel = None
        use_nonblock_dst = False
        try:
            os.set_blocking(dst_fd, False)
            sel = selectors.DefaultSelector()
            sel.register(dst_fd, selectors.EVENT_WRITE)
            use_nonblock_dst = True
        except (OSError, ValueError) as exc:
            if sel is not None:
                try:
                    sel.close()
                except Exception:
                    pass
                sel = None
            _record_pump_err(exc)
            try:
                if src is not None:
                    src.close()
            except Exception:
                pass
            try:
                os.close(dst_fd)
            except OSError:
                pass
            return
        try:
            for chunk in _iter_stream_chunks(src, abort_ev, on_read_error=_record_pump_err):
                view = memoryview(chunk)
                sent = 0
                while sent < len(view):
                    if abort_ev.is_set():
                        return
                    try:
                        n = os.write(dst_fd, view[sent:])
                    except BlockingIOError:
                        if use_nonblock_dst and sel is not None:
                            try:
                                sel.select(timeout=0.02)
                            except (OSError, ValueError) as exc:
                                _record_pump_err(exc)
                                return
                            continue
                        _record_pump_err(OSError(errno.EIO, "nonblocking proxy write unavailable"))
                        return
                    except OSError as exc:
                        _record_pump_err(exc)
                        return
                    if n <= 0:
                        _record_pump_err(OSError(errno.EIO, "zero-byte proxy write"))
                        return
                    sent += n
        finally:
            if sel is not None:
                try:
                    sel.close()
                except Exception:
                    pass
            if src is not None:
                try:
                    src.close()
                except Exception:
                    pass
            try:
                os.close(dst_fd)
            except OSError:
                pass

    def _supervise(self, proc, pgid, launch_mono: float, pumps):
        mono = self._transport.mono_clock
        checked = launch_mono
        unknown_streak = 0
        poll_dt = min(0.05, max(0.005, float(self._transport.poll_every)))
        check_every = float(self._transport.owner_check_every)
        ceiling = self._exec_ceiling if self._mode != "watch" else None
        terminated = None
        direct_rc = None
        try:
            while proc.poll() is None:
                if self._pump_err_ev is not None and self._pump_err_ev.is_set():
                    terminated = "pump_error"
                    break
                if self._cancel_ev.is_set():
                    with self._lock:
                        terminated = self._terminated_reason or "killed"
                    break
                if self._writer is not None and self._writer.failed():
                    terminated = "stdin_write_error"
                    break
                now_m = mono()
                if ceiling is not None and now_m - launch_mono >= ceiling:
                    terminated = "exec_timeout"
                    break
                if now_m - checked >= check_every:
                    checked = now_m
                    ost, reason = check_owner_state(
                        self._transport.root, self._transport.me, self._admitted_owner,
                        has_epoch=self._has_epoch, now=self._transport.clock(),
                    )
                    if ost == "healthy":
                        unknown_streak = 0
                    elif ost == "confirmed_loss":
                        terminated = f"owner_lost:{reason}"
                        break
                    else:
                        unknown_streak += 1
                        if unknown_streak >= OWNER_UNKNOWN_MAX:
                            terminated = f"owner_unverifiable:{reason}"
                            break
                if self._transport.sleep is time.sleep:
                    self._wake_ev.wait(poll_dt)
                else:
                    self._transport.sleep(poll_dt)
            if terminated is None:
                direct_rc = proc.poll()
                if self._pump_err_ev is not None and self._pump_err_ev.is_set():
                    terminated = "pump_error"
                elif self._cancel_ev.is_set():
                    with self._lock:
                        terminated = self._terminated_reason or "killed"
                elif self._writer is not None:
                    if self._mode != "watch" and self._writer.started():
                        self._writer.wait_done(timeout=0.05)
                    if self._writer.failed():
                        terminated = "stdin_write_error"
        except Exception as exc:
            terminated = f"supervisor_error:{type(exc).__name__}"
        finally:
            self._cancel_ev.set()
            self._wake_ev.set()
            if terminated is not None:
                self._abort_pumps_ev.set()
            writer = self._writer
            if writer is not None:
                if writer.started():
                    writer.stop()
                else:
                    writer.close_unstarted()
            reap_ok = _kill_group(proc, pgid=pgid, grace_s=self._transport.kill_grace_s)
            if not reap_ok:
                self._transport._record_unreaped(proc, pgid)
                self._abort_pumps_ev.set()
            join_deadline = time.monotonic() + 2.0
            if writer is not None and writer.started():
                writer.join(timeout=max(0.0, join_deadline - time.monotonic()))
            if terminated is not None or not reap_ok:
                for t in pumps:
                    if t.ident is not None:
                        t.join(timeout=max(0.0, join_deadline - time.monotonic()))
            else:
                for t in pumps:
                    if t.ident is not None:
                        t.join()
            writer_stopped = (writer is None) or (not writer.is_alive())
            pumps_stopped = not any(t.is_alive() for t in pumps)
            self._reap_ok = bool(reap_ok and writer_stopped and pumps_stopped)
            if not writer_stopped or not pumps_stopped:
                with self._transport._unreaped_lock:
                    self._transport._cleanup_failed = True
            if self._deadline_thread is not None and self._deadline_thread is not threading.current_thread():
                self._deadline_thread.join(timeout=1.0)
            if not self._reap_ok:
                final_rc = 255
            elif self._pump_err_ev is not None and self._pump_err_ev.is_set():
                final_rc = 255
            elif terminated is not None:
                rc_now = proc.poll()
                final_rc = rc_now if (rc_now is not None and rc_now != 0) else 125
            else:
                final_rc = direct_rc if direct_rc is not None else proc.poll()
                if final_rc is None:
                    final_rc = 255
            if writer_stopped and pumps_stopped:
                self._unregister_active()
            with self._lock:
                if self._returncode is None:
                    self._returncode = final_rc
                self._done_ev.set()

    def _flush_watch_frames_locked(self) -> None:
        while True:
            nl = self._watch_buf.find(b"\n")
            if nl < 0:
                if len(self._watch_buf) > WATCH_FRAME_MAX:
                    self._trigger_cancel_locked("watch_frame_too_large")
                    return
                return
            if nl + 1 > WATCH_FRAME_MAX:
                self._trigger_cancel_locked("watch_frame_too_large")
                return
            raw = bytes(self._watch_buf[:nl])
            del self._watch_buf[:nl + 1]
            try:
                obj = sfx.strict_loads(raw, max_depth=sfx.JSON_MAX_DEPTH, require_object=True)
            except ValueError:
                self._trigger_cancel_locked("bad_watch_json")
                return
            ok, _ = validate_watch_frame(obj)
            if not ok:
                self._trigger_cancel_locked("bad_watch_frame")
                return
            if obj["op"] in WATCH_SIDE_EFFECT_OPS:
                ost, reason = check_owner_state(
                    self._transport.root, self._transport.me, self._admitted_owner,
                    has_epoch=self._has_epoch, now=self._transport.clock(),
                )
                if ost != "healthy":
                    self._trigger_cancel_locked(f"watch_owner_{ost}:{reason}")
                    return
            if self._writer is None or not self._writer.enqueue(raw + b"\n"):
                reason = "stdin_write_error" if (self._writer is not None and self._writer.failed()) else "watch_write_failed"
                self._trigger_cancel_locked(reason)
                return

    def _stdin_write(self, data: bytes) -> int:
        raw = bytes(data)
        orig_len = len(raw)
        launch_plan = None
        with self._lock:
            if self._stdin_closed:
                raise ValueError("stdin closed")
            if self._killed or self._cancel_ev.is_set() or self._returncode is not None:
                raise BrokenPipeError("process exited")
            if not self._admitted:
                self._framer.feed(raw)
                launch_plan = self._try_admit_locked()
            elif self._mode == "watch":
                if self._launching:
                    self._watch_buf.extend(raw)
                    return orig_len
                if self._proc is None or self._cancel_ev.is_set():
                    raise BrokenPipeError("process cancelled")
                if self._writer is not None and self._writer.failed():
                    self._trigger_cancel_locked("stdin_write_error")
                    raise BrokenPipeError("stdin write error")
                self._watch_buf.extend(raw)
                self._flush_watch_frames_locked()
            else:
                raise ValueError("stdin closed")
        if launch_plan is not None:
            self._execute_launch(launch_plan)
        return orig_len

    def _stdin_flush(self):
        return None

    def _stdin_close(self):
        launch_plan = None
        writer = None
        with self._lock:
            if self._stdin_closed:
                return
            self._stdin_closed = True
            if self._killed or self._cancel_ev.is_set() or self._returncode is not None:
                return
            if not self._admitted:
                self._framer.mark_eof()
                launch_plan = self._try_admit_locked()
            elif not self._launching:
                writer = self._writer
        if launch_plan is not None:
            self._execute_launch(launch_plan)
            return
        if writer is not None:
            writer.close_eof()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._done_ev.wait(timeout=timeout):
            raise subprocess.TimeoutExpired(self._cmd, timeout)
        with self._lock:
            sup = self._supervisor
            dth = self._deadline_thread
        cur = threading.current_thread()
        if sup is not None and sup is not cur and sup.ident is not None:
            sup.join(timeout=1.0)
        if dth is not None and dth is not cur and dth.ident is not None:
            dth.join(timeout=1.0)
        return self.returncode

    def kill(self):
        with self._lock:
            self._killed = True
            self._deadline_stop.set()
            self._active_launch_token = None
            self._abort_pumps_ev.set()
            self._trigger_cancel_locked("killed")
            if not self._admitted and not self._launching:
                self._reject_locked("killed", 125)
                return

    terminate = kill


class Transport:
    """remote.HostLink's popen and RemoteBackend's run on a server node: local authorized child for this node,
    FsProcess for the others. Only constant agent commands are accepted."""

    def __init__(self, root: Path, me: str, nodes, *, local_popen=subprocess.Popen, local_run=subprocess.run,
                 poll_every=POLL, clock=time.time, sleep=time.sleep, mono_clock=time.monotonic,
                 claim_wait=CLAIM_WAIT, env=None, gateways=None, epoch=None, owned_hosts=None,
                 frontdesk_node=None, hello_deadline_s: float = HELLO_DEADLINE_S,
                 oneshot_deadline_s: float = ONESHOT_EOF_DEADLINE_S,
                 owner_check_every: float = OWNER_CHECK_EVERY,
                 kill_grace_s: float = KILL_GRACE_S):
        self.root, self.me, self.nodes = Path(root), me, list(nodes)
        self.epoch = epoch
        self.known = known_payloads()
        self.local_popen, self.local_run = local_popen, local_run
        self.poll_every, self.clock, self.sleep, self.mono_clock = poll_every, clock, sleep, mono_clock
        self.claim_wait = claim_wait
        self.env = env or agent_env
        if gateways is None:
            import clusters
            gateways = clusters.safe_gateways()
        self.gateways = dict(gateways)
        self.owned_hosts = dict(owned_hosts) if owned_hosts is not None else None
        self.frontdesk_node = frontdesk_node
        self.hello_deadline_s = hello_deadline_s
        self.oneshot_deadline_s = oneshot_deadline_s
        self.owner_check_every = owner_check_every
        self.kill_grace_s = kill_grace_s
        self._unreaped_lock = threading.Lock()
        self._unreaped_retry_lock = threading.Lock()
        self._unreaped_seq = 0
        self._unreaped = {}
        self._active_local = {}
        self._active_remote = {}
        self._unconfirmed_remote = {}
        self._uncleaned_threads = {}
        self._reapers = _PgidReaperPool()
        self._cleanup_failed = False

    def _record_unreaped(self, proc, pgid) -> int:
        with self._unreaped_lock:
            self._unreaped_seq += 1
            hid = self._unreaped_seq
            self._unreaped[hid] = (proc, pgid)
            return hid

    def _register_active_local(self, proxy) -> int:
        with self._unreaped_lock:
            self._unreaped_seq += 1
            hid = self._unreaped_seq
            self._active_local[hid] = proxy
            return hid

    def _unregister_active_local(self, hid: int, proxy) -> None:
        with self._unreaped_lock:
            if self._active_local.get(hid) is proxy:
                del self._active_local[hid]

    def _track_remote_proc(self, proc: FsProcess) -> int:
        with self._unreaped_lock:
            self._unreaped_seq += 1
            hid = self._unreaped_seq
            if proc.cleanup_confirmed:
                return hid
            self._active_remote[hid] = proc
            return hid

    def _record_unconfirmed_remote(self, proc: FsProcess) -> None:
        with self._unreaped_lock:
            for k in [k for k, v in self._active_remote.items() if v is proc]:
                del self._active_remote[k]
            if any(v is proc for v in self._unconfirmed_remote.values()):
                return
            self._unreaped_seq += 1
            self._unconfirmed_remote[self._unreaped_seq] = proc

    def _clear_confirmed_remote(self, proc: FsProcess) -> None:
        with self._unreaped_lock:
            for k in [k for k, v in self._active_remote.items() if v is proc]:
                del self._active_remote[k]
            for k in [k for k, v in self._unconfirmed_remote.items() if v is proc]:
                del self._unconfirmed_remote[k]

    @property
    def cleanup_ok(self) -> bool:
        with self._unreaped_lock:
            return (not self._cleanup_failed
                    and not self._unreaped
                    and not self._unconfirmed_remote
                    and not self._uncleaned_threads
                    and not self._active_local
                    and not self._active_remote
                    and not self._reapers.has_active())

    def retry_unreaped(self, timeout=None) -> bool:
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        if deadline is None:
            acquired = self._unreaped_retry_lock.acquire()
        else:
            rem = max(0.0, deadline - time.monotonic())
            acquired = (
                self._unreaped_retry_lock.acquire(timeout=rem)
                if rem > 0.0 else self._unreaped_retry_lock.acquire(blocking=False)
            )
        if not acquired:
            return False
        try:
            with self._unreaped_lock:
                snapshot = list(self._unreaped.items())
                remote_snap = list(self._unconfirmed_remote.items())
            all_attempted_ok = True
            tasks = []

            def _on_reap_done(hid, proc, pgid, ok):
                if ok:
                    with self._unreaped_lock:
                        cur = self._unreaped.get(hid)
                        if cur is not None and cur[0] is proc and cur[1] == pgid:
                            del self._unreaped[hid]

            for hid, (proc, pgid) in snapshot:
                try:
                    tasks.append(self._reapers.start_or_get(
                        hid, proc, pgid, grace_s=self.kill_grace_s,
                        on_complete=_on_reap_done, name=f"transport-reaper-{hid}",
                    ))
                except Exception:
                    all_attempted_ok = False
            if tasks and not self._reapers.wait_all(tasks, deadline=deadline):
                all_attempted_ok = False
            remote_succeeded = []
            for hid, fp in remote_snap:
                try:
                    if fp.refresh_cleanup_status():
                        fp.cleanup()
                        remote_succeeded.append((hid, fp))
                    else:
                        all_attempted_ok = False
                except Exception:
                    all_attempted_ok = False
            with self._unreaped_lock:
                for hid, fp in remote_succeeded:
                    if self._unconfirmed_remote.get(hid) is fp:
                        del self._unconfirmed_remote[hid]
                remaining_empty = (
                    not self._cleanup_failed
                    and not self._unreaped
                    and not self._unconfirmed_remote
                    and not self._uncleaned_threads
                    and not self._reapers.has_active()
                )
            return all_attempted_ok and remaining_empty
        finally:
            self._unreaped_retry_lock.release()

    def drain_connections(self, timeout: float = 10.0) -> bool:
        """Terminate and wait for any remaining active local proxies and remote connections owned by this
        Transport, retry any un-reaped PGIDs / unconfirmed remote exits, and return True only when every
        connection and PGID is confirmed cleaned up."""
        ok = True
        eff = 10.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + eff
        with self._unreaped_lock:
            local_snap = list(self._active_local.items())
            remote_snap = list(self._active_remote.items())
        for _, proxy in local_snap:
            try:
                proxy.kill()
            except Exception:
                ok = False
        for _, fp in remote_snap:
            try:
                fp.kill()
            except Exception:
                ok = False
        for _, proxy in local_snap:
            rem = max(0.0, deadline - time.monotonic())
            try:
                if not proxy.terminate_and_wait(timeout=rem):
                    ok = False
            except Exception:
                ok = False
        for _, fp in remote_snap:
            rem = max(0.0, deadline - time.monotonic())
            try:
                if fp.terminate_and_wait(timeout=rem):
                    fp.cleanup()
                    self._clear_confirmed_remote(fp)
                else:
                    self._record_unconfirmed_remote(fp)
                    ok = False
            except Exception:
                self._record_unconfirmed_remote(fp)
                ok = False
        rem = max(0.0, deadline - time.monotonic())
        if not _call_with_optional_timeout(self.retry_unreaped, timeout=rem):
            ok = False
        return bool(ok and self.cleanup_ok)

    def gate(self, target):
        return gate_for(self.root, self.gateways, target)

    def _check_gate(self, target):
        gate = self.gate(target) if target else None
        if gate is not None and gate.paused():
            raise GatePaused(f"gateway_paused:{gate.paused()}")

    def _authorize(self, spec: dict, hello_obj, body_len: int, *, has_eof: bool):
        eff_nodes, eff_gateways, eff_owned, eff_fd = _resolve_server_topology(
            nodes=self.nodes, gateways=self.gateways, owned_hosts=self.owned_hosts,
            frontdesk_node=self.frontdesk_node,
        )
        return authorize_request(
            spec, hello_obj, body_len,
            has_eof=has_eof, me=self.me,
            nodes=eff_nodes, gateways=eff_gateways, owned_hosts=eff_owned, frontdesk_node=eff_fd,
            leader_check_fn=lambda owner: _check_admission_leader(self.root, owner, me=self.me, now=self.clock()),
            gate_paused_fn=lambda n: bool(Gate(self.root, n).paused()),
            gate_cmd_fn=access_gate.command,
        )

    def _run_supervised_local(self, argv: list, *, env: dict, initial_bytes: bytes, body_spool,
                              admitted_owner: dict, has_epoch: bool, deadline_s, cmd_for_exc,
                              write_guard=None):
        """Run a local one-shot child under unified PGID supervision, non-blocking async stdin,
        monotonic timeout enforcement, and 3-state owner liveness monitoring."""
        try:
            if callable(write_guard):
                with write_guard():
                    proc = self.local_popen(
                        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        env=env, cwd=str(Path.home()), start_new_session=True,
                    )
            else:
                proc = self.local_popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=env, cwd=str(Path.home()), start_new_session=True,
                )
        except Exception:
            if body_spool is not None:
                try:
                    body_spool.close()
                except Exception:
                    pass
            raise
        pgid = proc.pid if isinstance(proc, subprocess.Popen) else None
        cancel_ev = threading.Event()
        wake_ev = threading.Event()
        pump_stop_ev = threading.Event()
        pump_err_ev = threading.Event()
        pump_errors = []
        out_buf = bytearray()
        err_buf = bytearray()
        started_pumps = []
        writer = None
        terminated = None
        direct_rc = None
        reap_ok = True
        init_exc = None
        try:
            launch_mono = self.mono_clock()

            def _collect(stream, target_buf: bytearray, stream_name: str):
                if stream is None:
                    return

                def _on_err(exc):
                    if not pump_stop_ev.is_set():
                        pump_errors.append((stream_name, exc))
                        pump_err_ev.set()
                        wake_ev.set()

                try:
                    for chunk in _iter_stream_chunks(stream, pump_stop_ev, on_read_error=_on_err):
                        target_buf.extend(chunk)
                finally:
                    try:
                        stream.close()
                    except Exception:
                        pass

            t_out = threading.Thread(target=_collect, args=(proc.stdout, out_buf, "out"), daemon=True, name="local-run-out")
            t_err = threading.Thread(target=_collect, args=(proc.stderr, err_buf, "err"), daemon=True, name="local-run-err")
            t_out.start()
            started_pumps.append(t_out)
            t_err.start()
            started_pumps.append(t_err)

            writer = _AsyncStdinWriter(
                proc.stdin, initial_bytes, body_spool=body_spool,
                close_after_initial=True, cancel_ev=cancel_ev, wake_ev=wake_ev,
                name="local-run-stdin",
            )
            body_spool = None
            writer.start()

            checked = launch_mono
            unknown_streak = 0
            poll_dt = min(0.05, max(0.005, float(self.poll_every)))
            check_every = float(self.owner_check_every)
            while proc.poll() is None:
                if pump_err_ev.is_set():
                    terminated = "pump_error"
                    break
                if writer.failed():
                    terminated = "stdin_write_error"
                    break
                now_m = self.mono_clock()
                if deadline_s is not None and now_m - launch_mono >= deadline_s:
                    terminated = "timeout"
                    break
                if now_m - checked >= check_every:
                    checked = now_m
                    ost, reason = check_owner_state(
                        self.root, self.me, admitted_owner, has_epoch=has_epoch, now=self.clock(),
                    )
                    if ost == "healthy":
                        unknown_streak = 0
                    elif ost == "confirmed_loss":
                        terminated = f"owner_lost:{reason}"
                        break
                    else:
                        unknown_streak += 1
                        if unknown_streak >= OWNER_UNKNOWN_MAX:
                            terminated = f"owner_unverifiable:{reason}"
                            break
                if self.sleep is time.sleep:
                    wake_ev.wait(poll_dt)
                else:
                    self.sleep(poll_dt)
            if terminated is None:
                direct_rc = proc.poll()
                if pump_err_ev.is_set():
                    terminated = "pump_error"
                else:
                    if writer.started():
                        writer.wait_done(timeout=0.05)
                    if writer.failed():
                        terminated = "stdin_write_error"
        except Exception as exc:
            init_exc = exc
        finally:
            cancel_ev.set()
            wake_ev.set()
            if body_spool is not None:
                try:
                    body_spool.close()
                except Exception:
                    pass
                body_spool = None
            if writer is not None:
                if writer.started():
                    writer.stop()
                else:
                    writer.close_unstarted()
            elif getattr(proc, "stdin", None) is not None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
            reap_ok = _kill_group(proc, pgid=pgid, grace_s=self.kill_grace_s)
            if not reap_ok:
                self._record_unreaped(proc, pgid)
            if not reap_ok or init_exc is not None:
                pump_stop_ev.set()
            join_deadline = time.monotonic() + 2.0
            if writer is not None and writer.started():
                writer.join(timeout=max(0.0, join_deadline - time.monotonic()))
            if not reap_ok or init_exc is not None:
                for t in started_pumps:
                    if t.ident is not None:
                        t.join(timeout=max(0.0, join_deadline - time.monotonic()))
            elif terminated is not None:
                drain_until = min(join_deadline, time.monotonic() + 0.2)
                for t in started_pumps:
                    if t.ident is not None:
                        t.join(timeout=max(0.0, drain_until - time.monotonic()))
                if any(t.is_alive() for t in started_pumps):
                    pump_stop_ev.set()
                    for t in started_pumps:
                        if t.ident is not None and t.is_alive():
                            t.join(timeout=max(0.0, join_deadline - time.monotonic()))
            else:
                for t in started_pumps:
                    if t.ident is not None:
                        t.join()
            writer_stopped = (writer is None) or (not writer.is_alive())
            pumps_stopped = not any(t.is_alive() for t in started_pumps)
            cleaned = bool(reap_ok and writer_stopped and pumps_stopped)
            if not writer_stopped or not pumps_stopped:
                with self._unreaped_lock:
                    self._cleanup_failed = True
                    live = []
                    if writer is not None and writer.is_alive():
                        live.append(writer)
                    live.extend(t for t in started_pumps if t.is_alive())
                    self._unreaped_seq += 1
                    self._uncleaned_threads[self._unreaped_seq] = tuple(live)
            if pumps_stopped:
                for s in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                    if s is not None:
                        try:
                            s.close()
                        except Exception:
                            pass

        out_b = bytes(out_buf)
        err_b = bytes(err_buf)
        if not reap_ok:
            return subprocess.CompletedProcess(
                cmd_for_exc, 255, out_b, err_b + b"relay: reap_failed\n",
            )
        if not cleaned:
            return subprocess.CompletedProcess(
                cmd_for_exc, 255, out_b, err_b + b"relay: cleanup_failed\n",
            )
        if init_exc is not None:
            return subprocess.CompletedProcess(
                cmd_for_exc, 255, out_b, err_b + f"relay: start_failed:{type(init_exc).__name__}\n".encode("utf-8"),
            )
        if pump_err_ev.is_set():
            return subprocess.CompletedProcess(
                cmd_for_exc, 255, out_b, err_b + b"relay: pump_error\n",
            )
        if terminated == "timeout":
            raise subprocess.TimeoutExpired(cmd_for_exc, deadline_s, output=out_b, stderr=err_b)
        if terminated is not None:
            return subprocess.CompletedProcess(
                cmd_for_exc, 125, out_b, err_b + f"relay: {terminated}\n".encode("utf-8"),
            )
        final_rc = direct_rc if direct_rc is not None else proc.poll()
        return subprocess.CompletedProcess(cmd_for_exc, final_rc if final_rc is not None else 255, out_b, err_b)

    def popen(self, cmd, stdin=None, stdout=None, stderr=None, start_new_session=False, **_):
        kind, node, target = route(cmd, self.nodes, self.gateways)
        self._check_gate(target)
        if node == self.me:
            return _DeferredLocalProcess(
                self, kind, list(cmd), target,
                hello_deadline_s=self.hello_deadline_s,
                oneshot_deadline_s=self.oneshot_deadline_s,
            )
        proc = FsProcess(
            self.root, node, poll_every=self.poll_every, clock=self.clock, sleep=self.sleep,
            claim_wait=self.claim_wait, known=self.known, epoch=self.epoch, owner_node=self.me,
            spec={"version": SPEC_VERSION, "kind": "ssh", "target": target} if target
            else {"version": SPEC_VERSION, "kind": "agent"},
            on_unconfirmed=self._record_unconfirmed_remote,
            on_confirmed=self._clear_confirmed_remote,
        )
        self._track_remote_proc(proc)
        return proc

    def run(self, cmd, input=None, capture_output=True, timeout=None, start_new_session=False,
            write_guard=None, **_):
        """subprocess.run-shaped. Keeps gate, framing, authorization, and payload preparation off-lock;
        invokes `write_guard` (when provided) strictly at actual child admission or relay connection publication."""
        started_at = time.time()
        kind, node, target = route(cmd, self.nodes, self.gateways)
        try:
            self._check_gate(target)
        except GatePaused as exc:
            return subprocess.CompletedProcess(cmd, 125, b"", f"relay: {exc}\n".encode())
        guard = write_guard if callable(write_guard) else contextlib.nullcontext
        if node == self.me:
            raw_in = b"" if input is None else bytes(input)
            framer = InputFramer(kind, self.known)
            body_spool = None
            try:
                framer.feed(raw_in)
                framer.mark_eof()
                if framer.error:
                    return subprocess.CompletedProcess(cmd, 125, b"", f"relay: refused ({framer.error})\n".encode())
                spec = {
                    "version": SPEC_VERSION,
                    "kind": kind,
                    "owner": {"node": self.me, "pid": os.getpid(), "epoch": self.epoch},
                }
                if kind == "ssh":
                    spec["target"] = target
                ok, decision, why = self._authorize(spec, framer.hello_obj, framer.body_len, has_eof=True)
                if not ok:
                    return subprocess.CompletedProcess(cmd, 125, b"", f"relay: refused ({why})\n".encode())
                admitted_owner = dict(decision["spec"]["owner"])
                has_epoch = bool(decision["has_epoch"])
                hello_line = (json.dumps(decision["hello"], ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                if self.local_run is subprocess.run:
                    body_spool = framer.detach_body_spool()
                    body = None
                else:
                    body = framer.read_body_bytes()
            finally:
                framer.close()
            ceiling = decision.get("exec_ceiling")
            eff_timeout = min(timeout, ceiling) if (timeout is not None and ceiling is not None) else (
                timeout if timeout is not None else ceiling
            )
            if self.local_run is subprocess.run:
                try:
                    if kind == "agent":
                        argv, env, prefix = agent_argv(), self.env(), b""
                    else:
                        argv, env = list(cmd), ssh_env()
                        prefix = remote.payload((HERE / ENTRYPOINTS["agent"]).read_bytes())
                except Exception:
                    if body_spool is not None:
                        try:
                            body_spool.close()
                        except Exception:
                            pass
                    raise
                res = self._run_supervised_local(
                    argv, env=env, initial_bytes=prefix + hello_line, body_spool=body_spool,
                    admitted_owner=admitted_owner, has_epoch=has_epoch,
                    deadline_s=eff_timeout, cmd_for_exc=cmd, write_guard=write_guard,
                )
            elif kind == "agent":
                argv, env = agent_argv(), self.env()
                payload_in = hello_line + body
                cwd_home = str(Path.home())
                with guard():
                    res = self.local_run(
                        argv, input=payload_in, capture_output=True,
                        timeout=eff_timeout, env=env, cwd=cwd_home, start_new_session=True,
                    )
            else:
                deployed_boot = remote.payload((HERE / ENTRYPOINTS["agent"]).read_bytes())
                argv, env = list(cmd), ssh_env()
                payload_in = deployed_boot + hello_line + body
                cwd_home = str(Path.home())
                with guard():
                    res = self.local_run(
                        argv, input=payload_in, capture_output=True,
                        timeout=eff_timeout, env=env, cwd=cwd_home, start_new_session=True,
                    )
        else:
            res = self._remote_run(
                cmd, node, input, timeout,
                {"version": SPEC_VERSION, "kind": "ssh", "target": target} if target
                else {"version": SPEC_VERSION, "kind": "agent"},
                write_guard=write_guard,
            )
        if target:
            gate_check(self.root, self.gateways, target, res.returncode, res.stderr, started_at=started_at)
        return res

    def gate_command(self, op, timeout=90):
        """One allowlisted access-gate command (op 'status' or 'renew') on the unique gateway node,
        authorized through the same epoch and schema rules."""
        cmd = access_gate.command(op) if op in GATE_OPS else None
        if not cmd:
            raise ValueError("gate_command_not_allowed")
        gw_nodes = sorted(set(self.gateways.values()))
        if len(gw_nodes) != 1 or gw_nodes[0] not in self.nodes:
            raise ValueError("no_single_gateway")
        eff_timeout = min(timeout, EXEC_CEILINGS["gate"]) if timeout is not None else EXEC_CEILINGS["gate"]
        if gw_nodes[0] == self.me:
            spec = {
                "version": SPEC_VERSION,
                "kind": "gate",
                "op": op,
                "owner": {"node": self.me, "pid": os.getpid(), "epoch": self.epoch},
            }
            ok, decision, why = self._authorize(spec, None, 0, has_eof=True)
            if not ok:
                return subprocess.CompletedProcess(cmd, 125, b"", f"relay: refused ({why})\n".encode())
            if self.local_run is subprocess.run:
                return self._run_supervised_local(
                    decision["cmd"], env=ssh_env(), initial_bytes=b"", body_spool=None,
                    admitted_owner=dict(decision["spec"]["owner"]), has_epoch=True,
                    deadline_s=eff_timeout, cmd_for_exc=decision["cmd"],
                )
            return self.local_run(
                decision["cmd"], capture_output=True, timeout=eff_timeout, env=ssh_env(),
                cwd=str(Path.home()), start_new_session=True,
            )
        return self._remote_run(cmd, gw_nodes[0], b"", eff_timeout, {"version": SPEC_VERSION, "kind": "gate", "op": op})

    def _remote_run(self, cmd, node, input, timeout, spec, write_guard=None):
        proc = FsProcess(
            self.root, node, poll_every=self.poll_every, clock=self.clock, sleep=self.sleep,
            claim_wait=self.claim_wait, initial=input or b"", eof=True, spec=spec, known=self.known,
            epoch=self.epoch, owner_node=self.me,
            on_unconfirmed=self._record_unconfirmed_remote,
            on_confirmed=self._clear_confirmed_remote,
            publish_guard=write_guard,
        )
        self._track_remote_proc(proc)
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            self._record_unconfirmed_remote(proc)
            raise subprocess.TimeoutExpired(cmd, timeout)
        except Exception:
            proc.kill()
            self._record_unconfirmed_remote(proc)
            raise
        out = proc.stdout.read()
        err = proc.stderr.read()
        if not proc.refresh_cleanup_status():
            self._record_unconfirmed_remote(proc)
        else:
            self._clear_confirmed_remote(proc)
        return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


# ------------------------------------------------------------------ process group reaping
def _pgroup_alive(pgid: int) -> bool:
    if not sfx.is_strict_int(pgid) or pgid <= 1:
        return False
    try:
        if pgid == os.getpgrp():
            return False
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _kill_group(proc, *, pgid=None, grace_s: float = KILL_GRACE_S, log=None) -> bool:
    """Idempotent process-group termination: SIGTERM -> grace_s -> SIGKILL on the saved PGID (even if the direct
    child already exited while a descendant holds pipes), then reap the direct child. Never signals our own PGID."""
    if proc is None:
        return True
    gid = pgid
    if gid is None and isinstance(proc, subprocess.Popen):
        pid = getattr(proc, "pid", None)
        if sfx.is_strict_int(pid) and pid > 1:
            try:
                if pid != os.getpgrp():
                    gid = pid
            except OSError:
                gid = None
    try:
        my_pgrp = os.getpgrp()
    except OSError:
        my_pgrp = None
    if gid is not None and gid == my_pgrp:
        gid = None

    ok = True
    if not isinstance(proc, subprocess.Popen):
        if proc.poll() is not None:
            return True
        try:
            proc.kill()
        except Exception:
            pass
        return True

    if proc.poll() is not None and (gid is None or not _pgroup_alive(gid)):
        return True

    def _reaped_after_eperm() -> bool:
        # On Darwin/XNU, killpg() against a process group whose last member is an un-reaped zombie
        # (or mid-exit) raises EPERM instead of ESRCH. Reaping the direct child clears the zombie
        # so `_pgroup_alive(gid)` accurately distinguishes a dead group from a real permission error.
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.05)
            except (subprocess.TimeoutExpired, OSError):
                pass
        return proc.poll() is not None and not _pgroup_alive(gid)

    # Send SIGTERM first
    if gid is not None:
        try:
            os.killpg(gid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError as exc:
            if not _reaped_after_eperm():
                ok = False
                if log:
                    log(f"relay: killpg SIGTERM permission error on {gid}: {exc!r}")
        except OSError:
            try:
                proc.terminate()
            except OSError:
                pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass

    deadline = time.monotonic() + max(0.0, float(grace_s))
    while time.monotonic() < deadline:
        if proc.poll() is None:
            rem = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=min(0.05, rem))
            except subprocess.TimeoutExpired:
                pass
            except OSError:
                break
        if proc.poll() is not None and (gid is None or not _pgroup_alive(gid)):
            return ok
        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))

    # Escalate to SIGKILL for remaining group members or direct child
    if proc.poll() is None or (gid is not None and _pgroup_alive(gid)):
        if gid is not None:
            try:
                os.killpg(gid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError as exc:
                if not _reaped_after_eperm():
                    ok = False
                    if log:
                        log(f"relay: killpg SIGKILL permission error on {gid}: {exc!r}")
            except OSError:
                try:
                    proc.kill()
                except OSError:
                    pass
        else:
            try:
                proc.kill()
            except OSError:
                pass

    if proc.poll() is None:
        try:
            proc.wait(timeout=5.0)
        except (subprocess.TimeoutExpired, OSError) as exc:
            ok = False
            if log:
                log(f"relay: child reap failed for pid {proc.pid}: {exc!r}")
    if gid is not None:
        kill_deadline = time.monotonic() + 2.0
        while _pgroup_alive(gid) and time.monotonic() < kill_deadline:
            time.sleep(0.02)
        if _pgroup_alive(gid):
            ok = False
            if log:
                log(f"relay: process group {gid} still alive after SIGKILL")
    return ok


def _call_with_optional_timeout(fn, *args, timeout: float):
    """Call `fn(*args, timeout=timeout)` when `fn` accepts `timeout` (or `**kwargs`), else `fn(*args)`."""
    try:
        params = inspect.signature(fn).parameters
        accepts = (
            "timeout" in params
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        )
    except (TypeError, ValueError):
        accepts = False
    if accepts:
        return fn(*args, timeout=timeout)
    return fn(*args)


class _ReapTask:
    __slots__ = ("key", "proc", "pgid", "done_ev", "ok", "thread")

    def __init__(self, key, proc, pgid):
        self.key = key
        self.proc = proc
        self.pgid = pgid
        self.done_ev = threading.Event()
        self.ok = False
        self.thread = None


class _PgidReaperPool:
    """Single-owner background PGID reaper registry: at most one active `_kill_group` owner runs per
    `(key, proc, pgid)` so callers can wait strictly under a shared monotonic deadline while the owning
    thread completes full SIGTERM -> grace -> SIGKILL asynchronously without duplicate kills or dropped handles."""

    def __init__(self):
        self._lock = threading.Lock()
        self._tasks = {}

    def has_active(self, predicate=None) -> bool:
        with self._lock:
            for key, task in list(self._tasks.items()):
                alive = (not task.done_ev.is_set()) or (task.thread is not None and task.thread.is_alive())
                if not alive:
                    self._tasks.pop(key, None)
                    continue
                if predicate is None or predicate(key, task):
                    return True
            return False

    def start_or_get(self, key, proc, pgid, *, grace_s: float, log=None,
                     on_complete=None, name: str = "pgid-reaper") -> _ReapTask:
        with self._lock:
            existing = self._tasks.get(key)
            if (existing is not None and existing.proc is proc and existing.pgid == pgid
                    and ((not existing.done_ev.is_set())
                         or (existing.thread is not None and existing.thread.is_alive()))):
                return existing
            task = _ReapTask(key, proc, pgid)

            def _run():
                ok = False
                try:
                    ok = bool(_kill_group(proc, pgid=pgid, grace_s=grace_s, log=log))
                except Exception:
                    ok = False
                task.ok = ok
                try:
                    if on_complete is not None:
                        on_complete(key, proc, pgid, ok)
                finally:
                    with self._lock:
                        if self._tasks.get(key) is task:
                            del self._tasks[key]
                    task.done_ev.set()

            th = threading.Thread(target=_run, daemon=True, name=name)
            task.thread = th
            self._tasks[key] = task
        try:
            th.start()
        except Exception:
            task.ok = False
            with self._lock:
                if self._tasks.get(key) is task:
                    del self._tasks[key]
            task.done_ev.set()
            raise
        return task

    def wait_all(self, tasks, deadline=None) -> bool:
        ok = True
        cur = threading.current_thread()
        for task in tasks:
            if deadline is None:
                done = task.done_ev.wait()
            else:
                done = task.done_ev.wait(timeout=max(0.0, deadline - time.monotonic()))
            if not done:
                ok = False
                continue
            th = task.thread
            if th is not None and th is not cur and th.ident is not None:
                if deadline is None:
                    th.join()
                else:
                    rem = max(0.0, deadline - time.monotonic())
                    th.join(timeout=max(rem, 0.02))
                if th.is_alive():
                    ok = False
            if not task.ok:
                ok = False
        return ok


# ------------------------------------------------------------------ node side (Relay)
class Relay:
    """Runs fixed entrypoints for authorized connections in this node's folder, pumping files both ways."""

    def __init__(self, root: Path, me: str, *, argv=agent_argv, env=agent_env, popen=subprocess.Popen,
                 poll_every=POLL, sleep=time.sleep, clock=time.time, mono_clock=time.monotonic, log=None,
                 gc_age=GC_AGE, gateways=None, nodes=None, owned_hosts=None, frontdesk_node=None,
                 hello_deadline_s: float = HELLO_DEADLINE_S,
                 oneshot_deadline_s: float = ONESHOT_EOF_DEADLINE_S,
                 frontdesk_deadline_s: float = FRONTDESK_EOF_DEADLINE_S,
                 owner_check_every: float = OWNER_CHECK_EVERY,
                 kill_grace_s: float = KILL_GRACE_S):
        self.root, self.me = Path(root), me
        self.argv, self.env, self.popen = argv, env, popen
        if gateways is None:
            import clusters
            gateways = clusters.safe_gateways()
        self.gateways = dict(gateways)
        self.external = {t for t, n in self.gateways.items() if n == me}
        self.nodes = list(nodes) if nodes is not None else None
        self.owned_hosts = dict(owned_hosts) if owned_hosts is not None else None
        self.frontdesk_node = frontdesk_node
        self.poll_every, self.sleep, self.clock, self.mono_clock = poll_every, sleep, clock, mono_clock
        self.gc_age = gc_age
        self.hello_deadline_s = hello_deadline_s
        self.oneshot_deadline_s = oneshot_deadline_s
        self.frontdesk_deadline_s = frontdesk_deadline_s
        self.owner_check_every = owner_check_every
        self.kill_grace_s = kill_grace_s
        self.log = log or (lambda msg: None)
        self.known = known_payloads()
        self.active = set()
        self._workers = {}
        self._procs = {}
        self._epochs = {}
        self._cancels = {}
        self._wakes = {}
        self._conn_tokens = {}
        self._token_seq = 0
        self._closed_epochs = set()
        self._unreaped = {}
        self._unreaped_epochs = {}
        self._uncleaned_threads = {}
        self._uncleaned_epochs = {}
        self._unreaped_retry_lock = threading.Lock()
        self._reapers = _PgidReaperPool()
        self._cleanup_ok = True
        self._shutdown_deadline = None
        self._shutdown_timeout = None
        self._stop = threading.Event()
        self._closed = False
        self.lock = threading.Lock()

    @property
    def cleanup_ok(self) -> bool:
        with self.lock:
            if not self._cleanup_ok or self._unreaped or self._uncleaned_threads or self._reapers.has_active():
                return False
            if self._closed and (self._procs or any(th.is_alive() for th in self._workers.values())):
                return False
            return True

    def set_shutdown_timeout(self, timeout) -> None:
        """Set a fallback shutdown timeout (seconds) for Relay.serve() if no monotonic deadline is bound."""
        with self.lock:
            self._shutdown_timeout = None if timeout is None else max(0.0, float(timeout))

    def set_shutdown_deadline(self, deadline) -> None:
        """Bind a monotonic deadline for Relay.serve()'s shutdown epilogue (keeping the earliest bound deadline)."""
        with self.lock:
            if deadline is None:
                self._shutdown_deadline = None
            elif self._shutdown_deadline is None:
                self._shutdown_deadline = float(deadline)
            else:
                self._shutdown_deadline = min(self._shutdown_deadline, float(deadline))

    def signal_cancel_epoch(self, epoch: str) -> None:
        """Non-blocking cancellation signal: atomically close `epoch` and wake matching workers."""
        if not epoch:
            return
        with self.lock:
            self._closed_epochs.add(epoch)
            entries = [e for e, ep in self._epochs.items() if ep == epoch]
            cancels = [self._cancels[e] for e in entries if e in self._cancels]
            wakes = [self._wakes[e] for e in entries if e in self._wakes]
        for ev in cancels:
            ev.set()
        for ev in wakes:
            ev.set()

    def _start_orphan_reapers(self, procs: dict, workers: dict):
        """Launch or reuse one owning background reaper for each published proc that has no live worker."""
        tasks = []
        started_ok = True

        def _on_orphan_done(key, proc, pgid, ok):
            _, ent = key
            with self.lock:
                cur = self._procs.get(ent)
                if cur is not None and cur[0] is proc and cur[1] == pgid:
                    self._procs.pop(ent, None)
                if ok:
                    th_live = self._workers.get(ent)
                    if th_live is None or not th_live.is_alive():
                        self._epochs.pop(ent, None)
                        self._cancels.pop(ent, None)
                        self._wakes.pop(ent, None)
                        self._conn_tokens.pop(ent, None)
                        self.active.discard(ent)
                        self._workers.pop(ent, None)
                else:
                    self._cleanup_ok = False
                    self._unreaped[ent] = (proc, pgid)
                    ep = self._epochs.get(ent)
                    if ep is not None:
                        self._unreaped_epochs[ent] = ep

        for entry, (proc, pgid) in procs.items():
            th = workers.get(entry)
            if th is not None and th.is_alive():
                continue
            try:
                tasks.append(self._reapers.start_or_get(
                    ("proc", entry), proc, pgid, grace_s=self.kill_grace_s, log=self.log,
                    on_complete=_on_orphan_done, name=f"relay-orphan-reaper-{entry}",
                ))
            except Exception:
                started_ok = False
        return tasks, started_ok

    def _retry_unreaped(self, *, epoch=None, skip_entries=None, timeout=None) -> bool:
        skip = set(skip_entries) if skip_entries else set()
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        if deadline is None:
            acquired = self._unreaped_retry_lock.acquire()
        else:
            rem = max(0.0, deadline - time.monotonic())
            acquired = (
                self._unreaped_retry_lock.acquire(timeout=rem)
                if rem > 0.0 else self._unreaped_retry_lock.acquire(blocking=False)
            )
        if not acquired:
            return False
        try:
            with self.lock:
                if epoch is None:
                    items = [(e, v) for e, v in self._unreaped.items() if e not in skip]
                else:
                    items = [
                        (e, v) for e, v in self._unreaped.items()
                        if e not in skip and self._unreaped_epochs.get(e) == epoch
                    ]
            ok = True
            tasks = []

            def _on_unreaped_done(key, proc, pgid, reap_ok):
                _, ent = key
                if reap_ok:
                    with self.lock:
                        cur = self._unreaped.get(ent)
                        if cur is not None and cur[0] is proc and cur[1] == pgid:
                            self._unreaped.pop(ent, None)
                            self._unreaped_epochs.pop(ent, None)

            for entry, (proc, pgid) in items:
                try:
                    tasks.append(self._reapers.start_or_get(
                        ("unreaped", entry), proc, pgid, grace_s=self.kill_grace_s, log=self.log,
                        on_complete=_on_unreaped_done, name=f"relay-reaper-{entry}",
                    ))
                except Exception:
                    ok = False
            if tasks and not self._reapers.wait_all(tasks, deadline=deadline):
                ok = False
            with self.lock:
                if epoch is None:
                    rem_entries = bool(self._unreaped) or self._reapers.has_active(
                        lambda k, _t: isinstance(k, tuple) and k[0] == "unreaped"
                    )
                else:
                    rem_entries = any(ep == epoch for ep in self._unreaped_epochs.values())
            return ok and not rem_entries
        finally:
            self._unreaped_retry_lock.release()

    def cancel_epoch(self, epoch: str, timeout=None) -> bool:
        """Atomically close `epoch`, signal all pending/launching/active connections owned by `epoch`,
        and wait for their workers and retained/orphan PGIDs within one shared monotonic deadline (when
        `timeout` is given). Returns True only when every matching worker, handle, and PGID is confirmed
        stopped and cleaned; on timeout retains live registrations and marks cleanup failed without
        blocking on owning cleanup."""
        if not epoch:
            return True
        deadline = None if timeout is None else (time.monotonic() + max(0.0, float(timeout)))
        ok = True
        with self.lock:
            self._closed_epochs.add(epoch)
            entries = [e for e, ep in self._epochs.items() if ep == epoch]
            cancels = [self._cancels[e] for e in entries if e in self._cancels]
            wakes = [self._wakes[e] for e in entries if e in self._wakes]
            procs = {e: self._procs[e] for e in entries if e in self._procs}
            workers = {e: self._workers[e] for e in entries if e in self._workers}
        for ev in cancels:
            ev.set()
        for ev in wakes:
            ev.set()
        orphan_tasks, orphan_started_ok = self._start_orphan_reapers(procs, workers)
        if not orphan_started_ok:
            ok = False
        if orphan_tasks and not self._reapers.wait_all(orphan_tasks, deadline=deadline):
            ok = False
        cur = threading.current_thread()
        for th in workers.values():
            if th is not cur and th.ident is not None and th.is_alive():
                if deadline is None:
                    th.join()
                else:
                    th.join(timeout=max(0.0, deadline - time.monotonic()))
                if th.is_alive():
                    ok = False
        with self.lock:
            has_unreaped = any(
                e not in entries and ep == epoch for e, ep in self._unreaped_epochs.items()
            )
        if has_unreaped:
            rem = None if deadline is None else max(0.0, deadline - time.monotonic())
            if not self._retry_unreaped(epoch=epoch, skip_entries=entries, timeout=rem):
                ok = False
        with self.lock:
            if any(
                ep == epoch and (e in self._workers and self._workers[e].is_alive())
                for e, ep in self._epochs.items()
            ):
                ok = False
            if any(ep == epoch and e in self._procs for e, ep in self._epochs.items()):
                ok = False
            if any(ep == epoch for ep in self._unreaped_epochs.values()):
                ok = False
            if any(ep == epoch for ep in self._uncleaned_epochs.values()):
                ok = False
            if self._reapers.has_active(
                lambda k, _t: isinstance(k, tuple) and (
                    self._epochs.get(k[1]) == epoch or self._unreaped_epochs.get(k[1]) == epoch
                )
            ):
                ok = False
            if not ok:
                self._cleanup_ok = False
        return ok

    def conns(self) -> Path:
        private_dir(self.root)
        private_dir(self.root / "nodes")
        private_dir(node_dir(self.root, self.me))
        return private_dir(node_dir(self.root, self.me) / "conn")

    def _topology(self):
        return _resolve_server_topology(
            nodes=self.nodes, gateways=self.gateways,
            owned_hosts=self.owned_hosts, frontdesk_node=self.frontdesk_node,
        )

    def scan(self):
        """Start new connections, collect finished ones, close the ones a previous relay left running."""
        with self.lock:
            if self._closed or self._stop.is_set():
                return
        base = self.conns()
        for entry in sorted(os.listdir(base)):
            if entry.startswith("."):
                if self.clock() - _mtime(base / entry) > self.gc_age:
                    shutil.rmtree(base / entry, ignore_errors=True)
                continue
            d = base / entry
            with self.lock:
                if self._closed or self._stop.is_set():
                    return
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
            if claimed is not None:
                if claimed.get("pid") != os.getpid():
                    write_atomic(d / "exit", json.dumps({"rc": 255, "why": "relay_restarted", "cleaned": False}).encode())
                continue
            with self.lock:
                if self._closed or self._stop.is_set() or entry in self.active:
                    continue
                self.active.add(entry)
                th = threading.Thread(target=self._serve, args=(entry,), daemon=True, name=f"relay-{entry}")
                self._workers[entry] = th
                try:
                    th.start()
                except Exception:
                    self.active.discard(entry)
                    self._workers.pop(entry, None)
                    raise

    def serve(self, stop: threading.Event, *, shutdown_timeout=None) -> bool:
        self._stop = stop
        try:
            while not stop.is_set():
                try:
                    self.scan()
                except Exception as exc:
                    self.log(f"relay {self.me}: scan error {exc!r}")
                stop.wait(self.poll_every)
        finally:
            self._stop.set()
            ok = True
            with self.lock:
                self._closed = True
                if self._shutdown_deadline is not None:
                    deadline = self._shutdown_deadline
                elif shutdown_timeout is not None:
                    deadline = time.monotonic() + max(0.0, float(shutdown_timeout))
                elif self._shutdown_timeout is not None:
                    deadline = time.monotonic() + max(0.0, float(self._shutdown_timeout))
                else:
                    deadline = None
                active_entries = list(self._procs.keys())
                cancels = list(self._cancels.values())
                wakes = list(self._wakes.values())
                procs = dict(self._procs)
                workers = dict(self._workers)
            for ev in cancels:
                ev.set()
            for ev in wakes:
                ev.set()
            orphan_tasks, orphan_started_ok = self._start_orphan_reapers(procs, workers)
            if not orphan_started_ok:
                ok = False
            if orphan_tasks and not self._reapers.wait_all(orphan_tasks, deadline=deadline):
                ok = False
            cur = threading.current_thread()
            for th in workers.values():
                if th is not cur and th.ident is not None:
                    if deadline is None:
                        th.join()
                    else:
                        th.join(timeout=max(0.0, deadline - time.monotonic()))
                    if th.is_alive():
                        ok = False
            with self.lock:
                has_unreaped = any(e not in active_entries for e in self._unreaped)
            if has_unreaped:
                rem = None if deadline is None else max(0.0, deadline - time.monotonic())
                if not self._retry_unreaped(skip_entries=active_entries, timeout=rem):
                    ok = False
            with self.lock:
                if any(th.is_alive() for th in self._workers.values() if th is not cur):
                    ok = False
                if self._procs or self._unreaped or self._uncleaned_threads or self._reapers.has_active():
                    ok = False
                if not ok:
                    self._cleanup_ok = False
        return self.cleanup_ok

    def _open_conn_dir_fd(self, base: Path, entry: str):
        pst, bfd, preason = sfx._open_dir_nofollow(str(base), require_exact_0700=True)
        if pst != "ok":
            return None, preason
        try:
            dst, dfd, dreason = sfx._open_dir_nofollow(entry, require_exact_0700=True, dir_fd=bfd)
            if dst != "ok":
                return None, dreason
            return dfd, ""
        finally:
            try:
                os.close(bfd)
            except OSError:
                pass

    def _read_in_chunk_safe(self, dir_fd: int, offset: int, max_total: int):
        """Safely read bytes from 'in' starting at offset without following symlinks and verifying 0600 regular file.
        Returns (status, bytes_or_None, total_size_or_None, reason)."""
        if not hasattr(os, "O_NOFOLLOW"):
            return "unsafe", None, None, "nofollow_unsupported"
        try:
            st1 = os.lstat("in", dir_fd=dir_fd)
        except FileNotFoundError:
            return "missing", b"", 0, "missing"
        except OSError as exc:
            return ("unsafe" if exc.errno in (errno.ELOOP, errno.ENOTDIR) else "unreadable"), None, None, "in_lstat_failed"
        uid = os.getuid()
        if not stat.S_ISREG(st1.st_mode) or st1.st_uid != uid or stat.S_IMODE(st1.st_mode) != 0o600:
            return "unsafe", None, None, "unsafe_in_file"
        if st1.st_size > max_total:
            return "unsafe", None, None, "in_oversized"
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = -1
        try:
            fd = os.open("in", flags, dir_fd=dir_fd)
            st2 = os.fstat(fd)
            if (not stat.S_ISREG(st2.st_mode) or st2.st_uid != uid or stat.S_IMODE(st2.st_mode) != 0o600
                    or (st2.st_dev, st2.st_ino) != (st1.st_dev, st1.st_ino)
                    or st2.st_size > max_total):
                return "unsafe", None, None, "unsafe_in_file"
            if offset > st2.st_size:
                return "unsafe", None, None, "in_truncated"
            if offset == st2.st_size:
                return "ok", b"", st2.st_size, ""
            os.lseek(fd, offset, os.SEEK_SET)
            to_read = min(262144, st2.st_size - offset)
            chunk = os.read(fd, to_read)
            st3 = os.fstat(fd)
            if (not stat.S_ISREG(st3.st_mode) or st3.st_uid != uid or stat.S_IMODE(st3.st_mode) != 0o600
                    or (st3.st_dev, st3.st_ino) != (st2.st_dev, st2.st_ino)
                    or st3.st_size > max_total):
                return "unsafe", None, None, "unsafe_in_file"
            return "ok", chunk, st3.st_size, ""
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENXIO):
                return "unsafe", None, None, "unsafe_in_file"
            return "unreadable", None, None, "in_read_failed"
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def _check_owner_state(self, owner: dict, *, has_epoch: bool):
        """3-state liveness monitor using the cached validated owner (never rereads spec.json).
        Returns ('healthy' | 'confirmed_loss' | 'unknown', reason)."""
        return check_owner_state(self.root, self.me, owner, has_epoch=has_epoch, now=self.clock())

    def _wait_and_authorize(self, d: Path, dir_fd: int, spec: dict, eff_nodes, eff_gateways, eff_owned, eff_fd,
                            *, cancel_ev=None, wake_ev=None):
        """Bounded readiness wait (hello / EOF) + full pure authorization before spawning any child.
        Returns (ok, decision_or_None, framer, next_in_offset, reason)."""
        kind = spec["kind"]
        framer = InputFramer(kind, self.known)
        admitted_at = self.mono_clock()
        hello_deadline = admitted_at + self.hello_deadline_s
        eof_deadline = admitted_at + (self.frontdesk_deadline_s if kind == "frontdesk" else self.oneshot_deadline_s)
        offset = 0
        max_total = framer.max_total_input()
        wait_ev = wake_ev if wake_ev is not None else cancel_ev

        while True:
            if self._stop.is_set():
                return False, None, framer, offset, "relay_stopping"
            if cancel_ev is not None and cancel_ev.is_set():
                return False, None, framer, offset, "epoch_closed"
            kst, _ = sfx.check_empty_private_file("kill", dir_fd=dir_fd)
            if kst == "ok":
                return False, None, framer, offset, "killed"
            if kst == "unsafe":
                return False, None, framer, offset, "unsafe_kill_marker"

            est, _ = sfx.check_empty_private_file("in.eof", dir_fd=dir_fd)
            if est == "unsafe":
                return False, None, framer, offset, "unsafe_eof_marker"
            has_eof_marker = (est == "ok")

            if kind != "gate":
                ist, chunk, sz, iwhy = self._read_in_chunk_safe(dir_fd, offset, max_total)
                if ist == "unsafe":
                    return False, None, framer, offset, iwhy
                if ist == "ok" and chunk:
                    offset += len(chunk)
                    framer.feed(chunk)
                    if framer.error:
                        return False, None, framer, offset, framer.error
                    if framer.phase == "watch":
                        ok, decision, why = authorize_request(
                            spec, framer.hello_obj, 0, has_eof=has_eof_marker,
                            me=self.me, nodes=eff_nodes, gateways=eff_gateways,
                            owned_hosts=eff_owned, frontdesk_node=eff_fd,
                            leader_check_fn=lambda o: _check_admission_leader(self.root, o, me=self.me, now=self.clock()),
                            gate_paused_fn=lambda n: bool(Gate(self.root, n).paused()),
                            gate_cmd_fn=access_gate.command,
                        )
                        return ok, decision, framer, offset, why
                    continue
            else:
                ist, chunk, sz, iwhy = self._read_in_chunk_safe(dir_fd, 0, 0)
                if ist == "unsafe":
                    return False, None, framer, offset, iwhy

            if has_eof_marker:
                # Re-check one last time for any bytes written just before in.eof
                if kind != "gate":
                    ist2, chunk2, sz2, iwhy2 = self._read_in_chunk_safe(dir_fd, offset, max_total)
                    if ist2 == "unsafe":
                        return False, None, framer, offset, iwhy2
                    if ist2 == "ok" and chunk2:
                        offset += len(chunk2)
                        framer.feed(chunk2)
                        if framer.error:
                            return False, None, framer, offset, framer.error
                        continue
                framer.mark_eof()
                if framer.error:
                    return False, None, framer, offset, framer.error
                ok, decision, why = authorize_request(
                    spec, framer.hello_obj, framer.body_len, has_eof=True,
                    me=self.me, nodes=eff_nodes, gateways=eff_gateways,
                    owned_hosts=eff_owned, frontdesk_node=eff_fd,
                    leader_check_fn=lambda o: _check_admission_leader(self.root, o, me=self.me, now=self.clock()),
                    gate_paused_fn=lambda n: bool(Gate(self.root, n).paused()),
                    gate_cmd_fn=access_gate.command,
                )
                return ok, decision, framer, offset, why

            now = self.mono_clock()
            if not framer.hello_parsed():
                if now >= hello_deadline:
                    return False, None, framer, offset, "hello_timeout"
            else:
                if now >= eof_deadline:
                    return False, None, framer, offset, "eof_timeout"
            if self.sleep is time.sleep and wait_ev is not None:
                wait_ev.wait(self.poll_every)
            else:
                self.sleep(self.poll_every)

    def _serve(self, entry):
        base = self.conns()
        d = base / entry
        dir_fd = None
        framer = None
        body_spool = None
        proc = None
        pgid = None
        started_pumps = []
        writer = None
        cancel_ev = None
        wake_ev = None
        pump_stop_ev = None
        pump_err_ev = None
        pump_errors = []
        terminated_reason = None
        caught_exc = None
        kind = None
        mode = None
        spec = None
        admitted_epoch = None
        conn_token = None
        exit_written = False

        def _write_exit(obj: dict):
            nonlocal exit_written
            if not exit_written:
                try:
                    write_atomic(d / "exit", json.dumps(obj).encode("utf-8"))
                    exit_written = True
                except OSError as exc:
                    self.log(f"relay {self.me}: failed to write exit for {entry}: {exc!r}")

        try:
            dir_fd, open_why = self._open_conn_dir_fd(base, entry)
            if dir_fd is None:
                self.log(f"relay {self.me}: refused unsafe conn dir {entry}: {open_why}")
                return
            # Acknowledge responsibility for readiness/validation immediately
            write_atomic(d / "claimed", json.dumps({"pid": os.getpid(), "at": self.clock()}).encode("utf-8"))

            sst, spec_raw, swhy = sfx.secure_read_json(
                "spec.json", max_bytes=SECURITY_FILE_MAX_BYTES, max_depth=sfx.JSON_MAX_DEPTH,
                dir_fd=dir_fd, require_mode=0o600,
            )
            if sst != "ok":
                why = f"bad_spec:{swhy}"
                self.log(f"relay {self.me}: refused connection {entry}: {why}")
                append(d / "err", f"relay: refused ({why})\n".encode("utf-8"))
                _write_exit({"rc": 125, "cleaned": True})
                return

            if self.clock() - _mtime(d / "spec.json") > CLAIM_WAIT * 3:
                self.log(f"relay {self.me}: refused connection {entry}: expired")
                append(d / "err", b"relay: refused (expired)\n")
                _write_exit({"rc": 125, "cleaned": True})
                return

            eff_nodes, eff_gateways, eff_owned, eff_fd = self._topology()
            ok_s, spec, sv_why = validate_spec(
                spec_raw, nodes=eff_nodes, gateways=eff_gateways, me=self.me, frontdesk_node=eff_fd,
            )
            if not ok_s:
                self.log(f"relay {self.me}: refused connection {entry}: {sv_why}")
                append(d / "err", f"relay: refused ({sv_why})\n".encode("utf-8"))
                _write_exit({"rc": 125, "cleaned": True})
                return

            spec_epoch = spec["owner"].get("epoch")
            cancel_ev = threading.Event()
            wake_ev = threading.Event()
            pump_stop_ev = threading.Event()
            pump_err_ev = threading.Event()
            with self.lock:
                if self._closed or self._stop.is_set():
                    early_refuse = "relay_stopping"
                elif spec_epoch and spec_epoch in self._closed_epochs:
                    early_refuse = "epoch_closed"
                else:
                    early_refuse = None
                    self._token_seq += 1
                    conn_token = self._token_seq
                    self._conn_tokens[entry] = conn_token
                    self._epochs[entry] = spec_epoch
                    self._cancels[entry] = cancel_ev
                    self._wakes[entry] = wake_ev
            if early_refuse is not None:
                self.log(f"relay {self.me}: refused connection {entry}: {early_refuse}")
                append(d / "err", f"relay: refused ({early_refuse})\n".encode("utf-8"))
                _write_exit({"rc": 125, "why": early_refuse, "cleaned": True})
                return

            started_wall = self.clock()
            ok_a, decision, framer, in_offset, a_why = self._wait_and_authorize(
                d, dir_fd, spec, eff_nodes, eff_gateways, eff_owned, eff_fd,
                cancel_ev=cancel_ev, wake_ev=wake_ev,
            )
            if not ok_a:
                self.log(f"relay {self.me}: refused connection {entry}: {a_why}")
                append(d / "err", f"relay: refused ({a_why})\n".encode("utf-8"))
                _write_exit(
                    {"rc": 125, "why": a_why, "cleaned": True}
                    if a_why in ("epoch_closed", "relay_stopping")
                    else {"rc": 125, "cleaned": True}
                )
                return

            kind = decision["kind"]
            mode = decision["mode"]
            admitted_spec = copy.deepcopy(decision["spec"])
            admitted_epoch = admitted_spec["owner"].get("epoch")
            if kind == "agent":
                argv, env, prefix = self.argv(), self.env(), b""
            elif kind == "frontdesk":
                argv, env, prefix = entry_argv("frontdesk"), self.env(), b""
            elif kind == "ssh":
                argv = remote.command(admitted_spec["target"])
                env = ssh_env()
                prefix = remote.payload((HERE / ENTRYPOINTS["agent"]).read_bytes())
            else:  # gate
                argv, env, prefix = decision["cmd"], ssh_env(), b""

            with self.lock:
                if self._closed or self._stop.is_set():
                    pre_spawn_stop = "relay_stopping"
                elif (cancel_ev.is_set()
                      or (admitted_epoch and admitted_epoch in self._closed_epochs)
                      or self._conn_tokens.get(entry) != conn_token):
                    pre_spawn_stop = "epoch_closed"
                else:
                    pre_spawn_stop = None
                    self._epochs[entry] = admitted_epoch
            if pre_spawn_stop is not None:
                append(d / "err", f"relay: refused ({pre_spawn_stop})\n".encode("utf-8"))
                _write_exit({"rc": 125, "why": pre_spawn_stop, "cleaned": True})
                return

            try:
                proc = self.popen(
                    argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, env=env, cwd=str(Path.home()),
                    start_new_session=True,
                )
            except OSError as exc:
                append(d / "err", f"relay: could not start child ({type(exc).__name__})\n".encode("utf-8"))
                _write_exit({"rc": 127, "cleaned": True})
                return

            launch_mono = self.mono_clock()
            pgid = proc.pid if isinstance(proc, subprocess.Popen) else None
            with self.lock:
                if self._closed or self._stop.is_set():
                    race_stop = "relay_stopping"
                elif (cancel_ev.is_set()
                      or (admitted_epoch and admitted_epoch in self._closed_epochs)
                      or self._conn_tokens.get(entry) != conn_token):
                    race_stop = "epoch_closed"
                else:
                    race_stop = None
                    self._procs[entry] = (proc, pgid)
            if race_stop is not None:
                terminated_reason = race_stop
                return

            for stream, path, stream_name, th_name in (
                (proc.stdout, d / "out", "out", f"relay-out-{entry}"),
                (proc.stderr, d / "err", "err", f"relay-err-{entry}"),
            ):
                t = threading.Thread(
                    target=self._pump_out,
                    args=(stream, path, stream_name, cancel_ev, pump_err_ev, pump_errors, pump_stop_ev, wake_ev),
                    daemon=True, name=th_name,
                )
                t.start()
                started_pumps.append(t)

            # Deliver validated initial input asynchronously so stdin backpressure never blocks monitoring/kill.
            watch_extra = bytes(framer.watch_extra) if mode == "watch" else b""
            body_spool = framer.detach_body_spool() if mode != "watch" else None
            framer.close()
            framer = None
            hello_line = (
                (json.dumps(decision["hello"], ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                if decision["hello"] is not None else b""
            )
            writer = _AsyncStdinWriter(
                proc.stdin, prefix + hello_line,
                body_spool=body_spool,
                close_after_initial=(mode != "watch"),
                cancel_ev=cancel_ev,
                wake_ev=wake_ev,
                name=f"relay-in-{entry}",
            )
            body_spool = None
            with self.lock:
                if self._closed or self._stop.is_set():
                    pre_writer_stop = "relay_stopping"
                elif (cancel_ev.is_set()
                      or (admitted_epoch and admitted_epoch in self._closed_epochs)
                      or self._conn_tokens.get(entry) != conn_token):
                    pre_writer_stop = "epoch_closed"
                else:
                    pre_writer_stop = None
            if pre_writer_stop is not None:
                terminated_reason = pre_writer_stop
                return
            writer.start()

            terminated_reason = self._monitor_and_pump(
                proc, pgid, d, dir_fd, admitted_spec, mode,
                has_epoch=decision["has_epoch"],
                exec_ceiling=decision["exec_ceiling"],
                started_mono=launch_mono,
                in_offset=in_offset,
                initial_watch_bytes=watch_extra,
                pumps=started_pumps,
                writer=writer,
                cancel_ev=cancel_ev,
                wake_ev=wake_ev,
                pump_err_ev=pump_err_ev,
                pump_errors=pump_errors,
                epilogue_reaps=True,
            )
        except Exception as exc:
            caught_exc = exc
            self.log(f"relay {self.me}: connection {entry} failed: {exc!r}")
        finally:
            if framer is not None:
                framer.close()
            if body_spool is not None:
                try:
                    body_spool.close()
                except Exception:
                    pass
                body_spool = None
            if proc is not None:
                if terminated_reason is None and caught_exc is None and writer is not None:
                    if mode != "watch" and writer.started():
                        writer.wait_done(timeout=0.05)
                    if writer.failed():
                        terminated_reason = "stdin_write_error"
                if cancel_ev is not None:
                    cancel_ev.set()
                if wake_ev is not None:
                    wake_ev.set()
                if writer is not None:
                    if writer.started():
                        writer.stop()
                    else:
                        writer.close_unstarted()
                else:
                    try:
                        if proc.stdin is not None:
                            proc.stdin.close()
                    except Exception:
                        pass
                direct_rc = (
                    proc.poll()
                    if (terminated_reason is None and caught_exc is None
                        and (pump_err_ev is None or not pump_err_ev.is_set()))
                    else None
                )
                reap_ok = _kill_group(proc, pgid=pgid, grace_s=self.kill_grace_s, log=self.log)
                if not reap_ok or caught_exc is not None:
                    if pump_stop_ev is not None:
                        pump_stop_ev.set()
                join_deadline = time.monotonic() + 2.0
                if writer is not None and writer.started():
                    writer.join(timeout=max(0.0, join_deadline - time.monotonic()))
                if not reap_ok or caught_exc is not None:
                    for t in started_pumps:
                        if t.ident is not None:
                            t.join(timeout=max(0.0, join_deadline - time.monotonic()))
                elif terminated_reason is not None:
                    drain_until = min(join_deadline, time.monotonic() + 0.2)
                    for t in started_pumps:
                        if t.ident is not None:
                            t.join(timeout=max(0.0, drain_until - time.monotonic()))
                    if any(t.is_alive() for t in started_pumps):
                        if pump_stop_ev is not None:
                            pump_stop_ev.set()
                        for t in started_pumps:
                            if t.ident is not None and t.is_alive():
                                t.join(timeout=max(0.0, join_deadline - time.monotonic()))
                else:
                    for t in started_pumps:
                        if t.ident is not None:
                            t.join()
                writer_stopped = (writer is None) or (not writer.is_alive())
                pumps_stopped = not any(t.is_alive() for t in started_pumps)
                cleaned = bool(reap_ok and writer_stopped and pumps_stopped)
                if pumps_stopped:
                    for s in (getattr(proc, "stdout", None), getattr(proc, "stderr", None)):
                        if s is not None:
                            try:
                                s.close()
                            except Exception:
                                pass
                if not cleaned:
                    with self.lock:
                        self._cleanup_ok = False
                        if not reap_ok:
                            self._unreaped[entry] = (proc, pgid)
                            self._unreaped_epochs[entry] = admitted_epoch
                        if not writer_stopped or not pumps_stopped:
                            live_threads = []
                            if writer is not None and writer.is_alive():
                                live_threads.append(writer)
                            live_threads.extend(t for t in started_pumps if t.is_alive())
                            self._uncleaned_threads[entry] = tuple(live_threads)
                            self._uncleaned_epochs[entry] = admitted_epoch
                if not reap_ok:
                    exit_obj = {"rc": 255, "why": "reap_failed", "cleaned": False}
                elif not cleaned:
                    exit_obj = {"rc": 255, "why": "cleanup_failed", "cleaned": False}
                elif caught_exc is not None:
                    exit_obj = {"rc": 255, "why": type(caught_exc).__name__, "cleaned": True}
                elif pump_err_ev is not None and pump_err_ev.is_set():
                    self.log(f"relay {self.me}: output pump failed on {entry}: {pump_errors!r}")
                    exit_obj = {"rc": 255, "why": "pump_error", "cleaned": True}
                elif terminated_reason is not None:
                    rc_now = proc.poll()
                    exit_obj = {
                        "rc": rc_now if (rc_now is not None and rc_now != 0) else 125,
                        "why": terminated_reason,
                        "cleaned": True,
                    }
                else:
                    rc_final = direct_rc if direct_rc is not None else proc.poll()
                    if rc_final is None:
                        rc_final = 255
                    if kind == "ssh" and spec is not None:
                        try:
                            _gate_check_err_file(self.root, {spec["target"]: self.me}, spec["target"], rc_final,
                                                 d / "err", started_at=started_wall)
                        except Exception as exc:
                            self.log(f"relay {self.me}: gate_check error on {entry}: {exc!r}")
                    exit_obj = {"rc": rc_final, "cleaned": True}
                _write_exit(exit_obj)
            elif caught_exc is not None and dir_fd is not None:
                _write_exit({"rc": 255, "why": type(caught_exc).__name__, "cleaned": True})

            if dir_fd is not None:
                try:
                    os.close(dir_fd)
                except OSError:
                    pass
            with self.lock:
                self._procs.pop(entry, None)
                self._epochs.pop(entry, None)
                self._cancels.pop(entry, None)
                self._wakes.pop(entry, None)
                self._conn_tokens.pop(entry, None)
                self.active.discard(entry)
                self._workers.pop(entry, None)

    def _monitor_and_pump(self, proc, pgid, d: Path, dir_fd: int, spec: dict, mode: str, *,
                          has_epoch: bool, exec_ceiling, in_offset: int, initial_watch_bytes: bytes = b"",
                          pumps=(), started_mono=None, writer=None, cancel_ev=None, wake_ev=None,
                          pump_err_ev=None, pump_errors=None, epilogue_reaps: bool = False):
        """Monitor kill markers, writer/pump errors, 3-state owner liveness, receiver-side execution ceiling,
        and (for watch) pump & validate ongoing watch frames without blocking on child stdin pipes."""
        started = self.mono_clock() if started_mono is None else started_mono
        checked = started
        unknown_streak = 0
        closed = (mode != "watch")
        offset = in_offset
        watch_buf = bytearray(initial_watch_bytes)
        owner = dict(spec["owner"])

        def _finish(reason):
            if reason is not None and not epilogue_reaps:
                _kill_group(proc, pgid=pgid, grace_s=self.kill_grace_s, log=self.log)
            return reason

        def _flush_watch_buf():
            while True:
                nl = watch_buf.find(b"\n")
                if nl < 0:
                    if len(watch_buf) > WATCH_FRAME_MAX:
                        return "bad_watch_frame"
                    return None
                if nl + 1 > WATCH_FRAME_MAX:
                    return "bad_watch_frame"
                raw = bytes(watch_buf[:nl])
                del watch_buf[:nl + 1]
                try:
                    obj = sfx.strict_loads(raw, max_depth=sfx.JSON_MAX_DEPTH, require_object=True)
                except ValueError:
                    return "bad_watch_frame"
                ok_f, _ = validate_watch_frame(obj)
                if not ok_f:
                    return "bad_watch_frame"
                if obj["op"] in WATCH_SIDE_EFFECT_OPS:
                    ost, _ = self._check_owner_state(owner, has_epoch=has_epoch)
                    if ost != "healthy":
                        return "bad_watch_frame"
                if writer is not None:
                    if not writer.enqueue(raw + b"\n"):
                        return "stdin_write_error" if writer.failed() else "watch_write_failed"
                else:
                    try:
                        proc.stdin.write(raw + b"\n")
                        proc.stdin.flush()
                    except (OSError, ValueError):
                        return "stdin_write_error"

        if not closed and watch_buf:
            err_why = _flush_watch_buf()
            if err_why is not None:
                self.log(f"relay {self.me}: watch input failed on {d.name} ({err_why}), ending it")
                return _finish(err_why)

        wait_ev = wake_ev if wake_ev is not None else cancel_ev
        while proc.poll() is None:
            if pump_err_ev is not None and pump_err_ev.is_set():
                return _finish("pump_error")
            if writer is not None and writer.failed():
                return _finish("stdin_write_error")
            if self._stop.is_set():
                return _finish("relay_stopping")
            if cancel_ev is not None and cancel_ev.is_set():
                with self.lock:
                    ep = owner.get("epoch")
                    closed_ep = bool(ep and ep in self._closed_epochs)
                return _finish("epoch_closed" if closed_ep else "cancelled")
            kst, _ = sfx.check_empty_private_file("kill", dir_fd=dir_fd)
            if kst in ("ok", "unsafe"):
                return _finish("killed" if kst == "ok" else "unsafe_kill_marker")
            now = self.mono_clock()
            if exec_ceiling is not None and now - started >= exec_ceiling:
                self.log(f"relay {self.me}: {d.name} exceeded execution ceiling ({exec_ceiling}s), ending it")
                return _finish("exec_timeout")
            if now - checked >= self.owner_check_every:
                checked = now
                ost, reason = self._check_owner_state(owner, has_epoch=has_epoch)
                if ost == "healthy":
                    unknown_streak = 0
                elif ost == "confirmed_loss":
                    self.log(f"relay {self.me}: owner of {d.name} lost ({reason}), ending it")
                    return _finish(f"owner_lost:{reason}")
                else:
                    unknown_streak += 1
                    if unknown_streak >= OWNER_UNKNOWN_MAX:
                        self.log(f"relay {self.me}: owner of {d.name} unverifiable {unknown_streak}x ({reason}), ending it")
                        return _finish(f"owner_unverifiable:{reason}")
            if not closed:
                ist, chunk, _, _ = self._read_in_chunk_safe(dir_fd, offset, 1 << 30)
                if ist == "unsafe":
                    return _finish("unsafe_in_file")
                if ist == "ok" and chunk:
                    offset += len(chunk)
                    watch_buf.extend(chunk)
                    err_why = _flush_watch_buf()
                    if err_why is not None:
                        self.log(f"relay {self.me}: watch input failed on {d.name} ({err_why}), ending it")
                        return _finish(err_why)
                    continue
                est, _ = sfx.check_empty_private_file("in.eof", dir_fd=dir_fd)
                if est == "unsafe":
                    return _finish("unsafe_eof_marker")
                if est == "ok":
                    if writer is not None:
                        writer.close_eof()
                    else:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                    closed = True
            if self.sleep is time.sleep and wait_ev is not None:
                wait_ev.wait(self.poll_every)
            else:
                self.sleep(self.poll_every)
        if not closed:
            if writer is not None:
                writer.close_eof()
            else:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
        if self._stop.is_set():
            return _finish("relay_stopping")
        if cancel_ev is not None and cancel_ev.is_set():
            with self.lock:
                ep = owner.get("epoch")
                closed_ep = bool(ep and ep in self._closed_epochs)
            return _finish("epoch_closed" if closed_ep else "cancelled")
        if writer is not None and writer.failed():
            return _finish("stdin_write_error")
        if pump_err_ev is not None and pump_err_ev.is_set():
            return _finish("pump_error")
        return None

    @staticmethod
    def _pump_out(stream, path, stream_name: str = "out", cancel_ev=None,
                  pump_err_ev=None, pump_errors=None, pump_stop_ev=None, wake_ev=None):
        if stream is None:
            return
        stop_ev = pump_stop_ev if pump_stop_ev is not None else threading.Event()

        def _on_read_err(exc):
            if not stop_ev.is_set():
                if pump_errors is not None:
                    pump_errors.append((stream_name, exc))
                if pump_err_ev is not None:
                    pump_err_ev.set()
                if wake_ev is not None:
                    wake_ev.set()
                if cancel_ev is not None:
                    cancel_ev.set()

        try:
            for chunk in _iter_stream_chunks(stream, stop_ev, on_read_error=_on_read_err):
                try:
                    append(path, chunk)
                except Exception as exc:
                    if pump_errors is not None:
                        pump_errors.append((stream_name, exc))
                    if pump_err_ev is not None:
                        pump_err_ev.set()
                    if wake_ev is not None:
                        wake_ev.set()
                    if cancel_ev is not None:
                        cancel_ev.set()
                    return
        finally:
            try:
                stream.close()
            except Exception:
                pass


def _mtime(path: Path) -> float:
    try:
        return os.lstat(path).st_mtime
    except OSError:
        return 0.0
