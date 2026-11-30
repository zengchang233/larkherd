#!/usr/bin/env python3
"""Front desk: download a file the user sent in private chat, to read it here or hand it to a local session.

    fetch_file.py lark-file:om_xxx [lark-file:om_yyy ...]

A file in private chat reaches the front desk as "lark-file:<message id>" (name and type, not downloaded). Run this
only when the content is needed on this machine; a file for a remote session goes there as the reference
(ask.py --file lark-file:…) and the server fetches it from Lark itself, so the bytes never cross this machine.
Only files the user sent; at most 100 MB each (Lark's limit); programs, installers and video are refused.
Saved as router/inbox/<day>/<message id>-1-<safe name> (0600, kept 7 days). Prints one JSON line.
"""
import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import attachments  # noqa: E402
import identity  # noqa: E402
import remote_agent  # noqa: E402


def authorize_caller(caller=None, tty=None) -> None:
    """Require a verified frontdesk/session/worker caller, or interactive TTY when no agent ancestry exists.
    The interactive TTY fallback guards only against non-interactive background misuse, not malicious same-UID code."""
    caller = caller or identity.calling_session  # looked up now, so a patched identity applies
    info = caller()
    if info is not None:
        if info.get("role") == "unverified":
            raise PermissionError("无法核验调用会话身份，拒绝下载附件")
        return
    if not (sys.stdin.isatty() if tty is None else bool(tty)):
        raise PermissionError("找不到调用它的会话；非交互环境禁止直接调用 fetch_file.py")


def fetch(values, resolve=attachments.resolve_ref, download=attachments.download_file):
    out = []
    for value in values:
        try:
            item = download(resolve(value))
        except attachments.Refused as exc:
            return {"ok": False, "ref": value, "reason": str(exc), "text": attachments.reason_text(str(exc))}
        except Exception as exc:
            return {"ok": False, "ref": value, "reason": type(exc).__name__, "text": str(exc)[:200]}
        out.append({"ref": value, "path": item["path"], "name": item["name"],
                    "type": remote_agent.type_label(item["name"]), "size": remote_agent.human_size(item["size"])})
    return {"ok": True, "files": out}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ref", nargs="+", help="lark-file:<消息 id>")
    a = ap.parse_args(argv)
    try:
        authorize_caller()
    except PermissionError as exc:
        print(json.dumps({"ok": False, "reason": "unauthorized", "error": str(exc)}, ensure_ascii=False))
        return 2
    if len(a.ref) > attachments.MAX_ATTACHMENTS:
        print(json.dumps({"ok": False, "reason": "too_many_files"}))
        return 2
    res = fetch(a.ref)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
