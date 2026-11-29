"""Pairing the server bot with its owner.

The same person has a different open_id under every Lark app, so the server bot cannot reuse the Mac bot's. A one-time
8-digit code (valid 30 minutes) is shown in the install terminal and only its salted hash is stored on the server. The
user sends the code to the bot in a private chat; the leader verifies it under the shared server-pairing.lock and writes
the owner's open_id to server-owner.json before unlinking the code file.

Wrong, expired, throttled, and exhausted codes all receive the same neutral answer, subject to persistent per-sender and
global reply rate limits. Security-file errors fail closed and never invite automatic re-pairing.
"""
import contextlib
import errno
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import time
import unicodedata
from pathlib import Path

import server_frontdesk_exec as sfx

CODE_LEN = 8
VALID_FOR = 30 * 60
MAX_ATTEMPTS = 5
SENDER_INTERVAL = 10
MAX_GLOBAL_ATTEMPTS = 50
WINDOW_SECONDS = 60
MAX_WINDOW_ATTEMPTS = 10
MAX_SENDERS = 50

REPLY_EVERY = 10          # seconds between two answers to the same sender while unpaired
REPLY_WINDOW = 60
MAX_GLOBAL_REPLIES = 10
MAX_RATE_SENDERS = 64
RATE_PRUNE_AFTER = 1800
FUTURE_CLOCK_TOLERANCE = 5

SECURITY_MAX_BYTES = 16384
MAX_TIMESTAMP = 253402300799

PAIRING = Path(".config") / "lark-bridge" / "server-pairing.json"
OWNER = Path(".config") / "lark-bridge" / "server-owner.json"
RATE = Path(".config") / "lark-bridge" / "server-pairing-rate.json"
PAIRING_LOCK = Path(".config") / "lark-bridge" / "server-pairing.lock"

_CODEISH = re.compile(r"^[\d\s\-－—_.]{%d,24}$" % CODE_LEN)
_OWNER_OPEN_ID = re.compile(r"^ou_[A-Za-z0-9_]{1,128}$")
_OWNER_CHAT_ID = re.compile(r"^oc_[A-Za-z0-9_]{1,128}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

PAIRED = "配对好了：以后这个机器人只听你的。服务器上会话的群这就打开，私信我可以派活、开会话（发 /help 看用法）。"
NEUTRAL = ("配对码不对或已经失效。请在安装桥的 Linux 终端、原安装目录运行 `python3 install.py --platform linux --pair` "
           "获取新码，再在 30 分钟内发送 8 位数字。")
NOT_PAIRED = "这个机器人还没配对。请把安装终端中显示的 8 位配对码发给我。"

_PAIRING_V1_KEYS = frozenset({
    "version", "salt", "hash", "issued_at", "expires",
    "attempts", "legacy_attempts", "window", "window_attempts", "senders",
})
_PAIRING_LEGACY_KEYS = frozenset({"salt", "hash", "expires", "attempts"})
_RATE_V1_KEYS = frozenset({"version", "window_start", "replies", "senders"})


def digest(salt: str, code: str) -> str:
    return hashlib.sha256((salt + ":" + code).encode("utf-8")).hexdigest()


def sender_digest(sender: str) -> str:
    return hashlib.sha256(sender.encode("utf-8")).hexdigest()


def issue(now=None, rand=secrets.randbelow):
    """-> (code shown to the user, version-1 pairing record with salted hash and initial zero counters)."""
    now_i = int(time.time() if now is None else now)
    code = "".join(str(rand(10)) for _ in range(CODE_LEN))
    salt = secrets.token_hex(16)
    return code, {
        "version": 1,
        "salt": salt,
        "hash": digest(salt, code),
        "issued_at": now_i,
        "expires": now_i + VALID_FOR,
        "attempts": 0,
        "legacy_attempts": 0,
        "window": 0,
        "window_attempts": 0,
        "senders": {},
    }


def shown(code: str) -> str:
    return code[:4] + " " + code[4:]


def normalize(text: str):
    """The 8 digits of a code-shaped message ("1234 5678", "１２３４-５６７８"), else None."""
    text = (text or "").strip()
    if not _CODEISH.match(text):
        return None
    digits = "".join(str(unicodedata.digit(c)) for c in text if unicodedata.category(c) == "Nd")
    return digits if len(digits) == CODE_LEN else None


def _ensure_pairing_dir(home) -> Path:
    """Create ~/.config (without chmodding an existing one) and verify/create 0700 ~/.config/lark-bridge."""
    home_p = Path(home)
    cfg = home_p / ".config"
    if cfg.is_symlink():
        raise PermissionError("unsafe_config_dir")
    if not cfg.exists():
        cfg.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not cfg.is_dir():
        raise PermissionError("unsafe_config_dir")
    lb = cfg / "lark-bridge"
    sfx.ensure_private_dir(lb, create_parents=False)
    return lb


@contextlib.contextmanager
def pairing_lock(home):
    """Process-local mutex + blocking flock on ~/.config/lark-bridge/server-pairing.lock."""
    lb = _ensure_pairing_dir(home)
    lock_path = lb / "server-pairing.lock"
    with sfx.secure_file_lock(lock_path, shared=False, check_parent_private=True, create_parent=False):
        yield lock_path


def _canonical_json_bytes(obj: dict) -> bytes:
    return (json.dumps(obj, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def _fsync_dir(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_private(path: Path, obj: dict) -> None:
    sfx.secure_write_atomic(path, _canonical_json_bytes(obj), mode=0o600, check_parent_private=True)


def validate_owner_record(obj) -> bool:
    if not isinstance(obj, dict):
        return False
    keys = set(obj.keys())
    if keys == {"open_id", "chat_id", "paired_at"}:
        pass
    elif keys == {"version", "open_id", "chat_id", "paired_at"}:
        if not sfx.is_strict_int(obj.get("version")) or obj["version"] != 1:
            return False
    else:
        return False
    oid, cid, pat = obj.get("open_id"), obj.get("chat_id"), obj.get("paired_at")
    return (isinstance(oid, str) and bool(_OWNER_OPEN_ID.fullmatch(oid))
            and isinstance(cid, str) and bool(_OWNER_CHAT_ID.fullmatch(cid))
            and sfx.is_strict_int(pat) and 0 <= pat <= MAX_TIMESTAMP)


def read_owner_status(home):
    """Securely read ~/.config/lark-bridge/server-owner.json without following links.
    Returns (status, record_or_None, reason) where status is 'ok' | 'missing' | 'unsafe' | 'invalid' | 'unreadable'."""
    home_p = Path(home)
    cfg = home_p / ".config"
    if cfg.is_symlink():
        return "unsafe", None, "unsafe_config_dir"
    st, obj, reason = sfx.secure_read_json(
        home_p / OWNER,
        max_bytes=SECURITY_MAX_BYTES,
        max_depth=sfx.JSON_MAX_DEPTH,
        require_mode=0o600,
        check_parent_private=True,
    )
    if st != "ok":
        return st, None, reason
    if not validate_owner_record(obj):
        return "invalid", None, "bad_owner_schema"
    return "ok", obj, ""


def cleanup_residual_code(home):
    """Safely remove a residual regular 0600 current-UID server-pairing.json once owner exists.
    Leaves unsafe residual files untouched and reports them. Returns (clean_ok, status)."""
    code_path = Path(home) / PAIRING
    try:
        st = os.lstat(code_path)
    except FileNotFoundError:
        return True, "missing"
    except OSError:
        return False, "unreadable"
    if (stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600):
        return False, "residual_code_unsafe"
    try:
        os.unlink(code_path)
    except FileNotFoundError:
        return True, "missing"
    except OSError:
        return False, "unlink_failed"
    _fsync_dir(code_path.parent)
    return True, "removed"


def recover_and_read_owner(home):
    """Read authoritative owner state under the shared server-pairing.lock and clean up any valid residual code file.
    Returns (status, record_or_None, reason) where status is 'ok' | 'missing' | 'unsafe' | 'invalid' | 'unreadable'."""
    home_p = Path(home)
    cfg = home_p / ".config"
    if cfg.is_symlink():
        return "unsafe", None, "unsafe_config_dir"
    lb = cfg / "lark-bridge"
    # If the managed directory does not exist at all yet, owner is genuinely absent without creating state eagerly.
    if not lb.exists() and not lb.is_symlink():
        return "missing", None, "missing"
    try:
        with pairing_lock(home_p):
            st, rec, reason = read_owner_status(home_p)
            if st == "ok":
                ok_clean, clean_st = cleanup_residual_code(home_p)
                return "ok", rec, ("" if ok_clean else clean_st)
            return st, None, reason
    except PermissionError as exc:
        return "unsafe", None, str(exc) or "unsafe_pairing_dir"
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return "unsafe", None, "unsafe_pairing_dir"
        return "unreadable", None, str(exc)


def read_owner(home) -> str:
    """Return validated owner open_id when valid, '' when genuinely missing; raise on unsafe/corrupt owner files."""
    st, rec, reason = read_owner_status(home)
    if st == "ok":
        return rec["open_id"]
    if st == "missing":
        return ""
    raise PermissionError(f"owner_file_{st}:{reason}")


def _validate_rate_record(obj) -> bool:
    if not isinstance(obj, dict) or set(obj.keys()) != _RATE_V1_KEYS:
        return False
    if not sfx.is_strict_int(obj.get("version")) or obj["version"] != 1:
        return False
    ws = obj.get("window_start")
    rep = obj.get("replies")
    senders = obj.get("senders")
    if (not sfx.is_strict_int(ws) or not 0 <= ws <= MAX_TIMESTAMP or ws % REPLY_WINDOW != 0
            or not sfx.is_strict_int(rep) or not 0 <= rep <= MAX_GLOBAL_REPLIES
            or not isinstance(senders, dict) or len(senders) > MAX_RATE_SENDERS):
        return False
    for k, v in senders.items():
        if not isinstance(k, str) or not _HEX64.fullmatch(k):
            return False
        if not sfx.is_strict_int(v) or not 0 <= v <= MAX_TIMESTAMP:
            return False
    return True


def _load_rate_locked(home: Path, now_i: int):
    path = home / RATE
    st, obj, reason = sfx.secure_read_json(
        path,
        max_bytes=SECURITY_MAX_BYTES,
        max_depth=sfx.JSON_MAX_DEPTH,
        require_mode=0o600,
        check_parent_private=True,
    )
    if st == "missing":
        return "ok", {"version": 1, "window_start": (now_i // REPLY_WINDOW) * REPLY_WINDOW,
                      "replies": 0, "senders": {}}, ""
    if st != "ok":
        return st, None, reason
    if not _validate_rate_record(obj):
        return "invalid", None, "bad_rate_schema"
    return "ok", obj, ""


def _reserve_reply_locked(home: Path, rate: dict, s_hash: str, now_i: int) -> bool:
    """Apply persistent reply rate limits under pairing_lock. Persists reservation before returning True."""
    cur_win = (now_i // REPLY_WINDOW) * REPLY_WINDOW
    if cur_win < rate["window_start"]:
        return False  # backward clock: suppress replies until recorded window is reached
    if cur_win > rate["window_start"]:
        rate["window_start"] = cur_win
        rate["replies"] = 0
        rate["senders"] = {k: ts for k, ts in rate["senders"].items() if now_i - ts <= RATE_PRUNE_AFTER}
    else:
        # Also prune expired entries on non-backward clock so expired senders free capacity promptly
        rate["senders"] = {k: ts for k, ts in rate["senders"].items()
                           if ts > now_i or now_i - ts <= RATE_PRUNE_AFTER}
    if rate["replies"] >= MAX_GLOBAL_REPLIES:
        return False
    last = rate["senders"].get(s_hash)
    if last is not None:
        if now_i < last or now_i - last < REPLY_EVERY:
            return False
    else:
        if len(rate["senders"]) >= MAX_RATE_SENDERS:
            return False
    rate["replies"] += 1
    rate["senders"][s_hash] = now_i
    _write_private(home / RATE, rate)
    return True


def _validate_pairing_v1(obj, now_i: int):
    if not isinstance(obj, dict) or set(obj.keys()) != _PAIRING_V1_KEYS:
        return False, "bad_keys"
    if not sfx.is_strict_int(obj.get("version")) or obj["version"] != 1:
        return False, "bad_version"
    salt, h, issued_at, expires = obj["salt"], obj["hash"], obj["issued_at"], obj["expires"]
    attempts, legacy_attempts = obj["attempts"], obj["legacy_attempts"]
    window, window_attempts, senders = obj["window"], obj["window_attempts"], obj["senders"]
    if (not isinstance(salt, str) or not _HEX32.fullmatch(salt)
            or not isinstance(h, str) or not _HEX64.fullmatch(h)):
        return False, "bad_hash"
    if (not sfx.is_strict_int(issued_at) or not sfx.is_strict_int(expires)
            or not 0 <= issued_at < expires <= MAX_TIMESTAMP
            or expires - issued_at != VALID_FOR
            or issued_at > now_i + FUTURE_CLOCK_TOLERANCE):
        return False, "bad_times"
    if (not sfx.is_strict_int(attempts) or not 0 <= attempts <= MAX_GLOBAL_ATTEMPTS
            or not sfx.is_strict_int(legacy_attempts) or not 0 <= legacy_attempts <= MAX_GLOBAL_ATTEMPTS
            or not sfx.is_strict_int(window) or window < 0
            or not sfx.is_strict_int(window_attempts) or not 0 <= window_attempts <= MAX_WINDOW_ATTEMPTS):
        return False, "bad_counters"
    max_window = max(0, (expires - 1 - issued_at) // WINDOW_SECONDS)
    if window > max_window:
        return False, "bad_window"
    if not isinstance(senders, dict) or len(senders) > MAX_SENDERS:
        return False, "bad_senders"
    sender_sum = 0
    for k, entry in senders.items():
        if not isinstance(k, str) or not _HEX64.fullmatch(k):
            return False, "bad_sender_key"
        if not isinstance(entry, dict) or set(entry.keys()) != {"count", "last_attempt"}:
            return False, "bad_sender_entry"
        cnt, last = entry["count"], entry["last_attempt"]
        if not sfx.is_strict_int(cnt) or not 1 <= cnt <= MAX_ATTEMPTS:
            return False, "bad_sender_count"
        if not sfx.is_strict_int(last) or not issued_at <= last < expires:
            return False, "bad_sender_time"
        sender_sum += cnt
    if attempts != legacy_attempts + sender_sum:
        return False, "counter_mismatch"
    if window_attempts > attempts:
        return False, "window_exceeds_attempts"
    return True, ""


def _load_pairing_locked(home: Path, now_f: float, now_i: int):
    path = home / PAIRING
    st, obj, reason = sfx.secure_read_json(
        path,
        max_bytes=SECURITY_MAX_BYTES,
        max_depth=sfx.JSON_MAX_DEPTH,
        require_mode=0o600,
        check_parent_private=True,
    )
    if st != "ok":
        return st, None, reason
    if not isinstance(obj, dict):
        return "invalid", None, "not_object"
    keys = set(obj.keys())
    if keys == _PAIRING_LEGACY_KEYS:
        salt, h, expires, attempts = obj["salt"], obj["hash"], obj["expires"], obj["attempts"]
        if (not isinstance(salt, str) or not _HEX32.fullmatch(salt)
                or not isinstance(h, str) or not _HEX64.fullmatch(h)
                or not sfx.is_strict_int(expires) or not VALID_FOR <= expires <= MAX_TIMESTAMP
                or not sfx.is_strict_int(attempts) or not 0 <= attempts <= MAX_GLOBAL_ATTEMPTS):
            return "invalid", None, "bad_legacy_record"
        if now_f >= expires:
            return "expired", None, "expired_legacy"
        issued_at = expires - VALID_FOR
        if issued_at > now_i + FUTURE_CLOCK_TOLERANCE:
            return "invalid", None, "future_legacy_issued_at"
        eff_now = max(now_i, issued_at)
        win = (eff_now - issued_at) // WINDOW_SECONDS
        migrated = {
            "version": 1,
            "salt": salt,
            "hash": h,
            "issued_at": issued_at,
            "expires": expires,
            "attempts": attempts,
            "legacy_attempts": attempts,
            "window": win,
            "window_attempts": min(attempts, MAX_WINDOW_ATTEMPTS),
            "senders": {},
        }
        _write_private(path, migrated)
        return "ok", migrated, ""
    ok, vreason = _validate_pairing_v1(obj, now_i)
    if not ok:
        return "invalid", None, vreason
    return "ok", obj, ""


class Desk:
    """The leader's side: one call per private message while no owner is paired."""

    def __init__(self, home=None, clock=time.time, *, log=None, before_owner_write=None, after_owner_write=None,
                 after_attempt_persist=None):
        self.home, self.clock = Path(home or Path.home()), clock
        self.log = log
        self.last_warning = ""
        self._before_owner_write = before_owner_write
        self._after_owner_write = after_owner_write
        self._after_attempt_persist = after_attempt_persist

    def check_with_owner(self, sender: str, chat_id: str, text: str):
        """Verify a pairing message under the shared server-pairing.lock.
        Returns (outcome, reply_or_None, verified_owner_or_None).
        outcome: 'paired' | 'already_paired' | 'wrong' | 'not_code' | 'no_sender' | 'security_error'."""
        self.last_warning = ""
        if not isinstance(sender, str) or not _OWNER_OPEN_ID.fullmatch(sender):
            return "no_sender", None, None
        now_f = self.clock()
        if not sfx.is_finite_number(now_f) or now_f < 0 or now_f > MAX_TIMESTAMP:
            return "security_error", None, None
        now_i = int(now_f)
        s_hash = sender_digest(sender)
        try:
            with pairing_lock(self.home):
                ost, orec, _ = read_owner_status(self.home)
                if ost == "ok":
                    clean_ok, clean_st = cleanup_residual_code(self.home)
                    if not clean_ok:
                        self.last_warning = clean_st
                        if self.log:
                            self.log(f"server pairing: unsafe residual code file left untouched ({clean_st})")
                    return "already_paired", None, orec["open_id"]
                if ost != "missing":
                    return "security_error", None, None

                rst, rate, _ = _load_rate_locked(self.home, now_i)
                if rst != "ok":
                    return "security_error", None, None

                code = normalize(text)
                if code is None:
                    allowed = _reserve_reply_locked(self.home, rate, s_hash, now_i)
                    return "not_code", (NOT_PAIRED if allowed else None), None

                pst, rec, _ = _load_pairing_locked(self.home, now_f, now_i)
                if pst in ("missing", "expired"):
                    allowed = _reserve_reply_locked(self.home, rate, s_hash, now_i)
                    return "wrong", (NEUTRAL if allowed else None), None
                if pst != "ok":
                    return "security_error", None, None

                if now_f >= rec["expires"] or rec["attempts"] >= MAX_GLOBAL_ATTEMPTS:
                    allowed = _reserve_reply_locked(self.home, rate, s_hash, now_i)
                    return "wrong", (NEUTRAL if allowed else None), None

                eff_now = max(now_i, rec["issued_at"])
                max_last = max((e["last_attempt"] for e in rec["senders"].values()), default=rec["issued_at"])
                cur_win = (eff_now - rec["issued_at"]) // WINDOW_SECONDS
                if eff_now < max_last or cur_win < rec["window"]:
                    # Backward clock: enforce nondecreasing per-record time and never grant a new window.
                    allowed = _reserve_reply_locked(self.home, rate, s_hash, now_i)
                    return "wrong", (NEUTRAL if allowed else None), None
                if cur_win > rec["window"]:
                    new_win = cur_win
                    new_win_attempts = 0
                else:
                    new_win = rec["window"]
                    new_win_attempts = rec["window_attempts"]

                if new_win_attempts >= MAX_WINDOW_ATTEMPTS:
                    allowed = _reserve_reply_locked(self.home, rate, s_hash, now_i)
                    return "wrong", (NEUTRAL if allowed else None), None

                entry = rec["senders"].get(s_hash)
                if entry is not None:
                    if (entry["count"] >= MAX_ATTEMPTS
                            or eff_now < entry["last_attempt"]
                            or eff_now - entry["last_attempt"] < SENDER_INTERVAL):
                        allowed = _reserve_reply_locked(self.home, rate, s_hash, now_i)
                        return "wrong", (NEUTRAL if allowed else None), None
                elif len(rec["senders"]) >= MAX_SENDERS:
                    allowed = _reserve_reply_locked(self.home, rate, s_hash, now_i)
                    return "wrong", (NEUTRAL if allowed else None), None

                if not isinstance(chat_id, str) or not _OWNER_CHAT_ID.fullmatch(chat_id):
                    return "no_sender", None, None

                # Reserve and persist admitted attempt BEFORE comparing digest.
                rec["attempts"] += 1
                rec["window"] = new_win
                rec["window_attempts"] = new_win_attempts + 1
                rec["senders"][s_hash] = {
                    "count": (entry["count"] if entry is not None else 0) + 1,
                    "last_attempt": eff_now,
                }
                _write_private(self.home / PAIRING, rec)
                if self._after_attempt_persist is not None:
                    self._after_attempt_persist()

                if not hmac.compare_digest(digest(rec["salt"], code), rec["hash"]):
                    allowed = _reserve_reply_locked(self.home, rate, s_hash, now_i)
                    return "wrong", (NEUTRAL if allowed else None), None

                # Two-step commit: write+fsync owner + dir fsync first, then unlink code + dir fsync.
                if self._before_owner_write is not None:
                    self._before_owner_write()
                owner_rec = {"version": 1, "open_id": sender, "chat_id": chat_id, "paired_at": now_i}
                _write_private(self.home / OWNER, owner_rec)
                if self._after_owner_write is not None:
                    self._after_owner_write()
                cleanup_residual_code(self.home)
                return "paired", PAIRED, sender
        except (PermissionError, OSError):
            return "security_error", None, None

    def check(self, sender: str, chat_id: str, text: str):
        """Backward-compatible (outcome, reply_or_None) wrapper around check_with_owner()."""
        outcome, reply, _ = self.check_with_owner(sender, chat_id, text)
        return outcome, reply
