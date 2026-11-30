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
import hashlib
import inspect
import json
import os
import re
import shlex
import socket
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


class GroupManager:
    def __init__(self, adapter, *, owner: str = common.USER_OPEN_ID, bot_name: str = "",
                 send: Callable = common.send, api: Callable = common.api, lark: Callable = common.lark,
                 clock: Callable = time.time, sleep: Callable = time.sleep, transcribe: Optional[Callable] = None,
                 store: Path = STORE, asks_dir: Path = ASKS, registry_path: Path = None,
                 session_file: Callable = transcript.session_file, projects_root: Path = transcript.PROJECTS,
                 log: Callable = common.log, images: Callable = None, send_card: Callable = None,
                 patch_card: Callable = None, commit_writer: Optional[Callable] = None, defer_load: bool = False):
        self.adapter, self.owner, self.bot_name = adapter, owner, bot_name
        self.send, self.api, self.lark, self.clock, self.sleep = send, api, lark, clock, sleep
        self.transcribe, self.store, self.asks_dir = transcribe, Path(store), Path(asks_dir)
        self.registry_path, self.session_file, self.projects_root, self.log = (
            Path(registry_path or registry.PATH), session_file, Path(projects_root), log)
        self._commit_writer = commit_writer
        self._bg_lock = threading.Lock()
        self._bg_closed = False
        self._bg_threads = []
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
        self.tails: Dict[str, transcript.Tail] = {}
        self.trackers: Dict[str, transcript.TurnTracker] = {}
        self.members_cache: Dict[str, tuple] = {}
        self.last_create = 0.0
        self.last_sync = 0.0
        self.warned = set()
        migrated = (self._migrate_pending_all() | self._migrate_start_argv_all()) if not defer_load else False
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

    def load_snapshot(self, data: dict):
        """Hydrate full groups.json state in memory (used by server promotion under the shared fence)."""
        with self.lock:
            data = data if isinstance(data, dict) else {}
            groups_val = data.get("groups")
            self.groups = dict(groups_val) if isinstance(groups_val, dict) else {}
            self.bot_open_id = data.get("bot_open_id") or ""
            self.limiter = rules.BotLimiter(clock=self.clock)
            self.limiter.load(data.get("limiter"))
            self.resumed_boot = data.get("resumed_boot")
            self.resumed_herdr = data.get("resumed_herdr")
            self.resume_history = list(data.get("resume_history") or [])
            self._migrate_pending_all()
            self._migrate_start_argv_all()

    def set_owner(self, owner: str):
        with self.lock:
            self.owner = owner
            if self.poster is not None:
                self.poster.owner = owner
        backend = getattr(getattr(self.adapter, "remote", None), "backend", None)
        if backend is not None:
            backend.owner = owner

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

    # ------------------------------------------------------------ persistence
    def save(self):
        with self.lock:
            self._migrate_pending_all()
            self._migrate_start_argv_all()
            for key, tail in self.tails.items():
                if key in self.groups:
                    self.groups[key]["offset"] = tail.offset
                    if getattr(tail, "fgen", None):
                        self.groups[key]["fgen"] = tail.fgen
            payload = {"groups": self.groups, "bot_open_id": self.bot_open_id,
                       "limiter": self.limiter.state(), "resumed_boot": self.resumed_boot,
                       "resumed_herdr": self.resumed_herdr, "resume_history": self.resume_history}
            if self._commit_writer is not None:
                self._commit_writer(self.store, payload)
            else:
                common.write_json(self.store, payload)

    def active(self):
        return {k: g for k, g in self.groups.items() if g.get("status") == "active" and g.get("chat_id")}

    def by_chat(self, chat_id: str):
        for key, g in self.groups.items():
            if g.get("chat_id") == chat_id and g.get("status") in ("active", "paused"):
                return key, g
        return None, None

    def by_name(self, name: str):
        hits = [(k, g) for k, g in self.groups.items() if g.get("status") != "closed"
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
                if (pane, exc.code) not in self.warned:
                    self.warned.add((pane, exc.code))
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
                self.last_sync = min(self.last_sync, self.clock() - SYNC_EVERY + 5)  # re-check soon
            cwd = info.get("cwd") or ""
            name = info.get("name") or agent.get("name") or (f"{kind}-{sid[:8]}" if sid and kind != "claude"
                                                             else f"claude-{sid[:6]}" if sid else "")
            if not name:
                if (pane, "unnamed") not in self.warned:  # a codex / agy without a name or a session yet: wait
                    self.warned.add((pane, "unnamed"))
                    self.log(f"skip pane {pane}: {kind} has no name and no session yet")
                continue
            key = f"{binding.workspace_id}/{name}"
            if kind == "claude":
                path = agent.get("transcript") or (str(transcript.transcript_path(cwd, sid, self.projects_root))
                                                   if cwd and sid else "")
            else:
                path = agent.get("transcript") or info.get("transcript") or ""
                if not path:  # codex / agy write it from the first prompt on: look again soon, not in a minute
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
        if not force and now - self.last_sync < SYNC_EVERY:
            return
        self.last_sync = now
        # Read before discover(): if herdr restarts in between, this sync sees the old server and the next one the
        # new fingerprint, so no restart is recorded without its sessions being looked at.
        fingerprint = getattr(self.adapter, "server_fingerprint", None)
        fp = fingerprint() if fingerprint else None
        try:
            found = self.discover()
        except AdapterError as exc:
            self.log(f"sync failed: {exc.code}")
            self._herdr_failed(now, exc.code)
            return
        self._herdr_back(now)
        seen = set()
        names = {}
        for key, rec, _ in found:
            names.setdefault(rec["name"], []).append(key)
        with self.lock:
            for key, rec, binding in found:
                seen.add(key)
                g = self.groups.get(key)
                reopened = None
                if g and g.get("status") == "closed":
                    reopened = int(g.get("closed") or now)
                    g = None  # reopened after its group was dissolved: start a fresh group
                if g is None and rec["session_id"]:
                    old = next((k for k, v in self.groups.items() if k != key and v.get("status") == "active"
                                and v.get("session_id") == rec["session_id"]), None)
                    if old:  # same session, new name (/rename): keep its group instead of orphaning it
                        g = self._renamed(old, key, rec)
                if g is None:
                    if not registry.find(rec["name"], rec["workspace_id"], self.registry_path):
                        if rec.get("kind", "claude") == "claude" or rec.get("remote"):
                            continue  # allowlisted workspace AND registered, or no group
                        # codex / agy in an allowlisted workspace register themselves and get a group
                        registry.upsert(rec["name"], rec["cwd"], os.path.basename((rec["cwd"] or "").rstrip("/"))
                                        or f"{rec['kind']} 会话", path=self.registry_path)
                        self.log(f"{key}: {rec['kind']} session registered automatically")
                    if len(names[rec["name"]]) > 1 and not registry.find(f"{rec['workspace_id']}/{rec['name']}",
                                                                         "", self.registry_path):
                        self.log(f"ambiguous session name {rec['name']} in {names[rec['name']]}; not grouping")
                        continue
                    g = dict(rec, status="pending", created=int(now))
                    if reopened:
                        g["reopened"] = reopened  # a new chat: the dissolved one's creation uuid is not reused
                    self.groups[key] = g
                self._rebind(key, g, rec, binding)
                if g.get("status") == "pending" and now - self.last_create >= 30:
                    self._create_group(key, g)
            self._resume_after_restart(seen, now, fp)
            if self.up_note:
                self.send(self.up_note, user_id=self.owner)
                self.up_note = None
            unknown = getattr(self.adapter, "unknown_hosts", lambda: set())()
            for key, g in list(self.groups.items()):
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
                    self._post(g, "⚠️ 找不到这个会话了（终端关了或进程退出）。30 分钟内它回来会自动接上，否则解散这个群。", level=levels.ACTION)
                if now - g["missing_since"] > MISSING_GRACE:
                    self.finalize(key, "会话消失超过 30 分钟")
            self.save()

    def _renamed(self, old_key, key, rec):
        g = self.groups.pop(old_key)
        old_name, new_name = g.get("name") or old_key.split("/", 1)[-1], rec["name"]
        for table in (self.tails, self.trackers, self.bindings):
            if old_key in table:
                table[key] = table.pop(old_key)
        self.groups[key] = g
        g["name"] = new_name
        line = registry.find(old_name, g.get("workspace_id") or "", self.registry_path) or {}
        suffix = (g.get("group_name") or "").split(" · ", 1)[1] if " · " in (g.get("group_name") or "") else ""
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
            g["group_name"] = name
        self.log(f"{old_key} renamed to {key}; group kept" + ("" if ok else f" (group name not changed: {err})"))
        self._post(g, f"会话改名为 {new_name}，这个群继续使用。", level=levels.RECORD)
        return g

    def _rebind(self, key, g, rec, binding):
        changed_session = g.get("session_id") and rec["session_id"] and g["session_id"] != rec["session_id"]
        if g.get("missing_told") and g.get("status") == "active":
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
            raw_argv = argv_of(rec["pid"])  # kept sanitized so after a Mac restart it starts safely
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
                self._post(g, "✅ 这个会话已经不在裸 ssh 窗口里了（搬进了 herdr 或 tmux），群照常用；要派活请发 /input on。",
                           level=levels.RECORD)
            g.pop("bare_told", None)
            g.pop("restarting", None)
        g["bare"] = bool(rec.get("bare"))
        self.bindings[key] = binding
        if changed_session or not g.get("transcript") or key not in self.tails:
            if changed_session:
                self.log(f"{key}: session id changed (/clear?), following new transcript")
            g["session_id"], g["cwd"], g["transcript"] = rec["session_id"], rec["cwd"], rec["transcript"]
            if g["transcript"]:
                offset = None if changed_session else g.get("offset")
                if g["transcript"].startswith("remote:"):
                    fgen = None if changed_session else g.get("fgen")
                    self.tails[key] = self.adapter.open_tail(g, offset, fgen if offset is not None else None)
                else:
                    if offset is None and g.get("kind") in ("codex", "agy"):
                        offset = fresh_offset(g["transcript"], g.get("created"))
                    self.tails[key] = transcript.Tail(Path(g["transcript"]), offset)
                self.trackers[key] = transcript.tracker_for(g.get("kind"))

    def _create_group(self, key, g):
        self.last_create = self.clock()
        title = g.get("title") or registry.task_of((registry.find(g["name"], g["workspace_id"], self.registry_path)
                                                     or {}).get("doing") or "")
        shown = f"{g['workspace_id']}/{g['name']}" if g.get("remote") else g["name"]
        kind = g.get("kind") or "claude"
        if kind != "claude":
            shown += f"（{kind}）"  # the group name says which agent it is
        name = common.redact(f"{shown} · {title}" if title else shown)
        seed = uuid.uuid5(uuid.NAMESPACE_URL, f"lark-cc-bridge:{key}:{g.get('session_id')}"
                          + (f":{g['reopened']}" if g.get("reopened") else "")).hex
        ok, data, err = self.api("POST", "/open-apis/im/v1/chats",
                                 params={"uuid": seed[:50], "set_bot_manager": True, "user_id_type": "open_id"},
                                 data={"name": name[:60], "owner_id": self.owner, "user_id_list": [self.owner],
                                       "chat_mode": "group", "chat_type": "private",
                                       "description": f"{KIND_LABEL.get(kind, kind)} 会话 {g['name']}"[:100]})
        if not ok or not (data or {}).get("chat_id"):
            self.log(f"create group for {key} failed: {err}")
            return
        g.update(chat_id=data["chat_id"], status="active", group_name=name[:60])
        self.log(f"group {data['chat_id']} for {key}")
        if self.style:
            self.style.on_created(key, g)  # agent icon as avatar, kind and place tags; background, best-effort
        self._post(g, self._help(g))
        self._learn_bot_id(g["chat_id"])
        self._bare_notice(g)

    def _bare_notice(self, g):
        """Once per group: a remote session in a bare ssh window gets the red warning and the way to move it."""
        if not g.get("bare") or g.get("bare_told") or not g.get("chat_id"):
            return
        g["bare_told"] = int(self.clock())
        kind = g.get("kind") or "claude"
        sid = g.get("session_id") or "会话号"
        self._post(g, BARE_WARNING.format(host=g.get("workspace_id"), cwd=g.get("cwd") or "~", sid=sid,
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
        if self.bot_open_id:
            return
        ok, payload, _ = self.lark(["im", "+chat-members-list", "--as", "bot", "--chat-id", chat_id,
                                    "--member-types", "bot"])
        bots = (((payload or {}).get("data") or {}).get("bots")) or []
        ids = [b.get("member_id") or b.get("open_id") or b.get("bot_id") for b in bots if isinstance(b, dict)]
        ids = [i for i in ids if isinstance(i, str) and i.startswith("ou_")]
        if ok and len(ids) == 1:
            self.bot_open_id = ids[0]

    def humans(self, chat_id) -> tuple:
        """(count, {open_id: name}) for users in the group, cached 5 min."""
        hit = self.members_cache.get(chat_id)
        if hit and self.clock() - hit[0] < 300:
            return hit[1], hit[2]
        ok, payload, _ = self.lark(["im", "+chat-members-list", "--as", "bot", "--chat-id", chat_id,
                                    "--member-types", "user"])
        users = (((payload or {}).get("data") or {}).get("users")) or []
        names = {u.get("member_id"): u.get("name") for u in users if isinstance(u, dict)}
        count = len(names) if ok else 1
        self.members_cache[chat_id] = (self.clock(), count, names)
        return count, names

    # ------------------------------------------------------------ posting
    def _post(self, g, text, mention=None, level=None, note="", full=None, summary=None):
        """level: levels.ACTION / RESULT / RECORD; None is a plain reply to what the user just sent (levels.py)."""
        if not g.get("chat_id"):
            return []
        if self._is_test(g) and level == levels.ACTION:
            level, mention = levels.RECORD, None  # a test session: never "要你处理", never @ the user
        session = (g.get("group_name") or g.get("name") or "").split(" · ")[0]
        return self.poster.post(g["chat_id"], level or levels.REPLY, text, session=session, mention=mention,
                                note=note, full=full, summary=summary)

    @staticmethod
    def _is_test(g) -> bool:
        """Sessions in the test folders testdirs.py makes (/tmp/lark-bridge-tests-<uid>/, here or on a host)."""
        return bool(g.get("cwd")) and testdirs.is_test_path(g["cwd"], bool(g.get("remote")))

    def _react(self, message_id, emoji="OK"):
        if message_id:
            self.api("POST", f"/open-apis/im/v1/messages/{message_id}/reactions",
                     data={"reaction_type": {"emoji_type": emoji}})

    def screen(self, key, lines=45) -> str:
        binding = self.bindings.get(key)
        if not binding:
            raise AdapterError("not_bound")
        return common.redact(self.adapter.read(binding, lines))

    def _is_owner_event(self, ev: dict) -> bool:
        return ev.get("sender_type") == "user" and ev.get("sender_id") == self.owner

    def _handle_decision(self, g: dict, d: rules.Decision, ev: dict, caught_up: str = "", *,
                         blocked: bool = False) -> Optional[str]:
        """Centralized authorization, catch-up replay and remote-input gate for group events."""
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

    def _send_keys(self, key, g, binding, keys, *, owner: bool, require_blocked: bool = False,
                   allow_system: bool = False):
        """Execution-boundary gate for terminal keystrokes."""
        if not allow_system and not owner:
            raise AdapterError("owner_required")
        if self.bindings.get(key) is not binding:
            raise AdapterError("agent_identity_changed")
        if g.get("remote") and not allow_system and not input_open(g):
            raise AdapterError("remote_read_only")
        if require_blocked and self.adapter.status(binding) != "blocked":
            raise AdapterError("not_in_menu")
        if require_blocked:
            return _call_opt(self.adapter.send_keys, binding, keys, human=True, require_blocked=True)
        return self.adapter.send_keys(binding, keys, human=True)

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
        key, g = self.by_chat(ev.get("chat_id"))
        if not g:
            return False
        if g.get("status") != "active":
            return True
        if ev.get("sender_id") != self.bot_open_id:
            self.poster.reset(g["chat_id"])  # someone spoke: the next record line starts a new card
        humans, names = self.humans(g["chat_id"])
        is_owner = self._is_owner_event(ev)
        d = rules.decide(ev, owner=self.owner, bot_open_id=self.bot_open_id, bot_name=self.bot_name,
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
        binding = self.bindings.get(key)
        files = None  # pictures going to a remote host with this task
        try:
            if d.kind == "voice":
                if not is_owner:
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
                return self._command(key, g, binding, d, ev, prefix, caught_up=caught_up) or True
            if not binding and g.get("restarting") and self.clock() - g["restarting"] < RESTART_GRACE:
                self._post(g, prefix + self._wait_text(g, "会话正在重开（切换模型或推理强度），这条没有打进去，过十几秒再发。"))
                return True
            if not binding:  # e.g. the session just left a startup dialog and got its real id: look again now
                self.sync(force=True)
                binding = self.bindings.get(key)
            if not binding:
                self._post(g, prefix + self._wait_text(g, "会话暂时没有绑定到终端（可能刚换了 pane），稍后再发。"))
                return True
            status = self.adapter.status(binding)
            if d.kind == "keys" and d.command == "choose":
                if status != "blocked":
                    d = rules.Decision("task", text=d.text or d.keys[0], human=d.human, owner=is_owner,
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
                    self._choose(key, g, binding, d.keys[0], d, ev, prefix, caught_up=caught_up)
                    return True
            if d.kind == "keys":
                if not is_owner or caught_up:
                    self._post(g, prefix + ("按键操作只有群主本人能用。" if not is_owner else "补收消息不执行按键操作。"))
                    return True
                self._send_keys(key, g, binding, d.keys, owner=is_owner)
                self._menu_answered(g)
                self._react(ev.get("message_id"))
                return True
            if d.kind == "type":
                self._type_in_menu(key, g, binding, d, ev, prefix, caught_up=caught_up)
                return True
            # task
            if not d.human:
                verdict = self.limiter.check(g["chat_id"])
                if verdict in ("paused", "disabled"):
                    self.log(f"bot task dropped in {key}: {verdict}")
                    return True
                if verdict == "paused_now":
                    self._post(g, "机器人 10 分钟内派活超过 8 次，暂停 30 分钟。群主发 /bots on 可提前恢复。", level=levels.RECORD)
                    self.send(f"【{g['name']}】群里机器人派活过于频繁，已暂停 30 分钟。", user_id=self.owner)
                    self.save()
                    return True
            if status == "blocked":
                if not is_owner:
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
                    self._choose(key, g, binding, digit, d, ev, prefix, screen=screen, caught_up=caught_up)
                elif labels:
                    listing = "  ".join(f"{i}. {label}" for i, label in enumerate(labels, 1))
                    self._post(g, f"{prefix}它停在选项上，没看懂要选哪一项，这条没有打进去。请回「@机器人 数字」：{listing}")
                else:
                    self._post_menu(key, g, force=True)
                return True
            text = d.text
            if not is_owner:
                who = names.get(ev.get("sender_id")) or ("机器人" if not d.human else "同事")
                text = f"【来自 {who}】{text}"
            if d.human and ev.get("reply_to"):  # a reply quoting a card or message: its text goes along, as reference
                text += "\n\n" + quoted.quote_of(ev["reply_to"], self.api, who="群里", limit=self.QUOTE_LIMIT,
                                                   log=self.log)
            try:
                text, files = self._with_images(g, ev, d, text, prefix)
            except _AttachmentRefused as exc:
                self._post(g, prefix + str(exc))
                return True
            self._deliver(key, g, binding, text, origin="group", mention=d.mention_back,
                          message_id=ev.get("message_id"), busy=(status == "working"), notice=prefix, files=files)
        except AdapterError as exc:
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
                    self.pending_images[g["chat_id"]] = (files, self.clock())  # nothing went out: keep them
                    kept = f"附件还留着，{attachments.GROUP_WAIT // 60} 分钟内下一条 @机器人 会带上。"
                self._post(g, prefix + remote_error_text(exc.code) + kept)
                return True
            self._post(g, prefix + self._wait_text(
                g, f"没有发进去（{exc.code}）。终端里的会话可能变了，我会在下次同步时重新核对。"))
            self.bindings.pop(key, None)
        return True

    def _deliver(self, key, g, binding, text, *, origin, mention=None, message_id=None, busy=False, notice="",
                 label="", files=None, who="群主"):
        try:
            text = remote_agent.sanitize_terminal_text(text, action="prompt")
        except ValueError as exc:
            code = str(exc)
            raise AdapterError("invalid_prompt" if code == "empty_text" else code) from None
        if g.get("status") != "active" or self.bindings.get(key) is not binding:
            raise AdapterError("agent_identity_changed")
        if g.get("remote") and not input_open(g):
            raise AdapterError("remote_read_only")
        tail = self.tails.get(key)
        start = tail.offset if tail else None
        # files: local pictures for a remote host (they travel with the prompt); local sessions get paths in the text
        result = self.adapter.prompt(binding, text, files=files, who=who) if files else self.adapter.prompt(binding, text)
        full_h, probe_h = remote_agent.prompt_digests(text)
        if isinstance(result, dict):
            if isinstance(result.get("prompt_full_sha256"), str) and len(result["prompt_full_sha256"]) == 64:
                full_h = result["prompt_full_sha256"]
            if isinstance(result.get("probe_sha256"), str) and len(result["probe_sha256"]) == 64:
                probe_h = result["probe_sha256"]
        g.setdefault("pending", []).append({
            "prompt_full_sha256": full_h,
            "probe_sha256": probe_h,
            "preview": _first_line(" ".join(common.redact(text).split()), 50),
            "origin": origin,
            "mention": mention,
            "label": label,
            "at": int(self.clock()),
        })
        g["pending"] = g["pending"][-20:]
        self.save()
        if busy:
            self._post(g, notice + "会话正忙，这条会插进当前这一轮。")
        if g.get("remote"):  # the remote agent already looked for it in the transcript (8 s)
            if isinstance(result, dict) and result.get("delivered"):
                if message_id:
                    self._react(message_id)
            else:
                self._post(g, "⚠️ 已经打进去并按了回车，但 8 秒内没在会话记录里看到这条。发 /screen 看一下再决定，"
                              "别急着重发。")
            return
        if g.get("transcript") and start is not None:
            self._spawn_bg(lambda: self._confirm(g, Path(g["transcript"]), start, text, message_id))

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

    def _type_in_menu(self, key, g, binding, d, ev, prefix="", caught_up=""):
        is_owner = self._is_owner_event(ev)
        if not is_owner or caught_up:
            raise AdapterError("owner_required")
        try:
            text = remote_agent.sanitize_terminal_text(d.text, action="type")
        except ValueError as exc:
            code = str(exc)
            raise AdapterError("invalid_prompt" if code == "empty_text" else code) from None
        if self.bindings.get(key) is not binding:
            raise AdapterError("agent_identity_changed")
        if self.adapter.status(binding) != "blocked":
            raise AdapterError("not_in_menu")
        screen = self.adapter.read(binding, 45)
        m = re.search(r"(\d)[.)]\s*Type something", screen)
        if m:
            self._send_keys(key, g, binding, [m.group(1)], owner=is_owner, require_blocked=True)
            self.sleep(0.6)
            if self.bindings.get(key) is not binding:
                raise AdapterError("delivery_unknown:agent_identity_changed")
            if self.adapter.status(binding) != "blocked":
                raise AdapterError("delivery_unknown:left_menu_before_type")
        self.adapter.type_text(binding, text, human=True)
        self._menu_answered(g)
        self._react(ev.get("message_id"))

    def _command(self, key, g, binding, d, ev, prefix, caught_up=""):
        if not self._is_owner_event(ev):
            self._post(g, prefix + "这个命令只有群主本人能用。")
            return
        if caught_up:
            refusal = rules.catchup_refusal(d, remote=bool(g.get("remote")))
            if refusal:
                self._post(g, prefix + refusal)
                return
        cmd = d.command
        if cmd == "help":
            self._post(g, self._help(g))
            return
        if cmd == "bots":
            self.limiter.set(g["chat_id"], d.arg == "on")
            self.save()
            self._post(g, "已开启机器人派活。" if d.arg == "on" else "已关闭机器人派活。")
            return
        if cmd == "input":
            if not g.get("remote"):
                self._post(g, "/input 只用于远端会话的群。")
                return
            if g.get("bare") and d.arg == "on":
                self._post(g, prefix + BARE_REFUSAL, level=levels.ACTION)
                return
            cancelled_switch = False
            with self.lock:
                g["remote_input"] = d.arg == "on"
                if not g["remote_input"] and g.pop("switch_pending", None) is not None:
                    cancelled_switch = True
                self.save()
            if g["remote_input"]:
                self._post(g, prefix + f"已开放：你（群主）@机器人 的消息会打进 {g.get('workspace_id')} 上的终端。"
                                       "其他人、其他机器人、其他会话派的活仍然不进。/input off 可以关掉。")
            elif cancelled_switch:
                self._post(g, prefix + "已关闭，回到只出不进。之前排队的切换已取消。", mention=self.owner)
            else:
                self._post(g, prefix + "已关闭，回到只出不进。")
            return
        if cmd == "discard":
            if not g.get("remote"):
                self._post(g, "/discard 只用于远端会话的群。")
                return
            if not binding:
                self._post(g, prefix + self._wait_text(g, "会话暂时没有绑定到终端，稍后再试。"))
                return
            try:
                res = self.adapter.clear_draft(binding)
                dropped = common.redact(res.get("dropped") or "")
                self._post(g, prefix + f"已清掉输入框里的草稿：「{dropped}」。现在可以重新发了。")
            except AdapterError as exc:
                reason = exc.code.split(":", 1)[-1]
                self._post(g, prefix + ("输入框是空的，不用清。" if reason == "no_draft" else remote_error_text(exc.code)))
            return
        if cmd in ("model", "effort"):
            self._switch_request(key, g, binding, cmd, d.arg, prefix)
            return
        if cmd == "move-herdr":
            self._move_request(key, g, binding, prefix)
            return
        if cmd == "exit" and not binding and g.get("missing_told"):
            # the session is already gone (the red "找不到这个会话了" was posted): nothing left to stop, so /exit just
            # closes the group now instead of after the 30-minute wait
            self._post(g, prefix + "会话已经不在了，现在解散这个群。")
            self.finalize(key, "群里 /exit（会话已经消失）")
            return
        if not binding:
            self._post(g, prefix + self._wait_text(g, "会话暂时没有绑定到终端，稍后再试。"))
            return
        if cmd in ("status", "screen") and g.get("bare"):
            self._post(g, prefix + f"状态：直接开在 ssh 窗口里（{g.get('workspace_id')}），看不到它的屏幕。"
                       + (f"\n会话号：{g['session_id']}" if g.get("session_id") else "")
                       + "\n回复照样会贴进来；要在群里操作，请按红色提示把它搬到 herdr。")
            return
        if cmd in ("status", "screen"):
            status = self.adapter.status(binding)
            lines = 12 if cmd == "status" else 45
            body = self.screen(key, lines)
            model = f"\n模型：{self._model_now(g)}" if cmd == "status" else ""
            if cmd == "status" and g.get("session_id"):  # what `claude --resume` needs (moving tmux -> herdr, ...)
                model += f"\n会话号：{g['session_id']}"
            self._post(g, f"{prefix}状态：{status}{model}\n```\n{body[-6000:]}\n```")
            return
        if cmd == "exit":
            self.exit(key, g, binding)
            return
        if cmd.startswith("passthrough:"):
            if self.adapter.status(binding) == "blocked":
                self._post_menu(key, g, force=True)
                return
            slash = d.arg if d.arg.startswith("/") else "/" + d.arg
            self._deliver(key, g, binding, slash.strip(), origin="group", mention=ev.get("sender_id"),
                          message_id=ev.get("message_id"))

    # ------------------------------------------------------------ /model and /effort
    def _note_model(self, g, entry, when):
        """Model and effort each turn really ran on (Claude: every assistant entry; codex: turn_context; agy: the
        model id of each planner step, e.g. gemini-4-neon-xhigh)."""
        kind = g.get("kind") or "claude"
        if kind == "claude":
            msg = entry.get("message") if isinstance(entry, dict) else None
            model = msg.get("model") if isinstance(msg, dict) else None
            if entry.get("type") != "assistant" or not isinstance(model, str) or model.startswith("<"):
                return
            effort = entry.get("effort")
        else:
            seen = remote_agent.kind_model_of(kind, entry) if isinstance(entry, dict) else None
            if not seen or not seen[0]:
                return
            model, effort = seen
        g["model_seen"], g["effort_seen"] = model, effort or g.get("effort_seen")
        exp = g.get("switch_expect")
        if exp and (when is None or when >= exp["at"]):
            g.pop("switch_expect", None)
            got = f"{remote_agent.kind_model_label(kind, model)} + {effort or '?'}"
            want = (exp.get("model") in (None, model)) and (exp.get("effort") in (None, effort))
            if want:
                self._post(g, f"✅ 核实：这一轮实际用的是 {got}。", level=levels.RECORD)
            else:
                self._post(g, f"⚠️ 核实：这一轮实际用的是 {got}，和要切的 "
                              f"{self._combo(exp.get('model'), exp.get('effort'), kind)} "
                              "不一样。发 /model 看一下，需要的话再切一次。", level=levels.ACTION)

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

    def _switch_request(self, key, g, binding, cmd, arg, prefix=""):
        arg = (arg or "").strip()
        kind = g.get("kind") or "claude"
        if not arg:
            pending = g.get("switch_pending")
            wait = (f"\n排队中：等它空闲后切到 {self._combo(pending.get('model'), pending.get('effort'), kind)}。"
                    if pending else "")
            self._post(g, f"{prefix}现在：{self._model_now(g)}。{wait}\n{self._switch_options(g)}")
            return
        model, effort = g.get("model_seen"), g.get("effort_seen")
        if g.get("switch_pending"):
            model, effort = g["switch_pending"].get("model") or model, g["switch_pending"].get("effort") or effort
        if cmd == "model":
            model = remote_agent.kind_resolve_model(kind, arg)
            if not model:
                self._post(g, f"{prefix}不认识的模型「{common.redact(arg)[:40]}」。\n{self._switch_options(g)}")
                return
        else:
            allowed = remote_agent.kind_efforts(kind, model)
            if arg.lower() not in allowed:
                self._post(g, f"{prefix}推理强度只能是 {'、'.join(allowed)}，「{common.redact(arg)[:40]}」不行。")
                return
            effort = arg.lower()
        if kind != "claude" and effort and effort not in remote_agent.kind_efforts(kind, model):
            self._post(g, f"{prefix}{model} 没有 {effort} 档（只有 {'、'.join(remote_agent.kind_efforts(kind, model))}），"
                          "请同时换推理强度。")
            return
        if g.get("switch_pending"):  # a newer request joins the queued one (what it does not mention is kept)
            pass
        elif (model, effort) == (g.get("model_seen"), g.get("effort_seen")):
            self._post(g, f"{prefix}已经是 {self._combo(model, effort, kind)} 了，不用切。")
            return
        if not binding or not g.get("session_id"):
            self._post(g, prefix + self._wait_text(g, "会话暂时没有绑定到终端，或者还没有会话号（停在启动确认界面），稍后再试。"))
            return
        g["switch_pending"] = {"model": model, "effort": effort, "at": int(self.clock())}
        status = self.adapter.status(binding)
        if status not in ("idle", "done"):
            self.save()
            busy = "在干活" if status == "working" else "停在选项上" if status == "blocked" else f"是「{status}」"
            self._post(g, f"{prefix}会话现在{busy}。切换要重开会话，等它空闲了我再切到 {self._combo(model, effort, kind)}，"
                          "切的时候会在这里说。")
            return
        self._start_switch(key, g, binding)

    # ------------------------------------------------------------ /move-herdr (a bare ssh session -> herdr)
    MOVE_RETRY = 20
    MOVE_GIVE_UP = 3 * 3600   # a turn still going after this: give up, say so
    MOVE_STUCK = 10 * 60      # a move that never reported back (bridge restarted in the middle)

    def _move_request(self, key, g, binding, prefix=""):
        if not g.get("remote"):
            self._post(g, prefix + "/move-herdr 只用于服务器上直接开在 ssh 窗口里的会话。")
            return
        if not g.get("bare"):
            self._post(g, prefix + "这个会话已经在 herdr 或 tmux 里了，不用搬。要派活请发 /input on。")
            return
        if not binding:
            self._post(g, prefix + self._wait_text(g, "会话暂时没有绑定，稍后再试。"))
            return
        if g.get("move_pending"):
            self._post(g, prefix + "已经在等它这一轮做完了，做完就搬，搬的时候会说。")
            return
        tracker = self.trackers.get(key)
        busy = bool(getattr(tracker, "active", False))
        g["move_pending"] = {"at": int(self.clock()), "retry_at": 0, "busy_told": busy}
        self._post(g, prefix + ("⏳ 它这一轮还没做完，等这一轮做完再搬，搬的时候会说。" if busy else
                                f"开始搬：在 {g.get('workspace_id')} 上结束 ssh 窗口里的这个会话，确认它退出后，"
                                "在 herdr 里用原会话号接回。大约半分钟，期间先别发消息。"), level=levels.RECORD)
        self.save()
        if not busy:
            self._start_move(key, g, binding)

    def _move_tick(self, key, g, binding, tracker):
        """Every tail pass while a /move-herdr waits: start it once the turn is over; never let it hang."""
        req, now = g["move_pending"], self.clock()
        if req.get("running"):
            if now - req["running"] > self.MOVE_STUCK:
                g.pop("move_pending", None)
                g.pop("restarting", None)
                self.save()
                self._post(g, "⚠️ 搬的结果不确定（桥中途重启了）。请发 /status 看一下；还在 ssh 窗口里的话，再发一次 /move-herdr。",
                           level=levels.ACTION)
            return
        if now - req.get("at", now) > self.MOVE_GIVE_UP:
            g.pop("move_pending", None)
            self.save()
            self._post(g, "等了 3 小时，它这一轮还没做完，先不搬了，原来的会话没动。做完后再发一次 /move-herdr。",
                       level=levels.ACTION)
            return
        if now >= req.get("retry_at", 0) and not getattr(tracker, "active", False):
            self._start_move(key, g, binding)

    def _start_move(self, key, g, binding):
        req = g.get("move_pending") or {}
        req["running"] = int(self.clock())
        g["restarting"], g["restarting_reason"] = int(self.clock()), "move"  # gone for a moment on purpose
        self.save()
        self.background(lambda: self._do_move(key, g, binding))

    def _do_move(self, key, g, binding):
        try:
            res = self.adapter.move_to_herdr(binding)
        except AdapterError as exc:
            reason = exc.code.split(":", 1)[1] if exc.code.startswith(("remote_not_sent:", "delivery_unknown:")) \
                else exc.code
            with self.lock:
                req = g.get("move_pending") or {}
                if reason == "busy" and self.clock() - req.get("at", 0) < self.MOVE_GIVE_UP:
                    if not req.get("busy_told"):
                        req["busy_told"] = True
                        self._post(g, "⏳ 它这一轮还没做完，等这一轮做完再搬，搬的时候会说。", level=levels.RECORD)
                    req.pop("running", None)
                    req["retry_at"] = int(self.clock()) + self.MOVE_RETRY
                    g.pop("restarting", None)
                    self.save()
                    return
                g.pop("move_pending", None)
                g.pop("restarting", None) if exc.code.startswith("remote_not_sent:") else None
                self.save()
            self.log(f"group {key}: /move-herdr failed: {exc.code}")
            if exc.code.startswith("remote_not_sent:"):
                self._post(g, f"⚠️ 没搬成，原来的会话没动（{self.MOVE_REASONS.get(reason.split(':')[0], reason)}）。",
                           level=levels.ACTION)
            else:
                self._post(g, f"⚠️ 搬的结果不确定（{reason}）：ssh 窗口里的会话可能已经结束了。请发 /status 看一下；"
                              f"要手动接回，在 {g.get('workspace_id')} 的 herdr 里运行："
                              f"{remote_agent.kind_resume_command(g.get('kind') or 'claude', g.get('session_id') or '会话号')}",
                           level=levels.ACTION)
            return
        with self.lock:
            g.pop("move_pending", None)
            g["moved"] = int(self.clock())
            self.bindings.pop(key, None)
            self.last_sync = 0
            try:
                SYNC_FLAG.touch()
            except OSError:
                pass
            self.save()
        self.log(f"group {key}: moved to herdr ({res.get('pane')}): {common.redact(res.get('command') or '')}")
        how = "用原会话号接回了" if res.get("resumed") else "它还没跑过一轮，没有可接回的记录，按原来的参数新开了一个同名会话"
        self._post(g, f"✅ 已搬到 {g.get('workspace_id')} 的 herdr（窗格 {res.get('pane')}）：ssh 窗口里的旧进程已经结束，"
                      f"{how}。还是这个群；要在群里派活，发 /input on。", level=levels.RECORD)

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
        with self.lock:
            req = g.pop("switch_pending", None)
            if not req:
                return
            if g.get("remote") and not input_open(g):
                g.pop("restarting", None)
                self.save()
                cancelled_remote = True
            else:
                g["restarting"], g["restarting_reason"] = int(self.clock()), "switch"
                self.save()
                cancelled_remote = False
                name = str(g.get("name") or key.split("/", 1)[-1])
                sid = g["session_id"]
        if cancelled_remote:
            self._post(g, "ℹ️ 远端输入已关闭（/input off），排队的切换已取消；需要切换时请先发 /input on 再重新发起。",
                       mention=self.owner, level=levels.REPLY)
            return
        if not req.get("announced"):
            self._post(g, f"🔄 切到 {self._combo(req.get('model'), req.get('effort'), g.get('kind') or 'claude')}："
                          "现在用同一个会话号重开这个会话，"
                          "上下文和群都不变，大约十几秒，期间先别发消息。", level=levels.RECORD)
        self.background(lambda: self._do_switch(key, g, binding, req, name, sid))

    def _do_switch(self, key, g, binding, req, name, sid):
        is_remote = False
        cancelled_remote = False
        res = None
        exc_caught = None
        bg_requeued = False
        with self.lock:
            cur_g = self.groups.get(key)
            cur_binding = self.bindings.get(key)
            if (cur_g is not g or cur_g.get("status") != "active"
                    or cur_g.get("session_id") != sid):
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                if cur_g is g:
                    self.save()
                return
            is_remote = bool(g.get("remote"))
            if is_remote and not input_open(g):
                g.pop("switch_pending", None)
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                cancelled_remote = True
            elif cur_binding is None or cur_binding is not binding:
                g.pop("restarting", None)
                g.pop("restarting_reason", None)
                self.save()
                return
            elif is_remote:
                # Hold self.lock across final remote authorization check and synchronous adapter.relaunch()
                # so /input off + save() cannot interleave between authorization and terminal dispatch.
                try:
                    res = self.adapter.relaunch(binding, name=name, sid=sid, model=req.get("model"),
                                                effort=req.get("effort"), human=True)
                except AdapterError as exc:
                    exc_caught = exc
                    reason = exc.code.split(":", 1)[1] if exc.code.startswith(("remote_not_sent:", "delivery_unknown:")) \
                        else exc.code
                    if reason == "background_work" and not g.get("switch_pending"):
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                        if not input_open(g):
                            cancelled_remote = True
                        else:
                            g["switch_pending"] = dict(req, retry_at=int(self.clock()) + 30, announced=True)
                            bg_requeued = True
                        self.save()
                    else:
                        after_exit = reason.split(":", 1)[0] in self.AFTER_EXIT
                        if not exc.code.startswith("delivery_unknown:") and not after_exit:
                            g.pop("restarting", None)
                            g.pop("restarting_reason", None)
                        self.save()
                else:
                    g["switch_expect"] = {"model": req.get("model"), "effort": req.get("effort"), "at": int(self.clock())}
                    self.bindings.pop(key, None)
                    self.last_sync = 0  # new process, same session id: rebind at once
                    try:
                        SYNC_FLAG.touch()
                    except OSError:
                        pass
                    self.save()
        if cancelled_remote:
            if exc_caught is not None:
                self._post(g, "ℹ️ 远端输入已关闭（/input off），排队的切换已取消；需要切换时请先发 /input on 再重新发起。",
                           mention=self.owner, level=levels.REPLY)
            else:
                self._post(g, "ℹ️ 远端输入已关闭（/input off），切换已取消；需要切换时请先发 /input on 再重新发起。",
                           mention=self.owner, level=levels.REPLY)
            return
        if bg_requeued:
            if not req.get("announced"):
                self._post(g, "⏳ 它还有后台任务在跑（退出会把它们停掉），先不重开；等后台任务都跑完再切，切的时候会说。", level=levels.RECORD)
            return
        if not is_remote:
            try:
                res = self.adapter.relaunch(binding, name=name, sid=sid, model=req.get("model"),
                                            effort=req.get("effort"), human=True)
            except AdapterError as exc:
                exc_caught = exc
        if exc_caught is not None:
            exc = exc_caught
            reason = exc.code.split(":", 1)[1] if exc.code.startswith(("remote_not_sent:", "delivery_unknown:")) \
                else exc.code
            if not is_remote and reason == "background_work" and not g.get("switch_pending"):  # wait for it, keep the request
                with self.lock:
                    g.pop("restarting", None)
                    g.pop("restarting_reason", None)
                    g["switch_pending"] = dict(req, retry_at=int(self.clock()) + 30, announced=True)
                    self.save()
                if not req.get("announced"):
                    self._post(g, "⏳ 它还有后台任务在跑（退出会把它们停掉），先不重开；等后台任务都跑完再切，切的时候会说。", level=levels.RECORD)
                return
            after_exit = reason.split(":", 1)[0] in self.AFTER_EXIT
            if not is_remote:
                with self.lock:
                    if not exc.code.startswith("delivery_unknown:") and not after_exit:
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                    self.save()
            self.log(f"group {key}: relaunch for /model or /effort failed: {exc.code}")
            if after_exit:
                kind = g.get("kind") or "claude"
                safe_args, _ = resume_args(g, sid, req.get("model"), req.get("effort"))
                if safe_args is not None:
                    cmd = " ".join(shlex.quote(x) for x in [kind] + safe_args)
                else:
                    cmd = remote_agent.kind_resume_command(kind, sid, bypass=False)
                self._post(g, f"⚠️ 会话已经退出，但{self.AFTER_EXIT[reason.split(':', 1)[0]]}（{reason}）。"
                              f"请在它的终端里运行：\n{cmd}\n30 分钟内回来，这个群照常用。", level=levels.ACTION)
            elif exc.code.startswith("delivery_unknown:"):
                self._post(g, f"⚠️ 切换结果不确定：{self._relaunch_error(exc.code)}。请发 /screen 看一下。", level=levels.ACTION)
            else:
                self._post(g, f"⚠️ 没切成：{self._relaunch_error(exc.code)}。会话照旧在跑。")
            return
        if not is_remote:
            with self.lock:
                g["switch_expect"] = {"model": req.get("model"), "effort": req.get("effort"), "at": int(self.clock())}
                self.bindings.pop(key, None)
                self.last_sync = 0  # new process, same session id: rebind at once
                try:
                    SYNC_FLAG.touch()
                except OSError:
                    pass
                self.save()
        flags = " ".join(remote_agent.kind_effort_args(g.get("kind") or "claude", req.get("model"), req.get("effort")))
        self.log(f"group {key}: relaunched with {flags}")
        self._post(g, f"✅ 已重开（会话号不变，启动参数 {flags}）。下一轮跑完，我会按会话记录核实它实际用的模型。", level=levels.RECORD)

    # ------------------------------------------------------------ local herdr down / back
    def _herdr_failed(self, now, code):
        """discover() failed: the local herdr server is not answering. Told to the owner once, when it has lasted
        DOWN_ALERT_AFTER seconds AND DOWN_ALERT_FAILS syncs in a row (a single failure after waking up is not it)."""
        if self.down_since is None:
            self.down_since, self.down_fails = now, 0
        self.down_fails += 1
        if self.down_alerted or now - self.down_since < DOWN_ALERT_AFTER or self.down_fails < DOWN_ALERT_FAILS:
            return
        self.down_alerted = True
        at = time.strftime("%H:%M", time.localtime(self.down_since))
        self.log(f"herdr unreachable since {at} ({code}): owner told")
        self.send(f"⚠️ 本机 herdr 服务从 {at} 起没在运行（{code}），本机会话的群都发不进去。"
                  + platforms.herdr_down_hint(HERDR_JOB) +
                  "它回来后桥会自动接回会话，结果私信你。如果是你主动停的，忽略这条。", user_id=self.owner)

    def _herdr_back(self, now):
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
    def _restart_seen(self, fp):
        """(when, reason) of a Mac or herdr restart not handled yet, else None; recorded either way. With the herdr
        fingerprint (server_fingerprint) one rule covers both: a new server means its panes came back empty. Without
        it (None: e.g. the socket could not be read) the Mac's boot time, as before. A fingerprint that turns None
        and back to the same value is no restart. The first run of this feature only records."""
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

    def _resume_after_restart(self, seen, now, fp):
        """Once per Mac or herdr restart: local sessions that were running then are started again with the same
        session id (in their own old pane when herdr kept it idle, else a new tab), so their groups are not dissolved
        30 minutes later. Skipped: sessions that had already exited (or ended with /exit), test sessions, folders that
        are gone, sessions already missing before the restart, and any session id some process already holds again
        (never two writers on one session). At most RESUME_LIMIT restarts are resumed in RESUME_LIMIT_WINDOW."""
        hit = self._restart_seen(fp)
        if not hit:
            return
        when, reason = hit
        for key in list(self.bindings):  # old panes: herdr may have reused their ids for empty shells
            if key not in seen and not (self.groups.get(key) or {}).get("remote"):
                self.bindings.pop(key, None)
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
            if not cwd or not sid or not os.path.isdir(cwd) or testdirs.is_test_path(cwd):
                continue
            kind = g.get("kind") or "claude"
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
            self._post(g, f"⚠️ {what}，为避免改变原权限/限制设置，已拒绝自动接回（{why}）。"
                          f"请在终端手动接回并按需补回原权限参数：\n{manual}\n30 分钟内接回，这个群就继续用。",
                       level=levels.ACTION)
        if not items:
            note, self.up_note = self.up_note, None
            self.send("\n".join(([note] if note else []) + [
                f"⚠️ {what}。为避免静默提权或丢失限制参数，未自动接回：{'、'.join(refused_names)}。"
                "各自的群里写了不带自动跳权的手动接回命令（请按需补回原权限参数）。"]),
                user_id=self.owner)
            return
        self.resume_history = [t for t in self.resume_history if now - t < RESUME_LIMIT_WINDOW]
        if len(self.resume_history) >= RESUME_LIMIT:
            names = "、".join(str(g.get("name") or key.split("/", 1)[-1]) for key, g, *_ in items)
            self.log(f"{what}: not resuming {names} (already {len(self.resume_history)} automatic resumes "
                     f"in {RESUME_LIMIT_WINDOW // 60} min)")
            for key, g, *_ in items:
                manual = _manual_resume_command(g.get("kind") or "claude", g["cwd"], g["session_id"])
                self._post(g, f"⚠️ {what}。半小时内已经自动接回过 {RESUME_LIMIT} 次，这次不再自动接回，免得反复重启。"
                              f"可以在终端里接回：{manual}；"
                              "30 分钟内接回，这个群就继续用。", level=levels.ACTION)
            note, self.up_note = self.up_note, None
            lines = ([note] if note else []) + [
                f"⚠️ {what}。半小时内已经自动接回过 {RESUME_LIMIT} 次，这次停了自动接回：{names}。"
                f"各自的群里写了手动接回的命令。herdr 可能在反复重启，先看看 {HERE / 'herdr-server.out'}。"]
            if refused_names:
                lines.append(f"另有拒绝自动接回的会话：{'、'.join(refused_names)}。")
            self.send("\n".join(lines), user_id=self.owner)
            return
        history_stamp = int(now)
        self.resume_history.append(history_stamp)
        for key, g, *_ in items:
            g["restarting"], g["restarting_reason"] = history_stamp, "resume"
        self.save()  # before resuming: a crash half way must not get around the limit
        note, self.up_note = self.up_note, None
        self.log(f"{what}: resuming " + ", ".join(i[0] for i in items))
        self.background(lambda: self._resume_all(items, when, reason, note, refused=refused_names,
                                                 history_stamp=history_stamp))

    def _resume_all(self, items, when, reason="reboot", note=None, refused=(), history_stamp=None):
        what = restart_what(when, reason)
        done, failed, claimed = [], [], set()
        refused_list = list(refused)
        attempted = 0
        for n, item in enumerate(items):
            key, g, queued_sid, queued_kind, queued_cwd, queued_model, queued_effort, state = item
            name = str(g.get("name") or key.split("/", 1)[-1])
            line = registry.find(name, g.get("workspace_id") or "", self.registry_path) or {}
            label = f"{name} · {line.get('doing')}" if line.get("doing") else name
            skip_item = False
            refused_now = None
            adapter_err = None
            args = None
            dropped = []
            with self.lock:
                cur_g = self.groups.get(key)
                if (cur_g is not g
                        or g.get("status") != "active"
                        or g.get("remote")
                        or g.get("session_id") != queued_sid
                        or (g.get("kind") or "claude") != queued_kind
                        or g.get("cwd") != queued_cwd
                        or not queued_cwd
                        or not os.path.isdir(queued_cwd)
                        or testdirs.is_test_path(queued_cwd)):
                    g.pop("restarting", None)
                    g.pop("restarting_reason", None)
                    if cur_g is g:
                        self.save()
                    skip_item = True
                else:
                    args, reasons = resume_args(g, queued_sid, fallback_model=queued_model,
                                                fallback_effort=queued_effort)
                    if args is None:
                        g.pop("restarting", None)
                        g.pop("restarting_reason", None)
                        self.save()
                        why = ", ".join(reasons) if reasons else "missing_permission_provenance"
                        refused_now = why
                    else:
                        dropped = list(reasons)
                        stamp = int(self.clock())
                        for other_key, other, *_ in items[n:]:  # still-valid waiting items stay marked
                            if self.groups.get(other_key) is other:
                                other["restarting"], other["restarting_reason"] = stamp, "resume"
                        own = g.get("pane_id") if g.get("pane_id") and g.get("pane_id") not in claimed else None
                        extra = {"preferred_pane": own} if own else {}
                        try:
                            if self._held(g, queued_sid):
                                raise AdapterError("already_running_elsewhere")
                            attempted += 1
                            if queued_kind == "claude":
                                res = self.adapter.resume_session(g.get("workspace_id") or "", queued_cwd, name,
                                                                  args, label, **extra)
                            else:
                                res = self.adapter.resume_session(g.get("workspace_id") or "", queued_cwd, name,
                                                                  args, label, kind=queued_kind, **extra)
                        except AdapterError as exc:
                            g.pop("restarting", None)
                            g.pop("restarting_reason", None)
                            self.save()
                            adapter_err = exc.code
                        else:
                            pane = (res or {}).get("pane") if isinstance(res, dict) else None
                            if pane:
                                claimed.add(pane)
                                g["pane_id"] = pane
            if skip_item:
                continue
            if refused_now is not None:
                refused_list.append(f"{name}（{refused_now}）")
                manual = _manual_resume_command(queued_kind, queued_cwd, queued_sid)
                self._post(g, f"⚠️ {what}，为避免改变原权限/限制设置，已拒绝自动接回（{refused_now}）。"
                              f"请在终端手动接回并按需补回原权限参数：\n{manual}\n30 分钟内接回，这个群就继续用。",
                           level=levels.ACTION)
                continue
            if adapter_err is not None:
                failed.append(f"{name}（{adapter_err}）")
                manual = _manual_resume_command(queued_kind, queued_cwd, queued_sid)
                self._post(g, f"⚠️ {what}，没能自动接回这个会话（{adapter_err}）。可以在终端里接回："
                              f"{manual}；"
                              "30 分钟内接回，这个群就继续用。", level=levels.ACTION)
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
            self._post(g, text, level=levels.RECORD)
        if attempted == 0 and history_stamp is not None:
            with self.lock:
                if history_stamp in self.resume_history:
                    self.resume_history.remove(history_stamp)
                    self.save()
        self.last_sync = 0
        try:
            SYNC_FLAG.touch()
        except OSError:
            pass
        lines = [note] if note else []
        lines.append(f"{what}。桥自动用原会话号接回了 {len(done)} 个会话：{'、'.join(done) or '无'}。")
        if failed:
            lines.append(f"没接回：{'、'.join(failed)}，各自的群里写了手动接回的命令。")
        if refused_list:
            lines.append(f"拒绝自动接回（避免静默提权/丢失限制）：{'、'.join(refused_list)}，各自的群里写了不带自动跳权的手动接回命令。")
        lines.append("重启前已经退出的会话、测试会话不接。被打断的那一轮不会自动续跑，要接着干在各自的群里 @机器人 continue。")
        self.send("\n".join(lines), user_id=self.owner)

    @staticmethod
    def _menu_answered(g):
        """The group answered the menu: the next one is a new question and goes out without the repost gap (the
        answered one, if still drawn for a moment, keeps its hash and is not posted again)."""
        g.pop("menu_at", None)
        g.pop("menu_reposts", None)

    def _choose(self, key, g, binding, digit, d, ev, prefix="", screen=None, caught_up=""):
        is_owner = self._is_owner_event(ev)
        if not is_owner or caught_up:
            raise AdapterError("owner_required")
        if self.bindings.get(key) is not binding:
            raise AdapterError("agent_identity_changed")
        if self.adapter.status(binding) != "blocked":
            raise AdapterError("not_in_menu")
        screen = self.adapter.read(binding, 45)
        keys = choice_keys(screen, digit)
        if not keys:
            self._post(g, f"{prefix}菜单里没有第 {digit} 项。")
            return
        labels = menu_labels(screen)
        self._send_keys(key, g, binding, keys, owner=is_owner, require_blocked=True)
        self._menu_answered(g)
        self._react(ev.get("message_id"))
        label = labels[int(digit) - 1] if int(digit) <= len(labels) else ""
        self._post(g, f"{prefix}已选第 {digit} 项" + (f"「{label}」" if label else "") + "。")
        self.last_sync = 0  # leaving a startup dialog changes the session's identity: rebind at once

    def _auto_trust(self, key, g, binding) -> bool:
        """Folder trust for a session the bridge itself opened (spawn_session.py, at the user's request): answered
        Yes once, only for that dialog, only for the very folder it was opened in, only within 30 minutes."""
        if g.get("auto_trust_done"):
            return False
        # remote: spawn_session.py --host records "<host>/<name>" with the server's path (agy draws its
        # question only after the host's own check at start has given up)
        name = f"{g.get('workspace_id')}/{g.get('name')}" if g.get("remote") else (g.get("name") or "")
        rec = (common.read_json(SPAWNED, {}) or {}).get(name)
        if not isinstance(rec, dict) or not rec.get("cwd") or self.clock() - (rec.get("at") or 0) > AUTO_TRUST_WINDOW:
            return False
        if bool(rec.get("remote")) != bool(g.get("remote")):
            return False
        if g.get("remote") and g.get("cwd") != rec["cwd"]:
            return False
        if not g.get("remote") and g.get("cwd") and os.path.realpath(g["cwd"]) != os.path.realpath(rec["cwd"]):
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
        local_home = getattr(local_adapter, "home", None) if not g.get("remote") else None
        keys = trust_dialog_keys(screen, rec["cwd"], remote=bool(g.get("remote")), home=local_home)
        if not keys:
            return False
        try:
            self.adapter.send_keys(binding, keys, human=True)
        except AdapterError as exc:
            self.log(f"auto folder trust failed in {key}: {exc.code}")
            return False
        g["auto_trust_done"] = int(self.clock())
        self.last_sync = 0
        self.log(f"group {key}: folder trust answered for the bridge-opened session ({rec['cwd']})")
        self._post(g, f"✅ 这是按你的指令新开的会话，已替你选了「信任这个文件夹」（{rec['cwd']}），不用再选。", level=levels.RECORD)
        return True

    QUOTE_LIMIT = 2000  # characters of a quoted message typed into a session along with the reply
    MENU_REPOST_GAP = 15  # seconds before a second, different menu while the session never left its menus
    MENU_REPOST_MAX = 300  # the gap doubles with each further one, up to this

    def _post_menu(self, key, g, force=False):
        """Each menu once while the session waits on it (menu_hash is cleared when it leaves "blocked"). A menu that
        looks new without the session ever leaving its menus waits a growing gap, so text that keeps changing on a
        menu cannot flood the group; it is held back, never dropped. After an answer from the group the next menu
        goes out at once."""
        binding = self.bindings.get(key)
        if not binding:
            return
        menu = menu_from_screen(self.screen(key, 45))
        digest = menu_digest(menu)
        if not force and g.get("menu_hash") == digest:
            return
        now, reposts = self.clock(), g.get("menu_reposts", 0)
        if not force and g.get("menu_hash") and g.get("menu_at") is not None:
            if now - g["menu_at"] < min(self.MENU_REPOST_GAP * 2 ** reposts, self.MENU_REPOST_MAX):
                return
            g["menu_reposts"] = reposts + 1
        g["menu_hash"], g["menu_at"] = digest, now
        if g.get("remote") and not input_open(g):
            self._post(g, f"⏸ 它在等你选：\n```\n{menu[-3000:]}\n```\n这个远端会话现在只出不进，请在终端里选"
                          "（群主发 /input on 以后，可以在群里选）。", level=levels.ACTION)
            return
        self._post(g, f"⏸ 它在等你选：\n```\n{menu[-3000:]}\n```\n回复「@机器人 数字」选第几项（「选第二项」「yes」、"
                      "选项原文也认得），「/type 内容」填自定义答案，「/esc」取消。卡在菜单上时其他消息先不发。", level=levels.ACTION)

    # ------------------------------------------------------------ replies
    def tail(self) -> None:
        with self.lock:
            for key, g in list(self.active().items()):
                tail, tracker = self.tails.get(key), self.trackers.get(key)
                # No transcript yet (still on a startup dialog such as folder trust): nothing to post, but the
                # blocked-menu check below must still run, or the dialog never reaches the group.
                floor = g.get("created")
                before = getattr(tail, "offset", None)
                entries = tail.read() if tail and tracker else []
                # The transcript grew: the session is still working, whatever herdr says. A remote tail moves its
                # offset on batches whose lines were all filtered out too (agy tool output), at most a minute apart.
                moved = bool(tail and tracker) and getattr(tail, "offset", None) != before
                for entry in entries:
                    when = transcript.entry_time(entry)
                    if floor and when is not None and when < floor:
                        # A forked or resumed session writes its whole copied history (original timestamps) into
                        # a new transcript; nothing older than the group itself is ever posted.
                        continue
                    self._note_model(g, entry, when)
                    turn = tracker.feed(entry)
                    if turn:
                        self._post_turn(key, g, turn)
                binding = self.bindings.get(key)
                if binding:
                    try:
                        status = self.adapter.status(binding)
                    except AdapterError:
                        self.bindings.pop(key, None)
                        self.last_sync = 0  # identity changed (e.g. session created after a dialog): rebind now
                        continue
                    g["agent_status"] = status
                    if tracker is not None and hasattr(tracker, "flush"):
                        self._maybe_flush(key, g, tracker, status, moved)
                    if g.get("remote"):
                        self._remote_notice(g, status)
                    if status == "blocked" and not g.get("restarting"):
                        if not self._auto_trust(key, g, binding):
                            self._post_menu(key, g)
                    elif status != "blocked":
                        for k in ("menu_hash", "menu_at", "menu_reposts"):
                            g.pop(k, None)
                    if (g.get("switch_pending") and status in ("idle", "done") and not g.get("restarting")
                            and self.clock() >= g["switch_pending"].get("retry_at", 0)):
                        self._start_switch(key, g, binding)
                    if g.get("move_pending"):
                        self._move_tick(key, g, binding, tracker)
                    if g.get("net_retry_pending") and g.get("remote"):
                        g.pop("net_retry_pending", None)
                        self._post(g, "上一轮因为连接错误中断。远端会话不会自动续跑，需要的话发「@机器人 continue」。", level=levels.ACTION)
                    if g.get("net_retry_pending") and status in ("idle", "done") and common_net_ok():
                        g.pop("net_retry_pending", None)
                        try:
                            self._deliver(key, g, binding, "continue", origin="netretry")
                            self._post(g, "上一轮因为连接错误中断，网络已恢复，替它打了一次 continue。", level=levels.RECORD)
                        except AdapterError as exc:
                            self._post(g, f"上一轮因为连接错误中断，没有自动续跑（{exc.code}）。", level=levels.ACTION)
            self.save()

    # Seconds herdr must say idle while the transcript stays silent before an open codex / agy turn is closed without
    # an end line. herdr reports agy idle in the middle of its work, and agy can go minutes between transcript lines
    # (long thinking, long tool runs); a turn that really stopped without a reply is rare, so waiting long costs little.
    FLUSH_AFTER = 300

    def _maybe_flush(self, key, g, tracker, status, moved=False):
        if status not in ("idle", "done") or not tracker.active:
            g.pop("idle_since", None)
            return
        if moved or "idle_since" not in g:
            g["idle_since"] = int(self.clock())  # quiet is counted from the transcript's last growth
        if self.clock() - g["idle_since"] >= self.FLUSH_AFTER:
            g.pop("idle_since", None)
            turn = tracker.flush()
            if turn:
                self.log(f"group {key}: turn closed on herdr's idle state (no end line in the transcript)")
                self._post_turn(key, g, turn)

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

    def _remote_notice(self, g, status):
        """Post once when a remote host has been offline for DOWN_GRACE (a refusal at once), once when it is back
        (only if the drop was posted). The grace is counted by this process: a new leader starts its own count, so
        a handover whose links come back within it posts nothing."""
        refused = status.startswith("refused:")
        down = status == "disconnected" or refused
        since = self.__dict__.setdefault("_down_since", {})
        key = g.get("chat_id") or id(g)
        if down:
            first = since.setdefault(key, self.clock())
            if g.get("remote_down") != status and (refused or self.clock() - first >= self.DOWN_GRACE):
                text = getattr(self.adapter, "notice", lambda *a: None)(status, g.get("workspace_id"))
                if text:
                    self._post(g, text, level=levels.ACTION if refused else levels.RECORD)
                g["remote_down"] = status
        else:
            since.pop(key, None)
            if g.get("remote_down"):
                g.pop("remote_down", None)
                self._post(g, "✅ 远端连上了，接着贴回复。", level=levels.RECORD)
        tail = self.tails.get(self.key_of(g))
        for note in getattr(tail, "notes", [])[:]:
            self._post(g, "⚠️ " + note, level=levels.RECORD)
            tail.notes.remove(note)

    def key_of(self, g):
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

    def _post_turn(self, key, g, turn: transcript.Turn):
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
                if p.get("prompt_full_sha256") in full_set:
                    match = p
                    break
        # 2) Unified candidate set across compatible modern prefix-only entries AND migrated legacy entries.
        #    Candidates already ruled out by a conflicting prompt_full_sha256 on both sides are excluded.
        if match is None and (turn_probes or turn_norms):
            probe_set = set(turn_probes)
            candidates = []
            for p in pending:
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
        if transcript.is_network_error(turn):
            if g.get("net_retry_used"):
                g.pop("net_retry_used", None)
                self._post(g, reply + "\n\n续上以后又因连接错误中断，先停下，请看情况再发指令。", level=levels.ACTION,
                           note=note)
                return
            g["net_retry_used"] = True
            g["net_retry_pending"] = True
            self._post(g, "连接错误，这一轮中断了：" + " ".join(reply.split())[:200], level=levels.RECORD)
            return
        g.pop("net_retry_used", None) if not turn.error else None
        level = levels.ACTION if turn.error or levels.needs_user(reply) else levels.RESULT
        notes = levels.notes_since(g["chat_id"], turn.started - 5, root=self.poster.root) \
            if turn.started and level == levels.RESULT and g.get("chat_id") else []
        if not notes:
            self._post(g, reply, mention=mention, level=level, note=note)
            return

        def check():  # the session already said it with notify.py during this turn: post only if this adds anything
            if self.repeats(notes, turn.reply or ""):
                self.log(f"group {key}: final reply not posted, it repeats this turn's notify.py message")
                return
            self._post(g, reply, mention=mention, level=level, note=note)
        self.background(check)

    # ------------------------------------------------------------ cross-session asks
    def asks(self) -> None:
        if not self.asks_dir.is_dir():
            return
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
            sender = req.get("from") or "某会话"
            text = req.get("text") or ""
            frontdesk = req.get("kind") == "frontdesk"
            images = req.get("images") or []  # pictures and files: inbox paths or "lark-file:" references
            if images and (not isinstance(images, list) or len(images) > attachments.MAX_ATTACHMENTS
                           or not all(attachments.in_inbox(i) or (frontdesk and attachments.is_ref(i))
                                      for i in images)):
                self._post(g, "（派活附的附件不是桥从飞书收到的（不在 router/inbox 里，也不是 lark-file: 引用），"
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
                self._post(g, summary + clip, level=levels.RECORD, summary=summary + clip,
                           full=(full + clip) if full else None)
                req["announced"] = True
            if req.get("info"):
                return "posted"
            if g.get("remote"):
                if not input_open(g):
                    if req.get("hold_for_input") and frontdesk and not g.get("bare") and age < self.ASK_BLOCKED_WAIT:
                        if not req.get("held_noted"):  # a session spawn_session.py --host just opened for this task
                            self._post(g, "任务已排队：远端群默认只出不进，群主在这里发 /input on 后，这条会自动打进去"
                                          "（30 分钟内有效）。", level=levels.ACTION)
                            req["held_noted"] = True
                        return "wait"
                    self._post(g, "（这个远端会话现在只出不进，上面这条没有打进它的终端。）", level=levels.RECORD)
                    return "refused:remote_read_only"
                if not frontdesk:
                    self._post(g, "（别的会话不能给远端会话派活，上面这条没有打进它的终端。）", level=levels.RECORD)
                    return "refused:remote_only_owner_or_frontdesk"
                return self._ask_remote(key, g, req, text, images)
            binding = self.bindings[key]
            try:
                status = self.adapter.status(binding)
                if status not in ("idle", "done", "working"):
                    if status == "blocked" and self._auto_trust(key, g, binding):
                        return "wait"  # the task goes in as soon as the session is past the dialog
                    if status == "blocked":
                        self._post_menu(key, g)  # de-duplicated by menu content
                    if age < self.ASK_BLOCKED_WAIT:
                        if not req.get("held_noted"):
                            self._post(g, "（会话还停在确认界面，选完以后这条任务会自动打进去。）", level=levels.RECORD)
                            req["held_noted"] = True
                        return "wait"
                    self._post(g, "⚠️ 会话 30 分钟都没离开确认界面，这条任务没有打进去，请在群里重新派。", level=levels.ACTION)
                    return f"not_ready:{status}"
                body = frontdesk_body(text, req.get("quote")) if frontdesk else f"【来自 {sender}】{text}"
                if images:
                    try:  # a file from private chat is downloaded only now, for this local session
                        items = attachments.local_items(images, self.api)
                    except attachments.Refused as exc:
                        self._post(g, f"（派活附的文件没有取：{attachments.reason_text(str(exc))}这条没有打进去。）", level=levels.RECORD)
                        return f"refused:{exc}"
                    except Exception as exc:
                        self.log(f"front desk file download failed: {exc!r}")
                        self._post(g, f"（派活附的文件没下载下来（{type(exc).__name__}），这条没有打进去。）", level=levels.RECORD)
                        return "failed:file_download"
                    body += "\n\n" + attachments.note(items, "用户" if frontdesk else sender)
                self._mark_typing(req)
                self._deliver(key, g, binding, body, origin="frontdesk" if frontdesk else "ask", label=sender)
                return "delivered"
            except AdapterError as exc:
                req.pop("typing", None)  # refused before anything was typed
                if exc.code == "remote_read_only":
                    self._post(g, "（这个远端会话只出不进，上面这条没有打进它的终端。）", level=levels.RECORD)
                    return "refused:remote_read_only"
                if age < self.ASK_BLOCKED_WAIT:
                    self.bindings.pop(key, None)
                    self.last_sync = 0
                    return "wait"
                return f"failed:{exc.code}"

    def _ask_exit(self, key, g, req, frontdesk) -> str:
        """ask.py --frontdesk --exit: the user asked the front desk (in private chat) to close this session. Same
        steps as the owner's /exit in the group, announced there first."""
        if not frontdesk:
            return "refused:exit_is_for_the_front_desk"
        if g.get("remote") and not input_open(g):
            self._post(g, "（用户经前台要求关闭这个会话，但它是只出不进的远端会话，没有动它的终端。"
                          "要关的话群主发 /input on 再发 /exit，或者在服务器上自己退出。）", level=levels.RECORD)
            return "refused:remote_read_only"
        quote = common.redact((req.get("quote") or "").strip())
        self._post(g, "🛑 用户在私信里让前台关闭这个会话" + (f"，原话：「{quote[:300]}」" if quote else "") +
                   "。现在退出它并解散这个群。", level=levels.RECORD)
        try:
            return "exited" if self.exit(key, g, self.bindings[key], reason="用户经前台要求关闭") else "failed:exit"
        except AdapterError as exc:
            self._post(g, f"退出没成功（{exc.code}），请看 /screen。", level=levels.ACTION)
            return f"failed:{exc.code}"

    def _ask_remote(self, key, g, req, text, images=None) -> str:
        """Front desk task for a remote session: delivered now or refused now, never queued for later."""
        binding = self.bindings[key]
        refs = None
        if images:  # the front desk holds local copies; the server fetches the same pictures from Lark itself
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
            self._mark_typing(req)
            self._deliver(key, g, binding, frontdesk_body(text, req.get("quote")), origin="frontdesk",
                          label=req.get("from") or "", busy=(status == "working"), files=refs, who="用户")
            return "delivered"
        except AdapterError as exc:
            req.pop("typing", None)
            self._post(g, remote_error_text(exc.code), level=levels.RECORD)
            return f"failed:{exc.code}"

    def _peek_pending(self, g):
        """(unexpired pending items, staged local byte total) without popping."""
        old, when = self.pending_images.get(g["chat_id"], ([], 0))
        fresh = list(old) if self.clock() - when < attachments.GROUP_WAIT else []
        staged = sum(attachments.item_size(it) for it in fresh)
        return fresh, staged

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
        remote = bool(g.get("remote"))
        cap = attachments.MAX_REMOTE_FILES if remote else attachments.MAX_ATTACHMENTS
        fresh, staged = self._peek_pending(g)
        mid = ev.get("message_id")
        try:  # remote: only the image keys are read here; the server downloads the picture from Lark itself
            if remote:
                items = _call_opt(self.image_refs, mid, api=self.api, owner=self.owner)
                if items and len(fresh) + len(items) > cap:
                    self._post(g, prefix + attachments.reason_text("too_many_files"))
                    return
            elif self.images is attachments.images_of:
                refs = attachments.image_refs(mid, api=self.api, owner=self.owner)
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
                items = _call_opt(self.images, mid, owner=self.owner, remaining_bytes=remaining)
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
        where = "已存到本机"
        if remote:
            where = (f"下一条 @ 任务打进去时，{g.get('workspace_id')} 会自己从飞书把它取到 `~/.lark-inbox/` 里"
                     "（不经过电脑）")
        fresh, _ = self._peek_pending(g)
        self.pending_images[g["chat_id"]] = (fresh + items, self.clock())
        self._post(g, prefix + f"📎 收到图片，{where}。接下来 @机器人 说要做什么，{attachments.GROUP_WAIT // 60} 分钟内的"
                               "下一条会带上它。")

    def _on_file(self, g, ev, prefix=""):
        """The owner's file: remote groups keep only its reference (the server fetches it); local ones download it."""
        if not self._is_owner_event(ev):
            return
        remote = bool(g.get("remote"))
        cap = attachments.MAX_REMOTE_FILES if remote else attachments.MAX_ATTACHMENTS
        fresh, staged = self._peek_pending(g)
        if len(fresh) + 1 > cap:
            self._post(g, prefix + attachments.reason_text("too_many_files"))
            return
        mid = ev.get("message_id")
        try:
            ref = _call_opt(self.file_ref, mid, api=self.api, owner=self.owner)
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
        what = f"「{item['name']}」（{remote_agent.type_label(item['name'])}"
        if remote:
            where = (f"{what}）。下一条 @ 任务打进去时，{g.get('workspace_id')} 会自己从飞书把它取到 `~/.lark-inbox/` 里"
                     "（不经过电脑，最大 100MB）")
        else:
            where = f"{what}，{remote_agent.human_size(item['size'])}），已存到本机"
        fresh, _ = self._peek_pending(g)
        self.pending_images[g["chat_id"]] = (fresh + [item], self.clock())
        self._post(g, prefix + f"📎 收到文件{where}。接下来 @机器人 说要做什么，{attachments.GROUP_WAIT // 60} 分钟内的"
                               "下一条会带上它。")

    def _with_images(self, g, ev, d, text, prefix=""):
        """Pictures and files inside this message (a post) and, for the owner, attachments sent just before it.
        Role and count admission happen before any download; single-file and aggregate byte caps roll back newly
        downloaded files and abort delivery on refusal."""
        is_owner = self._is_owner_event(ev) and bool(d.owner)
        if not is_owner:
            if self._post_has_attachments(ev):
                raise _AttachmentRefused("只有群主本人可以在群里发送图片或文件，这条没有下载，也没有交给会话。")
            return text, None
        remote = bool(g.get("remote"))
        cap = attachments.MAX_REMOTE_FILES if remote else attachments.MAX_ATTACHMENTS
        held, staged_bytes = self._peek_pending(g)
        paths, newly_written = [], []
        if ev.get("message_type") == "post":
            mid = ev.get("message_id")
            if remote:
                img_refs, file_refs, refused = [], [], []
                try:
                    img_refs = _call_opt(self.image_refs, mid, api=self.api, owner=self.owner)
                    file_refs, refused = _call_opt(self.post_files, mid, api=self.api, owner=self.owner)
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
                    img_refs, file_refs, refused = attachments.post_attachments(mid, api=self.api, owner=self.owner)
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
                    file_refs, refused = _call_opt(self.post_files, mid, api=self.api, owner=self.owner)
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
                    got_imgs = _call_opt(self.images, mid, owner=self.owner, remaining_bytes=remaining) or []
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
        if held:
            self.pending_images.pop(g["chat_id"], None)
            paths += held
        if not paths:
            return text, None
        if remote:
            return text, paths
        return f"{text}\n\n{attachments.note(paths, '群主')}", None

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
    def exit(self, key, g, binding, reason="群里 /exit") -> bool:
        status = self.adapter.status(binding)
        if status in ("working", "blocked"):
            self.adapter.send_keys(binding, ["esc"], human=True)
            self.sleep(1.5)
        with self.lock:
            g["exiting"] = int(self.clock())
        try:
            self.adapter.prompt(binding, "/exit")
        except AdapterError as exc:
            g.pop("exiting", None)
            self._post(g, f"/exit 没发进去（{exc.code}），请看 /screen。")
            return False
        alive = (lambda: self.adapter.alive(binding)) if g.get("remote") else (lambda: pid_alive(binding.pid))
        for _ in range(20):
            self.sleep(1)
            if not alive():
                self.finalize(key, reason)
                return True
        g.pop("exiting", None)
        self._post(g, "发了 /exit 但进程还在（有后台任务时它会问要不要停掉，选项会贴在这里），请看 /screen。")
        return False

    def finalize(self, key, reason: str):
        g = self.groups.get(key)
        if not g or g.get("status") == "closed":
            return
        doc = common.read_json(HERE / "workdocs" / (re.sub(r"[^\w.-]", "_", g["name"]) + ".json"), {})
        lines = [f"【{g['name']}】已结束（{reason}）。"]
        if g.get("last_reply"):
            lines.append("最后的结论：\n" + common.redact(g["last_reply"])[:1500])
        if doc.get("doc_url"):
            lines.append(f"工作文档：{doc['doc_url']}")
        test = bool(g.get("cwd")) and testdirs.is_test_path(g["cwd"], bool(g.get("remote")))
        if test:
            lines.append(f"这是测试会话，测试目录 {g['cwd']} 和它的会话记录会自动清理。")
        elif g.get("session_id"):
            lines.append(f"恢复：cd {g.get('cwd') or '~'} && "
                         f"{remote_agent.kind_resume_command(g.get('kind') or 'claude', g['session_id'])}")
        self.send("\n\n".join(lines), user_id=self.owner)
        if self.style and g.get("chat_id"):
            self.style.on_closing(key, g)  # out of its Lark tags before the group goes; never raises
        ok, _, err = self.api("DELETE", f"/open-apis/im/v1/chats/{g['chat_id']}") if g.get("chat_id") else (True, 0, "")
        g["status"] = "closed"
        g["closed"] = int(self.clock())
        if g.get("chat_id"):
            levels.forget(g["chat_id"], root=self.poster.root)
        g["dissolve"] = "ok" if ok else f"failed: {err}"
        try:  # the task stays on its line (spawn_session.py --history reads it), the exit noted after it
            line = registry.find(g["name"], g.get("workspace_id") or "", self.registry_path) or {}
            registry.upsert(line.get("name") or g["name"], doing=registry.exit_doing(line.get("doing"), ok),
                            path=self.registry_path)
        except OSError:
            pass
        self.bindings.pop(key, None)
        self.tails.pop(key, None)
        self.save()
        if test:
            snapshot = dict(g)
            self.background(lambda: self._cleanup_test(key, snapshot))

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
        rows = []
        for key, g in sorted(self.groups.items()):
            if g.get("status") not in ("active", "paused"):
                continue
            link = g.get("share_link") or self._share_link(g)
            doc = common.read_json(HERE / "workdocs" / (re.sub(r"[^\w.-]", "_", g["name"]) + ".json"), {})
            name = f"[{g.get('group_name') or g['name']}]({link})" if link else (g.get("group_name") or g["name"])
            extra = f" · [工作文档]({doc['doc_url']})" if doc.get("doc_url") else ""
            rows.append(f"· {name}{'（已停用）' if g['status'] == 'paused' else ''}{extra}")
        return "会话群：\n" + "\n".join(rows) if rows else "现在没有会话群。"

    def _share_link(self, g):
        ok, data, _ = self.api("POST", f"/open-apis/im/v1/chats/{g['chat_id']}/link", data={"validity_period": "permanently"})
        link = (data or {}).get("share_link") if ok else None
        if link:
            g["share_link"] = link
        return link

    def set_grouped(self, name: str, on: bool) -> str:
        with self.lock:
            key, g = self.by_name(name)
            if on:
                if g and g.get("status") == "paused":
                    g["status"] = "active"
                    self.save()
                    return f"{name} 的群已恢复转发。"
                if g and g.get("status") == "active":
                    return f"{name} 已经有群了。"
                if not registry.find(name, "", self.registry_path):
                    registry.upsert(name, doing="由 /group 登记", path=self.registry_path)
                self.sync(force=True)
                key, g = self.by_name(name)
                if g and g.get("status") == "active":
                    return f"已给 {name} 建群。"
                return f"没找到在线的会话 {name}（要在 herdr 白名单工作区里），或建群还在排队。"
            if not g:
                return f"没有叫 {name} 的会话群。"
            g["status"] = "paused"
            self.save()
            return f"{name} 的群已停用，不再转发。/group {name} 可以恢复。"

    def catch_up(self, since_ms: int, seen: Callable[[str], bool]) -> int:
        """Pull recent history of every active group; feed unseen messages through handle(). Returns count."""
        count = 0
        now_ms = int(self.clock() * 1000)
        with self.lock:
            active_items = [(key, dict(g)) for key, g in self.active().items()]
        for key, g in active_items:
            params = {"container_id_type": "chat", "container_id": g["chat_id"],
                      "start_time": str(max(0, since_ms // 1000 - 30 * 60)), "sort_type": "ByCreateTimeAsc",
                      "page_size": 50}
            ok, data, err = self.api("GET", "/open-apis/im/v1/messages", params=params)
            if not ok:
                self.log(f"group catch-up {key} failed: {err}")
                continue
            for item in (data or {}).get("items") or []:
                ev = history_to_event(dict(item, chat_id=g["chat_id"]))
                if ev["deleted"] or ev["sender_id"] in (self.bot_open_id, common.setting("APP_ID")):
                    continue  # history lists our own bot messages with the app id as sender
                if not seen(ev["message_id"]):
                    continue
                created = int(ev.get("create_time") or now_ms)
                if now_ms - created > 24 * 3600 * 1000:
                    self.log(f"skip stale group message {ev['message_id']}")
                    continue
                stamp = time.strftime("%H:%M", time.localtime(created / 1000))
                self.handle(ev, caught_up=f"补收：{stamp} 发的这条。")
                count += 1
        return count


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
