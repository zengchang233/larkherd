"""Pairing the server bot with its owner.

The same person has a different open_id under every Lark app, so the server bot cannot reuse the Mac bot's. After
server_bot_setup.py has stored the new bot's credentials, it shows a one-time 8-digit code in the Mac Terminal (valid
30 minutes) and stores only a salted hash of it on the server (remote_agent.pairing_setup). The user sends the code to the
new bot in a private chat; the leader checks it here and writes the sender's open_id to server-owner.json, which the
server's config.py reads as USER_OPEN_ID. Until then groups stay off and only code-shaped messages are looked at.

Wrong, expired and used-up codes all get the same neutral answer. A code takes MAX_ATTEMPTS tries in total, then it
is spent; answers to the same sender are spaced (REPLY_EVERY) so nobody can probe quickly.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import unicodedata
from pathlib import Path

CODE_LEN = 8
VALID_FOR = 30 * 60
MAX_ATTEMPTS = 5
REPLY_EVERY = 10          # seconds between two answers to the same sender while unpaired
PAIRING = Path(".config") / "lark-bridge" / "server-pairing.json"
OWNER = Path(".config") / "lark-bridge" / "server-owner.json"
_CODEISH = re.compile(r"^[\d\s\-－—_.]{%d,24}$" % CODE_LEN)

PAIRED = ("配对好了：以后这个机器人只听你的。服务器上会话的群这就打开，私信我可以派活、开会话（发 /help 看用法）。")
NEUTRAL = ("配对码不对或已经失效。请在 Mac 终端运行 server_bot_setup.py --pair 拿一个新码（30 分钟内有效），"
           "再把 8 位数字发给我。")
NOT_PAIRED = "这个机器人还没配对。请把 Mac 终端里显示的 8 位配对码发给我。"


def digest(salt: str, code: str) -> str:
    return hashlib.sha256((salt + ":" + code).encode()).hexdigest()


def issue(now=None, rand=secrets.randbelow):
    """-> (code shown to the user, record that goes to the server: salt, hash, expires)."""
    now = time.time() if now is None else now
    code = "".join(str(rand(10)) for _ in range(CODE_LEN))
    salt = secrets.token_hex(16)
    return code, {"salt": salt, "hash": digest(salt, code), "expires": int(now) + VALID_FOR}


def shown(code: str) -> str:
    return code[:4] + " " + code[4:]


def normalize(text: str):
    """The 8 digits of a code-shaped message ("1234 5678", "１２３４-５６７８"), else None."""
    text = (text or "").strip()
    if not _CODEISH.match(text):
        return None
    digits = "".join(str(unicodedata.digit(c)) for c in text if unicodedata.category(c) == "Nd")
    return digits if len(digits) == CODE_LEN else None


def _write_private(path: Path, obj):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = Path(str(path) + f".{os.getpid()}.part")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


def read_owner(home) -> str:
    try:
        return json.loads((Path(home) / OWNER).read_text()).get("open_id") or ""
    except (OSError, ValueError, AttributeError):
        return ""


class Desk:
    """The leader's side: one call per private message while no owner is paired."""

    def __init__(self, home=None, clock=time.time):
        self.home, self.clock = Path(home or Path.home()), clock
        self.last_reply = {}   # sender -> when we last answered

    def _answer(self, sender, text):
        now = self.clock()
        if now - self.last_reply.get(sender, -1e9) < REPLY_EVERY:
            return None  # quiet: no quick probing, no echo storms
        self.last_reply[sender] = now
        return text

    def check(self, sender: str, chat_id: str, text: str):
        """-> (outcome, reply or None). outcome: paired | wrong | not_code | no_sender."""
        if not isinstance(sender, str) or not sender.startswith("ou_"):
            return "no_sender", None
        code = normalize(text)
        if code is None:
            return "not_code", self._answer(sender, NOT_PAIRED)
        path = self.home / PAIRING
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            rec = None
        ok = False
        if isinstance(rec, dict) and isinstance(rec.get("salt"), str) and isinstance(rec.get("hash"), str):
            attempts = int(rec.get("attempts") or 0)
            live = self.clock() < float(rec.get("expires") or 0) and attempts < MAX_ATTEMPTS
            ok = live and hmac.compare_digest(digest(rec["salt"], code), rec["hash"])
            if not ok:
                rec["attempts"] = attempts + 1
                try:
                    _write_private(path, rec)
                except OSError:
                    pass
        if not ok:
            return "wrong", self._answer(sender, NEUTRAL)
        _write_private(self.home / OWNER, {"open_id": sender, "chat_id": chat_id, "paired_at": int(self.clock())})
        try:
            path.unlink()  # one use only
        except OSError:
            pass
        return "paired", PAIRED
