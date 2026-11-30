"""Mac side of the hand-over to the server bridge.

The server bot owns the groups of every cluster with groups_by: server (clusters.json). The Mac front desk still
dispatches to those sessions and opens new ones there: each request goes over one ssh (the user's ssh config, the constant
agent command; the server nodes from clusters.entry_targets(), the gateway node first) to the server bridge, which
does the work exactly as for its own front desk. Attachments of the user's DM to the Mac bot travel with the request (the
new bot cannot read that chat): local copies only, the usual caps, checked by sha256 on arrival.

  request({"kind": "ask", "to": "host-b/x", "text": ..., "quote": ..., "info": False, "exit": False}, files=[...])
  request({"kind": "spawn", "host": "host-a", "agent": "codex", "title": ..., "task": ..., "quote": ...})
  request({"kind": "sessions"})
  request({"kind": "history", "host": "host-a", "query": ..., "limit": 20})      closed sessions that can be resumed
  request({"kind": "resume", "host": "host-a", "resume": <session id or old name>, "title": ..., "task": ...})
"""
import json
import subprocess
import uuid
from pathlib import Path

import clusters
import common
import filepush
import remote

TIMEOUT = {"ask": 120, "spawn": 300, "resume": 300, "sessions": 60, "history": 60}
# Only explicitly read-only requests may fail over across nodes after an uncertain transport outcome;
# write operations (ask / spawn / resume / unknown) return explicit delivery_unknown without retrying.
READ_ONLY_KINDS = frozenset({"sessions", "history"})
IDEMPOTENT_KINDS = READ_ONLY_KINDS


def owned_by_server(target: str) -> bool:
    """`host-b/name` or `host-b`: is its host's group owned by the server bot?"""
    label = str(target or "").split("/", 1)[0]
    try:
        return bool(label) and clusters.owner_of(label) == "server"
    except ValueError:
        return False


def request(req: dict, files=(), run=subprocess.run, targets=None) -> dict:
    """-> the server bridge's answer ({"ok", ...}); on the way: {"ok": False, "reason", "line"?}.
    Only read-only kinds (READ_ONLY_KINDS) may fail over across nodes after an uncertain transport outcome;
    non-idempotent writes (ask, spawn, unknown) return explicit delivery_unknown without retrying another node."""
    targets = list(targets or clusters.safe_entry_targets())  # none without a usable clusters.json
    if not targets:
        return {"ok": False, "reason": "no_server_entry"}
    specs, blobs = [], []
    try:
        for f in files or ():
            spec, data = filepush.spec_of(f["path"], f.get("kind") or "image", f.get("name"))
            specs.append(spec)
            blobs.append(data)
    except (OSError, ValueError) as exc:
        return {"ok": False, "reason": f"bad_local_file:{exc}"}
    if len(specs) > filepush.MAX_FILES or len({s["name"] for s in specs}) != len(specs):
        return {"ok": False, "reason": "too_many_files"}
    req_kind = str((req or {}).get("kind") or "")
    is_read_only = req_kind in READ_ONLY_KINDS
    hello = {"op": "hello", "mode": "server_request", "rid": uuid.uuid4().hex[:12], "request": req, "files": specs}
    body = remote.payload() + (json.dumps(hello, ensure_ascii=False) + "\n").encode() + b"".join(blobs)
    last = {"ok": False, "reason": "unreachable", "delivery_unknown": False}
    for target in targets:
        try:
            res = run(remote.command(target), input=body, capture_output=True,
                      timeout=TIMEOUT.get(req_kind, 120) + sum(s["size"] for s in specs) // (256 * 1024),
                      start_new_session=remote.SSH_OWN_SESSION)
        except subprocess.TimeoutExpired:
            if not is_read_only:
                return {
                    "ok": False,
                    "reason": "timeout",
                    "delivery_unknown": True,
                    "via": target,
                    "line": "送达未知（delivery unknown）：请求超时，无法确认远端是否已执行，未自动切换到其他节点重试。",
                }
            last = {"ok": False, "reason": "timeout", "delivery_unknown": False, "via": target}
            continue
        except OSError as exc:
            err_line = common.redact(str(exc))[:200]
            out = {"ok": False, "reason": "start_failed", "delivery_unknown": False, "via": target, "line": err_line}
            if not is_read_only:
                return out
            last = out
            continue
        for raw in (res.stdout or b"").decode("utf-8", "replace").splitlines():
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("ev") == "result":
                ev.pop("ev", None)
                ev["via"] = target
                return ev
        kind, line = remote.classify(res.returncode, (res.stderr or b"").decode("utf-8", "replace"))
        if kind:  # approvals are the person's and per person, not per node: trying the next node changes nothing
            return {"ok": False, "reason": f"gate:{kind}", "delivery_unknown": False,
                    "line": common.redact(line)[:300], "via": target}
        safe_line = common.redact(line)[:200]
        if not is_read_only:
            detail = f"（{safe_line}）" if safe_line else ""
            return {
                "ok": False,
                "reason": "no_result",
                "delivery_unknown": True,
                "via": target,
                "line": f"送达未知（delivery unknown）：未收到执行结果，无法确认远端是否已执行，未自动切换到其他节点重试。{detail}",
            }
        last = {"ok": False, "reason": "no_result", "delivery_unknown": False, "line": safe_line, "via": target}
    return last


def local_files(values) -> list:
    """The front desk's --file values (router/inbox paths or lark-file: references, downloaded now) as
    [{"path", "kind", "name"}] for request()."""
    import attachments
    out = []
    for item in attachments.local_items(list(values or ())):
        path = item.get("path") if isinstance(item, dict) else str(item)
        name = item.get("name") if isinstance(item, dict) else None
        kind = attachments._kind(item if isinstance(item, dict) and item.get("kind") else path)
        out.append({"path": path, "kind": kind, "name": name or (None if kind == "image" else Path(path).name)})
    return out
