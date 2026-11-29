"""Shared helpers for the bridge, notify.py, workdoc.py, ask.py and spawn_session.py.

- lark(): one lark-cli call with the bot profile, argv only (no shell), JSON envelope parsed; errors reduced to a short
  code/message so raw responses (which may echo request bodies) never reach logs.
- Outbox: every outgoing chunk carries a fixed idempotency key (Lark de-duplicates on it for about an hour), so a send
  that is retried after a network error or 429 is never shown twice. Failed chunks wait in outbox.json, in order.
- redact(): exact secrets from local key files first, then common token formats.
"""
import codecs
import fcntl
import hashlib
import io
import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys  # noqa: E402

sys.path.insert(0, str(HERE))
import config  # noqa: E402
import remote_agent  # noqa: E402

def _is_server_config() -> bool:
    return getattr(config, "LARK_PROFILE", "") == "lark-bridge-server"


def load_server_owner(home: Path = None, *, sync: bool = False) -> str:
    """Return configured USER_OPEN_ID, or on a server deployment where config.USER_OPEN_ID is empty
    securely read ~/.config/lark-bridge/server-owner.json via server_pairing. Fails closed (returns '')
    when missing, unsafe, corrupt, or unreadable."""
    cur = USER_OPEN_ID or getattr(config, "USER_OPEN_ID", "") or ""
    if cur:
        return cur
    if not _is_server_config():
        return ""
    try:
        import server_pairing
        st, rec, _reason = server_pairing.read_owner_status(home if home is not None else Path.home())
    except Exception:
        return ""
    if st != "ok" or not isinstance(rec, dict):
        return ""
    owner = rec.get("open_id") or ""
    if sync and owner:
        globals()["USER_OPEN_ID"] = owner
        config.USER_OPEN_ID = owner
    return owner


CLI = config.LARK_CLI
PROFILE = config.LARK_PROFILE
USER_OPEN_ID = config.USER_OPEN_ID
if not USER_OPEN_ID and _is_server_config():
    USER_OPEN_ID = load_server_owner(sync=True)
CHUNK = 3500
OUTBOX = HERE / "outbox.json"
LOG = HERE / "bridge.log"
RETRYABLE = ("429", "timeout", "TimeoutExpired", "network", "connection", "ENOTFOUND", "ECONNRESET", "EOF",
             "dial tcp", "no such host", "i/o timeout", "TLS", "99991400", "context deadline")

_log_lock = threading.Lock()


def setting(name, default=None):
    return getattr(config, name, default)


EFFORTS = ("low", "medium", "high", "xhigh", "max")
_MODEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-\[\]]{0,63}$")


def model_args(model=None, effort=None) -> list:
    """["--model", m, "--effort", e] for claude; empty parts are left to Claude Code's own settings.
    ValueError for a model name that does not look like one or an unknown effort."""
    args = []
    if model:
        if not _MODEL.match(str(model)):
            raise ValueError(f"模型名不对：{model!r}")
        args += ["--model", str(model)]
    if effort:
        if str(effort) not in EFFORTS:
            raise ValueError(f"推理强度只能是 {'/'.join(EFFORTS)}：{effort!r}")
        args += ["--effort", str(effort)]
    return args


def log(msg: str, logfile: Path = None) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {redact(str(msg))}"
    with _log_lock:
        with open(logfile or LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")


# ---------------------------------------------------------------- json state
def read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, value) -> None:
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix="." + path.name, dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def file_lock(path: Path):
    """Cross-process lock for small JSON stores shared by the bridge and session-side scripts."""
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ---------------------------------------------------------------- lark-cli
def lark_env() -> dict:
    # Never inherit another app's lark-cli workspace, app or token overrides; never inherit Claude/herdr identity.
    from envpolicy import clean_env
    env = {k: v for k, v in clean_env().items() if not k.startswith(("LARK", "FEISHU"))}
    if setting("LARK_CONFIG_DIR"):
        env["LARKSUITE_CLI_CONFIG_DIR"] = str(config.LARK_CONFIG_DIR)
    env.update(LARKSUITE_CLI_NO_UPDATE_NOTIFIER="1", LARKSUITE_CLI_NO_SKILLS_NOTIFIER="1")
    return env


def _short_error(proc) -> str:
    raw = (proc.stderr or "") or (proc.stdout or "")
    try:
        err = json.loads(raw).get("error") or {}
        parts = [str(err.get(k)) for k in ("type", "code", "message") if err.get(k) not in (None, "")]
        if parts:
            return redact(" ".join(parts))[:300]
    except (ValueError, AttributeError):
        pass
    red = redact(raw).strip()
    lines = [ln for ln in red.splitlines() if ln.strip()]
    return (lines[-1] if lines else f"exit {proc.returncode}")[:300]


def lark(args, data=None, timeout=90, runner=subprocess.run, cwd=None):
    """Run lark-cli; return (ok, envelope_or_None, short_error). data (dict) goes through stdin, never argv.
    cwd: lark-cli only accepts file paths relative to its working directory."""
    cmd = [CLI, "--profile", PROFILE] + list(args)
    stdin = None
    if data is not None:
        cmd += ["--data", "-"]
        stdin = json.dumps(data, ensure_ascii=False)
    try:
        kwargs = {"cwd": str(cwd)} if cwd else {}
        proc = runner(cmd, input=stdin, env=lark_env(), capture_output=True, text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        return False, None, "timeout"
    except OSError as exc:
        return False, None, f"oserror {type(exc).__name__}"
    payload = None
    try:
        payload = json.loads(proc.stdout) if proc.stdout.strip() else None
    except ValueError:
        payload = None
    if proc.returncode == 0 and (payload is None or payload.get("ok", True) is not False):
        return True, payload, ""
    return False, payload, _short_error(proc)



def agy_path() -> str:
    """agy: config.AGY, else on PATH, else ~/.local/bin/agy (where its installer puts it); one rule for every caller."""
    return str(setting("AGY", "") or shutil.which("agy") or Path.home() / ".local" / "bin" / "agy")


def tat_transient(err) -> bool:
    """lark-cli could not get a tenant token (Lark answered the token request with 429 or a 5xx). The request itself
    never reached the endpoint, so repeating it cannot duplicate a write."""
    m = re.search(r"TAT response \(HTTP (\d{3})\)", err or "")
    return bool(m) and (m.group(1) == "429" or m.group(1).startswith("5"))


def api(method, path, params=None, data=None, timeout=90, sleep=time.sleep):
    """Raw Open API call as the bot. Tenant-token 429s (each lark-cli call fetches a token) are waited out: the
    request never reached the endpoint, so repeating it cannot duplicate a write."""
    args = ["api", method, path, "--as", "bot"]
    if params:
        args += ["--params", json.dumps(params, ensure_ascii=False)]
    for attempt in range(4):
        ok, payload, err = lark(args, data=data, timeout=timeout)
        if ok or not tat_transient(err):
            break
        sleep(5 * (attempt + 1))
    return ok, ((payload or {}).get("data") if ok else payload), err


def retryable(err: str) -> bool:
    low = (err or "").lower()
    return any(tok.lower() in low for tok in RETRYABLE)


# ---------------------------------------------------------------- redaction
# Generic regex patterns live solely in remote_agent.py (standalone pure stdlib).
# Local exact secret replacement runs here first and supports bounded KEY=VAL, JSON, and restricted YAML scalars.
EXACT_SECRET_MAX_BYTES = 256 * 1024
_EXACT_MIN_LEN = 8
_exact_cache = {"mtime": None, "values": [], "re": None}
_YAML_LINE = re.compile(r'^( *)([A-Za-z0-9_.\-]+|"[^"\r\n]+"|\'[^\'\r\n]+\')[ \t]*:[ \t]*(.*)$')
_YAML_NON_SECRET = frozenset({"true", "false", "null", "none", "~"})


def _read_secret_file(path: Path):
    """Safely read a regular non-symlink secret file within EXACT_SECRET_MAX_BYTES; return None on any rejection."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > EXACT_SECRET_MAX_BYTES:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        fst = os.fstat(fd)
        if (not stat.S_ISREG(fst.st_mode) or fst.st_size <= 0 or fst.st_size > EXACT_SECRET_MAX_BYTES
                or fst.st_ino != st.st_ino or fst.st_dev != st.st_dev):
            return None
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            raw = fh.read(EXACT_SECRET_MAX_BYTES + 1)
        if len(raw) > EXACT_SECRET_MAX_BYTES:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def _parse_yaml_quoted(raw: str):
    """Parse a restricted YAML single/double-quoted scalar with optional trailing # comment.
    Double quotes decode supported YAML 1.2 simple escapes plus fixed-width \\xXX/\\uXXXX/\\UXXXXXXXX;
    any unsupported or malformed escape returns (None, False) rather than silently altering the value.
    Single quotes keep backslashes literal and decode only doubled single quotes ('')."""
    q = raw[0]
    out = []
    i = 1
    n = len(raw)
    if q == '"':
        escapes = {
            "0": "\x00", "a": "\x07", "b": "\x08", "t": "\t", "\t": "\t",
            "n": "\n", "v": "\x0b", "f": "\x0c", "r": "\r", "e": "\x1b",
            " ": " ", '"': '"', "/": "/", "\\": "\\",
            "N": "\x85", "_": "\xa0", "L": "\u2028", "P": "\u2029",
        }
        hex_lens = {"x": 2, "u": 4, "U": 8}
        while i < n:
            ch = raw[i]
            if ch == "\\":
                if i + 1 >= n:
                    return None, False
                nxt = raw[i + 1]
                if nxt in escapes:
                    out.append(escapes[nxt])
                    i += 2
                    continue
                if nxt in hex_lens:
                    width = hex_lens[nxt]
                    end = i + 2 + width
                    if end > n:
                        return None, False
                    hx = raw[i + 2:end]
                    if not all(c in "0123456789abcdefABCDEF" for c in hx):
                        return None, False
                    cp = int(hx, 16)
                    if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF:
                        return None, False
                    out.append(chr(cp))
                    i = end
                    continue
                # Unsupported or malformed escape sequence: fail closed, never drop the backslash silently
                return None, False
            if ch == '"':
                rest = raw[i + 1:].strip()
                if rest and not rest.startswith("#"):
                    return None, False
                return "".join(out), True
            out.append(ch)
            i += 1
        return None, False
    while i < n:
        ch = raw[i]
        if ch == "'":
            if i + 1 < n and raw[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            rest = raw[i + 1:].strip()
            if rest and not rest.startswith("#"):
                return None, False
            return "".join(out), True
        out.append(ch)
        i += 1
    return None, False


def _parse_restricted_yaml(text: str):
    """Parse a strictly bounded scalar YAML mapping subset (top-level or simple indented key: value lines).
    Rejects anchors (&), aliases (*), tags (!), merge keys (<<:), directives (%), block scalars (|/>),
    flow collections ({/[), leading tabs, and malformed lines by returning None (fail-safe)."""
    values = []
    for raw_line in text.splitlines():
        if "\x00" in raw_line:
            return None
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#") or stripped in ("---", "..."):
            continue
        if stripped.startswith("%") or raw_line.startswith("\t"):
            return None
        m = _YAML_LINE.match(raw_line)
        if not m:
            return None
        key = m.group(2).strip("'\"")
        val = m.group(3).strip()
        if key == "<<" or any(tok in key for tok in ("&", "*", "!")):
            return None
        if not val or val.startswith("#"):
            continue
        if val[0] in ("&", "*", "!", "|", ">", "{", "["):
            return None
        if val[0] in ('"', "'"):
            parsed, ok = _parse_yaml_quoted(val)
            if not ok:
                return None
            if len(parsed) >= _EXACT_MIN_LEN:
                values.append(parsed)
        else:
            plain = re.sub(r"[ \t]+#.*$", "", val).strip()
            if not plain or plain[0] in ("&", "*", "!", "|", ">", "{", "[") or ": " in plain:
                return None
            if plain.lower() not in _YAML_NON_SECRET and len(plain) >= _EXACT_MIN_LEN:
                values.append(plain)
    return values


def _parse_json_secrets(text: str):
    """Extract string values >= _EXACT_MIN_LEN from a bounded JSON document; return None on malformed JSON."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, (dict, list)):
        return None
    values = []
    nodes = [0]

    def walk(obj, depth):
        if depth > 32 or nodes[0] > 4096:
            return
        nodes[0] += 1
        if isinstance(obj, dict):
            for v in obj.values():
                walk(v, depth + 1)
        elif isinstance(obj, list):
            for v in obj:
                walk(v, depth + 1)
        elif isinstance(obj, str):
            s = obj.strip()
            if len(s) >= _EXACT_MIN_LEN and s.lower() not in _YAML_NON_SECRET:
                values.append(obj)
                if s != obj:
                    values.append(s)

    walk(data, 0)
    return values


def _parse_env_secrets(text: str):
    """Extract values >= _EXACT_MIN_LEN from KEY=VAL (optional export) or single-line raw key files."""
    values = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export ") and "=" in line:
            line = line[7:].strip()
        if "=" in line:
            val = line.split("=", 1)[1].strip()
            if not val:
                continue
            if val[0] in ('"', "'"):
                parsed, ok = _parse_yaml_quoted(val)
                val = parsed if ok else val.strip("'\"")
            else:
                val = re.sub(r"[ \t]+#.*$", "", val).strip()
        else:
            val = line.strip("'\"")
        if val and len(val) >= _EXACT_MIN_LEN and val.lower() not in _YAML_NON_SECRET:
            values.append(val)
    return values


def _extract_secrets_from_file(path: Path):
    text = _read_secret_file(path)
    if text is None:
        return []
    suffix = path.suffix.lower()
    stripped = text.lstrip()
    if suffix == ".json" or stripped.startswith(("{", "[")):
        return _parse_json_secrets(text) or []
    if suffix in (".yml", ".yaml"):
        return _parse_restricted_yaml(text) or []
    return _parse_env_secrets(text)


def _exact_secrets():
    files = [Path(p).expanduser() for p in (setting("REDACT_FILES") or [])]
    asr_key = setting("ASR_KEY_FILE")  # the speech-to-text key file, if any (voice.py)
    if asr_key:
        files.append(Path(asr_key).expanduser())
    stamp_parts = []
    for f in files:
        try:
            st = os.lstat(f)
            stamp_parts.append((str(f), st.st_mode, st.st_ino, st.st_mtime_ns, st.st_size))
        except OSError:
            stamp_parts.append((str(f), None))
    stamp = tuple(stamp_parts)
    if _exact_cache["mtime"] != stamp:
        values = []
        for f in files:
            for val in _extract_secrets_from_file(f):
                values.append(val)
                if "\r\n" in val:
                    values.append(val.replace("\r\n", "\n"))
                elif "\n" in val:
                    values.append(val.replace("\n", "\r\n"))
        uniq_vals = sorted(set(values), key=len, reverse=True)
        normed = sorted(
            {v.replace("\r\n", "\n") for v in uniq_vals if len(v.replace("\r\n", "\n")) >= _EXACT_MIN_LEN},
            key=len,
            reverse=True,
        )
        exact_re = (
            re.compile("|".join(r"\r?\n".join(re.escape(part) for part in s.split("\n")) for s in normed))
            if normed else None
        )
        _exact_cache.update(mtime=stamp, values=uniq_vals, re=exact_re)
    return _exact_cache["values"]


def redact(text: str) -> str:
    if not isinstance(text, str) or not text:
        return text
    text = remote_agent.strip_ansi(text)
    secrets = _exact_secrets()
    exact_re = _exact_cache.get("re") if secrets is _exact_cache.get("values") else None
    if exact_re is not None:
        text = exact_re.sub("[已隐藏]", text)
    else:
        for secret in secrets:
            text = text.replace(secret, "[已隐藏]")
    return remote_agent.redact_text(text)


def redact_obj(obj):
    """Recursively redact all strings inside dicts/lists/tuples without mutating caller objects."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_obj(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(redact_obj(v) for v in obj)
    return obj


# ---------------------------------------------------------------- sending + outbox
def chunks(text: str, size: int = CHUNK):
    text = text.strip() or "（空回复）"
    while text:
        if len(text) <= size:
            yield text
            return
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = size
        yield text[:cut]
        text = text[cut:].lstrip("\n")


def _key(seed: str, idx: int) -> str:
    return hashlib.sha256(f"{seed}:{idx}".encode()).hexdigest()[:40]


def _send_one(item) -> tuple:
    target = ["--chat-id", item["target"]] if item["kind"] == "chat" else ["--user-id", item["target"]]
    args = ["im", "+messages-send", "--as", "bot"] + target
    if item.get("msg_type") == "interactive":
        args += ["--msg-type", "interactive", "--content", item["body"]]
    else:
        args += ["--" + item.get("mode", "markdown"), item["body"]]
    args += ["--idempotency-key", item["key"]]
    ok, payload, err = lark(args)
    mid = (((payload or {}).get("data") or {}).get("message_id")) if ok else None
    return ok, mid, err


_outbox_lock = threading.Lock()


def _outbox_add(items):
    with _outbox_lock, file_lock(OUTBOX):
        box = read_json(OUTBOX, [])
        box.extend(items)
        write_json(OUTBOX, box[-500:])


def flush_outbox(sender=_send_one) -> int:
    """Send queued chunks in order; stop at the first one that still fails for a retryable reason."""
    sent = 0
    with _outbox_lock, file_lock(OUTBOX):
        box = read_json(OUTBOX, [])
        keep = []
        blocked = False
        for item in box:
            if blocked:
                keep.append(item)
                continue
            ok, _, err = sender(item)
            if not ok and item.get("mode") == "markdown":
                plain = dict(item, mode="text")
                ok, _, err = sender(plain)
            if ok:
                sent += 1
                continue
            item["attempts"] = item.get("attempts", 0) + 1
            if retryable(err):
                keep.append(item)
                blocked = True
            elif item["attempts"] < 3:
                keep.append(item)
            else:
                log(f"outbox drop after {item['attempts']} rejects: {err}")
        write_json(OUTBOX, keep)
    return sent


def outbox_size() -> int:
    return len(read_json(OUTBOX, []))


def send(text: str, *, chat_id: str = None, user_id: str = None, mention: str = None, progress: bool = False,
         seed: str = None, sender=_send_one, sleep=time.sleep) -> list:
    """Send text (split, with fixed idempotency keys). Returns message ids of the chunks that landed.

    progress=True marks throw-away status lines ("还在处理中"): they are not queued when the network is down.
    """
    kind, target = ("chat", chat_id) if chat_id else ("user", user_id or USER_OPEN_ID or load_server_owner(sync=True))
    seed = seed or uuid.uuid4().hex
    text = redact(text)
    parts = list(chunks(text))
    landed, queued = [], []
    for k, part in enumerate(parts):
        body = part if len(parts) == 1 else f"({k + 1}/{len(parts)})\n{part}"
        if mention and k == 0:
            body = f'<at user_id="{mention}"></at> ' + body
        item = {"kind": kind, "target": target, "mode": "markdown", "body": body, "key": _key(seed, k),
                "created": int(time.time())}
        if queued:  # keep order: once one chunk waits, the rest wait behind it
            queued.append(item)
            continue
        ok, mid, err = False, None, ""
        for attempt in range(3):
            ok, mid, err = sender(item)
            if not ok and item["mode"] == "markdown" and not retryable(err):
                item = dict(item, mode="text", body=body.replace(f'<at user_id="{mention}"></at> ', "@ ")
                            if mention else body)
                ok, mid, err = sender(item)
            if ok or not retryable(err):
                break
            sleep(3 * (attempt + 1))
        if ok:
            landed.append(mid)
        elif retryable(err) and not progress:
            log(f"send queued to outbox ({err})")
            queued.append(item)
        else:
            log(f"send failed: {err}")
        sleep(0.3)
    if queued:
        _outbox_add(queued)
    return landed


def send_card(card: dict, *, chat_id: str = None, user_id: str = None, seed: str = None, sender=_send_one,
              sleep=time.sleep):
    """One card, to a chat or (user_id) as a private message. A tenant-token 429 (the request never reached Lark;
    seen right after a bridge restart) is waited out like api() does, with the same idempotency key, so a
    repeat can never post the card twice."""
    kind, target = ("chat", chat_id) if chat_id else ("user", user_id or USER_OPEN_ID or load_server_owner(sync=True))
    safe_card = redact_obj(card)
    item = {"kind": kind, "target": target, "msg_type": "interactive",
            "body": json.dumps(safe_card, ensure_ascii=False), "key": _key(seed or uuid.uuid4().hex, 0)}
    for attempt in range(4):
        ok, mid, err = sender(item)
        if ok or not tat_transient(err):
            break
        sleep(5 * (attempt + 1))
    return mid if ok else None, err


# ---------------------------------------------------------------- cards (JSON 2.0)
# Every card the bridge sends is JSON 2.0: its markdown renders headings (# to ######), tables, code blocks, inline
# code, lists and quotes, which 1.0 showed as source. 2.0 has no note and no action container: a grey line is a
# small markdown line in grey (card_note), a button stands on its own (card_button). PATCH works on 2.0 cards (also
# over a card first sent as 1.0). The plain GET /im/v1/messages read of a 2.0 card returns only a placeholder image;
# pass card_msg_content_type=user_card_content to get the card JSON back (card_text pulls out its text).
def card_v2(elements, *, title: str = None, template: str = None) -> dict:
    elements = list(elements)
    _cap_tables(elements, [TABLES_PER_CARD])
    c = {"schema": "2.0", "config": {"update_multi": True}, "body": {"elements": elements}}
    if title:
        c["header"] = {"title": {"tag": "plain_text", "content": redact(title)[:100]}, "template": template or "blue"}
    return c


TABLES_PER_MARKDOWN = 4  # the docs: at most four tables in one markdown element
TABLES_PER_CARD = 5      # Lark refuses a card with more (seen: 230099 / 11310 "card table number over limit")
_TABLE_RULE = re.compile(r"\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*")
_FENCE = re.compile(r"^\s*(`{3,}|~{3,})")


def md_tables(lines) -> list:
    """(first, last) line index of each markdown table outside code fences: a row with |, then a |---| rule."""
    out, fence, i = [], None, 0
    while i < len(lines):
        mark = _FENCE.match(lines[i])
        if fence:
            if mark and mark.group(1)[0] == fence[0] and len(mark.group(1)) >= len(fence):
                fence = None
        elif mark:
            fence = mark.group(1)
        elif ("|" in lines[i] and i + 1 < len(lines) and "|" in lines[i + 1]
              and _TABLE_RULE.fullmatch(lines[i + 1])):
            last = i + 1
            while last + 1 < len(lines) and "|" in lines[last + 1] and lines[last + 1].strip():
                last += 1
            out.append((i, last))
            i = last
        i += 1
    return out


def card_markdown(text: str, prefix: str = "") -> list:
    """Markdown elements for a card body: one, or a new one before every fifth table."""
    lines = (text or "").split("\n")
    cuts = [first for k, (first, _) in enumerate(md_tables(lines)) if k and k % TABLES_PER_MARKDOWN == 0]
    parts = [lines[a:b] for a, b in zip([0] + cuts, cuts + [len(lines)])]
    out = [{"tag": "markdown", "content": "\n".join(p).strip("\n")} for p in parts if "".join(p).strip()]
    out = out or [{"tag": "markdown", "content": ""}]
    out[0]["content"] = prefix + out[0]["content"]
    return out


def _cap_tables(elements, budget: list):
    """Past the card's table limit, a table is shown as a code block (still readable, and the card is accepted)."""
    for el in elements:
        if not isinstance(el, dict):
            continue
        if el.get("tag") == "markdown" and isinstance(el.get("content"), str):
            lines = el["content"].split("\n")
            found = md_tables(lines)
            for first, last in reversed(found[budget[0]:]):
                lines[first:last + 1] = ["```"] + lines[first:last + 1] + ["```"]
            budget[0] = max(0, budget[0] - len(found))
            el["content"] = "\n".join(lines)
        _cap_tables(el.get("elements") or [], budget)


def card_note(text: str, markdown: bool = True) -> dict:
    """The small grey line (1.0's note). markdown=False shows the text exactly as given."""
    if not markdown:
        return {"tag": "div", "text": {"tag": "plain_text", "content": text, "text_size": "notation",
                                       "text_color": "grey"}}
    lines = "\n".join(f"<font color='grey'>{line}</font>" if line.strip() else line for line in text.split("\n"))
    return {"tag": "markdown", "content": lines, "text_size": "notation"}


def card_button(text: str, url: str, kind: str = "primary") -> dict:
    return {"tag": "button", "type": kind, "text": {"tag": "plain_text", "content": text},
            "behaviors": [{"type": "open_url", "default_url": url}]}


def card_text(card: dict) -> str:
    """The text of a card (1.0 or 2.0), in reading order: markdown, plain text, notes, panel contents."""
    out = []

    def walk(elements):
        for el in elements or []:
            if not isinstance(el, dict):
                continue
            if el.get("tag") in ("markdown", "lark_md", "plain_text") and isinstance(el.get("content"), str):
                out.append(el["content"])
            if isinstance(el.get("text"), dict) and isinstance(el["text"].get("content"), str):
                out.append(el["text"]["content"])
            walk(el.get("elements"))
    walk((card.get("body") or {}).get("elements") if card.get("schema") == "2.0" else card.get("elements"))
    return "\n".join(out)


_STDERR_SENSITIVE_CTX = re.compile(
    r"(?i)(?:set-)?cookie\s*:|(?:proxy-)?authorization\s*[:=]|\b(?:bearer|basic)\s+|PRIVATE KEY-----|"
    r"(?:api[_-]?key|access[_-]?key|private[_-]?key|secret|token|passwd|password)[A-Za-z0-9_\-]{0,32}['\"]?\s*[=:]\s*$"
)
_HSPACE_RUN = re.compile(r"[^\S\n]+")
_TRAILING_HSPACE = re.compile(r"[^\S\n]+$")
_MASK_TOKEN = "[已隐藏]"
_MASK_PREFIXES = tuple(_MASK_TOKEN[:k] for k in range(len(_MASK_TOKEN) - 1, 0, -1))
_PEM_INLINE_BODY_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=.\u2026\x01")
_PEM_PROBE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 -")
_PEM_BEGIN_MAX_LEN = 67
_COOKIE_UNQUOTED_DELIM = frozenset("\r\n'\"}]")
_BEARER_TOKEN_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~+/=-")
_KEY_DUMMY_PREFIX = {"auth": '"Authorization": ', "cookie": '"Cookie": ', "kv": '"api_key": '}


class _PemLineTracker:
    """O(1)-memory observer tracking whether the current physical line contains an unclosed PEM
    private key header whose trailing content up to newline is valid inline PEM base64/whitespace/masks
    or a whitespace-only header suffix matching bulk PEM parsing."""

    def __init__(self):
        self.scan_prev = ""
        self.pem_open = False
        self.after_begin = False
        # 0: right after BEGIN header, 1: leading ASCII hspace before optional inline body,
        # 2: contiguous inline base64/[已隐藏] token, 3: trailing ASCII hspace after inline body,
        # 4: whitespace-only Unicode/CR header tail (no inline body permitted),
        # 5: trailing CR-only suffix after inline body (matches bulk rest.rstrip("\r"))
        self.inline_phase = 0
        self.mask_tail = ""

    def reset(self) -> None:
        self.scan_prev = ""
        self.pem_open = False
        self.after_begin = False
        self.inline_phase = 0
        self.mask_tail = ""

    def _consume_inline(self, chunk: str) -> None:
        if not self.pem_open or not chunk:
            return
        s = self.mask_tail + chunk
        if _MASK_TOKEN in s:
            s = s.replace(_MASK_TOKEN, "\x01")
        new_tail = ""
        for pref in _MASK_PREFIXES:
            if s.endswith(pref):
                new_tail = pref
                s = s[:-len(pref)]
                break
        phase = self.inline_phase
        after_begin = self.after_begin
        for ch in s:
            if phase == 0:
                if ch in " \t":
                    phase = 1
                elif ch.isspace():
                    phase = 4
                else:
                    self.pem_open = False
                    self.mask_tail = ""
                    return
            elif phase == 1:
                if ch in " \t":
                    continue
                if after_begin and ch.isspace():
                    phase = 4
                    continue
                if not after_begin and ch == "\r":
                    continue
                if ch in _PEM_INLINE_BODY_CHARS:
                    phase = 2
                else:
                    self.pem_open = False
                    self.mask_tail = ""
                    return
            elif phase == 2:
                if ch in _PEM_INLINE_BODY_CHARS:
                    continue
                if ch in " \t":
                    phase = 3
                elif ch == "\r":
                    phase = 5
                else:
                    self.pem_open = False
                    self.mask_tail = ""
                    return
            elif phase == 3:
                if ch in " \t":
                    continue
                if ch == "\r":
                    phase = 5
                    continue
                self.pem_open = False
                self.mask_tail = ""
                return
            elif phase == 4:
                if ch.isspace():
                    continue
                self.pem_open = False
                self.mask_tail = ""
                return
            else:  # phase == 5: trailing CR-only suffix after inline body
                if ch == "\r":
                    continue
                self.pem_open = False
                self.mask_tail = ""
                return
        if new_tail and phase in (0, 3, 4, 5):
            self.pem_open = False
            self.mask_tail = ""
            return
        self.inline_phase = phase
        self.mask_tail = new_tail

    def start_body_continuation(self, pending: str) -> bool:
        """Validate an over-limit PEM body line (already inside `in_pem`) and prime continuation tracking."""
        self.reset()
        self.pem_open = True
        self.after_begin = False
        self.inline_phase = 1
        self.feed(pending)
        return self.pem_open

    def feed(self, seg: str) -> None:
        if not seg:
            return
        prev_len = len(self.scan_prev)
        window = self.scan_prev + seg
        if "PRIVATE KEY-----" not in window:
            if self.pem_open:
                self._consume_inline(seg)
            self.scan_prev = window[-80:]
            return
        events = []
        for m in remote_agent._PEM_BEGIN.finditer(window):
            if m.end() > prev_len:
                events.append((m.start(), m.end(), "begin"))
        for m in remote_agent._PEM_END.finditer(window):
            if m.end() > prev_len:
                events.append((m.start(), m.end(), "end"))
        events.sort(key=lambda e: (e[0], e[1]))
        cursor = prev_len
        for ev_s, ev_e, ev_kind in events:
            if ev_e <= cursor:
                continue
            if self.pem_open and ev_s > cursor:
                self._consume_inline(window[cursor:ev_s])
            if ev_kind == "begin":
                self.pem_open = True
                self.after_begin = True
                self.inline_phase = 0
                self.mask_tail = ""
            else:
                self.pem_open = False
                self.after_begin = False
                self.inline_phase = 0
                self.mask_tail = ""
            cursor = ev_e
        if self.pem_open and cursor < len(window):
            self._consume_inline(window[cursor:])
        self.scan_prev = window[-80:]

    def finish_line(self) -> bool:
        opened = self.pem_open and not self.mask_tail
        self.reset()
        return opened


def _append_private_log(errlog: Path, text: str) -> None:
    if not text:
        return
    fd = os.open(str(errlog), os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(text)


def _has_open_quote(text: str) -> bool:
    in_dq = False
    in_sq = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_dq:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_dq = False
        elif in_sq:
            if ch == "\\":
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2
                    continue
                in_sq = False
        else:
            if ch == '"':
                in_dq = True
            elif ch == "'":
                in_sq = True
        i += 1
    return in_dq or in_sq


def _kmp_table(pat: str) -> list:
    pi = [0] * len(pat)
    j = 0
    for i in range(1, len(pat)):
        while j and pat[i] != pat[j]:
            j = pi[j - 1]
        if pat[i] == pat[j]:
            j += 1
            pi[i] = j
    return pi


def _kmp_suffix_prefix(text: str, pat: str, pi: list) -> int:
    """Length of the longest suffix of `text` that is a proper prefix of `pat`."""
    m = len(pat)
    if m <= 1 or not text:
        return 0
    tail = text[-(m - 1):]
    j = 0
    for ch in tail:
        while j and ch != pat[j]:
            j = pi[j - 1]
        if ch == pat[j]:
            j += 1
            if j == m:
                j = pi[j - 1]
    return j


_AnsiStreamStripper = remote_agent.AnsiStreamStripper


class _ExactStreamFilter:
    """Bounded cross-chunk, cross-line exact-secret redactor operating BEFORE line splitting or generic redaction.
    Strips ANSI sequences and normalizes CRLF->LF in O(1) memory, then holds only the exact KMP-computed longest
    suffix that could still complete a configured exact secret."""

    def __init__(self, secrets):
        normed = []
        for s in secrets or ():
            if isinstance(s, str) and len(s) >= _EXACT_MIN_LEN:
                ns = s.replace("\r\n", "\n")
                if len(ns) >= _EXACT_MIN_LEN:
                    normed.append(ns)
        uniq = sorted(set(normed), key=len, reverse=True)
        self.exact_re = re.compile("|".join(re.escape(s) for s in uniq)) if uniq else None
        self.kmp = [(s, _kmp_table(s)) for s in uniq]
        self.ansi = _AnsiStreamStripper(normalize_crlf=True)
        self.exact_buf = ""

    def feed(self, text: str) -> str:
        clean = self.ansi.feed(text)
        if not clean:
            return ""
        self.exact_buf += clean
        if self.exact_re is None:
            out, self.exact_buf = self.exact_buf, ""
            return out
        buf = self.exact_buf
        hold = 0
        for pat, pi in self.kmp:
            h = _kmp_suffix_prefix(buf, pat, pi)
            if h > hold:
                hold = h
        cut = len(buf) - hold
        # Never commit across an active complete match that overlaps the held suffix (handles prefix-overlapping secrets)
        commit_cut = cut
        for m in self.exact_re.finditer(buf):
            if m.end() > cut:
                if m.start() < commit_cut:
                    commit_cut = m.start()
                break
        if commit_cut <= 0:
            return ""
        head, self.exact_buf = buf[:commit_cut], buf[commit_cut:]
        return self.exact_re.sub("[已隐藏]", head)

    def flush(self) -> str:
        clean = self.ansi.flush()
        self.exact_buf += clean
        if self.exact_re is not None and self.exact_buf:
            self.exact_buf = self.exact_re.sub("[已隐藏]", self.exact_buf)
        out, self.exact_buf = self.exact_buf, ""
        return out


def _redact_synthetic_val(kind: str, raw_val: str) -> str:
    prefix = _KEY_DUMMY_PREFIX[kind]
    red = remote_agent.redact_text(prefix + raw_val)
    return red[len(prefix):] if red.startswith(prefix) else "[已隐藏]"


def _redact_unquoted_val(kind: str, raw_val: str) -> str:
    prefix = "Cookie: " if kind == "cookie" else ("Authorization: " if kind == "auth" else "api_key=")
    red = remote_agent.redact_text(prefix + raw_val)
    return red[len(prefix):] if red.startswith(prefix) else "[已隐藏]"


def drain_stderr_to_log(stream, errlog: Path, tail_box: list = None, *,
                        line_max: int = 16384, overlap: int = 2048,
                        stop_ev: threading.Event = None, drain_grace_s: float = 0.25) -> None:
    """Concurrently drain child stderr using cancellable non-blocking reads (when backed by an OS pipe),
    incremental UTF-8 decoding, O(1)-memory ANSI stripping, cross-chunk/cross-line exact-secret filtering, and
    cross-line generic credential/PEM state before writing bridge-owned logs. Never writes raw child stderr or
    unverified overflow windows to disk or `tail_box`."""
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    saw_bytes = False
    exact_filter = _ExactStreamFilter(_exact_secrets())
    pending = ""
    suppress = False
    sup_tail = ""
    pem_line = _PemLineTracker()
    in_pem = False
    allow_pem_blank = False
    # Cross-line generic credential value state:
    # None | "wait_colon" | "wait_val" | "wait_val_bs" | "wait_auth_token"
    #      | "in_quoted" | "in_quoted_overflow" | "in_edquoted" | "in_edquoted_overflow"
    #      | "in_unquoted" | "in_unquoted_overflow" | "in_auth_token" | "in_auth_token_overflow"
    #      | "in_pem_probe"
    key_mode = None
    key_kind = None
    ws_emitted = 0
    val_quote = ""
    val_buf = ""
    val_escaped = False
    val_sq_pending = False
    edq_bs = 0
    probe_from_auth_token = False
    tail = ""

    def emit(chunk: str) -> None:
        nonlocal tail
        if not chunk:
            return
        try:
            _append_private_log(errlog, chunk)
        except OSError:
            pass
        tail = (tail + chunk)[-4096:]
        if tail_box is not None:
            if tail_box:
                tail_box[-1] = tail[-500:]
            else:
                tail_box.append(tail[-500:])

    def reset_key_state() -> None:
        nonlocal key_mode, key_kind, ws_emitted, val_quote, val_buf, val_escaped, val_sq_pending, edq_bs, probe_from_auth_token
        key_mode = None
        key_kind = None
        ws_emitted = 0
        val_quote = ""
        val_buf = ""
        val_escaped = False
        val_sq_pending = False
        edq_bs = 0
        probe_from_auth_token = False

    def enter_key_state(mode: str, kind: str) -> None:
        nonlocal key_mode, key_kind, ws_emitted, val_quote, val_buf, val_escaped, val_sq_pending, edq_bs, probe_from_auth_token
        key_mode = mode
        key_kind = kind
        ws_emitted = 0
        val_quote = ""
        val_buf = ""
        val_escaped = False
        val_sq_pending = False
        edq_bs = 0
        probe_from_auth_token = False

    def reset_sup_state() -> None:
        nonlocal sup_tail
        sup_tail = ""
        pem_line.reset()

    def finish_key_newline() -> None:
        nonlocal in_pem, allow_pem_blank
        if pem_line.finish_line():
            in_pem = True
            allow_pem_blank = False
        reset_key_state()

    def emit_pem_probe_fail() -> None:
        if probe_from_auth_token:
            min_len = 12 if key_kind == "bearer_only" else 6
            emit("[已隐藏]" if len("-----BEGIN") >= min_len else "-----BEGIN")
        else:
            emit(_redact_unquoted_val(key_kind, "-----BEGIN"))

    def feed_suppressed(seg: str) -> None:
        """Update O(1)-memory rolling dangling-key tail and PEM opener state while output of an
        over-limit line is suppressed, so end-of-line security transitions stay intact."""
        nonlocal sup_tail
        if not seg:
            return
        norm_seg = _HSPACE_RUN.sub(" ", seg)
        if sup_tail.endswith(" ") and norm_seg.startswith(" "):
            norm_seg = norm_seg[1:]
        sup_tail = (sup_tail + norm_seg)[-512:]
        pem_line.feed(seg)

    def finish_suppressed_line() -> None:
        nonlocal suppress, in_pem, allow_pem_blank
        suppress = False
        if pem_line.finish_line():
            in_pem = True
            allow_pem_blank = False
        else:
            in_pem = False
            allow_pem_blank = False
            dk = remote_agent.dangling_sensitive_key(sup_tail)
            if dk is not None:
                enter_key_state(dk[0], dk[1])
        reset_sup_state()

    def handle_line(ln: str) -> None:
        nonlocal in_pem, allow_pem_blank
        while True:
            body = ln.rstrip("\r\n")
            if in_pem:
                pem_line.reset()
                end_m = remote_agent._PEM_END.search(body)
                if end_m and not body[:end_m.start()].strip():
                    in_pem = False
                    allow_pem_blank = False
                    after = body[end_m.end():]
                    if after.strip():
                        ln = after + ("\n" if ln.endswith("\n") else "")
                        continue
                    return
                if remote_agent._PEM_BEGIN.search(body):
                    in_pem = False
                    allow_pem_blank = False
                    continue
                if remote_agent._PEM_META.match(body):
                    allow_pem_blank = True
                    return
                if not body.strip():
                    if allow_pem_blank:
                        allow_pem_blank = False
                        return
                    in_pem = False
                    allow_pem_blank = False
                    emit(ln)
                    return
                if remote_agent.is_pem_body_line(body) or remote_agent._PEM_TINY_BODY.match(body):
                    allow_pem_blank = False
                    return
                in_pem = False
                allow_pem_blank = False
                continue
            if pem_line.pem_open:
                end_m = remote_agent._PEM_END.search(body)
                if end_m:
                    pem_line.reset()
                    after = body[end_m.end():]
                    if after.strip():
                        emit("[已隐藏]")
                        ln = after + ("\n" if ln.endswith("\n") else "")
                        continue
                    emit("[已隐藏]" + ("\n" if ln.endswith("\n") else ""))
                    return
                pem_line.feed(body)
                if ln.endswith("\n"):
                    if pem_line.finish_line():
                        emit("[已隐藏]\n")
                        in_pem = True
                        allow_pem_blank = False
                        return
                elif pem_line.pem_open and not pem_line.mask_tail:
                    pem_line.reset()
                    emit("[已隐藏]")
                    return
                pem_line.reset()
            elif ln.endswith("\n"):
                pem_line.reset()
            if "PRIVATE KEY-----" in body:
                begin_matches = list(remote_agent._PEM_BEGIN.finditer(body))
                if begin_matches:
                    begin_m = begin_matches[-1]
                    rest = body[begin_m.end():]
                    if not remote_agent._PEM_END.search(rest) and (
                        not rest.strip() or remote_agent._is_pem_inline_same_line(rest)
                    ):
                        prefix = body[:begin_m.start()]
                        emit((remote_agent.redact_text(prefix) if prefix else "") + "[已隐藏]" + ("\n" if ln.endswith("\n") else ""))
                        in_pem = True
                        allow_pem_blank = False
                        return
            red_ln = remote_agent.redact_text(ln)
            emit(red_ln)
            dk = remote_agent.dangling_sensitive_key(red_ln)
            if dk is not None:
                enter_key_state(dk[0], dk[1])
            return

    def consume_key_state(text: str) -> str:
        """Consume characters belonging to an active cross-line generic key-value state; return remaining text."""
        nonlocal pending, key_mode, ws_emitted, val_quote, val_buf, val_escaped, val_sq_pending
        nonlocal edq_bs, probe_from_auth_token, in_pem, allow_pem_blank
        i = 0
        n = len(text)
        while i < n and key_mode is not None:
            ch = text[i]
            if key_mode == "wait_colon":
                if ch.isspace():
                    if ws_emitted < 64:
                        emit(ch)
                        ws_emitted += 1
                    if ch == "\n":
                        pem_line.reset()
                    i += 1
                    continue
                if ch == ":" or (ch == "=" and key_kind != "cookie"):
                    emit(ch)
                    key_mode = "wait_val"
                    ws_emitted = 0
                    i += 1
                    continue
                reset_key_state()
                break
            if key_mode == "wait_val":
                if ch.isspace():
                    if ws_emitted < 64:
                        emit(ch)
                        ws_emitted += 1
                    if ch == "\n":
                        pem_line.reset()
                    i += 1
                    continue
                if ch in ('"', "'"):
                    val_quote = ch
                    val_buf = ch
                    val_escaped = False
                    val_sq_pending = False
                    pem_line.feed(ch)
                    key_mode = "in_quoted"
                    i += 1
                    continue
                if ch == "\\":
                    key_mode = "wait_val_bs"
                    i += 1
                    continue
                if ch in "{[}],;)":
                    reset_key_state()
                    break
                val_buf = ch
                pem_line.feed(ch)
                key_mode = "in_unquoted"
                i += 1
                continue
            if key_mode == "wait_val_bs":
                if ch == '"':
                    val_buf = '\\"'
                    edq_bs = 0
                    pem_line.feed('\\"')
                    key_mode = "in_edquoted"
                    i += 1
                    continue
                val_buf = "\\"
                pem_line.feed("\\")
                key_mode = "in_unquoted"
                continue
            if key_mode == "wait_auth_token":
                if ch.isspace():
                    if ws_emitted < 64:
                        emit(ch)
                        ws_emitted += 1
                    if ch == "\n":
                        pem_line.reset()
                    i += 1
                    continue
                if key_kind == "bearer_only":
                    if ch in _BEARER_TOKEN_CHARS:
                        val_buf = ch
                        pem_line.feed(ch)
                        key_mode = "in_auth_token"
                        i += 1
                        continue
                    reset_key_state()
                    break
                if remote_agent.is_unquoted_delim(ch):
                    reset_key_state()
                    break
                val_buf = ch
                pem_line.feed(ch)
                key_mode = "in_auth_token"
                i += 1
                continue
            if key_mode == "in_pem_probe":
                if ch in _PEM_PROBE_CHARS and len(val_buf) < _PEM_BEGIN_MAX_LEN:
                    val_buf += ch
                    i += 1
                    if val_buf.endswith("PRIVATE KEY-----") and remote_agent._PEM_BEGIN.fullmatch(val_buf):
                        pem_hdr = val_buf
                        reset_key_state()
                        pending = pem_hdr
                        break
                    continue
                emit_pem_probe_fail()
                suffix = val_buf[len("-----BEGIN"):]
                reset_key_state()
                return suffix + text[i:]
            if key_mode == "in_auth_token":
                if val_buf == "-----BEGIN" and ch == " ":
                    val_buf = "-----BEGIN "
                    probe_from_auth_token = True
                    key_mode = "in_pem_probe"
                    pem_line.reset()
                    i += 1
                    continue
                ended = (ch not in _BEARER_TOKEN_CHARS) if key_kind == "bearer_only" else remote_agent.is_unquoted_delim(ch)
                if ended:
                    min_len = 12 if key_kind == "bearer_only" else 6
                    emit("[已隐藏]" if len(val_buf) >= min_len and val_buf != "[已隐藏]" else val_buf)
                    if ch == "\n":
                        emit("\n")
                        i += 1
                        finish_key_newline()
                    elif ch == "\r":
                        emit("\r")
                        i += 1
                        pem_line.feed("\r")
                        reset_key_state()
                    else:
                        reset_key_state()
                    continue
                val_buf += ch
                pem_line.feed(ch)
                i += 1
                if len(val_buf) > line_max:
                    emit("[已隐藏]")
                    val_buf = ""
                    key_mode = "in_auth_token_overflow"
                continue
            if key_mode == "in_auth_token_overflow":
                ended = (ch not in _BEARER_TOKEN_CHARS) if key_kind == "bearer_only" else remote_agent.is_unquoted_delim(ch)
                if ended:
                    if ch == "\n":
                        emit("\n")
                        i += 1
                        finish_key_newline()
                    elif ch == "\r":
                        emit("\r")
                        i += 1
                        pem_line.feed("\r")
                        reset_key_state()
                    else:
                        reset_key_state()
                    continue
                pem_line.feed(ch)
                i += 1
                continue
            if key_mode == "in_quoted":
                if val_quote == "'" and val_sq_pending:
                    val_sq_pending = False
                    if ch == "'":
                        val_buf += "''"
                        pem_line.feed("''")
                        i += 1
                        if len(val_buf) > line_max:
                            emit("'[已隐藏]")
                            val_buf = ""
                            key_mode = "in_quoted_overflow"
                        continue
                    # Previous single quote actually closed the string!
                    pem_line.feed("'")
                    emit(_redact_synthetic_val(key_kind, val_buf + "'"))
                    reset_key_state()
                    continue
                if ch == "\n":
                    emit(_redact_synthetic_val(key_kind, val_buf) + "\n")
                    i += 1
                    finish_key_newline()
                    continue
                if ch == "\r":
                    emit(_redact_synthetic_val(key_kind, val_buf) + "\r")
                    i += 1
                    pem_line.feed("\r")
                    reset_key_state()
                    continue
                if val_escaped:
                    val_escaped = False
                    val_buf += ch
                    pem_line.feed(ch)
                    i += 1
                    if len(val_buf) > line_max:
                        emit(val_quote + "[已隐藏]")
                        val_buf = ""
                        key_mode = "in_quoted_overflow"
                    continue
                if ch == "\\":
                    val_escaped = True
                    val_buf += ch
                    pem_line.feed(ch)
                    i += 1
                    continue
                if ch == val_quote:
                    if val_quote == "'":
                        val_sq_pending = True
                        i += 1
                        continue
                    val_buf += ch
                    pem_line.feed(ch)
                    i += 1
                    emit(_redact_synthetic_val(key_kind, val_buf))
                    reset_key_state()
                    continue
                val_buf += ch
                pem_line.feed(ch)
                i += 1
                if len(val_buf) > line_max:
                    emit(val_quote + "[已隐藏]")
                    val_buf = ""
                    key_mode = "in_quoted_overflow"
                continue
            if key_mode == "in_quoted_overflow":
                if val_quote == "'" and val_sq_pending:
                    val_sq_pending = False
                    if ch == "'":
                        pem_line.feed("''")
                        i += 1
                        continue
                    pem_line.feed("'")
                    emit("'")
                    reset_key_state()
                    continue
                if ch == "\n":
                    emit("\n")
                    i += 1
                    finish_key_newline()
                    continue
                if ch == "\r":
                    emit("\r")
                    i += 1
                    pem_line.feed("\r")
                    reset_key_state()
                    continue
                if val_escaped:
                    val_escaped = False
                    pem_line.feed(ch)
                    i += 1
                    continue
                if ch == "\\":
                    val_escaped = True
                    pem_line.feed(ch)
                    i += 1
                    continue
                if ch == val_quote:
                    if val_quote == "'":
                        val_sq_pending = True
                        i += 1
                        continue
                    pem_line.feed(val_quote)
                    emit(val_quote)
                    i += 1
                    reset_key_state()
                    continue
                pem_line.feed(ch)
                i += 1
                continue
            if key_mode == "in_edquoted":
                if ch == "\n":
                    emit(_redact_synthetic_val(key_kind, val_buf) + "\n")
                    i += 1
                    finish_key_newline()
                    continue
                if ch == "\r":
                    emit(_redact_synthetic_val(key_kind, val_buf) + "\r")
                    i += 1
                    pem_line.feed("\r")
                    reset_key_state()
                    continue
                if ch == "\\":
                    edq_bs += 1
                    val_buf += ch
                    pem_line.feed(ch)
                    i += 1
                    if len(val_buf) > line_max:
                        emit('\\"[已隐藏]')
                        val_buf = ""
                        key_mode = "in_edquoted_overflow"
                    continue
                if ch == '"':
                    bs = edq_bs
                    edq_bs = 0
                    if bs % 4 == 1:
                        val_buf += ch
                        pem_line.feed(ch)
                        i += 1
                        emit(_redact_synthetic_val(key_kind, val_buf))
                        reset_key_state()
                        continue
                    if bs % 2 == 0:
                        emit(_redact_synthetic_val(key_kind, val_buf))
                        reset_key_state()
                        continue
                    val_buf += ch
                    pem_line.feed(ch)
                    i += 1
                    if len(val_buf) > line_max:
                        emit('\\"[已隐藏]')
                        val_buf = ""
                        key_mode = "in_edquoted_overflow"
                    continue
                edq_bs = 0
                val_buf += ch
                pem_line.feed(ch)
                i += 1
                if len(val_buf) > line_max:
                    emit('\\"[已隐藏]')
                    val_buf = ""
                    key_mode = "in_edquoted_overflow"
                continue
            if key_mode == "in_edquoted_overflow":
                if ch == "\n":
                    emit("\n")
                    i += 1
                    finish_key_newline()
                    continue
                if ch == "\r":
                    emit("\r")
                    i += 1
                    pem_line.feed("\r")
                    reset_key_state()
                    continue
                if ch == "\\":
                    edq_bs += 1
                    pem_line.feed(ch)
                    i += 1
                    continue
                if ch == '"':
                    bs = edq_bs
                    edq_bs = 0
                    if bs % 4 == 1:
                        pem_line.feed('"')
                        emit('\\"')
                        i += 1
                        reset_key_state()
                        continue
                    if bs % 2 == 0:
                        reset_key_state()
                        continue
                    pem_line.feed('"')
                    i += 1
                    continue
                edq_bs = 0
                pem_line.feed(ch)
                i += 1
                continue
            if key_mode == "in_unquoted":
                if key_kind == "cookie":
                    if ch in _COOKIE_UNQUOTED_DELIM:
                        emit(_redact_unquoted_val("cookie", val_buf))
                        if ch == "\n":
                            emit("\n")
                            i += 1
                            finish_key_newline()
                        elif ch == "\r":
                            emit("\r")
                            i += 1
                            pem_line.feed("\r")
                            reset_key_state()
                        else:
                            reset_key_state()
                        continue
                elif key_kind == "auth":
                    if remote_agent.is_unquoted_delim(ch):
                        if val_buf.lower() in ("bearer", "basic") and ch.isspace():
                            emit(val_buf)
                            val_buf = ""
                            ws_emitted = 0
                            key_mode = "wait_auth_token"
                            continue
                        if val_buf == "-----BEGIN" and ch == " ":
                            val_buf = "-----BEGIN "
                            probe_from_auth_token = False
                            key_mode = "in_pem_probe"
                            pem_line.reset()
                            i += 1
                            continue
                        emit(_redact_unquoted_val("auth", val_buf))
                        if ch == "\n":
                            emit("\n")
                            i += 1
                            finish_key_newline()
                        elif ch == "\r":
                            emit("\r")
                            i += 1
                            pem_line.feed("\r")
                            reset_key_state()
                        else:
                            reset_key_state()
                        continue
                else:
                    if remote_agent.is_unquoted_delim(ch):
                        if val_buf == "-----BEGIN" and ch == " ":
                            val_buf = "-----BEGIN "
                            probe_from_auth_token = False
                            key_mode = "in_pem_probe"
                            pem_line.reset()
                            i += 1
                            continue
                        emit(_redact_unquoted_val("kv", val_buf))
                        if ch == "\n":
                            emit("\n")
                            i += 1
                            finish_key_newline()
                        elif ch == "\r":
                            emit("\r")
                            i += 1
                            pem_line.feed("\r")
                            reset_key_state()
                        else:
                            reset_key_state()
                        continue
                val_buf += ch
                pem_line.feed(ch)
                i += 1
                if len(val_buf) > line_max:
                    emit("[已隐藏]")
                    val_buf = ""
                    key_mode = "in_unquoted_overflow"
                continue
            if key_mode == "in_unquoted_overflow":
                ended = (ch in _COOKIE_UNQUOTED_DELIM) if key_kind == "cookie" else remote_agent.is_unquoted_delim(ch)
                if ended:
                    if ch == "\n":
                        emit("\n")
                        i += 1
                        finish_key_newline()
                    elif ch == "\r":
                        emit("\r")
                        i += 1
                        pem_line.feed("\r")
                        reset_key_state()
                    else:
                        reset_key_state()
                    continue
                pem_line.feed(ch)
                i += 1
                continue
        return text[i:]

    def push_safe(text: str) -> None:
        nonlocal pending, suppress, in_pem, allow_pem_blank, sup_tail
        while text:
            if key_mode is not None:
                text = consume_key_state(text)
                if not text:
                    return
            if suppress:
                nl = text.find("\n")
                if nl < 0:
                    feed_suppressed(text)
                    return
                feed_suppressed(text[:nl])
                finish_suppressed_line()
                text = text[nl + 1:]
                if not text:
                    return
                continue
            nl = text.find("\n")
            if nl >= 0:
                line = pending + text[:nl + 1]
                pending = ""
                text = text[nl + 1:]
                handle_line(line)
                continue
            pending += text
            text = ""
            while len(pending) > line_max:
                if in_pem:
                    if pem_line.start_body_continuation(pending):
                        sup_tail = _HSPACE_RUN.sub(" ", pending[-1024:])[-512:]
                        pending = ""
                        suppress = True
                        break
                    pem_line.reset()
                    in_pem = False
                    allow_pem_blank = False
                begin_m = remote_agent._PEM_BEGIN.search(pending)
                if begin_m:
                    prefix = pending[:begin_m.start()]
                    if prefix and not _has_open_quote(prefix) and not _STDERR_SENSITIVE_CTX.search(prefix):
                        emit(remote_agent.redact_text(prefix))
                    emit("[已隐藏]…[已截断并隐藏尾部]\n")
                    reset_sup_state()
                    feed_suppressed(pending[begin_m.start():])
                    pending = ""
                    suppress = True
                    break
                dk = remote_agent.dangling_sensitive_key(pending)
                if dk is not None:
                    trimmed = _TRAILING_HSPACE.sub("", pending)
                    if not _has_open_quote(trimmed):
                        emit(remote_agent.redact_text(trimmed) + " ")
                    else:
                        emit("[已隐藏]…[已截断并隐藏尾部]\n")
                    enter_key_state(dk[0], dk[1])
                    pending = ""
                    break
                cut_limit = max(1, len(pending) - overlap)
                ws = max(pending.rfind(" ", 0, cut_limit), pending.rfind("\t", 0, cut_limit))
                if ws >= line_max // 4:
                    prefix_raw = pending[:ws + 1]
                    rest_raw = pending[ws + 1:]
                    if not _has_open_quote(prefix_raw) and not _STDERR_SENSITIVE_CTX.search(prefix_raw):
                        prefix_red = remote_agent.redact_text(prefix_raw)
                        rest_red = remote_agent.redact_text(rest_raw)
                        if remote_agent.redact_text(pending) == prefix_red + rest_red:
                            emit(prefix_red)
                            pending = rest_raw
                            continue
                # Never emit an unverified overflow window raw: replace the unresolved region with a fixed mask
                # while keeping bounded rolling tail/PEM tracking for the suppressed remainder of this line.
                emit("[已隐藏]…[已截断并隐藏尾部]\n")
                if pem_line.pem_open:
                    sup_tail = ""
                    feed_suppressed(pending)
                else:
                    reset_sup_state()
                    feed_suppressed(pending[-1024:])
                pending = ""
                suppress = True
                break

    def finish_pipeline() -> None:
        nonlocal pending
        if saw_bytes:
            tail_decoded = decoder.decode(b"", final=True)
            if tail_decoded:
                push_safe(exact_filter.feed(tail_decoded))
        push_safe(exact_filter.flush())
        if suppress:
            reset_sup_state()
        if key_mode == "wait_val_bs":
            emit("\\")
            reset_key_state()
        elif key_mode == "in_pem_probe":
            emit_pem_probe_fail()
            suffix = val_buf[len("-----BEGIN"):]
            reset_key_state()
            pending = suffix
        elif key_mode == "in_quoted":
            if val_quote == "'" and val_sq_pending:
                emit(_redact_synthetic_val(key_kind, val_buf + "'"))
            else:
                emit(_redact_synthetic_val(key_kind, val_buf))
            reset_key_state()
        elif key_mode == "in_quoted_overflow":
            if val_quote == "'" and val_sq_pending:
                emit("'")
            reset_key_state()
        elif key_mode == "in_edquoted":
            emit(_redact_synthetic_val(key_kind, val_buf))
            reset_key_state()
        elif key_mode == "in_auth_token":
            min_len = 12 if key_kind == "bearer_only" else 6
            emit("[已隐藏]" if len(val_buf) >= min_len and val_buf != "[已隐藏]" else val_buf)
            reset_key_state()
        elif key_mode == "in_unquoted":
            emit(_redact_unquoted_val(key_kind, val_buf))
            reset_key_state()
        elif key_mode is not None:
            reset_key_state()
        if pending:
            handle_line(pending)
            pending = ""

    fd = None
    try:
        cand = stream.fileno()
        if isinstance(cand, int) and cand >= 0:
            fd = cand
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        fd = None

    try:
        if fd is not None:
            try:
                os.set_blocking(fd, False)
            except OSError:
                fd = None
        if fd is not None:
            sel = selectors.DefaultSelector()
            try:
                sel.register(fd, selectors.EVENT_READ)
                stop_deadline = None
                while True:
                    stopping = stop_ev is not None and stop_ev.is_set()
                    if stopping and stop_deadline is None:
                        stop_deadline = time.monotonic() + drain_grace_s
                    events = sel.select(timeout=0.02 if stopping else 0.05)
                    if events:
                        hit_eof = False
                        budget = 65536
                        while budget > 0:
                            try:
                                raw = os.read(fd, 4096)
                            except BlockingIOError:
                                break
                            except OSError:
                                hit_eof = True
                                break
                            if not raw:
                                hit_eof = True
                                break
                            saw_bytes = True
                            budget -= len(raw)
                            chunk = decoder.decode(raw, final=False)
                            if chunk:
                                push_safe(exact_filter.feed(chunk))
                        if hit_eof:
                            break
                        if stopping and time.monotonic() >= stop_deadline:
                            break
                    elif stopping:
                        # Final non-blocking drain in case bytes arrived right as stop_ev was set
                        while True:
                            try:
                                raw = os.read(fd, 4096)
                            except (BlockingIOError, OSError):
                                break
                            if not raw:
                                break
                            saw_bytes = True
                            chunk = decoder.decode(raw, final=False)
                            if chunk:
                                push_safe(exact_filter.feed(chunk))
                        break
            finally:
                try:
                    sel.close()
                except Exception:
                    pass
        else:
            while True:
                if stop_ev is not None and stop_ev.is_set():
                    break
                raw = stream.read(4096)
                if not raw:
                    break
                if isinstance(raw, bytes):
                    saw_bytes = True
                    chunk = decoder.decode(raw, final=False)
                else:
                    chunk = raw
                if chunk:
                    push_safe(exact_filter.feed(chunk))
        finish_pipeline()
    except (OSError, ValueError):
        try:
            finish_pipeline()
        except Exception:
            pass
    finally:
        if tail_box is not None and not tail_box:
            tail_box.append(tail[-500:])
        try:
            stream.close()
        except Exception:
            pass
