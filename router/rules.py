"""Group rules. Pure logic: no Lark or herdr calls, so every rule has an offline test.

- Only @bot counts as work, from anyone (you, colleagues, colleagues' bots). Not-from-you text gets 【来自 名字】.
- Two exceptions for you only: slash commands without @, and voice when you are the only human in the group.
- Bots may only send text tasks: no keys, menus or slash commands. More than 8 bot tasks in 10 min pauses bots for
  30 min (the owner is told; /bots on resumes early). Unknown sender types are treated as bots.
- Destructive commands (/exit, /clear, /bots) are owner-only.
"""
import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

OWNER_ONLY = {"exit", "bots", "input", "discard", "model", "effort", "passthrough:/clear", "move-herdr"}
# Claude Code's own /model and /effort also save the choice as the default for every new session: never passed
# through; the group's /model and /effort relaunch just this session (groups.GroupManager._switch).
NO_PASSTHROUGH = {"model", "effort"}
KEY_ALIASES = {"escape": "esc", "return": "enter", "spc": "space"}
ALLOWED_KEYS = {"up", "down", "left", "right", "enter", "esc", "tab", "shift+tab", "space", "backspace", "y", "n",
                *"123456789"}


@dataclass
class Decision:
    kind: str                     # ignore | task | command | keys | type | voice | reject
    text: str = ""
    command: str = ""
    arg: str = ""
    keys: List[str] = field(default_factory=list)
    human: bool = False
    owner: bool = False
    mention_back: Optional[str] = None
    reason: str = ""


def _trim(lines: List[str]) -> str:
    """Drop blank lines at both ends and trailing spaces; keep everything inside a line (code indentation)."""
    lines = [l.rstrip() for l in lines]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if lines:
        lines[0] = lines[0].lstrip()  # where the @mention usually was
    return "\n".join(lines)


def strip_mentions(text: str, mentions: List[dict]) -> str:
    for m in mentions or []:
        for token in (m.get("key"), f"@{m.get('name')}" if m.get("name") else None):
            if token:
                text = text.replace(token, " ")
    return _trim(text.splitlines())


# lark-cli renders a picture inside a rich-text (post) message as Markdown: ![Image](img_v3_...). The pictures are
# fetched separately by message id; the placeholder must go, or a prompt starting with "!" puts Claude Code's input
# box into shell mode and the message runs as a shell command.
_IMAGE_PLACEHOLDER = re.compile(r"!?\[[^\]\n]*\]\(img_[^)\s]*\)")


def strip_image_placeholders(text: str) -> str:
    if "](img_" not in (text or ""):
        return text
    out = []
    for line in text.splitlines():
        if _IMAGE_PLACEHOLDER.search(line):
            line = " ".join(_IMAGE_PLACEHOLDER.sub(" ", line).split())
            if not line:
                continue  # a line that only held pictures
        out.append(line)
    return _trim(out)


def shell_safe(text: str) -> str:
    """Text typed into a Claude Code input box never starts with "!" (that switches the box to shell mode)."""
    stripped = (text or "").lstrip()
    return "！" + stripped[1:] if stripped.startswith("!") else text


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
    body = text.strip()
    if body.startswith("//"):
        if body[2:].split()[:1] and body[2:].split()[0].lower() in NO_PASSTHROUGH:
            return Decision("reject", reason="Claude Code 自己的 /model、/effort 会顺带改掉所有新会话的默认值，不转发。"
                                             "请用不带双斜杠的 /model、/effort：只改这个会话。")
        return Decision("command", command="passthrough:" + body[1:].split()[0].lower(), arg=body[1:])
    head, _, arg = body[1:].partition(" ")
    head = head.lower()
    arg = arg.strip()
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
    if head == "type":
        if not arg:
            return Decision("reject", reason="用法：/type 内容")
        return Decision("type", text=arg, command="type")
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
    if head == "input":
        if arg.lower() not in ("on", "off"):
            return Decision("reject", reason="用法：/input on 或 /input off")
        return Decision("command", command="input", arg=arg.lower())
    return Decision("command", command="passthrough:/" + head, arg=body)


def decide(ev: dict, *, owner: str, bot_open_id: str, bot_name: str, humans_in_group: int) -> Decision:
    sender = ev.get("sender_id") or ""
    if bot_open_id and sender == bot_open_id:
        return Decision("ignore", reason="own message")
    human = ev.get("sender_type") == "user"
    is_owner = human and sender == owner
    mentions = ev.get("mentions") or []
    at_bot = mentions_bot(mentions, bot_open_id, bot_name)
    raw = strip_mentions(ev.get("content") or "", mentions)
    text = strip_image_placeholders(raw)
    mtype = ev.get("message_type")
    if mtype == "post" and not text and raw:  # "@bot + picture" with no words: hold the picture like an image message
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
    if not at_bot:
        if is_owner and mtype in ("text", "post") and text.startswith("/"):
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
    elif text.startswith("/"):
        d = parse_command(text)
    elif parse_choice(text):
        d = Decision("keys", keys=[parse_choice(text)], command="choose", text=text)
    else:
        if not text:
            return Decision("ignore", reason="empty mention")
        return Decision("task", text=text, human=human, owner=is_owner, mention_back=sender if human else None)

    d.human, d.owner = human, is_owner
    if not human and d.kind != "task":
        return Decision("reject", reason="机器人只能派文字任务，不能按键、选菜单或发斜杠命令")
    if d.kind == "command" and (d.command in OWNER_ONLY) and not is_owner:
        return Decision("reject", reason="这个命令只有群主本人能用")
    return d


class BotLimiter:
    """Per-group limit for bot-dispatched tasks."""

    def __init__(self, limit=8, window=600, pause=1800, clock=time.time):
        self.limit, self.window, self.pause, self.clock = limit, window, pause, clock
        self.hits: Dict[str, List[float]] = {}
        self.paused_until: Dict[str, float] = {}
        self.disabled: Dict[str, bool] = {}

    def check(self, chat_id: str) -> str:
        """'ok' | 'paused_now' (just tripped: tell the owner) | 'paused' | 'disabled'"""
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
        self.disabled[chat_id] = not on
        if on:
            self.paused_until.pop(chat_id, None)
            self.hits.pop(chat_id, None)

    def state(self):
        return {"paused_until": self.paused_until, "disabled": self.disabled}

    def load(self, state):
        self.paused_until = dict((state or {}).get("paused_until") or {})
        self.disabled = dict((state or {}).get("disabled") or {})
