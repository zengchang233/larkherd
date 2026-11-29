#!/usr/bin/env python3
"""Test hook: feed the bridge group events shaped like the ones lark-cli consume delivers, for tests that would
otherwise need the owner to type in Lark (a bot cannot @ itself; slash commands only count from the owner).

The events enter at the same place real ones do (the bridge's group work queue), go through accept(mid) deduplication,
and every rule still applies. Two prerequisites are required for consumption:
  1. The bridge must be started with config.ENABLE_TEST_INJECTION = True (default False in production).
  2. router/inject/enabled.json must exist with an "until" no more than 4 hours ahead.
Running `inject.py enable` only opens the time window; it cannot enable polling in a production bridge.
Every injected event is logged in bridge.log as "injected test event". Nothing here can reach the front desk.
"""
import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import config  # noqa: E402

INJECT_DIR = HERE / "inject"
ENABLED = INJECT_DIR / "enabled.json"
MAX_WINDOW = 4 * 3600


def enabled(now=None) -> bool:
    now = time.time() if now is None else now
    try:
        if ENABLED.is_symlink():
            return False
    except OSError:
        return False
    data = common.read_json(ENABLED, None)
    if not isinstance(data, dict):
        return False
    until = data.get("until")
    if isinstance(until, bool) or not isinstance(until, (int, float)):
        return False
    return now < until <= now + MAX_WINDOW


def pending(now=None):
    """Injected events waiting for the bridge (oldest first); each file is moved to done/ as it is taken."""
    if not INJECT_DIR.is_dir() or not enabled(now):
        return []
    out = []
    done = INJECT_DIR / "done"
    for path in sorted(INJECT_DIR.glob("*.event.json")):
        ev = common.read_json(path, None)
        done.mkdir(exist_ok=True)
        path.rename(done / path.name)
        if (isinstance(ev, dict) and ev.get("chat_type") == "group" and str(ev.get("message_id", "")).startswith("om_")
                and ev.get("chat_id")):
            ev["injected"] = True
            out.append(ev)
    return out


def build(group: str, text: str = "", mtype: str = "text", mid: str = None, at: bool = True, sender: str = None):
    data = common.read_json(HERE / "groups.json", {})
    g = (data.get("groups") or {}).get(group)
    if not g or g.get("status") != "active":
        raise SystemExit(f"no active group {group}")
    bot = data.get("bot_open_id")
    mentions = [{"id": bot, "key": "@_user_1", "name": config.LARK_PROFILE}] if at else []
    content = (f"@{config.LARK_PROFILE} " if at else "") + text
    return {"chat_id": g["chat_id"], "chat_type": "group", "message_id": mid or f"om_inject_{uuid.uuid4().hex[:16]}",
            "message_type": mtype, "content": content if mtype not in ("image", "file", "media") else "",
            "mentions": mentions if mtype not in ("image", "file", "media") else [],
            "sender_id": sender or config.USER_OPEN_ID or common.load_server_owner(sync=True), "sender_type": "user",
            "create_time": str(int(time.time() * 1000))}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    en = sub.add_parser("enable")
    en.add_argument("--hours", type=float, default=2)
    sub.add_parser("disable")
    sd = sub.add_parser("send")
    sd.add_argument("--group", required=True)
    sd.add_argument("--text", default="")
    sd.add_argument("--type", default="text", choices=["text", "post", "image", "file", "media"])
    sd.add_argument("--mid")
    sd.add_argument("--no-at", action="store_true")
    sd.add_argument("--sender", help="默认群主；测「只认群主」时可填别人的 open_id")
    a = ap.parse_args(argv)
    INJECT_DIR.mkdir(exist_ok=True)
    if a.cmd == "enable":
        until = time.time() + min(a.hours * 3600, MAX_WINDOW)
        common.write_json(ENABLED, {"until": until})
        print(json.dumps({"ok": True, "until": time.strftime("%H:%M", time.localtime(until))}))
        return 0
    if a.cmd == "disable":
        ENABLED.unlink(missing_ok=True)
        print(json.dumps({"ok": True}))
        return 0
    if not enabled():
        print(json.dumps({"ok": False, "error": "inject is off: run enable first"}))
        return 2
    ev = build(a.group, a.text, a.type, a.mid, not a.no_at, a.sender)
    path = INJECT_DIR / f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}.event.json"
    common.write_json(path, ev)
    for _ in range(30):
        if not path.exists():
            print(json.dumps({"ok": True, "message_id": ev["message_id"]}))
            return 0
        time.sleep(0.5)
    print(json.dumps({"ok": False, "error": "bridge did not pick it up in 15 s"}))
    return 1


if __name__ == "__main__":
    sys.exit(main())
