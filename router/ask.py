#!/usr/bin/env python3
"""Hand a task (or a notice) from one session to another session's group.

  ask.py --from A --to B "任务"          post 【来自 A】… in B's group and type it into B's terminal
  ask.py --from A --to B --info "通知"   only post it in B's group
  ask.py --frontdesk --to B --quote "用户原话" "派活说明"
                                        front desk only: post the user's own words (plus a short note) in B's
                                        group and type the words + the full note into B's terminal
  ask.py --frontdesk --exit --to B --quote "用户原话"
                                        front desk only: close session B at the user's request (same steps as
                                        /exit in B's group: Esc if busy, /exit, dissolve the group); nothing is typed
                                        into B as a task, and the group is told the user asked for it

The bot cannot @ itself, so this goes through a local directory the bridge watches (asks/). --from must be your own
session name: the script walks the process tree to the calling session and refuses a mismatch (interactive TTY fallback
for --from guards only against non-interactive background misuse, not OS authentication against same-UID code).
--frontdesk and --exit require an active frontdesk process record verified in the caller's ancestry and are never
auto-allowed without a verified frontdesk identity (even with a TTY).
Waits up to --wait seconds for the bridge to report delivered / posted / failed.
"""
import argparse
import json
import sys
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import attachments  # noqa: E402
import common  # noqa: E402
import identity  # noqa: E402

ASKS = HERE / "asks"


FRONTDESK = "Lark 前台"


def submit(sender, target, text, info=False, kind="ask", asks_dir=None, clock=time.time, quote=None,
           images=None, exit=False, hold=False) -> Path:
    asks_dir = Path(asks_dir or ASKS)
    asks_dir.mkdir(exist_ok=True)
    rid = f"{int(clock() * 1000)}-{uuid.uuid4().hex[:8]}"
    path = asks_dir / f"{rid}.json"
    req = {"id": rid, "from": sender, "to": target, "text": text, "info": bool(info), "kind": kind,
           "created": int(clock())}
    if quote and quote.strip():
        req["quote"] = quote.strip()
    if hold:  # a remote session spawn_session.py just opened: wait (30 min) for the owner's /input on, then type it
        req["hold_for_input"] = True
    if exit:
        if kind != "frontdesk":
            raise ValueError("--exit 只能由前台用（--frontdesk --exit）")
        req["exit"] = True
    if images:
        refs_ok = kind == "frontdesk"  # lark-file: references come only from private chat, i.e. the front desk
        bad = [i for i in images if not (attachments.in_inbox(i) or (refs_ok and attachments.is_ref(i)))]
        if bad or len(images) > attachments.MAX_ATTACHMENTS:
            raise ValueError(f"--file 只收桥下载到 {attachments.INBOX} 里的图片和文件，以及前台私信里收到的 "
                             f"lark-file: 引用，最多 {attachments.MAX_ATTACHMENTS} 个：{bad or images}")
        req["images"] = [i if attachments.is_ref(i) else str(Path(i).resolve()) for i in images]
    common.write_json(path, req)
    return path


def to_server(target: str) -> bool:
    """On the Mac: the target's host has its groups with the server bot (clusters.json groups_by: server)."""
    try:
        import server_link
        return server_link.owned_by_server(target)
    except ImportError:
        return False


def forward(a, request=None) -> int:
    """The Mac front desk's dispatch to a server-owned host: handed to the server bridge (server_link), which
    announces it in the group (the user's words first) and types it only when the group's input is open. Attachments
    go along (local copies; lark-file: references are downloaded here first: the server bot cannot read the Mac bot's
    chat)."""
    import server_link
    bad = [i for i in a.image or () if not (attachments.in_inbox(i) or attachments.is_ref(i))]
    if bad or len(a.image or ()) > attachments.MAX_ATTACHMENTS:  # the same rule as submit(): the bridge's own copies
        print(json.dumps({"ok": False, "error": f"--file 只收 {attachments.INBOX} 里的图片和文件，以及 lark-file: 引用，"
                                                f"最多 {attachments.MAX_ATTACHMENTS} 个：{bad or a.image}"},
                         ensure_ascii=False))
        return 2
    try:
        files = server_link.local_files(a.image) if a.image else []
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"附件没取到：{type(exc).__name__} {exc}"[:300]}, ensure_ascii=False))
        return 1
    out = (request or server_link.request)({"kind": "ask", "to": a.to, "text": a.text, "quote": a.quote,
                                            "info": bool(a.info), "exit": bool(a.exit)}, files=files)
    out["via_server"] = True
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok") else 1


def is_frontdesk(info: dict, *, record_path: Path = None, comm=None, snapshot=None, host: str = None) -> bool:
    """True only when `info` came from a verified active frontdesk process record matching the live process."""
    if not isinstance(info, dict) or info.get("role") != "frontdesk":
        return False
    token = info.get("record_token")
    pid = info.get("pid")
    if not isinstance(token, tuple) or len(token) != 4 or isinstance(pid, bool) or not isinstance(pid, int):
        return False
    live = identity._frontdesk_at(pid, record_path or identity.FRONTDESK_RECORD,
                                  comm or identity.comm_of, snapshot=snapshot, host=host)
    return bool(live and live.get("record_token") == token)


def wait_outcome(path: Path, seconds: float, sleep=time.sleep):
    done = path.parent / "done" / path.name
    deadline = time.time() + seconds
    while time.time() < deadline:
        if done.exists():
            return common.read_json(done, {}).get("outcome")
        sleep(1)
    return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="sender")
    ap.add_argument("--to", required=True)
    ap.add_argument("--info", action="store_true")
    ap.add_argument("--frontdesk", action="store_true", help="前台派活：群里先贴用户原话")
    ap.add_argument("--quote", help="用户原话（原文，不要改写）；配合 --frontdesk")
    ap.add_argument("--file", "--image", dest="image", action="append", default=[],
                    help="附件（可多次，最多 9 个）：桥下载到 router/inbox 里的图片或文件，或前台私信里收到的 "
                         "lark-file:<消息 id>。远端会话由服务器自己从飞书取到它的 ~/.lark-inbox/，不经过本机；"
                         "本机会话拿到本机路径（lark-file: 会先下载）")
    ap.add_argument("--exit", action="store_true",
                    help="前台专用：用户要求关闭会话 --to。照群里 /exit 的流程退出并解散群，不往会话里打任何任务；"
                         "--quote 填用户原话，会贴在群里")
    ap.add_argument("--wait", type=float, default=20)
    ap.add_argument("text", nargs="?", default="")
    a = ap.parse_args(argv)
    if not a.frontdesk and not a.sender:
        ap.error("--from 必填（前台派活用 --frontdesk）")
    if a.exit and (not a.frontdesk or a.info or a.image):
        ap.error("--exit 只配 --frontdesk、--to、--quote")
    if not a.exit and not a.text.strip():
        ap.error("缺少要派的内容")
    if a.exit:
        a.wait = max(a.wait, 40)  # Esc, /exit and up to 20 s for the process to go
    info = identity.calling_session()
    if a.frontdesk:
        if not is_frontdesk(info):
            print(json.dumps({"ok": False, "error": "--frontdesk 只能由活跃的 Lark 前台进程调用"}, ensure_ascii=False))
            return 2
    elif info is not None:
        if info.get("role") == "unverified":
            print(json.dumps({"ok": False, "error": "无法核验调用会话身份（拒绝未绑定的会话或环境变量伪造）"},
                             ensure_ascii=False))
            return 2
        names = identity.names_for(info, common.read_json(HERE / "groups.json", {}).get("groups", {}))
        if a.sender not in names:
            print(json.dumps({"ok": False, "error": "--from 只能写自己的会话名",
                              "you_are": sorted(names)}, ensure_ascii=False))
            return 2
    elif not sys.stdin.isatty():
        # Interactive TTY fallback guards only against non-interactive background misuse, not malicious same-UID code.
        print(json.dumps({"ok": False, "error": "找不到调用它的会话"}, ensure_ascii=False))
        return 2
    if a.frontdesk and not common.setting("SERVER_NODES") and to_server(a.to):
        return forward(a)
    try:
        if a.frontdesk:
            path = submit(FRONTDESK, a.to, a.text, a.info, kind="frontdesk", quote=a.quote, images=a.image,
                          exit=a.exit)
        else:
            path = submit(a.sender, a.to, a.text, a.info, quote=a.quote, images=a.image)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    outcome = wait_outcome(path, a.wait) if a.wait > 0 else None
    print(json.dumps({"ok": outcome in ("delivered", "posted", "exited") or outcome is None, "request": path.name,
                      "outcome": outcome or "queued (bridge has not picked it up yet)"}, ensure_ascii=False))
    return 0 if outcome in ("delivered", "posted", "exited", None) else 1


if __name__ == "__main__":
    sys.exit(main())
