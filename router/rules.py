"""Group rules. Pure logic: no Lark or herdr calls, so every rule has an offline test.

- Only @bot counts as work, from anyone (you, colleagues, colleagues' bots). Not-from-you text gets 【来自 名字】.
- Two exceptions for you only: slash commands without @, and voice when you are the only human in the group.
- Colleagues in local groups may only send plain text tasks (no attachments, keys, menu approvals, /type, slash
  commands, /status, /screen, or /help).
- Bots may only send text tasks: no keys, menus, attachments or slash commands. More than 8 bot tasks in 10 min
  pauses bots for 30 min (the owner is told; /bots on resumes early). Unknown sender types are treated as bots.
- All bridge commands, terminal controls, menu approvals and attachments are owner-only.
"""
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

import remote_agent

OWNER_ONLY = {"exit", "bots", "input", "discard", "model", "effort", "move-herdr", "status", "screen", "help",
              "uncertain", "passthrough:/clear"}
# Claude Code's own /model and /effort also save the choice as the default for every new session: never passed
# through; the group's /model and /effort relaunch just this session (groups.GroupManager._switch).
NO_PASSTHROUGH = {"model", "effort"}
KEY_ALIASES = {"escape": "esc", "return": "enter", "spc": "space"}
ALLOWED_KEYS = {"up", "down", "left", "right", "enter", "esc", "tab", "shift+tab", "space", "backspace", "y", "n",
                *"123456789"}
READ_ONLY_COMMANDS = {"status", "screen", "help"}


@dataclass
class Decision:
    kind: str                     # ignore | task | command | keys | type | voice | image | file | reject
    text: str = ""
    command: str = ""
    arg: str = ""
    keys: List[str] = field(default_factory=list)
    human: bool = False
    owner: bool = False
    mention_back: Optional[str] = None
    reason: str = ""


def _trim(lines: List[str]) -> str:
    """Drop blank lines at both ends and trailing spaces/tabs; keep control chars and code indentation intact."""
    lines = [l.rstrip(" \t") for l in lines]
    while lines and not lines[0].strip(" \t"):
        lines.pop(0)
    while lines and not lines[-1].strip(" \t"):
        lines.pop()
    if lines:
        lines[0] = lines[0].lstrip(" \t")  # where the @mention usually was
    return "\n".join(lines)


def _strip_mentions_raw(text: str, mentions: List[dict]) -> str:
    """Normalize CRLF->LF and remove @mention tokens without trimming trailing tabs, newlines, or blank lines."""
    text = (text or "").replace("\r\n", "\n")
    for m in mentions or []:
        for token in (m.get("key"), f"@{m.get('name')}" if m.get("name") else None):
            if token:
                text = text.replace(token, " ")
    return text


def strip_mentions(text: str, mentions: List[dict]) -> str:
    return _trim(_strip_mentions_raw(text, mentions).split("\n"))


# lark-cli renders a picture inside a rich-text (post) message as Markdown: ![Image](img_v3_...). The pictures are
# fetched separately by message id; the placeholder must go, or a prompt starting with "!" puts Claude Code's input
# box into shell mode and the message runs as a shell command.
_IMAGE_PLACEHOLDER = re.compile(r"!?\[[^\]\n]*\]\(img_[^)\s]*\)")
_SPACES = re.compile(r" +")


def has_image_placeholder(text: str) -> bool:
    return "](img_" in (text or "") and bool(_IMAGE_PLACEHOLDER.search(text or ""))


def strip_image_placeholders(text: str) -> str:
    if "](img_" not in (text or ""):
        return text
    out = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if _IMAGE_PLACEHOLDER.search(line):
            line = _SPACES.sub(" ", _IMAGE_PLACEHOLDER.sub(" ", line)).strip(" ")
            if not line:
                continue  # a line that only held pictures
        out.append(line)
    return _trim(out)


def shell_safe(text: str) -> str:
    """Text typed into a Claude Code input box never starts with "!" (that switches the box to shell mode)."""
    return remote_agent.shell_safe(text)


def is_owner_only(d: Decision, *, blocked: Optional[bool] = None) -> bool:
    """Whether executing this decision requires the group owner."""
    if d.kind in ("type", "voice", "image", "file"):
        return True
    if d.kind == "command":
        return d.command in OWNER_ONLY or d.command.startswith("passthrough:") or True
    if d.kind == "keys":
        if d.command == "choose":
            return True if blocked is None else bool(blocked)
        return True
    return False


def catchup_refusal(d: Decision, *, remote: bool) -> Optional[str]:
    """Reason to refuse replaying a historical message during catch-up, or None when replay is permitted."""
    if d.kind in ("ignore", "reject"):
        return None
    if d.kind == "command" and (d.command in READ_ONLY_COMMANDS or (d.command in ("model", "effort", "uncertain") and not d.arg)):
        return None
    if remote:
        if d.kind == "command" and d.command == "move-herdr":
            return "这条是断线或重启期间发的，不补执行。需要的话请再发一次 /move-herdr。"
        return "这条是断线或重启期间发的，远端会话不补执行。请先发 /status 看看现在的状态，需要的话再发一次。"
    if d.kind in ("keys", "type"):
        return "这条是断线或重启期间发的按键/菜单操作，不自动补执行。请先发 /status 确认当前状态后重新操作。"
    if d.kind == "command":
        return "这条是断线或重启期间发的控制命令，不自动补执行。请先发 /status 确认当前状态后重新发送。"
    return None


DM_CONTROL_COMMANDS = frozenset({"/new", "/cancel", "/stop", "/group", "/ungroup", "/approved"})


def dm_catchup_refusal(head: str, arg: str, raw: str = "", *,
                       renew_words=(), approved_words=(), has_approval_wait: bool = False) -> Optional[str]:
    """Reason to refuse replaying a historical DM control or approval command during catch-up, or None."""
    h = (head or "").strip().lower()
    a = (arg or "").strip()
    r = (raw or "").strip()
    rl = r.lower()
    if h in DM_CONTROL_COMMANDS:
        return f"这条是断线或重启期间发的控制命令（{h}），不自动补执行。如需执行请重新发送。"
    if h == "/frontdesk" and a:
        return "这条是断线或重启期间发的前台切换命令（/frontdesk），不自动补执行。如需切换请重新发送。"
    if rl and renew_words and rl in {str(w).strip().lower() for w in renew_words if w}:
        return "这条是断线或重启期间发的重新认证命令，不自动补执行。如需发起认证请重新发送。"
    if has_approval_wait and r and approved_words and r in approved_words:
        return "这条是断线或重启期间发的批准确认，不自动补执行。请确认当前状态后重新发送。"
    return None


def _type_rejection_reason(code: str) -> str:
    if code == "shell_mode_refused":
        return "/type 不能发送以 ! 开头的 shell 指令。"
    if code == "model_command_refused":
        return "换模型或推理强度请直接发 /model、/effort（不用 @，仅群主）。"
    if code == "slash_command_refused":
        return "/type 仅用于菜单自定义文本，不能发送斜杠命令。"
    if code == "control_characters":
        return "/type 不能包含换行、制表符或控制字符。"
    return "用法：/type 内容"


def mentions_bot(mentions: List[dict], bot_open_id: str, bot_name: str) -> bool:
    for m in mentions or []:
        if bot_open_id and m.get("id") == bot_open_id:
            return True
        if not bot_open_id and bot_name and m.get("name") == bot_name:
            return True
    return False


CN_DIGITS = {"一": "1", "二": "2", "两": "2", "三": "3", "四": "4", "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}
CHOICE_RE = re.compile(r"^(?:选择?|选第|第)?\s*第?\s*([1-9一二两三四五六七八九])\s*(?:项|个|号|个选项)?\s*[。.!！]?$")


def parse_choice(text: str) -> Optional[str]:
    """'2', '选2', '第2项', '选第二项' -> '2' (menu choice); anything else -> None."""
    m = CHOICE_RE.match(text.strip())
    if not m:
        return None
    return CN_DIGITS.get(m.group(1), m.group(1))


def parse_keys(arg: str) -> Optional[List[str]]:
    keys = []
    for raw in arg.split():
        k = KEY_ALIASES.get(raw.lower(), raw.lower())
        if k not in ALLOWED_KEYS:
            return None
        keys.append(k)
    return keys or None


def parse_command(text: str) -> Decision:
    raw_body = (text or "").replace("\r\n", "\n").strip(" ")
    if raw_body.startswith("//"):
        body = raw_body.strip(" \t\n")
        if body[2:].split()[:1] and body[2:].split()[0].lower() in NO_PASSTHROUGH:
            return Decision("reject", reason="Claude Code 自己的 /model、/effort 会顺带改掉所有新会话的默认值，不转发。"
                                             "请用不带双斜杠的 /model、/effort：只改这个会话。")
        return Decision("command", command="passthrough:" + body[1:].split()[0].lower(), arg=body[1:])
    head_part, sep, raw_arg = raw_body[1:].partition(" ")
    head = head_part.strip(" \t\n").lower()
    if head == "type":
        # Preserve tabs/newlines inside /type payloads so sanitize_terminal_text(action="type") rejects them.
        type_arg = raw_arg.strip(" ") if sep else head_part[4:]
        if not type_arg or not type_arg.strip(" "):
            return Decision("reject", reason="用法：/type 内容")
        return Decision("type", text=type_arg, command="type")
    body = raw_body.strip(" \t\n")
    head, _, arg = body[1:].partition(" ")
    head = head.lower()
    arg = arg.strip(" \t")
    if head in ("status", "screen", "exit", "help"):
        return Decision("command", command=head, arg=arg)
    if head == "esc":
        return Decision("keys", keys=["esc"], command="esc")
    if head == "enter":
        return Decision("keys", keys=["enter"], command="enter")
    if head == "keys":
        keys = parse_keys(arg)
        if not keys:
            return Decision("reject", reason="只允许方向键、Enter、Escape、Tab、shift+tab、Space、Backspace、1–9、y、n")
        return Decision("keys", keys=keys, command="keys")
    if head == "bots":
        if arg.lower() not in ("on", "off"):
            return Decision("reject", reason="用法：/bots on 或 /bots off")
        return Decision("command", command="bots", arg=arg.lower())
    if head == "discard":
        return Decision("command", command="discard")
    if head in ("move-herdr", "move_herdr", "moveherdr"):  # a remote session in a bare ssh window -> herdr
        return Decision("command", command="move-herdr")
    if head in ("model", "effort"):
        return Decision("command", command=head, arg=arg)
    if head == "uncertain":
        return Decision("command", command="uncertain", arg=arg)
    if head == "input":
        if arg.lower() not in ("on", "off"):
            return Decision("reject", reason="用法：/input on 或 /input off")
        return Decision("command", command="input", arg=arg.lower())
    return Decision("command", command="passthrough:/" + head, arg=body)


_TYPE_CMD = re.compile(r"^[ \t\n]*/type(?=$|[ \t\n])", re.I)


def decide(ev: dict, *, owner: str, bot_open_id: str, bot_name: str, humans_in_group: int) -> Decision:
    sender = ev.get("sender_id") or ""
    if bot_open_id and sender == bot_open_id:
        return Decision("ignore", reason="own message")
    human = ev.get("sender_type") == "user"
    is_owner = human and sender == owner
    mentions = ev.get("mentions") or []
    at_bot = mentions_bot(mentions, bot_open_id, bot_name)
    raw_untrimmed = _strip_mentions_raw(ev.get("content") or "", mentions)
    has_ctrl = bool(remote_agent._CTRL.search(raw_untrimmed))
    raw = _trim(raw_untrimmed.split("\n"))
    text = strip_image_placeholders(raw)
    mtype = ev.get("message_type")
    if mtype == "post" and not text and raw:  # "@bot + picture" with no words: hold the picture like an image message
        if has_ctrl and (at_bot or is_owner):
            return Decision("reject", reason="内容包含不允许的控制字符，这条没有打进去。", human=human, owner=is_owner)
        return Decision("image", human=True, owner=True) if is_owner else Decision(
            "ignore", reason="image not from the owner")

    if mtype == "image":  # a picture cannot @ anyone: the owner's wait for the owner's next task
        return Decision("image", human=True, owner=True) if is_owner else Decision(
            "ignore", reason="image not from the owner")
    if mtype == "file":  # same for a file
        return Decision("file", human=True, owner=True) if is_owner else Decision(
            "ignore", reason="file not from the owner")
    if mtype == "media":  # video: not taken (by design), but never silently
        return Decision("reject", reason="暂不支持视频，这条没有转交。", human=True, owner=True) if is_owner else Decision(
            "ignore", reason="video not from the owner")
    raw_is_type = bool(mtype in ("text", "post") and _TYPE_CMD.match(raw_untrimmed))
    if not at_bot:
        if is_owner and mtype in ("text", "post") and (raw_is_type or text.startswith("/") or raw.startswith("/")):
            if has_ctrl or remote_agent._CTRL.search(text):
                return Decision("reject", reason="内容包含不允许的控制字符，这条没有打进去。", human=human, owner=is_owner)
            if raw_is_type and ("\n" in raw_untrimmed or "\t" in raw_untrimmed):
                return Decision("reject", reason=_type_rejection_reason("control_characters"), human=human, owner=is_owner)
            d = parse_command(text)
        elif is_owner and mtype == "audio" and humans_in_group <= 1:
            return Decision("voice", human=True, owner=True)
        else:
            return Decision("ignore", reason="not addressed to the bot")
    elif mtype == "audio":
        return Decision("voice", human=human, owner=is_owner) if is_owner else Decision(
            "reject", reason="语音只接受群主本人")
    elif mtype not in ("text", "post"):
        return Decision("reject", reason=f"目前只接受文字（收到的是 {mtype}）")
    elif has_ctrl or remote_agent._CTRL.search(text):
        return Decision("reject", reason="内容包含不允许的控制字符，这条没有打进去。", human=human, owner=is_owner)
    elif raw_is_type or text.startswith("/"):
        if raw_is_type:
            if not human:
                return Decision("reject", reason="机器人只能派文字任务，不能按键、选菜单或发斜杠命令", human=False, owner=False)
            if not is_owner:
                return Decision("reject", reason="这个命令只有群主本人能用", human=human, owner=False)
            if "\n" in raw_untrimmed or "\t" in raw_untrimmed:
                return Decision("reject", reason=_type_rejection_reason("control_characters"), human=human, owner=is_owner)
        d = parse_command(text)
    elif parse_choice(text):
        d = Decision("keys", keys=[parse_choice(text)], command="choose", text=text,
                     mention_back=sender if human else None)
    else:
        if not text:
            return Decision("ignore", reason="empty mention")
        return Decision("task", text=text, human=human, owner=is_owner, mention_back=sender if human else None)

    d.human, d.owner = human, is_owner
    if not human and d.kind != "task":
        return Decision("reject", reason="机器人只能派文字任务，不能按键、选菜单或发斜杠命令", human=False, owner=False)
    if not is_owner and is_owner_only(d, blocked=False):
        return Decision("reject", reason="这个命令只有群主本人能用", human=human, owner=False)
    if d.kind == "type":
        if "\n" in raw_untrimmed or "\t" in raw_untrimmed:
            return Decision("reject", reason=_type_rejection_reason("control_characters"), human=human, owner=is_owner)
        try:
            d.text = remote_agent.sanitize_terminal_text(d.text, action="type")
        except ValueError as exc:
            return Decision("reject", reason=_type_rejection_reason(str(exc)), human=human, owner=is_owner)
    if d.kind == "command" and d.command.startswith("passthrough:") and remote_agent._CTRL.search(d.arg or ""):
        return Decision("reject", reason="内容包含不允许的控制字符，这条没有打进去。", human=human, owner=is_owner)
    return d


class BotLimiter:
    """Per-group limit for bot-dispatched tasks."""

    def __init__(self, limit=8, window=600, pause=1800, clock=time.time):
        self.limit, self.window, self.pause, self.clock = limit, window, pause, clock
        self._lock = threading.Lock()
        self.hits: Dict[str, List[float]] = {}
        self.paused_until: Dict[str, float] = {}
        self.disabled: Dict[str, bool] = {}

    def check(self, chat_id: str) -> str:
        """'ok' | 'paused_now' (just tripped: tell the owner) | 'paused' | 'disabled'"""
        with self._lock:
            now = self.clock()
            if self.disabled.get(chat_id):
                return "disabled"
            if self.paused_until.get(chat_id, 0) > now:
                return "paused"
            hits = [t for t in self.hits.get(chat_id, []) if now - t < self.window] + [now]
            self.hits[chat_id] = hits
            if len(hits) > self.limit:
                self.paused_until[chat_id] = now + self.pause
                self.hits[chat_id] = []
                return "paused_now"
            return "ok"

    def set(self, chat_id: str, on: bool) -> None:
        with self._lock:
            self.disabled[chat_id] = not on
            if on:
                self.paused_until.pop(chat_id, None)
                self.hits.pop(chat_id, None)

    def state(self):
        with self._lock:
            return {"paused_until": dict(self.paused_until), "disabled": dict(self.disabled)}

    def load(self, state):
        with self._lock:
            self.paused_until = dict((state or {}).get("paused_until") or {})
            self.disabled = dict((state or {}).get("disabled") or {})
