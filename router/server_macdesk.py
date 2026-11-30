"""The server end of the Mac front desk's requests (server_link.py on the Mac -> remote_agent server_request ->
`server_bridge.py mac-request`, one process per request, on whichever server node the Mac reached).

The Mac front desk dispatches to and opens sessions on hosts whose groups the server bot owns (clusters.json
groups_by: server). This end checks what it can check itself, then hands the work to the same paths the server front
desk uses, so nothing about a group changes with who asked:
  - ownership: the host's groups are the server's per this node's clusters.json, now;
  - session identity: the target is in the leader's current session list (and its sid matches when the Mac sent one);
  - /input on: a dispatch is announced in the group first (the user's words), then typed only if input is open;
    otherwise refused, never queued (spawned sessions excepted: they wait 30 min for /input on, as on the server);
  - provenance: the request came over the person's own ssh; it is marked 「Mac 前台」 in the group.
Each request waits only for its own outcome (no shared queue, no head-of-line blocking).

Attachments arrive verified (remote_agent.store_files: regular files, sizes and sha256, caps). They go to the target's
~/.lark-inbox: on the server by a local copy (shared /home), outside the server cluster over the gateway node's ssh (filepush), never
back through the Mac. Then the bot tries to post the pictures in the group; refused, it says where they are.
"""
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import attachments  # noqa: E402
import clusters  # noqa: E402
import common  # noqa: E402
import remote_agent as ra  # noqa: E402

SENDER = "Mac 前台"
ASK_WAIT = 90
SESSIONS = HERE / "server_sessions.json"
GROUPS = HERE / "groups.json"
SESSIONS_FRESH = 180


def _sessions():
    data = common.read_json(SESSIONS, {}) or {}
    fresh = isinstance(data.get("at"), (int, float)) and time.time() - data["at"] < SESSIONS_FRESH
    return {r.get("key"): r for r in data.get("sessions") or [] if isinstance(r, dict)}, fresh


def handle(payload: dict, transport=None, send_image=None) -> dict:
    req = payload.get("request") if isinstance(payload, dict) else None
    if not isinstance(req, dict):
        return {"ok": False, "reason": "bad_request"}
    files = payload.get("files") or []
    kind = req.get("kind")
    if kind == "sessions":
        rows, fresh = _sessions()
        import server_bridge
        return {"ok": True, "text": server_bridge.sessions_text(), "sessions": list(rows.values()), "fresh": fresh}
    if kind == "ask":
        return ask(req, files, payload.get("rid") or "x", transport, send_image)
    if kind == "spawn":
        return spawn(req, files)
    if kind == "resume":
        return spawn(req, files, resume=True)
    if kind == "history":
        return history(req)
    return {"ok": False, "reason": "bad_kind"}


def _owned(host) -> bool:
    try:
        return clusters.owner_of(host) == "server"
    except ValueError:
        return False


def ask(req, files, rid, transport=None, send_image=None) -> dict:
    import ask as askmod
    to = str(req.get("to") or "")
    host = to.split("/", 1)[0]
    if "/" not in to or not _owned(host):
        return {"ok": False, "reason": "not_owned_by_server", "host": host}
    rows, fresh = _sessions()
    row = rows.get(to)
    if not fresh:
        return {"ok": False, "reason": "session_list_stale"}
    if row is None:
        return {"ok": False, "reason": "no_such_session",
                "known": sorted(k for k in rows if k.split("/", 1)[0] == host)}
    if req.get("sid") and row.get("sid") and req["sid"] != row["sid"]:
        return {"ok": False, "reason": "session_changed", "sid": row.get("sid")}
    if row.get("group") != "active":
        return {"ok": False, "reason": "no_group", "hint": f"先私信服务器机器人 /group {to}"}
    text = str(req.get("text") or "")
    exit_ = bool(req.get("exit"))
    placed, note = [], ""
    if files and not exit_ and row.get("input"):  # closed input: the dispatch is refused anyway, keep the files here
        placed, why = place(host, files, rid, transport)
        if why:
            return {"ok": False, "reason": "files_not_placed:" + common.redact(str(why))}
        note = "\n\n" + attachments.remote_note_head(placed, "用户") + "\n" + "\n".join(
            ra.attachment_line(e["path"], e.get("kind") or "image", e.get("name"), e.get("size")) for e in placed)
    try:
        path = askmod.submit(SENDER, to, (text + note) if text or note else text, bool(req.get("info")),
                             kind="frontdesk", quote=req.get("quote"), exit=exit_)
    except ValueError as exc:
        return {"ok": False, "reason": f"bad_ask:{common.redact(str(exc))}"}
    outcome = askmod.wait_outcome(path, ASK_WAIT if not exit_ else 60)
    out = {"ok": outcome in ("delivered", "posted", "exited") or outcome is None, "request": path.name,
           "outcome": outcome or "queued (the server bridge has not finished it yet)", "host": host}
    if placed:
        out["files"] = [e["path"] for e in placed]
        if outcome == "delivered":  # posted from this request's own verified copies (outside the server cluster the placed
            local = [dict(e, local=f["path"]) for e, f in zip(placed, files)]  # paths are on the other host)
            out["pictures"] = post_pictures(to, host, local, send_image)
    return out


def place(host, files, rid, transport=None):
    """The verified files of this request -> (entries on the target host, None) or (None, reason)."""
    import filepush
    day = time.strftime("%Y%m%d")
    items = []
    for i, e in enumerate(files, 1):
        kind = e.get("kind") or "image"
        name = filepush.unique_name(f"mac-{rid}", i, e.get("name") or os.path.basename(e["path"]), kind,
                                    ra._ext(e["path"]) if kind == "image" else None)
        items.append({"path": e["path"], "kind": kind, "name": e.get("name"), "as": name})
    if host in clusters.safe_server_nodes():  # the server's own nodes: the same /home on every node
        return place_local(items, day)
    target = clusters.safe_hosts("server").get(host)
    if not target:
        return None, "unknown_host"
    if transport is None:
        import server_relay
        transport = server_relay.Transport(server_relay.ROOT, common.setting("NODE") or "",
                                           list(common.setting("SERVER_NODES") or {}))
    staged = []
    try:  # store_files names them by their published name: rename the staged copies first
        for it in items:
            dst = Path(it["path"]).with_name(it["as"])
            os.link(it["path"], dst)
            staged.append({"path": str(dst), "kind": it["kind"], "name": it["name"]})
        return filepush.push(transport.run, target, staged, label=host, day=day)
    except OSError as exc:
        return None, f"stage_failed:{type(exc).__name__}"
    finally:
        for s in staged:
            try:
                os.unlink(s["path"])
            except OSError:
                pass


def place_local(items, day):
    root = Path.home() / ra.INBOX_DIR
    written, out = [], []
    try:
        ra._private_dir(str(root))
        folder = root / day
        ra._private_dir(str(folder))
        for it in items:
            data = Path(it["path"]).read_bytes()
            dst = folder / it["as"]
            fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            written.append(dst)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            out.append({"path": str(dst), "kind": it["kind"], "name": it.get("name"), "size": len(data)})
    except OSError as exc:
        for w in written:
            try:
                os.unlink(w)
            except OSError:
                pass
        return None, f"file_write_failed:{type(exc).__name__}"
    return out, None


def _chat_of(key):
    g = (common.read_json(GROUPS, {}) or {}).get("groups", {}).get(key) or {}
    return g.get("chat_id") if g.get("status") == "active" else None


def post_pictures(key, host, placed, send_image=None) -> dict:
    """Try to show the pictures in the group as the bot (an image upload); refused, say where they are."""
    images = [e for e in placed if (e.get("kind") or "image") == "image"]
    if not images:
        return {"posted": 0}
    chat = _chat_of(key)
    if not chat:
        return {"posted": 0, "reason": "no_chat"}
    send_image = send_image or _send_image
    posted, errors = 0, []
    for e in images:
        ok, why = send_image(chat, e.get("local") or e["path"])
        if ok:
            posted += 1
        else:
            errors.append(why)
            break  # the same refusal for the rest
    if posted < len(images):
        common.send(f"📎 附 {len(images)} 张图（已存到 {host}）", chat_id=chat)
    return {"posted": posted, "of": len(images), "error": errors[0] if errors else None}


def _send_image(chat, path):
    """Upload one picture to the group as the bot (lark-cli takes only cwd-relative paths)."""
    p = Path(path)
    if not p.is_file():
        return False, "not_on_this_node"
    try:
        res = subprocess.run([common.CLI, "--profile", common.PROFILE, "im", "+messages-send", "--as", "bot",
                              "--chat-id", chat, "--image", p.name], cwd=str(p.parent), capture_output=True,
                             text=True, timeout=60, env=common.lark_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, type(exc).__name__
    if res.returncode == 0:
        return True, None
    err = common.redact((res.stderr or res.stdout or "").strip())
    m = re.search(r"(im:resource[\w:.]*|im:message[\w:.]*|\b99991672\b|\b230\d{3}\b|permission[^\n]{0,80})", err)
    return False, (m.group(1) if m else err[-200:])


def _text(req, key):
    v = req.get(key)
    return str(v) if isinstance(v, (str, int)) and str(v) else None


def spawn(req, files, resume=False) -> dict:
    """A new session (or, resume=True, a closed one taken up again) on a host the server bot owns. Run here, in
    this request's own process: a child spawn_session.py would find no front desk or session above it and refuse
    (identity.calling_session); this request's provenance is the person's own ssh (remote_agent server_request)."""
    import spawn_session as ss
    host = str(req.get("host") or "")
    if not _owned(host):
        return {"ok": False, "reason": "not_owned_by_server", "host": host}
    if files:
        return {"ok": False, "reason": "spawn_takes_no_files", "hint": "开好以后再派一条带图的活"}
    try:
        if resume:
            out = ss.resume(_text(req, "resume"), title=_text(req, "title"), task=_text(req, "task"),
                            quote=_text(req, "quote"), model=_text(req, "model"), effort=_text(req, "effort"),
                            host=host)
        else:
            out = ss.spawn(_text(req, "title") or "", _text(req, "task") or "", _text(req, "name"),
                           _text(req, "cwd"), quote=_text(req, "quote"), model=_text(req, "model"),
                           effort=_text(req, "effort"), kind=_text(req, "agent") or "claude", host=host)
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        out = {"ok": False, "reason": "resume_refused" if resume else "spawn_failed",
               "err": common.redact(str(exc) or type(exc).__name__)[-300:]}
        if resume:
            out["resumed"] = False
    return out


def history(req) -> dict:
    """The closed sessions of a host the server bot owns that can be taken up again (read only)."""
    import spawn_session as ss
    host = str(req.get("host") or "")
    if not _owned(host):
        return {"ok": False, "reason": "not_owned_by_server", "host": host}
    try:
        limit = int(req.get("limit") or ss.HISTORY_LIMIT)
    except (TypeError, ValueError):
        limit = ss.HISTORY_LIMIT
    return {"ok": True, "host": host, "sessions": ss.history(host, _text(req, "query"), limit)}
