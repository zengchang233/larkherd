#!/usr/bin/env python3
"""Report to the user from any Claude Code session, as the bot, prefixed with the session's name.

  notify.py --from proj-a "结论……"        (text from the argument)
  notify.py --from proj-a --file reply.md  (text from a file)
  notify.py --from proj-a --progress "已下载一半"   (mid-turn progress: a grey record line in the group)
  notify.py --from proj-a "需要你：……"               (the user must decide or act: red card, @ the user)

If the calling session has its own Lark group (second layer), the message goes into that group; otherwise it is a
private message to the user. Long text is split, every chunk has a fixed idempotency key, and chunks
that hit a network error or 429 wait in outbox.json for the bridge to resend.
"""
import argparse
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import identity  # noqa: E402


def target_group(sender: str):
    groups = common.read_json(HERE / "groups.json", {}).get("groups", {})
    active = {k: g for k, g in groups.items() if g.get("status") == "active" and g.get("chat_id")}
    info = identity.calling_session()
    if info:
        for g in active.values():
            if g.get("session_id") == info.get("sessionId") or (info.get("pid") and g.get("pid") == info["pid"]):
                return g["chat_id"]
    hits = [g["chat_id"] for g in active.values() if g.get("name") == sender]
    return hits[0] if len(hits) == 1 else None


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="sender", required=True, help="your session name, e.g. proj-a")
    ap.add_argument("--file")
    ap.add_argument("--dm", action="store_true", help="always send as a private message")
    ap.add_argument("--progress", action="store_true",
                    help="中途进度：群里显示成灰色「记录」小字，连着的几条合成一条")
    ap.add_argument("text", nargs="?")
    a = ap.parse_args()
    text = Path(a.file).read_text(encoding="utf-8") if a.file else (a.text or sys.stdin.read())
    chat = None if a.dm else target_group(a.sender)
    if chat:  # the group shows what it is for: 需要你：… -> 🔴 + @, --progress -> ⚪, otherwise 🟢 (levels.py)
        import cards
        import levels
        level = levels.ACTION if levels.needs_user(text) else levels.RECORD if a.progress else levels.RESULT
        poster = levels.Poster(common.send, common.send_card, cards.patch, owner=common.USER_OPEN_ID)
        landed = poster.post(chat, level, text.strip(), session=a.sender)
        if landed:
            levels.note_sent(chat, text.strip(), level)
    else:
        landed = common.send(f"【{a.sender}】\n{text.strip()}", chat_id=chat)
    queued = common.outbox_size()
    ok = bool(landed)
    with open(HERE / "notify.log", "a", encoding="utf-8") as f:
        f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] from {a.sender} to {'group' if chat else 'dm'}: "
                f"{'sent' if ok else 'FAILED'} ({len(text)} chars, outbox {queued})\n")
    print(("sent to group" if chat else "sent") if ok else ("queued" if queued else "failed"))
    sys.exit(0 if ok or queued else 1)


if __name__ == "__main__":
    main()
