"""Shared helpers for the bridge, notify.py, workdoc.py, ask.py and spawn_session.py.

- lark(): one lark-cli call with the bot profile, argv only (no shell), JSON envelope parsed; errors reduced to a short
  code/message so raw responses (which may echo request bodies) never reach logs.
- Outbox: every outgoing chunk carries a fixed idempotency key (Lark de-duplicates on it for about an hour), so a send
  that is retried after a network error or 429 is never shown twice. Failed chunks wait in outbox.json, in order.
- redact(): exact secrets from local key files first, then common token formats.
"""
import fcntl
import hashlib
import json
import os
import re
import shutil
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

CLI = config.LARK_CLI
PROFILE = config.LARK_PROFILE
USER_OPEN_ID = config.USER_OPEN_ID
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
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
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
            return " ".join(parts)[:300]
    except (ValueError, AttributeError):
        pass
    return redact(raw.strip().splitlines()[-1] if raw.strip() else f"exit {proc.returncode}")[:300]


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
_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"),
    re.compile(r"\b[tue]-[A-Za-z0-9]{2}[A-Za-z0-9_\-]{30,}"),  # Lark tenant/user/app access tokens
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"(?i)\b((?:api[_-]?key|secret|token|passwd|password|access[_-]?key)[A-Za-z0-9_]*\s*[=:]\s*)"
               r"(['\"]?)[^\s'\"]{6,}\2"),
]
_exact_cache = {"mtime": None, "values": []}


def _exact_secrets():
    files = [Path(p).expanduser() for p in (setting("REDACT_FILES") or [])]
    asr_key = setting("ASR_KEY_FILE")  # the speech-to-text key file, if any (voice.py)
    if asr_key:
        files.append(Path(asr_key).expanduser())
    stamp = tuple((str(f), f.stat().st_mtime) for f in files if f.exists())
    if _exact_cache["mtime"] != stamp:
        values = []
        for f in files:
            try:
                for line in f.read_text(errors="ignore").splitlines():
                    v = line.strip().split("=", 1)[-1].strip().strip("'\"")
                    if len(v) >= 8:
                        values.append(v)
            except OSError:
                continue
        _exact_cache.update(mtime=stamp, values=sorted(set(values), key=len, reverse=True))
    return _exact_cache["values"]


def redact(text: str) -> str:
    if not text:
        return text
    for secret in _exact_secrets():
        text = text.replace(secret, "[已隐藏]")
    for pat in _PATTERNS:
        if pat.groups >= 1 and pat.pattern.startswith("(?i)"):
            text = pat.sub(lambda m: m.group(1) + "[已隐藏]", text)
        else:
            text = pat.sub("[已隐藏]", text)
    return text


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
    kind, target = ("chat", chat_id) if chat_id else ("user", user_id or USER_OPEN_ID)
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
    kind, target = ("chat", chat_id) if chat_id else ("user", user_id or USER_OPEN_ID)
    item = {"kind": kind, "target": target, "msg_type": "interactive",
            "body": json.dumps(card, ensure_ascii=False), "key": _key(seed or uuid.uuid4().hex, 0)}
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
        c["header"] = {"title": {"tag": "plain_text", "content": title[:100]}, "template": template or "blue"}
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
