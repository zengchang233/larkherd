"""Pictures and files in Lark messages (private chat and groups), handed to Claude as paths on the machine it runs on.

The live event stream (lark-cli event consume) renders messages to text and drops images, so an image or post message
is fetched again by id (GET /im/v1/messages/<id>) to find its image keys, and each image is downloaded with
`lark-cli im +messages-resources-download`. Claude reads the files with its Read tool; the paths go into the prompt.

Private chat: a picture usually comes right before the words that explain it ("就是这个概览这里"). It waits up to
DM_WAIT seconds for the user's next text and rides along in that same front desk turn; with no text by then it goes
to the front desk on its own. Groups: the owner's picture waits GROUP_WAIT seconds for the owner's next @ task.
Remote sessions: the picture bytes never pass through this machine. Only the message id and file key go out with
the prompt; the remote agent fetches the image from Lark itself (remote_agent.fetch_files, with the bot credentials
stored on that host by remote_lark_setup.py) into ~/.lark-inbox/<day>/ there.

Files (msg_type "file": PDF, Office, Markdown, JSON, archives, code...) follow the pictures, with two differences:
- In private chat a file is NOT downloaded when it arrives. The front desk gets its name and type and a reference
  "lark-file:<message id>"; it downloads the file (fetch_file.py) only to read it itself or to hand it to a local
  session. A file meant for a remote session goes there as the reference and the server fetches it from Lark, so the
  bytes never cross this machine. (A Lark file message carries no size; the size is known once it is downloaded.)
- Programs and installers are refused (remote_agent.BLOCKED_EXT, plus a content check), and video is not taken
  (by design). Limit: 100 MB a file, Lark's own limit for a bot. Contents are never run or unpacked.
"""
import json
import os
import re
import shutil
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, List, Tuple

import common
import config
import remote_agent as ra

HERE = common.HERE
INBOX = HERE / "inbox"
KEEP_DAYS = 7
DM_WAIT = 120
GROUP_WAIT = 600


_MID_RE = re.compile(r"om_[A-Za-z0-9_]{1,80}")
_SAFE_KEY_RE = re.compile(r"[A-Za-z0-9_.-]{1,200}")


def _lark_json(args, cwd=None, timeout=120, max_file_bytes=None) -> dict:
    import voice  # same lark-cli environment as the voice download
    run_cwd = INBOX.parent if cwd is None else cwd
    return voice._lark(args, cwd=run_cwd, timeout=timeout, max_file_bytes=max_file_bytes)


def _valid_mid(message_id: str) -> str:
    if not isinstance(message_id, str) or not _MID_RE.fullmatch(message_id):
        raise Refused("bad_file_ref")
    return message_id


def _valid_key(key: str) -> str:
    if not isinstance(key, str) or not _SAFE_KEY_RE.fullmatch(key) or ".." in key:
        raise Refused("bad_file_ref")
    return key


def _ensure_private_dir(path: Path, root: Path = None) -> Path:
    try:
        return common.ensure_managed_dir(path, root=root)
    except (OSError, PermissionError, ValueError):
        raise Refused("download_outside_inbox") from None


def _unlink_all(paths: List[Path]) -> None:
    for p in paths:
        try:
            Path(p).unlink(missing_ok=True)
        except OSError:
            pass


def item_size(item) -> int:
    """Actual disk size in bytes of a staged local attachment (0 for remote-only references)."""
    if isinstance(item, dict):
        if isinstance(item.get("size"), int) and not isinstance(item.get("size"), bool):
            return max(0, item["size"])
        p = item.get("path")
        if p:
            try:
                return max(0, os.lstat(p).st_size)
            except OSError:
                return 0
        return 0
    if is_ref(item):
        return 0
    try:
        return max(0, os.lstat(str(item)).st_size)
    except OSError:
        return 0


def message(message_id: str, api: Callable = common.api) -> dict:
    """One message as Lark stores it (msg_type, body, sender...), read as JSON: no attachment bytes."""
    _valid_mid(message_id)
    ok, data, err = api("GET", f"/open-apis/im/v1/messages/{message_id}")
    if not ok:
        raise RuntimeError(f"fetch failed: {str(err)[:120]}")
    return ((data or {}).get("items") or [{}])[0]


def _content(item: dict) -> dict:
    try:
        content = json.loads((item.get("body") or {}).get("content") or "{}")
    except ValueError:
        content = {}
    return content if isinstance(content, dict) else {}


def fetch(message_id: str, api: Callable = common.api):
    """(msg_type, content dict) of one message as Lark stores it."""
    item = message(message_id, api)
    return item.get("msg_type"), _content(item)


def _post_locale(content: dict) -> dict:
    if not isinstance(content, dict):
        return {}
    if isinstance(content.get("content"), list):
        return content
    for loc in ("zh_cn", "en_us"):
        v = content.get(loc)
        if isinstance(v, dict) and isinstance(v.get("content"), list):
            return v
    for loc in sorted(k for k in content if isinstance(k, str)):
        v = content.get(loc)
        if isinstance(v, dict) and isinstance(v.get("content"), list):
            return v
    return {}


def _post_paragraphs(content: dict):
    loc = _post_locale(content)
    body = loc.get("content")
    return body if isinstance(body, list) else []


def image_keys(msg_type: str, content: dict) -> List[str]:
    if msg_type == "image":
        return [content["image_key"]] if content.get("image_key") else []
    if msg_type == "post":
        return [e["image_key"] for para in _post_paragraphs(content) if isinstance(para, list)
                for e in para if isinstance(e, dict) and e.get("tag") == "img" and e.get("image_key")]
    return []


def post_text(content: dict) -> str:
    loc = _post_locale(content)
    title = loc.get("title") if isinstance(loc.get("title"), str) else ""
    parts = [title] + [e.get("text") or "" for para in _post_paragraphs(content) if isinstance(para, list)
                       for e in para if isinstance(e, dict)]
    return "\n".join(p for p in parts if p)


def cleanup(days: int = KEEP_DAYS, now: float = None):
    cur = time.time() if now is None else now
    try:
        st_root = os.lstat(INBOX)
    except OSError:
        return
    if not stat.S_ISDIR(st_root.st_mode) or st_root.st_uid != os.getuid():
        return
    for d in INBOX.iterdir():
        if d.name.startswith(".stage-"):
            continue
        try:
            st = os.lstat(d)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
                continue
            if cur - st.st_mtime > days * 86400:
                shutil.rmtree(d)
        except OSError:
            pass


def _make_stage_dir(folder: Path) -> Path:
    """Create a request-scoped 0700 staging directory inside inbox/<day>/ so any partial CLI output is always reaped."""
    stage = folder / f".stage-{uuid.uuid4().hex[:12]}"
    os.mkdir(stage, 0o700)
    os.chmod(stage, 0o700)
    return stage


def _stage_rel(stage: Path, filename: str) -> str:
    """Cwd-relative path inside stage (lark-cli rejects absolute --output paths)."""
    target = stage / filename
    try:
        return str(target.relative_to(INBOX.resolve().parent))
    except ValueError:
        try:
            return str(target.relative_to(INBOX.parent))
        except ValueError:
            return str(target.relative_to(HERE))


def _resolve_downloaded(saved, stage: Path, filename: str) -> Path:
    if saved is not None:
        if not isinstance(saved, str) or not saved.strip():
            raise RuntimeError("malformed_download_response")
        raw = Path(saved)
        if raw.is_absolute():
            return raw
        cand_inbox = INBOX.parent / raw
        if cand_inbox.exists() or cand_inbox.is_symlink():
            return cand_inbox
        cand_real = INBOX.resolve().parent / raw
        if cand_real.exists() or cand_real.is_symlink():
            return cand_real
        return HERE / raw
    # When CLI omits saved_path, look inside the request-scoped stage directory (CLI may append an extension).
    prefix = filename
    matches = sorted(p for p in stage.iterdir() if p.name == prefix or p.name.startswith(prefix + "."))
    if len(matches) == 1:
        return matches[0]
    return stage / filename


def _inspect_staged_file(disk_path: Path, stage_root: Path, *, read_head: bool = False):
    """Verify disk_path is a real current-UID regular non-symlink non-hardlinked file directly inside stage_root,
    tighten mode to 0600 via descriptor, and return (size, head_bytes)."""
    if disk_path.is_symlink():
        raise Refused("download_outside_inbox")
    try:
        resolved = disk_path.resolve(strict=True)
    except OSError:
        raise Refused("download_outside_inbox") from None
    if resolved.parent != stage_root:
        raise Refused("download_outside_inbox")
    flags = (os.O_RDONLY
             | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(str(disk_path), flags)
    except OSError as exc:
        raise Refused("download_outside_inbox") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise Refused("download_outside_inbox")
        os.fchmod(fd, 0o600)
        head = os.read(fd, 8) if read_head else b""
        return st.st_size, head
    finally:
        os.close(fd)


def _open_verified_dir_fd(path: Path) -> int:
    if not hasattr(os, "O_NOFOLLOW"):
        raise Refused("download_outside_inbox")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(path), dir_flags)
    except OSError as exc:
        raise Refused("download_outside_inbox") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700:
            raise Refused("download_outside_inbox")
        return fd
    except BaseException:
        os.close(fd)
        raise


def _backup_existing_for_commit(dst_name: str, bak_name: str, folder_fd: int, stage_fd: int, st_expected) -> None:
    """Save an existing regular destination file inside stage_fd so rollback can restore exact bytes & mode."""
    try:
        os.link(dst_name, bak_name, src_dir_fd=folder_fd, dst_dir_fd=stage_fd, follow_symlinks=False)
        return
    except (NotImplementedError, OSError):
        pass
    rflags = (os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
              | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    wflags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
              | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    rfd = -1
    wfd = -1
    try:
        rfd = os.open(dst_name, rflags, dir_fd=folder_fd)
        rst = os.fstat(rfd)
        if (not stat.S_ISREG(rst.st_mode) or rst.st_uid != os.getuid()
                or (rst.st_dev, rst.st_ino) != (st_expected.st_dev, st_expected.st_ino)):
            raise Refused("download_outside_inbox")
        orig_mode = stat.S_IMODE(rst.st_mode)
        wfd = os.open(bak_name, wflags, orig_mode, dir_fd=stage_fd)
        os.fchmod(wfd, orig_mode)
        while True:
            chunk = os.read(rfd, 65536)
            if not chunk:
                break
            view = memoryview(chunk)
            sent = 0
            while sent < len(view):
                n = os.write(wfd, view[sent:])
                if n <= 0:
                    raise OSError("short_backup_write")
                sent += n
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass
        if wfd >= 0:
            try:
                os.close(wfd)
            except OSError:
                pass


class CommitRecoveryError(RuntimeError):
    """Raised when attachment commit rollback fails or is interrupted before restoring/cleaning all destinations;
    the private recovery stage and backups are preserved on disk rather than deleted."""

    def __init__(self, message: str, *, stage: Path, errors: list, original_error: BaseException = None,
                 interrupted_by: BaseException = None):
        super().__init__(message)
        self.stage = Path(stage)
        self.errors = list(errors)
        self.original_error = original_error
        self.interrupted_by = interrupted_by


class _StageTransaction:
    """Explicit stage-deletion ownership state shared between callers and _commit_staged_files().
    safe_to_delete starts True while no destination has been mutated, flips to False BEFORE mutating commit
    begins, and returns to True ONLY after full commit success or fully verified rollback completion."""

    def __init__(self, stage: Path):
        self.stage = Path(stage)
        self.safe_to_delete = True
        self.commit_started = False

    def mark_commit_started(self) -> None:
        self.safe_to_delete = False
        self.commit_started = True

    def mark_resolved(self) -> None:
        self.safe_to_delete = True


def _commit_staged_files(folder: Path, stage: Path, staged_pairs: list, *, tx: _StageTransaction = None) -> List[str]:
    """Validate all commit destinations up front and commit staged files transactionally using verified directory
    descriptors. Revokes stage-deletion eligibility before mutating any destination, registers recovery intent
    before each os.replace(), handles BaseException during rollback, and permits stage deletion ONLY after
    full commit success or fully verified rollback completion."""
    uid = os.getuid()
    folder_fd = _open_verified_dir_fd(folder)
    stage_fd = -1
    try:
        stage_fd = _open_verified_dir_fd(stage)
        plan = []
        seen_dst = set()
        for disk_path, final_path in staged_pairs:
            src_name = disk_path.name
            dst_name = final_path.name
            if (not src_name or "/" in src_name or src_name in (".", "..")
                    or not dst_name or "/" in dst_name or dst_name in (".", "..")
                    or dst_name in seen_dst or final_path.parent != folder):
                raise Refused("download_outside_inbox")
            seen_dst.add(dst_name)
            try:
                sst = os.lstat(src_name, dir_fd=stage_fd)
            except OSError as exc:
                raise Refused("download_outside_inbox") from exc
            if not stat.S_ISREG(sst.st_mode) or sst.st_uid != uid or sst.st_nlink != 1:
                raise Refused("download_outside_inbox")
            src_id = (sst.st_dev, sst.st_ino)
            try:
                dst_st = os.lstat(dst_name, dir_fd=folder_fd)
            except FileNotFoundError:
                dst_st = None
            except OSError as exc:
                raise Refused("download_outside_inbox") from exc
            if dst_st is not None:
                if (stat.S_ISLNK(dst_st.st_mode) or not stat.S_ISREG(dst_st.st_mode)
                        or dst_st.st_uid != uid or dst_st.st_nlink != 1):
                    raise Refused("download_outside_inbox")
            plan.append((src_name, src_id, dst_name, final_path))

        journal = []
        paths = []
        if tx is not None:
            tx.mark_commit_started()
        try:
            for idx, (src_name, src_id, dst_name, final_path) in enumerate(plan):
                bak_name = None
                orig_id = None
                try:
                    cur_st = os.lstat(dst_name, dir_fd=folder_fd)
                except FileNotFoundError:
                    cur_st = None
                except OSError as exc:
                    raise Refused("download_outside_inbox") from exc
                if cur_st is not None:
                    if (stat.S_ISLNK(cur_st.st_mode) or not stat.S_ISREG(cur_st.st_mode)
                            or cur_st.st_uid != uid or cur_st.st_nlink != 1):
                        raise Refused("download_outside_inbox")
                    orig_id = (cur_st.st_dev, cur_st.st_ino)
                    bak_name = f".bak-{idx}-{uuid.uuid4().hex[:8]}"
                    _backup_existing_for_commit(dst_name, bak_name, folder_fd, stage_fd, cur_st)
                # Register recovery intent BEFORE the mutating replace so post-replace interrupts reconcile cleanly.
                journal.append({
                    "dst_name": dst_name,
                    "src_id": src_id,
                    "bak_name": bak_name,
                    "orig_id": orig_id,
                })
                os.replace(src_name, dst_name, src_dir_fd=stage_fd, dst_dir_fd=folder_fd)
                paths.append(str(final_path))
        except BaseException as orig_exc:
            recovery_errors = []
            interrupted_exc = None
            reconciled = 0
            total_entries = len(journal)
            for entry in reversed(journal):
                dst_name = entry["dst_name"]
                bak_name = entry["bak_name"]
                src_id = entry["src_id"]
                orig_id = entry["orig_id"]
                try:
                    try:
                        st_now = os.lstat(dst_name, dir_fd=folder_fd)
                    except FileNotFoundError:
                        st_now = None
                    if bak_name is not None:
                        cur_id = (st_now.st_dev, st_now.st_ino) if st_now is not None else None
                        if cur_id == orig_id:
                            # Replace had not occurred yet; original file is still intact in place.
                            reconciled += 1
                            continue
                        if st_now is not None and not stat.S_ISREG(st_now.st_mode):
                            recovery_errors.append((dst_name, bak_name, PermissionError("unsafe_rollback_target")))
                            continue
                        os.rename(bak_name, dst_name, src_dir_fd=stage_fd, dst_dir_fd=folder_fd)
                        reconciled += 1
                    else:
                        if (st_now is not None and stat.S_ISREG(st_now.st_mode)
                                and st_now.st_uid == uid and (st_now.st_dev, st_now.st_ino) == src_id):
                            os.unlink(dst_name, dir_fd=folder_fd)
                        reconciled += 1
                except BaseException as r_exc:
                    recovery_errors.append((dst_name, bak_name, r_exc))
                    if not isinstance(r_exc, Exception):
                        interrupted_exc = r_exc
                        break
            if recovery_errors or reconciled != total_entries or interrupted_exc is not None:
                # tx.safe_to_delete is structurally guaranteed False on entry and stays False on incomplete recovery.
                raise CommitRecoveryError(
                    f"attachment_rollback_failed:{stage}",
                    stage=stage,
                    errors=recovery_errors,
                    original_error=orig_exc,
                    interrupted_by=interrupted_exc,
                ) from orig_exc
            if tx is not None:
                tx.mark_resolved()
            raise
        else:
            # Terminal success publication sits outside the rollback-catching try so subsequent cancellation
            # never reenters rollback.
            if tx is not None:
                tx.mark_resolved()
            return paths
    finally:
        if stage_fd >= 0:
            try:
                os.close(stage_fd)
            except OSError:
                pass
        try:
            os.close(folder_fd)
        except OSError:
            pass


def _extract_staged_download(out, stage: Path, expected_name: str, seen_names=()) -> Tuple[Path, Path]:
    if out is not None and not isinstance(out, dict):
        raise RuntimeError("malformed_download_response")
    data = (out or {}).get("data")
    if data is not None and not isinstance(data, dict):
        raise RuntimeError("malformed_download_response")
    saved = (data or {}).get("saved_path")
    new_entries = [p for p in stage.iterdir() if p.name not in seen_names]
    if len(new_entries) != 1:
        raise Refused("download_outside_inbox")
    cand = new_entries[0]
    if saved is not None:
        disk_path = _resolve_downloaded(saved, stage, expected_name)
        if disk_path.is_symlink():
            raise Refused("download_outside_inbox")
        try:
            if disk_path.resolve(strict=True) != cand.resolve(strict=True):
                raise Refused("download_outside_inbox")
        except OSError:
            raise Refused("download_outside_inbox") from None
    else:
        disk_path = cand
    return disk_path, cand


def download(message_id: str, keys: List[str], run: Callable = _lark_json,
             max_bytes: int = None, remaining_bytes: int = None) -> List[str]:
    _valid_mid(message_id)
    if not isinstance(keys, (list, tuple)):
        raise Refused("bad_file_ref")
    if len(keys) > MAX_ATTACHMENTS:
        raise Refused("too_many_files")
    for k in keys:
        _valid_key(k)
    if isinstance(max_bytes, bool) or isinstance(remaining_bytes, bool):
        raise Refused("bad_file_ref")
    cap = IMAGE_CAP if max_bytes is None else int(max_bytes)
    budget = TOTAL_ATTACH_CAP if remaining_bytes is None else int(remaining_bytes)
    if cap <= 0:
        raise Refused("image_too_large")
    if budget <= 0 and keys:
        raise Refused("attachments_too_large")
    _ensure_private_dir(INBOX)
    cleanup()
    day = time.strftime("%Y%m%d")
    folder = _ensure_private_dir(INBOX / day, root=INBOX)
    stage = _make_stage_dir(folder)
    staged_ready, total = [], 0
    stage_root = stage.resolve()
    tx = _StageTransaction(stage)
    try:
        seen_names = set()
        for i, key in enumerate(keys, 1):
            eff_cap = min(cap, budget - total)
            if eff_cap <= 0:
                raise Refused("attachments_too_large")
            stem = f"{message_id}-{i}"
            rel = _stage_rel(stage, stem)  # lark-cli writes only cwd-relative paths; it adds ext
            try:
                cmd = ["im", "+messages-resources-download", "--as", "bot", "--message-id", message_id,
                       "--file-key", key, "--type", "image", "--output", rel]
                out = run(cmd, max_file_bytes=eff_cap) if run is _lark_json else run(cmd)
            except RuntimeError as exc:
                if "234037" in str(exc):
                    raise Refused("file_too_large")
                raise
            disk_path, cand = _extract_staged_download(out, stage, stem, seen_names)
            size, _ = _inspect_staged_file(disk_path, stage_root, read_head=False)
            if size > cap:
                raise Refused("image_too_large")
            if total + size > budget:
                raise Refused("attachments_too_large")
            total += size
            seen_names.add(cand.name)
            final = folder / f"{message_id}-{i}{disk_path.suffix}"
            staged_ready.append((disk_path, final))
        if len(list(stage.iterdir())) != len(staged_ready):
            raise Refused("download_outside_inbox")
        return _commit_staged_files(folder, stage, staged_ready, tx=tx)
    finally:
        if tx.safe_to_delete:
            shutil.rmtree(stage, ignore_errors=True)


def images_of(message_id: str, api: Callable = common.api, run: Callable = _lark_json,
              owner: str = None, remaining_bytes: int = None) -> List[str]:
    """Local paths of every image in this message (an image message, or a post with pictures); [] if none."""
    refs = image_refs(message_id, api, owner=owner)
    keys = [r["file_key"] for r in refs]
    return download(message_id, keys, run, remaining_bytes=remaining_bytes) if keys else []


REMOTE_FILE_CAP = 10 * 1024 * 1024   # enforced on the remote host (remote_agent.FILE_CAP / MAX_FILES)
MAX_REMOTE_FILES = 9
MAX_ATTACHMENTS = 9
IMAGE_CAP = ra.FILE_CAP               # 10 MB per image, local and remote
FILE_CAP = ra.DOC_CAP                 # 100 MB a file, here and on the remote hosts (Lark's limit for a bot)
TOTAL_ATTACH_CAP = ra.TOTAL_ATTACH_CAP  # 100 MB cumulative budget per pending + message batch
_LOCAL_NAME = re.compile(r"^(om_[A-Za-z0-9_]{1,80})-(\d{1,2})(?:\.[a-z]+|-(.+))$")
_REF = re.compile(r"^lark-file:(om_[A-Za-z0-9_]{1,80})(?::(\d{1,2}))?$")  # ":<n>": the n-th file of a post


class Refused(Exception):
    """A file that is not taken; str() is a reason code (see REASON_TEXT)."""


REASON_TEXT = {
    "file_refused:video": "暂不支持视频，这条没有转交。",
    "file_refused:blocked": "这是可执行程序或安装包，为了安全不收。",
    "file_refused:executable": "文件内容是可执行程序（不管扩展名是什么），为了安全没有收。",
    "file_too_large": f"文件超过 {FILE_CAP // 1048576}MB，飞书机器人下载不了（这是飞书的上限）。可以放到云盘里发链接。",
    "image_too_large": f"图片超过 {IMAGE_CAP // 1048576}MB 上限，已清理临时文件，没有交给会话。",
    "attachments_too_large": f"附件总大小超过 {TOTAL_ATTACH_CAP // 1048576}MB 上限，已清理临时文件，没有交给会话。",
    "too_many_files": f"一次最多带 {MAX_ATTACHMENTS} 个附件，没有下载，也没有交给会话。",
    "download_outside_inbox": "下载路径不在收件箱目录内，已拒绝。",
    "bad_file_ref": "附件的消息编号不对。",
    "not_a_file": "这条消息里没有文件。",
    "not_from_user": "这个文件不是你本人发的，不能转交。",
    "file_refused:folder": "这是一个文件夹，桥只收单个文件。",
}


def reason_text(code: str) -> str:
    return REASON_TEXT.get(code) or f"文件没取到（{code}）。"


def file_ref(message_id: str, api: Callable = common.api, owner: str = None) -> dict:
    """The file of a file message as a reference (message id, file key, name); nothing is downloaded. Refused(code) for
    a video, a program, or (with owner) a file somebody else sent."""
    item = message(message_id, api)
    mtype, content = item.get("msg_type"), _content(item)
    if mtype == "media":
        raise Refused("file_refused:video")
    if mtype != "file" or not content.get("file_key"):
        raise Refused("not_a_file")
    sender = item.get("sender") or {}
    if owner and (sender.get("id") != owner or sender.get("sender_type") not in (None, "user")):
        raise Refused("not_from_user")
    name = str(content.get("file_name") or "file")
    verdict = ra.file_verdict(name)
    if verdict:
        raise Refused("file_refused:" + verdict)
    return {"kind": "file", "message_id": message_id, "file_key": content["file_key"], "index": 1,
            "name": ra.shown_name(name), "ref": f"lark-file:{message_id}"}


def post_file_refs(message_id: str, api: Callable = common.api, owner: str = None, item: dict = None):
    """Files sent inside a rich-text (post) message. New Lark clients put them in the post's top-level "files" list
    ({"file_key", "file_name", "is_folder"}), not in its paragraphs (seen : a PDF sent with a picture and text
    never reached the front desk). -> (references, refused): references like file_ref's, ref "lark-file:<mid>:<n>";
    refused [{"index", "name", "code"}]. Nothing is downloaded."""
    item = item if item is not None else message(message_id, api)
    if item.get("msg_type") != "post":
        return [], []
    files = _content(item).get("files") or []
    if not isinstance(files, list) or not files:
        return [], []
    sender = item.get("sender") or {}
    if owner and (sender.get("id") != owner or sender.get("sender_type") not in (None, "user")):
        return [], [{"index": 0, "name": "", "code": "not_from_user"}]
    refs, refused = [], []
    for i, f in enumerate(files, 1):
        if not isinstance(f, dict) or not f.get("file_key"):
            continue
        name = str(f.get("file_name") or "file")
        code = "file_refused:folder" if f.get("is_folder") else (
            "file_refused:" + ra.file_verdict(name) if ra.file_verdict(name) else "")
        if code:
            refused.append({"index": i, "name": ra.shown_name(name), "code": code})
            continue
        refs.append({"kind": "file", "message_id": message_id, "file_key": f["file_key"], "index": i,
                     "name": ra.shown_name(name), "ref": f"lark-file:{message_id}:{i}"})
    return refs, refused


def file_ref_at(message_id: str, index: int = None, api: Callable = common.api, owner: str = None) -> dict:
    """The file of a file message, or (index given, or the message is a post) the index-th file of a post."""
    item = message(message_id, api)
    if item.get("msg_type") != "post":
        return file_ref(message_id, api, owner=owner)
    refs, refused = post_file_refs(message_id, api, owner=owner, item=item)
    want = index or 1
    for r in refs:
        if r["index"] == want:
            return r
    for r in refused:
        if r["index"] in (want, 0):
            raise Refused(r["code"])
    raise Refused("not_a_file")


def download_file(ref: dict, run: Callable = _lark_json, remaining_bytes: int = None) -> dict:
    """Download one file reference into router/inbox/<day>/<message id>-1-<safe name> (0600) -> the reference plus
    path and size. Refused(code) when Lark refuses it as too large, it exceeds single/cumulative byte caps,
    or the content is a program."""
    if not isinstance(ref, dict):
        raise Refused("bad_file_ref")
    mid = _valid_mid(ref.get("message_id"))
    file_key = _valid_key(ref.get("file_key"))
    idx = ref.get("index", 1)
    if isinstance(idx, bool) or not isinstance(idx, int) or idx < 1 or idx > MAX_ATTACHMENTS:
        raise Refused("bad_file_ref")
    if isinstance(remaining_bytes, bool):
        raise Refused("bad_file_ref")
    budget = TOTAL_ATTACH_CAP if remaining_bytes is None else int(remaining_bytes)
    if budget <= 0:
        raise Refused("attachments_too_large")
    _ensure_private_dir(INBOX)
    cleanup()
    day = time.strftime("%Y%m%d")
    folder = _ensure_private_dir(INBOX / day, root=INBOX)
    safe = ra.safe_name(str(ref.get("name") or "file"))
    stage = _make_stage_dir(folder)
    filename = f"{mid}-{idx}-{safe}"
    rel = _stage_rel(stage, filename)
    stage_root = stage.resolve()
    eff_cap = min(FILE_CAP, budget)
    tx = _StageTransaction(stage)
    try:
        try:
            cmd = ["im", "+messages-resources-download", "--as", "bot", "--message-id", mid,
                   "--file-key", file_key, "--type", "file", "--output", rel]
            out = run(cmd, timeout=600, max_file_bytes=eff_cap) if run is _lark_json else run(cmd, timeout=600)
        except RuntimeError as exc:
            if "234037" in str(exc):
                raise Refused("file_too_large")
            raise
        path, _ = _extract_staged_download(out, stage, filename)
        size, head = _inspect_staged_file(path, stage_root, read_head=True)
        if size > FILE_CAP:
            raise Refused("file_too_large")
        if size > budget:
            raise Refused("attachments_too_large")
        if ra.executable_bytes(head):
            raise Refused("file_refused:executable")
        final = folder / filename
        _commit_staged_files(folder, stage, [(path, final)], tx=tx)
        return dict(ref, path=str(final), size=size)
    finally:
        if tx.safe_to_delete:
            shutil.rmtree(stage, ignore_errors=True)


def resolve_ref(value: str, api: Callable = common.api, owner: str = None) -> dict:
    """"lark-file:<message id>" (what the front desk got for a file in private chat) -> a file reference; only a file
    the user sent."""
    m = _REF.match(value or "")
    if not m:
        raise Refused("bad_file_ref")
    owner = owner or config.USER_OPEN_ID or common.load_server_owner(sync=True)
    if m.group(2):
        return file_ref_at(m.group(1), int(m.group(2)), api, owner=owner)
    return file_ref(m.group(1), api, owner=owner)


def is_ref(value) -> bool:
    return isinstance(value, str) and bool(_REF.match(value))


def in_inbox(path) -> bool:
    """Only pictures and files the bridge itself downloaded may be attached (never an arbitrary local file)."""
    try:
        raw = Path(path)
        if raw.is_symlink() or raw.parent.is_symlink():
            return False
        st = os.lstat(raw)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return False
        p = raw.resolve(strict=True)
        root = INBOX.resolve(strict=True)
        if os.path.commonpath([str(root), str(p)]) != str(root) or p == root:
            return False
        st_parent = os.lstat(raw.parent)
        return stat.S_ISDIR(st_parent.st_mode) and st_parent.st_uid == os.getuid()
    except (OSError, ValueError):
        return False


def image_refs(message_id: str, api: Callable = common.api, owner: str = None, item: dict = None) -> List[dict]:
    """The pictures of a message as references (nothing is downloaded). Raises Refused('not_from_user') when
    owner is specified, images exist, and the sender is not that owner."""
    item = item if item is not None else message(message_id, api)
    keys = image_keys(item.get("msg_type"), _content(item))
    if not keys:
        return []
    sender = item.get("sender") or {}
    if owner and (sender.get("id") != owner or sender.get("sender_type") not in (None, "user")):
        raise Refused("not_from_user")
    return [{"message_id": message_id, "file_key": k, "index": i}
            for i, k in enumerate(keys, 1)]


def post_attachments(message_id: str, api: Callable = common.api, owner: str = None):
    """Inspect a post message's images and files in one metadata read (zero downloads).
    -> (img_refs, file_refs, refused_files)."""
    item = message(message_id, api)
    img_refs = image_refs(message_id, api, owner=owner, item=item)
    file_refs, refused = post_file_refs(message_id, api, owner=owner, item=item)
    return img_refs, file_refs, refused


def refs_for_paths(paths: List[str], api: Callable = common.api) -> List[dict]:
    """Front desk attachments -> references a remote host fetches from Lark itself. Each is a local copy in the inbox
    (<message id>-<n>.<ext> for a picture, <message id>-<n>-<name> for a file) or a "lark-file:" reference (a file
    from private chat that was never downloaded). ValueError(reason) when one is neither."""
    if len(paths) > MAX_REMOTE_FILES:
        raise ValueError("too_many_files")
    refs, keys = [], {}
    for path in paths:
        if is_ref(path):
            try:
                refs.append(resolve_ref(path, api))
            except Refused as exc:
                raise ValueError(str(exc))
            continue
        m = _LOCAL_NAME.match(Path(path).name)
        if not in_inbox(path) or not m:
            raise ValueError("not_in_inbox")
        mid, idx = m.group(1), int(m.group(2))
        if m.group(3):  # a downloaded file (of a file message, or the idx-th file of a post)
            try:
                refs.append(file_ref_at(mid, idx, api))
            except Refused as exc:
                raise ValueError(str(exc))
            continue
        if mid not in keys:
            keys[mid] = image_keys(*fetch(mid, api))
        if not 1 <= idx <= len(keys[mid]):
            raise ValueError("bad_file_ref")
        refs.append({"message_id": mid, "file_key": keys[mid][idx - 1], "index": idx})
    return refs


def local_items(values: List[str], api: Callable = common.api, run: Callable = _lark_json) -> list:
    """Front desk attachments for a local session: inbox paths stay, "lark-file:" references are downloaded now."""
    return [download_file(resolve_ref(v, api), run) if is_ref(v) else v for v in values]


def _kind(item) -> str:
    if isinstance(item, dict):
        return item.get("kind") or "image"
    if is_ref(item):
        return "file"
    m = _LOCAL_NAME.match(Path(str(item)).name)
    return "file" if m and m.group(3) else "image"


def counts(items) -> str:
    n_img = sum(1 for i in items if _kind(i) == "image")
    n_file = len(items) - n_img
    return "、".join(x for x in (f"{n_img} 张图片" if n_img else "", f"{n_file} 个文件" if n_file else "") if x)


def remote_note_head(items, who: str = "群主") -> str:
    items = items if isinstance(items, list) else [{}] * int(items)
    if all(_kind(i) == "image" for i in items):
        return f"【{who}随这条消息发了 {len(items)} 张图片，已存到这台服务器上，用 Read 工具可以直接看：】"
    return f"【{who}随这条消息发了 {counts(items)}，已存到这台服务器上：】"


def _line(item) -> str:
    if isinstance(item, dict) and item.get("path"):
        return ra.attachment_line(item["path"], "file", item.get("name"), item.get("size"))
    if isinstance(item, dict):  # not downloaded (private chat)
        return f"- {item['ref']}（{ra.type_label(item['name'])}，还没下载；文件名：{item['name']}）"
    if _kind(item) == "file":
        try:
            size = os.path.getsize(item)
        except OSError:
            size = 0
        return ra.attachment_line(str(item), "file", None, size)
    return f"- {item}"


LAZY_HINT = ("（lark-file: 开头的是还没下载的文件：要自己看内容或派给本机会话，先运行 router/fetch_file.py 下载；"
             "派给远端会话就直接 --file lark-file:…，服务器自己从飞书取，不经过本机。）")


def note(items: list, who: str = "用户") -> str:
    if all(_kind(i) == "image" for i in items):
        return "\n".join([f"【{who}随这条消息发了 {len(items)} 张图片，已存到本机，用 Read 工具可以直接看：】"]
                         + [f"- {p}" for p in items])
    lazy = any(isinstance(i, dict) and not i.get("path") for i in items)
    head = f"【{who}随这条消息发了 {counts(items)}{'' if lazy else '，已存到本机'}：】"
    tail = [ra.FILE_HINT] + ([LAZY_HINT] if lazy else [])
    return "\n".join([head] + [_line(i) for i in items] + tail)


class DmImages:
    """Private chat: pictures and files wait for the user's next text, so both go to the front desk in one turn.
    Pictures are downloaded when they arrive; files are only looked up (see the module docstring)."""

    def __init__(self, images: Callable, enqueue: Callable, send: Callable, log: Callable = common.log,
                 wait: float = DM_WAIT, timer: Callable = threading.Timer, files: Callable = None,
                 post_files: Callable = None):
        self.images, self.enqueue, self.send, self.log = images, enqueue, send, log
        self.files = files or file_ref
        self.post_files = post_files or post_file_refs
        self.wait, self.timer = wait, timer
        self.lock = threading.Lock()
        self.pending: list = []
        self.mid = None
        self.handle = None
        self._closed = False
        self._timers: list = []

    def _hold(self, items, mid) -> str:
        with self.lock:
            if self._closed:
                return counts(self.pending)
            self.pending += items
            self.mid = mid
            if self.handle:
                self.handle.cancel()
            self._timers = [t for t in self._timers if isinstance(t, threading.Thread) and t.is_alive()]
            t = self.timer(self.wait, self._alone)
            t.daemon = True
            self.handle = t
            self._timers.append(t)
            t.start()
            return counts(self.pending)

    def on_file(self, mid: str, prefix: str = "") -> None:
        try:
            ref = self.files(mid)
        except Refused as exc:
            code = str(exc)
            self.send(prefix + reason_text(code) + ("" if code == "file_refused:video" else "这条没有交给前台。"))
            return
        except Exception as exc:
            self.log(f"file lookup failed {mid}: {exc!r}")
            self.send(prefix + f"没读到这条文件消息（{type(exc).__name__}），没有交给前台。请再发一次。")
            return
        waiting = self._hold([ref], mid)
        self.send(prefix + f"📎 收到文件「{ref['name']}」（{ra.type_label(ref['name'])}，现在有 {waiting} 等着用）。"
                           f"接着发文字说要做什么，{int(self.wait // 60)} 分钟内的下一条文字会带上它；不发的话，到时我把它"
                           "单独交给前台。文件先不下载，用到时才下；交给远端会话的由服务器自己从飞书取，不经过电脑。")

    def _download(self, mid, prefix, what="图片"):
        try:
            return self.images(mid), None
        except Exception as exc:
            self.log(f"image download failed {mid}: {exc!r}")
            return None, f"{what}没下载下来（{type(exc).__name__}）"

    def on_image(self, mid: str, prefix: str = "") -> None:
        paths, err = self._download(mid, prefix)
        if err or not paths:
            self.send(prefix + f"{err or '这条消息里没找到图片'}，没有交给前台。请再发一次，或者改用文字描述。")
            return
        waiting = self._hold(paths, mid)
        self.send(prefix + f"📎 收到图片（现在有 {waiting} 等着用）。接着发文字说要做什么，{int(self.wait // 60)} 分钟内的"
                           "下一条文字会带上它；不发的话，到时我把图单独交给前台。")

    def take(self) -> List[str]:
        with self.lock:
            paths, self.pending = self.pending, []
            if self.handle:
                self.handle.cancel()
                self.handle = None
        return paths

    def with_pending(self, text: str) -> str:
        paths = self.take()
        return f"{text}\n\n{note(paths)}" if paths else text

    def post(self, mid: str, text: str, prefix: str = "") -> str:
        """A rich-text message: its own pictures (plus any waiting ones) go with its text."""
        paths, err = self._download(mid, prefix, what="这条消息里的图片（如果有的话）")
        if err:
            self.send(prefix + f"{err}，只把文字交给了前台。")
        try:
            refs, refused = self.post_files(mid)
        except Exception as exc:
            self.log(f"post file lookup failed {mid}: {exc!r}")
            refs, refused = [], []
            self.send(prefix + f"这条消息里的文件（如果有的话）没读到（{type(exc).__name__}），没有交给前台。请把文件单独再发一次。")
        for r in refused:
            self.send(prefix + (f"「{r['name']}」：" if r.get("name") else "") + reason_text(r["code"])
                      + "这个文件没有交给前台。")
        if refs:
            self.send(prefix + "📎 收到文件" + "、".join(f"「{r['name']}」" for r in refs) + "，和这条文字一起交给前台。")
        items = list(paths or []) + refs
        text = text if not items else f"{text}\n\n{note(items)}"
        return self.with_pending(text)

    def _alone(self):
        with self.lock:
            if self._closed:
                return
            paths, mid, self.pending, self.handle = self.pending, self.mid, [], None
        if paths:
            images = all(_kind(i) == "image" for i in paths)
            self.enqueue(note(paths) + f"\n（用户发了{'图片' if images else '附件'}，{int(self.wait // 60)} 分钟内没有再发"
                                       "文字说明。）", mid, prefix="（图片）" if images else "（附件）")

    def stop_and_join(self, timeout: float = 10.0) -> bool:
        ok = True
        eff = 10.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + eff
        with self.lock:
            self._closed = True
            if self.handle:
                try:
                    self.handle.cancel()
                except Exception:
                    ok = False
                self.handle = None
            timers = list(self._timers)
            for t in timers:
                try:
                    t.cancel()
                except Exception:
                    ok = False
        cur = threading.current_thread()
        for t in timers:
            if isinstance(t, threading.Thread) and t is not cur and t.ident is not None:
                try:
                    t.join(timeout=max(0.0, deadline - time.monotonic()))
                    if t.is_alive():
                        ok = False
                except Exception:
                    ok = False
        return ok
