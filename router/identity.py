"""Which session is calling this script? (ask.py --from / workdoc.py --session must be our own name.)

Walk the process tree upward from the caller; the first ancestor with ~/.claude/sessions/<pid>.json is the session.
Names come from that file (`name`, set by `claude -n` / /rename) or, failing that, from the bridge's own registry of
herdr bindings (groups.json `pid` -> key). Message bodies cannot claim an identity; only the process tree counts.

Codex and agy sessions (also) have no session file: an ancestor that is the very process the bridge bound
to a codex / agy group (groups.json `pid`, checked against herdr) is that session. Codex may run commands in a shared
app-server daemon outside the TUI's process tree (remote_agent.py, "Codex and agy sessions"); then a codex process
among the ancestors plus the CODEX_THREAD_ID it exports must name an active codex group.

The agy front desk (frontdesk_engine.py) has neither: while its turn runs, the bridge writes the `agy -p`
process id to frontdesk.process.json, and an ancestor with that pid (and agy's own name) is the front desk, in the
front desk's working directory. agy runs tool commands as its direct children (checked ), so the walk finds it.
"""
import json
import os
import socket
import subprocess
from pathlib import Path
from typing import Callable, Optional

import transcript

GROUPS = Path(__file__).resolve().parent / "groups.json"
AGENT_ENV = {"codex": "CODEX_THREAD_ID", "agy": "ANTIGRAVITY_CONVERSATION_ID"}
FRONTDESK_RECORD = Path(__file__).resolve().parent / "frontdesk.process.json"  # written by bridge.py for agy turns


def _frontdesk_at(pid: int, record: Path, comm: Callable) -> Optional[dict]:
    try:
        rec = json.loads(Path(record).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict) or rec.get("pid") != pid or not rec.get("cwd"):
        return None
    if rec.get("host") and rec["host"] != socket.gethostname():  # the server's shared folder: another node's pid
        return None
    if comm(pid) != os.path.basename(str(rec.get("comm") or "agy")):  # a stale record whose pid was reused
        return None
    return {"name": "frontdesk", "cwd": rec["cwd"], "pid": pid, "kind": rec.get("kind") or "agy",
            "sessionId": rec.get("session")}


def parent_of(pid: int) -> Optional[int]:
    try:
        out = subprocess.run(["/bin/ps", "-o", "ppid=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5).stdout.strip()
        return int(out) if out else None
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return None


def comm_of(pid: int) -> str:
    try:
        out = subprocess.run(["/bin/ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True,
                             timeout=5).stdout.strip()
        return os.path.basename(out)
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _agent_groups(groups_path: Path) -> list:
    try:
        groups = json.loads(Path(groups_path).read_text()).get("groups", {})
    except (OSError, ValueError, AttributeError):
        return []
    return [(k, g) for k, g in groups.items() if isinstance(g, dict) and g.get("kind") in AGENT_ENV
            and g.get("status") in ("active", "paused", "pending") and not g.get("remote")]


def _agent_info(key, g, pid):
    return {"name": g.get("name") or key.split("/", 1)[-1], "sessionId": g.get("session_id"), "pid": pid,
            "kind": g.get("kind")}


def calling_session(start: Optional[int] = None, parent: Callable = parent_of,
                    sessions_root: Path = transcript.SESSIONS, groups_path: Path = None,
                    comm: Callable = comm_of, env: dict = None, frontdesk_record: Path = None) -> Optional[dict]:
    pid = start or os.getppid()
    seen = set()
    agents = _agent_groups(groups_path or GROUPS)
    kinds = set()
    while pid and pid > 1 and pid not in seen:
        seen.add(pid)
        info = transcript.session_file(pid, sessions_root)
        if info:
            info = dict(info, pid=pid)
            return info
        desk = _frontdesk_at(pid, frontdesk_record or FRONTDESK_RECORD, comm)
        if desk:
            return desk
        if agents:
            hit = next(((k, g) for k, g in agents if g.get("pid") == pid), None)
            if hit:
                return _agent_info(hit[0], hit[1], pid)
            name = comm(pid)
            if name in AGENT_ENV:
                kinds.add(name)
        pid = parent(pid)
    env = os.environ if env is None else env
    for kind in kinds:  # e.g. the codex app-server daemon: its thread id must name one active group of that kind
        sid = env.get(AGENT_ENV[kind])
        hits = [(k, g) for k, g in agents if g.get("kind") == kind and sid and g.get("session_id") == sid]
        if len(hits) == 1:
            return _agent_info(hits[0][0], hits[0][1], hits[0][1].get("pid"))
    return None


def names_for(info: dict, groups: dict) -> set:
    """Every name this session may use: its own session name plus the bridge's binding names for its pid/session."""
    names = set()
    if info.get("name"):
        names.add(str(info["name"]))
    for key, g in (groups or {}).items():
        if g.get("session_id") == info.get("sessionId") or (g.get("pid") and g.get("pid") == info.get("pid")):
            names.add(g.get("name") or key.split("/", 1)[-1])
    return names
