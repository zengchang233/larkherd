#!/usr/bin/env python3
"""Report to the user from a verified session or background worker, as the bot, prefixed with its name.

  notify.py --from proj-a "结论……"                         (text from argument or stdin)
  notify.py --from proj-a --file reply.md                  (relative to router/notify-files/, <= 1 MiB, no symlinks)
  notify.py --from proj-a --progress "已下载一半"           (mid-turn progress: a grey record line in the group)
  notify.py --from proj-a "需要你：……"                      (the user must decide or act: red card, @ the user)

Caller identity is verified via identity.calling_session() before reading files/stdin or sending anything:
- Sessions may only send under their own verified session name; background workers (spawn_worker.py) may only send
  under their registered worker name (including the detached wrapper's post-exit completion report via stdin).
- When no session or agent ancestor exists, an interactive TTY is allowed for manual troubleshooting (guards only
  against non-interactive background misuse, not OS authentication against malicious same-UID code).
"""
import argparse
import inspect
import json
import os
import stat
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import identity  # noqa: E402

NOTIFY_FILES_DIR = HERE / "notify-files"
MAX_NOTIFY_FILE_BYTES = 1_048_576  # 1 MiB inclusive


def _sensitive_roots() -> list:
    roots = []
    for item in list(common.setting("REDACT_FILES") or []) + [
        common.setting("ASR_KEY_FILE"),
        common.setting("LARK_CONFIG_DIR"),
    ]:
        if item:
            try:
                roots.append(os.path.realpath(str(Path(item).expanduser())))
            except OSError:
                pass
    return roots


def _is_sensitive_path(candidate_real: str) -> bool:
    for root in _sensitive_roots():
        if candidate_real == root or candidate_real.startswith(root + os.sep):
            return True
    return False


def read_notify_file(raw_path: str, *, root: Path = None, max_bytes: int = MAX_NOTIFY_FILE_BYTES) -> str:
    """Safely read a regular UTF-8 file strictly inside `notify-files/` using dir_fd + O_NOFOLLOW + fstat."""
    if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
        raise ValueError("invalid_file_path")
    base = Path(root or NOTIFY_FILES_DIR)
    p = Path(raw_path)
    if p.is_absolute():
        # Must lie lexically beneath `base` without using resolve() to traverse symlinks
        try:
            rel = p.relative_to(base)
        except ValueError:
            raise ValueError("file_outside_notify_dir")
    else:
        rel = p
    parts = rel.parts
    if not parts or any(part in ("", ".", "..") or part.startswith(".") or "/" in part or "\\" in part
                        for part in parts):
        raise ValueError("file_outside_notify_dir")

    # Open the root directory without following symlinks and verify ownership
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        cur_fd = os.open(str(base), dir_flags)
    except OSError:
        raise ValueError("notify_dir_unavailable")
    try:
        root_st = os.fstat(cur_fd)
        if not stat.S_ISDIR(root_st.st_mode) or root_st.st_uid != os.getuid():
            raise ValueError("notify_dir_unsafe")
        base_real = os.path.realpath(str(base))
        candidate_real = os.path.join(base_real, *parts)
        if _is_sensitive_path(candidate_real):
            raise ValueError("sensitive_file_refused")
        for seg in parts[:-1]:
            try:
                nxt_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError:
                raise ValueError("symlink_or_invalid_dir")
            os.close(cur_fd)
            cur_fd = nxt_fd
            st = os.fstat(cur_fd)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                raise ValueError("notify_dir_unsafe")
        leaf_flags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                      | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
        try:
            file_fd = os.open(parts[-1], leaf_flags, dir_fd=cur_fd)
        except OSError:
            raise ValueError("symlink_or_unreadable_file")
    finally:
        os.close(cur_fd)

    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("not_a_regular_file")
        if st.st_uid != os.getuid():
            raise ValueError("file_not_owned_by_user")
        if st.st_nlink != 1:
            raise ValueError("hardlinked_file_refused")
        if st.st_size > max_bytes:
            raise ValueError("file_too_large")
        chunks, total = [], 0
        while total <= max_bytes:
            chunk = os.read(file_fd, min(65536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            raise ValueError("file_too_large")
    finally:
        os.close(file_fd)
    try:
        return b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("file_not_utf8")


def authorize_caller(sender: str, info=None, *, groups: dict = None, tty: bool = None) -> None:
    """Verify `--from` matches the calling session or registered worker; TTY allowed only with no agent ancestry."""
    if not sender or not str(sender).strip():
        raise PermissionError("--from 不能为空")
    if info is not None:
        role = info.get("role")
        if role == "unverified":
            raise PermissionError("无法核验调用会话身份，拒绝发送")
        if role == "worker":
            if sender != info.get("worker_name"):
                raise PermissionError(f"worker 只能以自己的名字发送（你是：{info.get('worker_name')}）")
            return
        if role == "frontdesk":
            if sender != "frontdesk":
                raise PermissionError("--from 不能伪造其他会话名")
            return
        names = identity.names_for(info, groups if groups is not None
                                   else common.read_json(HERE / "groups.json", {}).get("groups", {}))
        if sender not in names:
            raise PermissionError(f"--from 只能写自己的会话名（你是：{'、'.join(sorted(names)) or '未命名会话'}）")
        return
    is_tty = sys.stdin.isatty() if tty is None else bool(tty)
    if not is_tty:
        raise PermissionError("找不到调用它的会话；非交互环境禁止直接调用 notify.py")


def target_group(sender: str, info=None, *, groups_path: Path = None):
    """Resolve destination group chat_id: verified bindings only for authenticated callers; unique name only for
    no-session interactive troubleshooting."""
    groups = common.read_json(groups_path or (HERE / "groups.json"), {}).get("groups", {})
    active = {k: g for k, g in groups.items() if isinstance(g, dict) and g.get("status") == "active" and g.get("chat_id")}
    if info is not None:
        matches = identity.matching_groups(info, active)
        return matches[0][1]["chat_id"] if len(matches) == 1 else None
    hits = [g["chat_id"] for g in active.values() if g.get("name") == sender]
    return hits[0] if len(hits) == 1 else None


def _open_log(path: Path):
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        pass
    return os.fdopen(fd, "a", encoding="utf-8")


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="sender", required=True, help="your session or worker name, e.g. proj-a")
    ap.add_argument("--file", help="file inside router/notify-files/ (UTF-8, <= 1 MiB, no symlinks)")
    ap.add_argument("--dm", action="store_true", help="always send as a private message")
    ap.add_argument("--progress", action="store_true",
                    help="中途进度：群里显示成灰色「记录」小字，连着的几条合成一条")
    ap.add_argument("text", nargs="?")
    a = ap.parse_args(argv)

    info = identity.calling_session()
    try:
        authorize_caller(a.sender, info)
    except PermissionError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(2)

    if a.file:
        try:
            text = read_notify_file(a.file)
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            sys.exit(2)
    else:
        text = a.text if a.text is not None else sys.stdin.read()

    if a.dm:
        chat = None
    else:
        try:
            sig = inspect.signature(target_group)
            chat = target_group(a.sender, info=info) if "info" in sig.parameters else target_group(a.sender)
        except (TypeError, ValueError):
            chat = target_group(a.sender)
    owner = common.load_server_owner(sync=True)
    if chat:  # the group shows what it is for: 需要你：… -> 🔴 + @, --progress -> ⚪, otherwise 🟢 (levels.py)
        import cards
        import levels
        level = levels.ACTION if levels.needs_user(text) else levels.RECORD if a.progress else levels.RESULT
        poster = levels.Poster(common.send, common.send_card, cards.patch, owner=owner)
        landed = poster.post(chat, level, text.strip(), session=a.sender)
        if landed:
            levels.note_sent(chat, text.strip(), level)
    else:
        if not owner:
            print(json.dumps({"ok": False, "error": "no_verified_owner"}, ensure_ascii=False), file=sys.stderr)
            sys.exit(1)
        landed = common.send(f"【{a.sender}】\n{text.strip()}", chat_id=chat, user_id=owner)
    queued = common.outbox_size()
    ok = bool(landed)
    with _open_log(HERE / "notify.log") as f:
        f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] from {a.sender} to {'group' if chat else 'dm'}: "
                f"{'sent' if ok else 'FAILED'} ({len(text)} chars, outbox {queued})\n")
    print(("sent to group" if chat else "sent") if ok else ("queued" if queued else "failed"))
    sys.exit(0 if ok or queued else 1)


if __name__ == "__main__":
    main()
