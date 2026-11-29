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
from typing import Callable, List

import common
import config
import remote_agent as ra

HERE = common.HERE
INBOX = HERE / "inbox"
KEEP_DAYS = 7
DM_WAIT = 120
GROUP_WAIT = 600


def _lark_json(args, cwd=HERE, timeout=120) -> dict:
    import voice  # same lark-cli environment as the voice download
    return voice._lark(args, cwd=cwd, timeout=timeout)


def _valid_mid(message_id: str) -> str:
    if not isinstance(message_id, str) or not ra._MID.match(message_id):
        raise Refused("bad_file_ref")
    return message_id


def _ensure_private_dir(path: Path) -> None:
    if path.is_symlink():
        raise Refused("download_outside_inbox")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise Refused("download_outside_inbox")
    os.chmod(path, 0o700)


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


def _post_paragraphs(content: dict):
    if isinstance(content.get("content"), list):
        return content["content"]
    for value in content.values():  # localized form: {"zh_cn": {"title": .., "content": [[..]]}}
        if isinstance(value, dict) and isinstance(value.get("content"), list):
            return value["content"]
    return []


def image_keys(msg_type: str, content: dict) -> List[str]:
    if msg_type == "image":
        return [content["image_key"]] if content.get("image_key") else []
    if msg_type == "post":
        return [e["image_key"] for para in _post_paragraphs(content) for e in (para or [])
                if isinstance(e, dict) and e.get("tag") == "img" and e.get("image_key")]
    return []


def post_text(content: dict) -> str:
    title = content.get("title") or next((v.get("title") for v in content.values()
                                          if isinstance(v, dict) and v.get("title")), "")
    parts = [title or ""] + [e.get("text") or "" for para in _post_paragraphs(content) for e in (para or [])
                             if isinstance(e, dict)]
    return "\n".join(p for p in parts if p)


def cleanup(days: int = KEEP_DAYS, now: float = None):
    now = now or time.time()
    if not INBOX.is_dir():
        return
    for d in INBOX.iterdir():
        try:
            if d.is_dir() and now - d.stat().st_mtime > days * 86400:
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
        return str(target.relative_to(HERE))
    except ValueError:
        return str(target.relative_to(INBOX.parent))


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
        return HERE / raw
    # When CLI omits saved_path, look inside the request-scoped stage directory (CLI may append an extension).
    prefix = filename
    matches = sorted(p for p in stage.iterdir() if p.name == prefix or p.name.startswith(prefix + "."))
    if len(matches) == 1:
        return matches[0]
    return stage / filename


def download(message_id: str, keys: List[str], run: Callable = _lark_json,
             max_bytes: int = None, remaining_bytes: int = None) -> List[str]:
    _valid_mid(message_id)
    if len(keys) > MAX_ATTACHMENTS:
        raise Refused("too_many_files")
    cap = IMAGE_CAP if max_bytes is None else max_bytes
    budget = TOTAL_ATTACH_CAP if remaining_bytes is None else remaining_bytes
    if budget <= 0 and keys:
        raise Refused("attachments_too_large")
    cleanup()
    day = time.strftime("%Y%m%d")
    _ensure_private_dir(INBOX)
    folder = INBOX / day
    _ensure_private_dir(folder)
    stage = _make_stage_dir(folder)
    paths, committed, extra_cleanup, total = [], [], [], 0
    inbox_root = INBOX.resolve()
    stage_root = stage.resolve()
    try:
        for i, key in enumerate(keys, 1):
            stem = f"{message_id}-{i}"
            rel = _stage_rel(stage, stem)  # lark-cli writes only cwd-relative paths; it adds ext
            try:
                out = run(["im", "+messages-resources-download", "--as", "bot", "--message-id", message_id,
                           "--file-key", key, "--type", "image", "--output", rel])
            except RuntimeError as exc:
                if "234037" in str(exc):
                    raise Refused("file_too_large")
                raise
            if out is not None and not isinstance(out, dict):
                raise RuntimeError("malformed_download_response")
            data = (out or {}).get("data")
            if data is not None and not isinstance(data, dict):
                raise RuntimeError("malformed_download_response")
            saved = (data or {}).get("saved_path")
            disk_path = _resolve_downloaded(saved, stage, stem)
            if disk_path.exists() or disk_path.is_symlink() or run is _lark_json:
                allowed_root = stage_root if run is _lark_json else inbox_root
                if disk_path.is_symlink() or allowed_root not in disk_path.resolve().parents:
                    raise Refused("download_outside_inbox")
                if stage_root not in disk_path.resolve().parents:
                    extra_cleanup.append(disk_path)
                try:
                    fd = os.open(disk_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    try:
                        st = os.fstat(fd)
                        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                            raise Refused("download_outside_inbox")
                        os.fchmod(fd, 0o600)
                        size = st.st_size
                    finally:
                        os.close(fd)
                except Refused:
                    raise
                except OSError as exc:
                    raise RuntimeError(f"downloaded image unreadable: {exc!r}")
                if size > cap:
                    raise Refused("image_too_large")
                if total + size > budget:
                    raise Refused("attachments_too_large")
                total += size
                final = folder / f"{message_id}-{i}{disk_path.suffix}"
                os.replace(disk_path, final)
                committed.append(final)
                paths.append(str(final))
            else:
                if out is None or not isinstance(saved, str) or not saved:
                    raise RuntimeError("malformed_download_response")
                paths.append(str(saved))
    except BaseException:
        _unlink_all(committed)
        _unlink_all(extra_cleanup)
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    return paths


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
    mid = _valid_mid(ref.get("message_id"))
    budget = TOTAL_ATTACH_CAP if remaining_bytes is None else remaining_bytes
    if budget <= 0:
        raise Refused("attachments_too_large")
    cleanup()
    day = time.strftime("%Y%m%d")
    _ensure_private_dir(INBOX)
    folder = INBOX / day
    _ensure_private_dir(folder)
    idx = int(ref.get("index") or 1)
    safe = ra.safe_name(ref["name"])
    stage = _make_stage_dir(folder)
    filename = f"{mid}-{idx}-{safe}"
    rel = _stage_rel(stage, filename)
    inbox_root = INBOX.resolve()
    stage_root = stage.resolve()
    committed, extra_cleanup = [], []
    try:
        try:
            out = run(["im", "+messages-resources-download", "--as", "bot", "--message-id", mid,
                       "--file-key", ref["file_key"], "--type", "file", "--output", rel], timeout=600)
        except RuntimeError as exc:
            if "234037" in str(exc):
                raise Refused("file_too_large")
            raise
        if out is not None and not isinstance(out, dict):
            raise RuntimeError("malformed_download_response")
        data = (out or {}).get("data")
        if data is not None and not isinstance(data, dict):
            raise RuntimeError("malformed_download_response")
        saved = (data or {}).get("saved_path")
        path = _resolve_downloaded(saved, stage, filename)
        allowed_root = stage_root if run is _lark_json else inbox_root
        if path.is_symlink() or allowed_root not in path.resolve().parents:
            raise Refused("download_outside_inbox")
        if stage_root not in path.resolve().parents:
            extra_cleanup.append(path)
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                    raise Refused("download_outside_inbox")
                os.fchmod(fd, 0o600)
                size = st.st_size
                head = os.read(fd, 8)
            finally:
                os.close(fd)
        except Refused:
            raise
        except OSError as exc:
            raise RuntimeError(f"downloaded file unreadable: {exc!r}")
        if size > FILE_CAP:
            raise Refused("file_too_large")
        if size > budget:
            raise Refused("attachments_too_large")
        if ra.executable_bytes(head):
            raise Refused("file_refused:executable")
        final = folder / filename
        os.replace(path, final)
        committed.append(final)
        return dict(ref, path=str(final), size=size)
    except BaseException:
        _unlink_all(committed)
        _unlink_all(extra_cleanup)
        raise
    finally:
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
        p = Path(path).resolve()
        return p.is_file() and INBOX.resolve() in p.parents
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
