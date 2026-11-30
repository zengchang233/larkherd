"""Second layer: one Lark group per Claude Code session.

GroupManager is driven by bridge.py threads:
  sync()       every 60 s (or at once when spawn_session touches sync.now): herdr agents in allowlisted workspaces ->
               foreground claude PID -> ~/.claude/sessions/<pid>.json -> name / sessionId / cwd -> transcript.
               Registered sessions get a private group (owner = you, bot = manager, uuid against duplicates).
  handle()     a group message event: rules.decide(), then type into the terminal (identity re-checked first),
               keys/menu input for humans only, OK reaction once the prompt shows up in the transcript.
  tail()       every 2 s: new transcript lines -> finished turn -> reply posted back (redacted, labelled by origin);
               blocked menus are posted once.
  asks()       asks/ requests from ask.py / spawn_session.py: posted in the target's group, typed into its terminal.
Nothing here ever types into a pane that is not the same bound Claude session in an allowlisted workspace.
"""
import contextlib
import hashlib
import inspect
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, Optional

import attachments
import identity
import levels
import platforms
import quoted
import remote_agent
import server_frontdesk_exec as fdexec
import testdirs
import common
import registry
import rules
import transcript
from herdr_adapter import AdapterError

HERE = common.HERE
STORE = HERE / "groups.json"
ASKS = HERE / "asks"
SYNC_FLAG = HERE / "sync.now"
RESTART_GRACE = 120   # /model, /effort: a session being relaunched is not "missing" for this long
EXIT_GRACE = 60       # while /exit waits (up to 20 s) for the process to go, a gone session is not "vanished"
RESUME_WINDOW = 12 * 3600  # after the Mac or herdr restarted, sessions are resumed only if the bridge is up within this
SPAWNED = HERE / "spawned.json"   # sessions spawn_session.py opened: name -> {"cwd", "at"} (auto folder trust)
AUTO_TRUST_WINDOW = 30 * 60
REPLY_LIMIT = 14000
MISSING_GRACE = 30 * 60
MISSING_QUIET = 90    # a session back within this long (moved from tmux to herdr, restarted by hand) is not announced
RESUME_TOLERANCE = 5  # a group marked missing at most this long before the restart was still running then
RESUME_LIMIT, RESUME_LIMIT_WINDOW = 2, 30 * 60  # automatic resumes (one per restart, not per session) in this window
DOWN_ALERT_AFTER, DOWN_ALERT_FAILS = 180, 3  # herdr unreachable this long AND this many syncs in a row: tell the owner
HERDR_JOB = "local.lark-cc-bridge.herdr"  # autostart.HERDR_LABEL
SYNC_EVERY = 60

GROUP_HELP = (
    "这个群对应一个 Claude Code 会话。\n"
    "· @机器人 加内容：打进它的终端执行（本机群同事和机器人只能发普通文字任务；不是群主发的会注明来源）\n"
    "· 以下操作仅群主本人可用（群主发斜杠命令不用 @）：\n"
    "  · 它卡在选项上：@机器人 数字 选第几项；/type 内容 填自定义答案；/esc 取消\n"
    "  · /status 状态、模型、会话号和屏幕最后 12 行；/screen 整屏；/help 查看帮助\n"
    "  · /esc 中断  /enter 回车  /keys Down Enter 按键\n"
    "  · /compact、/clear 原样交给 Claude Code；//status、//help 发它自己的 /status、/help\n"
    "  · /bots on|off 开关机器人派活  /exit 结束会话并解散群\n"
    "  · /model 名字、/effort 级别：换这个会话的模型和推理强度（用同一个会话号重开，上下文不丢）；不带参数看当前\n"
    "  · 发图片或文件：群主先发，再 @机器人 说要做什么，10 分钟内的下一条会带上（最多 9 个，图片最大 10MB、文件最大 100MB；"
    "不收可执行程序和安装包，暂不支持视频）\n"
    "消息分三级：🔴 要你处理（红色卡片，会 @ 你：等你选、卡住、要你动手）；🟢 结果（绿色卡片，一轮做完的结论，不 @）；"
    "⚪ 记录（灰色小字，派活转贴、系统提示、中途进度，连着的会合成一条，长原文点「展开全文」看）。\n"
)


KIND_LABEL = {"claude": "Claude Code", "codex": "Codex", "agy": "agy（Antigravity）"}
KIND_HELP = (
    "这个群对应一个 {label} 会话（本机 herdr 里）。\n"
    "· @机器人 加内容：打进它的终端执行（本机群同事和机器人只能发普通文字任务；不是群主发的会注明来源）\n"
    "· 以下操作仅群主本人可用（群主发斜杠命令不用 @）：\n"
    "  · 它卡在选项上：@机器人 数字 选第几项；/type 内容 填自定义答案；/esc 取消\n"
    "  · /status 状态、模型、会话号和屏幕最后 12 行；/screen 整屏；/help 查看帮助\n"
    "  · /esc 中断  /enter 回车  /keys Down Enter 按键\n"
    "  · //命令 原样发给 {label}（如 //status、//compact）\n"
    "  · /bots on|off 开关机器人派活  /exit 结束会话并解散群\n"
    "  · /model 名字、/effort 级别：换这个会话的模型和推理强度（用同一个会话号重开，上下文不丢）；不带参数看可选项\n"
    "  · 发图片或文件：群主先发，再 @机器人 说要做什么，10 分钟内的下一条会带上（存到本机，路径写进任务里，由它自己去读；"
    "最多 9 个，图片最大 10MB、文件最大 100MB，不收可执行程序和安装包，暂不支持视频）\n"
    "消息分三级：🔴 要你处理（红色卡片，会 @ 你）；🟢 结果（绿色卡片，一轮做完的结论）；⚪ 记录（灰色小字）。\n"
)
# A remote session started straight in an ssh window (neither herdr nor tmux): the bridge can read its transcript but
# can never type into it, and it dies with the ssh connection.
BARE_WARNING = (
    "⚠️ 这个会话直接开在 ssh 窗口里：窗口一断它就会退出，群里也没法下指令。\n"
    "在手机上就能搬：在这个群里发 /move-herdr（不用 @）。桥会等它这一轮做完，在 {host} 上结束 ssh 窗口里的这个会话，"
    "确认它已经退出，再在 {host} 的 herdr 里用原会话号接回（原来的 --model、--effort 等参数照带），还是这个群。"
    "搬好后发 /input on 就能在群里派活。\n"
    "备选（在电脑上）：在原来的 ssh 窗口里等这一轮做完、对它 /exit；在 Mac 上运行 herdr --remote {host} --session {host}，"
    "新开标签页，cd {cwd}，运行 {resume}（原来的 -n、--model、--effort 一起带上）。"
)
BARE_REFUSAL = ("这个会话直接开在 ssh 窗口里（不在 herdr，也不在 tmux），桥没法往里打字，/input on 也开不了。"
                "在群里发 /move-herdr，桥会把它搬到 herdr（用原会话号接回，还是这个群）；搬好后再发 /input on。")


class _AttachmentRefused(Exception):
    """Attachment admission or byte-budget refusal: aborts delivery with no terminal writes."""


def _call_opt(fn, *args, **kw):
    """Pass optional keyword arguments only when `fn` accepts them (keeps single-arg test doubles working)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kw)
    accepted = {k: v for k, v in kw.items() if k in params}
    return fn(*args, **accepted)


def _sid_resolver(pid):
    """Native identity of the foreground claude: its sessionId, or a provisional pid identity while it still sits
    on a startup dialog (no session file yet). The adapter re-checks it before every read and keystroke."""
    info = transcript.session_file(pid)
    return ("id", info["sessionId"]) if info else ("pid", str(pid))


ALLOWED_HOOK_SOURCES = frozenset({"claude-hook"})
NOTE_LIMIT = 200    # front desk's own note shown in the group after the user's words
NOTICE_LIMIT = 600  # a front desk task without the user's words


def _short(text: str, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit] + "…（全文已送进会话）"


def frontdesk_notice(text: str, quote: str = None) -> str:
    """Group post for a front desk task: the user's own words first, the front desk's note short and after."""
    safe_text = common.redact(text or "")
    safe_quote = common.redact(quote) if quote else None
    if safe_quote:
        lines = ["↪ Lark 前台派来", f"用户原话：「{safe_quote}」"]
        note = safe_text.replace(safe_quote, "（同上）") if safe_quote in safe_text else safe_text
        if note.strip():
            lines.append("前台补充：" + _short(note, NOTE_LIMIT))
        return "\n".join(lines)
    if len(safe_text) > NOTICE_LIMIT:
        return "↪ Lark 前台派来：\n" + _short(safe_text, NOTICE_LIMIT)
    return f"↪ Lark 前台派来：\n{safe_text}"


def _first_line(text: str, limit: int = 60) -> str:
    """One line for a summary: redact full text first, then take the first sentence or line cut at `limit` chars."""
    flat = " ".join(common.redact(text or "").split())
    m = re.match(r"^(.+?[。！？!?；;]|.+?$)", flat)
    first = m.group(1) if m else flat
    return first if len(first) <= limit else first[:limit] + "…"


def frontdesk_summary(text: str, quote: str = None):
    """(one line, full text or None) for a front desk dispatch: redacts full display copies before any truncation so
    secrets spanning cut boundaries never leak partial fragments; execution text remains separate."""
    safe_text = common.redact(text or "")
    safe_quote = common.redact(quote) if quote else None
    note = safe_text.replace(safe_quote, "（同上）") if safe_quote and safe_quote in safe_text else safe_text
    if safe_quote:
        line = f"前台派活：「{_first_line(safe_quote, 80)}」"
        task = _first_line(note.replace("（同上）", ""), 50) if note.strip() else ""
        full = f"用户原话：「{safe_quote}」" + (f"\n\n前台补充：{note}" if note.strip() else "")
    else:
        line, task = f"前台派活：{_first_line(note, 80)}", ""
        full = note
    line += f" · {task}" if task and task not in line else ""
    return line, (full if len(full) > len(line) + 10 else None)


def frontdesk_body(text: str, quote: str = None) -> str:
    """What gets typed into the session: the user's words (if not already quoted) plus the full note."""
    if not quote or quote in (text or ""):
        return text
    return f"Lark 前台转达用户原话：「{quote}」\n\n{text}"


def menu_from_screen(screen: str) -> str:
    """From the separator above option 1 down to the bottom."""
    lines = screen.rstrip().splitlines()
    first = None
    for i, line in enumerate(lines):
        if re.match(r"^\s*(?:[❯>›]\s*)?1[.)]\s", line):
            first = i
    if first is None:
        return "\n".join(lines[-15:])
    start = 0
    for j in range(first, -1, -1):
        if re.match(r"^\s*[─━═\-╭╰┌└]{6,}", lines[j]):
            start = j
            break
    return "\n".join(lines[start:])


# Parts of a menu that change while it waits: Claude Code's countdown ("will automatically block this request in
# 1:29"), clocks, elapsed seconds, token counters and spinner glyphs. They must not make the same menu look new.
_MENU_TICKING = (
    re.compile(r"\b\d{1,2}(?::\d{2}){1,2}\b"),
    re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|s|m|h|secs?|mins?|seconds?|minutes?)\b", re.I),
    re.compile(r"\b\d+(?:\.\d+)?k?\s?tokens?\b", re.I),
    re.compile(r"[⠀-⣿✻✽✶✳✢◐◓◑◒]"),
)


def menu_digest(menu: str) -> str:
    """The identity of a menu for de-duplication: its text with the ticking parts blanked out."""
    for pattern in _MENU_TICKING:
        menu = pattern.sub("#", menu)
    return hashlib.sha256(menu.encode()).hexdigest()[:16]


def menu_options(screen: str):
    """(numbered, cursor_index, option_count) of the menu at the bottom of the screen, or None.

    Claude Code dialogs such as folder trust list unnumbered options with a ❯ cursor; numbered menus accept the digit.
    """
    lines = [l for l in screen.rstrip().splitlines() if l.strip()]
    cursor = [i for i, l in enumerate(lines) if re.match(r"^\s*[❯›>]\s+\S", l)]
    if not cursor:
        return None
    c = cursor[-1]
    indent = len(lines[c]) - len(lines[c].lstrip())
    if re.match(r"^\s*[❯›>]\s+\d+[.)]\s", lines[c]):
        return (True, None, None)
    start = c
    while start > 0 and re.match(r"^\s{%d,}\S" % (indent + 1), lines[start - 1]) and not re.match(r"^\s*[─━═]", lines[start - 1]):
        start -= 1
    end = c
    while end + 1 < len(lines) and re.match(r"^\s{%d,}\S" % (indent + 1), lines[end + 1]) and \
            not re.search(r"Enter to confirm|Esc to cancel|enter Confirm|↑/↓ Navigate", lines[end + 1]):
        end += 1
    return (False, c - start, end - start + 1)


_NUMBERED = re.compile(r"^\s*(?:[❯›>]\s*)?(\d+)[.)]\s+(.+?)\s*$")


def menu_labels(screen: str):
    """Texts of the options of the menu at the bottom of the screen, in order ([] if there is none)."""
    opts = menu_options(screen)
    if not opts:
        return []
    if opts[0]:
        out = []
        for line in menu_from_screen(screen).splitlines():
            m = _NUMBERED.match(line)
            if m and int(m.group(1)) == len(out) + 1:
                out.append(m.group(2))
        return out
    lines = [l for l in screen.rstrip().splitlines() if l.strip()]
    c = [i for i, l in enumerate(lines) if re.match(r"^\s*[❯›>]\s+\S", l)][-1]
    _, cursor, count = opts
    return [re.sub(r"^\s*[❯›>]?\s*", "", l).strip() for l in lines[c - cursor:c - cursor + count]]


_YES = {"yes", "y", "ok", "okay", "sure", "是", "是的", "好", "好的", "行", "可以", "同意", "确认", "确定", "信任", "对"}
_NO = {"no", "n", "否", "不", "不要", "不行", "取消", "拒绝", "退出"}
_FILLER = re.compile(r"[\s,，。.!！?？~～、:：]+|请|帮我|麻烦|就|选择|选|第|项|个|号|吧|呗|啊|呀|了|的|一下|这个|那个|"
                     r"option|choose|select|pick")


def menu_answer(text: str, labels) -> Optional[str]:
    """A reply in words -> which option (1-based, as a string), or None when it is not clear.
    "选第二项yes", "第二个", "2 yes", "yes" / "信任" (the first option starting with Yes), "no", or an option's own
    text. A number and a yes/no that disagree ("选第一项yes" when 1 is "No, exit") count as unclear."""
    t = (text or "").strip().lower()
    if not t or not labels:
        return None
    for i, label in enumerate(labels, 1):
        if t.strip(" 。.!！") in (label.lower(), "选" + label.lower()):
            return str(i)
    digits = re.findall(r"[1-9]|[一二两三四五六七八九]", t)
    if len(set(digits)) > 1:
        return None
    digit = rules.CN_DIGITS.get(digits[0], digits[0]) if digits else None
    rest = _FILLER.sub("", t.replace(digits[0], "", 1) if digits else t)
    want = "yes" if rest in _YES else "no" if rest in _NO else None if not rest else "?"
    if want == "?":
        return None
    if digit:
        if not 1 <= int(digit) <= len(labels):
            return None
        if want and not labels[int(digit) - 1].lower().startswith(want):
            return None
        return digit
    if want:
        hits = [i for i, label in enumerate(labels, 1) if label.lower().startswith(want)]
        return str(hits[0]) if hits else None
    return None


def trust_dialog_keys(screen: str, folder: str, *, remote: bool = False, home: str = None):
    """Verified key sequence to confirm folder trust for exactly `folder`, or None."""
    if not isinstance(screen, str) or not screen or not isinstance(folder, str) or not folder:
        return None
    if remote:
        return remote_agent.trust_answer(screen, folder, home=None)
    eff_home = str(home) if home else str(Path.home())
    for cand in dict.fromkeys((folder, os.path.realpath(folder))):
        keys = remote_agent.trust_answer(screen, cand, home=eff_home)
        if keys is not None:
            return keys
    return None


def trust_dialog_folder(screen: str, folder: str) -> bool:
    """Is this Claude Code's (or agy's, same wording) folder-trust dialog, for exactly this folder?"""
    return trust_dialog_keys(screen, folder, remote=False) is not None


def choice_keys(screen: str, digit: str):
    """Keys that pick option `digit` on this screen: the digit itself, or arrows + Enter for unnumbered menus."""
    opts = menu_options(screen)
    if not opts or opts[0]:
        return [digit]
    _, cursor, count = opts
    target = int(digit) - 1
    if target >= count:
        return None
    step = "down" if target > cursor else "up"
    return [step] * abs(target - cursor) + ["enter"]


def history_to_event(item: dict) -> dict:
    """GET /im/v1/messages item -> the compact event shape lark-cli consume emits (for catch-up)."""
    try:
        body = json.loads((item.get("body") or {}).get("content") or "{}")
    except ValueError:
        body = {}
    mtype = item.get("msg_type")
    text = ""
    if mtype == "text":
        text = body.get("text") or ""
    elif mtype == "post":
        parts = [body.get("title") or ""]
        for para in body.get("content") or []:
            for e in para or []:
                if e.get("tag") == "at":
                    parts.append(f"@{e.get('user_name') or ''}")
                elif e.get("text"):
                    parts.append(e["text"])
        text = " ".join(p for p in parts if p)
    sender = item.get("sender") or {}
    mentions = []
    for m in item.get("mentions") or []:
        mid = m.get("id")
        if isinstance(mid, dict):
            mid = mid.get("open_id")
        mentions.append({"id": mid, "key": m.get("key"), "name": m.get("name")})
    return {"message_id": item.get("message_id"), "chat_id": item.get("chat_id"), "chat_type": "group",
            "message_type": mtype, "content": text, "mentions": mentions,
            "sender_id": sender.get("id"), "sender_type": "user" if sender.get("sender_type") == "user" else "bot",
            "create_time": item.get("create_time"), "deleted": bool(item.get("deleted"))}


class _DualMethod:
    """Descriptor allowing both instance calls (with access to `self`'s durable stream-reset ledger)
    and class calls (`GroupManager.<method>(...)`)."""

    def __init__(self, fn):
        self._fn = fn

    def __get__(self, obj, objtype=None):
        def _bound(*args, **kwargs):
            return self._fn(obj, *args, **kwargs)
        return _bound


class GroupManager:
    def __init__(self, adapter, *, owner: str = common.USER_OPEN_ID, bot_name: str = "",
                 send: Callable = common.send, api: Callable = common.api, lark: Callable = common.lark,
                 clock: Callable = time.time, sleep: Callable = time.sleep, transcribe: Optional[Callable] = None,
                 store: Path = STORE, asks_dir: Path = ASKS, registry_path: Path = None,
                 session_file: Callable = transcript.session_file, projects_root: Path = transcript.PROJECTS,
                 log: Callable = common.log, images: Callable = None, send_card: Callable = None,
                 patch_card: Callable = None, commit_writer: Optional[Callable] = None, defer_load: bool = False,
                 still_leading: Optional[Callable[[], bool]] = None):
        self.adapter, self.owner, self.bot_name = adapter, owner, bot_name
        self.send, self.api, self.lark, self.clock, self.sleep = send, api, lark, clock, sleep
        self.transcribe, self.store, self.asks_dir = transcribe, Path(store), Path(asks_dir)
        self.registry_path, self.session_file, self.projects_root, self.log = (
            Path(registry_path or registry.PATH), session_file, Path(projects_root), log)
        self._commit_writer = commit_writer
        self.still_leading = still_leading
        self._leader_lost_exc = AdapterError
        self._bg_lock = threading.Lock()
        self._bg_closed = False
        self._bg_threads = []
        self._asks_lock = threading.Lock()
        self._tail_io_lock = threading.Lock()
        self._catchup_lock = threading.Lock()
        self._catchup_cursors: Dict[str, dict] = {}
        self._catchup_state_lock = None
        self._catchup_persist_fn = None
        self._closing_inflight = set()
        self._creating_inflight = set()
        self._batch_inflight = set()
        self._tracker_batch_applied: Dict[str, str] = {}
        self._unpersisted_tracker_progress: Dict[str, tuple] = {}
        self._batch_tail_epoch: Dict[str, tuple] = {}
        self._tail_synced_epoch: Dict[str, tuple] = {}
        self._reset_ledger_lock = threading.Lock()
        self._pending_reset_lock = threading.Lock()
        self._pending_reset_publishes: Dict[str, dict] = {}
        self._authoritative_reset_id: Dict[str, Optional[str]] = {}
        self._bound_tail_observers: Dict[str, tuple] = {}
        self._recorded_reset_ids: set = set()
        self._stream_reset_seq: Dict[str, int] = {}
        self._reset_ledger_pending: bool = False
        self._reset_ledger_error: Optional[str] = None
        self._pending_tail_resends: list = []
        self._unpublished_batch_ids: set = set()
        self._inflight_prompt_ops: Dict[str, set] = {}
        self.images = images or attachments.images_of  # message id -> local paths of its pictures
        self.download_images = attachments.download     # message id, keys -> local paths (with byte caps)
        self.image_refs = attachments.image_refs        # message id -> references a remote host fetches itself
        self.file_ref = attachments.file_ref            # message id -> its file as a reference (nothing downloaded)
        self.post_files = attachments.post_file_refs    # message id -> (files inside a post, refused), nothing downloaded
        self.download_file = attachments.download_file  # reference -> downloaded into router/inbox (local sessions)
        self.cleanup_test = testdirs.cleanup             # (folder, host) -> removes a finished test session's folder
        self.close_tab = testdirs.close_herdr_tab        # pane id -> closes the herdr tab a test session leaves
        self.background = self._spawn_bg
        self.style = None  # group_style.Style (avatar and Lark tags); set by bridge.py / server_bridge.py
        self.pending_images: Dict[str, tuple] = {}       # chat id -> (paths, when): the owner's, for the next task
        self.lock = threading.RLock()
        # message levels (levels.py): cards when a card sender is given (bridge.py), plain text otherwise
        self.poster = levels.Poster(send, send_card, patch_card, owner=owner, root=self.store.parent / "grouplog",
                                    clock=clock, log=log)
        self.repeats = levels.repeats  # (notes, reply) -> the final reply only repeats this turn's notify.py posts
        data = {} if defer_load else (common.read_json(self.store, {}) or {})
        self.groups: Dict[str, dict] = data.get("groups", {})
        self.bot_open_id = data.get("bot_open_id", "")
        self.limiter = rules.BotLimiter(clock=clock)
        self.limiter.load(data.get("limiter"))
        self.resumed_boot = data.get("resumed_boot")   # boot time whose sessions were resumed (None: never ran)
        self.resumed_herdr = data.get("resumed_herdr")  # herdr server fingerprint already handled (None: never ran)
        self.resume_history = list(data.get("resume_history") or [])  # when automatic resumes started
        self.down_since, self.down_fails, self.down_alerted = None, 0, False  # local herdr unreachable
        self.up_note = None  # "herdr is back" for the owner, sent alone or with the resume list
        self.boot_time = boot_time
        self.sid_running = session_running
        self.bindings = {}
        self._binding_gen: Dict[str, int] = {}
        self._sync_gen = 0
        self._committed_sync_gen = 0
        self._next_incarnation = 0
        self._group_incarnation: Dict[str, int] = {}
        self._group_rev: Dict[str, int] = {}
        self._instance_id = uuid.uuid4().hex[:12]
        self.tails: Dict[str, transcript.Tail] = {}
        self.trackers: Dict[str, transcript.TurnTracker] = {}
        self.members_cache: Dict[str, tuple] = {}
        self.last_create = 0.0
        self.last_sync = 0.0
        self.warned = set()
        self._init_group_versions_locked()
        migrated = (self._migrate_pending_all() | self._migrate_start_argv_all()) if not defer_load else False
        if not defer_load:
            self._reconcile_persisted_resets_locked(can_flush_pending=False)
        if not defer_load and migrated and self.store.exists():
            self.save()

    def _spawn_bg(self, fn):
        with self._bg_lock:
            if self._bg_closed:
                return None
            self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
            t = threading.Thread(target=fn, daemon=True)
            self._bg_threads.append(t)
            t.start()
            return t

    @staticmethod
    def _normalize_pending_batches_locked(g: dict) -> None:
        if not isinstance(g, dict):
            return
        extra = g.get("pending_batches_extra")
        if extra is not None:
            if not isinstance(extra, list):
                g.pop("pending_batches_extra", None)
                extra = None
            else:
                extra = [b for b in extra if isinstance(b, dict)]
                if extra:
                    g["pending_batches_extra"] = extra
                else:
                    g.pop("pending_batches_extra", None)
                    extra = None
        if not isinstance(g.get("pending_batch"), dict):
            g.pop("pending_batch", None)
            if extra:
                g["pending_batch"] = extra.pop(0)
                if not extra:
                    g.pop("pending_batches_extra", None)

    @staticmethod
    def _iter_group_pending_batches(g: dict) -> list:
        out = []
        if not isinstance(g, dict):
            return out
        pb = g.get("pending_batch")
        if isinstance(pb, dict):
            out.append(pb)
        extra = g.get("pending_batches_extra")
        if isinstance(extra, list):
            for eb in extra:
                if isinstance(eb, dict):
                    out.append(eb)
        return out

    @staticmethod
    def _same_hydrated_stream(old_g, new_g) -> bool:
        if not isinstance(old_g, dict) or not isinstance(new_g, dict):
            return False
        if old_g.get("status") != "active" or new_g.get("status") != "active":
            return False
        old_tr = old_g.get("transcript") or ""
        new_tr = new_g.get("transcript") or ""
        if not old_tr or old_tr != new_tr:
            return False
        if (old_g.get("session_id") or "") != (new_g.get("session_id") or ""):
            return False
        if (old_g.get("chat_id") or "") != (new_g.get("chat_id") or ""):
            return False
        if old_g.get("created") != new_g.get("created"):
            return False
        return True

    @staticmethod
    def _batch_provenance_key(batch: dict) -> tuple:
        return (
            batch.get("transcript") or "",
            batch.get("session_id") or "",
            batch.get("fgen") or None,
            batch.get("reset_id") or None,
        )

    @staticmethod
    def _group_provenance_key(g: dict) -> tuple:
        return (
            g.get("transcript") or "",
            g.get("session_id") or "",
            g.get("fgen") or None,
            g.get("checkpoint_reset_id") or None,
        )

    @staticmethod
    def _output_source_role(item: dict) -> str:
        if item.get("kind") == "model_note":
            return "model_note"
        return "turn"

    @staticmethod
    def _is_flush_batch(batch: dict) -> bool:
        if batch.get("source_flush"):
            return True
        if batch.get("entry_count") == 0:
            s_off = batch.get("start_offset")
            e_off = batch.get("offset")
            if (isinstance(s_off, int) and not isinstance(s_off, bool)
                    and isinstance(e_off, int) and not isinstance(e_off, bool)
                    and s_off == e_off):
                return True
        return False

    def _reconcile_pending_batches_locked(self, key: str, g: dict, *, old_g: Optional[dict] = None,
                                          authoritative_ids: Optional[set] = None) -> bool:
        """Reconcile queued pending batches on `g` against authoritative committed checkpoint coverage
        and preceding queued batches using verified `(transcript, session_id, fgen, reset_id, source_end, role)`
        provenance. Batches in `authoritative_ids` were already persisted alongside `g["offset"]` in the
        authoritative snapshot and are not retired against that same `g["offset"]`. Retires wholly covered
        outputs before any external send, trims partially overlapping batches at source-output granularity,
        preserves uncovered and superseded pre-reset outputs, and never deduplicates by reply text equality.
        Returns True if any batch or output list changed."""
        if not isinstance(g, dict):
            return False
        self._normalize_pending_batches_locked(g)
        batches = self._iter_group_pending_batches(g)
        if not batches:
            return False
        auth_ids = set(authoritative_ids) if authoritative_ids else set()
        g_prov = self._group_provenance_key(g)
        g_off = g.get("offset")
        g_off_int = g_off if isinstance(g_off, int) and not isinstance(g_off, bool) else None
        unpub = self.__dict__.setdefault("_unpublished_batch_ids", set())
        preceding_keys: Dict[tuple, set] = {}
        preceding_ranges: Dict[tuple, list] = {}
        kept_batches = []
        changed = False
        old_had_active_ts = bool(
            isinstance(old_g, dict) and isinstance(old_g.get("tracker_state"), dict)
            and isinstance(old_g["tracker_state"].get("state"), dict)
            and old_g["tracker_state"]["state"].get("active") is True
        )
        new_has_active_ts = bool(
            isinstance(g.get("tracker_state"), dict)
            and isinstance(g["tracker_state"].get("state"), dict)
            and g["tracker_state"]["state"].get("active") is True
        )

        for b_idx, batch in enumerate(batches):
            bid = batch.get("id")
            outs = batch.get("outputs")
            if not isinstance(outs, list):
                kept_batches.append(batch)
                continue
            b_prov = self._batch_provenance_key(batch)
            is_sr = bool(batch.get("stream_reset"))
            is_auth_snap = bool(bid and bid in auth_ids)
            matches_group = (not is_sr and not is_auth_snap and b_prov == g_prov)
            b_scope = (b_prov, is_sr)
            is_flush = self._is_flush_batch(batch)
            b_off = batch.get("offset")
            b_off_int = b_off if isinstance(b_off, int) and not isinstance(b_off, bool) else None
            b_start = batch.get("start_offset")
            b_start_int = b_start if isinstance(b_start, int) and not isinstance(b_start, bool) else None
            prev_keys = preceding_keys.setdefault(b_scope, set())
            prev_ranges = preceding_ranges.setdefault(b_scope, [])

            if is_flush:
                flush_covered = False
                if b_off_int is not None:
                    if (b_off_int, "turn", True) in prev_keys:
                        flush_covered = True
                    elif any(re_off > b_off_int for _rs, re_off in prev_ranges):
                        flush_covered = True
                    elif matches_group and g_off_int is not None and g_off_int > b_off_int:
                        flush_covered = True
                    elif (matches_group and old_g is not None and g_off_int == b_off_int
                          and old_had_active_ts and not new_has_active_ts and b_idx == 0):
                        flush_covered = True
                if flush_covered:
                    changed = True
                    if bid:
                        unpub.discard(bid)
                    if self._tracker_batch_applied.get(key) == bid:
                        self._tracker_batch_applied.pop(key, None)
                    ep = self._batch_tail_epoch.get(key)
                    if ep and ep[0] == bid:
                        self._batch_tail_epoch.pop(key, None)
                    continue
                kept_batches.append(batch)
                if b_off_int is not None:
                    prev_keys.add((b_off_int, "turn", True))
                continue

            new_outs = []
            max_retired_end = None
            max_retired_entry_count = None
            dropped_any = False
            for it in outs:
                if not isinstance(it, dict):
                    new_outs.append(it)
                    continue
                role = self._output_source_role(it)
                it_end = it.get("source_end")
                it_end_int = it_end if isinstance(it_end, int) and not isinstance(it_end, bool) else None
                it_flush = bool(it.get("source_flush"))
                covered = False
                if it_end_int is not None:
                    if (it_end_int, role, it_flush) in prev_keys:
                        covered = True
                    elif any(rs < it_end_int <= re_off for rs, re_off in prev_ranges):
                        covered = True
                    elif matches_group and g_off_int is not None and it_end_int <= g_off_int:
                        covered = True
                else:
                    if b_off_int is not None:
                        if any(rs < b_off_int <= re_off for rs, re_off in prev_ranges):
                            covered = True
                        elif matches_group and g_off_int is not None and b_off_int <= g_off_int:
                            covered = True
                if covered:
                    dropped_any = True
                    if it_end_int is not None and (max_retired_end is None or it_end_int > max_retired_end):
                        max_retired_end = it_end_int
                        sec = it.get("source_entry_count")
                        max_retired_entry_count = sec if isinstance(sec, int) and not isinstance(sec, bool) else None
                else:
                    new_outs.append(it)

            if not new_outs:
                changed = True
                if bid:
                    unpub.discard(bid)
                if self._tracker_batch_applied.get(key) == bid:
                    self._tracker_batch_applied.pop(key, None)
                ep = self._batch_tail_epoch.get(key)
                if ep and ep[0] == bid:
                    self._batch_tail_epoch.pop(key, None)
                continue

            if dropped_any:
                changed = True
                batch["outputs"] = new_outs
                cut_candidates = []
                if matches_group and g_off_int is not None:
                    cut_candidates.append(g_off_int)
                for rs, re_off in prev_ranges:
                    if b_off_int is None or re_off <= b_off_int:
                        cut_candidates.append(re_off)
                if max_retired_end is not None:
                    cut_candidates.append(max_retired_end)
                cut_off = max(cut_candidates) if cut_candidates else None
                if cut_off is not None and (b_start_int is None or cut_off > b_start_int):
                    batch["start_offset"] = cut_off
                    if (max_retired_end is not None and cut_off == max_retired_end
                            and isinstance(batch.get("entry_count"), int)
                            and not isinstance(batch.get("entry_count"), bool)
                            and max_retired_entry_count is not None):
                        batch["entry_count"] = max(0, batch["entry_count"] - max_retired_entry_count)
                    else:
                        batch["entry_count"] = None
                if bid:
                    unpub.add(bid)

            kept_batches.append(batch)
            for it in new_outs:
                if not isinstance(it, dict):
                    continue
                it_end = it.get("source_end")
                if isinstance(it_end, int) and not isinstance(it_end, bool):
                    prev_keys.add((it_end, self._output_source_role(it), bool(it.get("source_flush"))))
            cur_start = batch.get("start_offset")
            cur_start_int = cur_start if isinstance(cur_start, int) and not isinstance(cur_start, bool) else 0
            if b_off_int is not None and b_off_int > cur_start_int:
                prev_ranges.append((cur_start_int, b_off_int))

        if changed:
            if kept_batches:
                g["pending_batch"] = kept_batches[0]
                if len(kept_batches) > 1:
                    g["pending_batches_extra"] = kept_batches[1:]
                else:
                    g.pop("pending_batches_extra", None)
            else:
                g.pop("pending_batch", None)
                g.pop("pending_batches_extra", None)
        return changed

    def _sync_retained_tail_to_snapshot_locked(self, key: str, g: dict) -> None:
        """Align a retained same-provenance attached reader to the authoritative snapshot offset
        after hydration without acquiring reset-ledger locks or doing network I/O."""
        if not isinstance(g, dict) or g.get("status") != "active":
            return
        if self.__dict__.get("_reset_ledger_pending"):
            return
        live_tail = self.tails.get(key)
        if live_tail is None:
            return
        sk = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
        if sk and self._get_pending_reset_publish(sk) is not None:
            return
        if key in self.__dict__.get("_unpersisted_tracker_progress", {}):
            return
        g_off = g.get("offset")
        if not isinstance(g_off, int) or isinstance(g_off, bool):
            return
        fs = self._tail_fence_state(live_tail)
        if fs is None:
            return
        g_fg = g.get("fgen") or None
        g_rid = g.get("checkpoint_reset_id") or None
        t_fg = fs[5] or None
        t_rid = fs[4] or None
        if t_fg != g_fg or t_rid != g_rid:
            return
        t_off = getattr(live_tail, "offset", None)
        if not isinstance(t_off, int) or isinstance(t_off, bool):
            return
        # If a surviving same-provenance pending batch still owns progress up to/past `t_off`, keep `live_tail`.
        g_prov = self._group_provenance_key(g)
        for pb in self._iter_group_pending_batches(g):
            if not pb.get("stream_reset") and self._batch_provenance_key(pb) == g_prov:
                pb_off = pb.get("offset")
                if isinstance(pb_off, int) and not isinstance(pb_off, bool) and pb_off >= t_off:
                    return
        if g_off >= t_off:
            if hasattr(live_tail, "commit_advance_checkpoint"):
                ok_c, req, fs_c = live_tail.commit_advance_checkpoint(
                    g_off, fgen=g_fg, expected_reset_epoch=fs[0],
                )
                if ok_c:
                    fs_norm = self._normalize_fence_state(fs_c, live_tail) or fs
                    self.__dict__.setdefault("_tail_synced_epoch", {})[key] = (id(live_tail), fs_norm[0])
                    if req is not None:
                        self.__dict__.setdefault("_pending_tail_resends", []).append((live_tail, req, fs_norm[0]))
                    if g_off > t_off:
                        self._tracker_batch_applied.pop(key, None)
                        live_tr = self.trackers.get(key)
                        if live_tr is not None and hasattr(live_tr, "_reset"):
                            live_tr._reset()
                            ts = g.get("tracker_state")
                            if (isinstance(ts, dict) and ts.get("version") == 1
                                    and (ts.get("reset_id") or None) == g_rid
                                    and ts.get("transcript", "") == (g.get("transcript") or "")
                                    and ts.get("session_id", "") == (g.get("session_id") or "")
                                    and ts.get("offset") == g_off
                                    and (not ts.get("fgen") or ts.get("fgen") == g_fg)
                                    and hasattr(live_tr, "restore")):
                                live_tr.restore(ts.get("state"))
        else:
            # Snapshot is behind `live_tail.offset` with no surviving covering batch (e.g. a batch whose
            # completed turns were already covered was retired, leaving trailing unfinished bytes ahead of
            # `g_off`): rewind `live_tail` cleanly to `g_off` so those bytes are re-read without duplication.
            if hasattr(live_tail, "reconcile_reset"):
                res = _call_opt(
                    live_tail.reconcile_reset,
                    g_off, g_fg,
                    reset_id=g_rid,
                    expected_epoch=fs[0],
                    expected_reset_id=fs[4],
                    expected_reset_seq=fs[6],
                )
                if isinstance(res, tuple) and len(res) >= 3 and res[0]:
                    req, fs_after = res[1], res[2]
                    fs_norm = self._normalize_fence_state(fs_after, live_tail)
                    ap_ep = fs_norm[0] if fs_norm is not None else None
                    if ap_ep is not None:
                        self.__dict__.setdefault("_tail_synced_epoch", {})[key] = (id(live_tail), ap_ep)
                    if req is not None:
                        self.__dict__.setdefault("_pending_tail_resends", []).append((live_tail, req, ap_ep))
                    self._tracker_batch_applied.pop(key, None)
                    live_tr = self.trackers.get(key)
                    if live_tr is not None and hasattr(live_tr, "_reset"):
                        live_tr._reset()
                        ts = g.get("tracker_state")
                        if (isinstance(ts, dict) and ts.get("version") == 1
                                and (ts.get("reset_id") or None) == g_rid
                                and ts.get("transcript", "") == (g.get("transcript") or "")
                                and ts.get("session_id", "") == (g.get("session_id") or "")
                                and ts.get("offset") == g_off
                                and (not ts.get("fgen") or ts.get("fgen") == g_fg)
                                and hasattr(live_tr, "restore")):
                            live_tr.restore(ts.get("state"))

    def load_snapshot(self, data: dict):
        """Hydrate full groups.json state in memory (used by server promotion under the shared fence).
        Remains strictly read-only with respect to reset-ledger locks/I/O while preserving uncovered
        unpublished completed-output batches and unresolved pending reset observations for retained
        identical streams."""
        with self.lock:
            old_groups = dict(self.groups) if isinstance(self.groups, dict) else {}
            old_unpub = set(self.__dict__.get("_unpublished_batch_ids") or ())
            old_applied = dict(self.__dict__.get("_tracker_batch_applied") or {})
            old_batch_ep = dict(self.__dict__.get("_batch_tail_epoch") or {})
            old_prog = dict(self.__dict__.get("_unpersisted_tracker_progress") or {})
            captured_batches: Dict[str, list] = {}
            if old_unpub:
                for _ok, _og in old_groups.items():
                    if not isinstance(_og, dict) or _og.get("status") != "active":
                        continue
                    _local_unpub = []
                    for _b in self._iter_group_pending_batches(_og):
                        _bid = _b.get("id")
                        if _bid and _bid in old_unpub:
                            _local_unpub.append(json.loads(json.dumps(_b)))
                    if _local_unpub:
                        captured_batches[_ok] = _local_unpub

            data = data if isinstance(data, dict) else {}
            groups_val = data.get("groups")
            self.groups = ({k: dict(v) if isinstance(v, dict) else v for k, v in groups_val.items()}
                           if isinstance(groups_val, dict) else {})
            self.bot_open_id = data.get("bot_open_id") or ""
            self.limiter = rules.BotLimiter(clock=self.clock)
            self.limiter.load(data.get("limiter"))
            self.resumed_boot = data.get("resumed_boot")
            self.resumed_herdr = data.get("resumed_herdr")
            self.resume_history = list(data.get("resume_history") or [])
            self._group_incarnation = {}
            self._group_rev = {}
            self._batch_inflight = set()
            self._tracker_batch_applied = {}
            self._unpersisted_tracker_progress = {}
            self._batch_tail_epoch = {}
            self._tail_synced_epoch = {}
            self._bound_tail_observers = {}
            self._recorded_reset_ids = set()
            self._stream_reset_seq = {}
            retained_skeys = set()
            for _k, _gv in self.groups.items():
                if isinstance(_gv, dict):
                    self._normalize_pending_batches_locked(_gv)
                if isinstance(_gv, dict) and _gv.get("status") == "active" and _k in self.tails:
                    _old_g = old_groups.get(_k)
                    if _old_g is None or self._same_hydrated_stream(_old_g, _gv):
                        _sk = self._stream_reset_key(_gv.get("transcript"), _gv.get("session_id"))
                        if _sk:
                            retained_skeys.add(_sk)
            with self._pending_reset_lock_obj():
                old_pending = self.__dict__.get("_pending_reset_publishes")
                if isinstance(old_pending, dict) and retained_skeys:
                    self._pending_reset_publishes = {
                        sk: dict(rec) for sk, rec in old_pending.items() if sk in retained_skeys
                    }
                else:
                    self._pending_reset_publishes = {}
                old_auth = self.__dict__.get("_authoritative_reset_id")
                if isinstance(old_auth, dict) and retained_skeys:
                    self._authoritative_reset_id = {
                        sk: rid for sk, rid in old_auth.items() if sk in retained_skeys
                    }
                else:
                    self._authoritative_reset_id = {}
            self._reset_ledger_pending = False
            self._reset_ledger_error = None
            self._pending_tail_resends = []
            self._unpublished_batch_ids = set()
            self._inflight_prompt_ops = {}
            # Reattach unpublished local batches, immediately reconcile against authoritative committed
            # coverage and snapshot batches, and preserve matching same-reset unfinished progress.
            for _k, _gv in self.groups.items():
                _og = old_groups.get(_k)
                if not self._same_hydrated_stream(_og, _gv):
                    continue
                auth_snap_ids = {
                    b.get("id") for b in self._iter_group_pending_batches(_gv) if b.get("id")
                }
                _reattach = captured_batches.get(_k)
                if _reattach:
                    existing_ids = set(auth_snap_ids)
                    for _b in _reattach:
                        _bid = _b.get("id")
                        if not _bid or _bid in existing_ids:
                            continue
                        if _gv.get("checkpoint_reset_id") and _b.get("reset_id") != _gv.get("checkpoint_reset_id"):
                            _sk_b = self._stream_reset_key(_gv.get("transcript"), _gv.get("session_id"))
                            _pend_b = self._get_pending_reset_publish(_sk_b)
                            if not (_pend_b is not None and _b.get("reset_id") and _pend_b.get("reset_id") == _b.get("reset_id")):
                                _b["stream_reset"] = True
                                _b["tracker_state_after"] = None
                        if not isinstance(_gv.get("pending_batch"), dict):
                            _gv["pending_batch"] = _b
                        else:
                            _gv.setdefault("pending_batches_extra", []).append(_b)
                        existing_ids.add(_bid)
                        self._unpublished_batch_ids.add(_bid)
                self._reconcile_pending_batches_locked(
                    _k, _gv, old_g=_og, authoritative_ids=auth_snap_ids,
                )
                _head = _gv.get("pending_batch")
                if isinstance(_head, dict) and _head.get("id"):
                    _hid = _head["id"]
                    if old_applied.get(_k) == _hid:
                        self._tracker_batch_applied[_k] = _hid
                    _ep = old_batch_ep.get(_k)
                    _lt = self.tails.get(_k)
                    if _ep and _lt is not None and _ep[0] == _hid and _ep[1] == id(_lt):
                        self._batch_tail_epoch[_k] = _ep
                _p = old_prog.get(_k)
                _lt = self.tails.get(_k)
                if isinstance(_p, tuple) and len(_p) >= 5 and _lt is not None and _p[0] == id(_lt):
                    _fs_p = self._tail_fence_state(_lt)
                    _sk_p = self._stream_reset_key(_gv.get("transcript"), _gv.get("session_id"))
                    _pend_p = self._get_pending_reset_publish(_sk_p)
                    _snap_ahead = (
                        _gv.get("checkpoint_reset_id") == _p[2]
                        and isinstance(_gv.get("offset"), int) and isinstance(_p[3], int)
                        and _gv["offset"] >= _p[3]
                    )
                    if (not _snap_ahead and _fs_p is not None and _fs_p[0] == _p[1]
                            and (not _p[2] or _fs_p[4] == _p[2])
                            and (_gv.get("checkpoint_reset_id") == _p[2]
                                 or (_pend_p is not None and _pend_p.get("reset_id") == _p[2]))):
                        self._unpersisted_tracker_progress[_k] = _p
            for _g in self.groups.values():
                if isinstance(_g, dict):
                    _g.pop("resume_op_token", None)
            self._init_group_versions_locked()
            self._migrate_pending_all()
            self._migrate_start_argv_all()
            _, resends_ls = self._reconcile_persisted_resets_locked(can_flush_pending=False)
            if resends_ls:
                self._pending_tail_resends.extend(resends_ls)
            for _k, _gv in self.groups.items():
                if isinstance(_gv, dict) and _gv.get("status") == "active":
                    self._sync_retained_tail_to_snapshot_locked(_k, _gv)

    def set_owner(self, owner: str):
        with self.lock:
            self.owner = owner
            if self.poster is not None:
                self.poster.owner = owner
        backend = getattr(getattr(self.adapter, "remote", None), "backend", None)
        if backend is not None:
            backend.owner = owner

    def set_leader_check(self, check_fn: Optional[Callable[[], bool]], lost_exc=AdapterError):
        with self.lock:
            self.still_leading = check_fn
            self._leader_lost_exc = lost_exc or AdapterError

    def _check_leading_or_raise(self) -> None:
        check_fn = self.still_leading
        if check_fn is not None and not check_fn():
            exc_cls = self._leader_lost_exc or AdapterError
            raise exc_cls("leadership_lost")

    def groups_snapshot(self) -> dict:
        with self.lock:
            return {k: dict(v) for k, v in self.groups.items() if isinstance(v, dict)}

    def stop_and_join(self, timeout: float = 10.0) -> bool:
        ok = True
        eff = 10.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + eff
        with self._bg_lock:
            self._bg_closed = True
            threads = list(self._bg_threads)
        if self.style is not None and hasattr(self.style, "stop_and_join"):
            rem = max(0.0, deadline - time.monotonic())
            try:
                if self.style.stop_and_join(timeout=rem) is False:
                    ok = False
            except TypeError:
                try:
                    if self.style.stop_and_join() is False:
                        ok = False
                except Exception:
                    ok = False
            except Exception:
                ok = False
        backend = getattr(getattr(self.adapter, "remote", None), "backend", None)
        if backend is not None and hasattr(backend, "stop_and_join"):
            rem = max(0.0, deadline - time.monotonic())
            try:
                if backend.stop_and_join(timeout=rem) is False:
                    ok = False
            except TypeError:
                try:
                    if backend.stop_and_join() is False:
                        ok = False
                except Exception:
                    ok = False
            except Exception:
                ok = False
        cur = threading.current_thread()
        for t in threads:
            if t is not cur and t.ident is not None:
                try:
                    t.join(timeout=max(0.0, deadline - time.monotonic()))
                    if t.is_alive():
                        ok = False
                except Exception:
                    ok = False
        return ok

    @staticmethod
    def _migrate_pending_entry(entry) -> bool:
        """Idempotently replace legacy plaintext `probe` with irreversible prefix digest metadata and strip any
        untrusted `preview` derived from truncated legacy probes. Never promotes a prefix digest to
        `prompt_full_sha256`."""
        if not isinstance(entry, dict):
            return False
        changed = False
        if "probe" in entry:
            raw_probe = entry.pop("probe", None)
            changed = True
            if isinstance(raw_probe, str):
                norm = remote_agent.normalize_prompt(raw_probe)
                if (norm and not entry.get("prompt_full_sha256") and not entry.get("probe_sha256")
                        and not entry.get("legacy_probe_sha256")):
                    entry["legacy_probe_sha256"] = hashlib.sha256(norm.encode("utf-8")).hexdigest()
                    entry["legacy_probe_len"] = len(norm)
            if "preview" in entry:
                entry.pop("preview", None)
        elif entry.get("legacy_probe_sha256") and "preview" in entry:
            entry.pop("preview", None)
            changed = True
        return changed

    @classmethod
    def _migrate_pending_list(cls, pending) -> bool:
        if not isinstance(pending, list):
            return False
        changed = False
        for entry in pending:
            if cls._migrate_pending_entry(entry):
                changed = True
        return changed

    def _migrate_pending_all(self) -> bool:
        changed = False
        for g in self.groups.values():
            if isinstance(g, dict) and self._migrate_pending_list(g.get("pending")):
                changed = True
        return changed

    @staticmethod
    def _migrate_start_argv_group(g) -> bool:
        """Sanitize any stored start_argv so raw prompts, secrets, or unsupported flags never persist on disk."""
        if not isinstance(g, dict) or "start_argv" not in g:
            return False
        raw = g.get("start_argv")
        if raw is None:
            g.pop("start_argv", None)
            return True
        kind = g.get("kind") or "claude"
        canon, perm_info, refusal = sanitize_start_argv(kind, raw)
        if refusal:
            g.pop("start_argv", None)
            g.pop("permission_provenance", None)
            g["start_argv_refused"] = refusal
            return True
        changed = False
        if canon != raw:
            g["start_argv"] = canon
            changed = True
        prov = g.get("permission_provenance")
        if prov is not None and not _provenance_matches(prov, kind, perm_info, sid=g.get("session_id")):
            g.pop("start_argv", None)
            g.pop("permission_provenance", None)
            g["start_argv_refused"] = "conflicting_permission_provenance"
            return True
        return changed

    def _migrate_start_argv_all(self) -> bool:
        changed = False
        for g in self.groups.values():
            if self._migrate_start_argv_group(g):
                changed = True
        return changed

    def _init_group_versions_locked(self) -> None:
        inc_map = self.__dict__.setdefault("_group_incarnation", {})
        rev_map = self.__dict__.setdefault("_group_rev", {})
        next_inc = int(self.__dict__.get("_next_incarnation", 0))
        for key in list(self.groups.keys()):
            if key not in inc_map:
                next_inc += 1
                inc_map[key] = next_inc
            rev_map.setdefault(key, 1)
        self._next_incarnation = next_inc

    def _ensure_incarnation_locked(self, key: str, *, fresh: bool = False) -> int:
        inc_map = self.__dict__.setdefault("_group_incarnation", {})
        rev_map = self.__dict__.setdefault("_group_rev", {})
        if fresh or key not in inc_map:
            next_inc = int(self.__dict__.get("_next_incarnation", 0)) + 1
            self._next_incarnation = next_inc
            inc_map[key] = next_inc
            rev_map[key] = int(rev_map.get(key, 0)) + 1
            return next_inc
        rev_map.setdefault(key, 1)
        return int(inc_map[key])

    def _bump_group_rev_locked(self, key: str) -> int:
        rev_map = self.__dict__.setdefault("_group_rev", {})
        rev = int(rev_map.get(key, 0)) + 1
        rev_map[key] = rev
        return rev

    def _group_snapshot_version_locked(self, key: str, g: Optional[dict]) -> tuple:
        if g is None:
            return (None, None, 0, self._binding_gen_locked(key), None, None, None, None, None)
        inc = self._ensure_incarnation_locked(key)
        rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
        tail_obj = self.tails.get(key)
        return (
            id(g),
            inc,
            rev,
            self._binding_gen_locked(key),
            g.get("status"),
            g.get("session_id"),
            g.get("transcript"),
            g.get("offset"),
            id(tail_obj) if tail_obj is not None else None,
        )

    def _dissolve_token_locked(self, key: str, g: dict, *, binding=None,
                               bgen: Optional[int] = None, missing_since: Optional[int] = None) -> dict:
        inc = self._ensure_incarnation_locked(key)
        rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
        tok = {
            "group_id": id(g),
            "incarnation": inc,
            "group_rev": rev,
            "session_id": g.get("session_id") or "",
            "pid": g.get("pid"),
            "pane_id": g.get("pane_id"),
            "owner": self.owner,
        }
        if binding is not None:
            tok["binding"] = binding
        if bgen is not None:
            tok["binding_gen"] = int(bgen)
        if missing_since is not None:
            tok["missing_since"] = int(missing_since)
        return tok

    def _dissolve_token_matches_locked(self, key: str, g: dict, token: dict) -> bool:
        if not isinstance(token, dict):
            return False
        if g.get("status") != "active":
            return False
        if id(g) != token.get("group_id"):
            return False
        if self._ensure_incarnation_locked(key) != token.get("incarnation"):
            return False
        if int(self.__dict__.setdefault("_group_rev", {}).get(key, 1)) != token.get("group_rev"):
            return False
        if token.get("owner") is not None and self.owner != token.get("owner"):
            return False
        if token.get("session_id") and g.get("session_id") != token.get("session_id"):
            return False
        if token.get("pid") is not None and g.get("pid") != token.get("pid"):
            return False
        if token.get("pane_id") is not None and g.get("pane_id") != token.get("pane_id"):
            return False
        cur_b = self.bindings.get(key)
        if "missing_since" in token:
            if cur_b is not None or g.get("missing_since") != token.get("missing_since"):
                return False
        elif "binding" in token:
            expected_b = token["binding"]
            if cur_b is not None:
                if type(cur_b) is not type(expected_b) or cur_b != expected_b:
                    return False
                if token.get("binding_gen") is not None and self._binding_gen_locked(key) != token["binding_gen"]:
                    return False
        return True

    def _set_binding_locked(self, key: str, binding):
        """Retain the canonical binding object when verified identity is unchanged; advance generation only on
        an actual identity or lifecycle change."""
        bgen = self.__dict__.setdefault("_binding_gen", {})
        old = self.bindings.get(key)
        if old is not None and type(old) is type(binding) and old == binding:
            gen = bgen.setdefault(key, 1)
            return old, gen
        self.bindings[key] = binding
        gen = int(bgen.get(key, 0)) + 1
        bgen[key] = gen
        return binding, gen

    def _clear_binding_locked(self, key: str, expected=None) -> bool:
        """Remove a binding (optionally only when matching `expected`) and advance its binding generation."""
        cur = self.bindings.get(key)
        if cur is None:
            return False
        if expected is not None and (type(cur) is not type(expected) or cur != expected):
            return False
        self.bindings.pop(key, None)
        bgen = self.__dict__.setdefault("_binding_gen", {})
        bgen[key] = int(bgen.get(key, 0)) + 1
        return True

    def _binding_gen_locked(self, key: str) -> int:
        bgen = getattr(self, "_binding_gen", None)
        return int(bgen.get(key, 0)) if isinstance(bgen, dict) else 0

    def _binding_valid_locked(self, key: str, binding, expected_gen: Optional[int] = None) -> bool:
        bindings_map = getattr(self, "bindings", None)
        if bindings_map is None or binding is None:
            return False
        cur = bindings_map.get(key)
        if cur is None or type(cur) is not type(binding) or cur != binding:
            return False
        if expected_gen is not None:
            bgen = getattr(self, "_binding_gen", None)
            if isinstance(bgen, dict) and int(bgen.get(key, 0)) != expected_gen:
                return False
        return True

    @staticmethod
    def _screen_menu_digest(screen: str) -> str:
        return menu_digest(menu_from_screen(common.redact(screen or "")))

    # ------------------------------------------------------------ persistence
    RESET_LEDGER_MAX = 500

    def _reset_ledger_path(self) -> Path:
        return self.store.parent / (self.store.stem + ".resets.json")

    @staticmethod
    def _stream_reset_key(transcript_str: Optional[str], session_id: Optional[str]) -> str:
        tr = str(transcript_str or "")
        if not tr:
            return ""
        return f"{tr}\x00{session_id or ''}"

    def _load_stream_reset_ledger(self) -> tuple:
        """Checked fail-closed loader for `groups.resets.json`.
        Returns `(status, streams, reason)` where status is:
          - "missing": file genuinely does not exist (ENOENT)
          - "ok": valid regular owner-owned JSON ledger (version 1)
          - "error": unreadable, symlink/unsafe, corrupt JSON, or invalid schema."""
        lpath = self._reset_ledger_path()
        try:
            st = os.lstat(lpath)
        except FileNotFoundError:
            return ("missing", {}, "")
        except OSError as exc:
            return ("error", None, f"stat_failed:{type(exc).__name__}")
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return ("error", None, "unsafe_ledger_file")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return ("error", None, "unsafe_ledger_owner")
        try:
            raw = lpath.read_text(encoding="utf-8")
        except FileNotFoundError:
            return ("missing", {}, "")
        except OSError as exc:
            return ("error", None, f"read_failed:{type(exc).__name__}")
        try:
            data = json.loads(raw)
        except ValueError as exc:
            return ("error", None, f"corrupt_json:{type(exc).__name__}")
        if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("streams"), dict):
            return ("error", None, "invalid_schema")
        streams = {}
        for skey, entry in data["streams"].items():
            if not isinstance(skey, str) or not skey or not isinstance(entry, dict):
                return ("error", None, "invalid_stream_entry")
            rid = entry.get("reset_id")
            if not isinstance(rid, str) or not rid:
                return ("error", None, "invalid_reset_id")
            roff = entry.get("reset_offset")
            if roff is not None and (isinstance(roff, bool) or not isinstance(roff, int) or roff < 0):
                return ("error", None, "invalid_reset_offset")
            rfgen = entry.get("reset_fgen")
            if rfgen is not None and not isinstance(rfgen, str):
                return ("error", None, "invalid_reset_fgen")
            streams[skey] = dict(entry)
        return ("ok", streams, "")

    def _read_stream_reset_ledger(self) -> dict:
        st, streams, why = self._load_stream_reset_ledger()
        if st == "error":
            raise OSError(f"reset_ledger_unreadable:{why}")
        return dict(streams or {})

    def _pending_reset_lock_obj(self):
        return self.__dict__.setdefault("_pending_reset_lock", threading.Lock())

    def _set_authoritative_reset_id(self, stream_key: Optional[str], reset_id: Optional[str], *,
                                    only_if_no_pending: bool = False) -> None:
        if not stream_key:
            return
        val = str(reset_id) if reset_id else None
        with self._pending_reset_lock_obj():
            if only_if_no_pending:
                pending = self.__dict__.get("_pending_reset_publishes")
                if isinstance(pending, dict) and stream_key in pending:
                    return
            self.__dict__.setdefault("_authoritative_reset_id", {})[stream_key] = val

    def _resolve_predecessor_for_stream(self, stream_key: str) -> tuple:
        """Return `(predecessor_known: bool, predecessor_reset_id: Optional[str])` for `stream_key`
        under the leaf lock `_pending_reset_lock`."""
        with self._pending_reset_lock_obj():
            pending = self.__dict__.get("_pending_reset_publishes")
            if isinstance(pending, dict):
                cur_p = pending.get(stream_key)
                if isinstance(cur_p, dict) and "predecessor_known" in cur_p:
                    return (bool(cur_p.get("predecessor_known")), cur_p.get("predecessor_reset_id"))
            auth_map = self.__dict__.get("_authoritative_reset_id")
            if isinstance(auth_map, dict) and stream_key in auth_map:
                return (True, auth_map[stream_key])
        if not self.__dict__.get("_reset_ledger_pending"):
            return (True, None)
        return (False, None)

    def _note_pending_reset_publish(self, stream_key: str, reset_id: Optional[str],
                                    reset_epoch: Optional[int], reset_offset: Optional[int],
                                    reset_fgen: Optional[str], *, reset_seq: Optional[int] = None,
                                    reason: str = "",
                                    predecessor_known: Optional[bool] = None,
                                    predecessor_reset_id: Optional[str] = None) -> None:
        """Leaf-locked tracking of the latest observed reset per stream whose durable ledger commit
        has not yet succeeded. Preserves the causal predecessor captured with the first pending
        reset across subsequent local pending resets and snapshot reloads. Never acquires any other lock."""
        if not stream_key or not reset_id:
            return
        rid = str(reset_id)
        seq_val = int(reset_seq) if isinstance(reset_seq, int) and not isinstance(reset_seq, bool) else None
        ep_val = int(reset_epoch or 0)
        ledger_pending_flag = bool(self.__dict__.get("_reset_ledger_pending"))
        with self._pending_reset_lock_obj():
            pending = self.__dict__.setdefault("_pending_reset_publishes", {})
            auth_map = self.__dict__.setdefault("_authoritative_reset_id", {})
            cur = pending.get(stream_key)
            if isinstance(cur, dict):
                if cur.get("reset_id") == rid:
                    if reason:
                        cur["reason"] = str(reason)
                    return
                cur_seq = cur.get("reset_seq")
                if seq_val is not None and isinstance(cur_seq, int) and seq_val < cur_seq:
                    return
                if seq_val is None and cur_seq is None and ep_val < int(cur.get("reset_epoch") or 0):
                    return
                # Preserve causal predecessor from the first pending reset for this stream!
                eff_pred_known = bool(cur.get("predecessor_known", False))
                eff_pred_rid = cur.get("predecessor_reset_id")
            elif predecessor_known is not None:
                eff_pred_known = bool(predecessor_known)
                eff_pred_rid = str(predecessor_reset_id) if predecessor_reset_id else None
            elif stream_key in auth_map:
                eff_pred_known = True
                eff_pred_rid = auth_map[stream_key]
            elif not ledger_pending_flag:
                eff_pred_known = True
                eff_pred_rid = None
            else:
                eff_pred_known = False
                eff_pred_rid = None
            pending[stream_key] = {
                "stream_key": stream_key,
                "reset_id": rid,
                "reset_epoch": ep_val,
                "reset_offset": reset_offset,
                "reset_fgen": reset_fgen,
                "reset_seq": seq_val,
                "reason": str(reason or ""),
                "predecessor_known": eff_pred_known,
                "predecessor_reset_id": eff_pred_rid,
            }

    def _drop_pending_reset_publish_if_stale(self, stream_key: str, *, expected_reset_id: Optional[str] = None,
                                             expected_predecessor_known: bool = False,
                                             expected_predecessor: Optional[str] = None) -> None:
        if not stream_key:
            return
        with self._pending_reset_lock_obj():
            pending = self.__dict__.get("_pending_reset_publishes")
            if not isinstance(pending, dict):
                return
            cur = pending.get(stream_key)
            if not isinstance(cur, dict):
                return
            if expected_reset_id is not None and cur.get("reset_id") == str(expected_reset_id):
                pending.pop(stream_key, None)
                return
            if (expected_predecessor_known and cur.get("predecessor_known")
                    and cur.get("predecessor_reset_id") == expected_predecessor):
                pending.pop(stream_key, None)

    def _clear_pending_reset_publish(self, stream_key: str, reset_id: Optional[str], *,
                                     reset_seq: Optional[int] = None,
                                     reset_epoch: Optional[int] = None) -> None:
        if not stream_key or not reset_id:
            return
        rid = str(reset_id)
        seq_val = int(reset_seq) if isinstance(reset_seq, int) and not isinstance(reset_seq, bool) else None
        ep_val = int(reset_epoch) if isinstance(reset_epoch, int) and not isinstance(reset_epoch, bool) else None
        with self._pending_reset_lock_obj():
            pending = self.__dict__.get("_pending_reset_publishes")
            if not isinstance(pending, dict):
                return
            cur = pending.get(stream_key)
            if not isinstance(cur, dict):
                return
            if cur.get("reset_id") == rid:
                pending.pop(stream_key, None)
                return
            cur_seq = cur.get("reset_seq")
            if seq_val is not None and isinstance(cur_seq, int) and cur_seq <= seq_val:
                pending.pop(stream_key, None)
                return
            if seq_val is None and cur_seq is None and ep_val is not None and int(cur.get("reset_epoch") or 0) <= ep_val:
                pending.pop(stream_key, None)

    def _has_pending_reset_publishes(self) -> bool:
        with self._pending_reset_lock_obj():
            return bool(self.__dict__.get("_pending_reset_publishes"))

    def _get_pending_reset_publish(self, stream_key: Optional[str]) -> Optional[dict]:
        if not stream_key:
            return None
        with self._pending_reset_lock_obj():
            pending = self.__dict__.get("_pending_reset_publishes")
            rec = pending.get(stream_key) if isinstance(pending, dict) else None
            return dict(rec) if isinstance(rec, dict) else None

    def _flush_pending_reset_publishes_locked(self, *, raise_on_error: bool = True) -> bool:
        """Conditionally persist every pending observed reset to `groups.resets.json` BEFORE
        publishing dependent checkpoints or reconciling from an older disk ledger. If another
        authoritative writer has already advanced a stream past a pending reset's causal
        predecessor, the stale pending reset is discarded and `_reset_ledger_pending` is set so
        recovery adopts the authoritative successor instead of overwriting it."""
        for _ in range(8):
            with self._pending_reset_lock_obj():
                pending = self.__dict__.get("_pending_reset_publishes")
                items = [dict(v) for v in pending.values()] if isinstance(pending, dict) else []
            if not items:
                return True
            for item in items:
                ok = self._record_stream_reset_ledger(
                    item["stream_key"], item["reset_id"], item["reset_epoch"],
                    item["reset_offset"], item["reset_fgen"],
                    reset_seq=item.get("reset_seq"), raise_on_error=raise_on_error,
                    predecessor_known=item.get("predecessor_known"),
                    predecessor_reset_id=item.get("predecessor_reset_id"),
                    allow_superseded=True,
                )
                if not ok:
                    return False
            if not self._has_pending_reset_publishes():
                return True
        if raise_on_error:
            raise OSError("reset_ledger_publish_retry_exhausted")
        return False

    def _record_stream_reset_ledger(self, stream_key: str, reset_id: Optional[str],
                                    reset_epoch: Optional[int], reset_offset: Optional[int],
                                    reset_fgen: Optional[str], *, reset_seq: Optional[int] = None,
                                    raise_on_error: bool = False,
                                    predecessor_known: Optional[bool] = None,
                                    predecessor_reset_id: Optional[str] = None,
                                    allow_superseded: bool = False) -> bool:
        """Conditionally log an observed stream reset boundary to `groups.resets.json` without
        acquiring `self.lock` or any tail/backend lock. Enforces causal predecessor CAS against
        cross-writer ledger records, monotonic sequence ordering within the same writer instance,
        and fail-closed retention in `_pending_reset_publishes` on read/write/leadership failures."""
        if not stream_key or not reset_id:
            return False
        if predecessor_known is None:
            pred_known, pred_rid = self._resolve_predecessor_for_stream(stream_key)
        else:
            pred_known = bool(predecessor_known)
            pred_rid = str(predecessor_reset_id) if predecessor_reset_id else None
        check_fn = self.still_leading
        if check_fn is not None and not check_fn():
            self._note_pending_reset_publish(
                stream_key, reset_id, reset_epoch, reset_offset, reset_fgen,
                reset_seq=reset_seq, reason="leadership_lost",
                predecessor_known=pred_known, predecessor_reset_id=pred_rid,
            )
            if raise_on_error:
                raise self._leader_lost_exc("leadership_lost")
            return False
        lpath = self._reset_ledger_path()
        if not lpath.parent.exists():
            if raise_on_error:
                raise OSError("reset_ledger_parent_missing")
            return False
        rec_cache = self.__dict__.setdefault("_recorded_reset_ids", set())
        cache_key = (stream_key, str(reset_id))
        if cache_key in rec_cache:
            self._clear_pending_reset_publish(stream_key, reset_id, reset_seq=reset_seq, reset_epoch=reset_epoch)
            return True
        rlock = self.__dict__.setdefault("_reset_ledger_lock", threading.Lock())
        seq_map = self.__dict__.setdefault("_stream_reset_seq", {})
        inst_id = getattr(self, "_instance_id", "")
        with rlock:
            if cache_key in rec_cache:
                self._clear_pending_reset_publish(stream_key, reset_id, reset_seq=reset_seq, reset_epoch=reset_epoch)
                return True
            if reset_seq is not None:
                prev_seq = seq_map.get(stream_key)
                if prev_seq is not None and int(reset_seq) < int(prev_seq):
                    rec_cache.add(cache_key)
                    self._clear_pending_reset_publish(stream_key, reset_id, reset_seq=reset_seq, reset_epoch=reset_epoch)
                    return True
            effective_auth_rid = str(reset_id)
            other_writer_superseded = False
            unreadable_why = None
            unknown_pred = False
            cur_rid = None
            try:
                with common.file_lock(lpath):
                    st, existing_streams, why = self._load_stream_reset_ledger()
                    if st == "error":
                        unreadable_why = why
                    else:
                        streams = dict(existing_streams or {})
                        cur_entry = streams.get(stream_key)
                        cur_rid = str(cur_entry["reset_id"]) if isinstance(cur_entry, dict) and cur_entry.get("reset_id") else None
                        same_writer = bool(
                            inst_id and isinstance(cur_entry, dict) and cur_entry.get("writer_instance") == inst_id
                        )
                        superseded = False
                        if cur_rid == str(reset_id):
                            superseded = True
                            effective_auth_rid = cur_rid
                        elif same_writer:
                            cur_seq = cur_entry.get("reset_seq")
                            if (reset_seq is not None and isinstance(cur_seq, int)
                                    and not isinstance(cur_seq, bool) and int(reset_seq) <= cur_seq):
                                superseded = True
                                effective_auth_rid = cur_rid
                            elif (reset_seq is None and reset_epoch is not None
                                  and isinstance(cur_entry.get("reset_epoch"), int)
                                  and not isinstance(cur_entry.get("reset_epoch"), bool)
                                  and int(reset_epoch) < cur_entry["reset_epoch"]):
                                superseded = True
                                effective_auth_rid = cur_rid
                        elif cur_rid is not None:
                            # Authoritative record on disk belongs to another writer instance.
                            if not pred_known:
                                unknown_pred = True
                            elif cur_rid != pred_rid:
                                # Another writer already advanced this stream past our causal predecessor!
                                other_writer_superseded = True
                                effective_auth_rid = cur_rid
                        if not unknown_pred and not other_writer_superseded and not superseded:
                            rec_doc = {
                                "reset_id": str(reset_id),
                                "reset_epoch": int(reset_epoch or 0),
                                "reset_offset": reset_offset,
                                "reset_fgen": reset_fgen,
                                "at": float(self.clock()),
                            }
                            if reset_seq is not None:
                                rec_doc["reset_seq"] = int(reset_seq)
                            if inst_id:
                                rec_doc["writer_instance"] = inst_id
                            streams[stream_key] = rec_doc
                            if len(streams) > self.RESET_LEDGER_MAX:
                                keep = sorted(
                                    streams.items(),
                                    key=lambda kv: float((kv[1] or {}).get("at", 0.0)),
                                )[-self.RESET_LEDGER_MAX:]
                                streams = dict(keep)
                            doc = {"version": 1, "streams": streams}
                            if self._commit_writer is not None:
                                self._commit_writer(lpath, doc)
                            else:
                                common.write_json(lpath, doc)
            except Exception as exc:
                self._note_pending_reset_publish(
                    stream_key, reset_id, reset_epoch, reset_offset, reset_fgen,
                    reset_seq=reset_seq, reason=f"write_failed:{type(exc).__name__}",
                    predecessor_known=pred_known, predecessor_reset_id=pred_rid,
                )
                if raise_on_error:
                    raise
                self.log(f"reset ledger update failed ({type(exc).__name__}); retained pending")
                return False
            if unreadable_why is not None:
                self._note_pending_reset_publish(
                    stream_key, reset_id, reset_epoch, reset_offset, reset_fgen,
                    reset_seq=reset_seq, reason=unreadable_why,
                    predecessor_known=pred_known, predecessor_reset_id=pred_rid,
                )
                self.log(f"reset ledger unreadable during update ({unreadable_why}); refusing overwrite")
                if raise_on_error:
                    raise OSError(f"reset_ledger_unreadable:{unreadable_why}")
                return False
            if unknown_pred:
                self._note_pending_reset_publish(
                    stream_key, reset_id, reset_epoch, reset_offset, reset_fgen,
                    reset_seq=reset_seq, reason="reset_predecessor_unknown",
                    predecessor_known=False, predecessor_reset_id=None,
                )
                self._reset_ledger_pending = True
                self._reset_ledger_error = "reset_predecessor_unknown"
                self.log("reset ledger predecessor unknown against another writer; refusing overwrite")
                if raise_on_error:
                    raise OSError("reset_predecessor_unknown")
                return False
            if other_writer_superseded:
                self._drop_pending_reset_publish_if_stale(
                    stream_key, expected_reset_id=str(reset_id),
                    expected_predecessor_known=True, expected_predecessor=pred_rid,
                )
                self._set_authoritative_reset_id(stream_key, cur_rid)
                self._reset_ledger_pending = True
                self._reset_ledger_error = "reset_predecessor_superseded"
                self.log(f"stale local reset {reset_id} superseded by authoritative {cur_rid}; refusing overwrite")
                if allow_superseded:
                    return True
                if raise_on_error:
                    raise OSError("reset_predecessor_superseded")
                return False
            if reset_seq is not None:
                prev_seq = seq_map.get(stream_key)
                if prev_seq is None or int(reset_seq) > int(prev_seq):
                    seq_map[stream_key] = int(reset_seq)
            rec_cache.add(cache_key)
            if len(rec_cache) > self.RESET_LEDGER_MAX * 2:
                rec_cache.clear()
                rec_cache.add(cache_key)
            self._set_authoritative_reset_id(stream_key, effective_auth_rid)
            self._clear_pending_reset_publish(stream_key, reset_id, reset_seq=reset_seq, reset_epoch=reset_epoch)
        return True

    def _apply_ledger_reset_to_group_locked(self, key: Optional[str], g: dict, rec: dict, *,
                                            tracker=None, expected_tail_state: Optional[tuple] = None) -> tuple:
        """Atomically compare-and-apply an authoritative ledger reset record to a live attached tail
        first and then coherently update group `g`, its tracker, any pre-reset pending batches
        (preserving completed outputs), and the exact epoch returned by `reconcile_reset()`.
        Uses causal predecessor checks when a pending local reset exists so stale local work can
        never override a newer authoritative writer while genuinely newer local resets against an
        unchanged predecessor are preserved for post-fence publication.
        Returns `(outcome, resend_pair)` where outcome is `"noop"`, `"applied"`, `"retry"`,
        `"live_newer"`, or `"unknown_predecessor"`."""
        rid = str(rec["reset_id"])
        skey_rec = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
        inst_id = getattr(self, "_instance_id", "")
        same_inst = bool(inst_id and rec.get("writer_instance") == inst_id)
        ledger_seq = rec.get("reset_seq")
        if not isinstance(ledger_seq, int) or isinstance(ledger_seq, bool):
            ledger_seq = None
        pend_rec = self._get_pending_reset_publish(skey_rec)
        if pend_rec is not None:
            pend_rid = pend_rec.get("reset_id")
            if pend_rid == rid:
                self._clear_pending_reset_publish(
                    skey_rec, rid,
                    reset_seq=pend_rec.get("reset_seq"), reset_epoch=pend_rec.get("reset_epoch"),
                )
            elif same_inst:
                pend_seq = pend_rec.get("reset_seq")
                if (isinstance(pend_seq, int) and not isinstance(pend_seq, bool)
                        and ledger_seq is not None and pend_seq <= ledger_seq):
                    self._clear_pending_reset_publish(
                        skey_rec, pend_rid,
                        reset_seq=pend_seq, reset_epoch=pend_rec.get("reset_epoch"),
                    )
                else:
                    return ("live_newer", None)
            else:
                pred_known = bool(pend_rec.get("predecessor_known", False))
                pred_rid = pend_rec.get("predecessor_reset_id")
                if not pred_known:
                    return ("unknown_predecessor", None)
                if pred_rid == rid:
                    # Disk is still at our pending reset's causal predecessor: local pending is newer!
                    return ("live_newer", None)
                # Another authoritative writer advanced disk past our causal predecessor: discard
                # the stale pending reset (never discarding completed pending_batch outputs!) and
                # proceed to reconcile group + attached reader to authoritative `rid`.
                self._drop_pending_reset_publish_if_stale(
                    skey_rec, expected_reset_id=pend_rid,
                    expected_predecessor_known=True, expected_predecessor=pred_rid,
                )
        live_attached = bool(key is not None and self.groups.get(key) is g)
        live_tail = self.tails.get(key) if live_attached else None
        exp_tail, exp_fs = expected_tail_state if expected_tail_state is not None else (None, None)
        ts = g.get("tracker_state")
        ts_stale = isinstance(ts, dict) and ts.get("reset_id") != rid
        chk_stale = g.get("checkpoint_reset_id") != rid
        tail_stale = bool(
            live_attached and live_tail is not None
            and (exp_fs is None or exp_fs[4] != rid)
        )
        if not chk_stale and not ts_stale and not tail_stale:
            if live_attached and live_tail is not None and exp_fs is not None:
                self.__dict__.setdefault("_tail_synced_epoch", {})[key] = (id(live_tail), exp_fs[0])
            if skey_rec:
                self._set_authoritative_reset_id(skey_rec, rid, only_if_no_pending=True)
            return ("noop", None)
        applied_epoch = None
        applied_fgen = None
        resend_pair = None
        if (chk_stale or tail_stale) and live_tail is not None:
            if expected_tail_state is not None and exp_tail is not live_tail:
                return ("retry", None)
            if hasattr(live_tail, "reconcile_reset"):
                cas_kw = {}
                if exp_fs is not None:
                    cas_kw = {
                        "expected_epoch": exp_fs[0],
                        "expected_reset_id": exp_fs[4],
                        "expected_reset_seq": exp_fs[6],
                    }
                # When checkpoint already matches `rid` (append-only progress past reset `rid`),
                # advance the stale attached reader to `g["offset"]` rather than rewinding past
                # already-committed post-reset turns.
                target_off = rec.get("reset_offset") if chk_stale else (
                    g.get("offset") if g.get("offset") is not None else rec.get("reset_offset")
                )
                target_fg = rec.get("reset_fgen") if chk_stale else (g.get("fgen") or rec.get("reset_fgen"))
                res = _call_opt(
                    live_tail.reconcile_reset,
                    target_off, target_fg,
                    reset_id=rid,
                    ledger_reset_seq=ledger_seq,
                    same_writer_instance=same_inst,
                    **cas_kw,
                )
                if isinstance(res, tuple) and len(res) >= 3:
                    applied_ok, req, fs_after = res[0], res[1], res[2]
                    fs_norm = self._normalize_fence_state(fs_after, live_tail)
                    if not applied_ok:
                        if exp_fs is not None and fs_norm is not None and (
                            fs_norm[0] != exp_fs[0]
                            or fs_norm[4] != exp_fs[4]
                            or fs_norm[6] != exp_fs[6]
                        ):
                            return ("retry", None)
                        if fs_norm is not None and fs_norm[0] > 0 and fs_norm[4]:
                            skey_live = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
                            if skey_live:
                                self._note_pending_reset_publish(
                                    skey_live, fs_norm[4], fs_norm[0], fs_norm[1],
                                    fs_norm[2] or fs_norm[5], reset_seq=fs_norm[6],
                                    reason="live_newer_than_ledger",
                                    predecessor_known=True, predecessor_reset_id=rid,
                                )
                        return ("live_newer", None)
                    applied_epoch = fs_norm[0] if fs_norm is not None else None
                    applied_fgen = (fs_norm[5] or fs_norm[2]) if fs_norm is not None else None
                    if req is not None:
                        resend_pair = (live_tail, req, applied_epoch)
                else:
                    if res is not None:
                        resend_pair = (live_tail, res, None)
                    fs_after = self._tail_fence_state(live_tail)
                    applied_epoch = fs_after[0] if fs_after is not None else None
                    applied_fgen = (fs_after[5] or fs_after[2]) if fs_after is not None else None
        if chk_stale or ts_stale:
            g.pop("tracker_state", None)
            if tracker is not None and hasattr(tracker, "_reset"):
                tracker._reset()
            if live_attached:
                self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                self._tracker_batch_applied.pop(key, None)
                live_tr = self.trackers.get(key)
                if live_tr is not None and live_tr is not tracker and hasattr(live_tr, "_reset"):
                    live_tr._reset()
        elif tail_stale and live_attached:
            self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
            self._tracker_batch_applied.pop(key, None)
            live_tr = self.trackers.get(key)
            if live_tr is not None and hasattr(live_tr, "_reset"):
                live_tr._reset()
                if (isinstance(ts, dict) and ts.get("version") == 1
                        and ts.get("reset_id") == rid
                        and ts.get("transcript", "") == (g.get("transcript") or "")
                        and ts.get("session_id", "") == (g.get("session_id") or "")
                        and ts.get("offset") == g.get("offset")
                        and (not ts.get("fgen") or ts.get("fgen") == g.get("fgen"))
                        and hasattr(live_tr, "restore")):
                    live_tr.restore(ts.get("state"))
        if chk_stale:
            if rec.get("reset_offset") is not None:
                g["offset"] = rec["reset_offset"]
            if rec.get("reset_fgen"):
                g["fgen"] = rec["reset_fgen"]
            g["checkpoint_reset_id"] = rid
        if chk_stale or tail_stale:
            unpub = self.__dict__.setdefault("_unpublished_batch_ids", set())
            eff_applied_fg = applied_fgen or g.get("fgen") or rec.get("reset_fgen")
            head_pb = g.get("pending_batch")
            for pb in self._iter_group_pending_batches(g):
                pb_id = pb.get("id")
                same_reset_valid = bool(
                    not pb.get("stream_reset")
                    and pb.get("reset_id") == rid
                    and (not eff_applied_fg or not pb.get("fgen") or pb.get("fgen") == eff_applied_fg)
                )
                if same_reset_valid and pb is head_pb and live_attached and live_tail is not None and applied_epoch is not None:
                    rec_ep = self._batch_tail_epoch.get(key)
                    if rec_ep is not None and rec_ep[0] == pb_id:
                        if (rec_ep[1] == id(live_tail)
                                and exp_fs is not None and rec_ep[2] == exp_fs[0]
                                and exp_fs[4] == rid):
                            self._batch_tail_epoch[key] = (pb_id, id(live_tail), applied_epoch)
                        else:
                            same_reset_valid = False
                    else:
                        self._batch_tail_epoch[key] = (pb_id, id(live_tail), applied_epoch)
                if not same_reset_valid:
                    pb["stream_reset"] = True
                    pb["tracker_state_after"] = None
                    if pb_id:
                        unpub.add(pb_id)
                    if live_attached and pb is head_pb:
                        ep_cur = self._batch_tail_epoch.get(key)
                        if ep_cur is not None and ep_cur[0] == pb_id:
                            self._batch_tail_epoch.pop(key, None)
            if live_attached and live_tail is not None and applied_epoch is not None:
                self.__dict__.setdefault("_tail_synced_epoch", {})[key] = (id(live_tail), applied_epoch)
            if live_attached:
                pub_ids = {
                    b.get("id") for b in self._iter_group_pending_batches(g)
                    if b.get("id") and b.get("id") not in unpub
                }
                self._reconcile_pending_batches_locked(key, g, authoritative_ids=pub_ids)
        if skey_rec:
            self._set_authoritative_reset_id(skey_rec, rid, only_if_no_pending=True)
        return ("applied", resend_pair)

    def _flush_pending_tail_resends(self, extra: Optional[list] = None) -> None:
        with self.lock:
            queued = list(self.__dict__.setdefault("_pending_tail_resends", []))
            self._pending_tail_resends.clear()
        if extra:
            queued.extend(extra)
        for item in queued:
            if not isinstance(item, tuple) or len(item) < 2:
                continue
            tail_obj, req = item[0], item[1]
            expected_ep = item[2] if len(item) >= 3 else None
            if expected_ep is not None and tail_obj is not None:
                fs_now = self._tail_fence_state(tail_obj)
                if fs_now is not None and fs_now[0] != expected_ep:
                    continue
            if tail_obj is not None and req is not None and hasattr(tail_obj, "send_request"):
                try:
                    tail_obj.send_request(req)
                except Exception:
                    pass

    def _reconcile_persisted_resets_locked(self, *, can_flush_pending: bool = True) -> tuple:
        """Apply durably logged stream resets newer than a group's persisted `checkpoint_reset_id`,
        `tracker_state`, or attached reader using atomic capture-then-compare-and-apply. When
        `can_flush_pending=True`, conditionally persists pending resets against their causal
        predecessors before reading the disk ledger. Returns `(ok, resends)`."""
        resends = []
        for _ in range(8):
            if can_flush_pending and self._has_pending_reset_publishes():
                if not self._flush_pending_reset_publishes_locked(raise_on_error=False):
                    self._reset_ledger_pending = True
                    if not self.__dict__.get("_reset_ledger_error"):
                        self._reset_ledger_error = "pending_reset_publish_failed"
                    return (False, resends)
            pre_tails = {}
            active_skeys = set()
            for key, g in list(self.groups.items()):
                if not isinstance(g, dict) or g.get("status") != "active":
                    continue
                sk = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
                if sk:
                    active_skeys.add(sk)
                t = self.tails.get(key)
                if t is not None:
                    pre_tails[key] = (t, self._tail_fence_state(t))
            st, streams, why = self._load_stream_reset_ledger()
            if st == "error":
                self._reset_ledger_pending = True
                self._reset_ledger_error = why
                return (False, resends)
            streams = streams or {}
            # Record authoritative durable reset IDs for streams without unresolved pending resets,
            # and promote unknown-predecessor pending resets cleanly when disk has no entry.
            for sk_a in active_skeys:
                if sk_a not in streams:
                    pend_a = self._get_pending_reset_publish(sk_a)
                    if pend_a is None:
                        self._set_authoritative_reset_id(sk_a, None, only_if_no_pending=True)
                    elif not pend_a.get("predecessor_known"):
                        with self._pending_reset_lock_obj():
                            p_cur = self.__dict__.get("_pending_reset_publishes", {}).get(sk_a)
                            if isinstance(p_cur, dict) and p_cur.get("reset_id") == pend_a.get("reset_id"):
                                p_cur["predecessor_known"] = True
                                p_cur["predecessor_reset_id"] = None
            if not streams:
                if not can_flush_pending and self._has_pending_reset_publishes():
                    self._reset_ledger_pending = True
                    self._reset_ledger_error = "live_reset_pending_publish"
                    return (True, resends)
                self._reset_ledger_pending = False
                self._reset_ledger_error = None
                return (True, resends)
            need_retry = False
            live_newer_seen = False
            unknown_pred_seen = False
            for key, g in list(self.groups.items()):
                if not isinstance(g, dict) or g.get("status") != "active":
                    continue
                skey = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
                if not skey:
                    continue
                rec = streams.get(skey)
                if not isinstance(rec, dict) or not rec.get("reset_id"):
                    continue
                outcome, pair = self._apply_ledger_reset_to_group_locked(
                    key, g, rec, expected_tail_state=pre_tails.get(key),
                )
                if pair is not None:
                    resends.append(pair)
                if outcome == "retry":
                    need_retry = True
                elif outcome == "live_newer":
                    live_newer_seen = True
                elif outcome == "unknown_predecessor":
                    unknown_pred_seen = True
            if need_retry:
                continue
            if unknown_pred_seen:
                self._reset_ledger_pending = True
                self._reset_ledger_error = "reset_predecessor_unknown"
                return (False, resends)
            if live_newer_seen:
                if can_flush_pending and self._has_pending_reset_publishes():
                    continue
                self._reset_ledger_pending = True
                self._reset_ledger_error = "live_reset_pending_publish"
                return (True, resends)
            self._reset_ledger_pending = False
            self._reset_ledger_error = None
            return (True, resends)
        self._reset_ledger_pending = True
        self._reset_ledger_error = "reset_reconcile_retry_exhausted"
        return (False, resends)

    def _bind_tail_observer_locked(self, key: str, g: dict, tail, *, raise_on_error: bool = False) -> bool:
        if tail is None or not isinstance(g, dict):
            return True
        setter = getattr(tail, "set_reset_observer", None)
        if not callable(setter):
            return True
        skey = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
        if not skey:
            return True
        bound = self.__dict__.setdefault("_bound_tail_observers", {})
        sig = (id(tail), skey)
        if bound.get(key) != sig:
            def _on_reset(reset_epoch, reset_id, reset_offset, reset_fgen, reset_seq=None, _skey=skey):
                self._record_stream_reset_ledger(
                    _skey, reset_id, reset_epoch, reset_offset, reset_fgen,
                    reset_seq=reset_seq, raise_on_error=False,
                )
            setter(_on_reset)
            bound[key] = sig
        fs = self._tail_fence_state(tail)
        if fs is not None and fs[0] > 0 and fs[4]:
            return self._record_stream_reset_ledger(
                skey, fs[4], fs[0], fs[1], fs[2] or fs[5],
                reset_seq=fs[6], raise_on_error=raise_on_error,
            )
        return True

    @staticmethod
    def _normalize_fence_state(raw, tail=None) -> Optional[tuple]:
        """Normalize a raw `fence_state()` tuple into a 7-tuple
        `(reset_epoch, reset_offset, reset_fgen, reset_seen, reset_id, live_fgen, reset_seq)`."""
        if not isinstance(raw, tuple):
            return None
        fallback_seq = getattr(tail, "_reset_seq", None) if tail is not None else None
        if len(raw) >= 7:
            return (raw[0], raw[1], raw[2], bool(raw[3]), raw[4], raw[5], raw[6])
        if len(raw) == 6:
            return (raw[0], raw[1], raw[2], bool(raw[3]), raw[4], raw[5], fallback_seq)
        if len(raw) == 4:
            return (raw[0], raw[1], raw[2], bool(raw[3]), None, raw[2], fallback_seq)
        if len(raw) == 3:
            seen = bool(getattr(tail, "_reset_seen", False)) if tail is not None else False
            return (raw[0], raw[1], raw[2], seen, None, raw[2], fallback_seq)
        return None

    @classmethod
    def _tail_fence_state(cls, tail) -> Optional[tuple]:
        """Return normalized 7-tuple
        `(reset_epoch, reset_offset, reset_fgen, reset_seen, reset_id, live_fgen, reset_seq)`
        or None. `reset_offset` is the safe reset boundary (never a provisional post-reset read offset)."""
        if tail is None:
            return None
        fn = getattr(tail, "fence_state", None)
        if callable(fn):
            return cls._normalize_fence_state(fn(), tail)
        if hasattr(tail, "cursor_state"):
            ep, off, fg = tail.cursor_state()
            return (ep, off, fg, bool(getattr(tail, "_reset_seen", False)), None, fg,
                    getattr(tail, "_reset_seq", None))
        if hasattr(tail, "reset_epoch"):
            fg = getattr(tail, "fgen", None)
            return (getattr(tail, "reset_epoch", 0), getattr(tail, "offset", None),
                    fg, bool(getattr(tail, "_reset_seen", False)), None, fg,
                    getattr(tail, "_reset_seq", None))
        return None

    def _apply_tail_reset_invalidation_locked(self, key: str, g: dict, tail, tracker,
                                              live_epoch, reset_offset, reset_fgen,
                                              reset_id: Optional[str] = None,
                                              live_fgen: Optional[str] = None,
                                              reset_seq: Optional[int] = None,
                                              *, publish_ledger: bool = True) -> bool:
        unpub = self.__dict__.setdefault("_unpublished_batch_ids", set())
        pb = g.get("pending_batch")
        same_reset_batch = False
        pb_id = None
        if isinstance(pb, dict):
            pb_id = pb.get("id")
            rec_ep = self._batch_tail_epoch.get(key)
            same_reset_batch = bool(
                (reset_id and pb.get("reset_id") == str(reset_id))
                and (rec_ep is None or (rec_ep[0] == pb_id and rec_ep[1] == id(tail) and rec_ep[2] == live_epoch))
            )
            if not same_reset_batch:
                pb["stream_reset"] = True
                pb["tracker_state_after"] = None
                if pb_id:
                    unpub.add(pb_id)
        for eb in (g.get("pending_batches_extra") or ()):
            if not isinstance(eb, dict):
                continue
            eb_id = eb.get("id")
            if not (reset_id and eb.get("reset_id") == str(reset_id)):
                eb["stream_reset"] = True
                eb["tracker_state_after"] = None
                if eb_id:
                    unpub.add(eb_id)
        prog_map = self.__dict__.setdefault("_unpersisted_tracker_progress", {})
        prog = prog_map.get(key)
        same_reset_prog = bool(
            isinstance(prog, tuple) and len(prog) >= 5
            and tail is not None and prog[0] == id(tail) and prog[1] == live_epoch
            and (not reset_id or prog[2] == str(reset_id))
        )
        if not same_reset_prog:
            prog_map.pop(key, None)
        preserve_live_tracker = bool(
            (same_reset_batch and pb_id is not None and self._tracker_batch_applied.get(key) == pb_id)
            or same_reset_prog
        )
        if not preserve_live_tracker:
            if tracker is not None and hasattr(tracker, "_reset"):
                tracker._reset()
            g.pop("tracker_state", None)
        eff_fgen = reset_fgen or live_fgen
        synced = self.__dict__.setdefault("_tail_synced_epoch", {})
        if reset_id:
            skey = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
            if skey:
                seq_arg = reset_seq if reset_seq is not None else getattr(tail, "_reset_seq", None)
                ok_pub = self._record_stream_reset_ledger(
                    skey, reset_id, live_epoch, reset_offset, eff_fgen,
                    reset_seq=seq_arg, raise_on_error=publish_ledger,
                )
                if not ok_pub:
                    if tail is not None and synced.get(key) == (id(tail), live_epoch):
                        synced.pop(key, None)
                    return False
            g["checkpoint_reset_id"] = str(reset_id)
        if same_reset_prog and not isinstance(pb, dict):
            prog_off, prog_fg = prog[3], prog[4]
            if prog_off is not None:
                g["offset"] = prog_off
            elif reset_offset is not None:
                g["offset"] = reset_offset
            eff_prog_fg = prog_fg or eff_fgen
            if eff_prog_fg:
                g["fgen"] = eff_prog_fg
            self._save_tracker_state_locked(
                g, tracker, g.get("offset"), g.get("fgen"),
                reset_id=str(reset_id) if reset_id else g.get("checkpoint_reset_id"),
            )
        else:
            if reset_offset is not None:
                g["offset"] = reset_offset
            if eff_fgen:
                g["fgen"] = eff_fgen
        if tail is not None and live_epoch is not None:
            synced[key] = (id(tail), live_epoch)
        return True

    def _persist_tail_reset_loop_locked(self, key: str, g: dict, tail, tracker,
                                        initial_fs: Optional[tuple] = None) -> None:
        """Persist reset invalidation durably and re-verify `fence_state()` after every save so a reset
        arriving during `save()` can never leave a stale same-fgen tracker or offset on disk."""
        fs = (self._normalize_fence_state(initial_fs, tail)
              if initial_fs is not None else self._tail_fence_state(tail))
        for _ in range(8):
            if fs is None:
                break
            live_ep, reset_off, reset_fg, _, reset_id, live_fg, reset_seq = fs
            self._apply_tail_reset_invalidation_locked(
                key, g, tail, tracker, live_ep, reset_off, reset_fg,
                reset_id=reset_id, live_fgen=live_fg, reset_seq=reset_seq,
                publish_ledger=True,
            )
            self.save()
            after = self._tail_fence_state(tail)
            if after is None or after[0] == live_ep:
                break
            fs = after

    def _reconcile_tail_resets_locked(self, *, raise_on_error: bool = False) -> bool:
        """Before serializing `groups.json`, bind reset observers and ensure any observed tail reset
        is durably logged to the reset ledger, invalidates stale tracker checkpoints, and restores
        only the safe reset boundary cursor (`reset_offset`), never a provisional unapplied offset."""
        synced = self.__dict__.setdefault("_tail_synced_epoch", {})
        changed = False
        for key, tail in list(self.tails.items()):
            g = self.groups.get(key)
            if not isinstance(g, dict) or g.get("status") != "active":
                continue
            self._bind_tail_observer_locked(key, g, tail, raise_on_error=raise_on_error)
            fs = self._tail_fence_state(tail)
            if fs is None:
                continue
            live_epoch, reset_offset, reset_fgen, reset_seen, reset_id, live_fgen, reset_seq = fs
            prev = synced.get(key)
            if prev is not None and prev[0] == id(tail):
                needs_invalidation = (live_epoch != prev[1])
            elif live_epoch > 0 and (
                (reset_id and g.get("checkpoint_reset_id") != reset_id)
                or (not reset_id and reset_seen)
            ):
                needs_invalidation = True
            else:
                synced[key] = (id(tail), live_epoch)
                needs_invalidation = False
            if needs_invalidation:
                self._apply_tail_reset_invalidation_locked(
                    key, g, tail, self.trackers.get(key),
                    live_epoch, reset_offset, reset_fgen,
                    reset_id=reset_id, live_fgen=live_fgen, reset_seq=reset_seq,
                    publish_ledger=raise_on_error,
                )
                changed = True
        return changed

    def _snapshot_tail_epochs_locked(self) -> dict:
        snap = {}
        for key, tail in list(self.tails.items()):
            g = self.groups.get(key)
            if not isinstance(g, dict) or g.get("status") != "active":
                continue
            fs = self._tail_fence_state(tail)
            if fs is not None:
                snap[key] = (id(tail), fs[0], fs[4])
        return snap

    def _tail_epochs_changed_locked(self, pre_epochs: dict) -> bool:
        for key, (tid, pre_ep, pre_rid) in pre_epochs.items():
            tail = self.tails.get(key)
            g = self.groups.get(key)
            if tail is None or id(tail) != tid or not isinstance(g, dict) or g.get("status") != "active":
                continue
            fs = self._tail_fence_state(tail)
            if fs is None:
                continue
            if fs[0] != pre_ep or (fs[4] and fs[4] != pre_rid):
                return True
        return False

    def save(self):
        with self.lock:
            self._flush_pending_reset_publishes_locked(raise_on_error=True)
            if self.__dict__.get("_reset_ledger_pending"):
                ok_rec, resends = self._reconcile_persisted_resets_locked(can_flush_pending=True)
                if resends:
                    self.__dict__.setdefault("_pending_tail_resends", []).extend(resends)
                if not ok_rec:
                    raise OSError(f"reset_ledger_unreadable:{self.__dict__.get('_reset_ledger_error') or 'error'}")
            unpub = self.__dict__.setdefault("_unpublished_batch_ids", set())
            prog_map = self.__dict__.setdefault("_unpersisted_tracker_progress", {})
            for _ in range(8):
                self._flush_pending_reset_publishes_locked(raise_on_error=True)
                if self.__dict__.get("_reset_ledger_pending"):
                    ok_rec, resends = self._reconcile_persisted_resets_locked(can_flush_pending=True)
                    if resends:
                        self.__dict__.setdefault("_pending_tail_resends", []).extend(resends)
                    if not ok_rec:
                        raise OSError(f"reset_ledger_unreadable:{self.__dict__.get('_reset_ledger_error') or 'error'}")
                self._reconcile_tail_resets_locked(raise_on_error=True)
                persisted_progs = {}
                for pkey, prog in list(prog_map.items()):
                    pg = self.groups.get(pkey)
                    pt = self.tails.get(pkey)
                    if (not isinstance(pg, dict) or pg.get("status") != "active"
                            or pt is None or not isinstance(prog, tuple) or len(prog) < 5):
                        prog_map.pop(pkey, None)
                        continue
                    fs_p = self._tail_fence_state(pt)
                    if (fs_p is None or prog[0] != id(pt) or prog[1] != fs_p[0]
                            or (fs_p[4] and prog[2] and prog[2] != fs_p[4])):
                        prog_map.pop(pkey, None)
                        continue
                    if not isinstance(pg.get("pending_batch"), dict):
                        if prog[3] is not None:
                            pg["offset"] = prog[3]
                        if prog[4]:
                            pg["fgen"] = prog[4]
                        self._save_tracker_state_locked(
                            pg, self.trackers.get(pkey), pg.get("offset"), pg.get("fgen"),
                            reset_id=prog[2] or pg.get("checkpoint_reset_id"),
                        )
                        persisted_progs[pkey] = prog
                self._migrate_pending_all()
                self._migrate_start_argv_all()
                for g in self.groups.values():
                    if isinstance(g, dict):
                        self._normalize_pending_batches_locked(g)
                pre_epochs = self._snapshot_tail_epochs_locked()
                persisted_batches = {
                    b["id"]
                    for g in self.groups.values()
                    if isinstance(g, dict)
                    for b in self._iter_group_pending_batches(g)
                    if b.get("id")
                }
                payload = {"groups": self.groups, "bot_open_id": self.bot_open_id,
                           "limiter": self.limiter.state(), "resumed_boot": self.resumed_boot,
                           "resumed_herdr": self.resumed_herdr, "resume_history": self.resume_history}
                if self._commit_writer is not None:
                    self._commit_writer(self.store, payload)
                else:
                    common.write_json(self.store, payload)
                if (not self._tail_epochs_changed_locked(pre_epochs)
                        and not self._has_pending_reset_publishes()
                        and not self.__dict__.get("_reset_ledger_pending")):
                    if persisted_batches:
                        unpub.difference_update(persisted_batches)
                    for pkey, prog in persisted_progs.items():
                        if prog_map.get(pkey) == prog:
                            prog_map.pop(pkey, None)
                    return
            self._flush_pending_reset_publishes_locked(raise_on_error=True)
            self._reconcile_tail_resets_locked(raise_on_error=True)
            raise OSError("reset_publication_retry_exhausted")

    def active(self):
        with self.lock:
            return {k: g for k, g in self.groups.items() if g.get("status") == "active" and g.get("chat_id")}

    def by_chat(self, chat_id: str):
        with self.lock:
            for key, g in self.groups.items():
                if g.get("chat_id") == chat_id and g.get("status") in ("active", "paused"):
                    return key, g
            return None, None

    def by_name(self, name: str):
        with self.lock:
            hits = [(k, g) for k, g in self.groups.items() if g.get("status") not in ("closed", "closing")
                    and (g.get("name") == name or k == name)]
            return hits[0] if len(hits) == 1 else (None, None)

    # ------------------------------------------------------------ discovery
    def discover(self):
        """[(key, record)] of live Claude agents in allowlisted workspaces with verified identity."""
        found = []
        for agent in self.adapter.list_agents():
            pane = agent.get("pane_id")
            try:
                binding = self.adapter.bind(pane)
            except AdapterError as exc:
                warn_now = False
                with self.lock:
                    if (pane, exc.code) not in self.warned:
                        self.warned.add((pane, exc.code))
                        warn_now = True
                if warn_now:
                    self.log(f"skip pane {pane}: {exc.code}")
                continue
            kind = agent.get("agent") or getattr(binding, "kind", "claude") or "claude"
            # Remote sessions carry their own session info: a remote pid means nothing in the local sessions dir.
            if agent.get("remote") or kind == "claude":
                info = agent.get("session_info") or (self.session_file(binding.pid) if not agent.get("remote")
                                                     else {}) or {}
            else:  # local codex / agy: their own lock files name the session (remote_agent.native_session)
                info = (self.adapter.native_info(kind, binding.pid, agent.get("cwd"))
                        if binding.native_session_kind == "id" else None) or {}
                info = dict(info, cwd=agent.get("cwd") or "")
            sid = info.get("sessionId") or (binding.native_session_value if binding.native_session_kind == "id"
                                            else "")
            if binding.native_session_kind == "pid" and not info.get("sessionId"):
                with self.lock:
                    self.last_sync = min(self.last_sync, self.clock() - SYNC_EVERY + 5)  # re-check soon
            cwd = info.get("cwd") or ""
            name = info.get("name") or agent.get("name") or (f"{kind}-{sid[:8]}" if sid and kind != "claude"
                                                             else f"claude-{sid[:6]}" if sid else "")
            if not name:
                warn_unnamed = False
                with self.lock:
                    if (pane, "unnamed") not in self.warned:  # a codex / agy without a name or a session yet: wait
                        self.warned.add((pane, "unnamed"))
                        warn_unnamed = True
                if warn_unnamed:
                    self.log(f"skip pane {pane}: {kind} has no name and no session yet")
                continue
            key = f"{binding.workspace_id}/{name}"
            if kind == "claude":
                path = agent.get("transcript") or (str(transcript.transcript_path(cwd, sid, self.projects_root))
                                                   if cwd and sid else "")
            else:
                path = agent.get("transcript") or info.get("transcript") or ""
                if not path:  # codex / agy write it from the first prompt on: look again soon, not in a minute
                    with self.lock:
                        self.last_sync = min(self.last_sync, self.clock() - SYNC_EVERY + 10)
            rec = {"name": name, "workspace_id": binding.workspace_id, "pane_id": binding.pane_id,
                   "pid": binding.pid, "session_id": sid, "cwd": cwd, "kind": kind,
                   "agent_status": agent.get("agent_status"), "remote": bool(agent.get("remote")),
                   "bare": bool(agent.get("bare")), "transcript": path}
            if not rec["remote"]:
                snap = fdexec.process_snapshot(binding.pid)
                my_host = socket.gethostname()
                snap_comm = os.path.basename(str((snap or {}).get("comm") or "").strip())
                snap_ok = bool(
                    snap and snap.get("uid") == os.getuid()
                    and isinstance(snap.get("process_start"), str) and snap["process_start"].strip()
                    and snap_comm == kind
                )
                if kind == "claude":
                    # Explicitly classify local Claude identity observation into three states:
                    # "conflict" (explicit contradiction across observed evidence), "unknown" (missing/unverifiable
                    # live snapshot), or "consistent" (live snapshot valid AND all observed evidence consistent).
                    info_sid = (info.get("sessionId").strip() if isinstance(info, dict)
                                and isinstance(info.get("sessionId"), str) and info["sessionId"].strip() else None)
                    binding_sid = (binding.native_session_value.strip() if binding.native_session_kind == "id"
                                   and isinstance(binding.native_session_value, str)
                                   and binding.native_session_value.strip() else None)
                    agent_sess = agent.get("agent_session")
                    hook_sid = (agent_sess.get("value").strip() if isinstance(agent_sess, dict)
                                and agent_sess.get("agent") == "claude" and agent_sess.get("kind") == "id"
                                and isinstance(agent_sess.get("value"), str) and agent_sess["value"].strip()
                                else None)
                    hook_src = agent_sess.get("source") if isinstance(agent_sess, dict) else None
                    trusted_hook_sid = (hook_sid if hook_sid and isinstance(hook_src, str)
                                        and hook_src in ALLOWED_HOOK_SOURCES else None)
                    observed_sids = {s for s in (info_sid, binding_sid, hook_sid) if s}
                    sid_conflict = len(observed_sids) > 1
                    agent_sess_conflict = (isinstance(agent_sess, dict)
                                           and agent_sess.get("agent") not in (None, "claude"))
                    meta_conflict = bool(snap_ok and info and identity.native_session_metadata_conflicts(
                        info, binding.pid, snap, my_host))
                    if sid_conflict or meta_conflict or agent_sess_conflict:
                        conflict_sources = []
                        if info:
                            conflict_sources.append("native")
                        if binding_sid:
                            conflict_sources.append("binding")
                        if trusted_hook_sid:
                            conflict_sources.extend(("trusted_hook", "hook"))
                        elif hook_sid:
                            conflict_sources.append("hook")
                        if agent_sess_conflict:
                            conflict_sources.append("agent_session")
                        rec["identity_state"] = "conflict"
                        rec["identity_conflict"] = {
                            "host": my_host,
                            "pid": binding.pid,
                            "process_start": snap["process_start"] if snap_ok else None,
                            "reason": "session_id_conflict" if sid_conflict else "metadata_conflict",
                            "sources": sorted(set(conflict_sources)),
                        }
                    elif not snap_ok:
                        rec["identity_state"] = "unknown"
                    else:
                        rec["identity_state"] = "consistent"
                        rec["host"] = my_host
                        rec["process_start"] = snap["process_start"]
                        rec["comm"] = snap_comm
                        hook_proven = bool(
                            trusted_hook_sid
                            and binding_sid == trusted_hook_sid
                            and sid == trusted_hook_sid
                        )
                        native_proven = bool(info) and identity.native_session_has_lifecycle_proof(
                            info, binding.pid, snap, my_host, expected_sid=sid)
                        # Only positively trusted, allowlist-verified evidence satisfies conflict-resolution channels.
                        # Untrusted/missing-source agent_session replacements never satisfy hook/trusted_hook/binding.
                        consistent_sources = []
                        if info and info_sid and not meta_conflict and info_sid == sid:
                            consistent_sources.append("native")
                        if hook_proven:
                            consistent_sources.extend(("trusted_hook", "hook", "binding", "agent_session"))
                        elif binding_sid and not isinstance(agent_sess, dict) and binding_sid == sid:
                            consistent_sources.append("binding")
                        rec["identity_consistent_sources"] = sorted(set(consistent_sources))
                        if hook_proven or native_proven:
                            rec["identity_provenance"] = "herdr_hook" if hook_proven else "native_lifecycle"
                elif snap_ok:
                    rec["identity_state"] = "consistent"
                    rec["host"] = my_host
                    rec["process_start"] = snap["process_start"]
                    rec["comm"] = snap_comm
                    rec["identity_provenance"] = "herdr_foreground"
                else:
                    rec["identity_state"] = "unknown"
            found.append((key, rec, binding))
        return found

    def sync(self, force: bool = False) -> None:
        now = self.clock()
        if SYNC_FLAG.exists():
            force = True
            try:
                SYNC_FLAG.unlink()
            except OSError:
                pass
        with self.lock:
            if not force and now - self.last_sync < SYNC_EVERY:
                return
            self.last_sync = now
            self._sync_gen = int(self.__dict__.get("_sync_gen", 0)) + 1
            my_sync_gen = self._sync_gen
        # Read before discover(): if herdr restarts in between, this sync sees the old server and the next one the
        # new fingerprint, so no restart is recorded without its sessions being looked at.
        fingerprint = getattr(self.adapter, "server_fingerprint", None)
        fp = fingerprint() if fingerprint else None
        boot = self.boot_time()
        try:
            found = self.discover()
        except AdapterError as exc:
            self.log(f"sync failed: {exc.code}")
            self._herdr_failed(now, exc.code)
            return
        self._herdr_back(now)
        seen = {key for key, _, _ in found}
        names = {}
        for key, rec, _ in found:
            names.setdefault(rec["name"], []).append(key)
        unknown = getattr(self.adapter, "unknown_hosts", lambda: set())()
        argv_of = getattr(self.adapter, "argv_of", None)

        # Stage 1 (brief lock): snapshot preparatory work and per-group lifecycle versions for Stage 3 revalidation.
        new_candidates = []
        rename_candidates = []
        argv_candidates = []
        tail_candidates = []
        resume_candidates = []
        stage1_versions = {}
        stage1_resends = []
        with self.lock:
            if my_sync_gen < int(self.__dict__.get("_committed_sync_gen", 0)):
                return
            if self._has_pending_reset_publishes():
                if not self._flush_pending_reset_publishes_locked(raise_on_error=False):
                    self.last_sync = 0
            if self.__dict__.get("_reset_ledger_pending"):
                ok_rec, stage1_resends = self._reconcile_persisted_resets_locked(can_flush_pending=True)
                if not ok_rec:
                    self.last_sync = 0
            ledger_blocked = bool(self.__dict__.get("_reset_ledger_pending") or self._has_pending_reset_publishes())
            for key, rec, binding in found:
                g = self.groups.get(key)
                if g and g.get("status") == "closing":
                    continue
                if g and g.get("status") == "closed":
                    g = None
                old_key = None
                if g is None and rec["session_id"]:
                    old_key = next((k for k, v in self.groups.items() if k != key and v.get("status") == "active"
                                    and v.get("session_id") == rec["session_id"]), None)
                    if old_key:
                        g = self.groups[old_key]
                        rename_candidates.append((key, old_key, g.get("name") or old_key.split("/", 1)[-1],
                                                  g.get("workspace_id") or ""))
                stage1_versions[key] = (old_key, self._group_snapshot_version_locked(old_key or key, g))
                is_new = g is None
                if is_new:
                    new_candidates.append((key, rec))
                changed_session = bool(g and g.get("session_id") and rec["session_id"] and g["session_id"] != rec["session_id"])
                rec_sid = rec.get("session_id") or ""
                prov = g.get("permission_provenance") if g else None
                prov_sid_changed = bool(rec_sid and isinstance(prov, dict) and prov.get("session_id") != rec_sid)
                proc_changed = (
                    True if is_new else (
                        g.get("argv_pid") != rec.get("pid")
                        or g.get("argv_process_start") != rec.get("process_start")
                        or (rec.get("kind") and g.get("kind") and rec.get("kind") != g.get("kind"))
                    )
                )
                if argv_of and not rec.get("remote") and (
                    proc_changed
                    or changed_session
                    or prov_sid_changed
                    or (g and g.get("start_argv_refused") == "conflicting_permission_provenance")
                ):
                    argv_candidates.append((key, is_new, rec["pid"], rec.get("process_start"),
                                            rec.get("kind") or (g.get("kind") if g else None) or "claude"))
                has_tail_key = (old_key in self.tails) if old_key else (key in self.tails)
                if (rec.get("transcript") and (is_new or changed_session or not g.get("transcript") or not has_tail_key)
                        and not (ledger_blocked and not is_new and not changed_session)):
                    base_offset = None if (is_new or changed_session) else g.get("offset")
                    base_fgen = None if (is_new or changed_session) else g.get("fgen")
                    g_snap = dict(g) if g is not None else dict(rec, status="pending", created=int(now))
                    g_snap["session_id"], g_snap["cwd"], g_snap["transcript"] = (
                        rec["session_id"], rec["cwd"], rec["transcript"])
                    g_snap["kind"] = rec.get("kind") or g_snap.get("kind") or "claude"
                    if rec.get("remote"):
                        g_snap["remote"] = True
                    tail_candidates.append((key, is_new, rec["transcript"], changed_session, base_offset,
                                            base_fgen, g_snap))
            peek_hit = self._peek_restart_seen(fp, boot)
            if peek_hit and getattr(self.adapter, "resume_session", None) and peek_hit[0] and now - peek_hit[0] <= RESUME_WINDOW:
                when = peek_hit[0]
                for key, g in self.groups.items():
                    if g.get("status") != "active" or key in seen or g.get("remote"):
                        continue
                    if g.get("missing_since") and g["missing_since"] < int(when) - RESUME_TOLERANCE:
                        continue
                    cwd, sid = g.get("cwd"), g.get("session_id")
                    if not cwd or not sid:
                        continue
                    resume_candidates.append((key, cwd, sid, g.get("kind") or "claude",
                                              g.get("transcript"), dict(g)))

        # Stage 2 (off-lock): execute all potentially slow/blocking preparatory I/O (registry, argv_of, tails, restart checks).
        if stage1_resends:
            self._flush_pending_tail_resends(stage1_resends)
        prefetched_new = {}
        for key, rec in new_candidates:
            reg_hit = registry.find(rec["name"], rec["workspace_id"], self.registry_path)
            if not reg_hit:
                if rec.get("kind", "claude") == "claude" or rec.get("remote"):
                    prefetched_new[key] = (False, None)
                    continue
                registry.upsert(rec["name"], rec["cwd"], os.path.basename((rec["cwd"] or "").rstrip("/"))
                                or f"{rec['kind']} 会话", path=self.registry_path)
                self.log(f"{key}: {rec['kind']} session registered automatically")
            if len(names[rec["name"]]) > 1 and not registry.find(f"{rec['workspace_id']}/{rec['name']}",
                                                                 "", self.registry_path):
                self.log(f"ambiguous session name {rec['name']} in {names[rec['name']]}; not grouping")
                prefetched_new[key] = (False, None)
                continue
            prefetched_new[key] = (True, None)

        prefetched_rename_lines = {}
        for key, old_key, old_name, ws_id in rename_candidates:
            prefetched_rename_lines[(old_key, key)] = registry.find(old_name, ws_id, self.registry_path) or {}

        prefetched_argv = {}
        for key, is_new, pid, pstart, kind in argv_candidates:
            if is_new and not (prefetched_new.get(key) or (False,))[0]:
                continue
            prefetched_argv[key] = (pid, pstart, kind, argv_of(pid))

        prefetched_tails = {}
        for key, is_new, t_path, changed_session, base_offset, base_fgen, g_snap in tail_candidates:
            if is_new and not (prefetched_new.get(key) or (False,))[0]:
                continue
            if t_path.startswith("remote:"):
                new_tail = self.adapter.open_tail(g_snap, base_offset, base_fgen if base_offset is not None else None)
            else:
                eff_offset = base_offset
                if eff_offset is None and g_snap.get("kind") in ("codex", "agy"):
                    eff_offset = fresh_offset(t_path, g_snap.get("created"))
                new_tail = transcript.Tail(Path(t_path), eff_offset, fgen=base_fgen if eff_offset is not None else None)
            prefetched_tails[key] = (t_path, changed_session, base_offset, base_fgen, new_tail)

        prefetched_resume = {}
        for key, cwd, sid, kind, t_path, g_snap in resume_candidates:
            dir_ok = bool(os.path.isdir(cwd) and not testdirs.is_test_path(cwd))
            if dir_ok:
                state, model, effort = transcript_state(t_path, kind=kind)
                held = False if state == "exited" else bool(self._held(g_snap, sid))
            else:
                state, model, effort, held = None, None, None, False
            prefetched_resume[key] = (cwd, sid, kind, t_path, dir_ok, state, model, effort, held)

        # Stage 3 (brief lock): reject superseded passes and revalidate per-group lifecycle versions before commit.
        to_create = []
        to_finalize = []
        up_note_to_send = None
        missing_posts = []
        deferred_posts = []
        deferred_sends = []
        deferred_bg = []
        deferred_renames = []
        with self.lock:
            if my_sync_gen < int(self.__dict__.get("_committed_sync_gen", 0)):
                return
            self._committed_sync_gen = my_sync_gen
            for key, rec, binding in found:
                if key not in stage1_versions:
                    continue
                snap_old_key, snap_ver = stage1_versions[key]
                g = self.groups.get(key)
                if g and g.get("status") == "closing":
                    continue  # dissolution in progress or retrying: never rebind or recreate
                reopened = None
                if g and g.get("status") == "closed":
                    reopened = int(g.get("closed") or now)
                    g = None  # reopened after its group was dissolved: start a fresh group
                if snap_old_key is not None:
                    # Expected a rename from snap_old_key -> key: verify neither key mutated concurrently.
                    old_g = self.groups.get(snap_old_key)
                    if (g is not None or old_g is None
                            or self._group_snapshot_version_locked(snap_old_key, old_g)[:6] != snap_ver[:6]):
                        self.last_sync = 0
                        continue
                    g = self._renamed(snap_old_key, key, rec,
                                      reg_line=prefetched_rename_lines.get((snap_old_key, key)),
                                      deferred_renames=deferred_renames)
                elif snap_ver[0] is None:
                    # Expected a new/reopened group at key: verify no group appeared concurrently.
                    if g is not None:
                        self.last_sync = 0
                        continue
                    allowed = (prefetched_new.get(key) or (False,))[0]
                    if not allowed:
                        continue
                    g = dict(rec, status="pending", created=int(now))
                    if reopened:
                        g["reopened"] = reopened  # a new chat: the dissolved one's creation uuid is not reused
                    self.groups[key] = g
                    self._ensure_incarnation_locked(key, fresh=True)
                else:
                    # Expected the exact same existing group incarnation & revision (no concurrent close/reopen/rebind).
                    live_ver = self._group_snapshot_version_locked(key, g)
                    if live_ver[:6] != snap_ver[:6]:
                        self.last_sync = 0
                        continue
                self._rebind(key, g, rec, binding,
                             prefetched_argv=prefetched_argv.get(key),
                             prefetched_tail=prefetched_tails.get(key),
                             deferred_posts=deferred_posts,
                             allow_blocking_fallback=False)
                if (g.get("status") == "pending" and key not in self._creating_inflight
                        and now - self.last_create >= 30):
                    self.last_create = now
                    self._creating_inflight.add(key)
                    to_create.append((key, g, dict(g)))
            self._resume_after_restart(seen, now, fp, boot=boot, prefetched=prefetched_resume,
                                       deferred_posts=deferred_posts, deferred_sends=deferred_sends,
                                       deferred_bg=deferred_bg)
            if self.up_note:
                up_note_to_send = self.up_note
                self.up_note = None
            for key, g in list(self.groups.items()):
                if g.get("status") == "closing":
                    if key not in self._closing_inflight:
                        to_finalize.append((key, g.get("closing_reason") or "重试解散群",
                                            None, g.get("closing_attempt")))
                    continue
                if g.get("status") != "active" or key in seen:
                    continue
                if g.get("remote") and g.get("workspace_id") in unknown:
                    continue  # offline is not gone: keep the group, the connection notice says what is going on
                if g.get("restarting") and now - g["restarting"] < RESTART_GRACE:
                    continue  # /model or /effort is relaunching it
                if g.get("exiting") and now - g["exiting"] < EXIT_GRACE:
                    continue  # /exit is under way: exit() says how it ended (seen for a remote session)
                if not g.get("missing_since"):
                    g["missing_since"] = int(now)
                elif not g.get("missing_told") and now - g["missing_since"] >= MISSING_QUIET:
                    g["missing_told"] = int(now)
                    missing_posts.append(dict(g))
                if now - g["missing_since"] > MISSING_GRACE:
                    self._clear_binding_locked(key)
                    tok = self._dissolve_token_locked(key, g, missing_since=g["missing_since"])
                    to_finalize.append((key, "会话消失超过 30 分钟", tok, None))
            self.save()

        # Stage 4 (off-lock): emit network side effects, background jobs, creations, and dissolutions.
        self._flush_pending_tail_resends()
        for item in deferred_renames:
            self._finish_rename(*item)
        if up_note_to_send:
            self.send(up_note_to_send, user_id=self.owner)
        for text, uid in deferred_sends:
            self.send(text, user_id=uid)
        for snap, text, level in deferred_posts:
            self._post(snap, text, level=level)
        for snap in missing_posts:
            self._post(snap, "⚠️ 找不到这个会话了（终端关了或进程退出）。30 分钟内它回来会自动接上，否则解散这个群。",
                       level=levels.ACTION)
        for fn in deferred_bg:
            self.background(fn)
        for key, g, snap in to_create:
            self._create_group(key, g, snap)
        for key, reason, auth_token, closing_attempt in to_finalize:
            self.finalize(key, reason, auth_token=auth_token, closing_attempt=closing_attempt)

    def _finish_rename(self, old_key, key, g, old_name, new_name, line, suffix):
        line = line if isinstance(line, dict) else (registry.find(old_name, g.get("workspace_id") or "", self.registry_path) or {})
        title = line.get("doing") or suffix  # the registry's task name wins, as when the group was created
        registry.upsert(new_name, line.get("dir") or g.get("cwd") or "", line.get("doing") or title,
                        path=self.registry_path)
        registry.upsert(old_name, line.get("dir") or g.get("cwd") or "", f"已改名为 {new_name}", path=self.registry_path)
        state_dir = HERE / "workdocs"
        old_state, new_state = (state_dir / (re.sub(r"[^\w.-]", "_", n) + ".json") for n in (old_name, new_name))
        if old_state.exists() and not new_state.exists():
            old_state.rename(new_state)
        name = common.redact(f"{new_name} · {title}" if title else new_name)[:60]
        ok, _, err = self.api("PUT", f"/open-apis/im/v1/chats/{g['chat_id']}", data={"name": name})
        if ok:
            with self.lock:
                if self.groups.get(key) is g:
                    g["group_name"] = name
                    self.save()
        self.log(f"{old_key} renamed to {key}; group kept" + ("" if ok else f" (group name not changed: {err})"))
        self._post(dict(g), f"会话改名为 {new_name}，这个群继续使用。", level=levels.RECORD)

    def _renamed(self, old_key, key, rec, *, reg_line=None, deferred_renames=None):
        g = self.groups.pop(old_key)
        old_name, new_name = g.get("name") or old_key.split("/", 1)[-1], rec["name"]
        for table in (self.tails, self.trackers, self.bindings, self._binding_gen,
                      self._tracker_batch_applied, self._batch_tail_epoch,
                      self.__dict__.setdefault("_unpersisted_tracker_progress", {}),
                      self.__dict__.setdefault("_tail_synced_epoch", {}),
                      self.__dict__.setdefault("_bound_tail_observers", {}),
                      self.__dict__.setdefault("_inflight_prompt_ops", {}),
                      self.__dict__.setdefault("_group_incarnation", {}),
                      self.__dict__.setdefault("_group_rev", {})):
            if old_key in table:
                table[key] = table.pop(old_key)
        self.groups[key] = g
        g["name"] = new_name
        self._bump_group_rev_locked(key)
        suffix = (g.get("group_name") or "").split(" · ", 1)[1] if " · " in (g.get("group_name") or "") else ""
        if deferred_renames is not None:
            deferred_renames.append((old_key, key, g, old_name, new_name, reg_line, suffix))
        else:
            self._finish_rename(old_key, key, g, old_name, new_name, reg_line, suffix)
        return g

    def _rebind(self, key, g, rec, binding, *, prefetched_argv=None, prefetched_tail=None, deferred_posts=None,
                allow_blocking_fallback: bool = True):
        changed_session = bool(g.get("session_id") and rec["session_id"] and g["session_id"] != rec["session_id"])
        was_missing = bool(g.get("missing_since"))
        prev_pid_before = g.get("pid")
        prev_pane_before = g.get("pane_id")
        prev_sid_before = g.get("session_id")
        prev_bgen = self._binding_gen_locked(key)
        if g.get("missing_told") and g.get("status") == "active":
            if deferred_posts is not None:
                deferred_posts.append((dict(g), "✅ 会话回来了，继续转发。", levels.RECORD))
            else:
                self._post(g, "✅ 会话回来了，继续转发。", level=levels.RECORD)
        g.pop("missing_since", None)
        g.pop("missing_told", None)
        if g.get("restarting") and rec.get("pid") != g.get("pid"):
            g.pop("restarting", None)
        argv_of = getattr(self.adapter, "argv_of", None)
        rec_sid = rec.get("session_id") or ""
        prov = g.get("permission_provenance")
        prov_sid_changed = bool(
            rec_sid and isinstance(prov, dict) and prov.get("session_id") != rec_sid
        )
        proc_changed = (
            g.get("argv_pid") != rec.get("pid")
            or g.get("argv_process_start") != rec.get("process_start")
            or (rec.get("kind") and g.get("kind") and rec.get("kind") != g.get("kind"))
        )
        if argv_of and not rec.get("remote") and (
            proc_changed
            or changed_session
            or prov_sid_changed
            or g.get("start_argv_refused") == "conflicting_permission_provenance"
        ):
            if prefetched_argv is not None:
                pf_pid, pf_start, _, raw_argv = prefetched_argv
                if pf_pid != rec["pid"] or pf_start != rec.get("process_start"):
                    raw_argv = None
            elif allow_blocking_fallback:
                raw_argv = argv_of(rec["pid"])  # direct _rebind call fallback
            else:
                raw_argv = None
                self.last_sync = 0
            g.pop("start_argv", None)
            g.pop("permission_provenance", None)
            g.pop("start_argv_refused", None)
            kind = rec.get("kind") or g.get("kind") or "claude"
            if raw_argv:
                canon_argv, perm_info, refusal = sanitize_start_argv(kind, raw_argv)
                g["argv_pid"] = rec["pid"]
                if rec.get("process_start"):
                    g["argv_process_start"] = rec["process_start"]
                else:
                    g.pop("argv_process_start", None)
                if refusal:
                    g["start_argv_refused"] = refusal
                else:
                    g["start_argv"] = canon_argv
                    g["permission_provenance"] = {
                        "version": 1,
                        "source": "observed_argv",
                        "kind": kind,
                        "policy": perm_info["policy"],
                        "perm_args": list(perm_info["perm_args"]),
                        "complete": True,
                        "pid": rec["pid"],
                        "process_start": rec.get("process_start"),
                        "session_id": rec_sid or ("" if proc_changed else (g.get("session_id") or "")),
                    }
            else:
                g.pop("argv_pid", None)
                g.pop("argv_process_start", None)
                g["start_argv_refused"] = "argv_unavailable"
        prev_pid, prev_start = g.get("pid"), g.get("process_start")
        g.update({k: rec[k] for k in ("pane_id", "pid", "workspace_id", "agent_status")})
        g.pop("identity_state", None)
        g.pop("identity_consistent_sources", None)
        if not rec.get("remote"):
            state = rec.get("identity_state")
            if state == "conflict" or rec.get("identity_conflict"):
                for k in ("host", "process_start", "comm", "identity_provenance"):
                    g.pop(k, None)
                new_c = dict(rec["identity_conflict"])
                old_c = g.get("identity_conflict")
                same_old = (isinstance(old_c, dict)
                            and old_c.get("host") == new_c.get("host")
                            and old_c.get("pid") == new_c.get("pid"))
                if same_old:
                    merged_sources = sorted(set(old_c.get("sources") or ()) | set(new_c.get("sources") or ()))
                    if merged_sources:
                        new_c["sources"] = merged_sources
                    # Keep prior live-token conflict start if this conflict observation lacked a snapshot.
                    if not new_c.get("process_start") and old_c.get("process_start"):
                        new_c["process_start"] = old_c["process_start"]
                g["identity_conflict"] = new_c
            elif state == "unknown":
                # Unverifiable process snapshot is NOT resolution evidence: retain any unresolved conflict and revoke
                # positive provenance until a consistent verified observation is obtained.
                for k in ("host", "process_start", "comm", "identity_provenance"):
                    g.pop(k, None)
            elif state == "consistent":
                old_c = g.get("identity_conflict")
                old_start = old_c.get("process_start") if isinstance(old_c, dict) else None
                new_start = rec.get("process_start")
                confirmed_new_lifecycle = bool(
                    isinstance(old_c, dict)
                    and (old_c.get("host") != rec.get("host")
                         or old_c.get("pid") != rec.get("pid")
                         or (old_start and new_start and old_start != new_start))
                )
                same_conflict_lifecycle = isinstance(old_c, dict) and not confirmed_new_lifecycle
                if same_conflict_lifecycle:
                    default_sources = ("native",) if old_c.get("reason") == "metadata_conflict" else ("native", "hook")
                    required_sources = set(old_c.get("sources") or default_sources)
                else:
                    required_sources = set()
                observed_sources = set(rec.get("identity_consistent_sources") or ())
                if same_conflict_lifecycle and not required_sources.issubset(observed_sources):
                    # Same live lifecycle missing one or more original conflict evidence channels: retain conflict.
                    for k in ("host", "process_start", "comm", "identity_provenance"):
                        g.pop(k, None)
                else:
                    g.pop("identity_conflict", None)
                    if (prev_pid != rec.get("pid") or prev_start != rec.get("process_start")
                            or not rec.get("identity_provenance")):
                        for k in ("host", "process_start", "comm", "identity_provenance"):
                            g.pop(k, None)
                    if rec.get("identity_provenance"):
                        for k in ("host", "process_start", "comm", "identity_provenance"):
                            if rec.get(k):
                                g[k] = rec[k]
            else:
                for k in ("host", "process_start", "comm", "identity_provenance"):
                    g.pop(k, None)
        g["kind"] = rec.get("kind") or g.get("kind") or "claude"
        if rec.get("remote"):
            g["remote"] = True
        if g.get("bare") and not rec.get("bare") and g.get("status") == "active":
            if not g.pop("moved", None):
                msg = "✅ 这个会话已经不在裸 ssh 窗口里了（搬进了 herdr 或 tmux），群照常用；要派活请发 /input on。"
                if deferred_posts is not None:
                    deferred_posts.append((dict(g), msg, levels.RECORD))
                else:
                    self._post(g, msg, level=levels.RECORD)
            g.pop("bare_told", None)
            g.pop("restarting", None)
        g["bare"] = bool(rec.get("bare"))
        _, new_bgen = self._set_binding_locked(key, binding)
        if changed_session or not g.get("transcript") or key not in self.tails:
            if changed_session:
                self.log(f"{key}: session id changed (/clear?), following new transcript")
                unpub_cs = self.__dict__.setdefault("_unpublished_batch_ids", set())
                for old_pb in self._iter_group_pending_batches(g):
                    if old_pb.get("id"):
                        unpub_cs.discard(old_pb["id"])
                g.pop("pending_batch", None)
                g.pop("pending_batches_extra", None)
                g.pop("tracker_state", None)
                g.pop("checkpoint_reset_id", None)
                g.pop("pending", None)
                g.pop("net_retry_pending", None)
                g.pop("net_retry_turn_gen", None)
                g.pop("net_retry_used", None)
                self._tracker_batch_applied.pop(key, None)
                self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                self._batch_tail_epoch.pop(key, None)
                self.__dict__.setdefault("_tail_synced_epoch", {}).pop(key, None)
                self.__dict__.setdefault("_bound_tail_observers", {}).pop(key, None)
                self.__dict__.setdefault("_inflight_prompt_ops", {}).pop(key, None)
            g["session_id"], g["cwd"], g["transcript"] = rec["session_id"], rec["cwd"], rec["transcript"]
            if g["transcript"]:
                if not changed_session and self._has_pending_reset_publishes():
                    if not self._flush_pending_reset_publishes_locked(raise_on_error=False):
                        self.last_sync = 0
                if not changed_session and self.__dict__.get("_reset_ledger_pending"):
                    ok_rec, resends_rb = self._reconcile_persisted_resets_locked(can_flush_pending=True)
                    if resends_rb:
                        self.__dict__.setdefault("_pending_tail_resends", []).extend(resends_rb)
                    if not ok_rec:
                        self.last_sync = 0
                offset = None if changed_session else g.get("offset")
                fgen = None if changed_session else g.get("fgen")
                if not changed_session and (self.__dict__.get("_reset_ledger_pending")
                                            or self._has_pending_reset_publishes()):
                    new_tail = None
                    self.tails.pop(key, None)
                    self.trackers.pop(key, None)
                    self._tracker_batch_applied.pop(key, None)
                    self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                    self._batch_tail_epoch.pop(key, None)
                    self.__dict__.setdefault("_tail_synced_epoch", {}).pop(key, None)
                    self.__dict__.setdefault("_bound_tail_observers", {}).pop(key, None)
                    self.last_sync = 0
                elif (prefetched_tail is not None
                        and prefetched_tail[0] == g["transcript"]
                        and bool(prefetched_tail[1]) == bool(changed_session)
                        and prefetched_tail[2] == offset
                        and prefetched_tail[3] == fgen):
                    new_tail = prefetched_tail[4]
                elif allow_blocking_fallback:
                    if g["transcript"].startswith("remote:"):
                        new_tail = self.adapter.open_tail(g, offset, fgen if offset is not None else None)
                    else:
                        if offset is None and g.get("kind") in ("codex", "agy"):
                            offset = fresh_offset(g["transcript"], g.get("created"))
                        new_tail = transcript.Tail(Path(g["transcript"]), offset, fgen=fgen if offset is not None else None)
                else:
                    new_tail = None
                    self.tails.pop(key, None)
                    self.trackers.pop(key, None)
                    self._tracker_batch_applied.pop(key, None)
                    self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                    self._batch_tail_epoch.pop(key, None)
                    self.__dict__.setdefault("_tail_synced_epoch", {}).pop(key, None)
                    self.__dict__.setdefault("_bound_tail_observers", {}).pop(key, None)
                    self.last_sync = 0
                if new_tail is not None:
                    tail_was_reset = bool(hasattr(new_tail, "consume_reset") and new_tail.consume_reset())
                    self.tails[key] = new_tail
                    new_tracker = transcript.tracker_for(g.get("kind"))
                    self.trackers[key] = new_tracker
                    self._tracker_batch_applied.pop(key, None)
                    self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                    self._batch_tail_epoch.pop(key, None)
                    obs_ok = self._bind_tail_observer_locked(key, g, new_tail, raise_on_error=False)
                    fs_new = self._tail_fence_state(new_tail)
                    if fs_new is not None and (obs_ok or fs_new[0] == 0):
                        self.__dict__.setdefault("_tail_synced_epoch", {})[key] = (id(new_tail), fs_new[0])
                    else:
                        self.__dict__.setdefault("_tail_synced_epoch", {}).pop(key, None)
                    if tail_was_reset:
                        g.pop("tracker_state", None)
                        if obs_ok and fs_new is not None and fs_new[4]:
                            g["checkpoint_reset_id"] = str(fs_new[4])
                        unpub_tr = self.__dict__.setdefault("_unpublished_batch_ids", set())
                        for pb_tr in self._iter_group_pending_batches(g):
                            pb_tr["stream_reset"] = True
                            pb_tr["tracker_state_after"] = None
                            if pb_tr.get("id"):
                                unpub_tr.add(pb_tr["id"])
                    if new_tail.offset is not None:
                        g["offset"] = new_tail.offset
                    elif changed_session:
                        g.pop("offset", None)
                    if getattr(new_tail, "fgen", None):
                        g["fgen"] = new_tail.fgen
                    elif changed_session:
                        g.pop("fgen", None)
                    if not changed_session and not tail_was_reset and not isinstance(g.get("pending_batch"), dict):
                        self._restore_tracker_state_locked(
                            g, new_tracker, new_tail.offset, getattr(new_tail, "fgen", None),
                        )
        if (was_missing or changed_session or new_bgen != prev_bgen
                or g.get("pid") != prev_pid_before or g.get("pane_id") != prev_pane_before
                or g.get("session_id") != prev_sid_before):
            self._bump_group_rev_locked(key)

    def _create_group(self, key, g, snap=None):
        try:
            snap = snap if isinstance(snap, dict) else dict(g)
            title = snap.get("title") or registry.task_of(
                (registry.find(snap["name"], snap["workspace_id"], self.registry_path) or {}).get("doing") or ""
            )
            shown = f"{snap['workspace_id']}/{snap['name']}" if snap.get("remote") else snap["name"]
            kind = snap.get("kind") or "claude"
            if kind != "claude":
                shown += f"（{kind}）"  # the group name says which agent it is
            name = common.redact(f"{shown} · {title}" if title else shown)
            seed = uuid.uuid5(uuid.NAMESPACE_URL, f"lark-cc-bridge:{key}:{snap.get('session_id')}"
                              + (f":{snap['reopened']}" if snap.get("reopened") else "")).hex
            with self.lock:
                self._check_leading_or_raise()
                owner = self.owner
                if self.groups.get(key) is not g or g.get("status") != "pending":
                    return
            ok, data, err = self.api("POST", "/open-apis/im/v1/chats",
                                     params={"uuid": seed[:50], "set_bot_manager": True, "user_id_type": "open_id"},
                                     data={"name": name[:60], "owner_id": owner, "user_id_list": [owner],
                                           "chat_mode": "group", "chat_type": "private",
                                           "description": f"{KIND_LABEL.get(kind, kind)} 会话 {snap['name']}"[:100]})
            if not ok or not (data or {}).get("chat_id"):
                self.log(f"create group for {key} failed: {err}")
                return
            chat_id = data["chat_id"]
            with self.lock:
                if self.groups.get(key) is not g or g.get("status") != "pending":
                    return
                self._check_leading_or_raise()
                g.update(chat_id=chat_id, status="active", group_name=name[:60])
                self.save()
                active_snap = dict(g)
            self.log(f"group {chat_id} for {key}")
            if self.style:
                self.style.on_created(key, active_snap)  # agent icon as avatar, kind and place tags; background, best-effort
            self._post(active_snap, self._help(active_snap))
            self._learn_bot_id(chat_id)
            self._bare_notice(g)
        finally:
            with self.lock:
                self._creating_inflight.discard(key)

    def _bare_notice(self, g):
        """Once per group: a remote session in a bare ssh window gets the red warning and the way to move it."""
        with self.lock:
            if not g.get("bare") or g.get("bare_told") or not g.get("chat_id"):
                return
            g["bare_told"] = int(self.clock())
            snap = dict(g)
            self.save()
        kind = snap.get("kind") or "claude"
        sid = snap.get("session_id") or "会话号"
        self._post(snap, BARE_WARNING.format(host=snap.get("workspace_id"), cwd=snap.get("cwd") or "~", sid=sid,
                                             resume=remote_agent.kind_resume_command(kind, sid)), level=levels.ACTION)

    def _help(self, g):
        kind = g.get("kind") or "claude"
        if g.get("remote"):
            import remote_backend
            text = remote_backend.REMOTE_HELP.format(host=g.get("workspace_id"))
            text = text.replace("Claude Code", KIND_LABEL.get(kind, kind)) if kind != "claude" else text
            if g.get("bare"):
                text = text.replace("（herdr 或 tmux 里）", "（直接开在 ssh 窗口里）") + (
                    "\n\n它直接开在 ssh 窗口里，群里没法往里打字。发 /move-herdr（不用 @，手机上就行），"
                    "桥会等这一轮做完，把它搬到服务器的 herdr，还是这个群。")
            return text
        return GROUP_HELP if kind == "claude" else KIND_HELP.format(label=KIND_LABEL.get(kind, kind))

    def _learn_bot_id(self, chat_id):
        with self.lock:
            if self.bot_open_id:
                return
        ok, payload, _ = self.lark(["im", "+chat-members-list", "--as", "bot", "--chat-id", chat_id,
                                    "--member-types", "bot"])
        bots = (((payload or {}).get("data") or {}).get("bots")) or []
        ids = [b.get("member_id") or b.get("open_id") or b.get("bot_id") for b in bots if isinstance(b, dict)]
        ids = [i for i in ids if isinstance(i, str) and i.startswith("ou_")]
        if ok and len(ids) == 1:
            with self.lock:
                if not self.bot_open_id:
                    self.bot_open_id = ids[0]
                    self.save()

    def humans(self, chat_id) -> tuple:
        """(count, {open_id: name}) for users in the group, cached 5 min."""
        with self.lock:
            hit = self.members_cache.get(chat_id)
            if hit and self.clock() - hit[0] < 300:
                return hit[1], dict(hit[2])
        ok, payload, _ = self.lark(["im", "+chat-members-list", "--as", "bot", "--chat-id", chat_id,
                                    "--member-types", "user"])
        users = (((payload or {}).get("data") or {}).get("users")) or []
        names = {u.get("member_id"): u.get("name") for u in users if isinstance(u, dict)}
        count = len(names) if ok else 1
        with self.lock:
            self.members_cache[chat_id] = (self.clock(), count, dict(names))
        return count, names

    # ------------------------------------------------------------ posting
    @staticmethod
    def _accepts_kwarg(fn, name: str) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        if name in sig.parameters:
            return True
        return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())

    def _post(self, g, text, mention=None, level=None, note="", full=None, summary=None, seed=None):
        """level: levels.ACTION / RESULT / RECORD; None is a plain reply to what the user just sent (levels.py)."""
        if not g.get("chat_id"):
            return common.SendReceipt([], status="rejected", total_chunks=0, failed_chunks=1, reason="missing_chat_id")
        if self._is_test(g) and level == levels.ACTION:
            level, mention = levels.RECORD, None  # a test session: never "要你处理", never @ the user
        session = (g.get("group_name") or g.get("name") or "").split(" · ")[0]
        kw = {"session": session, "mention": mention, "note": note, "full": full, "summary": summary}
        if seed is not None and self._accepts_kwarg(self.poster.post, "seed"):
            kw["seed"] = str(seed)
        return self.poster.post(g["chat_id"], level or levels.REPLY, text, **kw)

    @staticmethod
    def _is_test(g) -> bool:
        """Sessions in the test folders testdirs.py makes (/tmp/lark-bridge-tests-<uid>/, here or on a host)."""
        return bool(g.get("cwd")) and testdirs.is_test_path(g["cwd"], bool(g.get("remote")))

    def _react(self, message_id, emoji="OK"):
        if message_id:
            self.api("POST", f"/open-apis/im/v1/messages/{message_id}/reactions",
                     data={"reaction_type": {"emoji_type": emoji}})

    def screen(self, key, lines=45) -> str:
        with self.lock:
            binding = self.bindings.get(key)
        if not binding:
            raise AdapterError("not_bound")
        return common.redact(self.adapter.read(binding, lines))

    def _is_owner_event(self, ev: dict) -> bool:
        with self.lock:
            owner = self.owner
        return ev.get("sender_type") == "user" and ev.get("sender_id") == owner

    def _handle_decision(self, g: dict, d: rules.Decision, ev: dict, caught_up: str = "", *,
                         blocked: bool = False) -> Optional[str]:
        """Centralized authorization, catch-up replay and remote-input gate for group events."""
        with self.lock:
            is_owner = self._is_owner_event(ev)
            if d.kind in ("ignore", "reject"):
                return None
            if not d.human and d.kind != "task":
                return "机器人只能派文字任务，不能按键、选菜单或发斜杠命令。"
            if not is_owner and rules.is_owner_only(d, blocked=blocked):
                return "菜单选择和审批只有群主本人能用。" if d.kind == "keys" and d.command == "choose" else "这个命令只有群主本人能用。"
            gone = (d.kind == "command" and d.command == "exit" and g.get("missing_told") and not caught_up
                    and self.key_of(g) not in self.bindings and is_owner)
            if g.get("remote") and not gone:
                refusal = self._remote_gate(g, d, caught_up, is_owner=is_owner)
                if refusal:
                    return refusal
            if caught_up:
                refusal = rules.catchup_refusal(d, remote=bool(g.get("remote")))
                if refusal:
                    return refusal
            return None

    @staticmethod
    def _supports_write_guard(fn) -> bool:
        try:
            return "write_guard" in inspect.signature(fn).parameters
        except (TypeError, ValueError):
            return False

    def _make_write_guard(self, key, g, binding, *, owner: bool = True, allow_system: bool = False,
                          owner_ev: dict = None, expected_bgen: Optional[int] = None,
                          auto_trust: bool = False, pre_rev: Optional[int] = None,
                          error_prefix: str = ""):
        """Return a context-manager factory that re-acquires `self.lock` and revalidates live leadership,
        group lifecycle, owner, remote input policy, and binding identity right before each terminal write."""
        lock = getattr(self, "lock", None)
        cm = lock if lock is not None else contextlib.nullcontext()
        groups_map = getattr(self, "groups", None)
        bindings_map = getattr(self, "bindings", None)
        bgen_map = getattr(self, "_binding_gen", None)
        check_lead = getattr(self, "_check_leading_or_raise", None)

        def _fail(code: str):
            if code == "leadership_lost" or not error_prefix:
                raise AdapterError(code)
            raise AdapterError(f"{error_prefix}{code}")

        @contextlib.contextmanager
        def _guard():
            with cm:
                if callable(check_lead):
                    check_lead()
                if groups_map is not None and (groups_map.get(key) is not g or g.get("status") != "active"):
                    _fail("group_not_active")
                if auto_trust:
                    if g.get("auto_trust_done"):
                        _fail("auto_trust_done")
                    if binding is not None and bindings_map is not None:
                        cur_b = bindings_map.get(key)
                        if cur_b is None or type(cur_b) is not type(binding) or cur_b != binding:
                            _fail("agent_identity_changed")
                        if (expected_bgen is not None and isinstance(bgen_map, dict)
                                and int(bgen_map.get(key, 0)) != expected_bgen):
                            _fail("agent_identity_changed")
                else:
                    if not allow_system:
                        eff_owner = self._is_owner_event(owner_ev) if owner_ev is not None else bool(owner)
                        if not eff_owner:
                            _fail("owner_required")
                    if not self._binding_valid_locked(key, binding, expected_bgen):
                        _fail("agent_identity_changed")
                    if pre_rev is not None:
                        cur_rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
                        if cur_rev != pre_rev:
                            _fail("agent_identity_changed")
                    if g.get("remote") and not allow_system:
                        if g.get("bare"):
                            _fail("bare_ssh_session")
                        if not input_open(g):
                            _fail("remote_read_only")
                yield

        return _guard

    def _dispatch_send_keys(self, binding, keys, *, require_blocked: bool = False,
                            expected_menu: Optional[dict] = None, write_guard=None):
        kw = {"human": True}
        if require_blocked or expected_menu is not None:
            kw["require_blocked"] = True
        if expected_menu is not None:
            kw["expected_menu"] = expected_menu
        fn = self.adapter.send_keys
        if callable(write_guard):
            if GroupManager._supports_write_guard(fn):
                return fn(binding, keys, write_guard=write_guard, **kw)
            with write_guard():
                return fn(binding, keys, **kw)
        return fn(binding, keys, **kw)

    def _dispatch_type_text(self, binding, text, *, expected_menu: Optional[dict] = None, write_guard=None):
        kw = {"human": True}
        if expected_menu is not None:
            kw["expected_menu"] = expected_menu
        fn = self.adapter.type_text
        if callable(write_guard):
            if GroupManager._supports_write_guard(fn):
                return fn(binding, text, write_guard=write_guard, **kw)
            with write_guard():
                return fn(binding, text, **kw)
        return fn(binding, text, **kw)

    def _dispatch_prompt(self, binding, text, *, files=None, who="群主", write_guard=None):
        kw = {"files": files, "who": who} if files else {}
        fn = self.adapter.prompt
        if callable(write_guard):
            if GroupManager._supports_write_guard(fn):
                return fn(binding, text, write_guard=write_guard, **kw)
            with write_guard():
                return fn(binding, text, **kw)
        return fn(binding, text, **kw)

    def _send_keys(self, key, g, binding, keys, *, owner: bool, require_blocked: bool = False,
                   allow_system: bool = False, owner_ev: dict = None, expected_bgen: Optional[int] = None,
                   expected_menu: Optional[dict] = None):
        """Execution-boundary gate for terminal keystrokes with off-lock status preparation."""
        guard = self._make_write_guard(
            key, g, binding, owner=owner, allow_system=allow_system,
            owner_ev=owner_ev, expected_bgen=expected_bgen,
        )
        with guard():
            pass
        if (require_blocked or expected_menu is not None) and self.adapter.status(binding) != "blocked":
            raise AdapterError("not_in_menu")
        return self._dispatch_send_keys(
            binding, keys, require_blocked=require_blocked,
            expected_menu=expected_menu, write_guard=guard,
        )

    def _post_has_attachments(self, ev: dict) -> bool:
        """Metadata-only check (zero downloads) for whether a post message carries images or files."""
        if ev.get("message_type") != "post":
            return False
        if rules.has_image_placeholder(ev.get("content") or ""):
            return True
        mid = ev.get("message_id")
        if not mid:
            return False
        if self.image_refs is attachments.image_refs and self.post_files is attachments.post_file_refs:
            try:
                item = attachments.message(mid, self.api)
            except Exception:
                return False
            content = attachments._content(item)
            return bool(attachments.image_keys(item.get("msg_type"), content) or content.get("files"))
        try:
            refs, refused = _call_opt(self.post_files, mid, api=self.api, owner=self.owner)
            if refs or refused:
                return True
        except attachments.Refused:
            return True
        except Exception:
            pass
        try:
            irefs = _call_opt(self.image_refs, mid, api=self.api, owner=self.owner)
            if irefs:
                return True
        except attachments.Refused:
            return True
        except Exception:
            pass
        return False

    # ------------------------------------------------------------ incoming group messages
    def handle(self, ev: dict, caught_up: str = "") -> bool:
        """True if the event belongs to one of our groups (handled or deliberately ignored)."""
        with self.lock:
            key, g = self.by_chat(ev.get("chat_id"))
            if not g:
                return False
            if g.get("status") != "active":
                return True
            chat_id = g["chat_id"]
            bot_open_id = self.bot_open_id
            owner_snap = self.owner
        if ev.get("sender_id") != bot_open_id:
            self.poster.reset(chat_id)  # someone spoke: the next record line starts a new card
        humans, names = self.humans(chat_id)
        is_owner = self._is_owner_event(ev)
        d = rules.decide(ev, owner=owner_snap, bot_open_id=bot_open_id, bot_name=self.bot_name,
                         humans_in_group=humans)
        if d.kind == "ignore":
            self.log(f"group {key}: ignored ({d.reason})")
            return True
        self.log(f"group {key}: {d.kind} {d.command} from {'owner' if is_owner else 'human' if d.human else 'bot'}")
        prefix = caught_up
        if d.kind == "reject":
            self._post(g, prefix + d.reason)
            return True
        if not is_owner and self._post_has_attachments(ev):
            self._post(g, prefix + "只有群主本人可以在群里发送图片或文件，这条没有下载，也没有交给会话。")
            return True
        refusal = self._handle_decision(g, d, ev, caught_up, blocked=False)
        if refusal:
            self._post(g, prefix + refusal)
            return True
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active":
                return True
            binding = self.bindings.get(key)
            bgen = self._binding_gen_locked(key)
        files = None  # pictures going to a remote host with this task
        held_reserved = None
        newly_written = None
        try:
            if d.kind == "voice":
                if not self._is_owner_event(ev):
                    self._post(g, prefix + "语音只接受群主本人。")
                    return True
                if not self.transcribe:
                    self._post(g, "语音转写没有配置，请发文字。")
                    return True
                heard = self.transcribe(ev.get("message_id"))
                if not heard:
                    self._post(g, "这条语音没听出内容，请再说一次或改发文字。")
                    return True
                self._post(g, f"听到的是：「{heard}」")
                d = rules.Decision("task", text=heard, human=True, owner=True, mention_back=ev.get("sender_id"))
                refusal = self._handle_decision(g, d, ev, caught_up, blocked=False)
                if refusal:
                    self._post(g, prefix + refusal)
                    return True
            if d.kind == "image":
                self._on_image(g, ev, prefix)
                return True
            if d.kind == "file":
                self._on_file(g, ev, prefix)
                return True
            if d.kind == "command":
                return self._command(key, g, binding, d, ev, prefix, caught_up=caught_up, expected_bgen=bgen) or True
            with self.lock:
                if self.groups.get(key) is not g or g.get("status") != "active":
                    return True
                binding = self.bindings.get(key)
                bgen = self._binding_gen_locked(key)
                restarting = g.get("restarting")
            if not binding and restarting and self.clock() - restarting < RESTART_GRACE:
                self._post(g, prefix + self._wait_text(g, "会话正在重开（切换模型或推理强度），这条没有打进去，过十几秒再发。"))
                return True
            if not binding:  # e.g. the session just left a startup dialog and got its real id: look again now
                self.sync(force=True)
                with self.lock:
                    if self.groups.get(key) is not g or g.get("status") != "active":
                        return True
                    binding = self.bindings.get(key)
                    bgen = self._binding_gen_locked(key)
            if not binding:
                self._post(g, prefix + self._wait_text(g, "会话暂时没有绑定到终端（可能刚换了 pane），稍后再发。"))
                return True
            status = self.adapter.status(binding)
            if d.kind == "keys" and d.command == "choose":
                if status != "blocked":
                    d = rules.Decision("task", text=d.text or d.keys[0], human=d.human, owner=self._is_owner_event(ev),
                                       mention_back=d.mention_back)  # no menu on screen: "2" is just an answer
                    refusal = self._handle_decision(g, d, ev, caught_up, blocked=False)
                    if refusal:
                        self._post(g, prefix + refusal)
                        return True
                else:
                    refusal = self._handle_decision(g, d, ev, caught_up, blocked=True)
                    if refusal:
                        self._post(g, prefix + refusal)
                        return True
                    self._choose(key, g, binding, d.keys[0], d, ev, prefix, caught_up=caught_up, expected_bgen=bgen)
                    return True
            if d.kind == "keys":
                if not self._is_owner_event(ev) or caught_up:
                    self._post(g, prefix + ("按键操作只有群主本人能用。" if not self._is_owner_event(ev) else "补收消息不执行按键操作。"))
                    return True
                self._send_keys(key, g, binding, d.keys, owner=True, owner_ev=ev, expected_bgen=bgen)
                with self.lock:
                    self._menu_answered(g)
                self._react(ev.get("message_id"))
                return True
            if d.kind == "type":
                self._type_in_menu(key, g, binding, d, ev, prefix, caught_up=caught_up, expected_bgen=bgen)
                return True
            # task
            if not d.human:
                verdict = self.limiter.check(chat_id)
                if verdict in ("paused", "disabled"):
                    self.log(f"bot task dropped in {key}: {verdict}")
                    return True
                if verdict == "paused_now":
                    self._post(g, "机器人 10 分钟内派活超过 8 次，暂停 30 分钟。群主发 /bots on 可提前恢复。", level=levels.RECORD)
                    self.send(f"【{g['name']}】群里机器人派活过于频繁，已暂停 30 分钟。", user_id=self.owner)
                    self.save()
                    return True
            if status == "blocked":
                if not self._is_owner_event(ev):
                    if d.human:
                        self._post(g, f"{prefix}会话正在等待审批/选择，只有群主本人可以操作，这条没有打进去。")
                    return True
                if caught_up:
                    self._post(g, f"{prefix}会话正在等待审批/选择，补收消息不自动确认菜单，请确认当前状态后重新操作。")
                    return True
                screen = self.adapter.read(binding, 45)
                labels = menu_labels(screen)
                digit = menu_answer(d.text, labels)
                if digit:
                    exp_label = labels[int(digit) - 1] if 1 <= int(digit) <= len(labels) else None
                    self._choose(
                        key, g, binding, digit, d, ev, prefix, screen=screen, caught_up=caught_up,
                        expected_bgen=bgen,
                        expected_menu_digest=self._screen_menu_digest(screen),
                        expected_answer_text=d.text,
                        expected_label=exp_label,
                    )
                elif labels:
                    listing = "  ".join(f"{i}. {label}" for i, label in enumerate(labels, 1))
                    self._post(g, f"{prefix}它停在选项上，没看懂要选哪一项，这条没有打进去。请回「@机器人 数字」：{listing}")
                else:
                    self._post_menu(key, g, force=True, screen=screen)
                return True
            text = d.text
            if not is_owner:
                who = names.get(ev.get("sender_id")) or ("机器人" if not d.human else "同事")
                text = f"【来自 {who}】{text}"
            if d.human and ev.get("reply_to"):  # a reply quoting a card or message: its text goes along, as reference
                text += "\n\n" + quoted.quote_of(ev["reply_to"], self.api, who="群里", limit=self.QUOTE_LIMIT,
                                                   log=self.log)
            try:
                text, files, held_reserved, newly_written = self._prepare_images(g, ev, d, text, prefix)
            except _AttachmentRefused as exc:
                self._post(g, prefix + str(exc))
                return True
            self._deliver(
                key, g, binding, text, origin="group", mention=d.mention_back,
                message_id=ev.get("message_id"), busy=(status == "working"), notice=prefix, files=files,
                owner_ev=ev, require_owner=bool(is_owner or g.get("remote") or files or newly_written or held_reserved),
                caught_up=bool(caught_up), held_reserved=held_reserved, newly_written=newly_written,
                expected_bgen=bgen,
            )
        except AdapterError as exc:
            if newly_written:
                self._cleanup_downloaded(newly_written)
            if exc.code in ("leadership_lost", "group_not_active"):
                return True
            if exc.code == "catchup_blocked_menu":
                self._post(g, f"{prefix}会话正在等待审批/选择，补收消息不自动确认菜单，请确认当前状态后重新操作。")
                return True
            if exc.code in ("menu_changed", "menu_cursor_changed", "menu_cursor_mismatch", "menu_cursor_missing"):
                self._post(g, f"{prefix}菜单内容已变化，刚才的操作没有执行，请看当前最新菜单后重新回复。")
                return True
            if exc.code == "model_command_refused":
                self._post(g, prefix + "换模型或推理强度请直接发 /model、/effort（不用 @，仅群主）。")
                return True
            if exc.code == "not_in_menu":
                self._post(g, prefix + "现在没有停在菜单上，这项操作只能在菜单确认界面使用，这条没有打进去。")
                return True
            if exc.code in ("control_characters", "shell_mode_refused", "slash_command_refused"):
                self._post(g, prefix + rules._type_rejection_reason(exc.code) if exc.code != "control_characters"
                           else prefix + "内容包含不允许的控制字符，这条没有打进去。")
                return True
            if exc.code == "owner_required":
                self._post(g, prefix + "这项操作只有群主本人能用，这条没有打进去。")
                return True
            if exc.code.startswith("delivery_unknown:") and not g.get("remote"):
                self._post(g, prefix + f"⚠️ 不确定这条操作有没有生效（{exc.code.split(':', 1)[1]}）。请先发 /screen 看一下，别急着重发。")
                return True
            if g.get("remote"):
                kept = ""
                if files and (exc.code.startswith("remote_not_sent:") or exc.code == "remote_unavailable"):
                    self._restore_pending_items(g["chat_id"], files, held_reserved)
                    kept = f"附件还留着，{attachments.GROUP_WAIT // 60} 分钟内下一条 @机器人 会带上。"
                self._post(g, prefix + remote_error_text(exc.code) + kept)
                return True
            self._post(g, prefix + self._wait_text(
                g, f"没有发进去（{exc.code}）。终端里的会话可能变了，我会在下次同步时重新核对。"))
            with self.lock:
                self._clear_binding_locked(key, expected=binding)
        except Exception:
            if newly_written:
                self._cleanup_downloaded(newly_written)
            raise
        return True

    def _deliver(self, key, g, binding, text, *, origin, mention=None, message_id=None, busy=False, notice="",
                 label="", files=None, who="群主", owner_ev=None, require_owner: bool = False,
                 caught_up: bool = False, held_reserved=None, newly_written=None,
                 expected_bgen: Optional[int] = None, expected_turn_gen: Optional[int] = None,
                 before_dispatch: Optional[Callable] = None):
        try:
            text = remote_agent.sanitize_terminal_text(text, action="prompt")
        except ValueError as exc:
            code = str(exc)
            raise AdapterError("invalid_prompt" if code == "empty_text" else code) from None
        if caught_up:
            with self.lock:
                is_rem_pre = bool(self.groups.get(key) is g and g.get("remote"))
            if not is_rem_pre and self.adapter.status(binding) == "blocked":
                raise AdapterError("catchup_blocked_menu")
        # Stage 1 (brief lock): pre-check authorization and capture full lifecycle token before off-lock preflight.
        with self.lock:
            self._check_leading_or_raise()
            if self.groups.get(key) is not g or g.get("status") != "active":
                raise AdapterError("group_not_active")
            if not self._binding_valid_locked(key, binding, expected_bgen):
                raise AdapterError("agent_identity_changed")
            if require_owner and owner_ev is not None and not self._is_owner_event(owner_ev):
                raise AdapterError("owner_required")
            if origin == "netretry" and expected_turn_gen is not None:
                if int(g.get("turn_gen") or 0) != expected_turn_gen:
                    raise AdapterError("stale_net_retry")
            is_remote = bool(g.get("remote"))
            if is_remote:
                if g.get("bare"):
                    raise AdapterError("bare_ssh_session")
                if not input_open(g):
                    raise AdapterError("remote_read_only")
            pre_inc = self._ensure_incarnation_locked(key)
            pre_rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
            pre_bgen = expected_bgen if expected_bgen is not None else self._binding_gen_locked(key)
            pre_sid = g.get("session_id") or ""
            pre_owner = self.owner
            pre_transcript = g.get("transcript") or ""

        op_id = uuid.uuid4().hex[:12]
        expands_remotely = bool(is_remote and files)
        start_box = [None]
        dispatched_box = [False]
        submitted_meta = [None]  # (cur_turn_gen, pre_turn_gen, pre_last_prompt_at, pre_net_retry_tuple)

        def _same_prompt_lifecycle_locked() -> bool:
            if self.still_leading is not None and not self.still_leading():
                return False
            return (
                self.groups.get(key) is g
                and g.get("status") == "active"
                and self._ensure_incarnation_locked(key) == pre_inc
                and int(self.__dict__.setdefault("_group_rev", {}).get(key, 1)) == pre_rev
                and self._binding_valid_locked(key, binding, pre_bgen)
                and (g.get("session_id") or "") == pre_sid
                and (not require_owner or self.owner == pre_owner)
            )

        def _discard_inflight_op_locked() -> None:
            ops_map = self.__dict__.setdefault("_inflight_prompt_ops", {})
            ops = ops_map.get(key)
            if isinstance(ops, set):
                ops.discard(op_id)
                if not ops:
                    ops_map.pop(key, None)

        def _release_unresolved_op_locked(mutated: bool = False) -> tuple:
            """Clear in-flight tracking and any unresolved `digest_pending` placeholder owned by `op_id`.
            Returns `(should_flush_deferred, tail_ref, tracker_ref)` for off-lock delivery."""
            _discard_inflight_op_locked()
            removed = bool(mutated)
            if expands_remotely and self.groups.get(key) is g:
                pend = g.get("pending")
                if isinstance(pend, list):
                    kept = [e for e in pend
                            if not (isinstance(e, dict) and e.get("_op_id") == op_id and e.get("digest_pending"))]
                    if len(kept) != len(pend):
                        g["pending"] = kept
                        removed = True
            can_lead = (self.still_leading is None or self.still_leading())
            if removed and can_lead:
                try:
                    self.save()
                except Exception:
                    pass
            should_flush = bool(
                can_lead
                and self.groups.get(key) is g
                and g.get("status") == "active"
                and self._has_deferred_turns_locked(g)
            )
            return (should_flush, self.tails.get(key), self.trackers.get(key))

        def _rollback_submitted_locked() -> bool:
            _discard_inflight_op_locked()
            meta = submitted_meta[0]
            if meta is None or not _same_prompt_lifecycle_locked():
                return False
            cur_tg, prev_tg, prev_lpa, prev_nr = meta
            pend = g.get("pending")
            if isinstance(pend, list):
                g["pending"] = [e for e in pend if not (isinstance(e, dict) and e.get("_op_id") == op_id)]
            if origin != "netretry" and int(g.get("turn_gen") or 0) == cur_tg:
                if prev_tg:
                    g["turn_gen"] = prev_tg
                else:
                    g.pop("turn_gen", None)
                if prev_lpa is None:
                    g.pop("last_prompt_at", None)
                else:
                    g["last_prompt_at"] = prev_lpa
                nr_p, nr_tg, nr_u = prev_nr
                if nr_p is not None:
                    g["net_retry_pending"] = nr_p
                if nr_tg is not None:
                    g["net_retry_turn_gen"] = nr_tg
                if nr_u is not None:
                    g["net_retry_used"] = nr_u
            submitted_meta[0] = None
            return True

        @contextlib.contextmanager
        def _prompt_guard():
            with self.lock:
                self._check_leading_or_raise()
                if (self.groups.get(key) is not g or g.get("status") != "active"
                        or self._ensure_incarnation_locked(key) != pre_inc
                        or int(self.__dict__.setdefault("_group_rev", {}).get(key, 1)) != pre_rev
                        or (g.get("session_id") or "") != pre_sid):
                    raise AdapterError("group_not_active")
                if not self._binding_valid_locked(key, binding, pre_bgen):
                    raise AdapterError("agent_identity_changed")
                if require_owner and (self.owner != pre_owner or (owner_ev is not None and not self._is_owner_event(owner_ev))):
                    raise AdapterError("owner_required")
                if origin == "netretry" and expected_turn_gen is not None:
                    if int(g.get("turn_gen") or 0) != expected_turn_gen:
                        raise AdapterError("stale_net_retry")
                if g.get("remote"):
                    if g.get("bare"):
                        raise AdapterError("bare_ssh_session")
                    if not input_open(g):
                        raise AdapterError("remote_read_only")
                if callable(before_dispatch) and not dispatched_box[0]:
                    before_dispatch()
                    dispatched_box[0] = True
                tail_cur = self.tails.get(key)
                start_box[0] = tail_cur.offset if tail_cur else None
                # Prepare submission-ordered attribution before releasing lock so a fast transcript poll
                # cannot outrun attribution and concurrent prompts keep exact submission order.
                # For remote attachment prompts, the remote agent expands `text` with actual remote file paths,
                # so mark `digest_pending` until Stage 3 installs the exact submitted digests.
                if submitted_meta[0] is None:
                    now_ts0 = int(self.clock())
                    prev_tg = int(g.get("turn_gen") or 0)
                    prev_lpa = g.get("last_prompt_at")
                    prev_nr = (g.get("net_retry_pending"), g.get("net_retry_turn_gen"), g.get("net_retry_used"))
                    if origin != "netretry":
                        g.pop("net_retry_pending", None)
                        g.pop("net_retry_turn_gen", None)
                        g.pop("net_retry_used", None)
                        cur_tg = prev_tg + 1
                        g["turn_gen"] = cur_tg
                        g["last_prompt_at"] = now_ts0
                    else:
                        cur_tg = prev_tg
                    if expands_remotely:
                        self.__dict__.setdefault("_inflight_prompt_ops", {}).setdefault(key, set()).add(op_id)
                        entry0 = {
                            "_op_id": op_id,
                            "digest_pending": True,
                            "digest_pending_since": now_ts0,
                            "preview": _first_line(" ".join(common.redact(text).split()), 50),
                            "origin": origin,
                            "mention": mention,
                            "label": label,
                            "at": now_ts0,
                            "turn_gen": cur_tg,
                        }
                    else:
                        full_h0, probe_h0 = remote_agent.prompt_digests(text)
                        entry0 = {
                            "_op_id": op_id,
                            "prompt_full_sha256": full_h0,
                            "probe_sha256": probe_h0,
                            "preview": _first_line(" ".join(common.redact(text).split()), 50),
                            "origin": origin,
                            "mention": mention,
                            "label": label,
                            "at": now_ts0,
                            "turn_gen": cur_tg,
                        }
                    g.setdefault("pending", []).append(entry0)
                    g["pending"] = g["pending"][-20:]
                    submitted_meta[0] = (cur_tg, prev_tg, prev_lpa, prev_nr)
                try:
                    yield
                except Exception as exc:
                    if not (isinstance(exc, AdapterError) and exc.code.startswith("delivery_unknown:")
                            or isinstance(exc, subprocess.TimeoutExpired)):
                        _rollback_submitted_locked()
                    raise

        # Stage 2 (off-lock): run adapter _check / remote payload & attachment prep off-lock; _prompt_guard
        # re-acquires self.lock immediately around terminal submission.
        try:
            result = self._dispatch_prompt(binding, text, files=files, who=who, write_guard=_prompt_guard)
        except Exception as exc:
            flush_info = (False, None, None)
            with self.lock:
                rolled_back = False
                if isinstance(exc, AdapterError) and exc.code.startswith("remote_not_sent:"):
                    rolled_back = _rollback_submitted_locked()
                flush_info = _release_unresolved_op_locked(mutated=rolled_back)
            if flush_info[0]:
                try:
                    self._deliver_pending_batch(key, g, flush_info[1], flush_info[2])
                except Exception:
                    pass
            raise
        start = start_box[0]
        # Stage 3 (brief lock): commit completion ONLY to the exact lifecycle that owned submission.
        should_flush_deferred = False
        flush_tail_ref = None
        flush_tracker_ref = None
        with self.lock:
            if not _same_prompt_lifecycle_locked():
                should_flush_deferred, flush_tail_ref, flush_tracker_ref = _release_unresolved_op_locked()
                lifecycle_ok = False
            else:
                lifecycle_ok = True
                _discard_inflight_op_locked()
                if held_reserved and g.get("chat_id"):
                    self._consume_pending_locked(g["chat_id"], held_reserved)
                res_full = (
                    result["prompt_full_sha256"]
                    if isinstance(result, dict)
                    and isinstance(result.get("prompt_full_sha256"), str)
                    and len(result["prompt_full_sha256"]) == 64
                    else None
                )
                res_probe = (
                    result["probe_sha256"]
                    if isinstance(result, dict)
                    and isinstance(result.get("probe_sha256"), str)
                    and len(result["probe_sha256"]) == 64
                    else None
                )
                pend = g.setdefault("pending", [])
                matched_entry = next((e for e in pend if isinstance(e, dict) and e.get("_op_id") == op_id), None)
                if expands_remotely:
                    if matched_entry is not None:
                        if res_full:
                            matched_entry["prompt_full_sha256"] = res_full
                            if res_probe:
                                matched_entry["probe_sha256"] = res_probe
                            matched_entry.pop("digest_pending", None)
                            matched_entry.pop("digest_pending_since", None)
                            matched_entry.pop("_op_id", None)
                        else:
                            # Remote attachment result did not report the expanded prompt's digest:
                            # never install the unexpanded hash or leave `digest_pending` stranding turns.
                            pend.remove(matched_entry)
                    elif submitted_meta[0] is None and res_full:
                        now_ts = int(self.clock())
                        if origin != "netretry":
                            g.pop("net_retry_pending", None)
                            g.pop("net_retry_turn_gen", None)
                            g.pop("net_retry_used", None)
                            cur_turn_gen = int(g.get("turn_gen") or 0) + 1
                            g["turn_gen"] = cur_turn_gen
                            g["last_prompt_at"] = now_ts
                        else:
                            cur_turn_gen = int(g.get("turn_gen") or 0)
                        new_e = {
                            "prompt_full_sha256": res_full,
                            "preview": _first_line(" ".join(common.redact(text).split()), 50),
                            "origin": origin,
                            "mention": mention,
                            "label": label,
                            "at": now_ts,
                            "turn_gen": cur_turn_gen,
                        }
                        if res_probe:
                            new_e["probe_sha256"] = res_probe
                        pend.append(new_e)
                        g["pending"] = pend[-20:]
                else:
                    full_h, probe_h = remote_agent.prompt_digests(text)
                    if res_full:
                        full_h = res_full
                    if res_probe:
                        probe_h = res_probe
                    if matched_entry is not None:
                        matched_entry["prompt_full_sha256"] = full_h
                        matched_entry["probe_sha256"] = probe_h
                        matched_entry.pop("digest_pending", None)
                        matched_entry.pop("digest_pending_since", None)
                        matched_entry.pop("_op_id", None)
                    elif submitted_meta[0] is None:
                        now_ts = int(self.clock())
                        if origin != "netretry":
                            g.pop("net_retry_pending", None)
                            g.pop("net_retry_turn_gen", None)
                            g.pop("net_retry_used", None)
                            cur_turn_gen = int(g.get("turn_gen") or 0) + 1
                            g["turn_gen"] = cur_turn_gen
                            g["last_prompt_at"] = now_ts
                        else:
                            cur_turn_gen = int(g.get("turn_gen") or 0)
                        pend.append({
                            "prompt_full_sha256": full_h,
                            "probe_sha256": probe_h,
                            "preview": _first_line(" ".join(common.redact(text).split()), 50),
                            "origin": origin,
                            "mention": mention,
                            "label": label,
                            "at": now_ts,
                            "turn_gen": cur_turn_gen,
                        })
                        g["pending"] = pend[-20:]
                self.save()
                should_flush_deferred = self._has_deferred_turns_locked(g)
                flush_tail_ref = self.tails.get(key)
                flush_tracker_ref = self.trackers.get(key)
                transcript_file = pre_transcript if (g.get("transcript") or "") == pre_transcript else None
                group_snap = dict(g)
        if should_flush_deferred:
            self._deliver_pending_batch(key, g, flush_tail_ref, flush_tracker_ref)
        if not lifecycle_ok:
            return
        if busy:
            self._post(group_snap, notice + "会话正忙，这条会插进当前这一轮。")
        if is_remote:  # the remote agent already looked for it in the transcript (8 s)
            if isinstance(result, dict) and result.get("delivered"):
                if message_id:
                    self._react(message_id)
            else:
                self._post(group_snap, "⚠️ 已经打进去并按了回车，但 8 秒内没在会话记录里看到这条。发 /screen 看一下再决定，"
                                       "别急着重发。")
            return
        if transcript_file and start is not None:
            self._spawn_bg(lambda: self._confirm(group_snap, Path(transcript_file), start, text, message_id))

    def _confirm(self, g, path, start, text, message_id, wait=8.0):
        probe_tail = transcript.Tail(path, start)
        seen = []
        deadline = self.clock() + wait
        while True:
            seen += probe_tail.read()
            if transcript.delivered_kind(g.get("kind"), seen, text):
                if message_id:
                    self._react(message_id)
                return True
            if self.clock() >= deadline:
                self._post(g, "⚠️ 8 秒内会话记录里没看到这条，可能没送达。发 /screen 看一下再决定是否重发。")
                return False
            self.sleep(1)

    def _type_in_menu(self, key, g, binding, d, ev, prefix="", caught_up="", *, expected_bgen: Optional[int] = None):
        if caught_up or not self._is_owner_event(ev):
            raise AdapterError("owner_required")
        try:
            text = remote_agent.sanitize_terminal_text(d.text, action="type")
        except ValueError as exc:
            code = str(exc)
            raise AdapterError("invalid_prompt" if code == "empty_text" else code) from None
        # Step 1 (brief lock): validate initial authorization and snapshot posted menu hash & revision.
        guard0 = self._make_write_guard(key, g, binding, owner=True, owner_ev=ev, expected_bgen=expected_bgen)
        with guard0():
            posted_hash = g.get("menu_hash")
            pre_rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
            snap0 = dict(g)
        guard_first = self._make_write_guard(
            key, g, binding, owner=True, owner_ev=ev, expected_bgen=expected_bgen, pre_rev=pre_rev,
        )
        # Step 2 (off-lock): inspect live status & screen and build ONE original expected_menu contract.
        if self.adapter.status(binding) != "blocked":
            raise AdapterError("not_in_menu")
        screen = self.adapter.read(binding, 45)
        if posted_hash and self._screen_menu_digest(screen) != posted_hash:
            self._post(snap0, f"{prefix}菜单内容已变化，自定义输入没有发送，请看当前最新菜单后重新操作。")
            self._post_menu(key, g, force=True, screen=screen)
            return
        m = re.search(r"(\d)[.)]\s*Type something", screen)
        type_digit = m.group(1) if m else None
        expected_menu = remote_agent.build_expected_menu("type", screen, type_digit=type_digit)
        if type_digit is None:
            self._dispatch_type_text(binding, text, expected_menu=expected_menu, write_guard=guard_first)
            with self.lock:
                if self.groups.get(key) is g:
                    self._menu_answered(g)
            self._react(ev.get("message_id"))
            return
        # Step 3a: send the option digit to open custom input while preserving original expected_menu.
        self._dispatch_send_keys(
            binding, [type_digit], require_blocked=True, expected_menu=expected_menu, write_guard=guard_first,
        )
        self.sleep(0.6)
        # Step 3b (off-lock): verify blocked transition preserves original question/context without rebuilding spec.
        guard_second = self._make_write_guard(
            key, g, binding, owner=True, owner_ev=ev, expected_bgen=expected_bgen,
            pre_rev=pre_rev, error_prefix="delivery_unknown:",
        )
        with guard_second():
            pass
        try:
            st_after = self.adapter.status(binding)
        except AdapterError as exc:
            raise AdapterError(f"delivery_unknown:{exc.code}") from None
        if st_after != "blocked":
            raise AdapterError("delivery_unknown:left_menu_before_type")
        try:
            after_screen = self.adapter.read(binding, 45)
        except AdapterError as exc:
            raise AdapterError(f"delivery_unknown:{exc.code}") from None
        ok_after, why_after = remote_agent.verify_expected_menu(
            after_screen, expected_menu, phase="after_type_select",
        )
        if not ok_after:
            raise AdapterError(f"delivery_unknown:{why_after}")
        try:
            self._dispatch_type_text(binding, text, expected_menu=expected_menu, write_guard=guard_second)
        except AdapterError as exc:
            if exc.code == "leadership_lost" or exc.code.startswith("delivery_unknown:"):
                raise
            raise AdapterError(f"delivery_unknown:{exc.code}") from None
        with self.lock:
            if self.groups.get(key) is g:
                self._menu_answered(g)
        self._react(ev.get("message_id"))

    def _command(self, key, g, binding, d, ev, prefix, caught_up="", *, expected_bgen: Optional[int] = None):
        if not self._is_owner_event(ev):
            self._post(g, prefix + "这个命令只有群主本人能用。")
            return
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            is_remote = bool(g.get("remote"))
            is_bare = bool(g.get("bare"))
            cur_binding = self.bindings.get(key)
            if binding is None:
                binding = cur_binding
                expected_bgen = self._binding_gen_locked(key) if cur_binding is not None else expected_bgen
            snap = dict(g)
        if caught_up:
            refusal = rules.catchup_refusal(d, remote=is_remote)
            if refusal:
                self._post(snap, prefix + refusal)
                return
        cmd = d.command
        if cmd == "help":
            self._post(snap, self._help(snap))
            return
        if cmd == "bots":
            with self.lock:
                self._check_leading_or_raise()
                if self.groups.get(key) is not g or g.get("status") != "active":
                    return
                if not self._is_owner_event(ev):
                    raise AdapterError("owner_required")
                self.limiter.set(g["chat_id"], d.arg == "on")
                self.save()
                snap = dict(g)
            self._post(snap, "已开启机器人派活。" if d.arg == "on" else "已关闭机器人派活。")
            return
        if cmd == "input":
            if not is_remote:
                self._post(snap, "/input 只用于远端会话的群。")
                return
            if is_bare and d.arg == "on":
                self._post(snap, prefix + BARE_REFUSAL, level=levels.ACTION)
                return
            cancelled_switch = False
            with self.lock:
                self._check_leading_or_raise()
                if self.groups.get(key) is not g or g.get("status") != "active":
                    return
                if not self._is_owner_event(ev):
                    raise AdapterError("owner_required")
                if g.get("bare") and d.arg == "on":
                    bare_now = True
                    is_open = False
                else:
                    bare_now = False
                    g["remote_input"] = d.arg == "on"
                    if not g["remote_input"] and g.pop("switch_pending", None) is not None:
                        cancelled_switch = True
                    self.save()
                    is_open = g["remote_input"]
                snap = dict(g)
                owner_now = self.owner
            if bare_now:
                self._post(snap, prefix + BARE_REFUSAL, level=levels.ACTION)
                return
            if is_open:
                self._post(snap, prefix + f"已开放：你（群主）@机器人 的消息会打进 {snap.get('workspace_id')} 上的终端。"
                                          "其他人、其他机器人、其他会话派的活仍然不进。/input off 可以关掉。")
            elif cancelled_switch:
                self._post(snap, prefix + "已关闭，回到只出不进。之前排队的切换已取消。", mention=owner_now)
            else:
                self._post(snap, prefix + "已关闭，回到只出不进。")
            return
        if cmd == "discard":
            if not is_remote:
                self._post(snap, "/discard 只用于远端会话的群。")
                return
            if not binding:
                self._post(snap, prefix + self._wait_text(snap, "会话暂时没有绑定到终端，稍后再试。"))
                return
            try:
                guard = self._make_write_guard(key, g, binding, owner=True, owner_ev=ev, expected_bgen=expected_bgen)
                with guard():
                    pass
                fn_cd = self.adapter.clear_draft
                if GroupManager._supports_write_guard(fn_cd):
                    res = fn_cd(binding, write_guard=guard)
                else:
                    with guard():
                        res = fn_cd(binding)
                with self.lock:
                    snap = dict(g)
                dropped = common.redact(res.get("dropped") or "")
                self._post(snap, prefix + f"已清掉输入框里的草稿：「{dropped}」。现在可以重新发了。")
            except AdapterError as exc:
                if exc.code in ("leadership_lost", "group_not_active"):
                    return
                reason = exc.code.split(":", 1)[-1]
                self._post(snap, prefix + ("输入框是空的，不用清。" if reason == "no_draft" else remote_error_text(exc.code)))
            return
        if cmd == "uncertain":
            arg = (d.arg or "").strip()
            if not arg:
                with self.lock:
                    unc = list(g.get("uncertain_outputs") or ())
                    snap = dict(g)
                if not unc:
                    self._post(snap, prefix + "当前没有未确认送达（uncertain）的隔离输出。")
                    return
                lines_u = [f"⚠️ 未确认送达（已隔离，未自动重发）共 {len(unc)} 条："]
                for rec in unc:
                    rid = rec.get("id") or "?"
                    mids = ",".join(str(m) for m in (rec.get("landed_mids") or ())) or "无"
                    err = common.redact(str(rec.get("error") or "uncertain"))[:80]
                    prev = _first_line(rec.get("text") or "", 60)
                    lines_u.append(f"· {rid} | 已发出ID={mids} | 失败分片={rec.get('failed_chunks', 1)} | 原因={err} | 摘要：{prev}")
                lines_u.append("核实聊天记录后可发 /uncertain ack <ID> 归档单条，或 /uncertain clear 归档全部。")
                self._post(snap, prefix + "\n".join(lines_u))
                return
            parts = arg.split(None, 1)
            sub = parts[0].lower()
            target_id = parts[1].strip() if len(parts) > 1 else ""
            if sub == "clear" and not target_id:
                n_cleared = self.reconcile_uncertain(key, None, owner_ev=ev)
                with self.lock:
                    snap = dict(g)
                self._post(snap, prefix + (f"已归档 {n_cleared} 条未确认送达记录。" if n_cleared else "当前没有待归档的未确认送达记录。"))
                return
            if sub == "ack" and target_id:
                n_cleared = self.reconcile_uncertain(key, target_id, owner_ev=ev)
                with self.lock:
                    snap = dict(g)
                self._post(snap, prefix + (f"已归档未确认送达记录 {target_id}。" if n_cleared else f"未找到未确认送达记录 {target_id}。"))
                return
            self._post(snap, prefix + "用法：/uncertain 查看；/uncertain ack <ID> 归档单条；/uncertain clear 归档全部。")
            return
        if cmd in ("model", "effort"):
            self._switch_request(key, g, binding, cmd, d.arg, prefix, owner_ev=ev, expected_bgen=expected_bgen)
            return
        if cmd == "move-herdr":
            self._move_request(key, g, binding, prefix, owner_ev=ev, expected_bgen=expected_bgen)
            return
        if cmd == "exit":
            with self.lock:
                self._check_leading_or_raise()
                if self.groups.get(key) is not g or g.get("status") != "active":
                    return
                if not self._is_owner_event(ev):
                    raise AdapterError("owner_required")
                gone_now = (key not in self.bindings and bool(g.get("missing_told")))
                snap = dict(g)
            if gone_now:
                # the session is already gone (the red "找不到这个会话了" was posted): nothing left to stop, so /exit just
                # closes the group now instead of after the 30-minute wait
                self._post(snap, prefix + "会话已经不在了，现在解散这个群。")
                self.finalize(key, "群里 /exit（会话已经消失）")
                return
        if not binding:
            self._post(snap, prefix + self._wait_text(snap, "会话暂时没有绑定到终端，稍后再试。"))
            return
        if cmd in ("status", "screen") and is_bare:
            self._post(snap, prefix + f"状态：直接开在 ssh 窗口里（{snap.get('workspace_id')}），看不到它的屏幕。"
                       + (f"\n会话号：{snap['session_id']}" if snap.get("session_id") else "")
                       + "\n回复照样会贴进来；要在群里操作，请按红色提示把它搬到 herdr。")
            return
        if cmd in ("status", "screen"):
            status = self.adapter.status(binding)
            lines = 12 if cmd == "status" else 45
            body = self.screen(key, lines)
            model = f"\n模型：{self._model_now(g)}" if cmd == "status" else ""
            if cmd == "status" and snap.get("session_id"):  # what `claude --resume` needs (moving tmux -> herdr, ...)
                model += f"\n会话号：{snap['session_id']}"
            unc_note = ""
            if cmd == "status":
                with self.lock:
                    unc_n = len(g.get("uncertain_outputs") or ())
                if unc_n:
                    unc_note = f"\n⚠️ 未确认送达输出：{unc_n} 条（已隔离，未自动重发；发 /uncertain 查看或归档）"
            self._post(snap, f"{prefix}状态：{status}{model}{unc_note}\n```\n{body[-6000:]}\n```")
            return
        if cmd == "exit":
            self.exit(key, g, binding, owner_ev=ev, expected_bgen=expected_bgen)
            return
        if cmd.startswith("passthrough:"):
            if self.adapter.status(binding) == "blocked":
                self._post_menu(key, g, force=True)
                return
            slash = d.arg if d.arg.startswith("/") else "/" + d.arg
            self._deliver(key, g, binding, slash.strip(), origin="group", mention=ev.get("sender_id"),
                          message_id=ev.get("message_id"), owner_ev=ev, require_owner=True,
                          caught_up=bool(caught_up), expected_bgen=expected_bgen)

    # ------------------------------------------------------------ /model and /effort
    def _note_model_locked(self, g, entry, when):
        """Record actual model/effort under lock; return optional (text, level) verification notice to emit off-lock."""
        kind = g.get("kind") or "claude"
        if kind == "claude":
            msg = entry.get("message") if isinstance(entry, dict) else None
            model = msg.get("model") if isinstance(msg, dict) else None
            if entry.get("type") != "assistant" or not isinstance(model, str) or model.startswith("<"):
                return None
            effort = entry.get("effort")
        else:
            seen = remote_agent.kind_model_of(kind, entry) if isinstance(entry, dict) else None
            if not seen or not seen[0]:
                return None
            model, effort = seen
        g["model_seen"], g["effort_seen"] = model, effort or g.get("effort_seen")
        exp = g.get("switch_expect")
        if exp and (when is None or when >= exp["at"]):
            g.pop("switch_expect", None)
            got = f"{remote_agent.kind_model_label(kind, model)} + {effort or '?'}"
            want = (exp.get("model") in (None, model)) and (exp.get("effort") in (None, effort))
            if want:
                return (f"✅ 核实：这一轮实际用的是 {got}。", levels.RECORD)
            return (f"⚠️ 核实：这一轮实际用的是 {got}，和要切的 "
                    f"{self._combo(exp.get('model'), exp.get('effort'), kind)} "
                    "不一样。发 /model 看一下，需要的话再切一次。", levels.ACTION)
        return None

    def _note_model(self, g, entry, when):
        """Model and effort each turn really ran on (emits any verification notice off-lock)."""
        with self.lock:
            notice = self._note_model_locked(g, entry, when)
            snap = dict(g) if notice else None
        if notice:
            self._post(snap, notice[0], level=notice[1])

    @staticmethod
    def _combo(model, effort, kind="claude"):
        return f"{remote_agent.kind_model_label(kind, model) if model else '原模型'} + {effort or '原强度'}"

    def _model_now(self, g):
        kind = g.get("kind") or "claude"
        if not g.get("model_seen") and not g.get("remote"):
            _, model, effort = transcript_state(g.get("transcript"), kind=kind)
            if model:
                g["model_seen"], g["effort_seen"] = model, effort
        if not g.get("model_seen"):
            return "还没跑过一轮，看不到实际用的模型"
        return (f"{remote_agent.kind_model_label(kind, g['model_seen'])} + {g.get('effort_seen') or '?'}"
                "（最近一轮的会话记录）")

    SWITCH_OPTIONS = ("切模型：/model 名字，可选 opus（Opus 5.5）、fable（Fable 5.2）、sonnet（Sonnet 5.5）、"
                      "haiku（Haiku 5.5），或完整的模型 id（如 claude-opus-5-5）\n"
                      "切推理强度：/effort 级别，可选 low、medium、high、xhigh、max\n"
                      "切换会用同一个会话号重开这个会话：上下文和群都不变，只影响这个会话，不改其他会话的默认值。")
    KIND_SWITCH_OPTIONS = {
        "codex": ("切模型：/model 名字，可选 astra（gpt-6.2-astra）、sol（gpt-6.2-sol）、terra（gpt-6.1-terra）、"
                  "luna（gpt-6-luna），或完整的模型 id（如 gpt-6-astra）\n"
                  "切推理强度：/effort 级别，可选 low、medium、high、xhigh、max、ultra\n"
                  "切换会用同一个会话号重开（codex resume，带 -m 和 -c model_reasoning_effort）：上下文和群都不变，"
                  "不改 ~/.codex/config.toml。"),
        "agy": ("切模型：/model 名字，可选 neon（gemini-4-neon）、hydrogen、carbon、argon（gemini-4-…）、"
                "flash（gemini-3.8-flash），或完整的模型 id\n"
                "切推理强度：/effort 级别，Neon 和 Hydrogen 可选 low、medium、high、xhigh；Carbon、Argon、Flash 只到 high\n"
                "切换会用同一个会话号重开（agy --conversation，带 --model 和 --effort）：上下文和群都不变，不改 agy 的全局设置。"),
    }

    def _switch_options(self, g):
        return self.KIND_SWITCH_OPTIONS.get(g.get("kind") or "claude", self.SWITCH_OPTIONS)

    def _switch_request(self, key, g, binding, cmd, arg, prefix="", *, owner_ev=None, expected_bgen: Optional[int] = None):
        arg = (arg or "").strip()
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            if owner_ev is not None and not self._is_owner_event(owner_ev):
                raise AdapterError("owner_required")
            kind = g.get("kind") or "claude"
            pending = dict(g["switch_pending"]) if isinstance(g.get("switch_pending"), dict) else None
            snap = dict(g)
        if not arg:
            wait = (f"\n排队中：等它空闲后切到 {self._combo(pending.get('model'), pending.get('effort'), kind)}。"
                    if pending else "")
            self._post(snap, f"{prefix}现在：{self._model_now(g)}。{wait}\n{self._switch_options(snap)}")
            return
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            kind = g.get("kind") or "claude"
            model, effort = g.get("model_seen"), g.get("effort_seen")
            cur_pending = g.get("switch_pending")
            if isinstance(cur_pending, dict):
                model = cur_pending.get("model") or model
                effort = cur_pending.get("effort") or effort
            snap = dict(g)
        if cmd == "model":
            model = remote_agent.kind_resolve_model(kind, arg)
            if not model:
                self._post(snap, f"{prefix}不认识的模型「{common.redact(arg)[:40]}」。\n{self._switch_options(snap)}")
                return
        else:
            allowed = remote_agent.kind_efforts(kind, model)
            if arg.lower() not in allowed:
                self._post(snap, f"{prefix}推理强度只能是 {'、'.join(allowed)}，「{common.redact(arg)[:40]}」不行。")
                return
            effort = arg.lower()
        if kind != "claude" and effort and effort not in remote_agent.kind_efforts(kind, model):
            self._post(snap, f"{prefix}{model} 没有 {effort} 档（只有 {'、'.join(remote_agent.kind_efforts(kind, model))}），"
                             "请同时换推理强度。")
            return
        bare_snap = None
        already = False
        already_snap = None
        no_bind = False
        no_bind_snap = None
        busy_snap = None
        status = None
        with self.lock:
            self._check_leading_or_raise()
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            if owner_ev is not None and not self._is_owner_event(owner_ev):
                raise AdapterError("owner_required")
            if g.get("remote"):
                if g.get("bare"):
                    bare_snap = dict(g)
                elif not input_open(g):
                    raise AdapterError("remote_read_only")
            if bare_snap is None:
                if g.get("switch_pending"):  # a newer request joins the queued one (what it does not mention is kept)
                    pass
                elif (model, effort) == (g.get("model_seen"), g.get("effort_seen")):
                    already_snap = dict(g)
                    already = True
                if not already:
                    cur_binding = self.bindings.get(key)
                    if binding is None:
                        binding = cur_binding
                        expected_bgen = self._binding_gen_locked(key) if cur_binding is not None else expected_bgen
                    if not binding or not g.get("session_id"):
                        no_bind_snap = dict(g)
                        no_bind = True
                    elif not self._binding_valid_locked(key, binding, expected_bgen):
                        raise AdapterError("agent_identity_changed")
                    else:
                        g["switch_pending"] = {
                            "model": model,
                            "effort": effort,
                            "at": int(self.clock()),
                            "owner": self.owner,
                            "binding_gen": self._binding_gen_locked(key),
                            "instance_id": self._instance_id,
                            "session_id": g.get("session_id") or "",
                        }
                        self.save()
                        busy_snap = dict(g)
        if bare_snap is not None:
            self._post(bare_snap, prefix + BARE_REFUSAL, level=levels.ACTION)
            return
        if already:
            self._post(already_snap, f"{prefix}已经是 {self._combo(model, effort, kind)} 了，不用切。")
            return
        if no_bind:
            self._post(no_bind_snap, prefix + self._wait_text(no_bind_snap, "会话暂时没有绑定到终端，或者还没有会话号（停在启动确认界面），稍后再试。"))
            return
        status = self.adapter.status(binding)
        if status not in ("idle", "done"):
            busy = "在干活" if status == "working" else "停在选项上" if status == "blocked" else f"是「{status}」"
            self._post(busy_snap, f"{prefix}会话现在{busy}。切换要重开会话，等它空闲了我再切到 {self._combo(model, effort, kind)}，"
                                  "切的时候会在这里说。")
            return
        self._start_switch(key, g, binding)

    # ------------------------------------------------------------ /move-herdr (a bare ssh session -> herdr)
    MOVE_RETRY = 20
    MOVE_GIVE_UP = 3 * 3600   # a turn still going after this: give up, say so
    MOVE_STUCK = 10 * 60      # a move that never reported back (bridge restarted in the middle)

    def _move_request(self, key, g, binding, prefix="", *, owner_ev=None, expected_bgen: Optional[int] = None):
        refuse_msg = None
        snap = None
        start_now = False
        chosen_binding = binding
        with self.lock:
            self._check_leading_or_raise()
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            if owner_ev is not None and not self._is_owner_event(owner_ev):
                raise AdapterError("owner_required")
            snap = dict(g)
            if not g.get("remote"):
                refuse_msg = prefix + "/move-herdr 只用于服务器上直接开在 ssh 窗口里的会话。"
            elif not g.get("bare"):
                refuse_msg = prefix + "这个会话已经在 herdr 或 tmux 里了，不用搬。要派活请发 /input on。"
            else:
                cur_binding = self.bindings.get(key)
                if chosen_binding is None:
                    chosen_binding = cur_binding
                    expected_bgen = self._binding_gen_locked(key) if cur_binding is not None else expected_bgen
                if not chosen_binding:
                    refuse_msg = prefix + self._wait_text(snap, "会话暂时没有绑定，稍后再试。")
                elif not self._binding_valid_locked(key, chosen_binding, expected_bgen):
                    raise AdapterError("agent_identity_changed")
                elif g.get("move_pending"):
                    refuse_msg = prefix + "已经在等它这一轮做完了，做完就搬，搬的时候会说。"
                else:
                    tracker = self.trackers.get(key)
                    busy = bool(getattr(tracker, "active", False))
                    g["move_pending"] = {
                        "at": int(self.clock()),
                        "retry_at": 0,
                        "busy_told": busy,
                        "owner": self.owner,
                        "binding_gen": self._binding_gen_locked(key),
                        "instance_id": self._instance_id,
                        "session_id": g.get("session_id") or "",
                    }
                    self.save()
                    snap = dict(g)
                    start_now = not busy
        if refuse_msg is not None:
            self._post(snap, refuse_msg)
            return
        self._post(snap, prefix + ("⏳ 它这一轮还没做完，等这一轮做完再搬，搬的时候会说。" if not start_now else
                                   f"开始搬：在 {snap.get('workspace_id')} 上结束 ssh 窗口里的这个会话，确认它退出后，"
                                   "在 herdr 里用原会话号接回。大约半分钟，期间先别发消息。"), level=levels.RECORD)
        if start_now:
            self._start_move(key, g, chosen_binding)

    def _move_tick(self, key, g, binding, tracker):
        """Every tail pass while a /move-herdr waits: start it once the turn is over; never let it hang."""
        post_msg = None
        post_level = None
        snap = None
        should_start = False
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            req = g.get("move_pending")
            if not isinstance(req, dict):
                return
            now = self.clock()
            if req.get("running"):
                if now - req["running"] > self.MOVE_STUCK:
                    g.pop("move_pending", None)
                    g.pop("restarting", None)
                    g.pop("restarting_reason", None)
                    self.save()
                    snap = dict(g)
                    post_msg = "⚠️ 搬的结果不确定（桥中途重启了）。请发 /status 看一下；还在 ssh 窗口里的话，再发一次 /move-herdr。"
                    post_level = levels.ACTION
            else:
                orig_owner = req.get("owner")
                orig_sid = req.get("session_id")
                orig_bgen = req.get("binding_gen") if req.get("instance_id") == self._instance_id else None
                if (not g.get("remote") or not g.get("bare")
                        or (orig_owner is not None and orig_owner != self.owner)
                        or (orig_sid and g.get("session_id") and g.get("session_id") != orig_sid)
                        or not self._binding_valid_locked(key, binding, orig_bgen)):
                    g.pop("move_pending", None)
                    g.pop("restarting", None)
                    g.pop("restarting_reason", None)
                    self.save()
                    return
                if now - req.get("at", now) > self.MOVE_GIVE_UP:
                    g.pop("move_pending", None)
                    self.save()
                    snap = dict(g)
                    post_msg = "等了 3 小时，它这一轮还没做完，先不搬了，原来的会话没动。做完后再发一次 /move-herdr。"
                    post_level = levels.ACTION
                elif now >= req.get("retry_at", 0) and not getattr(tracker, "active", False):
                    should_start = True
        if post_msg is not None and snap is not None:
            self._post(snap, post_msg, level=post_level)
        elif should_start:
            self._start_move(key, g, binding)

    def _start_move(self, key, g, binding):
        req_snap = None
        with self.lock:
            try:
                self._check_leading_or_raise()
            except Exception:
                return
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            req = g.get("move_pending")
            if not isinstance(req, dict) or req.get("running"):
                return
            orig_owner = req.get("owner")
            orig_sid = req.get("session_id")
            orig_bgen = req.get("binding_gen") if req.get("instance_id") == self._instance_id else None
            if (not g.get("remote") or not g.get("bare")
                    or (orig_owner is not None and orig_owner != self.owner)
                    or (orig_sid and g.get("session_id") and g.get("session_id") != orig_sid)
                    or not self._binding_valid_locked(key, binding, orig_bgen)):
                g.pop("move_pending", None)
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                return
            req["running"] = int(self.clock())
            g["restarting"], g["restarting_reason"] = int(self.clock()), "move"  # gone for a moment on purpose
            req_snap = dict(req)
            self.save()
        self.background(lambda: self._do_move(key, g, binding, req_snap))

    def _do_move(self, key, g, binding, req_snap=None):
        post_msg = None
        post_level = None
        log_msg = None
        snap = None
        pre_inc = None
        with self.lock:
            try:
                self._check_leading_or_raise()
            except Exception:
                return
            cur_g = self.groups.get(key)
            if cur_g is not g:
                return
            if cur_g.get("status") != "active":
                g.pop("move_pending", None)
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                return
            eff_req = req_snap if isinstance(req_snap, dict) else (
                g.get("move_pending") if isinstance(g.get("move_pending"), dict) else {})
            orig_owner = eff_req.get("owner")
            orig_sid = eff_req.get("session_id")
            orig_bgen = eff_req.get("binding_gen") if eff_req.get("instance_id") == self._instance_id else None
            # Preserve /move-herdr's intentional exemption from input_open(g) while requiring active remote bare group,
            # matching owner, matching session/binding generation, and current leadership.
            if (not g.get("remote") or not g.get("bare")
                    or (orig_owner is not None and orig_owner != self.owner)
                    or (orig_sid and g.get("session_id") and g.get("session_id") != orig_sid)
                    or not self._binding_valid_locked(key, binding, orig_bgen)):
                g.pop("move_pending", None)
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                return
            pre_inc = self._ensure_incarnation_locked(key)
            pre_rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
            pre_bgen = orig_bgen if orig_bgen is not None else self._binding_gen_locked(key)
            pre_sid = orig_sid or g.get("session_id") or ""
            pre_owner = orig_owner if orig_owner is not None else self.owner

        def _same_move_lifecycle_locked() -> bool:
            if self.still_leading is not None and not self.still_leading():
                return False
            return (
                self.groups.get(key) is g
                and g.get("status") == "active"
                and self._ensure_incarnation_locked(key) == pre_inc
                and int(self.__dict__.setdefault("_group_rev", {}).get(key, 1)) == pre_rev
                and bool(g.get("remote"))
                and bool(g.get("bare"))
                and self.owner == pre_owner
                and (not pre_sid or (g.get("session_id") or "") == pre_sid)
                and self._binding_valid_locked(key, binding, pre_bgen)
            )

        @contextlib.contextmanager
        def _move_guard():
            with self.lock:
                self._check_leading_or_raise()
                if not _same_move_lifecycle_locked():
                    raise AdapterError("move_revoked")
                yield

        move_exc = None
        try:
            fn_mv = self.adapter.move_to_herdr
            if GroupManager._supports_write_guard(fn_mv):
                res = fn_mv(binding, write_guard=_move_guard)
            else:
                with _move_guard():
                    res = fn_mv(binding)
        except AdapterError as exc:
            move_exc = exc

        with self.lock:
            if not _same_move_lifecycle_locked():
                return
            if move_exc is not None:
                if move_exc.code in ("leadership_lost", "move_revoked"):
                    if move_exc.code == "move_revoked":
                        g.pop("move_pending", None)
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                        try:
                            self._check_leading_or_raise()
                            self.save()
                        except Exception:
                            pass
                    return
                reason = move_exc.code.split(":", 1)[1] if move_exc.code.startswith(("remote_not_sent:", "delivery_unknown:")) \
                    else move_exc.code
                req = g.get("move_pending") if isinstance(g.get("move_pending"), dict) else {}
                if reason == "busy" and self.clock() - req.get("at", 0) < self.MOVE_GIVE_UP:
                    if not req.get("busy_told"):
                        req["busy_told"] = True
                        post_msg = "⏳ 它这一轮还没做完，等这一轮做完再搬，搬的时候会说。"
                        post_level = levels.RECORD
                    req.pop("running", None)
                    req["retry_at"] = int(self.clock()) + self.MOVE_RETRY
                    g.pop("restarting", None)
                    g.pop("restarting_reason", None)
                    self.save()
                    snap = dict(g)
                else:
                    g.pop("move_pending", None)
                    if move_exc.code.startswith("remote_not_sent:"):
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                    self.save()
                    snap = dict(g)
                    log_msg = f"group {key}: /move-herdr failed: {move_exc.code}"
                    if move_exc.code.startswith("remote_not_sent:"):
                        post_msg = f"⚠️ 没搬成，原来的会话没动（{self.MOVE_REASONS.get(reason.split(':')[0], reason)}）。"
                    else:
                        post_msg = (f"⚠️ 搬的结果不确定（{reason}）：ssh 窗口里的会话可能已经结束了。请发 /status 看一下；"
                                    f"要手动接回，在 {snap.get('workspace_id')} 的 herdr 里运行："
                                    f"{remote_agent.kind_resume_command(snap.get('kind') or 'claude', snap.get('session_id') or '会话号')}")
                    post_level = levels.ACTION
            else:
                g.pop("move_pending", None)
                g["moved"] = int(self.clock())
                self._clear_binding_locked(key, expected=binding)
                self.last_sync = 0
                try:
                    SYNC_FLAG.touch()
                except OSError:
                    pass
                self.save()
                snap = dict(g)
                log_msg = f"group {key}: moved to herdr ({res.get('pane')}): {common.redact(res.get('command') or '')}"
                how = "用原会话号接回了" if res.get("resumed") else "它还没跑过一轮，没有可接回的记录，按原来的参数新开了一个同名会话"
                post_msg = (f"✅ 已搬到 {snap.get('workspace_id')} 的 herdr（窗格 {res.get('pane')}）：ssh 窗口里的旧进程已经结束，"
                            f"{how}。还是这个群；要在群里派活，发 /input on。")
                post_level = levels.RECORD
        if log_msg:
            self.log(log_msg)
        if post_msg is not None and snap is not None:
            self._post(snap, post_msg, level=post_level)

    MOVE_REASONS = {
        "session_not_found": "服务器上找不到这个会话了",
        "not_bare": "它已经不在裸 ssh 窗口里了",
        "identity_changed": "会话的进程变了",
        "cmdline_unreadable": "读不到它的启动参数",
        "unknown_start_flag": "它的启动参数里有带不过去的选项，为免丢东西没有搬",
        "no_folder_or_herdr": "服务器上的目录不在了，或者没有 herdr",
        "herdr": "服务器上的 herdr 没响应",
        "not_ours": "那个进程不是你的",
    }

    RELAUNCH_REASONS = {
        "draft_in_input_box": "输入框里有没发出去的草稿，重开会丢掉它",
        "background_work": "它有后台任务在跑，退出会把它们停掉",
        "no_shell_in_pane": "这个会话是 tmux 直接起的 claude（窗格里没有外层 shell），退出后窗格会关，没法自动重开",
        "cmdline_unreadable": "读不到它原来的启动参数",
        "exit_timeout": "发了 /exit 但 20 秒内没退出，请发 /screen 看一下",
    }
    # after /exit went through: the session is down until it is started again
    AFTER_EXIT = {
        "no_shell_after_exit": "退出后窗格里不是 shell，没有重开",
        "relaunch_typing_failed": "退出后没能把启动命令打进窗格",
        "not_seen_after_relaunch": "启动命令已经打进去，但 40 秒内没看到会话回来",
        "relaunch_failed": "herdr 没能在原来的窗格里重新启动它",
        "relaunch_unknown": "重新启动时 herdr 没有回应",
    }

    def _relaunch_error(self, code):
        reason = code.split(":", 1)[1] if code.startswith(("remote_not_sent:", "delivery_unknown:")) else code
        if reason.startswith("not_ready:"):
            return "会话不在空闲状态"
        if reason.startswith("unknown_start_flag:"):
            return (f"它的启动参数里有 {reason.split(':', 1)[1]}，重开后带不上，为免丢东西没有重开；"
                    "要切的话请在终端里自己重开")
        return self.RELAUNCH_REASONS.get(reason) or (remote_error_text(code) if code.startswith("remote")
                                                    else f"出错了（{code}）")

    def _start_switch(self, key, g, binding):
        cancelled_remote = False
        snap = None
        owner_now = None
        req = None
        name = None
        sid = None
        with self.lock:
            try:
                self._check_leading_or_raise()
            except Exception:
                return
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            req = g.pop("switch_pending", None)
            if not isinstance(req, dict):
                return
            orig_owner = req.get("owner")
            orig_sid = req.get("session_id")
            orig_bgen = req.get("binding_gen") if req.get("instance_id") == self._instance_id else None
            if ((orig_owner is not None and orig_owner != self.owner)
                    or (orig_sid and g.get("session_id") and g.get("session_id") != orig_sid)
                    or not self._binding_valid_locked(key, binding, orig_bgen)):
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                return
            if g.get("remote") and (g.get("bare") or not input_open(g)):
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                cancelled_remote = True
                snap = dict(g)
                owner_now = self.owner
            else:
                g["restarting"], g["restarting_reason"] = int(self.clock()), "switch"
                self.save()
                snap = dict(g)
                name = str(g.get("name") or key.split("/", 1)[-1])
                sid = g["session_id"]
        if cancelled_remote:
            self._post(snap, "ℹ️ 远端输入已关闭（/input off），排队的切换已取消；需要切换时请先发 /input on 再重新发起。",
                       mention=owner_now, level=levels.REPLY)
            return
        if not req.get("announced"):
            self._post(snap, f"🔄 切到 {self._combo(req.get('model'), req.get('effort'), snap.get('kind') or 'claude')}："
                             "现在用同一个会话号重开这个会话，"
                             "上下文和群都不变，大约十几秒，期间先别发消息。", level=levels.RECORD)
        self.background(lambda: self._do_switch(key, g, binding, req, name, sid))

    def _do_switch(self, key, g, binding, req, name, sid):
        cancelled_remote = False
        exc_caught = None
        bg_requeued = False
        aborted = False
        snap = None
        owner_now = None
        pre_inc = None
        should_relaunch = False
        with self.lock:
            try:
                self._check_leading_or_raise()
            except Exception:
                return
            cur_g = self.groups.get(key)
            if cur_g is not g:
                return
            if cur_g.get("status") != "active" or cur_g.get("session_id") != sid:
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                return
            orig_owner = req.get("owner") if isinstance(req, dict) else None
            orig_bgen = (req.get("binding_gen")
                         if isinstance(req, dict) and req.get("instance_id") == self._instance_id else None)
            is_remote = bool(g.get("remote"))
            if is_remote and (g.get("bare") or not input_open(g)):
                g.pop("switch_pending", None)
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                cancelled_remote = True
                snap = dict(g)
                owner_now = self.owner
            elif (orig_owner is not None and orig_owner != self.owner) or not self._binding_valid_locked(key, binding, orig_bgen):
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                aborted = True
            else:
                pre_inc = self._ensure_incarnation_locked(key)
                pre_rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
                pre_bgen = orig_bgen if orig_bgen is not None else self._binding_gen_locked(key)
                pre_owner = orig_owner if orig_owner is not None else self.owner
                should_relaunch = True

        if should_relaunch:
            def _same_switch_lifecycle_locked() -> bool:
                if self.still_leading is not None and not self.still_leading():
                    return False
                return (
                    self.groups.get(key) is g
                    and g.get("status") == "active"
                    and self._ensure_incarnation_locked(key) == pre_inc
                    and int(self.__dict__.setdefault("_group_rev", {}).get(key, 1)) == pre_rev
                    and g.get("session_id") == sid
                    and self.owner == pre_owner
                    and self._binding_valid_locked(key, binding, pre_bgen)
                )

            @contextlib.contextmanager
            def _switch_guard():
                with self.lock:
                    self._check_leading_or_raise()
                    if not _same_switch_lifecycle_locked():
                        raise AdapterError("switch_revoked")
                    if g.get("remote") and (g.get("bare") or not input_open(g)):
                        raise AdapterError("remote_read_only")
                    yield

            try:
                fn_rl = self.adapter.relaunch
                if GroupManager._supports_write_guard(fn_rl):
                    fn_rl(binding, name=name, sid=sid, model=req.get("model"),
                          effort=req.get("effort"), human=True, write_guard=_switch_guard)
                else:
                    with _switch_guard():
                        fn_rl(binding, name=name, sid=sid, model=req.get("model"),
                              effort=req.get("effort"), human=True)
            except AdapterError as exc:
                exc_caught = exc

            with self.lock:
                if exc_caught is not None and exc_caught.code == "leadership_lost":
                    return
                if not _same_switch_lifecycle_locked():
                    aborted = True
                elif exc_caught is not None:
                    if exc_caught.code == "switch_revoked":
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                        self.save()
                        aborted = True
                    elif exc_caught.code == "remote_read_only":
                        g.pop("switch_pending", None)
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                        self.save()
                        cancelled_remote = True
                        snap = dict(g)
                        owner_now = self.owner
                    else:
                        reason = exc_caught.code.split(":", 1)[1] if exc_caught.code.startswith(("remote_not_sent:", "delivery_unknown:")) \
                            else exc_caught.code
                        if reason == "background_work" and not g.get("switch_pending"):
                            g.pop("restarting", None)
                            g.pop("restarting_reason", None)
                            if is_remote and not input_open(g):
                                cancelled_remote = True
                            else:
                                g["switch_pending"] = dict(req, retry_at=int(self.clock()) + 30, announced=True)
                                bg_requeued = True
                            self.save()
                        else:
                            after_exit = reason.split(":", 1)[0] in self.AFTER_EXIT
                            if not exc_caught.code.startswith("delivery_unknown:") and not after_exit:
                                g.pop("restarting", None)
                                g.pop("restarting_reason", None)
                            self.save()
                        snap = dict(g)
                        owner_now = self.owner
                else:
                    g["switch_expect"] = {"model": req.get("model"), "effort": req.get("effort"), "at": int(self.clock())}
                    self._clear_binding_locked(key, expected=binding)
                    self.last_sync = 0  # new process, same session id: rebind at once
                    try:
                        SYNC_FLAG.touch()
                    except OSError:
                        pass
                    self.save()
                    snap = dict(g)
        if aborted:
            return
        if cancelled_remote:
            if exc_caught is not None:
                self._post(snap, "ℹ️ 远端输入已关闭（/input off），排队的切换已取消；需要切换时请先发 /input on 再重新发起。",
                           mention=owner_now, level=levels.REPLY)
            else:
                self._post(snap, "ℹ️ 远端输入已关闭（/input off），切换已取消；需要切换时请先发 /input on 再重新发起。",
                           mention=owner_now, level=levels.REPLY)
            return
        if bg_requeued:
            if not req.get("announced"):
                self._post(snap, "⏳ 它还有后台任务在跑（退出会把它们停掉），先不重开；等后台任务都跑完再切，切的时候会说。", level=levels.RECORD)
            return
        if exc_caught is not None:
            exc = exc_caught
            reason = exc.code.split(":", 1)[1] if exc.code.startswith(("remote_not_sent:", "delivery_unknown:")) \
                else exc.code
            after_exit = reason.split(":", 1)[0] in self.AFTER_EXIT
            self.log(f"group {key}: relaunch for /model or /effort failed: {exc.code}")
            if after_exit:
                kind = snap.get("kind") or "claude"
                safe_args, _ = resume_args(snap, sid, req.get("model"), req.get("effort"))
                if safe_args is not None:
                    cmd = " ".join(shlex.quote(x) for x in [kind] + safe_args)
                else:
                    cmd = remote_agent.kind_resume_command(kind, sid, bypass=False)
                self._post(snap, f"⚠️ 会话已经退出，但{self.AFTER_EXIT[reason.split(':', 1)[0]]}（{reason}）。"
                                 f"请在它的终端里运行：\n{cmd}\n30 分钟内回来，这个群照常用。", level=levels.ACTION)
            elif exc.code.startswith("delivery_unknown:"):
                self._post(snap, f"⚠️ 切换结果不确定：{self._relaunch_error(exc.code)}。请发 /screen 看一下。", level=levels.ACTION)
            else:
                self._post(snap, f"⚠️ 没切成：{self._relaunch_error(exc.code)}。会话照旧在跑。")
            return
        flags = " ".join(remote_agent.kind_effort_args(snap.get("kind") or "claude", req.get("model"), req.get("effort")))
        self.log(f"group {key}: relaunched with {flags}")
        self._post(snap, f"✅ 已重开（会话号不变，启动参数 {flags}）。下一轮跑完，我会按会话记录核实它实际用的模型。", level=levels.RECORD)

    # ------------------------------------------------------------ local herdr down / back
    def _herdr_failed(self, now, code):
        """discover() failed: the local herdr server is not answering. Told to the owner once, when it has lasted
        DOWN_ALERT_AFTER seconds AND DOWN_ALERT_FAILS syncs in a row (a single failure after waking up is not it)."""
        alert_text = None
        owner = None
        with self.lock:
            if self.down_since is None:
                self.down_since, self.down_fails = now, 0
            self.down_fails += 1
            if self.down_alerted or now - self.down_since < DOWN_ALERT_AFTER or self.down_fails < DOWN_ALERT_FAILS:
                return
            self.down_alerted = True
            at = time.strftime("%H:%M", time.localtime(self.down_since))
            owner = self.owner
            alert_text = (f"⚠️ 本机 herdr 服务从 {at} 起没在运行（{code}），本机会话的群都发不进去。"
                          + platforms.herdr_down_hint(HERDR_JOB) +
                          "它回来后桥会自动接回会话，结果私信你。如果是你主动停的，忽略这条。")
        self.log(f"herdr unreachable since {at} ({code}): owner told")
        self.send(alert_text, user_id=owner)

    def _herdr_back(self, now):
        with self.lock:
            if self.down_since is None:
                return
            if self.down_alerted:
                at = time.strftime("%H:%M", time.localtime(self.down_since))
                self.up_note = f"✅ 本机 herdr 服务恢复了（从 {at} 起停了约 {max(1, int((now - self.down_since) // 60))} 分钟）。"
            self.down_since, self.down_fails, self.down_alerted = None, 0, False

    def _wait_text(self, g, default: str) -> str:
        """What a local group hears when its message could not go in: herdr down, an automatic resume, or default."""
        if not g.get("remote") and self.down_since is not None:
            at = time.strftime("%H:%M", time.localtime(self.down_since))
            return (f"本机 herdr 服务从 {at} 起没在运行，这条没有发进去；herdr 回来后桥通常会自动接回，"
                    "接回结果会私信你。")
        if (g.get("restarting") and g.get("restarting_reason") == "resume"
                and self.clock() - g["restarting"] < RESTART_GRACE):
            return "会话正在自动接回，请稍等半分钟再发。"
        return default

    # ------------------------------------------------------------ after the Mac or herdr restarted
    _BOOT_UNSET = object()

    def _peek_restart_seen(self, fp, boot):
        """Read-only check for whether `_restart_seen(fp, boot)` would trigger a restart resume."""
        rebooted = bool(boot) and (self.resumed_boot or 0) < boot
        first_boot = self.resumed_boot is None
        if fp:
            value, born = fp
            if self.resumed_herdr is None or value == self.resumed_herdr:
                return None
            return (boot, "reboot") if rebooted else (born, "herdr")
        if not rebooted or first_boot:
            return None
        return boot, "reboot"

    def _restart_seen(self, fp, boot=_BOOT_UNSET):
        """(when, reason) of a Mac or herdr restart not handled yet, else None; recorded either way. With the herdr
        fingerprint (server_fingerprint) one rule covers both: a new server means its panes came back empty. Without
        it (None: e.g. the socket could not be read) the Mac's boot time, as before. A fingerprint that turns None
        and back to the same value is no restart. The first run of this feature only records."""
        if boot is self._BOOT_UNSET:
            boot = self.boot_time()
        rebooted = bool(boot) and (self.resumed_boot or 0) < boot
        first_boot = self.resumed_boot is None
        if boot and rebooted:
            self.resumed_boot = boot
        if fp:
            value, born = fp
            if self.resumed_herdr is None:
                self.resumed_herdr = value
                return None
            if value == self.resumed_herdr:
                return None
            self.resumed_herdr = value
            return (boot, "reboot") if rebooted else (born, "herdr")
        if not rebooted or first_boot:
            return None
        return boot, "reboot"

    def _resume_after_restart(self, seen, now, fp, *, boot=_BOOT_UNSET, prefetched=None,
                              deferred_posts=None, deferred_sends=None, deferred_bg=None):
        """Once per Mac or herdr restart: local sessions that were running then are started again with the same
        session id (in their own old pane when herdr kept it idle, else a new tab), so their groups are not dissolved
        30 minutes later. Skipped: sessions that had already exited (or ended with /exit), test sessions, folders that
        are gone, sessions already missing before the restart, and any session id some process already holds again
        (never two writers on one session). At most RESUME_LIMIT restarts are resumed in RESUME_LIMIT_WINDOW."""
        hit = self._restart_seen(fp, boot=boot)
        if not hit:
            return
        when, reason = hit
        for key in list(self.bindings):  # old panes: herdr may have reused their ids for empty shells
            if key not in seen and not (self.groups.get(key) or {}).get("remote"):
                self._clear_binding_locked(key)
        resume = getattr(self.adapter, "resume_session", None)
        if not resume or not when or now - when > RESUME_WINDOW:
            return
        items, refused = [], []
        for key, g in self.groups.items():
            if g.get("status") != "active" or key in seen or g.get("remote"):
                continue
            if g.get("missing_since") and g["missing_since"] < int(when) - RESUME_TOLERANCE:
                continue  # already gone before the restart
            cwd, sid = g.get("cwd"), g.get("session_id")
            if not cwd or not sid:
                continue
            kind = g.get("kind") or "claude"
            if prefetched is not None:
                pf = prefetched.get(key)
                if pf is None or pf[:4] != (cwd, sid, kind, g.get("transcript")):
                    continue
                dir_ok, state, model, effort, held = pf[4:]
                if not dir_ok or state == "exited" or held:
                    continue
            else:
                if not os.path.isdir(cwd) or testdirs.is_test_path(cwd):
                    continue
                state, model, effort = transcript_state(g.get("transcript"), kind=kind)
                if state == "exited" or self._held(g, sid):
                    continue
            args, reasons = resume_args(g, sid, fallback_model=model, fallback_effort=effort)
            if args is None:
                refused.append((key, g, reasons))
            else:
                items.append((key, g, sid, kind, cwd, model, effort, state))
        if not items and not refused:
            return
        what = restart_what(when, reason)
        refused_names = []
        for key, g, reasons in refused:
            name = str(g.get("name") or key.split("/", 1)[-1])
            why = ", ".join(reasons) if reasons else "missing_permission_provenance"
            refused_names.append(f"{name}（{why}）")
            kind = g.get("kind") or "claude"
            manual = _manual_resume_command(kind, g["cwd"], g["session_id"])
            msg = (f"⚠️ {what}，为避免改变原权限/限制设置，已拒绝自动接回（{why}）。"
                   f"请在终端手动接回并按需补回原权限参数：\n{manual}\n30 分钟内接回，这个群就继续用。")
            if deferred_posts is not None:
                deferred_posts.append((dict(g), msg, levels.ACTION))
            else:
                self._post(g, msg, level=levels.ACTION)
        if not items:
            note, self.up_note = self.up_note, None
            dm_text = "\n".join(([note] if note else []) + [
                f"⚠️ {what}。为避免静默提权或丢失限制参数，未自动接回：{'、'.join(refused_names)}。"
                "各自的群里写了不带自动跳权的手动接回命令（请按需补回原权限参数）。"])
            if deferred_sends is not None:
                deferred_sends.append((dm_text, self.owner))
            else:
                self.send(dm_text, user_id=self.owner)
            return
        self.resume_history = [t for t in self.resume_history if now - t < RESUME_LIMIT_WINDOW]
        if len(self.resume_history) >= RESUME_LIMIT:
            names = "、".join(str(g.get("name") or key.split("/", 1)[-1]) for key, g, *_ in items)
            self.log(f"{what}: not resuming {names} (already {len(self.resume_history)} automatic resumes "
                     f"in {RESUME_LIMIT_WINDOW // 60} min)")
            for key, g, *_ in items:
                manual = _manual_resume_command(g.get("kind") or "claude", g["cwd"], g["session_id"])
                msg = (f"⚠️ {what}。半小时内已经自动接回过 {RESUME_LIMIT} 次，这次不再自动接回，免得反复重启。"
                       f"可以在终端里接回：{manual}；"
                       "30 分钟内接回，这个群就继续用。")
                if deferred_posts is not None:
                    deferred_posts.append((dict(g), msg, levels.ACTION))
                else:
                    self._post(g, msg, level=levels.ACTION)
            note, self.up_note = self.up_note, None
            lines = ([note] if note else []) + [
                f"⚠️ {what}。半小时内已经自动接回过 {RESUME_LIMIT} 次，这次停了自动接回：{names}。"
                f"各自的群里写了手动接回的命令。herdr 可能在反复重启，先看看 {HERE / 'herdr-server.out'}。"]
            if refused_names:
                lines.append(f"另有拒绝自动接回的会话：{'、'.join(refused_names)}。")
            dm_text = "\n".join(lines)
            if deferred_sends is not None:
                deferred_sends.append((dm_text, self.owner))
            else:
                self.send(dm_text, user_id=self.owner)
            return
        history_stamp = int(now)
        self.resume_history.append(history_stamp)
        for key, g, *_ in items:
            g["restarting"], g["restarting_reason"] = history_stamp, "resume"
        self.save()  # before resuming: a crash half way must not get around the limit
        note, self.up_note = self.up_note, None
        self.log(f"{what}: resuming " + ", ".join(i[0] for i in items))
        fn = lambda: self._resume_all(items, when, reason, note, refused=refused_names,
                                      history_stamp=history_stamp)
        if deferred_bg is not None:
            deferred_bg.append(fn)
        else:
            self.background(fn)

    def _resume_all(self, items, when, reason="reboot", note=None, refused=(), history_stamp=None):
        what = restart_what(when, reason)
        done, failed, claimed = [], [], set()
        refused_list = list(refused)
        attempted = 0
        with self.lock:
            self._check_leading_or_raise()
            start_owner = self.owner
        for n, item in enumerate(items):
            key, g, queued_sid, queued_kind, queued_cwd, queued_model, queued_effort, state = item
            # Stage 1 (brief lock): verify leadership and capture pre-prep identity & lifecycle tokens.
            with self.lock:
                self._check_leading_or_raise()
                cur_g0 = self.groups.get(key)
                if (self.owner != start_owner
                        or cur_g0 is not g
                        or g.get("status") != "active"
                        or g.get("remote")
                        or g.get("session_id") != queued_sid
                        or (g.get("kind") or "claude") != queued_kind
                        or g.get("cwd") != queued_cwd
                        or not queued_cwd):
                    g.pop("restarting", None)
                    g.pop("restarting_reason", None)
                    g.pop("resume_op_token", None)
                    if cur_g0 is g and self.owner == start_owner:
                        self.save()
                    continue
                g_snap = dict(g)
                name = str(g.get("name") or key.split("/", 1)[-1])
                ws_id = g.get("workspace_id") or ""
                pre_owner = self.owner
                pre_inc = self._ensure_incarnation_locked(key)
                pre_rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
                pre_bgen = self._binding_gen_locked(key)
                pre_binding = self.bindings.get(key)
            # Stage 2 (off-lock): execute all filesystem, registry, and process-liveness checks.
            line = registry.find(name, ws_id, self.registry_path) or {}
            label = f"{name} · {line.get('doing')}" if line.get("doing") else name
            dir_ok = bool(queued_cwd and os.path.isdir(queued_cwd) and not testdirs.is_test_path(queued_cwd))
            held_now = bool(self._held(g_snap, queued_sid)) if dir_ok else False

            # Stage 3 (brief lock): re-verify leadership, owner, lifecycle tokens, and mint a completion token.
            skip_item = False
            refused_now = None
            adapter_err = None
            args = None
            dropped = []
            extra = {}
            op_token = None
            launch_rev = None
            with self.lock:
                self._check_leading_or_raise()
                cur_g = self.groups.get(key)
                cur_b = self.bindings.get(key)
                same_binding = (cur_b is pre_binding) or (
                    cur_b is not None and pre_binding is not None
                    and type(cur_b) is type(pre_binding) and cur_b == pre_binding
                )
                if (self.owner != pre_owner
                        or cur_g is not g
                        or g.get("status") != "active"
                        or g.get("remote")
                        or g.get("session_id") != queued_sid
                        or (g.get("kind") or "claude") != queued_kind
                        or g.get("cwd") != queued_cwd
                        or self._ensure_incarnation_locked(key) != pre_inc
                        or int(self.__dict__.setdefault("_group_rev", {}).get(key, 1)) != pre_rev
                        or self._binding_gen_locked(key) != pre_bgen
                        or not same_binding
                        or not dir_ok):
                    g.pop("restarting", None)
                    g.pop("restarting_reason", None)
                    g.pop("resume_op_token", None)
                    if cur_g is g and self.owner == pre_owner:
                        self.save()
                    skip_item = True
                else:
                    args, reasons = resume_args(g, queued_sid, fallback_model=queued_model,
                                                fallback_effort=queued_effort)
                    if args is None:
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                        g.pop("resume_op_token", None)
                        self.save()
                        why = ", ".join(reasons) if reasons else "missing_permission_provenance"
                        refused_now = why
                    elif held_now:
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                        g.pop("resume_op_token", None)
                        self.save()
                        adapter_err = "already_running_elsewhere"
                    else:
                        dropped = list(reasons)
                        stamp = int(self.clock())
                        for other_key, other, *_ in items[n:]:  # still-valid waiting items stay marked
                            if self.groups.get(other_key) is other and other.get("status") == "active":
                                other["restarting"], other["restarting_reason"] = stamp, "resume"
                        op_token = uuid.uuid4().hex[:12]
                        g["resume_op_token"] = op_token
                        launch_rev = self._bump_group_rev_locked(key)
                        own = g.get("pane_id") if g.get("pane_id") and g.get("pane_id") not in claimed else None
                        extra = {"preferred_pane": own} if own else {}
                        ws_id = g.get("workspace_id") or ""
                        snap_post = dict(g)
            if skip_item:
                continue
            if refused_now is not None:
                refused_list.append(f"{name}（{refused_now}）")
                manual = _manual_resume_command(queued_kind, queued_cwd, queued_sid)
                self._post(g_snap, f"⚠️ {what}，为避免改变原权限/限制设置，已拒绝自动接回（{refused_now}）。"
                                   f"请在终端手动接回并按需补回原权限参数：\n{manual}\n30 分钟内接回，这个群就继续用。",
                           level=levels.ACTION)
                continue
            # Stage 4 (off-lock): dispatch the session resume to herdr with per-effect launch guard.
            commit_ok = True
            revoked_launch = False
            if adapter_err is None:
                attempted += 1

                @contextlib.contextmanager
                def _resume_guard(_key=key, _g=g, _pre_owner=pre_owner, _pre_inc=pre_inc,
                                  _launch_rev=launch_rev, _op_token=op_token, _pre_bgen=pre_bgen,
                                  _pre_binding=pre_binding, _qsid=queued_sid, _qkind=queued_kind, _qcwd=queued_cwd):
                    with self.lock:
                        self._check_leading_or_raise()
                        cur_b2 = self.bindings.get(_key)
                        same_b2 = (cur_b2 is _pre_binding) or (
                            cur_b2 is not None and _pre_binding is not None
                            and type(cur_b2) is type(_pre_binding) and cur_b2 == _pre_binding
                        )
                        if (self.owner != _pre_owner
                                or self.groups.get(_key) is not _g
                                or _g.get("status") != "active"
                                or _g.get("remote")
                                or self._ensure_incarnation_locked(_key) != _pre_inc
                                or int(self.__dict__.setdefault("_group_rev", {}).get(_key, 1)) != _launch_rev
                                or _g.get("resume_op_token") != _op_token
                                or self._binding_gen_locked(_key) != _pre_bgen
                                or not same_b2
                                or _g.get("session_id") != _qsid
                                or (_g.get("kind") or "claude") != _qkind
                                or _g.get("cwd") != _qcwd):
                            raise AdapterError("resume_revoked")
                        yield

                try:
                    fn_res = self.adapter.resume_session
                    res_kw = dict(extra)
                    if queued_kind != "claude":
                        res_kw["kind"] = queued_kind
                    if GroupManager._supports_write_guard(fn_res):
                        res_kw["write_guard"] = _resume_guard
                    res = fn_res(ws_id, queued_cwd, name, args, label, **res_kw)
                except AdapterError as exc:
                    if exc.code == "leadership_lost":
                        with self.lock:
                            if self.groups.get(key) is g and g.get("resume_op_token") == op_token:
                                g.pop("resume_op_token", None)
                        raise
                    if exc.code == "resume_revoked":
                        revoked_launch = True
                        with self.lock:
                            if self.groups.get(key) is g and g.get("resume_op_token") == op_token:
                                g.pop("resume_op_token", None)
                                g.pop("restarting", None)
                                g.pop("restarting_reason", None)
                                try:
                                    self._check_leading_or_raise()
                                    self.save()
                                except Exception:
                                    pass
                    else:
                        adapter_err = exc.code
                        with self.lock:
                            if self.groups.get(key) is g and g.get("resume_op_token") == op_token:
                                g.pop("resume_op_token", None)
                                g.pop("restarting", None)
                                g.pop("restarting_reason", None)
                                try:
                                    self._check_leading_or_raise()
                                    self.save()
                                except Exception:
                                    pass
                except Exception:
                    with self.lock:
                        if self.groups.get(key) is g and g.get("resume_op_token") == op_token:
                            g.pop("resume_op_token", None)
                    raise
                else:
                    # Stage 5 (brief lock): commit pane/state only if leadership, owner, and launch token match.
                    pane = (res or {}).get("pane") if isinstance(res, dict) else None
                    commit_ok = False
                    with self.lock:
                        if self.groups.get(key) is g and g.get("resume_op_token") == op_token:
                            g.pop("resume_op_token", None)
                            token_matched = True
                        else:
                            token_matched = False
                        self._check_leading_or_raise()
                        if (token_matched
                                and self.owner == pre_owner
                                and self.groups.get(key) is g
                                and g.get("status") == "active"
                                and not g.get("remote")
                                and self._ensure_incarnation_locked(key) == pre_inc
                                and int(self.__dict__.setdefault("_group_rev", {}).get(key, 1)) == launch_rev
                                and g.get("session_id") == queued_sid
                                and (g.get("kind") or "claude") == queued_kind
                                and g.get("cwd") == queued_cwd):
                            if pane:
                                g["pane_id"] = pane
                                claimed.add(pane)
                            self._bump_group_rev_locked(key)
                            snap_post = dict(g)
                            commit_ok = True
            if revoked_launch:
                self.log(f"group {key}: aborted revoked resume launch before terminal effect")
                continue
            if adapter_err is not None:
                failed.append(f"{name}（{adapter_err}）")
                manual = _manual_resume_command(queued_kind, queued_cwd, queued_sid)
                self._post(g_snap, f"⚠️ {what}，没能自动接回这个会话（{adapter_err}）。可以在终端里接回："
                                   f"{manual}；"
                                   "30 分钟内接回，这个群就继续用。", level=levels.ACTION)
                continue
            if not commit_ok:
                self.log(f"group {key}: discarded stale resume completion after concurrent state change")
                continue
            done.append(name)
            model = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("--model", "-m")), None)
            effort = next((args[i + 1] for i, a in enumerate(args[:-1]) if a == "--effort"), None) or next(
                (args[i + 1].split("=", 1)[1].strip('"') for i, a in enumerate(args[:-1])
                 if a == "-c" and args[i + 1].startswith("model_reasoning_effort=")), None)
            flags = model or effort
            text = (f"🔁 {what}，桥已用原会话号在 herdr 里把这个会话接回来了"
                    f"（{self._combo(model, effort, queued_kind) if flags else '启动参数照旧'}），群照常用。")
            if dropped:
                text += f"原来的启动参数里有 {', '.join(dropped)}，这次没带上。"
            if state == "interrupted":
                text += "重启时它正在干活，那一轮被打断了；要它接着干，@机器人 continue。"
            self._post(snap_post, text, level=levels.RECORD)
        with self.lock:
            self._check_leading_or_raise()
            dm_owner = self.owner if self.owner == start_owner else None
            if attempted == 0 and history_stamp is not None and history_stamp in self.resume_history:
                self.resume_history.remove(history_stamp)
                self.save()
        self.last_sync = 0
        try:
            SYNC_FLAG.touch()
        except OSError:
            pass
        if dm_owner is None:
            return
        lines = [note] if note else []
        lines.append(f"{what}。桥自动用原会话号接回了 {len(done)} 个会话：{'、'.join(done) or '无'}。")
        if failed:
            lines.append(f"没接回：{'、'.join(failed)}，各自的群里写了手动接回的命令。")
        if refused_list:
            lines.append(f"拒绝自动接回（避免静默提权/丢失限制）：{'、'.join(refused_list)}，各自的群里写了不带自动跳权的手动接回命令。")
        lines.append("重启前已经退出的会话、测试会话不接。被打断的那一轮不会自动续跑，要接着干在各自的群里 @机器人 continue。")
        self.send("\n".join(lines), user_id=dm_owner)

    @staticmethod
    def _menu_answered(g):
        """The group answered the menu: the next one is a new question and goes out without the repost gap (the
        answered one, if still drawn for a moment, keeps its hash and is not posted again)."""
        g.pop("menu_at", None)
        g.pop("menu_reposts", None)

    def _choose(self, key, g, binding, digit, d, ev, prefix="", screen=None, caught_up="", *,
                expected_bgen: Optional[int] = None, expected_menu_digest: Optional[str] = None,
                expected_answer_text: Optional[str] = None, expected_label: Optional[str] = None):
        if caught_up or not self._is_owner_event(ev):
            raise AdapterError("owner_required")
        # Step 1 (brief lock): verify authorization and capture versioned menu snapshot.
        guard0 = self._make_write_guard(key, g, binding, owner=True, owner_ev=ev, expected_bgen=expected_bgen)
        with guard0():
            posted_hash = g.get("menu_hash")
            pre_rev = int(self.__dict__.setdefault("_group_rev", {}).get(key, 1))
            snap = dict(g)
        guard = self._make_write_guard(
            key, g, binding, owner=True, owner_ev=ev, expected_bgen=expected_bgen, pre_rev=pre_rev,
        )
        # Step 2 (off-lock): read status & screen and validate menu identity/options without holding manager lock.
        if self.adapter.status(binding) != "blocked":
            raise AdapterError("not_in_menu")
        live_screen = self.adapter.read(binding, 45)
        live_digest = self._screen_menu_digest(live_screen)
        eff_digest = expected_menu_digest if expected_menu_digest is not None else posted_hash
        live_labels = menu_labels(live_screen)
        menu_mismatch = bool(eff_digest is not None and live_digest != eff_digest)
        if not menu_mismatch and expected_answer_text is not None:
            if menu_answer(expected_answer_text, live_labels) != digit:
                menu_mismatch = True
        if not menu_mismatch and expected_label is not None:
            if not (1 <= int(digit) <= len(live_labels) and live_labels[int(digit) - 1] == expected_label):
                menu_mismatch = True
        if menu_mismatch:
            self._post(snap, f"{prefix}菜单内容已变化，刚才的选择没有执行，请看当前最新菜单后重新回复。")
            self._post_menu(key, g, force=True, screen=live_screen)
            return
        keys = choice_keys(live_screen, digit)
        if not keys:
            self._post(snap, f"{prefix}菜单里没有第 {digit} 项。")
            return
        expected_menu = remote_agent.build_expected_menu(
            "choose", live_screen, digit=digit, keys=keys,
        )
        # Step 3: guarded terminal dispatch (adapter _check/read stay off-lock; write_guard protects each write).
        self._dispatch_send_keys(
            binding, keys, require_blocked=True, expected_menu=expected_menu, write_guard=guard,
        )
        with self.lock:
            if self.groups.get(key) is g:
                self._menu_answered(g)
                self.last_sync = 0  # leaving a startup dialog changes the session's identity: rebind at once
                snap = dict(g)
        label = live_labels[int(digit) - 1] if 1 <= int(digit) <= len(live_labels) else ""
        self._react(ev.get("message_id"))
        self._post(snap, f"{prefix}已选第 {digit} 项" + (f"「{label}」" if label else "") + "。")

    def _auto_trust(self, key, g, binding) -> bool:
        """Folder trust for a session the bridge itself opened (spawn_session.py, at the user's request): answered
        Yes once, only for that dialog, only for the very folder it was opened in, only within 30 minutes."""
        lock = getattr(self, "lock", None)
        cm = lock if lock is not None else contextlib.nullcontext()
        groups_map = getattr(self, "groups", None)
        bgen_map = getattr(self, "_binding_gen", None)
        with cm:
            if groups_map is not None and (groups_map.get(key) is not g or g.get("status") != "active"):
                return False
            if g.get("auto_trust_done"):
                return False
            is_remote = bool(g.get("remote"))
            g_cwd = g.get("cwd")
            name = f"{g.get('workspace_id')}/{g.get('name')}" if is_remote else (g.get("name") or "")
            expected_bgen = int(bgen_map.get(key, 0)) if isinstance(bgen_map, dict) else None
        # Off-lock preparation: SPAWNED check + initial and fresh trust screen reads.
        rec = (common.read_json(SPAWNED, {}) or {}).get(name)
        if not isinstance(rec, dict) or not rec.get("cwd") or self.clock() - (rec.get("at") or 0) > AUTO_TRUST_WINDOW:
            return False
        if bool(rec.get("remote")) != is_remote:
            return False
        if is_remote and g_cwd != rec["cwd"]:
            return False
        if not is_remote and g_cwd and os.path.realpath(g_cwd) != os.path.realpath(rec["cwd"]):
            return False
        reader = getattr(self.adapter, "read_for_trust", None)
        if not callable(reader):
            return False
        try:
            screen = reader(binding, 45)
        except AdapterError as exc:
            self.log(f"auto folder trust read failed in {key}: {exc.code}")
            return False
        local_adapter = getattr(self.adapter, "local", self.adapter)
        local_home = getattr(local_adapter, "home", None) if not is_remote else None
        keys = trust_dialog_keys(screen, rec["cwd"], remote=is_remote, home=local_home)
        if not keys:
            return False
        initial_digest = GroupManager._screen_menu_digest(screen)
        try:
            live_screen = reader(binding, 45)
        except AdapterError as exc:
            self.log(f"auto folder trust re-read failed in {key}: {exc.code}")
            return False
        live_keys = trust_dialog_keys(live_screen, rec["cwd"], remote=is_remote, home=local_home)
        if not live_keys or live_keys != keys or GroupManager._screen_menu_digest(live_screen) != initial_digest:
            return False
        expected_menu = remote_agent.build_expected_menu(
            "trust", live_screen, keys=live_keys,
            trust_folder=rec["cwd"], trust_remote=is_remote, trust_home=local_home,
        )
        guard = GroupManager._make_write_guard(
            self, key, g, binding, auto_trust=True, expected_bgen=expected_bgen,
        )
        try:
            GroupManager._dispatch_send_keys(
                self, binding, live_keys, require_blocked=True, expected_menu=expected_menu, write_guard=guard,
            )
        except AdapterError as exc:
            if exc.code == "leadership_lost":
                raise
            self.log(f"auto folder trust failed in {key}: {exc.code}")
            return False
        with cm:
            if groups_map is None or groups_map.get(key) is g:
                g["auto_trust_done"] = int(self.clock())
                self.last_sync = 0
                snap = dict(g)
            else:
                return False
        self.log(f"group {key}: folder trust answered for the bridge-opened session ({rec['cwd']})")
        self._post(snap, f"✅ 这是按你的指令新开的会话，已替你选了「信任这个文件夹」（{rec['cwd']}），不用再选。", level=levels.RECORD)
        return True

    QUOTE_LIMIT = 2000  # characters of a quoted message typed into a session along with the reply
    MENU_REPOST_GAP = 15  # seconds before a second, different menu while the session never left its menus
    MENU_REPOST_MAX = 300  # the gap doubles with each further one, up to this

    def _post_menu(self, key, g, force=False, screen=None):
        """Each menu once while the session waits on it (menu_hash is cleared when it leaves "blocked"). A menu that
        looks new without the session ever leaving its menus waits a growing gap, so text that keeps changing on a
        menu cannot flood the group; it is held back, never dropped. After an answer from the group the next menu
        goes out at once."""
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            binding = self.bindings.get(key)
        if not binding:
            return
        raw_screen = common.redact(screen) if screen is not None else self.screen(key, 45)
        menu = menu_from_screen(raw_screen)
        digest = menu_digest(menu)
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active":
                return
            if not force and g.get("menu_hash") == digest:
                return
            now, reposts = self.clock(), g.get("menu_reposts", 0)
            if not force and g.get("menu_hash") and g.get("menu_at") is not None:
                if now - g["menu_at"] < min(self.MENU_REPOST_GAP * 2 ** reposts, self.MENU_REPOST_MAX):
                    return
                g["menu_reposts"] = reposts + 1
            g["menu_hash"], g["menu_at"] = digest, now
            snap = dict(g)
            remote_ro = bool(g.get("remote") and not input_open(g))
        if remote_ro:
            self._post(snap, f"⏸ 它在等你选：\n```\n{menu[-3000:]}\n```\n这个远端会话现在只出不进，请在终端里选"
                             "（群主发 /input on 以后，可以在群里选）。", level=levels.ACTION)
            return
        self._post(snap, f"⏸ 它在等你选：\n```\n{menu[-3000:]}\n```\n回复「@机器人 数字」选第几项（「选第二项」「yes」、"
                         "选项原文也认得），「/type 内容」填自定义答案，「/esc」取消。卡在菜单上时其他消息先不发。", level=levels.ACTION)

    # ------------------------------------------------------------ replies
    @staticmethod
    def _save_tracker_state_locked(g: dict, tracker, offset: Optional[int], fgen: Optional[str],
                                   reset_id: Optional[str] = None) -> None:
        eff_rid = reset_id or g.get("checkpoint_reset_id")
        if eff_rid:
            g["checkpoint_reset_id"] = str(eff_rid)
        if tracker is not None and hasattr(tracker, "snapshot"):
            snap = tracker.snapshot(redact_fn=common.redact)
            if isinstance(snap, dict) and snap.get("active") is True:
                ts = {
                    "version": 1,
                    "transcript": g.get("transcript") or "",
                    "session_id": g.get("session_id") or "",
                    "fgen": fgen,
                    "offset": offset,
                    "state": snap,
                }
                if eff_rid:
                    ts["reset_id"] = str(eff_rid)
                g["tracker_state"] = ts
                return
        g.pop("tracker_state", None)

    def _restore_tracker_state_impl(self, g: dict, tracker, expected_offset: Optional[int],
                                    expected_fgen: Optional[str]) -> bool:
        if self is not None:
            if self._has_pending_reset_publishes():
                if not self._flush_pending_reset_publishes_locked(raise_on_error=False):
                    return False
            if self.__dict__.get("_reset_ledger_pending"):
                ok_rec, resends = self._reconcile_persisted_resets_locked(can_flush_pending=True)
                if resends:
                    self.__dict__.setdefault("_pending_tail_resends", []).extend(resends)
                if not ok_rec:
                    return False
            skey = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
            key_match = next((k for k, v in self.groups.items() if v is g), None)
            reconciled = False
            for _ in range(8):
                live_tail = self.tails.get(key_match) if key_match is not None else None
                exp_state = (live_tail, self._tail_fence_state(live_tail)) if live_tail is not None else None
                st, streams, why = self._load_stream_reset_ledger()
                if st == "error":
                    self._reset_ledger_pending = True
                    self._reset_ledger_error = why
                    return False
                if not (skey and streams):
                    reconciled = True
                    break
                rec = streams.get(skey)
                if not (isinstance(rec, dict) and rec.get("reset_id")):
                    reconciled = True
                    break
                rid = rec["reset_id"]
                ts_cur = g.get("tracker_state")
                ts_stale = isinstance(ts_cur, dict) and ts_cur.get("reset_id") != rid
                chk_stale = g.get("checkpoint_reset_id") != rid
                if not chk_stale and not ts_stale:
                    reconciled = True
                    break
                outcome, pair = self._apply_ledger_reset_to_group_locked(
                    key_match, g, rec, tracker=tracker, expected_tail_state=exp_state,
                )
                if pair is not None:
                    self.__dict__.setdefault("_pending_tail_resends", []).append(pair)
                if outcome == "retry":
                    continue
                if outcome == "live_newer":
                    if self._has_pending_reset_publishes():
                        if not self._flush_pending_reset_publishes_locked(raise_on_error=False):
                            return False
                        continue
                    return False
                return False
            if not reconciled:
                self._reset_ledger_pending = True
                self._reset_ledger_error = "reset_reconcile_retry_exhausted"
                return False
        ts = g.get("tracker_state")
        if not isinstance(ts, dict):
            if ts is not None:
                g.pop("tracker_state", None)
            return False
        if (ts.get("version") != 1
                or ts.get("transcript", "") != (g.get("transcript") or "")
                or ts.get("session_id", "") != (g.get("session_id") or "")
                or expected_offset is None
                or ts.get("offset") != expected_offset):
            g.pop("tracker_state", None)
            return False
        saved_fgen = ts.get("fgen")
        if (saved_fgen or expected_fgen) and saved_fgen != expected_fgen:
            g.pop("tracker_state", None)
            return False
        if tracker is not None and hasattr(tracker, "restore") and tracker.restore(ts.get("state")):
            return True
        g.pop("tracker_state", None)
        return False

    _restore_tracker_state_locked = _DualMethod(_restore_tracker_state_impl)

    @staticmethod
    def _turn_to_record(turn: transcript.Turn) -> dict:
        digests = (list(turn.prompt_digests) if getattr(turn, "prompt_digests", None)
                   else [remote_agent.prompt_digests(pr) for pr in (turn.prompts or ())])
        return {
            "prompt": common.redact(turn.prompt) if isinstance(turn.prompt, str) else turn.prompt,
            "origin": turn.origin,
            "reply": common.redact(turn.reply or ""),
            "error": bool(turn.error),
            "prompts": [common.redact(pr) if isinstance(pr, str) else pr for pr in (turn.prompts or ())],
            "started": turn.started,
            "prompt_digests": [[f, p] for f, p in digests],
        }

    @staticmethod
    def _turn_from_record(rec: dict) -> transcript.Turn:
        digests = [tuple(pair) for pair in (rec.get("prompt_digests") or ())
                   if isinstance(pair, (list, tuple)) and len(pair) == 2]
        return transcript.Turn(
            prompt=rec.get("prompt"),
            origin=rec.get("origin"),
            reply=rec.get("reply") or "",
            error=bool(rec.get("error")),
            prompts=list(rec.get("prompts") or ()),
            started=rec.get("started"),
            prompt_digests=digests,
        )

    @staticmethod
    def _batch_item_terminal(item) -> bool:
        if not isinstance(item, dict):
            return True
        state = item.get("state")
        if state is not None:
            return state in ("done", "suppressed") or (state == "uncertain" and bool(item.get("quarantined")))
        return bool(item.get("done"))

    def reconcile_uncertain(self, key: str, output_id: Optional[str] = None, *, owner_ev: Optional[dict] = None) -> int:
        """Operator reconciliation: explicitly acknowledge and archive one or all quarantined uncertain outputs."""
        chat_id = None
        cleared_ids = []
        with self.lock:
            self._check_leading_or_raise()
            g = self.groups.get(key)
            if not isinstance(g, dict) or g.get("status") != "active":
                return 0
            if owner_ev is not None and not self._is_owner_event(owner_ev):
                raise AdapterError("owner_required")
            cur = list(g.get("uncertain_outputs") or ())
            if not cur:
                return 0
            chat_id = g.get("chat_id") or ""
            if output_id is None:
                cleared_ids = [str(it.get("id") or "") for it in cur if isinstance(it, dict)]
                kept = []
            else:
                kept = []
                for it in cur:
                    if isinstance(it, dict) and str(it.get("id") or "") == str(output_id):
                        cleared_ids.append(str(output_id))
                    else:
                        kept.append(it)
            if not cleared_ids:
                return 0
            prev = list(cur)
            if kept:
                g["uncertain_outputs"] = kept
            else:
                g.pop("uncertain_outputs", None)
            try:
                self.save()
            except Exception:
                g["uncertain_outputs"] = prev
                raise
        if chat_id and hasattr(self.poster, "clear_uncertain"):
            if output_id is None:
                self.poster.clear_uncertain(chat_id, None)
            else:
                for cid in cleared_ids:
                    if cid:
                        self.poster.clear_uncertain(chat_id, cid)
        return len(cleared_ids)

    def _build_uncertain_record(self, batch_id: str, oid: str, chat_id: str,
                                item_snap: dict, snap: dict, res=None, *,
                                reason_override: Optional[str] = None) -> dict:
        saved_rec = item_snap.get("uncertain_record")
        if isinstance(saved_rec, dict):
            return dict(saved_rec)
        if isinstance(res, common.SendReceipt):
            reason = common.redact(res.reason or "")[:300] or "uncertain"
            landed = list(res)
            total_c = int(res.total_chunks)
            queued_c = int(res.queued_chunks)
            failed_c = int(res.failed_chunks)
        else:
            if reason_override:
                reason = common.redact(reason_override)[:300]
            else:
                card_landed = bool(chat_id and hasattr(self.poster, "was_delivered")
                                   and self.poster.was_delivered(chat_id, f"{oid}:card"))
                default_r = ("card_delivered_continuation_interrupted" if card_landed
                             else "send_interrupted_unknown_outcome")
                reason = common.redact(str(item_snap.get("error") or default_r))[:300] or default_r
            landed = []
            total_c = 1
            queued_c = 0
            failed_c = 1
        return {
            "id": oid,
            "batch_id": batch_id,
            "at": int(self.clock()),
            "chat_id": chat_id,
            "session_id": snap.get("session_id") or "",
            "transcript": snap.get("transcript") or "",
            "kind": item_snap.get("kind") or "prepared_post",
            "level": item_snap.get("level") or levels.RESULT,
            "text": common.redact(item_snap.get("text") or ""),
            "note": common.redact(item_snap.get("note") or ""),
            "mention": item_snap.get("mention"),
            "status": "uncertain",
            "error": reason,
            "landed_mids": landed,
            "total_chunks": total_c,
            "queued_chunks": queued_c,
            "failed_chunks": failed_c,
            "disposition": "unresolved",
        }

    def _quarantine_uncertain_output(self, key, g, batch_id: str, idx: int, *, output_id: str, chat_id: str,
                                     item_snap: dict, snap: dict, res=None,
                                     existing_record: Optional[dict] = None,
                                     reason_override: Optional[str] = None) -> bool:
        """Durably isolate a partial/uncertain output into both `grouplog/<chat>.json['uncertain']` and
        `g['uncertain_outputs']` (never stamping `delivered` and never resending), retaining uncertainty
        and receipt evidence before attempting external ledger writes so first-write failures retry
        persistence only and never retransmit."""
        oid = str(output_id or f"{batch_id}:{idx}")
        if isinstance(existing_record, dict):
            qrec = dict(existing_record)
        else:
            qrec = self._build_uncertain_record(
                batch_id, oid, chat_id, item_snap, snap, res=res, reason_override=reason_override,
            )
        reason = common.redact(str(qrec.get("error") or "uncertain"))[:300] or "uncertain"
        qrec["error"] = reason
        # Retain uncertainty and immutable receipt evidence under lock BEFORE touching grouplog,
        # and persist it best-effort to groups.json (never reverting to `pending` on save failure).
        with self.lock:
            cur_batch = g.get("pending_batch") if self.groups.get(key) is g else None
            if (isinstance(cur_batch, dict) and cur_batch.get("id") == batch_id
                    and isinstance(cur_batch.get("outputs"), list)
                    and idx < len(cur_batch["outputs"])
                    and isinstance(cur_batch["outputs"][idx], dict)):
                entry = cur_batch["outputs"][idx]
                entry["state"] = "uncertain"
                entry["quarantined"] = False
                entry["done"] = False
                entry["error"] = reason
                entry["uncertain_record"] = dict(qrec)
                try:
                    self.save()
                except Exception:
                    pass  # keep sticky uncertain state/receipt in memory; ledger or group-store write will surface errors
        # Persist uncertain evidence in grouplog off-lock BEFORE marking batch item quarantined.
        if existing_record is None and chat_id and hasattr(self.poster, "record_uncertain"):
            self.poster.record_uncertain(chat_id, oid, qrec)
        # Durably record full immutable item in g["uncertain_outputs"] and mark quarantined under lock.
        with self.lock:
            cur_batch = g.get("pending_batch") if self.groups.get(key) is g else None
            if (isinstance(cur_batch, dict) and cur_batch.get("id") == batch_id
                    and isinstance(cur_batch.get("outputs"), list)
                    and idx < len(cur_batch["outputs"])
                    and isinstance(cur_batch["outputs"][idx], dict)):
                entry = cur_batch["outputs"][idx]
                prev_unc = list(g.get("uncertain_outputs") or []) if "uncertain_outputs" in g else None
                prev_issues = list(g.get("delivery_issues") or []) if "delivery_issues" in g else None
                unc_list = [it for it in (g.get("uncertain_outputs") or [])
                            if not (isinstance(it, dict) and str(it.get("id") or "") == oid)]
                unc_list.append(qrec)
                g["uncertain_outputs"] = unc_list
                entry["state"] = "uncertain"
                entry["quarantined"] = True
                entry["done"] = False
                entry["error"] = reason
                entry.pop("uncertain_record", None)
                issues = list(g.get("delivery_issues") or [])
                issues.append({"at": int(self.clock()), "output_id": oid, "status": "uncertain", "error": reason})
                g["delivery_issues"] = issues[-20:]
                try:
                    self.save()
                except Exception:
                    # Roll back only the incomplete promotion to uncertain_outputs; keep sticky state="uncertain"
                    # and uncertain_record so retries complete persistence without ever resending.
                    entry["state"] = "uncertain"
                    entry["quarantined"] = False
                    entry["done"] = False
                    entry["error"] = reason
                    entry["uncertain_record"] = dict(qrec)
                    if prev_unc is None:
                        g.pop("uncertain_outputs", None)
                    else:
                        g["uncertain_outputs"] = prev_unc
                    if prev_issues is None:
                        g.pop("delivery_issues", None)
                    else:
                        g["delivery_issues"] = prev_issues
                    raise
        self.log(f"group {key}: output {oid} quarantined (uncertain): {reason}")
        return False

    def _mark_batch_item_terminal(self, key, g, batch_id: str, idx: int, state: str, *,
                                  delivery_status: Optional[str] = None) -> None:
        with self.lock:
            cur_batch = g.get("pending_batch") if self.groups.get(key) is g else None
            if (isinstance(cur_batch, dict) and cur_batch.get("id") == batch_id
                    and isinstance(cur_batch.get("outputs"), list)
                    and idx < len(cur_batch["outputs"])
                    and isinstance(cur_batch["outputs"][idx], dict)):
                entry = cur_batch["outputs"][idx]
                prev_state = entry.get("state")
                prev_done = entry.get("done")
                prev_err = entry.get("error")
                prev_ds = entry.get("delivery_status")
                entry["state"] = state
                entry["done"] = state in ("done", "suppressed")
                entry.pop("error", None)
                if delivery_status:
                    entry["delivery_status"] = delivery_status
                try:
                    self.save()
                except Exception:
                    if prev_state is None:
                        entry.pop("state", None)
                    else:
                        entry["state"] = prev_state
                    entry["done"] = prev_done
                    if prev_err is not None:
                        entry["error"] = prev_err
                    if prev_ds is None:
                        entry.pop("delivery_status", None)
                    else:
                        entry["delivery_status"] = prev_ds
                    raise

    def _record_batch_delivery_outcome(self, key, g, batch_id: str, idx: int, res, *, output_id: str = "",
                                       item_snap: Optional[dict] = None, snap: Optional[dict] = None,
                                       chat_id: str = "") -> bool:
        """Persist delivery outcome for a pending-batch output item.
        Returns True only when the output was durably delivered or accepted into OUTBOX."""
        if isinstance(res, common.SendReceipt):
            if res.durable:
                self._mark_batch_item_terminal(key, g, batch_id, idx, "done", delivery_status=res.status)
                return True
            oid = output_id or f"{batch_id}:{idx}"
            eff_chat = chat_id or (snap or {}).get("chat_id") or ""
            card_landed = bool(eff_chat and hasattr(self.poster, "was_delivered")
                               and self.poster.was_delivered(eff_chat, f"{oid}:card"))
            proven_no_effect = (
                res.status == "rejected"
                and not getattr(res, "ambiguous", False)
                and len(res) == 0
                and int(res.queued_chunks) == 0
                and not card_landed
            )
            if not proven_no_effect:
                return self._quarantine_uncertain_output(
                    key, g, batch_id, idx, output_id=oid,
                    chat_id=eff_chat,
                    item_snap=item_snap or {}, snap=snap or {}, res=res,
                )
            status = "rejected"
            reason = common.redact(res.reason or "")[:300] or status
            with self.lock:
                cur_batch = g.get("pending_batch") if self.groups.get(key) is g else None
                if (isinstance(cur_batch, dict) and cur_batch.get("id") == batch_id
                        and isinstance(cur_batch.get("outputs"), list)
                        and idx < len(cur_batch["outputs"])
                        and isinstance(cur_batch["outputs"][idx], dict)):
                    entry = cur_batch["outputs"][idx]
                    prev_state = entry.get("state")
                    prev_done = entry.get("done")
                    prev_err = entry.get("error")
                    prev_issues = list(g.get("delivery_issues") or []) if "delivery_issues" in g else None
                    entry["state"] = status
                    entry["done"] = False
                    entry["error"] = reason
                    issues = list(g.get("delivery_issues") or [])
                    issues.append({"at": int(self.clock()), "output_id": oid, "status": status, "error": reason})
                    g["delivery_issues"] = issues[-20:]
                    try:
                        self.save()
                    except Exception:
                        if prev_state is None:
                            entry.pop("state", None)
                        else:
                            entry["state"] = prev_state
                        entry["done"] = prev_done
                        if prev_err is None:
                            entry.pop("error", None)
                        else:
                            entry["error"] = prev_err
                        if prev_issues is None:
                            g.pop("delivery_issues", None)
                        else:
                            g["delivery_issues"] = prev_issues
                        raise
            self.log(f"group {key}: output {oid} {status}: {reason}")
            return False
        self._mark_batch_item_terminal(key, g, batch_id, idx, "done", delivery_status="delivered")
        return True

    def _maybe_commit_pending_batch(self, key, g, batch_id: str, tail, tracker) -> bool:
        """Advance `(offset, fgen, tracker_state)`, reconcile `tail`, and clear `pending_batch` ONLY when every
        output item in the batch has reached a terminal state, fencing durable persistence against concurrent
        local or remote stream resets."""
        resend_tail = None
        resend_req = None
        with self.lock:
            cur_batch = g.get("pending_batch") if (self.groups.get(key) is g and g.get("status") == "active") else None
            if not isinstance(cur_batch, dict) or cur_batch.get("id") != batch_id:
                return False
            outs = cur_batch.get("outputs") or []
            if not all(self._batch_item_terminal(it) for it in outs):
                return False
            target_off = cur_batch.get("offset")
            target_fgen = cur_batch.get("fgen")
            start_off = cur_batch.get("start_offset")
            entry_count = cur_batch.get("entry_count")
            has_tracker_after = "tracker_state_after" in cur_batch
            tracker_after = cur_batch.get("tracker_state_after")
            cur_tail = self.tails.get(key)
            rec_epoch = self._batch_tail_epoch.get(key)
            expected_epoch = None
            stream_reset = bool(cur_batch.get("stream_reset"))
            fs_pre = self._tail_fence_state(cur_tail)
            if cur_tail is not None and fs_pre is not None:
                cur_epoch, _reset_off_pre, _reset_fgen_pre, _, _reset_id_pre, live_fgen_pre, _reset_seq_pre = fs_pre
                synced_pre = self.__dict__.get("_tail_synced_epoch") or {}
                if rec_epoch and rec_epoch[0] == batch_id:
                    if id(cur_tail) != rec_epoch[1] or cur_epoch != rec_epoch[2]:
                        stream_reset = True
                    else:
                        expected_epoch = rec_epoch[2]
                else:
                    if cur_epoch == 0:
                        expected_epoch = 0
                    elif (cur_batch.get("reset_id") and _reset_id_pre
                          and cur_batch.get("reset_id") == _reset_id_pre
                          and synced_pre.get(key) == (id(cur_tail), cur_epoch)):
                        expected_epoch = cur_epoch
                    else:
                        stream_reset = True
                if target_fgen and live_fgen_pre and live_fgen_pre != target_fgen:
                    stream_reset = True
            elif (cur_tail is not None and target_fgen and getattr(cur_tail, "fgen", None)
                    and cur_tail.fgen != target_fgen):
                stream_reset = True
            prev_off = g.get("offset")
            prev_fgen = g.get("fgen")
            prev_ts = g.get("tracker_state")
            prev_rid = g.get("checkpoint_reset_id")
            prev_extra = (json.loads(json.dumps(g["pending_batches_extra"]))
                          if isinstance(g.get("pending_batches_extra"), list) else None)
            unpub_set = self.__dict__.setdefault("_unpublished_batch_ids", set())
            prev_unpub = set(unpub_set)
            synced = self.__dict__.setdefault("_tail_synced_epoch", {})
            prev_synced = synced.get(key)
            same_stream_behind = False
            if stream_reset:
                if fs_pre is not None:
                    prev_s = synced.get(key)
                    if prev_s is not None and prev_s[0] == id(cur_tail):
                        tail_needs_invalidation = (fs_pre[0] != prev_s[1])
                    elif fs_pre[0] > 0 and (
                        (fs_pre[4] and g.get("checkpoint_reset_id") != fs_pre[4])
                        or (not fs_pre[4] and fs_pre[3])
                    ):
                        tail_needs_invalidation = True
                    else:
                        tail_needs_invalidation = False
                    if tail_needs_invalidation:
                        self._apply_tail_reset_invalidation_locked(
                            key, g, cur_tail, self.trackers.get(key),
                            fs_pre[0], fs_pre[1], fs_pre[2],
                            reset_id=fs_pre[4], live_fgen=fs_pre[5], reset_seq=fs_pre[6],
                            publish_ledger=True,
                        )
                    elif cur_tail is not None:
                        synced[key] = (id(cur_tail), fs_pre[0])
            else:
                eff_rid = cur_batch.get("reset_id") or g.get("checkpoint_reset_id")
                same_stream_behind = bool(
                    target_off is not None and isinstance(prev_off, int) and target_off < prev_off
                    and (not target_fgen or not prev_fgen or target_fgen == prev_fgen)
                    and (not cur_batch.get("reset_id") or not prev_rid or cur_batch.get("reset_id") == prev_rid)
                )
                if not same_stream_behind:
                    if target_off is not None:
                        g["offset"] = target_off
                    if target_fgen:
                        g["fgen"] = target_fgen
                    if eff_rid:
                        g["checkpoint_reset_id"] = str(eff_rid)
                    if has_tracker_after:
                        if isinstance(tracker_after, dict) and tracker_after.get("active") is True:
                            ts_obj = {
                                "version": 1,
                                "transcript": g.get("transcript") or "",
                                "session_id": g.get("session_id") or "",
                                "fgen": target_fgen if target_fgen else g.get("fgen"),
                                "offset": target_off if target_off is not None else g.get("offset"),
                                "state": tracker_after,
                            }
                            if eff_rid:
                                ts_obj["reset_id"] = str(eff_rid)
                            g["tracker_state"] = ts_obj
                        else:
                            g.pop("tracker_state", None)
                if cur_tail is not None and expected_epoch is not None:
                    synced[key] = (id(cur_tail), expected_epoch)
            g.pop("pending_batch", None)
            extra_q = g.get("pending_batches_extra")
            if isinstance(extra_q, list):
                extra_q = [b for b in extra_q if isinstance(b, dict)]
                if extra_q:
                    g["pending_batch"] = extra_q.pop(0)
                if extra_q:
                    g["pending_batches_extra"] = extra_q
                else:
                    g.pop("pending_batches_extra", None)
            elif extra_q is not None:
                g.pop("pending_batches_extra", None)
            if isinstance(g.get("pending_batch"), dict):
                self._reconcile_pending_batches_locked(key, g)
            try:
                self.save()
            except Exception:
                g["pending_batch"] = cur_batch
                if prev_extra is None:
                    g.pop("pending_batches_extra", None)
                else:
                    g["pending_batches_extra"] = prev_extra
                unpub_set.clear()
                unpub_set.update(prev_unpub)
                if prev_off is None:
                    g.pop("offset", None)
                else:
                    g["offset"] = prev_off
                if prev_fgen is None:
                    g.pop("fgen", None)
                else:
                    g["fgen"] = prev_fgen
                if prev_ts is None:
                    g.pop("tracker_state", None)
                else:
                    g["tracker_state"] = prev_ts
                if prev_rid is None:
                    g.pop("checkpoint_reset_id", None)
                else:
                    g["checkpoint_reset_id"] = prev_rid
                if prev_synced is None:
                    synced.pop(key, None)
                else:
                    synced[key] = prev_synced
                raise
            self.__dict__.setdefault("_unpublished_batch_ids", set()).discard(batch_id)
            applied_id = self._tracker_batch_applied.pop(key, None)
            self._batch_tail_epoch.pop(key, None)
            if stream_reset or same_stream_behind:
                fs_post = self._tail_fence_state(cur_tail)
                if (fs_post is not None and (fs_pre is None or fs_post[0] != fs_pre[0])
                        and synced.get(key) != (id(cur_tail), fs_post[0])):
                    self._persist_tail_reset_loop_locked(
                        key, g, cur_tail, self.trackers.get(key), initial_fs=fs_post,
                    )
            else:
                committed_ok = True
                post_reset_fs = None
                if cur_tail is not None and target_off is not None and hasattr(cur_tail, "commit_advance_checkpoint"):
                    cac_res = cur_tail.commit_advance_checkpoint(
                        target_off, fgen=target_fgen, start_offset=start_off,
                        entry_count=entry_count, expected_reset_epoch=expected_epoch,
                    )
                    if len(cac_res) == 3:
                        committed_ok, resend_req, fs_cac = cac_res
                        fs_cac = self._normalize_fence_state(fs_cac, cur_tail) or self._tail_fence_state(cur_tail)
                    else:
                        committed_ok, resend_req, live_ep, live_off, live_fg = cac_res
                        fs_cac = (live_ep, live_off, live_fg, True, None, live_fg,
                                  getattr(cur_tail, "_reset_seq", None))
                    if committed_ok:
                        if fs_cac is not None:
                            synced[key] = (id(cur_tail), fs_cac[0])
                        if resend_req is not None:
                            resend_tail = cur_tail
                    else:
                        post_reset_fs = fs_cac
                else:
                    fs_post = self._tail_fence_state(cur_tail)
                    if (fs_post is not None
                            and ((expected_epoch is not None and fs_post[0] != expected_epoch)
                                 or (target_fgen and fs_post[5] and fs_post[5] != target_fgen))):
                        committed_ok = False
                        post_reset_fs = fs_post
                    elif cur_tail is not None and target_off is not None:
                        if hasattr(cur_tail, "advance_checkpoint"):
                            resend_req = _call_opt(
                                cur_tail.advance_checkpoint,
                                target_off, fgen=target_fgen, start_offset=start_off,
                                entry_count=entry_count, notify=False,
                                expected_reset_epoch=expected_epoch,
                            )
                            if resend_req is not None:
                                resend_tail = cur_tail
                        elif isinstance(cur_tail, transcript.Tail) and (cur_tail.offset is None or cur_tail.offset < target_off):
                            cur_tail.offset = target_off
                if committed_ok:
                    cur_tracker = self.trackers.get(key)
                    if cur_tracker is not None and applied_id != batch_id and has_tracker_after:
                        if isinstance(tracker_after, dict) and hasattr(cur_tracker, "restore"):
                            cur_tracker.restore(tracker_after)
                        elif tracker_after is None and hasattr(cur_tracker, "_reset"):
                            cur_tracker._reset()
                else:
                    cur_tracker = self.trackers.get(key)
                    if cur_tracker is not None and hasattr(cur_tracker, "_reset"):
                        cur_tracker._reset()
                    already_persisted = bool(
                        post_reset_fs is not None
                        and synced.get(key) == (id(cur_tail), post_reset_fs[0])
                        and g.get("tracker_state") is None
                        and (not post_reset_fs[4] or g.get("checkpoint_reset_id") == post_reset_fs[4])
                    )
                    if not already_persisted:
                        self._persist_tail_reset_loop_locked(
                            key, g, cur_tail, cur_tracker, initial_fs=post_reset_fs,
                        )
        if resend_tail is not None and hasattr(resend_tail, "send_request"):
            resend_tail.send_request(resend_req)
        return True

    def _deliver_pending_batch(self, key, g, tail, tracker) -> bool:
        """Deliver undone items in a persisted pending transcript batch off-lock using stable per-output seeds and
        durable handoff verification before advancing `g["offset"]` / `g["fgen"]` and clearing the batch."""
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active":
                return False
            self._normalize_pending_batches_locked(g)
            unpub_pre = self.__dict__.setdefault("_unpublished_batch_ids", set())
            head_pre = g.get("pending_batch")
            auth_head_ids = (
                {head_pre["id"]}
                if isinstance(head_pre, dict) and head_pre.get("id") and head_pre["id"] not in unpub_pre
                else set()
            )
            reconciled_pre = self._reconcile_pending_batches_locked(
                key, g, authoritative_ids=auth_head_ids,
            )
            batch = g.get("pending_batch")
            if not isinstance(batch, dict):
                g.pop("pending_batch", None)
                if reconciled_pre:
                    self.save()
                return False
            cur_sid = g.get("session_id") or ""
            cur_tr = g.get("transcript") or ""
            if (batch.get("session_id", "") != cur_sid
                    or batch.get("transcript", "") != cur_tr):
                g.pop("pending_batch", None)
                self._normalize_pending_batches_locked(g)
                if batch.get("id"):
                    self.__dict__.setdefault("_unpublished_batch_ids", set()).discard(batch["id"])
                self._tracker_batch_applied.pop(key, None)
                self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                self._batch_tail_epoch.pop(key, None)
                self.save()
                return False
            batch_id = batch.get("id")
            outputs = batch.get("outputs")
            if not isinstance(outputs, list):
                g.pop("pending_batch", None)
                self._normalize_pending_batches_locked(g)
                if batch_id:
                    self.__dict__.setdefault("_unpublished_batch_ids", set()).discard(batch_id)
                self._tracker_batch_applied.pop(key, None)
                self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                self._batch_tail_epoch.pop(key, None)
                self.save()
                return False
            # Prune crash-orphaned `digest_pending` entries and upgrade legacy "turn" or now-attributable
            # "deferred_turn" entries to immutable "prepared_post" records in strict FIFO order under lock.
            pruned_dp = self._prune_orphaned_digest_pending_locked(key, g)
            upgraded = False
            blocked_by_deferred = False
            for idx, item in enumerate(outputs):
                if not isinstance(item, dict) or self._batch_item_terminal(item):
                    continue
                ikind = item.get("kind")
                if ikind == "turn" and isinstance(item.get("turn"), dict):
                    oid = item.get("id") or f"{batch_id}:{idx}"
                    outputs[idx] = self._prepare_turn_output_locked(
                        key, g, self._turn_from_record(item["turn"]), output_id=oid,
                        source_end=item.get("source_end"),
                        source_entry_count=item.get("source_entry_count"),
                        source_flush=bool(item.get("source_flush")),
                    )
                    upgraded = True
                elif ikind == "deferred_turn" and isinstance(item.get("turn"), dict):
                    if blocked_by_deferred:
                        continue
                    t_obj = self._turn_from_record(item["turn"])
                    if self._can_attribute_turn_now_locked(key, g, t_obj):
                        oid = item.get("id") or f"{batch_id}:{idx}"
                        outputs[idx] = self._prepare_turn_output_locked(
                            key, g, t_obj, output_id=oid,
                            source_end=item.get("source_end"),
                            source_entry_count=item.get("source_entry_count"),
                            source_flush=bool(item.get("source_flush")),
                        )
                        upgraded = True
                    else:
                        blocked_by_deferred = True
            unpub = self.__dict__.setdefault("_unpublished_batch_ids", set())
            if (upgraded or pruned_dp or reconciled_pre) and batch_id:
                unpub.add(batch_id)
            all_batch_ids = [b.get("id") for b in self._iter_group_pending_batches(g) if b.get("id")]
            any_unpub = any(bid in unpub for bid in all_batch_ids)
            if upgraded or pruned_dp or reconciled_pre or any_unpub:
                self.save()
                for bid in all_batch_ids:
                    unpub.discard(bid)
            todo = []
            for idx, item in enumerate(outputs):
                if not isinstance(item, dict) or self._batch_item_terminal(item):
                    continue
                if item.get("kind") == "deferred_turn":
                    break  # preserve strict output order until deferred attribution resolves
                if (batch_id, idx) in self._batch_inflight:
                    continue
                self._batch_inflight.add((batch_id, idx))
                todo.append((idx, dict(item)))
            snap = dict(g)
        handed_to_bg = set()
        try:
            for idx, item in todo:
                try:
                    kind = item.get("kind")
                    oid = str(item.get("id") or f"{batch_id}:{idx}")
                    chat_id = item.get("chat_id") or snap.get("chat_id") or ""
                    if chat_id and hasattr(self.poster, "was_delivered") and self.poster.was_delivered(chat_id, oid):
                        self._mark_batch_item_terminal(key, g, batch_id, idx, "done")
                        continue
                    existing_unc = (self.poster.get_uncertain(chat_id, oid)
                                    if (chat_id and hasattr(self.poster, "get_uncertain")) else None)
                    has_att = bool(chat_id and hasattr(self.poster, "has_attempt")
                                   and self.poster.has_attempt(chat_id, oid))
                    if existing_unc is not None or has_att or item.get("state") in ("uncertain", "sending"):
                        self._quarantine_uncertain_output(
                            key, g, batch_id, idx, output_id=oid, chat_id=chat_id,
                            item_snap=item, snap=snap, existing_record=existing_unc,
                        )
                        continue
                    if kind == "model_note":
                        res = self._post(snap, item.get("text") or "", level=item.get("level") or levels.RECORD, seed=oid)
                        self._record_batch_delivery_outcome(
                            key, g, batch_id, idx, res, output_id=oid, item_snap=item, snap=snap, chat_id=chat_id,
                        )
                        continue
                    if kind != "prepared_post":
                        self._mark_batch_item_terminal(key, g, batch_id, idx, "done")
                        continue
                    check_since = item.get("check_notify_since")
                    notes = (levels.notes_since(chat_id, check_since, root=self.poster.root)
                             if (check_since is not None and chat_id) else [])
                    if notes:
                        if self.background == self._spawn_bg:
                            with self._bg_lock:
                                if self._bg_closed:
                                    continue

                        def check(_idx=idx, _item=item, _oid=oid, _notes=notes, _snap=snap, _chat_id=chat_id):
                            try:
                                if _chat_id and hasattr(self.poster, "was_delivered") and self.poster.was_delivered(_chat_id, _oid):
                                    self._mark_batch_item_terminal(key, g, batch_id, _idx, "done")
                                else:
                                    unc_bg = (self.poster.get_uncertain(_chat_id, _oid)
                                              if (_chat_id and hasattr(self.poster, "get_uncertain")) else None)
                                    att_bg = bool(_chat_id and hasattr(self.poster, "has_attempt")
                                                  and self.poster.has_attempt(_chat_id, _oid))
                                    if unc_bg is not None or att_bg or _item.get("state") in ("uncertain", "sending"):
                                        self._quarantine_uncertain_output(
                                            key, g, batch_id, _idx, output_id=_oid, chat_id=_chat_id,
                                            item_snap=_item, snap=_snap, existing_record=unc_bg,
                                        )
                                    elif self.repeats(_notes, _item.get("raw_reply_for_dedup") or _item.get("text") or ""):
                                        self.log(f"group {key}: final reply not posted, it repeats this turn's notify.py message")
                                        self._mark_batch_item_terminal(key, g, batch_id, _idx, "suppressed")
                                    else:
                                        with self.lock:
                                            unpub_bg = self.__dict__.setdefault("_unpublished_batch_ids", set())
                                            all_bg_ids = [
                                                b.get("id") for b in self._iter_group_pending_batches(g) if b.get("id")
                                            ]
                                            if any(bid in unpub_bg for bid in all_bg_ids):
                                                self.save()
                                                for bid in all_bg_ids:
                                                    unpub_bg.discard(bid)
                                        res = self._post(
                                            _snap, _item.get("text") or "",
                                            mention=_item.get("mention"),
                                            level=_item.get("level") or levels.RESULT,
                                            note=_item.get("note") or "",
                                            seed=_oid,
                                        )
                                        self._record_batch_delivery_outcome(
                                            key, g, batch_id, _idx, res, output_id=_oid,
                                            item_snap=_item, snap=_snap, chat_id=_chat_id,
                                        )
                                self._maybe_commit_pending_batch(key, g, batch_id, tail, tracker)
                            finally:
                                with self.lock:
                                    self._batch_inflight.discard((batch_id, _idx))

                        bg_res = self.background(check)
                        if not (self.background == self._spawn_bg and bg_res is None):
                            handed_to_bg.add((batch_id, idx))
                        continue
                    res = self._post(
                        snap, item.get("text") or "",
                        mention=item.get("mention"),
                        level=item.get("level") or levels.RESULT,
                        note=item.get("note") or "",
                        seed=oid,
                    )
                    self._record_batch_delivery_outcome(
                        key, g, batch_id, idx, res, output_id=oid, item_snap=item, snap=snap, chat_id=chat_id,
                    )
                finally:
                    if (batch_id, idx) not in handed_to_bg:
                        with self.lock:
                            self._batch_inflight.discard((batch_id, idx))
        finally:
            remaining = [(batch_id, idx) for idx, _ in todo if (batch_id, idx) not in handed_to_bg]
            if remaining:
                with self.lock:
                    for key_item in remaining:
                        self._batch_inflight.discard(key_item)
        self._maybe_commit_pending_batch(key, g, batch_id, tail, tracker)
        return True

    def tail(self) -> None:
        with self._tail_io_lock:
            tail_resends = []
            with self.lock:
                if self._has_pending_reset_publishes():
                    self._flush_pending_reset_publishes_locked(raise_on_error=True)
                if self.__dict__.get("_reset_ledger_pending"):
                    ok_rec, tail_resends = self._reconcile_persisted_resets_locked(can_flush_pending=True)
                    if not ok_rec:
                        raise OSError(
                            f"reset_ledger_unreadable:{self.__dict__.get('_reset_ledger_error') or 'error'}"
                        )
                items = [(key, g, self.tails.get(key), self.trackers.get(key), self.bindings.get(key),
                          self._binding_gen_locked(key))
                         for key, g in list(self.active().items())]
            self._flush_pending_tail_resends(tail_resends)
            for key, g, tail, tracker, binding, bgen in items:
                for _ in range(16):
                    with self.lock:
                        if self.groups.get(key) is g and g.get("status") == "active":
                            if tail is not None:
                                self._bind_tail_observer_locked(key, g, tail, raise_on_error=False)
                            self._normalize_pending_batches_locked(g)
                            head_pb = g.get("pending_batch")
                            head_id = head_pb.get("id") if isinstance(head_pb, dict) else None
                            has_pending = isinstance(head_pb, dict)
                        else:
                            head_id = None
                            has_pending = False
                    if not has_pending:
                        break
                    self._deliver_pending_batch(key, g, tail, tracker)
                    with self.lock:
                        next_pb = (g.get("pending_batch")
                                   if (self.groups.get(key) is g and g.get("status") == "active") else None)
                        next_id = next_pb.get("id") if isinstance(next_pb, dict) else None
                    if not isinstance(next_pb, dict) or next_id == head_id:
                        break
                with self.lock:
                    still_pending = (self.groups.get(key) is g and g.get("status") == "active"
                                     and isinstance(g.get("pending_batch"), dict))
                    prev_offset = g.get("offset")
                read_epoch = None
                read_reset_id = None
                moved = False
                if not still_pending and tail and tracker:
                    if hasattr(tail, "read_envelope"):
                        env = tail.read_envelope()
                        was_reset = bool(env.get("was_reset"))
                        entries = list(env.get("entries") or ())
                        raw_entry_ends = env.get("entry_ends")
                        entry_ends = (list(raw_entry_ends)
                                      if isinstance(raw_entry_ends, list) and len(raw_entry_ends) == len(entries)
                                      else [None] * len(entries))
                        provisional_offset = env.get("offset")
                        provisional_fgen = env.get("fgen")
                        read_epoch = env.get("reset_epoch")
                        read_reset_id = env.get("reset_id")
                        read_start_offset = env.get("start_offset")
                        before_off = read_start_offset if read_start_offset is not None else prev_offset
                        moved = (not was_reset) and (provisional_offset is not None) and (provisional_offset != before_off)
                    else:
                        was_reset = bool(hasattr(tail, "consume_reset") and tail.consume_reset())
                        read_start_offset = getattr(tail, "offset", None)
                        entries = tail.read()
                        entry_ends = [None] * len(entries)
                        if hasattr(tail, "consume_reset") and tail.consume_reset():
                            was_reset = True
                        provisional_offset = getattr(tail, "offset", None)
                        provisional_fgen = getattr(tail, "fgen", None)
                        read_epoch = getattr(tail, "reset_epoch", 0)
                        read_reset_id = getattr(tail, "_reset_id", None)
                        moved = (not was_reset) and (provisional_offset != read_start_offset)
                    has_new_batch = False
                    with self.lock:
                        if (self.groups.get(key) is g and g.get("status") == "active"
                                and self.tails.get(key) is tail and self.trackers.get(key) is tracker
                                and not isinstance(g.get("pending_batch"), dict)):
                            if was_reset:
                                self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                                if hasattr(tracker, "_reset"):
                                    tracker._reset()
                                g.pop("tracker_state", None)
                            eff_reset_id = read_reset_id or g.get("checkpoint_reset_id")
                            batch_outputs = []
                            batch_id = uuid.uuid4().hex[:12]
                            defer_turns = False
                            if entries:
                                floor = g.get("created")
                                for e_idx, entry in enumerate(entries):
                                    src_end = entry_ends[e_idx] if e_idx < len(entry_ends) else None
                                    src_ecount = e_idx + 1
                                    when = transcript.entry_time(entry)
                                    if floor and when is not None and when < floor:
                                        # A forked or resumed session writes its whole copied history (original timestamps)
                                        # into a new transcript; nothing older than the group itself is ever posted.
                                        continue
                                    model_note = self._note_model_locked(g, entry, when)
                                    if model_note is not None:
                                        mn_item = {
                                            "id": f"{batch_id}:{len(batch_outputs)}",
                                            "kind": "model_note",
                                            "state": "pending",
                                            "done": False,
                                            "chat_id": g.get("chat_id") or "",
                                            "text": common.redact(model_note[0]),
                                            "level": model_note[1],
                                        }
                                        if src_end is not None:
                                            mn_item["source_end"] = src_end
                                            mn_item["source_entry_count"] = src_ecount
                                        batch_outputs.append(mn_item)
                                    turn = tracker.feed(entry)
                                    if turn:
                                        oid = f"{batch_id}:{len(batch_outputs)}"
                                        if not defer_turns and self._can_attribute_turn_now_locked(key, g, turn):
                                            batch_outputs.append(self._prepare_turn_output_locked(
                                                key, g, turn, output_id=oid,
                                                source_end=src_end, source_entry_count=src_ecount,
                                            ))
                                        else:
                                            defer_turns = True
                                            batch_outputs.append(self._make_deferred_turn_item(
                                                g, turn, output_id=oid,
                                                source_end=src_end, source_entry_count=src_ecount,
                                            ))
                            if hasattr(tail, "cursor_state"):
                                _ = tail.cursor_state()
                            fs_pre = self._tail_fence_state(tail)
                            if fs_pre is not None:
                                (live_epoch, reset_offset_pre, reset_fgen_pre, _,
                                 reset_id_pre, live_fgen, reset_seq_pre) = fs_pre
                            else:
                                live_epoch = getattr(tail, "reset_epoch", read_epoch)
                                reset_offset_pre = getattr(tail, "offset", provisional_offset)
                                reset_fgen_pre = getattr(tail, "fgen", provisional_fgen)
                                reset_id_pre = getattr(tail, "_reset_id", None)
                                live_fgen = reset_fgen_pre
                                reset_seq_pre = getattr(tail, "_reset_seq", None)
                            superseded_by_reset = (
                                (read_epoch is not None and live_epoch != read_epoch)
                                or bool(provisional_fgen and live_fgen and live_fgen != provisional_fgen)
                            )
                            synced = self.__dict__.setdefault("_tail_synced_epoch", {})
                            unpub = self.__dict__.setdefault("_unpublished_batch_ids", set())
                            if superseded_by_reset:
                                # A concurrent reset happened after draining this read: retain any
                                # completed outputs FIRST before fallible reset publication so a
                                # ledger failure can never drop already-drained turns, while keeping
                                # dependent checkpoints and sends blocked until published.
                                self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                                if batch_outputs:
                                    g["pending_batch"] = {
                                        "id": batch_id,
                                        "start_offset": read_start_offset if was_reset else prev_offset,
                                        "offset": provisional_offset,
                                        "fgen": provisional_fgen,
                                        "reset_id": eff_reset_id,
                                        "entry_count": len(entries),
                                        "transcript": g.get("transcript") or "",
                                        "session_id": g.get("session_id") or "",
                                        "tracker_state_after": None,
                                        "stream_reset": True,
                                        "outputs": batch_outputs,
                                    }
                                    unpub.add(batch_id)
                                    self._tracker_batch_applied[key] = batch_id
                                    self._batch_tail_epoch[key] = (batch_id, id(tail), read_epoch)
                                self._persist_tail_reset_loop_locked(
                                    key, g, tail, tracker, initial_fs=fs_pre,
                                )
                                if batch_outputs:
                                    unpub.discard(batch_id)
                                    has_new_batch = True
                            elif batch_outputs:
                                self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                                tracker_after = (tracker.snapshot(redact_fn=common.redact)
                                                 if hasattr(tracker, "snapshot") else None)
                                old_synced_b = synced.get(key)
                                g["pending_batch"] = {
                                    "id": batch_id,
                                    "start_offset": read_start_offset if was_reset else prev_offset,
                                    "offset": provisional_offset,
                                    "fgen": provisional_fgen,
                                    "reset_id": eff_reset_id,
                                    "entry_count": len(entries),
                                    "transcript": g.get("transcript") or "",
                                    "session_id": g.get("session_id") or "",
                                    "tracker_state_after": tracker_after,
                                    "outputs": batch_outputs,
                                }
                                unpub.add(batch_id)
                                self._tracker_batch_applied[key] = batch_id
                                self._batch_tail_epoch[key] = (batch_id, id(tail), read_epoch)
                                if was_reset and read_reset_id:
                                    skey_b = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
                                    if skey_b:
                                        self._record_stream_reset_ledger(
                                            skey_b, read_reset_id, read_epoch,
                                            reset_offset_pre, reset_fgen_pre or provisional_fgen,
                                            reset_seq=reset_seq_pre, raise_on_error=True,
                                        )
                                if read_epoch is not None:
                                    synced[key] = (id(tail), read_epoch)
                                try:
                                    self.save()
                                except Exception:
                                    if old_synced_b is None:
                                        synced.pop(key, None)
                                    else:
                                        synced[key] = old_synced_b
                                    raise
                                unpub.discard(batch_id)
                                has_new_batch = True
                                fs_post = self._tail_fence_state(tail)
                                if (fs_post is not None
                                        and synced.get(key) != (id(tail), fs_post[0])
                                        and ((read_epoch is not None and fs_post[0] != read_epoch)
                                             or (provisional_fgen and fs_post[5] and fs_post[5] != provisional_fgen))):
                                    self._persist_tail_reset_loop_locked(
                                        key, g, tail, tracker, initial_fs=fs_post,
                                    )
                            else:
                                old_off = g.get("offset")
                                old_fgen = g.get("fgen")
                                old_ts = g.get("tracker_state")
                                old_rid = g.get("checkpoint_reset_id")
                                old_synced_n = synced.get(key)
                                prog_map = self.__dict__.setdefault("_unpersisted_tracker_progress", {})
                                if entries or (was_reset and getattr(tracker, "active", False)):
                                    prog_map[key] = (
                                        id(tail), read_epoch, eff_reset_id, provisional_offset, provisional_fgen,
                                    )
                                if was_reset and read_reset_id:
                                    skey_n = self._stream_reset_key(g.get("transcript"), g.get("session_id"))
                                    if skey_n:
                                        self._record_stream_reset_ledger(
                                            skey_n, read_reset_id, read_epoch,
                                            reset_offset_pre, reset_fgen_pre or provisional_fgen,
                                            reset_seq=reset_seq_pre, raise_on_error=True,
                                        )
                                if provisional_offset is not None:
                                    g["offset"] = provisional_offset
                                if provisional_fgen:
                                    g["fgen"] = provisional_fgen
                                self._save_tracker_state_locked(
                                    g, tracker, g.get("offset"),
                                    provisional_fgen if provisional_fgen else g.get("fgen"),
                                    reset_id=eff_reset_id,
                                )
                                if read_epoch is not None:
                                    synced[key] = (id(tail), read_epoch)
                                checkpoint_changed = bool(
                                    entries or was_reset
                                    or g.get("offset") != old_off
                                    or g.get("fgen") != old_fgen
                                    or g.get("tracker_state") != old_ts
                                    or g.get("checkpoint_reset_id") != old_rid
                                )
                                if checkpoint_changed:
                                    try:
                                        self.save()
                                    except Exception:
                                        fs_err = self._tail_fence_state(tail)
                                        if fs_err is not None and read_epoch is not None and fs_err[0] != read_epoch:
                                            self._apply_tail_reset_invalidation_locked(
                                                key, g, tail, tracker,
                                                fs_err[0], fs_err[1], fs_err[2],
                                                reset_id=fs_err[4], live_fgen=fs_err[5], reset_seq=fs_err[6],
                                                publish_ledger=False,
                                            )
                                        else:
                                            if old_off is None:
                                                g.pop("offset", None)
                                            else:
                                                g["offset"] = old_off
                                            if old_fgen is None:
                                                g.pop("fgen", None)
                                            else:
                                                g["fgen"] = old_fgen
                                            if old_ts is None:
                                                g.pop("tracker_state", None)
                                            else:
                                                g["tracker_state"] = old_ts
                                            if old_rid is None:
                                                g.pop("checkpoint_reset_id", None)
                                            else:
                                                g["checkpoint_reset_id"] = old_rid
                                            if old_synced_n is None:
                                                synced.pop(key, None)
                                            else:
                                                synced[key] = old_synced_n
                                        raise
                                else:
                                    prog_map.pop(key, None)
                                fs_post = self._tail_fence_state(tail)
                                if (fs_post is not None
                                        and synced.get(key) != (id(tail), fs_post[0])
                                        and ((read_epoch is not None and fs_post[0] != read_epoch)
                                             or (provisional_fgen and fs_post[5] and fs_post[5] != provisional_fgen))):
                                    self._persist_tail_reset_loop_locked(
                                        key, g, tail, tracker, initial_fs=fs_post,
                                    )
                    if has_new_batch:
                        self._deliver_pending_batch(key, g, tail, tracker)
                if not binding:
                    continue
                try:
                    status = self.adapter.status(binding)
                except AdapterError:
                    with self.lock:
                        if self._clear_binding_locked(key, expected=binding):
                            self.last_sync = 0  # identity changed (e.g. session created after a dialog): rebind now
                    continue
                do_menu = False
                do_switch = False
                do_move = False
                do_net_retry = False
                remote_net_note = None
                has_flush_batch = False
                remote_notices = []
                with self.lock:
                    if (self.groups.get(key) is not g or g.get("status") != "active"
                            or not self._binding_valid_locked(key, binding, bgen)):
                        continue
                    g["agent_status"] = status
                    fs_status = self._tail_fence_state(tail)
                    tail_epoch_changed = bool(
                        fs_status is not None and read_epoch is not None and fs_status[0] != read_epoch
                    )
                    if tail_epoch_changed:
                        self._apply_tail_reset_invalidation_locked(
                            key, g, tail, tracker,
                            fs_status[0], fs_status[1], fs_status[2],
                            reset_id=fs_status[4], live_fgen=fs_status[5], reset_seq=fs_status[6],
                            publish_ledger=False,
                        )
                    elif (tracker is not None and self.trackers.get(key) is tracker and hasattr(tracker, "flush")
                            and not isinstance(g.get("pending_batch"), dict)):
                        flush_turn = self._maybe_flush_locked(key, g, tracker, status, moved=moved)
                        if flush_turn is not None:
                            fbid = uuid.uuid4().hex[:12]
                            flush_off = g.get("offset")
                            if self._can_attribute_turn_now_locked(key, g, flush_turn):
                                prepared_flush = self._prepare_turn_output_locked(
                                    key, g, flush_turn, output_id=f"{fbid}:0",
                                    source_end=flush_off, source_flush=True,
                                )
                            else:
                                prepared_flush = self._make_deferred_turn_item(
                                    g, flush_turn, output_id=f"{fbid}:0",
                                    source_end=flush_off, source_flush=True,
                                )
                            flush_epoch = fs_status[0] if fs_status is not None else getattr(tail, "reset_epoch", 0)
                            g["pending_batch"] = {
                                "id": fbid,
                                "start_offset": flush_off,
                                "offset": flush_off,
                                "fgen": g.get("fgen"),
                                "reset_id": g.get("checkpoint_reset_id"),
                                "entry_count": 0,
                                "source_flush": True,
                                "transcript": g.get("transcript") or "",
                                "session_id": g.get("session_id") or "",
                                "tracker_state_after": None,
                                "outputs": [prepared_flush],
                            }
                            unpub_f = self.__dict__.setdefault("_unpublished_batch_ids", set())
                            unpub_f.add(fbid)
                            self._tracker_batch_applied[key] = fbid
                            if tail is not None:
                                self._batch_tail_epoch[key] = (fbid, id(tail), flush_epoch)
                            self.save()
                            unpub_f.discard(fbid)
                            fs_flush_post = self._tail_fence_state(tail)
                            synced_f = self.__dict__.setdefault("_tail_synced_epoch", {})
                            if (fs_flush_post is not None and fs_flush_post[0] != flush_epoch
                                    and synced_f.get(key) != (id(tail), fs_flush_post[0])):
                                self._persist_tail_reset_loop_locked(
                                    key, g, tail, tracker, initial_fs=fs_flush_post,
                                )
                            has_flush_batch = True
                    if g.get("remote"):
                        remote_notices = self._remote_notice_locked(g, status)
                    if status == "blocked" and not g.get("restarting"):
                        do_menu = True
                    elif status != "blocked":
                        for k in ("menu_hash", "menu_at", "menu_reposts"):
                            g.pop(k, None)
                    if (g.get("switch_pending") and status in ("idle", "done") and not g.get("restarting")
                            and self.clock() >= g["switch_pending"].get("retry_at", 0)):
                        do_switch = True
                    if g.get("move_pending"):
                        do_move = True
                    if g.get("net_retry_pending") and g.get("remote"):
                        g.pop("net_retry_pending", None)
                        g.pop("net_retry_turn_gen", None)
                        remote_net_note = dict(g)
                    elif g.get("net_retry_pending") and status in ("idle", "done"):
                        retry_gen = g.get("net_retry_turn_gen")
                        cur_gen = int(g.get("turn_gen") or 0)
                        if retry_gen is not None and retry_gen != cur_gen:
                            g.pop("net_retry_pending", None)
                            g.pop("net_retry_turn_gen", None)
                        else:
                            do_net_retry = True
                if has_flush_batch:
                    self._deliver_pending_batch(key, g, tail, tracker)
                if remote_notices:
                    self._emit_remote_notices(remote_notices)
                if remote_net_note is not None:
                    self._post(remote_net_note, "上一轮因为连接错误中断。远端会话不会自动续跑，需要的话发「@机器人 continue」。",
                               level=levels.ACTION)
                if do_menu:
                    if not self._auto_trust(key, g, binding):
                        self._post_menu(key, g)
                if do_switch:
                    self._start_switch(key, g, binding)
                if do_move:
                    self._move_tick(key, g, binding, tracker)
                if do_net_retry and common_net_ok():
                    should_deliver = False
                    retry_gen = None
                    with self.lock:
                        if (self.groups.get(key) is g and g.get("status") == "active"
                                and not g.get("remote") and g.get("net_retry_pending")
                                and self._binding_valid_locked(key, binding, bgen)):
                            retry_gen = g.get("net_retry_turn_gen")
                            cur_gen = int(g.get("turn_gen") or 0)
                            if retry_gen is None or retry_gen == cur_gen:
                                g.pop("net_retry_pending", None)
                                g.pop("net_retry_turn_gen", None)
                                retry_gen = cur_gen
                                should_deliver = True
                            else:
                                g.pop("net_retry_pending", None)
                                g.pop("net_retry_turn_gen", None)
                    if should_deliver:
                        try:
                            self._deliver(key, g, binding, "continue", origin="netretry",
                                          expected_bgen=bgen, expected_turn_gen=retry_gen)
                            self._post(g, "上一轮因为连接错误中断，网络已恢复，替它打了一次 continue。", level=levels.RECORD)
                        except AdapterError as exc:
                            if exc.code not in ("leadership_lost", "group_not_active", "stale_net_retry"):
                                self._post(g, f"上一轮因为连接错误中断，没有自动续跑（{exc.code}）。", level=levels.ACTION)
            self.save()

    # Seconds herdr must say idle while the transcript stays silent before an open codex / agy turn is closed without
    # an end line. herdr reports agy idle in the middle of its work, and agy can go minutes between transcript lines
    # (long thinking, long tool runs); a turn that really stopped without a reply is rare, so waiting long costs little.
    FLUSH_AFTER = 300

    def _maybe_flush_locked(self, key, g, tracker, status, moved=False):
        if status not in ("idle", "done") or not tracker.active:
            g.pop("idle_since", None)
            return None
        if moved or "idle_since" not in g:
            g["idle_since"] = int(self.clock())  # quiet is counted from the transcript's last growth
        if self.clock() - g["idle_since"] >= self.FLUSH_AFTER:
            g.pop("idle_since", None)
            turn = tracker.flush()
            if turn:
                self.log(f"group {key}: turn closed on herdr's idle state (no end line in the transcript)")
                return turn
        return None

    def _held(self, g, sid) -> bool:
        """Some process already runs this session (never start a second writer)."""
        kind = g.get("kind") or "claude"
        if kind == "claude":
            return self.sid_running(sid)
        try:
            return remote_agent.session_held(kind, sid, str(Path.home())) or session_running(sid)
        except Exception:
            return True

    DOWN_GRACE = 90  # s a plain disconnect must last before the group hears of it (handovers, restarts)

    def _remote_notice_locked(self, g, status) -> list:
        """Compute remote link/tail notice records under lock without performing any network I/O."""
        notices = []
        refused = status.startswith("refused:")
        down = status == "disconnected" or refused
        since = self.__dict__.setdefault("_down_since", {})
        key = g.get("chat_id") or id(g)
        if down:
            first = since.setdefault(key, self.clock())
            if g.get("remote_down") != status and (refused or self.clock() - first >= self.DOWN_GRACE):
                g["remote_down"] = status
                notices.append(("down", dict(g), status, g.get("workspace_id"), refused))
        else:
            since.pop(key, None)
            if g.get("remote_down"):
                g.pop("remote_down", None)
                notices.append(("text", dict(g), "✅ 远端连上了，接着贴回复。", levels.RECORD))
        tail = self.tails.get(self.key_of(g))
        notes = getattr(tail, "notes", None)
        if notes:
            drained = list(notes)
            notes.clear()
            for note in drained:
                notices.append(("text", dict(g), "⚠️ " + note, levels.RECORD))
        return notices

    def _emit_remote_notices(self, notices: list) -> None:
        """Emit remote notice records strictly off-lock."""
        notice_fn = getattr(self.adapter, "notice", lambda *a: None)
        for item in notices:
            if item[0] == "down":
                _, snap, status, ws_id, refused = item
                text = notice_fn(status, ws_id)
                if text:
                    self._post(snap, text, level=levels.ACTION if refused else levels.RECORD)
            else:
                _, snap, text, level = item
                self._post(snap, text, level=level)

    def _remote_notice(self, g, status):
        """Post once when a remote host has been offline for DOWN_GRACE (a refusal at once), once when it is back
        (only if the drop was posted). Network sends always execute after releasing `self.lock`."""
        with self.lock:
            notices = self._remote_notice_locked(g, status)
        if notices:
            self._emit_remote_notices(notices)

    def key_of(self, g):
        with self.lock:
            return next((k for k, v in self.groups.items() if v is g), None)

    @staticmethod
    def _legacy_pending_matches(p: dict, turn_probes: set, turn_norms: list) -> bool:
        lh = p.get("legacy_probe_sha256")
        if not isinstance(lh, str) or len(lh) != 64:
            return False
        if lh in turn_probes:
            return True
        ln = p.get("legacy_probe_len")
        if isinstance(ln, int) and not isinstance(ln, bool) and 1 <= ln <= 200:
            for norm in turn_norms:
                if len(norm) >= ln and hashlib.sha256(norm[:ln].encode("utf-8")).hexdigest() == lh:
                    return True
        return False

    def _prune_orphaned_digest_pending_locked(self, key: str, g: dict) -> bool:
        """Remove any persisted `digest_pending` placeholder whose owning in-flight prompt operation
        no longer exists in this process (e.g., after restart), so deferred turns are never stranded."""
        pend = g.get("pending")
        if not isinstance(pend, list) or not pend:
            return False
        active_ops = self.__dict__.setdefault("_inflight_prompt_ops", {}).get(key) or set()
        kept = []
        removed = False
        for p in pend:
            if isinstance(p, dict) and p.get("digest_pending") and p.get("_op_id") not in active_ops:
                removed = True
                continue
            kept.append(p)
        if removed:
            g["pending"] = kept
        return removed

    def _can_attribute_turn_now_locked(self, key: str, g: dict, turn: transcript.Turn) -> bool:
        """True when `turn` can be attributed immediately without racing an earlier unresolved
        `digest_pending` remote attachment submission. An exact full-hash match strictly ahead of
        the first unresolved entry in submission order may still proceed immediately."""
        self._prune_orphaned_digest_pending_locked(key, g)
        pend = g.get("pending") or []
        first_dp = next((i for i, p in enumerate(pend) if isinstance(p, dict) and p.get("digest_pending")), None)
        if first_dp is None:
            return True
        if first_dp == 0:
            return False
        turn_digests = (list(turn.prompt_digests) if getattr(turn, "prompt_digests", None)
                        else [remote_agent.prompt_digests(pr) for pr in turn.prompts])
        turn_fulls = {f for f, _ in turn_digests if isinstance(f, str) and len(f) == 64}
        if not turn_fulls:
            return False
        return any(
            isinstance(p, dict) and not p.get("digest_pending") and p.get("prompt_full_sha256") in turn_fulls
            for p in pend[:first_dp]
        )

    def _make_deferred_turn_item(self, g: dict, turn: transcript.Turn, *, output_id: str,
                                 source_end: Optional[int] = None,
                                 source_entry_count: Optional[int] = None,
                                 source_flush: bool = False) -> dict:
        rec = {
            "id": output_id,
            "kind": "deferred_turn",
            "state": "deferred",
            "done": False,
            "chat_id": g.get("chat_id") or "",
            "turn": self._turn_to_record(turn),
        }
        if isinstance(source_end, int) and not isinstance(source_end, bool):
            rec["source_end"] = source_end
        if isinstance(source_entry_count, int) and not isinstance(source_entry_count, bool):
            rec["source_entry_count"] = source_entry_count
        if source_flush:
            rec["source_flush"] = True
        return rec

    @staticmethod
    def _has_deferred_turns_locked(g: dict) -> bool:
        for pb in GroupManager._iter_group_pending_batches(g):
            if any(
                isinstance(it, dict) and it.get("kind") == "deferred_turn" and not GroupManager._batch_item_terminal(it)
                for it in (pb.get("outputs") or ())
            ):
                return True
        return False

    def _prepare_turn_output_locked(self, key, g, turn: transcript.Turn, *, output_id: str,
                                    source_end: Optional[int] = None,
                                    source_entry_count: Optional[int] = None,
                                    source_flush: bool = False) -> dict:
        """Attribute a completed turn, apply `last_reply` / `net_retry_*` state transitions ONCE under lock,
        and return an immutable redacted output record ready for durable delivery."""
        self._prune_orphaned_digest_pending_locked(key, g)
        pending = g.get("pending") or []
        self._migrate_pending_list(pending)
        turn_digests = (list(turn.prompt_digests) if getattr(turn, "prompt_digests", None)
                        else [remote_agent.prompt_digests(pr) for pr in turn.prompts])
        turn_fulls = [f for f, _ in turn_digests if isinstance(f, str) and len(f) == 64]
        turn_probes = [pr for _, pr in turn_digests if isinstance(pr, str) and len(pr) == 64]
        turn_norms = [remote_agent.normalize_prompt(pr) for pr in turn.prompts if pr]
        match = None
        ambiguous = False
        # 1) Exact full-prompt SHA-256 match first (FIFO for duplicate identical prompts).
        if turn_fulls:
            full_set = set(turn_fulls)
            for p in pending:
                if not isinstance(p, dict) or p.get("digest_pending"):
                    continue
                if p.get("prompt_full_sha256") in full_set:
                    match = p
                    break
        # 2) Unified candidate set across compatible modern prefix-only entries AND migrated legacy entries.
        #    Candidates already ruled out by a conflicting prompt_full_sha256 on both sides are excluded.
        if match is None and (turn_probes or turn_norms):
            probe_set = set(turn_probes)
            candidates = []
            for p in pending:
                if not isinstance(p, dict) or p.get("digest_pending"):
                    continue
                p_full = p.get("prompt_full_sha256")
                p_probe = p.get("probe_sha256")
                if p_probe:
                    if turn_fulls and p_full:
                        continue  # both sides carry full digests and already disagreed in full-hash pass
                    if p_probe in probe_set:
                        candidates.append(p)
                elif p.get("legacy_probe_sha256"):
                    if self._legacy_pending_matches(p, probe_set, turn_norms):
                        candidates.append(p)
            if len(candidates) == 1:
                match = candidates[0]
            elif len(candidates) > 1:
                ambiguous = True
                self.log(f"group {key}: ambiguous pending attribution match ({len(candidates)} candidates); leaving unattributed")
        if match:
            pending.remove(match)
        preview = " ".join(common.redact(turn.prompt or "").split())
        preview = _first_line(re.sub(r"^Lark 前台转达用户原话：", "", preview), 50)
        label, mention = "", None
        if match and match["origin"] == "group":
            mention = match.get("mention")
        elif match and match["origin"] in ("frontdesk", "ask"):
            label = f"↪ {match.get('label') or '某会话'}发来：{preview}\n\n" if match["origin"] == "ask" else \
                f"↪ Lark 前台派来：{preview}\n\n"
        elif match and match["origin"] == "netretry":
            label = "↪ 网络恢复后续上：\n\n"
        elif not ambiguous and turn.origin == "peer":
            label = f"↪ 某会话发来：{preview}\n\n"
        elif not ambiguous and turn.prompt is not None:
            label = f"↪ 终端输入：{preview}\n\n"
        reply = common.redact(turn.reply or "") or "（这一轮没有文字回复）"
        if len(reply) > REPLY_LIMIT:
            reply = reply[:REPLY_LIMIT] + "\n\n……（太长已截断，完整内容在终端里）"
        g["last_reply"] = reply[:4000]
        note = label.strip()
        net_err_action = None
        if transcript.is_network_error(turn):
            orig_gen = match.get("turn_gen") if match else None
            cur_gen = int(g.get("turn_gen") or 0)
            has_newer_pending = any(
                isinstance(p, dict) and p.get("turn_gen") == cur_gen for p in pending
            ) if cur_gen > 0 else False
            superseded = (
                (orig_gen is not None and orig_gen != cur_gen)
                or (orig_gen is None and turn.started is not None
                    and g.get("last_prompt_at") is not None
                    and turn.started < g["last_prompt_at"])
                or (orig_gen is None and has_newer_pending)
            )
            if superseded:
                net_err_action = "stale_fail"
            elif g.get("net_retry_used"):
                g.pop("net_retry_used", None)
                g.pop("net_retry_pending", None)
                g.pop("net_retry_turn_gen", None)
                net_err_action = "second_fail"
            else:
                g["net_retry_used"] = True
                g["net_retry_pending"] = True
                g["net_retry_turn_gen"] = cur_gen
                net_err_action = "first_fail"
        elif not turn.error:
            orig_gen = match.get("turn_gen") if match else None
            cur_gen = int(g.get("turn_gen") or 0)
            if orig_gen is None or orig_gen == cur_gen:
                g.pop("net_retry_used", None)
                g.pop("net_retry_pending", None)
                g.pop("net_retry_turn_gen", None)
        chat_id = g.get("chat_id") or ""
        session = (g.get("group_name") or g.get("name") or "").split(" · ")[0]
        if net_err_action == "stale_fail":
            out_text = "连接错误，上一轮中断了（已有新任务，未自动续跑）：" + " ".join(reply.split())[:200]
            out_level, out_mention, out_note, check_since = levels.RECORD, None, "", None
        elif net_err_action == "second_fail":
            out_text = reply + "\n\n续上以后又因连接错误中断，先停下，请看情况再发指令。"
            out_level, out_mention, out_note, check_since = levels.ACTION, None, note, None
        elif net_err_action == "first_fail":
            out_text = "连接错误，这一轮中断了：" + " ".join(reply.split())[:200]
            out_level, out_mention, out_note, check_since = levels.RECORD, None, "", None
        else:
            out_text = reply
            out_level = levels.ACTION if turn.error or levels.needs_user(reply) else levels.RESULT
            out_mention = mention
            out_note = note
            check_since = (turn.started - 5) if (turn.started and out_level == levels.RESULT and chat_id) else None
        rec = {
            "id": output_id,
            "kind": "prepared_post",
            "state": "pending",
            "done": False,
            "chat_id": chat_id,
            "session": session,
            "text": out_text,
            "level": out_level,
            "mention": out_mention,
            "note": out_note,
            "check_notify_since": check_since,
            "raw_reply_for_dedup": common.redact(turn.reply or "") if check_since is not None else "",
        }
        if isinstance(source_end, int) and not isinstance(source_end, bool):
            rec["source_end"] = source_end
        if isinstance(source_entry_count, int) and not isinstance(source_entry_count, bool):
            rec["source_entry_count"] = source_entry_count
        if source_flush:
            rec["source_flush"] = True
        return rec

    def _post_turn(self, key, g, turn: transcript.Turn):
        with self.lock:
            item = self._prepare_turn_output_locked(key, g, turn, output_id="")
            snap = dict(g)
        check_since = item.get("check_notify_since")
        chat_id = item.get("chat_id") or snap.get("chat_id") or ""
        notes = (levels.notes_since(chat_id, check_since, root=self.poster.root)
                 if (check_since is not None and chat_id) else [])
        if not notes:
            self._post(snap, item["text"], mention=item["mention"], level=item["level"], note=item["note"])
            return

        def check():  # the session already said it with notify.py during this turn: post only if this adds anything
            if self.repeats(notes, item.get("raw_reply_for_dedup") or item["text"]):
                self.log(f"group {key}: final reply not posted, it repeats this turn's notify.py message")
                return
            self._post(snap, item["text"], mention=item["mention"], level=item["level"], note=item["note"])
        self.background(check)

    # ------------------------------------------------------------ cross-session asks
    def asks(self) -> None:
        if not self.asks_dir.is_dir():
            return
        asks_lock = getattr(self, "_asks_lock", None)
        with (asks_lock if asks_lock is not None else contextlib.nullcontext()):
            for path in sorted(self.asks_dir.glob("*.json")):
                req = common.read_json(path, None)
                if not isinstance(req, dict):
                    path.rename(path.with_suffix(".bad"))
                    continue
                before = dict(req)
                if req.get("typing"):  # a bridge (an earlier leader) was typing it when it was lost: never type it again
                    _, g = self.by_name(req.get("to") or "")
                    if g:
                        self._post(g, "⚠️ 上一个桥进程在把这条派活打进会话时中断了，送达未知；没有重发。请看一眼会话（/screen），"
                                      "需要的话重新派。", level=levels.ACTION)
                    outcome = "unknown_delivery"
                else:
                    self._typing_path = path
                    try:
                        outcome = self._ask(req)
                    finally:
                        self._typing_path = None
                if outcome == "wait":
                    if req != before:
                        common.write_json(path, req)  # remember what was already announced: never repost
                    continue
                req["outcome"] = outcome
                req["handled"] = int(self.clock())
                done = self.asks_dir / "done"
                done.mkdir(exist_ok=True)
                common.write_json(done / path.name, req)
                path.unlink()

    def _mark_typing(self, req):
        """Just before the text goes into a terminal: on disk, so a bridge lost in between reports 「送达未知」
        instead of typing it a second time."""
        path = getattr(self, "_typing_path", None)
        if path is not None:
            req["typing"] = True
            common.write_json(path, req)

    ASK_WAIT = 300          # target has no group / binding yet
    ASK_BLOCKED_WAIT = 1800  # target sits on a menu (e.g. folder trust) waiting for the user

    def _ask(self, req) -> str:
        """Announce once in the target's group, then type it in as soon as the session can take input."""
        if ((req.get("text") or "").strip().split(None, 1) or [""])[0].lower() in ("/model", "/effort"):
            return "refused:model_switch_is_for_the_owner"  # only the owner, in the group (rules.OWNER_ONLY)
        with self.lock:
            key, g = self.by_name(req.get("to") or "")
            age = self.clock() - (req.get("created") or self.clock())
            if not g or g.get("status") != "active" or key not in self.bindings:
                if age < self.ASK_WAIT or (g and g.get("status") == "active" and age < self.ASK_BLOCKED_WAIT):
                    if req.get("kind") == "frontdesk":
                        self.last_sync = 0
                    return "wait"
                return "no_group_or_session"
            binding = self.bindings[key]
            bgen = self._binding_gen_locked(key)
            is_remote = bool(g.get("remote"))
            is_bare = bool(g.get("bare"))
            open_now = input_open(g)
            group_snap = dict(g)
        sender = req.get("from") or "某会话"
        text = req.get("text") or ""
        frontdesk = req.get("kind") == "frontdesk"
        images = req.get("images") or []  # pictures and files: inbox paths or "lark-file:" references
        if images and (not isinstance(images, list) or len(images) > attachments.MAX_ATTACHMENTS
                       or not all(attachments.in_inbox(i) or (frontdesk and attachments.is_ref(i))
                                  for i in images)):
            self._post(group_snap, "（派活附的附件不是桥从飞书收到的（不在 router/inbox 里，也不是 lark-file: 引用），"
                                   "或者超过 9 个，这条没有打进去。）", level=levels.RECORD)
            return "refused:bad_images"
        if req.get("exit"):
            return self._ask_exit(key, g, req, frontdesk)
        clip = f"\n📎 附 {attachments.counts(images)}" if images else ""
        if not req.get("announced"):
            if frontdesk:
                summary, full = frontdesk_summary(text, req.get("quote"))
            else:
                safe_text = common.redact(text)
                first = _first_line(safe_text)
                summary = f"【来自 {common.redact(sender)}】{'（仅通知）' if req.get('info') else ''}{first}"
                full = safe_text if len(safe_text) > len(first) else None
            self._post(group_snap, summary + clip, level=levels.RECORD, summary=summary + clip,
                       full=(full + clip) if full else None)
            req["announced"] = True
        if req.get("info"):
            return "posted"
        if is_remote:
            if not open_now:
                if req.get("hold_for_input") and frontdesk and not is_bare and age < self.ASK_BLOCKED_WAIT:
                    if not req.get("held_noted"):  # a session spawn_session.py --host just opened for this task
                        self._post(group_snap, "任务已排队：远端群默认只出不进，群主在这里发 /input on 后，这条会自动打进去"
                                               "（30 分钟内有效）。", level=levels.ACTION)
                        req["held_noted"] = True
                    return "wait"
                self._post(group_snap, "（这个远端会话现在只出不进，上面这条没有打进它的终端。）", level=levels.RECORD)
                return "refused:remote_read_only"
            if not frontdesk:
                self._post(group_snap, "（别的会话不能给远端会话派活，上面这条没有打进它的终端。）", level=levels.RECORD)
                return "refused:remote_only_owner_or_frontdesk"
            return self._ask_remote(key, g, binding, req, text, images, expected_bgen=bgen)
        try:
            status = self.adapter.status(binding)
            if status not in ("idle", "done", "working"):
                if status == "blocked" and self._auto_trust(key, g, binding):
                    return "wait"  # the task goes in as soon as the session is past the dialog
                if status == "blocked":
                    self._post_menu(key, g)  # de-duplicated by menu content
                if age < self.ASK_BLOCKED_WAIT:
                    if not req.get("held_noted"):
                        self._post(group_snap, "（会话还停在确认界面，选完以后这条任务会自动打进去。）", level=levels.RECORD)
                        req["held_noted"] = True
                    return "wait"
                self._post(group_snap, "⚠️ 会话 30 分钟都没离开确认界面，这条任务没有打进去，请在群里重新派。", level=levels.ACTION)
                return f"not_ready:{status}"
            body = frontdesk_body(text, req.get("quote")) if frontdesk else f"【来自 {sender}】{text}"
            if images:
                try:  # a file from private chat is downloaded only now, for this local session (off-lock)
                    items = attachments.local_items(images, self.api)
                except attachments.Refused as exc:
                    self._post(group_snap, f"（派活附的文件没有取：{attachments.reason_text(str(exc))}这条没有打进去。）",
                               level=levels.RECORD)
                    return f"refused:{exc}"
                except Exception as exc:
                    self.log(f"front desk file download failed: {exc!r}")
                    self._post(group_snap, f"（派活附的文件没下载下来（{type(exc).__name__}），这条没有打进去。）",
                               level=levels.RECORD)
                    return "failed:file_download"
                body += "\n\n" + attachments.note(items, "用户" if frontdesk else sender)
            self._deliver(key, g, binding, body, origin="frontdesk" if frontdesk else "ask", label=sender,
                          expected_bgen=bgen, before_dispatch=lambda: self._mark_typing(req))
            return "delivered"
        except AdapterError as exc:
            req.pop("typing", None)  # refused before anything was typed
            if exc.code == "leadership_lost":
                raise
            if exc.code == "group_not_active":
                return "no_group_or_session"
            if exc.code == "remote_read_only":
                self._post(group_snap, "（这个远端会话只出不进，上面这条没有打进它的终端。）", level=levels.RECORD)
                return "refused:remote_read_only"
            if age < self.ASK_BLOCKED_WAIT:
                with self.lock:
                    self._clear_binding_locked(key, expected=binding)
                    self.last_sync = 0
                return "wait"
            return f"failed:{exc.code}"

    def _ask_exit(self, key, g, req, frontdesk) -> str:
        """ask.py --frontdesk --exit: the user asked the front desk (in private chat) to close this session. Same
        steps as the owner's /exit in the group, announced there first."""
        if not frontdesk:
            return "refused:exit_is_for_the_front_desk"
        with self.lock:
            if self.groups.get(key) is not g or g.get("status") != "active" or key not in self.bindings:
                return "no_group_or_session"
            if g.get("remote") and not input_open(g):
                remote_ro = True
            else:
                remote_ro = False
                binding = self.bindings[key]
                bgen = self._binding_gen_locked(key)
            snap = dict(g)
        if remote_ro:
            self._post(snap, "（用户经前台要求关闭这个会话，但它是只出不进的远端会话，没有动它的终端。"
                             "要关的话群主发 /input on 再发 /exit，或者在服务器上自己退出。）", level=levels.RECORD)
            return "refused:remote_read_only"
        quote = common.redact((req.get("quote") or "").strip())
        self._post(snap, "🛑 用户在私信里让前台关闭这个会话" + (f"，原话：「{quote[:300]}」" if quote else "") +
                   "。现在退出它并解散这个群。", level=levels.RECORD)
        try:
            return "exited" if self.exit(key, g, binding, reason="用户经前台要求关闭", expected_bgen=bgen) else "failed:exit"
        except AdapterError as exc:
            if exc.code == "leadership_lost":
                raise
            self._post(snap, f"退出没成功（{exc.code}），请看 /screen。", level=levels.ACTION)
            return f"failed:{exc.code}"

    def _ask_remote(self, key, g, binding, req, text, images=None, *, expected_bgen: Optional[int] = None) -> str:
        """Front desk task for a remote session: delivered now or refused now, never queued for later."""
        refs = None
        if images:  # the front desk holds local copies; the server fetches the same pictures from Lark itself (off-lock)
            try:
                refs = attachments.refs_for_paths(images, self.api)
            except ValueError as exc:
                self._post(g, remote_error_text(f"remote_not_sent:{exc}"), level=levels.RECORD)
                return f"refused:{exc}"
            except Exception as exc:
                self.log(f"front desk attachment lookup failed: {exc!r}")
                self._post(g, "（派活附的附件在飞书里没查到，这条没有打进去。）", level=levels.RECORD)
                return "failed:image_lookup"
        try:
            status = self.adapter.status(binding)
            if status not in ("idle", "done", "working"):
                if status == "blocked":
                    self._post_menu(key, g)
                age = self.clock() - (req.get("created") or self.clock())
                if req.get("hold_for_input") and status in ("unknown", "blocked") and age < self.ASK_BLOCKED_WAIT:
                    return "wait"  # a session spawn_session.py --host just opened: still starting up
                self._post(g, f"（远端会话现在是「{status}」，上面这条没有打进去，也不会排队，请稍后重新派。）", level=levels.RECORD)
                return f"not_ready:{status}"
            self._deliver(key, g, binding, frontdesk_body(text, req.get("quote")), origin="frontdesk",
                          label=req.get("from") or "", busy=(status == "working"), files=refs, who="用户",
                          expected_bgen=expected_bgen, before_dispatch=lambda: self._mark_typing(req))
            return "delivered"
        except AdapterError as exc:
            req.pop("typing", None)
            if exc.code == "leadership_lost":
                raise
            self._post(g, remote_error_text(exc.code), level=levels.RECORD)
            return f"failed:{exc.code}"

    def _peek_pending_locked(self, chat_id: str):
        old, when = self.pending_images.get(chat_id, ([], 0))
        fresh = list(old) if self.clock() - when < attachments.GROUP_WAIT else []
        staged = sum(attachments.item_size(it) for it in fresh)
        return fresh, staged

    def _consume_pending_locked(self, chat_id: str, held: list) -> None:
        """Consume only the exact items reserved in `held`, keeping any items concurrently appended since."""
        if not held or not chat_id:
            return
        cur, when = self.pending_images.get(chat_id, ([], 0))
        if not cur or self.clock() - when >= attachments.GROUP_WAIT:
            self.pending_images.pop(chat_id, None)
            return
        rem = list(cur)
        for item in held:
            for i, candidate in enumerate(rem):
                if candidate == item:
                    rem.pop(i)
                    break
        if rem:
            self.pending_images[chat_id] = (rem, when)
        else:
            self.pending_images.pop(chat_id, None)

    def _restore_pending_items(self, chat_id: str, files: list, held_reserved=None) -> None:
        """Keep unsent remote attachment references without clobbering concurrent additions."""
        if not chat_id or not files:
            return
        with self.lock:
            fresh, _ = self._peek_pending_locked(chat_id)
            to_add = list(files)
            for item in held_reserved or ():
                for i, candidate in enumerate(to_add):
                    if candidate == item:
                        to_add.pop(i)
                        break
            merged = list(fresh)
            for item in to_add:
                if item not in merged:
                    merged.append(item)
            self.pending_images[chat_id] = (merged, self.clock())

    @staticmethod
    def _cleanup_downloaded(items) -> None:
        paths = []
        for it in items or []:
            p = it.get("path") if isinstance(it, dict) else (it if isinstance(it, str) else None)
            if p and attachments.in_inbox(p):
                paths.append(Path(p))
        attachments._unlink_all(paths)

    def _on_image(self, g, ev, prefix=""):
        if not self._is_owner_event(ev):
            return
        with self.lock:
            key = self.key_of(g)
            if not key or g.get("status") != "active":
                return
            remote = bool(g.get("remote"))
            chat_id = g["chat_id"]
            owner = self.owner
            cap = attachments.MAX_REMOTE_FILES if remote else attachments.MAX_ATTACHMENTS
            fresh, staged = self._peek_pending_locked(chat_id)
        mid = ev.get("message_id")
        try:  # remote: only the image keys are read here; the server downloads the picture from Lark itself
            if remote:
                items = _call_opt(self.image_refs, mid, api=self.api, owner=owner)
                if items and len(fresh) + len(items) > cap:
                    self._post(g, prefix + attachments.reason_text("too_many_files"))
                    return
            elif self.images is attachments.images_of:
                refs = attachments.image_refs(mid, api=self.api, owner=owner)
                if not refs:
                    self._post(g, prefix + "图片没下载下来，没有交给会话。请再发一次，或者用文字描述。")
                    return
                if len(fresh) + len(refs) > cap:
                    self._post(g, prefix + attachments.reason_text("too_many_files"))
                    return
                remaining = attachments.TOTAL_ATTACH_CAP - staged
                items = self.download_images(mid, [r["file_key"] for r in refs], remaining_bytes=remaining)
            else:
                if len(fresh) >= cap:
                    self._post(g, prefix + attachments.reason_text("too_many_files"))
                    return
                remaining = attachments.TOTAL_ATTACH_CAP - staged
                items = _call_opt(self.images, mid, owner=owner, remaining_bytes=remaining)
                if items:
                    if len(fresh) + len(items) > cap:
                        self._cleanup_downloaded(items)
                        self._post(g, prefix + attachments.reason_text("too_many_files"))
                        return
                    sizes = [attachments.item_size(p) for p in items]
                    if any(s > attachments.IMAGE_CAP for s in sizes):
                        self._cleanup_downloaded(items)
                        self._post(g, prefix + attachments.reason_text("image_too_large"))
                        return
                    if staged + sum(sizes) > attachments.TOTAL_ATTACH_CAP:
                        self._cleanup_downloaded(items)
                        self._post(g, prefix + attachments.reason_text("attachments_too_large"))
                        return
        except attachments.Refused as exc:
            self._post(g, prefix + attachments.reason_text(str(exc)))
            return
        except Exception as exc:
            self.log(f"group image {'lookup' if remote else 'download'} failed: {exc!r}")
            items = None
        if not items:
            self._post(g, prefix + ("没读到这条图片消息" if remote else "图片没下载下来")
                       + "，没有交给会话。请再发一次，或者用文字描述。")
            return
        refuse_code = None
        with self.lock:
            try:
                self._check_leading_or_raise()
            except Exception:
                if not remote:
                    self._cleanup_downloaded(items)
                raise
            if self.groups.get(key) is not g or g.get("status") != "active" or not self._is_owner_event(ev):
                if not remote:
                    self._cleanup_downloaded(items)
                return
            if remote and not input_open(g):
                refuse_code = "remote_read_only"
            else:
                fresh_now, staged_now = self._peek_pending_locked(chat_id)
                if len(fresh_now) + len(items) > cap:
                    if not remote:
                        self._cleanup_downloaded(items)
                    refuse_code = "too_many_files"
                elif not remote and staged_now + sum(attachments.item_size(p) for p in items) > attachments.TOTAL_ATTACH_CAP:
                    self._cleanup_downloaded(items)
                    refuse_code = "attachments_too_large"
                else:
                    self.pending_images[chat_id] = (fresh_now + items, self.clock())
                    snap = dict(g)
        if refuse_code == "remote_read_only":
            self._post(g, prefix + remote_error_text("remote_read_only"))
            return
        if refuse_code:
            self._post(g, prefix + attachments.reason_text(refuse_code))
            return
        where = "已存到本机"
        if remote:
            where = (f"下一条 @ 任务打进去时，{snap.get('workspace_id')} 会自己从飞书把它取到 `~/.lark-inbox/` 里"
                     "（不经过电脑）")
        self._post(snap, prefix + f"📎 收到图片，{where}。接下来 @机器人 说要做什么，{attachments.GROUP_WAIT // 60} 分钟内的"
                                  "下一条会带上它。")

    def _on_file(self, g, ev, prefix=""):
        """The owner's file: remote groups keep only its reference (the server fetches it); local ones download it."""
        if not self._is_owner_event(ev):
            return
        with self.lock:
            key = self.key_of(g)
            if not key or g.get("status") != "active":
                return
            remote = bool(g.get("remote"))
            chat_id = g["chat_id"]
            owner = self.owner
            cap = attachments.MAX_REMOTE_FILES if remote else attachments.MAX_ATTACHMENTS
            fresh, staged = self._peek_pending_locked(chat_id)
        if len(fresh) + 1 > cap:
            self._post(g, prefix + attachments.reason_text("too_many_files"))
            return
        mid = ev.get("message_id")
        try:
            ref = _call_opt(self.file_ref, mid, api=self.api, owner=owner)
            if remote:
                item = ref
            else:
                remaining = attachments.TOTAL_ATTACH_CAP - staged
                if remaining <= 0:
                    raise attachments.Refused("attachments_too_large")
                item = _call_opt(self.download_file, ref, remaining_bytes=remaining)
                sz = attachments.item_size(item)
                if sz > attachments.FILE_CAP:
                    self._cleanup_downloaded([item])
                    raise attachments.Refused("file_too_large")
                if staged + sz > attachments.TOTAL_ATTACH_CAP:
                    self._cleanup_downloaded([item])
                    raise attachments.Refused("attachments_too_large")
        except attachments.Refused as exc:
            self._post(g, prefix + attachments.reason_text(str(exc))
                       + ("" if str(exc) in ("file_refused:video", "too_many_files", "image_too_large",
                                             "attachments_too_large") else "没有交给会话。"))
            return
        except Exception as exc:
            self.log(f"group file {'lookup' if remote else 'download'} failed: {exc!r}")
            self._post(g, prefix + ("没读到这条文件消息" if remote else "文件没下载下来")
                       + f"（{type(exc).__name__}），没有交给会话。请再发一次。")
            return
        refuse_code = None
        with self.lock:
            try:
                self._check_leading_or_raise()
            except Exception:
                if not remote:
                    self._cleanup_downloaded([item])
                raise
            if self.groups.get(key) is not g or g.get("status") != "active" or not self._is_owner_event(ev):
                if not remote:
                    self._cleanup_downloaded([item])
                return
            if remote and not input_open(g):
                refuse_code = "remote_read_only"
            else:
                fresh_now, staged_now = self._peek_pending_locked(chat_id)
                if len(fresh_now) + 1 > cap:
                    if not remote:
                        self._cleanup_downloaded([item])
                    refuse_code = "too_many_files"
                elif not remote and staged_now + attachments.item_size(item) > attachments.TOTAL_ATTACH_CAP:
                    self._cleanup_downloaded([item])
                    refuse_code = "attachments_too_large"
                else:
                    self.pending_images[chat_id] = (fresh_now + [item], self.clock())
                    snap = dict(g)
        if refuse_code == "remote_read_only":
            self._post(g, prefix + remote_error_text("remote_read_only"))
            return
        if refuse_code:
            self._post(g, prefix + attachments.reason_text(refuse_code))
            return
        what = f"「{item['name']}」（{remote_agent.type_label(item['name'])}"
        if remote:
            where = (f"{what}）。下一条 @ 任务打进去时，{snap.get('workspace_id')} 会自己从飞书把它取到 `~/.lark-inbox/` 里"
                     "（不经过电脑，最大 100MB）")
        else:
            where = f"{what}，{remote_agent.human_size(item['size'])}），已存到本机"
        self._post(snap, prefix + f"📎 收到文件{where}。接下来 @机器人 说要做什么，{attachments.GROUP_WAIT // 60} 分钟内的"
                                  "下一条会带上它。")

    def _prepare_images(self, g, ev, d, text, prefix=""):
        """Off-lock preparation of post attachments + reserved pending attachments without prematurely popping
        pending_images. Returns (text, remote_files, held_reserved, newly_written)."""
        is_owner = self._is_owner_event(ev) and bool(d.owner)
        if not is_owner:
            if self._post_has_attachments(ev):
                raise _AttachmentRefused("只有群主本人可以在群里发送图片或文件，这条没有下载，也没有交给会话。")
            return text, None, [], []
        with self.lock:
            remote = bool(g.get("remote"))
            chat_id = g["chat_id"]
            owner = self.owner
            cap = attachments.MAX_REMOTE_FILES if remote else attachments.MAX_ATTACHMENTS
            held, staged_bytes = self._peek_pending_locked(chat_id)
        paths, newly_written = [], []
        if ev.get("message_type") == "post":
            mid = ev.get("message_id")
            if remote:
                img_refs, file_refs, refused = [], [], []
                try:
                    img_refs = _call_opt(self.image_refs, mid, api=self.api, owner=owner)
                    file_refs, refused = _call_opt(self.post_files, mid, api=self.api, owner=owner)
                except attachments.Refused as exc:
                    raise _AttachmentRefused(attachments.reason_text(str(exc)))
                except Exception as exc:
                    self.log(f"post attachment lookup failed: {exc!r}")
                    raise _AttachmentRefused(f"这条消息里的附件校验失败（{type(exc).__name__}），没有交给会话。请再发一次。")
                if refused:
                    msgs = [(f"「{r['name']}」：" if r.get("name") else "") + attachments.reason_text(r["code"])
                            for r in refused]
                    raise _AttachmentRefused("；".join(msgs) + "这条没有交给会话。")
                if len(held) + len(img_refs) + len(file_refs) > cap:
                    raise _AttachmentRefused(attachments.reason_text("too_many_files"))
                paths = list(img_refs) + list(file_refs)
            elif self.images is attachments.images_of and self.post_files is attachments.post_file_refs:
                try:
                    img_refs, file_refs, refused = attachments.post_attachments(mid, api=self.api, owner=owner)
                except attachments.Refused as exc:
                    raise _AttachmentRefused(attachments.reason_text(str(exc)))
                except Exception as exc:
                    self.log(f"post attachment lookup failed: {exc!r}")
                    raise _AttachmentRefused(f"这条消息里的附件校验失败（{type(exc).__name__}），没有交给会话。请再发一次。")
                if refused:
                    msgs = [(f"「{r['name']}」：" if r.get("name") else "") + attachments.reason_text(r["code"])
                            for r in refused]
                    raise _AttachmentRefused("；".join(msgs) + "这条没有交给会话。")
                if len(held) + len(img_refs) + len(file_refs) > cap:
                    raise _AttachmentRefused(attachments.reason_text("too_many_files"))
                remaining = attachments.TOTAL_ATTACH_CAP - staged_bytes
                try:
                    if img_refs:
                        got_imgs = self.download_images(mid, [r["file_key"] for r in img_refs],
                                                        remaining_bytes=remaining)
                        newly_written.extend(got_imgs)
                        paths.extend(got_imgs)
                        remaining -= sum(attachments.item_size(p) for p in got_imgs)
                    for r in file_refs:
                        if remaining <= 0:
                            raise attachments.Refused("attachments_too_large")
                        item = _call_opt(self.download_file, r, remaining_bytes=remaining)
                        newly_written.append(item)
                        sz = attachments.item_size(item)
                        if sz > attachments.FILE_CAP:
                            raise attachments.Refused("file_too_large")
                        if sz > remaining:
                            raise attachments.Refused("attachments_too_large")
                        remaining -= sz
                        paths.append(item)
                except attachments.Refused as exc:
                    self._cleanup_downloaded(newly_written)
                    raise _AttachmentRefused(attachments.reason_text(str(exc)))
                except Exception as exc:
                    self._cleanup_downloaded(newly_written)
                    self.log(f"post attachment download failed: {exc!r}")
                    raise _AttachmentRefused(f"这条消息里的附件下载或校验失败（{type(exc).__name__}），已清理临时文件，没有交给会话。请再发一次。")
            else:
                file_refs, refused = [], []
                try:
                    file_refs, refused = _call_opt(self.post_files, mid, api=self.api, owner=owner)
                except attachments.Refused as exc:
                    raise _AttachmentRefused(attachments.reason_text(str(exc)))
                except Exception as exc:
                    self.log(f"post file lookup failed: {exc!r}")
                    raise _AttachmentRefused(f"这条消息里的附件校验失败（{type(exc).__name__}），没有交给会话。请再发一次。")
                if refused:
                    msgs = [(f"「{r['name']}」：" if r.get("name") else "") + attachments.reason_text(r["code"])
                            for r in refused]
                    raise _AttachmentRefused("；".join(msgs) + "这条没有交给会话。")
                if len(held) + len(file_refs) > cap or (
                        rules.has_image_placeholder(ev.get("content") or "") and len(held) + len(file_refs) >= cap):
                    raise _AttachmentRefused(attachments.reason_text("too_many_files"))
                remaining = attachments.TOTAL_ATTACH_CAP - staged_bytes
                try:
                    got_imgs = _call_opt(self.images, mid, owner=owner, remaining_bytes=remaining) or []
                    newly_written.extend(got_imgs)
                    if len(held) + len(got_imgs) + len(file_refs) > cap:
                        raise attachments.Refused("too_many_files")
                    img_sizes = [attachments.item_size(p) for p in got_imgs]
                    if any(s > attachments.IMAGE_CAP for s in img_sizes):
                        raise attachments.Refused("image_too_large")
                    if sum(img_sizes) > remaining:
                        raise attachments.Refused("attachments_too_large")
                    remaining -= sum(img_sizes)
                    paths.extend(got_imgs)
                    for r in file_refs:
                        if remaining <= 0:
                            raise attachments.Refused("attachments_too_large")
                        item = _call_opt(self.download_file, r, remaining_bytes=remaining)
                        newly_written.append(item)
                        sz = attachments.item_size(item)
                        if sz > attachments.FILE_CAP:
                            raise attachments.Refused("file_too_large")
                        if sz > remaining:
                            raise attachments.Refused("attachments_too_large")
                        remaining -= sz
                        paths.append(item)
                except attachments.Refused as exc:
                    self._cleanup_downloaded(newly_written)
                    raise _AttachmentRefused(attachments.reason_text(str(exc)))
                except Exception as exc:
                    self._cleanup_downloaded(newly_written)
                    self.log(f"post attachment download failed: {exc!r}")
                    raise _AttachmentRefused(f"这条消息里的附件下载或校验失败（{type(exc).__name__}），已清理临时文件，没有交给会话。请再发一次。")
        if len(paths) + len(held) > cap:
            self._cleanup_downloaded(newly_written)
            raise _AttachmentRefused(attachments.reason_text("too_many_files"))
        combined = list(paths) + list(held)
        if not combined:
            return text, None, [], []
        if remote:
            return text, combined, held, newly_written
        return f"{text}\n\n{attachments.note(combined, '群主')}", None, held, newly_written

    def _remote_gate(self, g, d, caught_up="", *, is_owner=None):
        """The one check every remote group operation passes (role first, then replay, then input_open)."""
        owner_ok = d.owner if is_owner is None else bool(is_owner)
        if not owner_ok:
            return "远端会话只认群主本人，这条没有执行。"
        if caught_up:
            refusal = rules.catchup_refusal(d, remote=True)
            if refusal:
                return refusal
        if d.kind == "command" and d.command == "move-herdr":  # the bridge's own step, owner only
            return None
        write = d.kind in ("task", "keys", "type", "image", "file") or (
            d.kind == "command" and (d.command in ("exit", "discard") or d.command.startswith("passthrough:")
                                     or (d.command in ("model", "effort") and d.arg)))
        if not write:
            return None
        if g.get("bare"):
            return BARE_REFUSAL
        if not input_open(g):
            return "这个远端会话现在只出不进，群里的消息不会打进它的终端。群主发 /input on 可以开放。"
        return None

    # ------------------------------------------------------------ exit / finalize
    def exit(self, key, g, binding, reason="群里 /exit", *, owner_ev=None, expected_bgen: Optional[int] = None) -> bool:
        status = self.adapter.status(binding)
        if status in ("working", "blocked"):
            esc_guard = self._make_write_guard(
                key, g, binding, owner=True, owner_ev=owner_ev, expected_bgen=expected_bgen,
            )
            self._dispatch_send_keys(binding, ["esc"], write_guard=esc_guard)
            self.sleep(1.5)
        exit_stamp_box = [None]
        guard_failed = [False]
        auth_token = None
        is_remote = False
        prompt_ok = False
        err_code = None
        snap = None

        @contextlib.contextmanager
        def _exit_guard():
            with self.lock:
                try:
                    self._check_leading_or_raise()
                    if self.groups.get(key) is not g or g.get("status") != "active":
                        raise AdapterError("group_not_active")
                    if owner_ev is not None and not self._is_owner_event(owner_ev):
                        raise AdapterError("owner_required")
                    if not self._binding_valid_locked(key, binding, expected_bgen):
                        raise AdapterError("agent_identity_changed")
                    if g.get("remote") and not input_open(g):
                        raise AdapterError("remote_read_only")
                except Exception:
                    guard_failed[0] = True
                    raise
                stamp = int(self.clock())
                exit_stamp_box[0] = stamp
                g["exiting"] = stamp
                yield

        with _exit_guard():
            g.pop("exiting", None)
            exit_stamp_box[0] = None
        try:
            self._dispatch_prompt(binding, "/exit", write_guard=_exit_guard)
        except AdapterError as exc:
            with self.lock:
                if self.groups.get(key) is g and exit_stamp_box[0] is not None and g.get("exiting") == exit_stamp_box[0]:
                    g.pop("exiting", None)
                snap = dict(g)
            if guard_failed[0] or exc.code == "leadership_lost":
                raise
            err_code = exc.code
            prompt_ok = False
        else:
            with self.lock:
                if self.groups.get(key) is not g or g.get("status") != "active":
                    return False
                prompt_ok = True
                exit_stamp = exit_stamp_box[0]
                is_remote = bool(g.get("remote"))
                cur_bgen = expected_bgen if expected_bgen is not None else self._binding_gen_locked(key)
                auth_token = self._dissolve_token_locked(key, g, binding=binding, bgen=cur_bgen)
        if not prompt_ok:
            self._post(snap, f"/exit 没发进去（{err_code}），请看 /screen。")
            return False
        alive = (lambda: self.adapter.alive(binding)) if is_remote else (lambda: pid_alive(binding.pid))
        for _ in range(20):
            self.sleep(1)
            if not alive():
                dissolved = self.finalize(key, reason, auth_token=auth_token)
                if dissolved is False:
                    with self.lock:
                        if self.groups.get(key) is g and g.get("exiting") == exit_stamp:
                            g.pop("exiting", None)
                    return False
                return True
        post_timeout = False
        with self.lock:
            if self.groups.get(key) is g and g.get("exiting") == exit_stamp:
                g.pop("exiting", None)
                if self._dissolve_token_matches_locked(key, g, auth_token):
                    post_timeout = True
                    snap = dict(g)
        if post_timeout:
            self._post(snap, "发了 /exit 但进程还在（有后台任务时它会问要不要停掉，选项会贴在这里），请看 /screen。")
        return False

    def finalize(self, key, reason: str, *, auth_token: Optional[dict] = None,
                 closing_attempt: Optional[str] = None) -> bool:
        """Atomically transition a group through closing -> closed so concurrent calls dissolve once, stale
        dissolution requests cannot dissolve a rebound or reopened group, and failed dissolves stay retryable."""
        with self.lock:
            g = self.groups.get(key)
            if not g or g.get("status") == "closed" or key in self._closing_inflight:
                return False
            if closing_attempt is not None:
                if g.get("status") != "closing" or g.get("closing_attempt") != closing_attempt:
                    return False
            elif auth_token is not None:
                if not self._dissolve_token_matches_locked(key, g, auth_token):
                    return False
            self._check_leading_or_raise()
            attempt_id = g.get("closing_attempt") or uuid.uuid4().hex[:12]
            g["status"] = "closing"
            g["closing_reason"] = reason
            g["closing_attempt"] = attempt_id
            self._bump_group_rev_locked(key)
            self._closing_inflight.add(key)
            snap = dict(g)
            chat_id = g.get("chat_id")
            owner = self.owner
            self.save()
        final_snap = None
        try:
            doc = common.read_json(HERE / "workdocs" / (re.sub(r"[^\w.-]", "_", snap["name"]) + ".json"), {})
            if self.style and chat_id:
                self.style.on_closing(key, snap)  # out of its Lark tags before the group goes; never raises
            self._check_leading_or_raise()
            ok, _, err = self.api("DELETE", f"/open-apis/im/v1/chats/{chat_id}") if chat_id else (True, 0, "")
            with self.lock:
                cur_g = self.groups.get(key)
                if cur_g is not g or g.get("closing_attempt") != attempt_id:
                    return False
                if not ok:
                    g["status"] = "closing"
                    g["dissolve"] = f"failed: {err}"
                    try:
                        self._check_leading_or_raise()
                        self.save()
                    except Exception:
                        pass
                    return False
                self._check_leading_or_raise()
                g["status"] = "closed"
                g["closed"] = int(self.clock())
                g["dissolve"] = "ok"
                g.pop("closing_reason", None)
                g.pop("closing_attempt", None)
                unpub_fin = self.__dict__.setdefault("_unpublished_batch_ids", set())
                for old_pb in self._iter_group_pending_batches(g):
                    if old_pb.get("id"):
                        unpub_fin.discard(old_pb["id"])
                g.pop("pending_batch", None)
                g.pop("pending_batches_extra", None)
                g.pop("tracker_state", None)
                g.pop("checkpoint_reset_id", None)
                g.pop("resume_op_token", None)
                self._tracker_batch_applied.pop(key, None)
                self.__dict__.setdefault("_unpersisted_tracker_progress", {}).pop(key, None)
                self._batch_tail_epoch.pop(key, None)
                self.__dict__.setdefault("_tail_synced_epoch", {}).pop(key, None)
                self.__dict__.setdefault("_bound_tail_observers", {}).pop(key, None)
                self.__dict__.setdefault("_inflight_prompt_ops", {}).pop(key, None)
                self._bump_group_rev_locked(key)
                self._clear_binding_locked(key)
                self.tails.pop(key, None)
                self.trackers.pop(key, None)
                if chat_id:
                    self.pending_images.pop(chat_id, None)
                self.save()
                final_snap = dict(g)
        finally:
            with self.lock:
                self._closing_inflight.discard(key)

        if chat_id:
            levels.forget(chat_id, root=self.poster.root)
        try:  # the task stays on its line (spawn_session.py --history reads it), the exit noted after it
            line = registry.find(final_snap["name"], final_snap.get("workspace_id") or "", self.registry_path) or {}
            registry.upsert(line.get("name") or final_snap["name"],
                            doing=registry.exit_doing(line.get("doing"), True),
                            path=self.registry_path)
        except OSError:
            pass
        lines = [f"【{final_snap['name']}】已结束（{reason}）。"]
        if final_snap.get("last_reply"):
            lines.append("最后的结论：\n" + common.redact(final_snap["last_reply"])[:1500])
        if doc.get("doc_url"):
            lines.append(f"工作文档：{doc['doc_url']}")
        test = bool(final_snap.get("cwd")) and testdirs.is_test_path(final_snap["cwd"], bool(final_snap.get("remote")))
        if test:
            lines.append(f"这是测试会话，测试目录 {final_snap['cwd']} 和它的会话记录会自动清理。")
        elif final_snap.get("session_id"):
            lines.append(f"恢复：cd {final_snap.get('cwd') or '~'} && "
                         f"{remote_agent.kind_resume_command(final_snap.get('kind') or 'claude', final_snap['session_id'])}")
        self.send("\n\n".join(lines), user_id=owner)
        if test:
            self.background(lambda: self._cleanup_test(key, final_snap))
        return True

    def _cleanup_test(self, key, g):
        """A finished test session: its folder, transcripts, ~/.claude.json entry and (here) its herdr tab go away."""
        self.sleep(5)  # let the process and its terminal settle
        host = g.get("workspace_id") if g.get("remote") else None
        try:
            if not host and g.get("pane_id"):
                self.close_tab(g["pane_id"])
            res = self.cleanup_test(g["cwd"], host)
        except Exception as exc:
            res = {"ok": False, "reason": type(exc).__name__}
        self.log(f"group {key}: test folder cleanup {g['cwd']}: {common.redact(json.dumps(res, ensure_ascii=False))[:300]}")
        if not res.get("ok"):
            self.send(f"【{g.get('name') or key}】测试目录 {g['cwd']} 没能自动清理（{res.get('reason')}），"
                      f"可以运行 router/testdirs.py cleanup {g['cwd']}" + (f" --host {host}" if host else "") + "。",
                      user_id=self.owner)

    # ------------------------------------------------------------ DM-side commands
    def list_text(self) -> str:
        with self.lock:
            items = [(key, dict(g)) for key, g in sorted(self.groups.items())
                     if g.get("status") in ("active", "paused")]
        rows = []
        for key, snap in items:
            link = snap.get("share_link") or self._share_link(snap, key=key)
            doc = common.read_json(HERE / "workdocs" / (re.sub(r"[^\w.-]", "_", snap["name"]) + ".json"), {})
            name = f"[{snap.get('group_name') or snap['name']}]({link})" if link else (snap.get("group_name") or snap["name"])
            extra = f" · [工作文档]({doc['doc_url']})" if doc.get("doc_url") else ""
            rows.append(f"· {name}{'（已停用）' if snap['status'] == 'paused' else ''}{extra}")
        return "会话群：\n" + "\n".join(rows) if rows else "现在没有会话群。"

    def _share_link(self, g, *, key=None):
        chat_id = g.get("chat_id")
        if not chat_id:
            return None
        ok, data, _ = self.api("POST", f"/open-apis/im/v1/chats/{chat_id}/link", data={"validity_period": "permanently"})
        link = (data or {}).get("share_link") if ok else None
        if link:
            with self.lock:
                target = self.groups.get(key) if key is not None else g
                if isinstance(target, dict) and target.get("chat_id") == chat_id:
                    target["share_link"] = link
        return link

    def set_grouped(self, name: str, on: bool) -> str:
        with self.lock:
            key, g = self.by_name(name)
            if on:
                if g and g.get("status") == "paused":
                    self._check_leading_or_raise()
                    g["status"] = "active"
                    self._bump_group_rev_locked(key)
                    self.save()
                    return f"{name} 的群已恢复转发。"
                if g and g.get("status") == "active":
                    return f"{name} 已经有群了。"
            else:
                if not g:
                    return f"没有叫 {name} 的会话群。"
                self._check_leading_or_raise()
                g["status"] = "paused"
                self._bump_group_rev_locked(key)
                self.save()
                return f"{name} 的群已停用，不再转发。/group {name} 可以恢复。"
        if not registry.find(name, "", self.registry_path):
            registry.upsert(name, doing="由 /group 登记", path=self.registry_path)
        self.sync(force=True)
        with self.lock:
            key, g = self.by_name(name)
            if g and g.get("status") == "active":
                return f"已给 {name} 建群。"
        return f"没找到在线的会话 {name}（要在 herdr 白名单工作区里），或建群还在排队。"

    def set_catchup_state(self, store: dict, *, state_lock=None, persist_fn=None) -> None:
        """Bind persistent catch-up state (shared with bridge/leader state.json/server_state.json)."""
        with self.lock:
            self._catchup_cursors = store if isinstance(store, dict) else {}
            self._catchup_state_lock = state_lock
            self._catchup_persist_fn = persist_fn

    def catch_up(self, since_ms: int, seen: Callable[[str], bool],
                 max_pages: int = common.MAX_CATCHUP_PAGES,
                 *, shared_floor_sec: Optional[float] = None) -> common.CatchUpResult:
        """Pull recent history of every active group across pages; feed unseen messages through handle().
        Returns CatchUpResult (int subclass equal to count) with completeness and watermark."""
        with self._catchup_lock:
            sweep_start_sec = float(self.clock())
            now_ms = int(sweep_start_sec * 1000)
            with self.lock:
                active_items = [(key, dict(g)) for key, g in self.active().items()]
                catchup_cursors = self._catchup_cursors
                catchup_state_lock = self._catchup_state_lock
                catchup_persist_fn = self._catchup_persist_fn

            total_count = 0
            total_pages = 0
            all_complete = True
            min_through_ms = None
            first_error = ""
            app_id = common.setting("APP_ID")

            for key, g in active_items:
                chat_id = g["chat_id"]

                def _on_item(item, mark=None, _chat=chat_id):
                    ev = history_to_event(dict(item, chat_id=_chat))
                    if ev["deleted"] or ev["sender_id"] in (self.bot_open_id, app_id) or not ev.get("message_id"):
                        return "skipped"  # history lists our own bot messages with the app id as sender
                    created = int(ev.get("create_time") or now_ms)
                    if now_ms - created > 24 * 3600 * 1000:
                        self.log(f"skip stale group message {ev['message_id']}")
                        return "skipped"
                    try:
                        accepted = seen(ev["message_id"], chat_id=_chat, create_ms=created)
                    except TypeError:
                        accepted = seen(ev["message_id"])
                    if not accepted:
                        if callable(mark):
                            mark("seen")
                        return "skipped"
                    if callable(mark):
                        mark("uncertain", persist=True)
                    stamp = time.strftime("%H:%M", time.localtime(created / 1000))
                    self.handle(ev, caught_up=f"补收：{stamp} 发的这条。")
                    if callable(mark):
                        mark("done")
                    return "handled"

                res = common.paginate_chat_messages(
                    chat_id,
                    since_ms / 1000.0,
                    now_sec=sweep_start_sec,
                    api_call=lambda p: self.api("GET", "/open-apis/im/v1/messages", params=p),
                    on_item=_on_item,
                    cursors=catchup_cursors,
                    max_pages=max_pages,
                    log_fn=self.log,
                    state_lock=catchup_state_lock,
                    persist_fn=catchup_persist_fn,
                    shared_floor_sec=shared_floor_sec,
                )
                total_count += res.count
                total_pages += res.pages
                if not res.complete:
                    all_complete = False
                    if not first_error:
                        first_error = res.error
                    self.log(f"group catch-up {key} incomplete ({res.error})")
                elif res.through_ms is not None:
                    min_through_ms = res.through_ms if min_through_ms is None else min(min_through_ms, res.through_ms)

            through = (min_through_ms if min_through_ms is not None else now_ms) if all_complete else None
            return common.CatchUpResult(total_count, complete=all_complete, stopped=False,
                                        through_ms=through, pages=total_pages, error=first_error)


REMOTE_REASONS = {
    "draft_in_input_box": "输入框里有一段没发出去的草稿，这条没有打进去（免得拼在一起发出去）。发 /screen 能看到它；"
                          "确定不要了就发 /discard 清掉，再重发这条。",
    "not_ready:blocked": "它停在选项上，这条没有打进去。先选选项。",
    "not_ready:unknown": "看不清它现在的状态（可能是新界面或对话框），这条没有打进去。发 /screen 看一下。",
    "not_ready:working": "它正在干活，没有填进去。",
    "bare_ssh_session": "这个会话直接开在 ssh 窗口里（不在 herdr，也不在 tmux），桥没法往里打字。请按群里红色提示把它搬到 herdr。",
    "not_ready:bare": "这个会话直接开在 ssh 窗口里，桥没法往里打字。请按群里红色提示把它搬到 herdr。",
    "no_input_box": "屏幕上找不到输入框，这条没有打进去。发 /screen 看一下。",
    "copy_mode": "那个 tmux 窗格在复制模式，按键不会进 Claude，这条没有打进去。请在终端里按 q 退出复制模式。",
    "identity_changed": "会话变了（退出、换了窗格或进程不一样了），这条没有打进去。",
    "control_characters": "内容里有控制字符，这条没有打进去。",
    "key_not_allowed": "这个按键不允许。",
    "file_too_large": "附件太大（图片最大 10MB，文件最大 100MB，这是飞书机器人能下载的上限），这条没有打进去。",
    "too_many_files": "一次最多带 9 个附件，这条没有打进去。",
    "bad_file_ref": "附件的消息编号不对，这条没有打进去。",
    "not_in_inbox": "附件不是桥从飞书收到的，不往服务器发，这条没有打进去。",
    "file_refused:video": "暂不支持视频，这条没有打进去。",
    "file_refused:blocked": "附件是可执行程序或安装包，为了安全不收，这条没有打进去。",
    "file_refused:executable": "附件内容是可执行程序（不管扩展名是什么），为了安全不收，这条没有打进去。",
    "not_a_file": "那条消息里没有文件，这条没有打进去。",
    "not_from_user": "附件不是你本人发的，不能转交，这条没有打进去。",
    "no_lark_credentials": "服务器上还没配飞书机器人凭据，取不了附件，这条没有打进去。"
                           "配好的办法：在电脑上运行 router/remote_lark_setup.py（只需一次）。",
    "lark_credentials_unsafe": "服务器上的飞书凭据文件权限不对（应为本人 600），取不了附件，这条没有打进去。",
    "lark_credentials_unreadable": "服务器上的飞书凭据文件读不出来，取不了附件，这条没有打进去。",
}


def input_open(g) -> bool:
    """Does a remote group take input? Its own /input on|off, else REMOTE_INPUT_DEFAULT (unset = False: output only
    until /input on, the default for remote groups; the server's config can flip it)."""
    value = g.get("remote_input")
    return bool(common.setting("REMOTE_INPUT_DEFAULT", False)) if value is None else bool(value)


def remote_error_text(code: str) -> str:
    """Group text for an AdapterError from a remote write."""
    code = code or ""
    if code == "remote_unavailable":
        return "远端暂时连不上，这条没有打进终端，也不会排队。连上以后请再发。"
    if code == "remote_read_only":
        return "这个远端会话现在只出不进，群里的消息不会打进它的终端。"
    if code in ("agent_identity_changed", "not_expected_claude_agent"):
        return REMOTE_REASONS["identity_changed"]
    if code.startswith("remote_not_sent:"):
        reason = code.split(":", 1)[1]
        if reason.startswith("gate:"):
            import access_gate
            return f"{access_gate.name()}拒绝了这次连接（{reason.split(':', 1)[1]}），这条没有打进去。"
        if reason in REMOTE_REASONS:
            return REMOTE_REASONS[reason]
        if reason.startswith("file_write_failed"):
            return f"服务器上存不下附件（{reason.split(':', 1)[-1]}），这条没有打进去。"
        if reason.startswith(("lark_auth_failed", "lark_unreachable", "download_failed")):
            return f"服务器从飞书取附件失败（{reason}），这条没有打进去。"
        if any(r in reason for r in ("not_foreground", "process_gone", "pane_", "tty_mismatch", "not_in_pane",
                                     "session_not_found")):
            return REMOTE_REASONS["identity_changed"] + f"（{reason}）"
        return f"没有打进去（{reason}）。"
    if code.startswith("delivery_unknown:"):
        return (f"⚠️ 不确定这条有没有进到终端（{code.split(':', 1)[1]}）。请先发 /screen 看一下，别急着重发，"
                "免得执行两次。")
    return f"没有打进去（{code}）。"


def boot_time():
    """Epoch seconds of this machine's last boot (macOS kern.boottime; Linux /proc/stat btime), or None."""
    try:
        out = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5).stdout
        m = re.search(r"sec = (\d+)", out or "")
        if m:
            return int(m.group(1))
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        with open("/proc/stat") as f:
            return next(int(l.split()[1]) for l in f if l.startswith("btime "))
    except (OSError, StopIteration, ValueError, IndexError):
        return None


def session_running(sid, sessions_dir=None, skip_pids=()) -> bool:
    """Some live process on this machine already holds this session: a session file names it, or a command line
    carries its id (herdr, Claude Desktop, a terminal). skip_pids: the caller's own processes, whose command line
    names the id only to ask about it (spawn_session.py --resume <id>)."""
    sessions_dir = Path(sessions_dir or Path.home() / ".claude" / "sessions")
    try:
        for f in sessions_dir.glob("*.json"):
            if f.stem.isdigit() and (common.read_json(f, {}) or {}).get("sessionId") == sid and pid_alive(int(f.stem)):
                return True
    except OSError:
        pass
    try:
        out = subprocess.run(["ps", "-axww", "-o", "pid=,args="], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell: better not to start a second writer
    skip = {int(p) for p in skip_pids or ()}
    for line in (out or "").splitlines():
        pid, _, args = line.strip().partition(" ")
        if sid in args and not (pid.isdigit() and int(pid) in skip):
            return True
    return False


def fresh_offset(path, created):
    """Where to start reading a codex / agy transcript the group has never read: from the start when the file is
    no older than the group (the first turn may already be in it; older lines are dropped by the floor in tail()),
    else at its end."""
    try:
        st = os.stat(path)
    except (OSError, TypeError):
        return 0  # it appears with the first prompt: all of it is new
    born = getattr(st, "st_birthtime", None) or st.st_ctime
    return 0 if created and born >= created - 60 else None


def transcript_state(path, tail_bytes=512 * 1024, kind="claude"):
    """(state, model, effort) from the end of a local transcript. state: "interrupted" (a turn started and never
    finished), "idle", "exited" (an /exit recorded as a command; Claude Code 2.1.330 does not always record it), or
    None (unreadable)."""
    if not path or str(path).startswith("remote:"):
        return None, None, None
    if kind not in (None, "claude"):
        try:
            with open(path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - tail_bytes))
                raw = f.read().decode("utf-8", "replace").splitlines()[1 if size > tail_bytes else 0:]
        except OSError:
            return None, None, None
        return remote_agent.kind_state(kind, raw)
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - tail_bytes))
            raw = f.read().decode("utf-8", "replace").splitlines()[1 if size > tail_bytes else 0:]
    except OSError:
        return None, None, None
    state, model, effort = "idle", None, None
    for line in raw:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        msg = e.get("message") if isinstance(e, dict) else None
        if e.get("type") == "assistant" and isinstance(msg, dict) and isinstance(msg.get("model"), str) \
                and not msg["model"].startswith("<"):
            model, effort = msg["model"], e.get("effort") or effort
        if e.get("type") == "assistant" and state != "exited":
            state = "interrupted"  # working on a turn until its turn_duration (also when the window starts mid-turn)
        elif e.get("type") == "system" and e.get("subtype") == "turn_duration":
            state = "idle"
        elif e.get("type") == "user" and isinstance(msg, dict) and not e.get("isMeta"):
            content = msg.get("content")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else \
                [b for b in (content or []) if isinstance(b, dict)]
            if any(b.get("type") == "tool_result" for b in blocks):
                state = "interrupted"  # inside a turn
                continue
            text = "".join(str(b.get("text") or "") for b in blocks if b.get("type") == "text").strip()
            if "<command-name>/exit</command-name>" in text:
                state = "exited"
            elif text.startswith("[Request interrupted"):
                state = "idle"  # Esc: that turn is over
            elif text and not text.startswith(("<local-command", "<command-name>", "<command-message>")):
                state = "interrupted"  # a prompt: the turn is open until its turn_duration
    return state, model, effort


def restart_what(when, reason) -> str:
    """「Mac 在 11-26 09:00 重启过」 or 「本机 herdr 服务在 09:00 重启过」 for the group and DM texts."""
    if reason == "herdr":
        return f"本机 herdr 服务在 {time.strftime('%H:%M', time.localtime(when))} 重启过"
    return f"Mac 在 {time.strftime('%m-%d %H:%M', time.localtime(when))} 重启过"


CLAUDE_PERMISSION_MODES = frozenset({
    "default", "acceptEdits", "auto", "plan", "dontAsk", "bypassPermissions", "manual",
})
CODEX_APPROVAL_POLICIES = frozenset({"untrusted", "on-failure", "on-request", "never"})
CODEX_SANDBOX_MODES = frozenset({"read-only", "workspace-write", "danger-full-access"})
AGY_EXECUTION_MODES = frozenset({"accept-edits", "auto", "plan"})
_SAFE_SID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_SAFE_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _has_ctrl(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _manual_resume_command(kind: str, cwd: str, sid: str) -> str:
    """Bypass-free shell command for manual terminal recovery."""
    safe_kind = kind if kind in remote_agent.AGENT_KINDS else "claude"
    safe_sid = sid if isinstance(sid, str) and _SAFE_SID_RE.fullmatch(sid) else "<session-id>"
    safe_cwd = shlex.quote(str(cwd or ""))
    return f"cd {safe_cwd} && {remote_agent.kind_resume_command(safe_kind, safe_sid, bypass=False)}"


def _next_flag_val(argv, idx, eq, eq_val):
    if eq:
        return eq_val, idx + 1
    if idx + 1 >= len(argv):
        return None, idx + 1
    return argv[idx + 1], idx + 2


def _check_safe_kept_value(val: str) -> Optional[str]:
    if not isinstance(val, str) or not val or _has_ctrl(val):
        return "invalid_arg_value"
    if "[已隐藏]" in val:
        return "redacted_argv"
    if common.redact(val) != val:
        return "secret_in_argv"
    return None


def _take_kept_flag_val(argv, idx, eq, eq_val):
    val, nxt = _next_flag_val(argv, idx, eq, eq_val)
    if val is None or val.startswith("-"):
        return None, nxt, "missing_flag_value"
    bad = _check_safe_kept_value(val)
    if bad:
        return None, nxt, bad
    return val, nxt, None


def sanitize_start_argv(kind: str, argv):
    """Strict automatic-resume parser and normalizer.
    Returns (canonical_argv, perm_info, refusal_reason).
    On any unsupported/restricting flag, missing value, conflict, control char, redacted placeholder, or
    secret-bearing kept argument, returns (None, None, reason_code) with no executable argv."""
    if kind not in remote_agent.AGENT_KINDS:
        return None, None, "unsupported_kind"
    if not isinstance(argv, (list, tuple)) or not argv or len(argv) > 64:
        return None, None, "malformed_argv"
    tokens = list(argv)
    for tok in tokens:
        if not isinstance(tok, str) or not tok or _has_ctrl(tok):
            return None, None, "control_char_in_argv"
        if len(tok.encode("utf-8", "replace")) > 4096:
            return None, None, "oversized_argv_token"
        if "[已隐藏]" in tok:
            return None, None, "redacted_argv"

    if kind == "claude":
        name = None
        model = None
        effort = None
        skip_perm = False
        allow_skip = False
        perm_mode = None
        pos_count = 0
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            flag, eq, eq_val = tok.partition("=")
            if flag in ("--resume", "-r"):
                if eq:
                    i += 1
                elif i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                    i += 2
                else:
                    i += 1
            elif flag in ("--session-id",):
                val, nxt = _next_flag_val(tokens, i, eq, eq_val)
                if val is None or val.startswith("-"):
                    return None, None, "missing_flag_value"
                i = nxt
            elif flag in ("--fork-session", "--continue", "-c"):
                if eq:
                    return None, None, f"unsupported_flag:{flag}"
                i += 1
            elif flag in ("-n", "--name"):
                if name is not None:
                    return None, None, "duplicate_flag:-n"
                val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
                if bad:
                    return None, None, bad
                if not _SAFE_SESSION_NAME_RE.fullmatch(val):
                    return None, None, "invalid_session_name"
                name = val
                i = nxt
            elif flag == "--model":
                if model is not None:
                    return None, None, "duplicate_flag:--model"
                val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
                if bad:
                    return None, None, bad
                resolved = remote_agent.resolve_model(val)
                if not resolved:
                    return None, None, "invalid_model"
                model = resolved
                i = nxt
            elif flag == "--effort":
                if effort is not None:
                    return None, None, "duplicate_flag:--effort"
                val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
                if bad:
                    return None, None, bad
                if val not in remote_agent.EFFORTS:
                    return None, None, "invalid_effort"
                effort = val
                i = nxt
            elif flag == "--dangerously-skip-permissions":
                if eq or skip_perm:
                    return None, None, "duplicate_flag:--dangerously-skip-permissions"
                skip_perm = True
                i += 1
            elif flag == "--allow-dangerously-skip-permissions":
                if eq or allow_skip:
                    return None, None, "duplicate_flag:--allow-dangerously-skip-permissions"
                allow_skip = True
                i += 1
            elif flag == "--permission-mode":
                if perm_mode is not None:
                    return None, None, "duplicate_flag:--permission-mode"
                val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
                if bad:
                    return None, None, bad
                if val not in CLAUDE_PERMISSION_MODES:
                    return None, None, "invalid_permission_mode"
                perm_mode = val
                i = nxt
            elif tok.startswith("-"):
                return None, None, f"unsupported_flag:{flag}"
            else:
                pos_count += 1
                if pos_count > 1:
                    return None, None, "ambiguous_positional"
                i += 1  # drop initial prompt
        if skip_perm and perm_mode is not None and perm_mode != "bypassPermissions":
            return None, None, "conflicting_permission_flags"
        perm_args = []
        if skip_perm:
            perm_args.append("--dangerously-skip-permissions")
        if allow_skip:
            perm_args.append("--allow-dangerously-skip-permissions")
        if perm_mode is not None:
            perm_args.extend(["--permission-mode", perm_mode])
        # Note: --allow-dangerously-skip-permissions alone is NOT bypass and does NOT establish explicit bypass policy.
        explicit = bool(skip_perm or perm_mode is not None)
        canon = ["claude"]
        if name:
            canon.extend(["-n", name])
        canon.extend(perm_args)
        if model:
            canon.extend(["--model", model])
        if effort:
            canon.extend(["--effort", effort])
        return canon, {
            "policy": "explicit" if explicit else "default",
            "explicit": explicit,
            "perm_args": perm_args,
            "name": name,
            "model": model,
            "effort": effort,
        }, None

    if kind == "codex":
        model = None
        effort = None
        quiet = False
        bypass = False
        full_auto = False
        approval = None
        sandbox = None
        saw_resume = False
        pos_count = 0
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            flag, eq, eq_val = tok.partition("=")
            if tok == "resume" and not saw_resume:
                saw_resume = True
                if i + 1 < len(tokens) and remote_agent._SID.fullmatch(tokens[i + 1]):
                    i += 2
                else:
                    i += 1
            elif flag in ("--last", "--all"):
                if eq:
                    return None, None, f"unsupported_flag:{flag}"
                i += 1
            elif flag in ("-m", "--model"):
                if model is not None:
                    return None, None, "duplicate_flag:--model"
                val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
                if bad:
                    return None, None, bad
                resolved = remote_agent.kind_resolve_model("codex", val)
                if not resolved:
                    return None, None, "invalid_model"
                model = resolved
                i = nxt
            elif flag in ("-c", "--config"):
                val, nxt = _next_flag_val(tokens, i, eq, eq_val)
                if val is None:
                    return None, None, "missing_flag_value"
                bad = _check_safe_kept_value(val)
                if bad:
                    return None, None, bad
                if val == "check_for_update_on_startup=false":
                    quiet = True
                    i = nxt
                else:
                    m_eff = re.fullmatch(r'model_reasoning_effort=["\']?([a-z]+)["\']?', val.strip())
                    if m_eff and effort is None and m_eff.group(1) in remote_agent.CODEX_EFFORTS:
                        effort = m_eff.group(1)
                        i = nxt
                    else:
                        return None, None, "unsupported_flag:-c"
            elif flag in ("--dangerously-bypass-approvals-and-sandbox", "--yolo"):
                if eq or bypass:
                    return None, None, f"duplicate_flag:{flag}"
                bypass = True
                i += 1
            elif flag == "--full-auto":
                if eq or full_auto:
                    return None, None, "duplicate_flag:--full-auto"
                full_auto = True
                i += 1
            elif flag in ("-a", "--ask-for-approval"):
                if approval is not None:
                    return None, None, "duplicate_flag:--ask-for-approval"
                val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
                if bad:
                    return None, None, bad
                if val not in CODEX_APPROVAL_POLICIES:
                    return None, None, "invalid_approval_policy"
                approval = val
                i = nxt
            elif flag in ("-s", "--sandbox"):
                if sandbox is not None:
                    return None, None, "duplicate_flag:--sandbox"
                val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
                if bad:
                    return None, None, bad
                if val not in CODEX_SANDBOX_MODES:
                    return None, None, "invalid_sandbox_mode"
                sandbox = val
                i = nxt
            elif tok.startswith("-"):
                return None, None, f"unsupported_flag:{flag}"
            else:
                pos_count += 1
                if pos_count > 1:
                    return None, None, "ambiguous_positional"
                i += 1
        if (approval is None) != (sandbox is None):
            return None, None, "incomplete_codex_permissions"
        modes_selected = int(bypass) + int(full_auto) + int(approval is not None)
        if modes_selected > 1:
            return None, None, "conflicting_permission_flags"
        perm_args = []
        if bypass:
            perm_args.append("--dangerously-bypass-approvals-and-sandbox")
        elif full_auto:
            perm_args.append("--full-auto")
        elif approval is not None:
            perm_args.extend(["-a", approval, "-s", sandbox])
        explicit = modes_selected == 1
        canon = ["codex"] + perm_args
        if model:
            canon.extend(["-m", model])
        if effort:
            canon.extend(["-c", f'model_reasoning_effort="{effort}"'])
        if quiet:
            canon.extend(["-c", "check_for_update_on_startup=false"])
        return canon, {
            "policy": "explicit" if explicit else "default",
            "explicit": explicit,
            "perm_args": perm_args,
            "name": None,
            "model": model,
            "effort": effort,
            "quiet": quiet,
        }, None

    # kind == "agy"
    model = None
    effort = None
    bypass = False
    mode = None
    sandbox = False
    pos_count = 0
    i = 1
    while i < len(tokens):
        tok = tokens[i]
        flag, eq, eq_val = tok.partition("=")
        if flag in ("--conversation", "--resume", "-r"):
            val, nxt = _next_flag_val(tokens, i, eq, eq_val)
            if val is None or val.startswith("-"):
                return None, None, "missing_flag_value"
            i = nxt
        elif flag in ("-c", "--continue"):
            if eq:
                return None, None, f"unsupported_flag:{flag}"
            i += 1
        elif flag == "--model":
            if model is not None:
                return None, None, "duplicate_flag:--model"
            val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
            if bad:
                return None, None, bad
            resolved = remote_agent.kind_resolve_model("agy", val)
            if not resolved:
                return None, None, "invalid_model"
            model = resolved
            i = nxt
        elif flag == "--effort":
            if effort is not None:
                return None, None, "duplicate_flag:--effort"
            val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
            if bad:
                return None, None, bad
            effort = val
            i = nxt
        elif flag == "--dangerously-skip-permissions":
            if eq or bypass:
                return None, None, "duplicate_flag:--dangerously-skip-permissions"
            bypass = True
            i += 1
        elif flag == "--mode":
            if mode is not None:
                return None, None, "duplicate_flag:--mode"
            val, nxt, bad = _take_kept_flag_val(tokens, i, eq, eq_val)
            if bad:
                return None, None, bad
            if val not in AGY_EXECUTION_MODES:
                return None, None, "invalid_mode"
            mode = val
            i = nxt
        elif flag == "--sandbox":
            if eq or sandbox:
                return None, None, "duplicate_flag:--sandbox"
            sandbox = True
            i += 1
        elif tok.startswith("-"):
            return None, None, f"unsupported_flag:{flag}"
        else:
            pos_count += 1
            if pos_count > 1:
                return None, None, "ambiguous_positional"
            i += 1
    if effort is not None and effort not in remote_agent.kind_efforts("agy", model):
        return None, None, "invalid_effort"
    if bypass and (mode is not None or sandbox):
        return None, None, "conflicting_permission_flags"
    perm_args = []
    if bypass:
        perm_args.append("--dangerously-skip-permissions")
    if mode is not None:
        perm_args.extend(["--mode", mode])
    if sandbox:
        perm_args.append("--sandbox")
    explicit = bool(bypass or mode is not None or sandbox)
    canon = ["agy"] + perm_args
    if model:
        canon.extend(["--model", model])
    if effort:
        canon.extend(["--effort", effort])
    return canon, {
        "policy": "explicit" if explicit else "default",
        "explicit": explicit,
        "perm_args": perm_args,
        "name": None,
        "model": model,
        "effort": effort,
    }, None


def _provenance_matches(prov, kind: str, perm_info: dict, sid: Optional[str] = None) -> bool:
    if not isinstance(prov, dict):
        return False
    if (prov.get("version") != 1 or prov.get("source") != "observed_argv"
            or prov.get("kind") != kind or prov.get("complete") is not True):
        return False
    if prov.get("perm_args") != perm_info["perm_args"]:
        return False
    if prov.get("policy") not in ("default", "explicit") or prov.get("policy") != perm_info["policy"]:
        return False
    psid = prov.get("session_id")
    if sid and isinstance(psid, str) and psid and psid != sid:
        return False
    return True


def resume_args(g, sid, model=None, effort=None, *, fallback_model=None, fallback_effort=None):
    """Conservative automatic-resume argument builder.
    Returns (args_list, []) ONLY when complete validated permission evidence exists, or (None, [reason_code])
    to refuse automatic resume without ever silently escalating to bypass.
    Explicit `model`/`effort` strictly override recorded start flags (refusing invalid values);
    `fallback_model`/`fallback_effort` only fill in when start_argv omitted them and never refuse."""
    if not isinstance(g, dict):
        return None, ["invalid_group"]
    kind = g.get("kind") or "claude"
    if kind not in remote_agent.AGENT_KINDS:
        return None, ["unsupported_kind"]
    if not isinstance(sid, str) or not _SAFE_SID_RE.fullmatch(sid):
        return None, ["invalid_session_id"]

    raw_argv = g.get("start_argv")
    if not raw_argv:
        refused = g.get("start_argv_refused")
        return None, [str(refused) if isinstance(refused, str) and refused else "missing_permission_provenance"]

    _, perm_info, refusal = sanitize_start_argv(kind, raw_argv)
    if refusal:
        return None, [refusal]

    prov = g.get("permission_provenance")
    if prov is not None:
        if not _provenance_matches(prov, kind, perm_info, sid=sid):
            return None, ["conflicting_permission_provenance"]
    elif not perm_info["explicit"]:
        # Legacy start_argv without observed provenance and without explicit permission flags: refuse.
        return None, ["missing_permission_provenance"]

    eff_model = perm_info["model"]
    if model is not None:
        resolved = remote_agent.resolve_model(model) if kind == "claude" else remote_agent.kind_resolve_model(kind, model)
        if not resolved:
            return None, ["invalid_model"]
        eff_model = resolved
    elif not eff_model:
        for cand_raw in (fallback_model, g.get("model_seen")):
            if not cand_raw:
                continue
            cand = (remote_agent.resolve_model(cand_raw) if kind == "claude"
                    else remote_agent.kind_resolve_model(kind, cand_raw))
            if cand:
                eff_model = cand
                break

    eff_effort = perm_info["effort"]
    valid_efforts = remote_agent.EFFORTS if kind == "claude" else remote_agent.kind_efforts(kind, eff_model)
    if effort is not None:
        if effort not in valid_efforts:
            return None, ["invalid_effort"]
        eff_effort = effort
    elif not eff_effort:
        for cand_eff in (fallback_effort, g.get("effort_seen")):
            if cand_eff in valid_efforts:
                eff_effort = cand_eff
                break

    if kind == "claude":
        out = []
        if perm_info["name"]:
            out.extend(["-n", perm_info["name"]])
        out.extend(perm_info["perm_args"])
        out.extend(["--resume", sid])
        if eff_model:
            out.extend(["--model", eff_model])
        if eff_effort:
            out.extend(["--effort", eff_effort])
        return out, []

    if kind == "codex":
        out = ["resume", sid] + list(perm_info["perm_args"]) + list(remote_agent.CODEX_QUIET)
        out.extend(remote_agent.kind_effort_args("codex", eff_model, eff_effort))
        return out, []

    # kind == "agy"
    out = list(perm_info["perm_args"]) + [f"--conversation={sid}"]
    out.extend(remote_agent.kind_effort_args("agy", eff_model, eff_effort))
    return out, []


def pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError):
        return True


def common_net_ok() -> bool:
    import netcheck
    return netcheck.api_reachable()
