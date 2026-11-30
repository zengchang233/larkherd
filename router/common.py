"""Shared helpers for the bridge, notify.py, workdoc.py, ask.py and spawn_session.py.

- lark(): one lark-cli call with the bot profile, argv only (no shell), JSON envelope parsed; errors reduced to a short
  code/message so raw responses (which may echo request bodies) never reach logs.
- Outbox: every outgoing chunk carries a fixed idempotency key (Lark de-duplicates on it for about an hour), so a send
  that is retried after a network error or 429 is never shown twice. Failed chunks wait in outbox.json, in order.
- redact(): exact secrets from local key files first, then common token formats.
"""
import codecs
import errno
import fcntl
import hashlib
import io
import json
import os
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Optional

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
             "dial tcp", "no such host", "i/o timeout", "TLS", "99991400", "context deadline",
             "malformed_response", "missing_message_id")

MAX_TEXT_CONTENT_BYTES = 150 * 1024
MAX_POST_CONTENT_BYTES = 30 * 1024
MAX_CARD_CONTENT_BYTES = 30 * 1024
_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._-]{1,50}$")
_SAFE_TOKEN_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{1,128}$")
_MESSAGE_ID_RE = re.compile(r"^om_[A-Za-z0-9_]{1,80}$")

_FSIZE_EXEC = (
    "import os, resource, signal, sys\n"
    "lim = int(sys.argv[1])\n"
    "os.umask(0o077)\n"
    "if lim > 0:\n"
    "    if hasattr(signal, 'SIGXFSZ'):\n"
    "        signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
    "    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
    "    if hard != resource.RLIM_INFINITY:\n"
    "        lim = min(lim, hard)\n"
    "    resource.setrlimit(resource.RLIMIT_FSIZE, (lim, lim))\n"
    "os.execvpe(sys.argv[2], sys.argv[2:], os.environ)\n"
)

_log_lock = threading.Lock()


def wrap_fsize_argv(cmd, max_bytes: int):
    """Wrap an argv list so the target process executes with umask(077) and RLIMIT_FSIZE=max_bytes+1
    without using preexec_fn in a multithreaded process."""
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        return list(cmd)
    py = sys.executable or "python3"
    return [py, "-I", "-c", _FSIZE_EXEC, str(max_bytes + 1)] + list(cmd)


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


def ensure_managed_dir(path: Path, *, root: Path = None, create_root_parents: bool = False) -> Path:
    """Create/verify a bridge-managed directory (0700) without following symlinks or chmodding host ancestors.
    When root is provided, every component from root down to path is verified/tightened via O_NOFOLLOW descriptors."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    target = Path(os.path.abspath(str(path)))
    uid = os.getuid()
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)

    def _ensure_one(base_path: Path, *, allow_parents: bool) -> int:
        try:
            st = os.lstat(base_path)
        except FileNotFoundError:
            if allow_parents:
                parent = base_path.parent
                if parent != base_path and not os.path.exists(parent):
                    os.makedirs(parent, exist_ok=True)
            try:
                os.mkdir(base_path, 0o700)
            except FileExistsError:
                pass
            st = os.lstat(base_path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
            raise PermissionError(f"unsafe_dir:{base_path}")
        fd = os.open(str(base_path), dir_flags)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISDIR(fst.st_mode) or fst.st_uid != uid:
                raise PermissionError(f"unsafe_dir:{base_path}")
            if stat.S_IMODE(fst.st_mode) != 0o700:
                os.fchmod(fd, 0o700)
            return fd
        except Exception:
            os.close(fd)
            raise

    if root is None:
        fd = _ensure_one(target, allow_parents=create_root_parents)
        os.close(fd)
        return target

    root_abs = Path(os.path.abspath(str(root)))
    try:
        rel = target.relative_to(root_abs)
    except ValueError as exc:
        raise PermissionError(f"dir_outside_root:{target}") from exc

    cur_fd = _ensure_one(root_abs, allow_parents=create_root_parents)
    try:
        for seg in rel.parts:
            if seg in ("", ".", ".."):
                raise PermissionError(f"unsafe_dir_segment:{seg}")
            try:
                nxt_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(seg, 0o700, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                nxt_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise PermissionError(f"unsafe_dir:{target}") from exc
                raise
            try:
                fst = os.fstat(nxt_fd)
                if not stat.S_ISDIR(fst.st_mode) or fst.st_uid != uid:
                    raise PermissionError(f"unsafe_dir:{target}")
                if stat.S_IMODE(fst.st_mode) != 0o700:
                    os.fchmod(nxt_fd, 0o700)
            except Exception:
                os.close(nxt_fd)
                raise
            os.close(cur_fd)
            cur_fd = nxt_fd
    finally:
        try:
            os.close(cur_fd)
        except OSError:
            pass
    return target


def open_private_append(path: Path):
    """Open a regular current-UID private log file (0600) for append without following symlinks or blocking on FIFOs."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    target = Path(path)
    if target.is_symlink():
        raise PermissionError(f"unsafe_log_symlink:{target}")
    flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = -1
    try:
        fd = os.open(str(target), flags, 0o600)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise PermissionError(f"unsafe_log_file:{target}")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        try:
            os.set_blocking(fd, True)
        except OSError:
            pass
        fh = os.fdopen(fd, "a", encoding="utf-8")
        fd = -1
        return fh
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO, errno.ENOTDIR):
            raise PermissionError(f"unsafe_log_file:{target}") from exc
        raise
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


@contextmanager
def private_prompt_file(text: str, *, root: Path = None):
    """Create a per-invocation 0700 directory under a bridge-owned temp root containing a 0600 UTF-8 prompt file,
    closed before yielding its path and cleaned up on exit."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    if not isinstance(text, str) or "\x00" in text:
        raise ValueError("invalid_prompt_file_text")
    data = text.encode("utf-8", errors="strict")
    base = Path(root) if root is not None else (HERE / ".tmp-prompts")
    ensure_managed_dir(base)
    inv_dir = None
    for _ in range(16):
        cand = base / f"p-{os.getpid()}-{secrets.token_hex(8)}"
        try:
            os.mkdir(cand, 0o700)
            inv_dir = cand
            break
        except FileExistsError:
            continue
    if inv_dir is None:
        raise OSError(errno.EEXIST, "prompt_dir_create_failed")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    dfd = -1
    fd = -1
    try:
        dfd = os.open(str(inv_dir), dir_flags)
        dst = os.fstat(dfd)
        if not stat.S_ISDIR(dst.st_mode) or dst.st_uid != os.getuid():
            raise PermissionError("unsafe_prompt_dir")
        if stat.S_IMODE(dst.st_mode) != 0o700:
            os.fchmod(dfd, 0o700)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        fd = os.open("system.txt", flags, 0o600, dir_fd=dfd)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() or fst.st_nlink != 1:
            raise PermissionError("unsafe_prompt_file")
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            n = os.write(fd, view[sent:])
            if n <= 0:
                raise OSError(errno.EIO, "short_write")
            sent += n
        os.close(fd)
        fd = -1
        os.close(dfd)
        dfd = -1
        yield str(inv_dir / "system.txt")
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if dfd >= 0:
            try:
                os.close(dfd)
            except OSError:
                pass
        shutil.rmtree(inv_dir, ignore_errors=True)


def log(msg: str, logfile: Path = None) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {redact(str(msg))}"
    with _log_lock:
        with open_private_append(logfile or LOG) as f:
            f.write(line + "\n")


# ---------------------------------------------------------------- json state
def read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, value) -> None:
    path = Path(path)
    if path.is_symlink():
        raise PermissionError(f"unsafe_json_symlink:{path}")
    fd, tmp = tempfile.mkstemp(prefix="." + path.name, dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


@contextmanager
def file_lock(path: Path):
    """Cross-process lock for small JSON stores shared by the bridge and session-side scripts."""
    lock_path = str(path) + ".lock"
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    fd = -1
    last_exc = None
    for _ in range(16):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | nofollow | cloexec, 0o600)
            break
        except FileExistsError:
            try:
                fd = os.open(lock_path, os.O_RDWR | nofollow | cloexec, 0o600)
                break
            except FileNotFoundError as exc:
                last_exc = exc
                continue
        except OSError as exc:
            if exc.errno == errno.ENOENT and Path(lock_path).parent.exists():
                last_exc = exc
                continue
            raise
    if fd < 0:
        raise (last_exc or OSError(errno.ENOENT, "could not open lock file", lock_path))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError(f"unsafe_lock:{lock_path}")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise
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


class NoEffectError(str):
    """Error string carrying positive provenance that the target Lark write endpoint rejected or
    never received the request (local validation, pre-effect TAT error, or validated API business
    refusal)."""

    def __new__(cls, text: str, *, provenance: str = "api_refusal"):
        obj = super().__new__(cls, str(text))
        obj.provenance = str(provenance or "api_refusal")
        return obj


class AmbiguousError(str):
    """Error string carrying explicit provenance from CLI/transport/response parsing that an
    external write outcome could not be proved absent (e.g., raw non-JSON CLI stderr, response
    decode failure, timeout, or unvalidated error envelope)."""

    def __new__(cls, text: str, *, provenance: str = "cli_ambiguous"):
        obj = super().__new__(cls, str(text))
        obj.provenance = str(provenance or "cli_ambiguous")
        return obj


_DEFINITE_API_ERROR_TYPES = frozenset({
    "api", "api_error", "validation", "invalid_argument", "invalid_request",
    "permission_denied", "forbidden", "bad_request",
})

_DEFINITE_REFUSAL_CODES = frozenset({
    "permission_denied", "forbidden", "bad_request", "invalid_argument",
    "invalid_markdown", "card_refused",
})

_LARK_BUSINESS_CODE_RE = re.compile(r"^(?:(?:api|code)\s+)?(\d{5,8})(?:\s|$)", re.I)

_AMBIGUOUS_API_HINTS = (
    "unexpected end of json", "invalid character", "unmarshal", "json decode", "failed to decode",
    "failed to parse", "decode response", "parse response", "malformed_response",
    "timed out", "timeout", "deadline", "broken pipe", "reset by peer",
    "bad gateway", "service unavailable", "gateway timeout", "internal server error",
    "eof", "connection", "network", "unknown", "ambiguous", "send_failed",
    "delivery_unknown", "outbox_full", "outbox_write_failed",
)


def _has_ambiguous_api_hint(msg: str) -> bool:
    low = (msg or "").lower()
    return any(tok in low for tok in _AMBIGUOUS_API_HINTS)


def _int_error_code(val) -> Optional[int]:
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str) and val.strip().isdigit():
        try:
            return int(val.strip())
        except ValueError:
            return None
    return None


def _is_definite_business_code(code_int: Optional[int]) -> bool:
    if code_int is None or code_int <= 0:
        return False
    if 500 <= code_int <= 599 or code_int in (408, 429, 99991400):
        return False
    return (400 <= code_int < 500) or (code_int >= 10000)


def _extract_payload_error(obj) -> str:
    if not isinstance(obj, dict):
        return ""
    err = obj.get("error")
    if isinstance(err, dict):
        parts = [str(err.get(k)) for k in ("type", "code", "message") if err.get(k) not in (None, "")]
        if parts:
            return redact(" ".join(parts))[:300]
    elif isinstance(err, str) and err.strip():
        return redact(err.strip())[:300]
    code = obj.get("code")
    if isinstance(code, int) and not isinstance(code, bool) and code != 0:
        msg = obj.get("msg") or obj.get("message") or ""
        text = f"{code} {msg}".strip() if msg else str(code)
        return redact(text)[:300]
    return ""


_SUCCESS_STATUS_TOKENS = frozenset({
    "ok", "success", "succeeded", "sent", "delivered", "accepted", "queued",
})

_DELIVERY_ID_KEYS = (
    "message_id", "msg_id", "open_message_id", "root_id", "parent_id", "thread_id",
)

_DELIVERY_BOOL_KEYS = ("delivered", "sent", "success")


def _has_delivery_evidence(obj, *, _depth: int = 0) -> bool:
    """True when a parsed JSON response carries returned delivery/effect evidence (such as a
    message ID or success marker) that contradicts claiming the request had no effect."""
    if not isinstance(obj, dict) or _depth > 2:
        return False
    st = obj.get("status")
    if isinstance(st, str) and st.strip().lower() in _SUCCESS_STATUS_TOKENS:
        return True
    for key in _DELIVERY_BOOL_KEYS:
        if obj.get(key) is True:
            return True
    for key in _DELIVERY_ID_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return True
    msg_obj = obj.get("message")
    if isinstance(msg_obj, dict) and _has_delivery_evidence(msg_obj, _depth=_depth + 1):
        return True
    sub = obj.get("data")
    if isinstance(sub, dict):
        if sub.get("ok") is True:
            return True
        sub_code = sub.get("code")
        if isinstance(sub_code, int) and not isinstance(sub_code, bool) and sub_code == 0:
            return True
        if _has_delivery_evidence(sub, _depth=_depth + 1):
            return True
    return False


def _raw_has_delivery_hint(raw: str) -> bool:
    low = (raw or "").lower()
    return any(
        tok in low
        for tok in ("message_id", "msg_id", "open_message_id", '"code":0', '"code": 0', '"ok":true', '"ok": true')
    )


def _envelope_has_error_field(parsed: dict) -> bool:
    err = parsed.get("error")
    if isinstance(err, dict):
        return bool(err)
    if isinstance(err, str):
        return bool(err.strip())
    return bool(err)


def _envelope_contradiction_reason(parsed: dict) -> str:
    """Validate all outcome-bearing fields of a JSON response together. Returns a non-empty reason
    whenever status, error, code, or delivery-evidence fields are malformed or mutually contradictory."""
    if not isinstance(parsed, dict):
        return "malformed_response"
    has_ok = "ok" in parsed
    has_code = "code" in parsed
    if has_ok and not isinstance(parsed["ok"], bool):
        return "malformed_response"
    if has_code and (isinstance(parsed["code"], bool) or not isinstance(parsed["code"], int)):
        return "malformed_response"
    has_err = _envelope_has_error_field(parsed)
    has_delivery = _has_delivery_evidence(parsed)
    if has_ok and has_code:
        if (parsed["ok"] is True and parsed["code"] != 0) or (parsed["ok"] is False and parsed["code"] == 0):
            return "malformed_response_contradictory_status"
    if has_ok and parsed["ok"] is True and has_err:
        return "malformed_response_contradictory_status"
    if has_code and parsed["code"] == 0 and has_err:
        return "malformed_response_contradictory_status"
    if has_delivery and (has_err or (has_ok and parsed["ok"] is False) or (has_code and parsed["code"] != 0)):
        return "malformed_response_contradictory_delivery"
    top_code = _int_error_code(parsed.get("code"))
    err_obj = parsed.get("error")
    err_code = _int_error_code(err_obj.get("code")) if isinstance(err_obj, dict) else None
    if top_code is not None and err_code is not None and top_code != err_code:
        return "malformed_response_contradictory_code"
    return ""


def _classify_payload_error(parsed) -> str:
    """Extract and classify an error from a parsed JSON envelope. Validates all outcome-bearing
    fields first so any contradictory success status, conflicting code, or returned delivery
    evidence yields `AmbiguousError`; returns `NoEffectError` only on validated pre-effect TAT
    failures or non-contradictory API business refusals."""
    if not isinstance(parsed, dict):
        return ""
    contradiction = _envelope_contradiction_reason(parsed)
    if contradiction:
        return AmbiguousError(contradiction, provenance="contradictory_response")
    has_ok = "ok" in parsed
    has_code = "code" in parsed
    if ((has_ok and parsed["ok"] is True)
            or (has_code and parsed["code"] == 0)
            or _has_delivery_evidence(parsed)):
        return AmbiguousError("malformed_response_contradictory_status", provenance="contradictory_response")
    msg = _extract_payload_error(parsed)
    if not msg:
        return ""
    if tat_transient(msg):
        return NoEffectError(msg, provenance="tat_transient")
    if retryable(msg) or _has_ambiguous_api_hint(msg):
        return AmbiguousError(msg, provenance="envelope_ambiguous")
    top_code = _int_error_code(parsed.get("code"))
    err_obj = parsed.get("error")
    err_code = _int_error_code(err_obj.get("code")) if isinstance(err_obj, dict) else None
    err_type = str(err_obj.get("type") or "").strip().lower() if isinstance(err_obj, dict) else ""
    eff_code = err_code if err_code is not None else top_code
    if _is_definite_business_code(eff_code):
        return NoEffectError(msg, provenance="api_refusal")
    if err_type in _DEFINITE_API_ERROR_TYPES and eff_code is None:
        return NoEffectError(msg, provenance="api_refusal")
    return AmbiguousError(msg, provenance="envelope_unclassified")


def _inspect_cli_stream(raw: str) -> tuple:
    if not raw or not raw.strip():
        return ("empty", None, None)
    try:
        parsed = json.loads(raw)
    except ValueError:
        return ("raw", raw, None)
    if not isinstance(parsed, dict):
        return ("raw", raw, None)
    contradiction = _envelope_contradiction_reason(parsed)
    if contradiction:
        return ("contradictory", parsed, AmbiguousError(contradiction, provenance="contradictory_response"))
    has_ok = "ok" in parsed
    has_code = "code" in parsed
    if ((has_ok and parsed["ok"] is True)
            or (has_code and parsed["code"] == 0)
            or _has_delivery_evidence(parsed)):
        return ("success", parsed, None)
    classified = _classify_payload_error(parsed)
    if classified:
        return ("error", parsed, classified)
    return ("other_json", parsed, None)


def _short_error(proc) -> str:
    out_raw = proc.stdout or ""
    err_raw = proc.stderr or ""
    out_kind, _, out_err = _inspect_cli_stream(out_raw)
    err_kind, _, err_err = _inspect_cli_stream(err_raw)
    if out_kind == "contradictory":
        return out_err
    if err_kind == "contradictory":
        return err_err
    if out_kind == "success" or err_kind == "success":
        return AmbiguousError("malformed_response_contradictory_status", provenance="contradictory_response")
    if out_kind == "error" and err_kind == "error":
        if isinstance(out_err, AmbiguousError):
            return out_err
        if isinstance(err_err, AmbiguousError):
            return err_err
        if str(out_err) == str(err_err):
            return err_err
        return AmbiguousError("malformed_response_contradictory_streams", provenance="contradictory_response")
    if out_kind == "error" and err_kind == "empty":
        return out_err
    if err_kind == "error" and out_kind == "empty":
        return err_err
    if err_kind == "error" and out_kind == "raw":
        return AmbiguousError(str(err_err), provenance="unparseable_stdout")
    if out_kind == "error" and err_kind == "raw":
        if isinstance(out_err, AmbiguousError):
            return out_err
        red_err = redact(err_raw).strip()
        if retryable(red_err) or _has_ambiguous_api_hint(red_err) or _raw_has_delivery_hint(red_err):
            return AmbiguousError(str(out_err), provenance="ambiguous_stderr")
        if not tat_transient(red_err):
            return AmbiguousError(str(out_err), provenance="raw_cli_stderr")
        return out_err
    raw = err_raw.strip() or out_raw.strip()
    red = redact(raw).strip()
    lines = [ln for ln in red.splitlines() if ln.strip()]
    msg = (lines[-1] if lines else f"exit {proc.returncode}")[:300]
    if tat_transient(msg) and not out_raw.strip() and not _raw_has_delivery_hint(err_raw):
        return NoEffectError(msg, provenance="tat_transient")
    return AmbiguousError(msg, provenance="raw_cli_stderr")


def lark(args, data=None, timeout=90, runner=None, cwd=None):
    """Run lark-cli; return (ok, envelope_or_None, short_error). data (dict) goes through stdin, never argv.
    cwd: lark-cli only accepts file paths relative to its working directory."""
    runner = runner or subprocess.run
    cmd = [CLI, "--profile", PROFILE] + list(args)
    stdin = None
    if data is not None:
        if "--data" not in cmd:
            cmd += ["--data", "-"]
        stdin = json.dumps(data, ensure_ascii=False)
    try:
        kwargs = {"cwd": str(cwd)} if cwd else {}
        proc = runner(cmd, input=stdin, env=lark_env(), capture_output=True, text=True, timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        return False, None, AmbiguousError("timeout", provenance="timeout")
    except OSError as exc:
        return False, None, AmbiguousError(f"oserror {type(exc).__name__}", provenance="oserror")
    payload = None
    bad_json = False
    out_raw = proc.stdout or ""
    if out_raw.strip():
        try:
            parsed = json.loads(out_raw)
        except ValueError:
            bad_json = True
        else:
            if isinstance(parsed, dict):
                payload = parsed
            else:
                bad_json = True
    if proc.returncode != 0:
        return False, payload, _short_error(proc)
    if bad_json:
        return False, None, AmbiguousError("malformed_response", provenance="malformed_response")
    if isinstance(payload, dict):
        contradiction = _envelope_contradiction_reason(payload)
        if contradiction:
            return False, payload, AmbiguousError(contradiction, provenance="contradictory_response")
        if "ok" in payload and payload["ok"] is False:
            return False, payload, _short_error(proc)
        if "code" in payload and payload["code"] != 0:
            return False, payload, _short_error(proc)
        if _envelope_has_error_field(payload):
            return False, payload, _short_error(proc)
    return True, payload, ""



def agy_path() -> str:
    """agy: config.AGY, else on PATH, else ~/.local/bin/agy (where its installer puts it); one rule for every caller."""
    return str(setting("AGY", "") or shutil.which("agy") or Path.home() / ".local" / "bin" / "agy")


def tat_transient(err) -> bool:
    """lark-cli could not get a tenant token (Lark answered the token request with 429 or a 5xx). The request itself
    never reached the endpoint, so repeating it cannot duplicate a write."""
    if isinstance(err, AmbiguousError):
        return False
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
    if tat_transient(err):
        return True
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


_LOCAL_SEND_ERRORS = frozenset({
    "invalid_target_kind", "missing_target", "invalid_idempotency_key", "invalid_body",
    "invalid_mode", "invalid_msg_type", "invalid_card_json", "card_too_large",
})


def is_definite_no_effect_error(err: str) -> bool:
    """True only when positive provenance proves the target Lark write endpoint rejected or never
    received the request. Explicit `AmbiguousError` values, unclassified CLI stderr, response
    decode errors, and transport failures return False (ambiguous)."""
    if not isinstance(err, str):
        return False
    if isinstance(err, AmbiguousError):
        return False
    s = err.strip()
    if not s:
        return False
    if isinstance(err, NoEffectError):
        return True
    if s in _LOCAL_SEND_ERRORS or s in ("message_too_large", "missing_chat_id"):
        return True
    if tat_transient(s):
        return True
    if retryable(s) or _has_ambiguous_api_hint(s):
        return False
    if s.lower() in _DEFINITE_REFUSAL_CODES:
        return True
    m = _LARK_BUSINESS_CODE_RE.match(s)
    if m and _is_definite_business_code(_int_error_code(m.group(1))):
        return True
    return False


def _should_fallback_to_text(item: dict, err: str) -> bool:
    return (
        item.get("msg_type") != "interactive"
        and item.get("mode", "markdown") == "markdown"
        and is_definite_no_effect_error(err)
        and err not in _LOCAL_SEND_ERRORS
        and not tat_transient(err)
    )


def _send_one(item) -> tuple:
    if not isinstance(item, dict):
        return False, None, NoEffectError("invalid_body", provenance="local_validation")
    kind = item.get("kind")
    if kind == "chat":
        receive_id_type = "chat_id"
    elif kind == "user":
        receive_id_type = "open_id"
    else:
        return False, None, NoEffectError("invalid_target_kind", provenance="local_validation")
    target = item.get("target")
    if not isinstance(target, str) or not _SAFE_TOKEN_RE.fullmatch(target):
        return False, None, NoEffectError("missing_target", provenance="local_validation")
    key = item.get("key")
    if not isinstance(key, str) or not _IDEMPOTENCY_KEY_RE.fullmatch(key):
        return False, None, NoEffectError("invalid_idempotency_key", provenance="local_validation")
    body = item.get("body")
    if not isinstance(body, str):
        return False, None, NoEffectError("invalid_body", provenance="local_validation")

    raw_msg_type = item.get("msg_type")
    if raw_msg_type == "interactive":
        try:
            card_obj = json.loads(body)
        except ValueError:
            return False, None, NoEffectError("invalid_card_json", provenance="local_validation")
        if not isinstance(card_obj, dict):
            return False, None, NoEffectError("invalid_card_json", provenance="local_validation")
        msg_type = "interactive"
        content_str = json.dumps(card_obj, ensure_ascii=False)
        if len(content_str.encode("utf-8")) > MAX_CARD_CONTENT_BYTES:
            return False, None, NoEffectError("card_too_large", provenance="local_validation")
    elif raw_msg_type not in (None, ""):
        return False, None, NoEffectError("invalid_msg_type", provenance="local_validation")
    else:
        mode = item.get("mode", "markdown")
        if mode == "text":
            msg_type = "text"
            content_str = json.dumps({"text": body}, ensure_ascii=False)
            if len(content_str.encode("utf-8")) > MAX_TEXT_CONTENT_BYTES:
                return False, None, NoEffectError("message_too_large", provenance="local_validation")
        elif mode == "markdown":
            msg_type = "post"
            content_str = json.dumps({"zh_cn": {"content": [[{"tag": "md", "text": body}]]}}, ensure_ascii=False)
            if len(content_str.encode("utf-8")) > MAX_POST_CONTENT_BYTES:
                return False, None, NoEffectError("message_too_large", provenance="local_validation")
        else:
            return False, None, NoEffectError("invalid_mode", provenance="local_validation")

    params = json.dumps({"receive_id_type": receive_id_type}, ensure_ascii=False, separators=(",", ":"))
    args = ["api", "POST", "/open-apis/im/v1/messages", "--as", "bot", "--params", params]
    req_data = {
        "receive_id": target,
        "msg_type": msg_type,
        "content": content_str,
        "uuid": key,
    }
    ok, payload, err = lark(args, data=req_data)
    if not ok:
        return False, None, err or AmbiguousError("send_failed", provenance="send_failed")
    if not isinstance(payload, dict):
        return False, None, AmbiguousError("malformed_response", provenance="malformed_response")
    has_ok = "ok" in payload
    has_code = "code" in payload
    if not has_ok and not has_code:
        return False, None, AmbiguousError("malformed_response_ambiguous_envelope", provenance="malformed_response")
    contradiction = _envelope_contradiction_reason(payload)
    if contradiction:
        return False, None, AmbiguousError(contradiction, provenance="contradictory_response")
    if has_ok and payload["ok"] is not True:
        return False, None, _classify_payload_error(payload) or AmbiguousError("malformed_response", provenance="malformed_response")
    if has_code and payload["code"] != 0:
        return False, None, _classify_payload_error(payload) or AmbiguousError(f"code {payload['code']}", provenance="malformed_response")
    if _envelope_has_error_field(payload):
        return False, None, _classify_payload_error(payload) or AmbiguousError("api_error", provenance="malformed_response")
    data = payload.get("data")
    if not isinstance(data, dict):
        return False, None, AmbiguousError("malformed_response_missing_message_id", provenance="malformed_response")
    mid = data.get("message_id")
    if not isinstance(mid, str) or not _MESSAGE_ID_RE.fullmatch(mid):
        return False, None, AmbiguousError("malformed_response_invalid_message_id", provenance="malformed_response")
    return True, mid, ""


_outbox_lock = threading.Lock()
_outbox_drain_lock = threading.Lock()
OUTBOX_MAX_ITEMS = 500
OUTBOX_REJECTED_MAX = 500


def outbox_rejected_path() -> Path:
    """Durable diagnosable ledger for items permanently rejected after repeated non-retryable flush failures."""
    return OUTBOX.parent / (OUTBOX.stem + "-rejected.json")


def _read_outbox_strict() -> list:
    """Read OUTBOX under lock; treat missing/empty file as [], but raise on corrupt non-list JSON."""
    if not OUTBOX.exists():
        return []
    raw_text = OUTBOX.read_text(encoding="utf-8")
    if not raw_text.strip():
        return []
    parsed = json.loads(raw_text)
    if not isinstance(parsed, list):
        raise ValueError("outbox_corrupt")
    return list(parsed)


def _record_outbox_rejected(records: list) -> None:
    if not records:
        return
    rpath = outbox_rejected_path()
    with file_lock(rpath):
        existing = read_json(rpath, [])
        items = list(existing) if isinstance(existing, list) else []
        seen_ids = {it.get("id") for it in items if isinstance(it, dict) and it.get("id")}
        for rec in records:
            rid = rec.get("id")
            if rid and rid in seen_ids:
                continue
            items.append(rec)
            if rid:
                seen_ids.add(rid)
        write_json(rpath, items[-OUTBOX_REJECTED_MAX:])


def _ensure_outbox_id(item: dict) -> dict:
    out = dict(item)
    if not isinstance(out.get("id"), str) or not out["id"]:
        out["id"] = uuid.uuid4().hex
    return out


def _outbox_add(items, *, max_items: Optional[int] = None) -> int:
    """Atomically admit `items` into OUTBOX without ever evicting previously acknowledged items.
    Returns exact count accepted (`len(stamped)` on success, or `0` if capacity would be exceeded)."""
    stamped = [_ensure_outbox_id(it) for it in items if isinstance(it, dict)]
    if not stamped:
        return 0
    cap = OUTBOX_MAX_ITEMS if max_items is None else int(max_items)
    with _outbox_lock, file_lock(OUTBOX):
        box = _read_outbox_strict()
        if cap >= 0 and len(box) + len(stamped) > cap:
            return 0
        box.extend(stamped)
        write_json(OUTBOX, box)
        return len(stamped)


def flush_outbox(sender=_send_one) -> int:
    """Send queued chunks in order without holding the queue lock during network I/O.
    Never evicts acknowledged items; stops at the first retryable failure; falls back to plain text only on
    non-retryable refusal; records permanently rejected items to `outbox_rejected_path()` before removal."""
    sent = 0
    drain_lock_path = OUTBOX.parent / (OUTBOX.name + ".drain")
    with _outbox_drain_lock, file_lock(drain_lock_path):
        with _outbox_lock, file_lock(OUTBOX):
            raw = read_json(OUTBOX, [])
            box = list(raw) if isinstance(raw, list) else []
            if not box:
                return 0
            stamped = False
            snapshot = []
            for entry in box:
                if not isinstance(entry, dict):
                    stamped = True
                    continue
                if not isinstance(entry.get("id"), str) or not entry["id"]:
                    entry = _ensure_outbox_id(entry)
                    stamped = True
                snapshot.append(dict(entry))
            if stamped:
                write_json(OUTBOX, snapshot)

        removed_ids = set()
        updates = {}
        permanently_rejected = []
        try:
            for item in snapshot:
                iid = item["id"]
                cur = dict(item)
                ok, _, err = sender(cur)
                if not ok and _should_fallback_to_text(cur, err):
                    cur = dict(cur, mode="text")
                    ok, _, err = sender(cur)
                if ok:
                    sent += 1
                    removed_ids.add(iid)
                    continue
                cur["attempts"] = cur.get("attempts", 0) + 1
                if retryable(err):
                    updates[iid] = cur
                    break
                if cur["attempts"] < 3:
                    updates[iid] = cur
                else:
                    safe_err = redact(err or "rejected")[:300]
                    log(f"outbox permanent reject after {cur['attempts']} attempts: {safe_err}")
                    permanently_rejected.append({
                        "id": iid,
                        "key": cur.get("key"),
                        "kind": cur.get("kind"),
                        "target": cur.get("target"),
                        "mode": cur.get("mode"),
                        "body": redact(str(cur.get("body") or "")),
                        "created": cur.get("created"),
                        "attempts": cur["attempts"],
                        "rejected_at": int(time.time()),
                        "error": safe_err,
                        "disposition": "permanently_rejected",
                    })
                    removed_ids.add(iid)
        finally:
            if permanently_rejected:
                try:
                    _record_outbox_rejected(permanently_rejected)
                except Exception as exc:
                    log(f"outbox reject ledger write failed: {redact(str(exc))}")
                    for rec in permanently_rejected:
                        rid = rec.get("id")
                        if rid:
                            removed_ids.discard(rid)
                            for snap_it in snapshot:
                                if snap_it.get("id") == rid:
                                    updates[rid] = dict(snap_it, attempts=rec["attempts"])
                                    break
            if removed_ids or updates:
                with _outbox_lock, file_lock(OUTBOX):
                    raw_now = read_json(OUTBOX, [])
                    cur_box = list(raw_now) if isinstance(raw_now, list) else []
                    merged = []
                    for entry in cur_box:
                        if not isinstance(entry, dict):
                            continue
                        iid = entry.get("id")
                        if iid in removed_ids:
                            continue
                        if iid in updates:
                            merged.append(updates[iid])
                        else:
                            merged.append(entry)
                    write_json(OUTBOX, merged)
    return sent


def outbox_size() -> int:
    return len(read_json(OUTBOX, []))


class SendReceipt(list):
    """List of landed message IDs with structured delivery outcome metadata.
    `status` is one of:
      - "delivered": every chunk landed directly
      - "queued": remaining chunks were durably accepted into OUTBOX (zero failed chunks)
      - "rejected": zero chunks landed, zero chunks were queued, and error provenance proved zero external effect
      - "uncertain": partial outcome or ambiguous dispatch where an external effect may already have occurred
    """

    def __init__(self, mids=(), *, status: str = "delivered", total_chunks: Optional[int] = None,
                 queued_chunks: int = 0, failed_chunks: int = 0, reason: str = "", ambiguous: bool = False):
        super().__init__(mids or ())
        self.status = status
        self.total_chunks = len(self) if total_chunks is None else int(total_chunks)
        self.queued_chunks = int(queued_chunks)
        self.failed_chunks = int(failed_chunks)
        self.reason = str(reason or "")
        self.ambiguous = bool(ambiguous or status == "uncertain")

    @property
    def durable(self) -> bool:
        """True only when every chunk either landed or was durably accepted into OUTBOX."""
        return self.status in ("delivered", "queued") and self.failed_chunks == 0 and not self.ambiguous


def send(text: str, *, chat_id: str = None, user_id: str = None, mention: str = None, progress: bool = False,
         seed: str = None, sender=_send_one, sleep=time.sleep) -> SendReceipt:
    """Send text (split, with fixed idempotency keys). Returns a `SendReceipt(list)` containing message ids
    of the chunks that landed plus structured delivery status (`delivered`, `queued`, `rejected`, or `uncertain`).

    progress=True marks throw-away status lines ("还在处理中"): they are not queued when the network is down.
    """
    kind, target = ("chat", chat_id) if chat_id else ("user", user_id or USER_OPEN_ID or load_server_owner(sync=True))
    seed = seed or uuid.uuid4().hex
    text = redact(text)
    parts = list(chunks(text))
    landed, queued = [], []
    failed = 0
    first_err = ""
    ambiguous_dispatch = False
    ambiguous_err = ""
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
        chunk_ambiguous = False
        chunk_ambiguous_err = ""
        for attempt in range(3):
            ok, mid, err = sender(item)
            if not ok and _should_fallback_to_text(item, err):
                item = dict(item, mode="text")
                ok, mid, err = sender(item)
            if ok:
                break
            if not is_definite_no_effect_error(err):
                chunk_ambiguous = True
                if not chunk_ambiguous_err:
                    chunk_ambiguous_err = err or "send_failed"
            if not retryable(err):
                break
            sleep(3 * (attempt + 1))
        if ok:
            landed.append(mid)
        else:
            if chunk_ambiguous:
                ambiguous_dispatch = True
                if not ambiguous_err:
                    ambiguous_err = chunk_ambiguous_err
            if retryable(err) and not progress:
                log(f"send queued to outbox ({err})")
                queued.append(item)
                if not first_err:
                    first_err = err or ""
            else:
                log(f"send failed: {err}")
                failed += 1
                if not first_err:
                    first_err = err or "send_failed"
        sleep(0.3)
    queued_count = 0
    if queued:
        try:
            accepted = _outbox_add(queued)
            if isinstance(accepted, int):
                queued_count = accepted
            else:
                queued_count = len(queued)
            if queued_count < len(queued):
                unaccepted = len(queued) - queued_count
                failed += unaccepted
                log(f"outbox capacity refused {unaccepted} chunk(s); retaining previously acknowledged items")
                first_err = f"outbox_full ({ambiguous_err})" if ambiguous_dispatch else "outbox_full"
        except Exception as exc:
            log(f"outbox write failed: {redact(str(exc))}")
            failed += len(queued)
            base_err = f"outbox_write_failed: {type(exc).__name__}"
            first_err = f"{base_err} ({ambiguous_err})" if ambiguous_dispatch else base_err
    safe_reason = redact(first_err)[:300] if first_err else ""
    if failed == 0:
        status = "queued" if queued_count > 0 else "delivered"
        is_ambiguous = False
    elif ambiguous_dispatch:
        status = "uncertain"
        is_ambiguous = True
    elif len(landed) == 0 and queued_count == 0:
        status = "rejected"
        is_ambiguous = False
    else:
        status = "uncertain"
        is_ambiguous = True
    return SendReceipt(
        landed, status=status, total_chunks=len(parts),
        queued_chunks=queued_count, failed_chunks=failed, reason=safe_reason,
        ambiguous=is_ambiguous,
    )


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
    with open_private_append(Path(errlog)) as fh:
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


# ------------------------------------------------------------------ paginated message catch-up
CATCHUP_PAGE_SIZE = 50
MAX_CATCHUP_PAGES = 20
CATCHUP_LOOKBACK_S = 30 * 60


class CatchUpResult(int):
    """Int-compatible catch-up outcome (int value == handled count).
    Never use truthiness on a CatchUpResult (0 messages is falsey); check .complete / .stopped."""

    def __new__(cls, count: int, *, complete: bool = True, stopped: bool = False,
                through_ms: Optional[int] = None, pages: int = 0, error: str = ""):
        obj = super().__new__(cls, int(count))
        obj.count = int(count)
        obj.complete = bool(complete)
        obj.stopped = bool(stopped)
        obj.through_ms = through_ms
        obj.pages = int(pages)
        obj.error = str(error or "")
        return obj


def _is_expired_page_token_error(err: str) -> bool:
    low = str(err or "").lower()
    return ("page_token" in low or "pagetoken" in low) and any(
        tok in low for tok in ("invalid", "expired", "illegal", "bad", "not found")
    )


def _chat_catchup_entry(cursors: Optional[dict], chat_id: str) -> dict:
    if not isinstance(cursors, dict):
        return {}
    entry = cursors.get(chat_id)
    if not isinstance(entry, dict):
        entry = {}
        cursors[chat_id] = entry
    return entry


def event_create_ms(ev_or_ts, *, default_sec: Optional[float] = None) -> int:
    """Extract a Lark event's message timestamp in milliseconds (falling back to default_sec / current time)."""
    raw = None
    if isinstance(ev_or_ts, dict):
        for key in ("create_time", "create_time_ms", "timestamp"):
            if ev_or_ts.get(key) not in (None, ""):
                raw = ev_or_ts[key]
                break
    elif ev_or_ts is not None:
        raw = ev_or_ts
    if raw is not None:
        try:
            val = float(raw)
            if val > 0:
                if val < 10**11:
                    val *= 1000.0
                return int(val)
        except (TypeError, ValueError):
            pass
    base = float(default_sec) if default_sec is not None else time.time()
    return max(0, int(base * 1000))


def _chat_disposition_key(chat_id: Optional[str]) -> str:
    return str(chat_id) if isinstance(chat_id, str) and chat_id else "_global"


def claim_message_disposition(
    cursors: dict,
    chat_id: Optional[str],
    mid: Optional[str],
    *,
    create_ms: Optional[int] = None,
    disposition: str = "uncertain",
    state_lock=None,
    persist_fn=None,
    seen: Optional[list] = None,
    seen_limit: int = 2000,
    now_sec: Optional[float] = None,
    state_dict: Optional[dict] = None,
) -> bool:
    """Atomically claim one message across live receipt and catch-up history in the durable disposition ledger.
    Persists the `'uncertain'` claim BEFORE side effects occur and rolls back on persistence failure."""
    if not isinstance(mid, str) or not mid:
        return False
    lock_cm = (lambda: state_lock) if state_lock is not None else nullcontext
    eff_ms = event_create_ms(create_ms, default_sec=now_sec) if create_ms is not None else event_create_ms(None, default_sec=now_sec)
    chat_key = _chat_disposition_key(chat_id)
    with lock_cm():
        if not isinstance(cursors, dict):
            return False
        entry = _chat_catchup_entry(cursors, chat_key)
        disps = entry.get("dispositions")
        if not isinstance(disps, dict):
            disps = {}
            entry["dispositions"] = disps
        if mid in disps:
            return False
        if chat_key != "_global":
            g_entry = cursors.get("_global")
            g_disps = g_entry.get("dispositions") if isinstance(g_entry, dict) else None
            if isinstance(g_disps, dict) and mid in g_disps:
                disps[mid] = dict(g_disps[mid])
                return False
        if seen is not None and mid in seen:
            disps[mid] = {"at": int(eff_ms), "d": "seen"}
            if callable(persist_fn):
                try:
                    persist_fn()
                except Exception:
                    disps.pop(mid, None)
                    raise
            return False
        old_seen = list(seen) if seen is not None else None
        old_state_seen = state_dict.get("seen") if isinstance(state_dict, dict) else None
        disps[mid] = {"at": int(eff_ms), "d": str(disposition)}
        if seen is not None:
            seen[:] = (seen + [mid])[-seen_limit:]
            if isinstance(state_dict, dict):
                state_dict["seen"] = list(seen)
        if callable(persist_fn):
            try:
                persist_fn()
            except Exception:
                disps.pop(mid, None)
                if seen is not None and old_seen is not None:
                    seen[:] = old_seen
                if isinstance(state_dict, dict):
                    if old_state_seen is None:
                        state_dict.pop("seen", None)
                    else:
                        state_dict["seen"] = old_state_seen
                raise
        return True


def finish_message_disposition(
    cursors: dict,
    chat_id: Optional[str],
    mid: Optional[str],
    *,
    create_ms: Optional[int] = None,
    disposition: str = "done",
    state_lock=None,
    persist_fn=None,
    now_sec: Optional[float] = None,
) -> None:
    """Update an admitted message's durable disposition (e.g., `'uncertain'` -> `'done'`)."""
    if not isinstance(mid, str) or not mid or not isinstance(cursors, dict):
        return
    lock_cm = (lambda: state_lock) if state_lock is not None else nullcontext
    chat_key = _chat_disposition_key(chat_id)
    with lock_cm():
        entry = _chat_catchup_entry(cursors, chat_key)
        disps = entry.get("dispositions")
        if not isinstance(disps, dict):
            disps = {}
            entry["dispositions"] = disps
        prev = disps.get(mid)
        if isinstance(prev, dict) and create_ms is None and isinstance(prev.get("at"), (int, float)):
            eff_ms = int(prev["at"])
        else:
            eff_ms = event_create_ms(create_ms, default_sec=now_sec) if create_ms is not None else event_create_ms(None, default_sec=now_sec)
        new_rec = {"at": int(eff_ms), "d": str(disposition)}
        if prev == new_rec:
            return
        disps[mid] = new_rec
        if callable(persist_fn):
            persist_fn()


def _prune_catchup_dispositions(
    entry: dict,
    *,
    has_active_cursor: bool,
    shared_floor_sec: Optional[float] = None,
    current_since_sec: Optional[float] = None,
) -> int:
    """Retire message dispositions ONLY once strictly older than the global replay floor,
    the current sweep's replay start, this chat's active cursor, and the next lookback overlap."""
    disps = entry.get("dispositions")
    if not isinstance(disps, dict) or not disps:
        return 0
    bounds_sec = []
    if has_active_cursor:
        active_start = entry.get("start_time")
        if isinstance(active_start, (int, float)) and not isinstance(active_start, bool):
            bounds_sec.append(float(active_start) - 60.0)
        else:
            return 0
    else:
        last_through = entry.get("last_through")
        if isinstance(last_through, (int, float)) and not isinstance(last_through, bool):
            bounds_sec.append(float(last_through) - CATCHUP_LOOKBACK_S - 60.0)
    if current_since_sec is not None and not isinstance(current_since_sec, bool):
        bounds_sec.append(float(current_since_sec) - CATCHUP_LOOKBACK_S - 60.0)
    if shared_floor_sec is not None and not isinstance(shared_floor_sec, bool):
        bounds_sec.append(float(shared_floor_sec) - CATCHUP_LOOKBACK_S - 60.0)
    if not bounds_sec:
        return 0
    cutoff_ms = max(0, int(min(bounds_sec) * 1000))
    removed = 0
    for mid in [k for k, v in list(disps.items()) if isinstance(v, dict) and int(v.get("at") or 0) < cutoff_ms]:
        disps.pop(mid, None)
        removed += 1
    return removed


def prune_catchup_store(
    cursors: dict,
    *,
    shared_floor_sec: Optional[float],
    state_lock=None,
    persist_fn=None,
) -> int:
    """Prune expired dispositions across all chats ONLY after the aggregate replay floor has safely advanced."""
    if not isinstance(cursors, dict) or shared_floor_sec is None or isinstance(shared_floor_sec, bool):
        return 0
    lock_cm = (lambda: state_lock) if state_lock is not None else nullcontext
    total_removed = 0
    with lock_cm():
        for entry in cursors.values():
            if not isinstance(entry, dict):
                continue
            has_active = "start_time" in entry and "end_time" in entry
            total_removed += _prune_catchup_dispositions(
                entry, has_active_cursor=has_active, shared_floor_sec=float(shared_floor_sec),
            )
    if total_removed and callable(persist_fn):
        persist_fn()
    return total_removed


def paginate_chat_messages(
    chat_id: str,
    since_sec: float,
    *,
    now_sec: float,
    api_call,
    on_item,
    cursors: Optional[dict] = None,
    page_size: int = CATCHUP_PAGE_SIZE,
    max_pages: int = MAX_CATCHUP_PAGES,
    log_fn=None,
    state_lock=None,
    persist_fn=None,
    shared_floor_sec: Optional[float] = None,
) -> CatchUpResult:
    """Fetch ascending history for one chat across all pages with bounded page count, resumable cursor,
    and replay-floor-bounded per-message disposition retention across overlaps, page caps, and restarts."""
    lock_cm = (lambda: state_lock) if state_lock is not None else nullcontext
    with lock_cm():
        cur = cursors.get(chat_id) if isinstance(cursors, dict) else None
        if isinstance(cur, dict) and "start_time" in cur and "end_time" in cur:
            start_time = int(cur["start_time"])
            end_time = int(cur["end_time"])
            token = cur.get("page_token") or None
            seen_tokens = set(cur.get("seen_tokens") or ())
        else:
            start_time = max(0, int(since_sec) - CATCHUP_LOOKBACK_S)
            end_time = max(start_time + 1, int(now_sec) + 1)
            token = None
            seen_tokens = set()

    def _commit_cursor(active: bool, cur_token, cur_seen_tokens, *, last_through: Optional[float] = None) -> None:
        if isinstance(cursors, dict):
            with lock_cm():
                entry = _chat_catchup_entry(cursors, chat_id)
                if active:
                    entry["start_time"] = start_time
                    entry["end_time"] = end_time
                    entry["page_token"] = cur_token
                    entry["seen_tokens"] = sorted(cur_seen_tokens)
                else:
                    for key in ("start_time", "end_time", "page_token", "seen_tokens"):
                        entry.pop(key, None)
                    if last_through is not None:
                        prev = entry.get("last_through")
                        if isinstance(prev, (int, float)) and not isinstance(prev, bool):
                            entry["last_through"] = max(float(last_through), float(prev))
                        else:
                            entry["last_through"] = float(last_through)
                _prune_catchup_dispositions(
                    entry,
                    has_active_cursor=active,
                    shared_floor_sec=shared_floor_sec,
                    current_since_sec=float(since_sec),
                )
        if callable(persist_fn):
            persist_fn()

    def _already_decided(mid: str) -> bool:
        if not mid or not isinstance(cursors, dict):
            return False
        with lock_cm():
            entry = cursors.get(chat_id)
            disps = entry.get("dispositions") if isinstance(entry, dict) else None
            if isinstance(disps, dict) and mid in disps:
                return True
            g_entry = cursors.get("_global")
            g_disps = g_entry.get("dispositions") if isinstance(g_entry, dict) else None
            return isinstance(g_disps, dict) and mid in g_disps

    def _record_disp(mid: str, created_ms: int, disp: str, *, persist: bool = False) -> None:
        if not mid or not isinstance(cursors, dict):
            return
        changed = False
        with lock_cm():
            entry = _chat_catchup_entry(cursors, chat_id)
            disps = entry.get("dispositions")
            if not isinstance(disps, dict):
                disps = {}
                entry["dispositions"] = disps
            new_rec = {"at": int(created_ms), "d": str(disp)}
            if disps.get(mid) != new_rec:
                disps[mid] = new_rec
                changed = True
        if persist and changed and callable(persist_fn):
            persist_fn()

    count = 0
    pages = 0
    restarted_expired = False
    eff_max = max(1, int(max_pages))
    while pages < eff_max:
        params = {
            "container_id_type": "chat",
            "container_id": chat_id,
            "start_time": str(start_time),
            "end_time": str(end_time),
            "sort_type": "ByCreateTimeAsc",
            "page_size": int(page_size),
        }
        if token:
            params["page_token"] = token
        ok, data, err = api_call(params)
        if not ok or not isinstance(data, dict):
            if token and not restarted_expired and _is_expired_page_token_error(err):
                restarted_expired = True
                if callable(log_fn):
                    log_fn(f"catch-up {chat_id}: saved page_token rejected ({err}); restarting same interval")
                token = None
                seen_tokens = set()
                continue
            _commit_cursor(True, token, seen_tokens)
            return CatchUpResult(count, complete=False, stopped=False, through_ms=None,
                                 pages=pages, error=str(err or "invalid_response"))
        pages += 1
        items = data.get("items")
        if items is None:
            items = []
        if not isinstance(items, list):
            _commit_cursor(True, token, seen_tokens)
            return CatchUpResult(count, complete=False, stopped=False, through_ms=None,
                                 pages=pages, error="invalid_items")
        for item in items:
            mid = item.get("message_id") if isinstance(item, dict) else None
            if isinstance(mid, str) and _already_decided(mid):
                continue
            try:
                created_ms = int((item.get("create_time") if isinstance(item, dict) else None) or int(now_sec * 1000))
            except (TypeError, ValueError):
                created_ms = int(now_sec * 1000)

            def _mark(disp: str, *, persist: bool = False, _mid=mid, _at=created_ms) -> None:
                if isinstance(_mid, str) and _mid:
                    _record_disp(_mid, _at, disp, persist=persist)

            try:
                outcome = on_item(item, _mark)
            except TypeError:
                outcome = on_item(item)
            if outcome == "stop":
                _commit_cursor(True, token, seen_tokens)
                return CatchUpResult(count, complete=False, stopped=True, through_ms=None, pages=pages)
            if outcome == "handled":
                count += 1
        has_more = bool(data.get("has_more"))
        if not has_more:
            through_sec = min(float(now_sec), float(end_time - 1))
            _commit_cursor(False, None, (), last_through=through_sec)
            return CatchUpResult(count, complete=True, stopped=False,
                                 through_ms=max(0, int(through_sec * 1000)), pages=pages)
        next_token = data.get("page_token")
        if (not isinstance(next_token, str) or not next_token.strip()
                or next_token == token or next_token in seen_tokens):
            _commit_cursor(True, token, seen_tokens)
            return CatchUpResult(count, complete=False, stopped=False, through_ms=None,
                                 pages=pages, error="invalid_page_token")
        seen_tokens.add(next_token)
        token = next_token
        _commit_cursor(True, token, seen_tokens)

    # Reached page cap while has_more is still True: preserve cursor so next pass continues at next page.
    _commit_cursor(True, token, seen_tokens)
    return CatchUpResult(count, complete=False, stopped=False, through_ms=None,
                         pages=pages, error="page_cap_reached")


def merge_catchup_results(results, fallback_ms: int) -> CatchUpResult:
    """Combine DM and group catch-up results into one completeness + minimum-watermark outcome."""
    total_count = 0
    total_pages = 0
    all_complete = True
    stopped = False
    min_through = None
    first_error = ""
    for r in results:
        if r is None:
            continue
        if isinstance(r, CatchUpResult):
            total_count += r.count
            total_pages += r.pages
            if r.stopped:
                stopped = True
            if not r.complete:
                all_complete = False
                if not first_error:
                    first_error = r.error
            elif r.through_ms is not None:
                min_through = r.through_ms if min_through is None else min(min_through, r.through_ms)
        elif isinstance(r, int) and not isinstance(r, bool):
            total_count += r
    through = (min_through if min_through is not None else fallback_ms) if (all_complete and not stopped) else None
    return CatchUpResult(total_count, complete=(all_complete and not stopped), stopped=stopped,
                         through_ms=through, pages=total_pages, error=first_error)
