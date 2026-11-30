"""Which session is calling this script? (ask.py / notify.py / workdoc.py / spawn_session.py / fetch_file.py)

Walk the process tree upward from the caller, stopping at the nearest agent or registered worker boundary:
1. Active frontdesk process record (frontdesk.process.json): checked FIRST at each ancestor PID, covering both
   claude and agy frontdesk turns via the complete 4-tuple (host, pid, process_start, kind) verified against the
   live process. Working directory (cwd == WORKDIR) never grants frontdesk authority.
2. Registered background worker (workers.json): matches either an active/reporting wrapper or its live claude child,
   preventing a worker launched by the frontdesk from inheriting frontdesk authority while still allowing legitimate
   worker progress and completion reports under its own worker name.
3. Native Claude session file (~/.claude/sessions/<pid>.json): verified against the live process (UID, comm, pid,
   and optional procStart).
4. Bound local non-claude agent group (groups.json): requires complete matching (host, pid, process_start, comm);
   environment variables (CODEX_THREAD_ID / ANTIGRAVITY_CONVERSATION_ID) are validation hints only and never
   establish identity on their own.

An unbound agent ancestor or spoofed agent environment variable yields an explicit "unverified" identity so callers
never fall through to the interactive-terminal troubleshooting path.
"""
import datetime
import json
import math
import os
import re
import socket
import stat
import subprocess
from pathlib import Path
from typing import Callable, Optional

import server_frontdesk_exec as fdexec
import transcript

GROUPS = Path(__file__).resolve().parent / "groups.json"
WORKERS = Path(__file__).resolve().parent / "workers.json"
AGENT_ENV = {"codex": "CODEX_THREAD_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID"}
AGENT_COMMS = frozenset({"claude", "codex", "agy"})
FRONTDESK_RECORD = Path(__file__).resolve().parent / "frontdesk.process.json"


def parent_of(pid: int) -> Optional[int]:
    try:
        out = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5).stdout.strip()
        return int(out) if out else None
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None


def comm_of(pid: int) -> str:
    snap = fdexec.process_snapshot(pid)
    if snap and snap.get("comm"):
        return snap["comm"]
    try:
        out = subprocess.run(["/bin/ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5).stdout.strip()
        return os.path.basename(out)
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _read_private_json(path: Path) -> Optional[dict]:
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_size > 1_048_576:
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1
            data = json.load(f)
    except (OSError, ValueError):
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    return data if isinstance(data, dict) else None


def _comm_name(pid: int, comm: Optional[Callable], snap: Optional[dict] = None) -> str:
    raw = comm(pid) if comm is not None else ((snap or {}).get("comm") or "")
    if not isinstance(raw, str):
        return ""
    return os.path.basename(raw.strip())


def _snap_for(pid: int, snapshot: Callable = None) -> Optional[dict]:
    snap = (snapshot or fdexec.process_snapshot)(pid)
    if not isinstance(snap, dict):
        return None
    uid = snap.get("uid")
    if isinstance(uid, bool) or not isinstance(uid, int) or uid != os.getuid():
        return None
    spid = snap.get("pid")
    if spid is not None and (isinstance(spid, bool) or spid != pid):
        return None
    start = snap.get("process_start")
    if not isinstance(start, str) or not start.strip():
        return None
    return snap


def _frontdesk_at(pid: int, record: Path, comm: Callable, *,
                  snapshot: Callable = None, host: str = None) -> Optional[dict]:
    rec = fdexec.read_record(record)
    token = fdexec.record_token(rec) if rec else None
    if token is None:
        return None
    rec_host, rec_pid, rec_start, rec_kind = token
    my_host = host or socket.gethostname()
    if rec_pid != pid or rec_host != my_host:
        return None
    snap = _snap_for(pid, snapshot)
    if snap is None or snap["process_start"] != rec_start:
        return None
    observed_comm = comm(pid) if comm is not None else snap.get("comm", "")
    if not observed_comm or os.path.basename(str(observed_comm)) != os.path.basename(str(rec["comm"])):
        return None
    return {
        "role": "frontdesk",
        "name": "frontdesk",
        "cwd": rec["cwd"],
        "pid": pid,
        "host": rec_host,
        "process_start": rec_start,
        "kind": rec_kind,
        "comm": rec["comm"],
        "sessionId": rec.get("session"),
        "record_token": token,
    }


def _worker_at(pid: int, workers_path: Path, comm: Callable, *,
               snapshot: Callable = None, host: str = None) -> Optional[dict]:
    reg = _read_private_json(workers_path)
    if not reg:
        return None
    my_host = host or socket.gethostname()
    for name, w in reg.items():
        if not isinstance(w, dict) or w.get("status") not in ("running", "reporting"):
            continue
        if w.get("host") != my_host:
            continue
        # Match registered detached wrapper (active while running and during post-exit reporting)
        if w.get("pid") == pid and isinstance(w.get("process_start"), str) and w["process_start"]:
            snap = _snap_for(pid, snapshot)
            if snap and snap["process_start"] == w["process_start"]:
                observed = comm(pid) if comm is not None else snap.get("comm", "")
                if not w.get("comm") or os.path.basename(str(observed)) == os.path.basename(str(w["comm"])):
                    return {
                        "role": "worker",
                        "name": name,
                        "worker_name": name,
                        "cwd": w.get("cwd"),
                        "pid": pid,
                        "host": my_host,
                        "process_start": snap["process_start"],
                        "kind": "worker",
                        "run_id": w.get("run_id"),
                        "sessionId": w.get("session_id"),
                    }
        # Match live Claude child while worker is running
        if (w.get("status") == "running" and w.get("child_pid") == pid
                and isinstance(w.get("child_process_start"), str) and w["child_process_start"]):
            snap = _snap_for(pid, snapshot)
            if snap and snap["process_start"] == w["child_process_start"]:
                observed = comm(pid) if comm is not None else snap.get("comm", "")
                if not w.get("child_comm") or os.path.basename(str(observed)) == os.path.basename(str(w["child_comm"])):
                    return {
                        "role": "worker",
                        "name": name,
                        "worker_name": name,
                        "cwd": w.get("cwd"),
                        "pid": pid,
                        "host": my_host,
                        "process_start": snap["process_start"],
                        "kind": "worker",
                        "run_id": w.get("run_id"),
                        "sessionId": w.get("session_id"),
                    }
    return None


def _local_groups(groups_path: Path) -> list:
    data = _read_private_json(groups_path)
    if not data:
        try:
            data = json.loads(Path(groups_path).read_text())
        except (OSError, ValueError):
            return []
    groups = data.get("groups") if isinstance(data, dict) else {}
    if not isinstance(groups, dict):
        return []
    return [(k, g) for k, g in groups.items() if isinstance(g, dict)
            and g.get("status") in ("active", "paused", "pending") and not g.get("remote")]


def _agent_groups(groups_path: Path) -> list:
    return [(k, g) for k, g in _local_groups(groups_path) if g.get("kind") in AGENT_ENV]


def _agent_info(key, g, pid, host, process_start):
    return {
        "role": "session",
        "name": g.get("name") or key.split("/", 1)[-1],
        "sessionId": g.get("session_id"),
        "pid": pid,
        "host": host,
        "process_start": process_start,
        "kind": g.get("kind"),
    }


def _env_conflicts(kind: str, sid: Optional[str], env: dict) -> bool:
    env_key = AGENT_ENV.get(kind)
    if not env_key:
        return False
    env_sid = env.get(env_key)
    if not env_sid:
        return False
    return not sid or str(env_sid) != str(sid)


VALID_CLAUDE_PROVENANCE = frozenset({"herdr_hook", "native_lifecycle"})


def _parse_darwin_start(token: str) -> Optional[float]:
    """Parse exact 3-part `darwin:<seconds>:<microseconds>` token from `_darwin_snapshot()` -> float seconds."""
    if not isinstance(token, str):
        return None
    parts = token.split(":")
    if len(parts) != 3 or parts[0] != "darwin":
        return None
    sec_s, usec_s = parts[1], parts[2]
    if not (sec_s.isdigit() and usec_s.isdigit()):
        return None
    sec, usec = int(sec_s), int(usec_s)
    if sec <= 0 or not (0 <= usec < 1_000_000):
        return None
    return sec + (usec / 1_000_000.0)


def _match_proc_start(declared, live_start: str) -> bool:
    if isinstance(declared, bool) or not isinstance(declared, (int, str)):
        return False
    want = str(declared).strip()
    if not want:
        return False
    if want == live_start:
        return True
    # Plain numeric kernel start ticks match ONLY the 3rd segment of a 3-part "linux:<boot_id>:<ticks>" token
    # (never Darwin microseconds).
    if want.isdigit():
        parts = live_start.split(":")
        return len(parts) == 3 and parts[0] == "linux" and bool(parts[1]) and parts[2].isdigit() and parts[2] == want
    # Claude Code's own session file on macOS writes the start as a UTC ctime string ("%a %b %d %H:%M:%S %Y",
    # truncated to the second): it matches a darwin token only on exactly that second.
    live_sec = _parse_darwin_start(live_start)
    declared_sec = _parse_ctime_utc(want)
    return live_sec is not None and declared_sec is not None and int(live_sec) == declared_sec


_CTIME_UTC_RE = re.compile(
    r"^(Mon|Tue|Wed|Thu|Fri|Sat|Sun) (Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
    r"( [1-9]|[0-3][0-9]) ([0-2][0-9]):([0-5][0-9]):([0-5][0-9]) ([0-9]{4})$"
)
_CTIME_WDAYS = {"Mon": 0, "Tue": 1, "Wed": 2, "Thu": 3, "Fri": 4, "Sat": 5, "Sun": 6}
_CTIME_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
    "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
}


def _parse_ctime_utc(text: str) -> Optional[int]:
    """Seconds since the epoch for a locale-independent UTC ctime string ("%a %b %d %H:%M:%S %Y"); None otherwise."""
    if not isinstance(text, str) or len(text) > 40:
        return None
    m = _CTIME_UTC_RE.match(text)
    if not m:
        return None
    wday_s, mon_s, day_s, hh_s, mm_s, ss_s, year_s = m.groups()
    try:
        dt = datetime.datetime(
            int(year_s), _CTIME_MONTHS[mon_s], int(day_s),
            int(hh_s), int(mm_s), int(ss_s), tzinfo=datetime.timezone.utc,
        )
    except ValueError:
        return None
    if dt.weekday() != _CTIME_WDAYS[wday_s]:
        return None
    return int(dt.timestamp())


def native_session_metadata_conflicts(info: dict, pid: int, snap: dict, host: str) -> bool:
    """True when a native session file explicitly contradicts the live process snapshot or host."""
    if not isinstance(info, dict) or not isinstance(snap, dict):
        return True
    if info.get("pid") is not None:
        if isinstance(info["pid"], bool) or not isinstance(info["pid"], int) or info["pid"] != pid:
            return True
    if "host" in info and info["host"] is not None:
        if _nonempty_str(info["host"]) != host:
            return True
    live_start = _nonempty_str(snap.get("process_start"))
    if not live_start:
        return True
    if "process_start" in info and info["process_start"] is not None:
        if _nonempty_str(info["process_start"]) != live_start:
            return True
    if "procStart" in info and info["procStart"] is not None:
        if not _match_proc_start(info["procStart"], live_start):
            return True
    if "startedAt" in info and info["startedAt"] is not None:
        raw_sa = info["startedAt"]
        if isinstance(raw_sa, bool) or not isinstance(raw_sa, (int, float)):
            return True
        val = float(raw_sa)
        if not math.isfinite(val) or val <= 0:
            return True
        if live_start.startswith("darwin:"):
            live_sec = _parse_darwin_start(live_start)
            if live_sec is None:
                return True
            sa_sec = val / 1000.0 if val >= 1e11 else val
            if abs(sa_sec - live_sec) > 60.0:
                return True
    return False


def _has_claude_identity_conflict(pid: int, host: str, live_start: str, claude_groups: list) -> bool:
    """True when an active local Claude group recorded an unresolved identity conflict for this live lifecycle."""
    if not _nonempty_str(host) or not _nonempty_str(live_start):
        return False
    for _k, g in claude_groups or ():
        if not isinstance(g, dict) or g.get("remote"):
            continue
        c = g.get("identity_conflict")
        if not isinstance(c, dict):
            continue
        cpid = c.get("pid")
        cstart = _nonempty_str(c.get("process_start"))
        if (not isinstance(cpid, bool) and isinstance(cpid, int) and cpid == pid
                and _nonempty_str(c.get("host")) == host
                and (cstart is None or cstart == live_start)):
            return True
    return False


def native_session_has_lifecycle_proof(info: dict, pid: int, snap: dict, host: str,
                                       *, expected_sid: str = None) -> bool:
    """True only when a native Claude session file has valid, non-conflicting metadata AND explicit lifecycle
    proof (procStart or process_start) matching the live process snapshot."""
    if not isinstance(info, dict) or not isinstance(snap, dict):
        return False
    sid = _nonempty_str(info.get("sessionId"))
    cwd = _nonempty_str(info.get("cwd"))
    if not sid or not cwd:
        return False
    if expected_sid is not None and sid != expected_sid:
        return False
    if native_session_metadata_conflicts(info, pid, snap, host):
        return False
    has_ps = "process_start" in info and info["process_start"] is not None
    has_proc = "procStart" in info and info["procStart"] is not None
    return has_ps or has_proc


def _has_valid_claude_binding(pid: int, sid: str, host: str, live_start: str, claude_groups: list) -> bool:
    """True only when an active local Claude group has complete, non-empty, exact-matching fields AND an
    independently established provenance (never missing-field wildcards or unverified native-file re-wraps)."""
    if not _nonempty_str(sid) or not _nonempty_str(host) or not _nonempty_str(live_start):
        return False
    for _k, g in claude_groups or ():
        if not isinstance(g, dict) or g.get("remote"):
            continue
        if (g.get("kind") or "claude") not in ("claude", "interactive"):
            continue
        g_pid = g.get("pid")
        if isinstance(g_pid, bool) or not isinstance(g_pid, int) or g_pid != pid:
            continue
        g_host = _nonempty_str(g.get("host"))
        g_start = _nonempty_str(g.get("process_start"))
        g_comm = _nonempty_str(g.get("comm"))
        g_sid = _nonempty_str(g.get("session_id"))
        g_prov = _nonempty_str(g.get("identity_provenance"))
        if not (g_host and g_start and g_comm and g_sid and g_prov):
            continue
        if g_prov not in VALID_CLAUDE_PROVENANCE:
            continue
        if g_host != host or g_start != live_start or os.path.basename(g_comm) != "claude" or g_sid != sid:
            continue
        return True
    return False


def _normalize_claude_session(info: dict, pid: int, comm: Callable, snapshot: Callable, host: str,
                              *, claude_groups: list = None) -> Optional[dict]:
    if not isinstance(info, dict):
        return None
    sid = _nonempty_str(info.get("sessionId"))
    cwd = _nonempty_str(info.get("cwd"))
    if not sid or not cwd:
        return None
    # Fail closed: live process snapshot (with current UID & start token) and explicit matching comm are mandatory.
    snap = _snap_for(pid, snapshot)
    if snap is None:
        return None
    observed = _comm_name(pid, comm, snap)
    if observed != "claude":
        return None
    snap_comm = _nonempty_str(snap.get("comm"))
    if snap_comm and os.path.basename(snap_comm) != "claude":
        return None
    # Reject explicitly conflicting lifecycle metadata instead of silently overwriting it with the live snapshot.
    if native_session_metadata_conflicts(info, pid, snap, host):
        return None
    # Reject when the bridge observed an unresolved identity conflict for this exact live lifecycle.
    if _has_claude_identity_conflict(pid, host, snap["process_start"], claude_groups):
        return None
    has_lifecycle_proof = native_session_has_lifecycle_proof(info, pid, snap, host, expected_sid=sid)
    # A native record without direct lifecycle proof (procStart / process_start) requires an independent valid
    # local binding in groups.json with verified provenance so a stale file cannot grant authority to a reused PID.
    if not has_lifecycle_proof and not _has_valid_claude_binding(pid, sid, host, snap["process_start"], claude_groups):
        return None
    out = dict(info)
    out["pid"] = pid
    out["role"] = "session"
    out["kind"] = "claude"
    out["host"] = host
    out["process_start"] = snap["process_start"]
    out["comm"] = "claude"
    return out


def calling_session(start: Optional[int] = None, parent: Callable = parent_of,
                    sessions_root: Path = transcript.SESSIONS, groups_path: Path = None,
                    comm: Callable = comm_of, env: dict = None, frontdesk_record: Path = None,
                    workers_path: Path = None, snapshot: Callable = None, host: str = None) -> Optional[dict]:
    pid = start or os.getppid()
    seen = set()
    my_host = host or socket.gethostname()
    env = os.environ if env is None else env
    local_groups = _local_groups(groups_path or GROUPS)
    claude_groups = [(k, g) for k, g in local_groups if (g.get("kind") or "claude") in ("claude", "interactive")]
    agents = [(k, g) for k, g in local_groups if g.get("kind") in AGENT_ENV]
    fd_rec = frontdesk_record or FRONTDESK_RECORD
    wk_rec = workers_path or WORKERS

    while pid and pid > 1 and pid not in seen:
        seen.add(pid)
        # 1. Active frontdesk record takes precedence over native Claude session files for that same PID
        desk = _frontdesk_at(pid, fd_rec, comm, snapshot=snapshot, host=my_host)
        if desk:
            return desk
        # 2. Nearest registered worker boundary stops ancestry walk before an outer frontdesk ancestor
        worker = _worker_at(pid, wk_rec, comm, snapshot=snapshot, host=my_host)
        if worker:
            return worker
        # 3. Native Claude session file (must pass full live-process and lifecycle verification)
        info = transcript.session_file(pid, sessions_root)
        if info:
            norm = _normalize_claude_session(info, pid, comm, snapshot, my_host, claude_groups=claude_groups)
            if norm is not None:
                return norm
            return {"role": "unverified", "error": "invalid_session_process", "pid": pid, "kind": "claude"}
        # 4. Bound local codex / agy group (requires complete matching host + process_start + comm)
        if agents:
            hits = [(k, g) for k, g in agents if g.get("pid") == pid and g.get("host") == my_host
                    and isinstance(g.get("process_start"), str) and g["process_start"]]
            if len(hits) == 1:
                k, g = hits[0]
                snap = _snap_for(pid, snapshot)
                observed = _comm_name(pid, comm, snap)
                want_comm = os.path.basename(str(g.get("comm") or g.get("kind") or ""))
                if snap and snap["process_start"] == g["process_start"] and observed and (
                        not want_comm or observed == want_comm):
                    if _env_conflicts(g.get("kind"), g.get("session_id"), env):
                        return {"role": "unverified", "error": "agent_env_conflict", "pid": pid, "kind": g.get("kind")}
                    return _agent_info(k, g, pid, my_host, snap["process_start"])
                return {"role": "unverified", "error": "stale_agent_binding", "pid": pid, "kind": g.get("kind")}
            elif len(hits) > 1:
                return {"role": "unverified", "error": "ambiguous_agent_binding", "pid": pid}
        # 5. Nearest agent boundary: an unbound claude / codex / agy ancestor stops immediately so nested agents
        #    can never skip past themselves to inherit an outer frontdesk or session identity.
        cname = _comm_name(pid, comm).lower()
        if not cname and snapshot is not None:
            snap_hint = snapshot(pid)
            if isinstance(snap_hint, dict) and isinstance(snap_hint.get("comm"), str):
                cname = os.path.basename(snap_hint["comm"].strip()).lower()
        if cname in AGENT_COMMS:
            return {"role": "unverified", "error": "unbound_agent_ancestor", "pid": pid, "kind": cname}
        pid = parent(pid)

    # Environment variables never establish identity on their own; spoofed agent env vars fail closed as "unverified"
    # so callers cannot fall back to interactive TTY handling.
    for kind, env_key in AGENT_ENV.items():
        if env.get(env_key):
            return {"role": "unverified", "error": "unverified_agent_env", "kind": kind}
    return None


def _nonempty_str(val) -> Optional[str]:
    return val if isinstance(val, str) and val.strip() else None


def matching_groups(info: dict, groups: dict) -> list:
    """Local groups matching a verified session identity (no None == None, no PID-only match, no remote groups)."""
    if not isinstance(info, dict) or info.get("role") in ("unverified", "worker", "frontdesk"):
        return []
    info_sid = _nonempty_str(info.get("sessionId"))
    info_pid = info.get("pid")
    if isinstance(info_pid, bool) or not isinstance(info_pid, int) or info_pid <= 1:
        info_pid = None
    info_host = _nonempty_str(info.get("host"))
    info_start = _nonempty_str(info.get("process_start"))
    info_kind = _nonempty_str(info.get("kind")) or "claude"
    if info_kind == "interactive":
        info_kind = "claude"

    matches = []
    for key, g in (groups or {}).items():
        if not isinstance(g, dict) or g.get("remote"):
            continue
        g_kind = _nonempty_str(g.get("kind")) or "claude"
        if g_kind == "interactive":
            g_kind = "claude"
        if info_kind and g_kind != info_kind:
            continue
        g_host = _nonempty_str(g.get("host"))
        g_start = _nonempty_str(g.get("process_start"))
        if info_host and g_host and info_host != g_host:
            continue
        if info_start and g_start and info_start != g_start:
            continue
        g_sid = _nonempty_str(g.get("session_id"))
        sid_match = bool(info_sid and g_sid and info_sid == g_sid)
        pid_match = bool(info_pid and g.get("pid") == info_pid and info_host and g_host == info_host
                         and info_start and g_start == info_start)
        if sid_match or pid_match:
            matches.append((key, g))
    return matches


def names_for(info: dict, groups: dict) -> set:
    """Every name this verified caller may use."""
    if not isinstance(info, dict):
        return set()
    role = info.get("role")
    if role == "unverified":
        return set()
    if role == "worker":
        wname = _nonempty_str(info.get("worker_name") or info.get("name"))
        return {wname} if wname else set()
    if role == "frontdesk":
        return {"frontdesk"}
    names = set()
    if _nonempty_str(info.get("name")):
        names.add(str(info["name"]))
    for key, g in matching_groups(info, groups):
        names.add(g.get("name") or key.split("/", 1)[-1])
    return names
