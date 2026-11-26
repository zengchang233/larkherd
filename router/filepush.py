"""Hand pictures and files to a remote host on ssh stdin (remote_agent.store_files), checked by size and sha256.

Used where the host cannot fetch them from Lark itself:
  - the server bot's hosts outside the server cluster: the bot's credentials stay on the server, the Mac bot is not in
    the bot's groups, so the server fetches from Lark and pushes the bytes through its gateway node's ssh (never via
    the Mac);
  - the Mac front desk's dispatches: the user's DM attachments sit in the chat with the Mac bot, which the new bot cannot read,
    so the Mac sends its local copies to the server bridge (server_link.py), which stores or pushes them on.
"""
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

import remote
import remote_agent as ra

MAX_FILES = ra.MAX_FILES
CAP = ra.FILE_CAP  # 10 MB for every file handed over on stdin, pictures and documents alike


def spec_of(path, kind, shown=None, name=None) -> dict:
    """{name, size, sha256, kind, shown} of a local regular file (raises ValueError when it is not one we may send)."""
    p = Path(path)
    st = os.lstat(p)
    import stat
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("not_a_regular_file")
    if st.st_size <= 0 or st.st_size > CAP:
        raise ValueError("file_too_large" if st.st_size else "empty_file")
    data = p.read_bytes()
    return {"name": ra.safe_name(name or p.name), "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "kind": kind, "shown": shown}, data


def push(run, target, items, *, label=None, day=None, timeout=None):
    """items: [{"path", "kind", "name" (shown name or None)}] local files. -> (entries on the host, None) or
    (None, reason). entries: {"path", "kind", "name", "size"} as remote_agent.stored_attachments wants them."""
    if not items or len(items) > MAX_FILES:
        return None, "too_many_files"
    specs, blobs = [], []
    try:
        for it in items:
            spec, data = spec_of(it["path"], it.get("kind") or "image", it.get("name"))
            specs.append(spec)
            blobs.append(data)
    except (OSError, ValueError) as exc:
        return None, f"bad_local_file:{exc}"
    if len({s["name"] for s in specs}) != len(specs):
        return None, "duplicate_names"
    hello = {"op": "hello", "mode": "store_files", "day": day or time.strftime("%Y%m%d"), "files": specs}
    if label:
        hello["label"] = label
    body = remote.payload() + (json.dumps(hello, ensure_ascii=False) + "\n").encode() + b"".join(blobs)
    total = sum(s["size"] for s in specs)
    try:
        res = run(remote.command(target), input=body, capture_output=True,
                  timeout=timeout or 60 + total // (512 * 1024), start_new_session=remote.SSH_OWN_SESSION)
    except subprocess.TimeoutExpired:
        return None, "push_timeout"
    for raw in (res.stdout or b"").decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("ev") == "result":
            return (ev.get("entries"), None) if ev.get("ok") else (None, str(ev.get("reason") or "push_failed"))
    kind, line = remote.classify(res.returncode, (res.stderr or b"").decode("utf-8", "replace"))
    return None, f"gate:{kind}" if kind else "push_no_result"


def unique_name(prefix, index, original, kind, ext=None) -> str:
    """The name on the host: <prefix>-<n>.<ext> for a picture, <prefix>-<n>-<safe original> for a file."""
    prefix = re.sub(r"[^A-Za-z0-9_-]", "_", str(prefix))[:80].lstrip("-_") or "f"
    if kind == "image":
        return f"{prefix}-{index}.{ext or ra._ext(original) or 'png'}"
    return f"{prefix}-{index}-{ra.safe_name(original)}"
