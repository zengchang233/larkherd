"""Controlled front-desk turn executor (`claude -p` or `agy -p`).

Standalone (standard library only, zero local imports): executed directly as a fixed entrypoint for local Mac,
local server, and relayed server front-desk turns. Also provides portable secure file/JSON/lock primitives,
process-snapshot inspection, and 4-tuple frontdesk process record helpers reused by bridge modules.

Reads exactly one UTF-8 JSON line (envelope version 1, <= 1 MiB) followed by stdin EOF within 10 seconds,
loads only the sibling `frontdesk-exec.json` manifest under a shared lock on `frontdesk-exec.lock`, derives
engine argv, working directory, and allowlisted environment internally, publishes a locked 4-tuple process
record for the engine child PID, streams bounded output events (<= 1 MiB/line), and reaps the child before exit.
"""
from contextlib import contextmanager
import ctypes
import ctypes.util
import errno
import fcntl
import json
import math
import os
import re
import secrets
import selectors
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time

IDENTITY_PREFIXES = ("CLAUDECODE", "CLAUDE_CODE_SESSION", "CLAUDE_CODE_MESSAGING", "CLAUDE_CODE_HOST",
                     "CLAUDE_CODE_CHILD", "CLAUDE_CODE_SDK", "CLAUDE_AGENT_SDK", "CLAUDE_PID", "HERDR_")
DROP = ("TMUX", "TMUX_PANE", "LARK_BRIDGE_CRED")
AGENTS = ("claude", "agy")
RECORD_VERSION = 1
MANIFEST_VERSION = 1
REQUEST_VERSION = 1
MANIFEST_NAME = "frontdesk-exec.json"
MANIFEST_LOCK_NAME = "frontdesk-exec.lock"
GEMINI_LOCK_NAME = "gemini-rules.lock"
RECORD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frontdesk.process.json")

SECURITY_FILE_MAX_BYTES = 16384
JSON_MAX_DEPTH = 8
REQUEST_LINE_MAX_BYTES = 1024 * 1024
AGY_STDIN_MAX_BYTES = 1024 * 1024
EVENT_LINE_MAX_BYTES = 1024 * 1024
PROMPT_MAX_BYTES = 256 * 1024
SYSTEM_MAX_BYTES = 64 * 1024
RULES_MAX_BYTES = 22000
GEMINI_EXISTING_MAX_BYTES = 64 * 1024
PATH_MAX_BYTES = 4096
INPUT_DEADLINE_S = 10.0
STDIN_DELIVERY_DEADLINE_S = 10.0
CHILD_CANCEL_GRACE_S = 3.0
POST_EXIT_DRAIN_S = 0.25
POST_EXIT_DRAIN_MAX_BYTES = EVENT_LINE_MAX_BYTES + 262144
DEFAULT_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"

GEMINI_BRIDGE_MARKER = "<!-- lark-bridge-managed:frontdesk-rules -->"
GEMINI_LEGACY_PREFIX = "# Lark 前台说明（agy）\n\n这个文件由桥（router/frontdesk_engine.py）在每轮开始前重新生成，不要手改；"

ALLOWED_ENV_CEILING = frozenset({
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "LANG", "TMPDIR", "TERM", "TZ", "EDITOR", "VISUAL",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE",
    "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_EFFORT_LEVEL", "MAX_THINKING_TOKENS",
    "CLAUDE_CONFIG_DIR",
    "BRIDGE_PYTHON",
    "LC_ALL", "LC_CTYPE", "LC_NUMERIC", "LC_TIME", "LC_COLLATE", "LC_MONETARY",
    "LC_MESSAGES", "LC_PAPER", "LC_NAME", "LC_ADDRESS", "LC_TELEPHONE", "LC_MEASUREMENT", "LC_IDENTIFICATION",
})
DEFAULT_ALLOWED_ENV_KEYS = tuple(sorted(ALLOWED_ENV_CEILING))

MANIFEST_KEYS = frozenset({"version", "claude_bin", "agy_bin", "workdir", "allowed_env_keys"})
REQUEST_TOP_KEYS = frozenset({"version", "op", "mode", "kind", "prompt", "options"})
CLAUDE_OPTION_KEYS = frozenset({"resume", "parent_session", "fresh_next", "model", "effort", "timeout_s",
                                "system", "permission_mode"})
AGY_OPTION_KEYS = frozenset({"resume", "parent_session", "fresh_next", "model", "effort", "timeout_s",
                             "system", "rules_text", "permission_mode"})

MODEL_ALIASES = {"opus": "claude-opus-5-5", "fable": "claude-fable-5-2", "sonnet": "claude-sonnet-5-5",
                 "haiku": "claude-haiku-5-5"}
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AGY_EFFORTS = ("low", "medium", "high", "xhigh")
AGY_ALIASES = {"neon": "gemini-4-neon", "carbon": "gemini-4-carbon", "argon": "gemini-4-argon",
               "hydrogen": "gemini-4-hydrogen", "flash": "gemini-3.8-flash"}
AGY_MODEL_EFFORTS = {
    "gemini-4-neon": AGY_EFFORTS,
    "gemini-4-hydrogen": AGY_EFFORTS,
    "gemini-4-carbon": AGY_EFFORTS[:3],
    "gemini-4-argon": AGY_EFFORTS[:3],
    "gemini-3.8-flash": AGY_EFFORTS[:3],
}
_MODEL_ID = re.compile(r"^claude-[a-z]+(?:-\d+){1,3}(?:\[1m\])?$")
_GEMINI = re.compile(r"^gemini-[a-z0-9][a-z0-9.\-]{0,40}$")
_SESSION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_KEY_RE = re.compile(r"^[A-Z_a-z][A-Z_a-z0-9_]{0,63}$")

_PROC_PIDTBSDINFO = 3
_DARWIN_SZOMB = 5

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS = {}


def _process_mutex(lock_path: str) -> threading.Lock:
    key = os.path.abspath(str(lock_path))
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _THREAD_LOCKS[key] = lk
        return lk


# ------------------------------------------------------------------ strict JSON and secure filesystem primitives
def is_strict_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def is_finite_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in text)


def _check_json_depth_linear(text: str, max_depth: int) -> None:
    depth = 0
    in_str = False
    escaped = False
    for ch in text:
        if in_str:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            depth += 1
            if depth > max_depth:
                raise ValueError("nesting_too_deep")
        elif ch in "}]":
            if depth > 0:
                depth -= 1


def _no_dup_pairs(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError("duplicate_key")
        obj[k] = v
    return obj


def _reject_constant(token):
    raise ValueError("bad_constant")


def _validate_parsed_tree(obj, depth: int, max_depth: int) -> None:
    if isinstance(obj, dict):
        if depth + 1 > max_depth:
            raise ValueError("nesting_too_deep")
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("bad_key")
            try:
                k.encode("utf-8")
            except UnicodeEncodeError as exc:
                raise ValueError("bad_utf8") from exc
            _validate_parsed_tree(v, depth + 1, max_depth)
    elif isinstance(obj, list):
        if depth + 1 > max_depth:
            raise ValueError("nesting_too_deep")
        for item in obj:
            _validate_parsed_tree(item, depth + 1, max_depth)
    elif isinstance(obj, str):
        try:
            obj.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("bad_utf8") from exc
    elif isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError("bad_float")


def strict_loads(raw, *, max_depth: int = JSON_MAX_DEPTH, require_object: bool = True):
    """Decode strict UTF-8 and parse one JSON value rejecting duplicate keys, NaN/Infinity, lone surrogates,
    trailing garbage, and nesting beyond max_depth."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            text = bytes(raw).decode("utf-8", errors="strict")
        except UnicodeDecodeError as exc:
            raise ValueError("bad_utf8") from exc
    elif isinstance(raw, str):
        try:
            raw.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("bad_utf8") from exc
        text = raw
    else:
        raise ValueError("bad_input_type")
    if "\x00" in text:
        raise ValueError("nul_byte")
    _check_json_depth_linear(text, max_depth)
    try:
        parsed = json.loads(text, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_constant)
    except (ValueError, RecursionError) as exc:
        raise ValueError("bad_json") from exc
    _validate_parsed_tree(parsed, 0, max_depth)
    if require_object and not isinstance(parsed, dict):
        raise ValueError("not_object")
    return parsed


def _open_dir_nofollow(path: str, *, require_exact_0700: bool = False,
                       forbid_group_world_write: bool = True, dir_fd=None):
    """Open an existing directory without following symlinks and verify ownership and permissions.
    Returns (status, fd_or_None, reason)."""
    if not hasattr(os, "O_NOFOLLOW"):
        return "unsafe", None, "nofollow_unsupported"
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return "missing", None, "missing"
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            return "unsafe", None, "unsafe_parent"
        return "unreadable", None, "parent_unreadable"
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            os.close(fd)
            return "unsafe", None, "unsafe_parent"
        mode = stat.S_IMODE(st.st_mode)
        if require_exact_0700:
            if mode != 0o700:
                os.close(fd)
                return "unsafe", None, "unsafe_parent_mode"
        elif forbid_group_world_write and (mode & 0o022):
            os.close(fd)
            return "unsafe", None, "unsafe_parent_mode"
        return "ok", fd, ""
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return "unreadable", None, "parent_stat_failed"


def check_private_dir(path, *, require_exact_0700: bool = True):
    """Check an existing managed directory (no symlink, current UID, exact 0700 by default)."""
    st, fd, reason = _open_dir_nofollow(str(path), require_exact_0700=require_exact_0700)
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    return st, reason


def ensure_private_dir(path, *, create_parents: bool = False):
    """Create (0700) or verify an existing real current-UID 0700 directory without following symlinks or
    chmodding host-managed ancestors."""
    target = str(path)
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        if create_parents:
            parent = os.path.dirname(os.path.abspath(target))
            if parent and parent != target and not os.path.exists(parent):
                os.makedirs(parent, exist_ok=True)
        try:
            os.mkdir(target, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(target)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError("unsafe_dir")
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(target, 0o700)
        return target
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError("unsafe_dir")
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise PermissionError("unsafe_dir_mode")
    return target


def _read_fd_bounded(fd: int, limit: int) -> bytes:
    chunks = []
    total = 0
    while total <= limit:
        try:
            chunk = os.read(fd, min(65536, limit + 1 - total))
        except InterruptedError:
            continue
        except BlockingIOError:
            raise OSError(errno.EAGAIN, "nonblocking_read")
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def secure_read_bytes(path, *, max_bytes: int = SECURITY_FILE_MAX_BYTES, allow_empty: bool = False,
                      dir_fd=None, require_mode=0o600, check_parent_private: bool = False,
                      check_parent_no_write: bool = False):
    """Secure no-follow regular-file read with lstat -> O_NOFOLLOW|O_CLOEXEC|O_NONBLOCK open -> fstat verification ->
    bounded read -> post-read fstat metadata recheck. Returns (status, bytes_or_None, reason)."""
    if not hasattr(os, "O_NOFOLLOW"):
        return "unsafe", None, "nofollow_unsupported"
    own_dir_fd = None
    target = str(path)
    if dir_fd is None and (check_parent_private or check_parent_no_write):
        parent = os.path.dirname(os.path.abspath(target))
        base = os.path.basename(os.path.abspath(target))
        pst, pfd, preason = _open_dir_nofollow(parent, require_exact_0700=check_parent_private,
                                               forbid_group_world_write=True)
        if pst != "ok":
            return pst, None, preason
        own_dir_fd = pfd
        dir_fd = pfd
        target = base
    try:
        for attempt in range(3):
            fd = -1
            try:
                try:
                    st1 = os.lstat(target, dir_fd=dir_fd)
                except FileNotFoundError:
                    return "missing", None, "missing"
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        return "unsafe", None, "unsafe_path"
                    return "unreadable", None, "lstat_failed"
                uid = os.getuid()
                if not stat.S_ISREG(st1.st_mode) or st1.st_uid != uid:
                    return "unsafe", None, "unsafe_file"
                if require_mode is not None and stat.S_IMODE(st1.st_mode) != require_mode:
                    return "unsafe", None, "unsafe_mode"
                if st1.st_size > max_bytes:
                    return "unsafe", None, "oversized"
                if not allow_empty and st1.st_size <= 0:
                    return "invalid", None, "empty"
                flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
                try:
                    fd = os.open(target, flags, dir_fd=dir_fd)
                except FileNotFoundError:
                    return "missing", None, "missing"
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.ENXIO):
                        return "unsafe", None, "symlink_or_special"
                    return "unreadable", None, "open_failed"
                try:
                    st2 = os.fstat(fd)
                except OSError:
                    return "unreadable", None, "fstat_failed"
                if (not stat.S_ISREG(st2.st_mode) or st2.st_uid != uid
                        or (require_mode is not None and stat.S_IMODE(st2.st_mode) != require_mode)
                        or st2.st_size > max_bytes):
                    return "unsafe", None, "raced_or_unsafe"
                if (st2.st_dev, st2.st_ino) != (st1.st_dev, st1.st_ino) or st2.st_size != st1.st_size:
                    if attempt < 2:
                        continue
                    return "unsafe", None, "raced_or_unsafe"
                if not allow_empty and st2.st_size <= 0:
                    return "invalid", None, "empty"
                try:
                    data = _read_fd_bounded(fd, max_bytes)
                except OSError:
                    return "unreadable", None, "read_failed"
                if len(data) > max_bytes:
                    return "unsafe", None, "oversized"
                if not allow_empty and len(data) == 0:
                    return "invalid", None, "empty"
                try:
                    st3 = os.fstat(fd)
                except OSError:
                    return "unreadable", None, "post_fstat_failed"
                if (not stat.S_ISREG(st3.st_mode) or st3.st_uid != uid
                        or (require_mode is not None and stat.S_IMODE(st3.st_mode) != require_mode)
                        or (st3.st_dev, st3.st_ino) != (st2.st_dev, st2.st_ino)
                        or st3.st_size != len(data) or st3.st_size != st2.st_size
                        or st3.st_mtime_ns != st2.st_mtime_ns):
                    return "unsafe", None, "raced_during_read"
                if st3.st_ctime_ns != st2.st_ctime_ns:
                    if st3.st_nlink == 0 and attempt < 2:
                        continue
                    return "unsafe", None, "raced_during_read"
                return "ok", data, ""
            finally:
                if fd >= 0:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
    finally:
        if own_dir_fd is not None:
            try:
                os.close(own_dir_fd)
            except OSError:
                pass


def secure_read_json(path, *, max_bytes: int = SECURITY_FILE_MAX_BYTES, max_depth: int = JSON_MAX_DEPTH,
                     dir_fd=None, require_mode=0o600, check_parent_private: bool = False,
                     check_parent_no_write: bool = False, require_object: bool = True):
    """Securely read and strictly parse one JSON object. Returns (status, obj_or_None, reason)."""
    st, raw, reason = secure_read_bytes(
        path, max_bytes=max_bytes, allow_empty=False, dir_fd=dir_fd,
        require_mode=require_mode, check_parent_private=check_parent_private,
        check_parent_no_write=check_parent_no_write,
    )
    if st != "ok":
        return st, None, reason
    try:
        obj = strict_loads(raw, max_depth=max_depth, require_object=require_object)
    except ValueError as exc:
        return "invalid", None, str(exc) or "bad_json"
    return "ok", obj, ""


def check_empty_private_file(path, *, dir_fd=None):
    """Verify an optional zero-byte marker file (such as in.eof or kill) is either missing or a regular
    current-UID 0600 zero-byte non-symlink file. Returns (status, reason)."""
    st, data, reason = secure_read_bytes(path, max_bytes=0, allow_empty=True, dir_fd=dir_fd, require_mode=0o600)
    if st == "ok":
        if len(data) != 0:
            return "unsafe", "non_empty_marker"
        return "ok", ""
    return st, reason


def _fsync_dir(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EPERM, errno.EROFS):
            raise


def secure_write_atomic(path, data: bytes, *, mode: int = 0o600, dir_fd=None,
                        check_parent_private: bool = False, reject_unsafe_existing: bool = True,
                        before_replace=None) -> None:
    """Atomically write bytes via a unique sibling temp file with O_EXCL|O_NOFOLLOW, fchmod, fsync, os.replace,
    and parent-directory fsync."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    own_dir_fd = None
    target = str(path)
    if dir_fd is None:
        parent = os.path.dirname(os.path.abspath(target))
        base = os.path.basename(os.path.abspath(target))
        pst, pfd, preason = _open_dir_nofollow(parent, require_exact_0700=check_parent_private,
                                               forbid_group_world_write=True)
        if pst != "ok":
            raise PermissionError(preason)
        own_dir_fd = pfd
        dir_fd = pfd
        target = base
    tmp_name = None
    fd = -1
    try:
        if reject_unsafe_existing:
            try:
                est = os.lstat(target, dir_fd=dir_fd)
            except FileNotFoundError:
                est = None
            if est is not None:
                if not stat.S_ISREG(est.st_mode) or est.st_uid != os.getuid():
                    raise PermissionError("unsafe_existing_destination")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        for _ in range(16):
            cand = f".{target}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
            try:
                fd = os.open(cand, flags, mode, dir_fd=dir_fd)
                tmp_name = cand
                break
            except FileExistsError:
                continue
        if fd < 0 or tmp_name is None:
            raise OSError(errno.EEXIST, "temp_create_failed")
        os.fchmod(fd, mode)
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError(errno.EIO, "short_write")
            written += n
        os.fsync(fd)
        os.close(fd)
        fd = -1
        if before_replace is not None:
            before_replace()
        os.replace(tmp_name, target, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        tmp_name = None
        _fsync_dir(dir_fd)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp_name is not None:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        if own_dir_fd is not None:
            try:
                os.close(own_dir_fd)
            except OSError:
                pass


@contextmanager
def secure_file_lock(path, *, shared: bool = False, check_parent_private: bool = False,
                     create_parent: bool = False, thread_lock=None):
    """Acquire an in-process mutex plus blocking cross-process flock on a persistent 0600 regular lock file."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    abs_path = os.path.abspath(str(path))
    parent = os.path.dirname(abs_path)
    base = os.path.basename(abs_path)
    mutex = thread_lock if thread_lock is not None else _process_mutex(abs_path)
    with mutex:
        if create_parent:
            ensure_private_dir(parent, create_parents=True)
        pst, pfd, preason = _open_dir_nofollow(parent, require_exact_0700=check_parent_private,
                                               forbid_group_world_write=True)
        if pst != "ok":
            raise PermissionError(preason)
        fd = -1
        try:
            cloexec = getattr(os, "O_CLOEXEC", 0)
            for _ in range(8):
                try:
                    fd = os.open(base, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | cloexec, 0o600, dir_fd=pfd)
                    break
                except FileExistsError:
                    try:
                        fd = os.open(base, os.O_RDWR | os.O_NOFOLLOW | cloexec, dir_fd=pfd)
                        break
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                            raise PermissionError("unsafe_lock_file") from exc
                        raise
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise PermissionError("unsafe_lock_file") from exc
                    raise
            if fd < 0:
                raise PermissionError("unsafe_lock_file")
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
                raise PermissionError("unsafe_lock_file")
            fcntl.flock(fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
            try:
                yield fd
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                os.close(pfd)
            except OSError:
                pass


# ------------------------------------------------------------------ manifest schema and validation
def validate_manifest_path(value) -> bool:
    """True iff value is a normalized absolute path or literal '~/' followed by a normalized relative path,
    with no NUL/control characters, '..', empty segments, '$' expansion, '~user', or bare command names."""
    if not isinstance(value, str) or not value:
        return False
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if not 1 <= len(encoded) <= PATH_MAX_BYTES:
        return False
    if _has_control_chars(value) or "$" in value or "`" in value:
        return False
    if value.startswith("~/"):
        rel = value[2:]
        if not rel or rel.startswith("/") or rel.endswith("/") or "//" in rel:
            return False
        parts = rel.split("/")
        if any(p in ("", ".", "..") for p in parts):
            return False
        return os.path.normpath(rel) == rel
    if value.startswith("/"):
        if value == "/" or value.endswith("/") or "//" in value:
            return False
        parts = value[1:].split("/")
        if any(p in ("", ".", "..") for p in parts):
            return False
        return os.path.normpath(value) == value
    return False


def resolve_manifest_path(expr: str, home: str) -> str:
    """Resolve a validated manifest path expression against the execution target's home directory."""
    if expr.startswith("~/"):
        base_home = os.path.abspath(str(home))
        return os.path.normpath(os.path.join(base_home, expr[2:]))
    return os.path.normpath(expr)


def validate_manifest(obj):
    """Validate a parsed frontdesk-exec.json dict. Returns (ok, normalized_dict_or_None, reason)."""
    if not isinstance(obj, dict) or set(obj.keys()) != MANIFEST_KEYS:
        return False, None, "bad_keys"
    if not is_strict_int(obj["version"]) or obj["version"] != MANIFEST_VERSION:
        return False, None, "bad_version"
    for field in ("claude_bin", "agy_bin", "workdir"):
        if not validate_manifest_path(obj[field]):
            return False, None, f"bad_{field}"
    keys = obj["allowed_env_keys"]
    if not isinstance(keys, list) or len(keys) > 64:
        return False, None, "bad_allowed_env_keys"
    for k in keys:
        if (not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k)
                or k not in ALLOWED_ENV_CEILING
                or k.startswith(IDENTITY_PREFIXES) or k in DROP):
            return False, None, "bad_env_key"
    if keys != sorted(set(keys)):
        return False, None, "unsorted_or_duplicate_env_keys"
    return True, {
        "version": MANIFEST_VERSION,
        "claude_bin": obj["claude_bin"],
        "agy_bin": obj["agy_bin"],
        "workdir": obj["workdir"],
        "allowed_env_keys": list(keys),
    }, ""


def canonical_manifest_bytes(manifest: dict) -> bytes:
    ok, norm, reason = validate_manifest(manifest)
    if not ok:
        raise ValueError(f"invalid_manifest:{reason}")
    return (json.dumps(norm, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def _forbidden_host_dirs(home: str) -> set:
    """Public or host-owned ancestor directories that must never be used or chmodded as a bridge WORKDIR."""
    abs_home = os.path.abspath(str(home))
    real_home = os.path.realpath(abs_home)
    out = {
        "/", "/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp",
        os.path.realpath("/tmp"), abs_home, real_home,
    }
    for base in (abs_home, real_home):
        for rel in (".config", ".cache", ".local", os.path.join(".local", "share"),
                    "Library", os.path.join("Library", "LaunchAgents")):
            p = os.path.normpath(os.path.join(base, rel))
            out.add(p)
            try:
                out.add(os.path.realpath(p))
            except OSError:
                pass
    return out


def _validate_resolved_workdir(workdir_expr: str, home: str):
    resolved = resolve_manifest_path(workdir_expr, home)
    abs_wd = os.path.abspath(resolved)
    real_wd = os.path.realpath(abs_wd)
    forbidden = _forbidden_host_dirs(home)
    if abs_wd in forbidden or real_wd in forbidden:
        return None
    return resolved


def load_manifest(script_dir: str, home: str = None):
    """Load and validate the fixed sibling frontdesk-exec.json from script_dir.
    Returns (status, manifest_or_None, error_code) where error_code is '', 'manifest_missing',
    'manifest_unsafe', or 'manifest_invalid'."""
    target_home = str(home) if home is not None else os.path.expanduser("~")
    pst, pfd, _ = _open_dir_nofollow(os.path.abspath(str(script_dir)), require_exact_0700=False,
                                     forbid_group_world_write=True)
    if pst == "missing":
        return "missing", None, "manifest_missing"
    if pst != "ok":
        return "unsafe", None, "manifest_unsafe"
    try:
        st, obj, _ = secure_read_json(MANIFEST_NAME, max_bytes=SECURITY_FILE_MAX_BYTES,
                                      max_depth=JSON_MAX_DEPTH, dir_fd=pfd, require_mode=0o600)
    finally:
        try:
            os.close(pfd)
        except OSError:
            pass
    if st == "missing":
        return "missing", None, "manifest_missing"
    if st in ("unsafe", "unreadable"):
        return "unsafe", None, "manifest_unsafe"
    if st != "ok":
        return "invalid", None, "manifest_invalid"
    ok, norm, _ = validate_manifest(obj)
    if not ok:
        return "invalid", None, "manifest_invalid"
    if _validate_resolved_workdir(norm["workdir"], target_home) is None:
        return "invalid", None, "manifest_invalid"
    return "ok", norm, ""


def build_child_env(manifest: dict, home: str, base_env=None) -> dict:
    """Build the child process environment strictly from manifest allowed_env_keys plus baseline HOME/PATH."""
    base = os.environ if base_env is None else base_env
    env = {}
    for k in manifest["allowed_env_keys"]:
        if (k in base and k in ALLOWED_ENV_CEILING
                and not k.startswith(IDENTITY_PREFIXES) and k not in DROP):
            env[k] = base[k]
    env["HOME"] = os.path.abspath(str(home))
    if not env.get("PATH"):
        env["PATH"] = DEFAULT_PATH
    return env


# ------------------------------------------------------------------ frontdesk v1 request validation
def _resolve_claude_model(model: str):
    if not model:
        return ""
    if len(model) > 80 or not model.isascii() or model.startswith("-") or any(c.isspace() for c in model):
        return None
    low = model.lower()
    if low in MODEL_ALIASES:
        return MODEL_ALIASES[low]
    if _MODEL_ID.fullmatch(low):
        return low
    return None


def _split_agy_model(value: str):
    base, _, last = value.rpartition("-")
    return (base, last) if base and last in AGY_EFFORTS else (value or None, None)


def _resolve_agy_model(model: str):
    if not model:
        return ""
    if len(model) > 80 or not model.isascii() or model.startswith("-") or any(c.isspace() for c in model):
        return None
    low = model.lower()
    low = AGY_ALIASES.get(low, low)
    if not _GEMINI.fullmatch(low):
        return None
    base, _ = _split_agy_model(low)
    return base if base and _GEMINI.fullmatch(base) else None


def _agy_efforts_for(model: str) -> tuple:
    base, _ = _split_agy_model(model) if model else (None, None)
    return AGY_MODEL_EFFORTS.get(base or "", AGY_EFFORTS)


def validate_request(obj):
    """Validate a frontdesk_turn envelope version 1 dict. Returns (ok, normalized_or_None, error_code)."""
    if not isinstance(obj, dict):
        return False, None, "bad_request"
    ver = obj.get("version")
    if not is_strict_int(ver) or ver != REQUEST_VERSION:
        return False, None, "bad_version"
    if set(obj.keys()) != REQUEST_TOP_KEYS:
        return False, None, "bad_request"
    if obj["op"] != "hello" or obj["mode"] != "frontdesk_turn":
        return False, None, "bad_request"
    kind = obj["kind"]
    if kind not in AGENTS:
        return False, None, "bad_request"
    prompt = obj["prompt"]
    if not isinstance(prompt, str) or not prompt or "\x00" in prompt:
        return False, None, "bad_request"
    try:
        pbytes = prompt.encode("utf-8")
    except UnicodeEncodeError:
        return False, None, "bad_request"
    if not 1 <= len(pbytes) <= PROMPT_MAX_BYTES:
        return False, None, "bad_request"
    opts = obj["options"]
    if not isinstance(opts, dict):
        return False, None, "bad_request"
    allowed_opt_keys = CLAUDE_OPTION_KEYS if kind == "claude" else AGY_OPTION_KEYS
    if not set(opts.keys()).issubset(allowed_opt_keys):
        return False, None, "bad_request"

    resume = opts.get("resume", None)
    if resume is not None:
        if not isinstance(resume, str) or not _SESSION_ID.fullmatch(resume):
            return False, None, "bad_request"

    parent_session = opts.get("parent_session", None)
    if parent_session is not None:
        if kind != "claude":
            return False, None, "bad_request"
        if not isinstance(parent_session, str) or not _SESSION_ID.fullmatch(parent_session):
            return False, None, "bad_request"

    fresh_next = opts.get("fresh_next", False)
    if not isinstance(fresh_next, bool):
        return False, None, "bad_request"
    if fresh_next and resume is not None:
        return False, None, "bad_request"

    raw_model = opts.get("model", "")
    if not isinstance(raw_model, str):
        return False, None, "bad_request"
    model = _resolve_claude_model(raw_model) if kind == "claude" else _resolve_agy_model(raw_model)
    if model is None:
        return False, None, "bad_request"

    effort = opts.get("effort", "")
    if not isinstance(effort, str):
        return False, None, "bad_request"
    if effort:
        allowed_efforts = CLAUDE_EFFORTS if kind == "claude" else _agy_efforts_for(model)
        if effort not in allowed_efforts:
            return False, None, "bad_request"

    default_timeout = 0 if kind == "claude" else 7200
    timeout_s = opts.get("timeout_s", default_timeout)
    if not is_strict_int(timeout_s):
        return False, None, "bad_request"
    if kind == "claude":
        if timeout_s != 0:
            return False, None, "bad_request"
    else:
        if not 1 <= timeout_s <= 7200:
            return False, None, "bad_request"

    system = opts.get("system", "")
    if not isinstance(system, str) or "\x00" in system:
        return False, None, "bad_request"
    try:
        sbytes = system.encode("utf-8")
    except UnicodeEncodeError:
        return False, None, "bad_request"
    if kind == "claude":
        if len(sbytes) > SYSTEM_MAX_BYTES:
            return False, None, "bad_request"
    else:
        if system != "":
            return False, None, "bad_request"

    rules_text = None
    if kind == "agy":
        if "rules_text" not in opts:
            return False, None, "bad_request"
        rules_text = opts["rules_text"]
        if not isinstance(rules_text, str) or "\x00" in rules_text:
            return False, None, "bad_request"
        try:
            rbytes = rules_text.encode("utf-8")
        except UnicodeEncodeError:
            return False, None, "bad_request"
        if not 1 <= len(rbytes) <= RULES_MAX_BYTES:
            return False, None, "bad_request"

    permission_mode = opts.get("permission_mode", "default")
    if permission_mode not in ("default", "bypass"):
        return False, None, "bad_request"

    norm_opts = {
        "resume": resume,
        "fresh_next": fresh_next,
        "model": model,
        "effort": effort,
        "timeout_s": timeout_s,
        "system": system,
        "permission_mode": permission_mode,
    }
    if kind == "claude":
        norm_opts["parent_session"] = parent_session
    else:
        norm_opts["rules_text"] = rules_text

    return True, {
        "version": REQUEST_VERSION,
        "op": "hello",
        "mode": "frontdesk_turn",
        "kind": kind,
        "prompt": prompt,
        "options": norm_opts,
    }, ""


def encode_engine_stdin(req: dict) -> bytes:
    """Encode the validated prompt for engine stdin delivery (raw UTF-8 for claude, NDJSON user event for agy)."""
    kind = req["kind"]
    prompt = req["prompt"]
    if kind == "claude":
        return prompt.encode("utf-8", errors="strict")
    if kind == "agy":
        encoded = (
            json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False, separators=(",", ":"))
            + "\n"
        ).encode("utf-8", errors="strict")
        if len(encoded) > AGY_STDIN_MAX_BYTES:
            raise ValueError("request_too_large")
        return encoded
    raise ValueError("bad_request")


def build_engine_argv(req: dict, manifest: dict, home: str, *, check_executable: bool = True,
                      system_prompt_file: str = None):
    """Derive engine argv, resolved workdir, and environment strictly from validated request + manifest.
    Prompts travel over stdin and Claude system instructions travel via a private 0600 file; neither appears in argv.
    Returns (argv, workdir, env, error_code)."""
    kind = req["kind"]
    opts = req["options"]
    workdir = _validate_resolved_workdir(manifest["workdir"], home)
    if workdir is None:
        return None, None, None, "manifest_invalid"
    tool_expr = manifest["claude_bin"] if kind == "claude" else manifest["agy_bin"]
    tool_path = resolve_manifest_path(tool_expr, home)
    if check_executable:
        try:
            real_bin = os.path.realpath(tool_path)
            st = os.stat(real_bin)
            if not stat.S_ISREG(st.st_mode) or not os.access(real_bin, os.X_OK):
                return None, None, None, "tool_unavailable"
        except OSError:
            return None, None, None, "tool_unavailable"
    env = build_child_env(manifest, home)
    if kind == "claude":
        argv = [tool_path, "-p", "--output-format", "stream-json", "--verbose"]
        if opts["permission_mode"] == "bypass":
            argv.append("--dangerously-skip-permissions")
        if opts["model"]:
            argv += ["--model", opts["model"]]
        if opts["effort"]:
            argv += ["--effort", opts["effort"]]
        if opts["system"]:
            if not isinstance(system_prompt_file, str) or not system_prompt_file:
                return None, None, None, "system_prompt_file_failed"
            argv += ["--append-system-prompt-file", system_prompt_file]
        if opts["resume"]:
            argv += ["--resume", opts["resume"]]
        elif not opts["fresh_next"] and opts.get("parent_session"):
            argv += ["--resume", opts["parent_session"], "--fork-session"]
    else:
        argv = [tool_path, "--input-format", "stream-json", "--output-format", "stream-json"]
        if opts["model"]:
            argv += ["--model", opts["model"]]
        if opts["effort"]:
            argv += ["--effort", opts["effort"]]
        if opts["permission_mode"] == "bypass":
            argv.append("--dangerously-skip-permissions")
        argv += ["--print-timeout", f"{opts['timeout_s']}s"]
        if opts["resume"]:
            argv += ["--resume", opts["resume"]]
    return argv, workdir, env, ""


# ------------------------------------------------------------------ process snapshot & 4-tuple record
class _DarwinProcBsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


_LIBPROC = None


def _darwin_libproc():
    global _LIBPROC
    if _LIBPROC is None:
        lib = ctypes.util.find_library("proc")
        if lib:
            _LIBPROC = ctypes.CDLL(lib)
    return _LIBPROC


def _linux_snapshot(pid, proc="/proc"):
    try:
        with open(os.path.join(proc, str(pid), "stat"), "rb") as f:
            raw = f.read().decode("utf-8", "replace")
        uid = os.stat(os.path.join(proc, str(pid))).st_uid
        with open(os.path.join(proc, "sys", "kernel", "random", "boot_id"), "r", encoding="utf-8") as f:
            boot_id = f.read().strip()
    except OSError:
        return None
    if not boot_id:
        return None
    lp, rp = raw.find("("), raw.rfind(")")
    if lp < 0 or rp < 0:
        return None
    rest = raw[rp + 2:].split()
    if len(rest) <= 19 or rest[0] == "Z":
        return None
    ticks = rest[19]
    if not ticks.isdigit():
        return None
    comm = os.path.basename(raw[lp + 1:rp])
    return {"pid": pid, "uid": uid, "comm": comm, "process_start": f"linux:{boot_id}:{ticks}"}


def _darwin_snapshot(pid):
    lib = _darwin_libproc()
    if lib is None:
        return None
    info = _DarwinProcBsdInfo()
    size = ctypes.sizeof(info)
    try:
        rc = lib.proc_pidinfo(int(pid), _PROC_PIDTBSDINFO, 0, ctypes.byref(info), size)
    except OSError:
        return None
    if rc != size or int(info.pbi_pid) != pid or int(info.pbi_status) == _DARWIN_SZOMB:
        return None
    raw_name = info.pbi_name or info.pbi_comm
    comm = os.path.basename(raw_name.decode("utf-8", "replace").rstrip("\x00"))
    return {
        "pid": pid,
        "uid": int(info.pbi_uid),
        "comm": comm,
        "process_start": f"darwin:{int(info.pbi_start_tvsec)}:{int(info.pbi_start_tvusec)}",
    }


def process_snapshot(pid, *, proc="/proc", platform=None):
    """Portable live process identity: {"pid", "uid", "comm", "process_start"} or None when unavailable."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return None
    plat = platform or sys.platform
    if plat.startswith("linux"):
        return _linux_snapshot(pid, proc=proc)
    if plat == "darwin":
        return _darwin_snapshot(pid)
    return None


def record_token(rec):
    """Extract the complete 4-tuple (host, pid, process_start, kind) from a valid record dict, else None."""
    if not isinstance(rec, dict) or rec.get("version") != RECORD_VERSION:
        return None
    host = rec.get("host")
    pid = rec.get("pid")
    start = rec.get("process_start")
    kind = rec.get("kind")
    cwd = rec.get("cwd")
    comm = rec.get("comm")
    if (not isinstance(host, str) or not host.strip()
            or isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1
            or not isinstance(start, str) or not start.strip()
            or kind not in AGENTS
            or not isinstance(cwd, str) or not cwd.strip()
            or not isinstance(comm, str) or not comm.strip()):
        return None
    return (host, pid, start, kind)


def _read_record_unlocked(path):
    st, obj, _ = secure_read_json(str(path), max_bytes=65536, max_depth=JSON_MAX_DEPTH, require_mode=None)
    return obj if st == "ok" and isinstance(obj, dict) else None


def _write_record_unlocked(path, rec):
    path = str(path)
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    data = json.dumps(rec, ensure_ascii=False).encode("utf-8")
    secure_write_atomic(path, data, mode=0o600, check_parent_private=False, reject_unsafe_existing=True)


@contextmanager
def _record_lock(path):
    lock_path = str(path) + ".lock"
    parent = os.path.dirname(os.path.abspath(lock_path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    with secure_file_lock(lock_path, shared=False, check_parent_private=False):
        yield


def build_record(pid, cwd, kind="agy", session=None, *, host=None, snapshot_fn=None):
    """Build a complete frontdesk process record using live process inspection; None if inspection fails."""
    if kind not in AGENTS or not cwd:
        return None
    snap = (snapshot_fn or process_snapshot)(pid)
    if not isinstance(snap, dict):
        return None
    if snap.get("uid") is not None and snap.get("uid") != os.getuid():
        return None
    start = snap.get("process_start")
    comm = snap.get("comm")
    if not isinstance(start, str) or not start.strip() or not isinstance(comm, str) or not comm.strip():
        return None
    rec = {
        "version": RECORD_VERSION,
        "host": host or socket.gethostname(),
        "pid": int(pid),
        "process_start": start,
        "kind": kind,
        "cwd": os.path.realpath(str(cwd)),
        "comm": os.path.basename(comm),
        "session": session,
    }
    return rec if record_token(rec) is not None else None


def write_record(pid, cwd, kind="agy", path=RECORD, session=None, *, host=None, snapshot_fn=None):
    """Publish a complete 4-tuple frontdesk process record under the persistent record lock. -> record or None."""
    rec = build_record(pid, cwd, kind=kind, session=session, host=host, snapshot_fn=snapshot_fn)
    if rec is None:
        return None
    with _record_lock(path):
        _write_record_unlocked(path, rec)
    return rec


def update_record_session(token, session, path=RECORD):
    """Update the session field of the active frontdesk record only if its full 4-tuple still matches."""
    if isinstance(token, dict):
        token = record_token(token)
    if not token or not isinstance(session, str) or not _SESSION_ID.fullmatch(session):
        return False
    try:
        with _record_lock(path):
            cur = _read_record_unlocked(path)
            if record_token(cur) != token:
                return False
            if cur.get("session") == session:
                return True
            cur = dict(cur, session=session)
            _write_record_unlocked(path, cur)
            return True
    except OSError:
        return False


def drop_record(token, path=RECORD):
    """Remove the frontdesk record only if its full 4-tuple (host, pid, process_start, kind) still matches."""
    if isinstance(token, dict):
        token = record_token(token)
    if not isinstance(token, tuple) or len(token) != 4:
        return False
    try:
        with _record_lock(path):
            cur = _read_record_unlocked(path)
            if record_token(cur) != token:
                return False
            os.unlink(str(path))
            return True
    except OSError:
        return False


def drop_dead_local_record(path=RECORD, *, snapshot_fn=process_snapshot):
    """Remove a stale local frontdesk record ONLY if it names this host and the recorded (pid, process_start, comm)
    is confirmed no longer alive (e.g., executor was SIGKILLed during forced teardown)."""
    try:
        with _record_lock(path):
            cur = _read_record_unlocked(path)
            if record_token(cur) is None:
                return False
            if cur.get("host") != socket.gethostname():
                return False
            live = snapshot_fn(cur["pid"])
            if (live and live.get("uid") == os.getuid()
                    and live.get("process_start") == cur.get("process_start")
                    and os.path.basename(str(live.get("comm") or "")) == cur.get("comm")):
                return False  # still live: never remove
            os.unlink(str(path))
            return True
    except OSError:
        return False


def read_record(path=RECORD):
    """Read and validate the frontdesk record (no symlink follow, current UID, valid 4-tuple). -> dict or None."""
    rec = _read_record_unlocked(path)
    return rec if record_token(rec) is not None else None


# ------------------------------------------------------------------ executor runtime helpers
def _emit_error(code: str, out=None) -> None:
    stream = out if out is not None else sys.stdout.buffer
    payload = (json.dumps({"type": "bridge_error", "code": str(code)}, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        stream.write(payload)
        stream.flush()
    except OSError:
        pass


def _read_request_line_and_eof(stream, *, max_bytes: int = REQUEST_LINE_MAX_BYTES,
                               deadline_s: float = INPUT_DEADLINE_S, clock=time.monotonic):
    """Read exactly one LF-terminated line (<= max_bytes including LF) followed by stdin EOF within deadline_s.
    Returns (status, line_bytes_or_None, error_code)."""
    fd = None
    try:
        cand = stream.fileno()
        if isinstance(cand, int) and cand >= 0:
            fd = cand
    except (AttributeError, OSError, ValueError):
        fd = None

    if fd is None:
        raw = stream.read(max_bytes + 2)
        if not isinstance(raw, (bytes, bytearray)):
            return "error", None, "bad_request"
        raw = bytes(raw)
        if not raw:
            return "error", None, "bad_request"
        nl = raw.find(b"\n")
        if nl < 0 or nl + 1 > max_bytes or nl + 1 != len(raw):
            return "error", None, "bad_request"
        return "ok", raw[:nl], ""

    try:
        os.set_blocking(fd, False)
    except OSError:
        pass
    sel = selectors.DefaultSelector()
    buf = bytearray()
    deadline = clock() + deadline_s
    try:
        sel.register(fd, selectors.EVENT_READ)
        while True:
            rem = deadline - clock()
            if rem <= 0:
                return "error", None, "input_timeout"
            events = sel.select(timeout=min(0.1, rem))
            if not events:
                continue
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            except OSError:
                return "error", None, "bad_request"
            if not chunk:
                break
            buf.extend(chunk)
            nl = buf.find(b"\n")
            if nl < 0:
                if len(buf) > max_bytes:
                    return "error", None, "bad_request"
            else:
                if nl + 1 > max_bytes or len(buf) > nl + 1:
                    return "error", None, "bad_request"
        if not buf:
            return "error", None, "bad_request"
        nl = buf.find(b"\n")
        if nl < 0 or nl + 1 > max_bytes or nl + 1 != len(buf):
            return "error", None, "bad_request"
        return "ok", bytes(buf[:nl]), ""
    finally:
        try:
            sel.close()
        except Exception:
            pass


def _extract_event_session(kind: str, line_bytes: bytes):
    stripped = line_bytes.lstrip()
    if not stripped.startswith(b"{"):
        return None
    try:
        ev = json.loads(stripped.decode("utf-8", errors="strict"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(ev, dict):
        return None
    cand = None
    if kind == "claude":
        cand = ev.get("session_id")
    else:
        cand = ev.get("conversation_id")
        if not cand:
            ev_name = ev.get("event")
            if ev_name in ("init", "step_update", "result"):
                body = ev.get(ev_name)
                if isinstance(body, dict):
                    cand = body.get("conversation_id")
    if isinstance(cand, str) and _SESSION_ID.fullmatch(cand):
        return cand
    return None


def _terminate_child(proc, grace_s: float = CHILD_CANCEL_GRACE_S) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        deadline = time.monotonic() + max(0.0, grace_s)
        while proc.poll() is None and time.monotonic() < deadline:
            try:
                proc.wait(timeout=min(0.05, max(0.0, deadline - time.monotonic())))
            except subprocess.TimeoutExpired:
                pass
            except OSError:
                break
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
        try:
            proc.wait(timeout=5.0)
        except (subprocess.TimeoutExpired, OSError):
            pass


class RulesFileError(PermissionError):
    """Structured fail-closed error when validating or writing GEMINI.md."""

    def __init__(self, code: str):
        self.code = str(code or "rules_file_unsafe")
        super().__init__(self.code)


def is_bridge_managed_rules(text: str) -> bool:
    """True only when an existing GEMINI.md is empty/whitespace or carries the exact bridge provenance header."""
    if not isinstance(text, str):
        return False
    stripped = text.lstrip("\ufeff")
    if not stripped.strip():
        return True
    return stripped.startswith(GEMINI_BRIDGE_MARKER) or stripped.startswith(GEMINI_LEGACY_PREFIX)


def _workdir_anchor_and_segments(abs_wd: str, home: str) -> tuple:
    """Resolve ONLY trusted OS/home anchor aliases once, returning (anchor_dir, rel_segments) so every
    subsequent component is walked strictly with O_DIRECTORY|O_NOFOLLOW (rejecting user-controlled symlinks)."""
    abs_home = os.path.abspath(str(home))
    real_home = os.path.realpath(abs_home)
    if abs_wd.startswith(abs_home + "/"):
        rel = abs_wd[len(abs_home) + 1:]
        anchor = real_home
    elif abs_wd.startswith(real_home + "/"):
        rel = abs_wd[len(real_home) + 1:]
        anchor = real_home
    elif abs_wd.startswith("/tmp/") and os.path.islink("/tmp"):
        rel = abs_wd[len("/tmp/"):]
        anchor = os.path.realpath("/tmp")
    elif abs_wd.startswith("/var/") and os.path.islink("/var"):
        rel = abs_wd[len("/var/"):]
        anchor = os.path.realpath("/var")
    elif abs_wd.startswith("/"):
        rel = abs_wd[1:]
        anchor = "/"
    else:
        raise RulesFileError("unsafe_workdir")
    parts = [p for p in rel.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise RulesFileError("unsafe_workdir")
    return anchor, parts


def _ensure_workdir(workdir: str, home: str = None) -> tuple:
    """Create or tighten a bridge-managed WORKDIR to 0700 by walking every component below the trusted anchor
    with O_DIRECTORY|O_NOFOLLOW descriptors (rejecting any parent or leaf symlink, HOME, '/', '/tmp', or host
    ancestor directories). Returns (dir_fd, created_bool); never modifies host ancestor permissions."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise RulesFileError("unsafe_workdir")
    target_home = os.path.expanduser("~") if home is None else str(home)
    abs_wd = os.path.abspath(str(workdir))
    forbidden = _forbidden_host_dirs(target_home)
    if abs_wd in forbidden:
        raise RulesFileError("unsafe_workdir")
    anchor, segments = _workdir_anchor_and_segments(abs_wd, target_home)
    walked_canonical = os.path.normpath(os.path.join(anchor, *segments))
    if walked_canonical in forbidden:
        raise RulesFileError("unsafe_workdir")

    uid = os.getuid()
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        cur_fd = os.open(anchor, dir_flags)
    except OSError:
        raise RulesFileError("unsafe_workdir")
    created = False
    try:
        st0 = os.fstat(cur_fd)
        if not stat.S_ISDIR(st0.st_mode):
            raise RulesFileError("unsafe_workdir")
        for idx, seg in enumerate(segments):
            is_leaf = (idx == len(segments) - 1)
            try:
                nxt_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(seg, 0o700, dir_fd=cur_fd)
                    if is_leaf:
                        created = True
                except FileExistsError:
                    pass
                except OSError:
                    raise RulesFileError("unsafe_workdir")
                try:
                    nxt_fd = os.open(seg, dir_flags, dir_fd=cur_fd)
                except OSError:
                    raise RulesFileError("unsafe_workdir")
            except OSError:
                raise RulesFileError("unsafe_workdir")
            os.close(cur_fd)
            cur_fd = nxt_fd
            st = os.fstat(cur_fd)
            if not stat.S_ISDIR(st.st_mode):
                raise RulesFileError("unsafe_workdir")
            if is_leaf:
                if st.st_uid != uid or (stat.S_IMODE(st.st_mode) & 0o022):
                    raise RulesFileError("unsafe_workdir")
                if stat.S_IMODE(st.st_mode) != 0o700:
                    os.fchmod(cur_fd, 0o700)
        wfd = cur_fd
        cur_fd = -1
        return wfd, created
    finally:
        if cur_fd >= 0:
            try:
                os.close(cur_fd)
            except OSError:
                pass


def write_gemini_rules(workdir: str, rules_text: str, home: str = None, *, lock_dir: str = None) -> str:
    """Safely write <workdir>/GEMINI.md (0600) after verifying WORKDIR != HOME, no symlinks/hardlinks, and that any
    pre-existing non-empty GEMINI.md is owned by the bridge (never overwriting a user's own GEMINI.md)."""
    if not isinstance(rules_text, str) or "\x00" in rules_text:
        raise RulesFileError("rules_file_unsafe")
    marked_text = (
        rules_text if rules_text.startswith(GEMINI_BRIDGE_MARKER + "\n") or rules_text == GEMINI_BRIDGE_MARKER
        else GEMINI_BRIDGE_MARKER + "\n" + rules_text
    )
    rules_bytes = marked_text.encode("utf-8", errors="strict")
    target_home = os.path.expanduser("~") if home is None else str(home)
    wfd, _ = _ensure_workdir(workdir, home=target_home)
    lroot = os.path.abspath(str(lock_dir)) if lock_dir is not None else os.path.dirname(os.path.abspath(__file__))
    lock_path = os.path.join(lroot, GEMINI_LOCK_NAME)
    try:
        with secure_file_lock(lock_path, shared=False, check_parent_private=False):
            uid = os.getuid()

            def _inspect_existing():
                try:
                    est = os.lstat("GEMINI.md", dir_fd=wfd)
                except FileNotFoundError:
                    return None
                except OSError:
                    raise RulesFileError("rules_file_unsafe")
                if not stat.S_ISREG(est.st_mode) or est.st_uid != uid or est.st_nlink != 1:
                    raise RulesFileError("rules_file_unsafe")
                if est.st_size > GEMINI_EXISTING_MAX_BYTES:
                    raise RulesFileError("rules_file_conflict")
                rst, raw, reason = secure_read_bytes(
                    "GEMINI.md", max_bytes=GEMINI_EXISTING_MAX_BYTES, allow_empty=True,
                    dir_fd=wfd, require_mode=None,
                )
                if rst == "missing":
                    return None
                if rst != "ok" or raw is None:
                    raise RulesFileError("rules_file_conflict" if reason == "oversized" else "rules_file_unsafe")
                try:
                    txt = raw.decode("utf-8", errors="strict")
                except UnicodeDecodeError:
                    raise RulesFileError("rules_file_conflict")
                if not is_bridge_managed_rules(txt):
                    raise RulesFileError("rules_file_conflict")
                return (est.st_dev, est.st_ino, est.st_size, est.st_mtime_ns)

            orig_ident = _inspect_existing()

            def _recheck_before_replace():
                if _inspect_existing() != orig_ident:
                    raise RulesFileError("rules_file_conflict")

            secure_write_atomic(
                "GEMINI.md", rules_bytes, mode=0o600, dir_fd=wfd,
                check_parent_private=False, reject_unsafe_existing=True,
                before_replace=_recheck_before_replace,
            )
    finally:
        try:
            os.close(wfd)
        except OSError:
            pass
    return os.path.join(os.path.abspath(str(workdir)), "GEMINI.md")


def _create_private_system_file(text: str, fixed_dir: str) -> tuple:
    """Create a per-invocation 0700 subdir under <fixed_dir>/.tmp-prompts containing a 0600 system.txt file.
    Returns (inv_dir, file_path)."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    data = text.encode("utf-8", errors="strict")
    root = os.path.join(os.path.abspath(str(fixed_dir)), ".tmp-prompts")
    ensure_private_dir(root, create_parents=False)
    inv_dir = None
    for _ in range(16):
        cand = os.path.join(root, f"p-{os.getpid()}-{secrets.token_hex(8)}")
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
        dfd = os.open(inv_dir, dir_flags)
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
        return inv_dir, os.path.join(inv_dir, "system.txt")
    except Exception:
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
        raise


def main(stream=None, *, script_dir=None, home=None, input_deadline_s: float = INPUT_DEADLINE_S,
         record_path=None, snapshot_fn=None, out_stream=None,
         wrapper_grace_s: float = 10.0, post_exit_drain_s: float = POST_EXIT_DRAIN_S,
         stdin_delivery_deadline_s: float = STDIN_DELIVERY_DEADLINE_S) -> int:
    stream = stream if stream is not None else sys.stdin.buffer
    out = out_stream if out_stream is not None else sys.stdout.buffer
    fixed_dir = os.path.dirname(os.path.abspath(__file__)) if script_dir is None else os.path.abspath(str(script_dir))
    target_home = os.path.expanduser("~") if home is None else str(home)
    rec_path = os.path.join(fixed_dir, "frontdesk.process.json") if record_path is None else str(record_path)

    cancel_ev = threading.Event()
    prev_handlers = {}
    if threading.current_thread() is threading.main_thread():
        def _on_signal(_signum, _frame):
            cancel_ev.set()
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            try:
                prev_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _on_signal)
            except (OSError, ValueError):
                pass

    sys_prompt_dir = None
    try:
        st, line_bytes, err_code = _read_request_line_and_eof(stream, deadline_s=input_deadline_s)
        if st != "ok":
            _emit_error(err_code, out)
            return 2
        try:
            raw_obj = strict_loads(line_bytes, max_depth=JSON_MAX_DEPTH, require_object=True)
        except ValueError:
            _emit_error("bad_request", out)
            return 2
        ok, req, req_err = validate_request(raw_obj)
        if not ok:
            _emit_error(req_err, out)
            return 2

        try:
            stdin_payload = encode_engine_stdin(req)
        except ValueError as exc:
            _emit_error(str(exc) or "bad_request", out)
            return 2

        lock_path = os.path.join(fixed_dir, MANIFEST_LOCK_NAME)
        proc = None
        workdir = None
        kind = req["kind"]
        opts = req["options"]

        try:
            lock_cm = secure_file_lock(lock_path, shared=True, check_parent_private=False)
            with lock_cm:
                mst, manifest, m_err = load_manifest(fixed_dir, home=target_home)
                if mst != "ok":
                    _emit_error(m_err, out)
                    return 2
                sys_prompt_file = None
                if kind == "claude" and opts["system"]:
                    try:
                        sys_prompt_dir, sys_prompt_file = _create_private_system_file(opts["system"], fixed_dir)
                    except (OSError, PermissionError, ValueError):
                        _emit_error("system_prompt_file_failed", out)
                        return 2
                argv, workdir, env, b_err = build_engine_argv(
                    req, manifest, target_home, check_executable=True,
                    system_prompt_file=sys_prompt_file,
                )
                if b_err:
                    _emit_error(b_err, out)
                    return 2
                try:
                    if kind == "agy":
                        write_gemini_rules(workdir, opts["rules_text"], home=target_home, lock_dir=fixed_dir)
                    else:
                        wfd, _ = _ensure_workdir(workdir, home=target_home)
                        os.close(wfd)
                except RulesFileError as exc:
                    _emit_error(exc.code, out)
                    return 2
                except PermissionError:
                    _emit_error("manifest_unsafe", out)
                    return 2
                except OSError:
                    _emit_error("start_failed", out)
                    return 127
                if cancel_ev.is_set():
                    return 143
                try:
                    proc = subprocess.Popen(argv, cwd=workdir, stdin=subprocess.PIPE,
                                            stdout=subprocess.PIPE, env=env, shell=False)
                except OSError:
                    _emit_error("start_failed", out)
                    return 127
        except OSError:
            _emit_error("manifest_unsafe", out)
            return 2

        token = None
        last_session = opts.get("resume")
        try:
            rec = write_record(proc.pid, workdir, kind=kind, path=rec_path, session=last_session,
                               snapshot_fn=snapshot_fn)
            token = record_token(rec) if rec else None
        except OSError:
            token = None
        if token is None:
            try:
                if proc.stdin is not None:
                    proc.stdin.close()
            except OSError:
                pass
            _terminate_child(proc)
            _emit_error("record_failed", out)
            return 2

        wrapper_deadline = (
            time.monotonic() + opts["timeout_s"] + max(0.0, float(wrapper_grace_s))
            if kind == "agy" else None
        )
        post_exit_grace = max(0.0, float(post_exit_drain_s))
        stdin_deadline = time.monotonic() + max(0.1, float(stdin_delivery_deadline_s))

        sel = selectors.DefaultSelector()
        buf = bytearray()
        protocol_error = None
        stdin_error = None
        timed_out = False
        code = 0
        exit_drain_deadline = None
        post_exit_bytes = 0
        post_exit_capped = False
        stdin_view = memoryview(stdin_payload)
        stdin_offset = 0
        stdin_done = (len(stdin_payload) == 0)
        stdin_registered = False
        stdout_registered = False
        stdout_eof = False

        def _close_child_stdin() -> None:
            nonlocal stdin_registered
            if stdin_registered:
                try:
                    sel.unregister(stdin_fd)
                except (KeyError, ValueError, OSError):
                    pass
                stdin_registered = False
            if proc.stdin is not None and not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        def _unregister_stdout() -> None:
            nonlocal stdout_registered
            if stdout_registered:
                try:
                    sel.unregister(stdout_fd)
                except (KeyError, ValueError, OSError):
                    pass
                stdout_registered = False

        def _consume_chunk(data: bytes) -> None:
            nonlocal last_session, protocol_error
            buf.extend(data)
            batch = bytearray()
            pos = 0
            n = len(buf)
            while pos < n:
                nl = buf.find(b"\n", pos)
                if nl < 0:
                    if n - pos > EVENT_LINE_MAX_BYTES:
                        protocol_error = "event_too_large"
                    break
                if (nl + 1) - pos > EVENT_LINE_MAX_BYTES:
                    protocol_error = "event_too_large"
                    break
                line = bytes(buf[pos:nl + 1])
                pos = nl + 1
                sid = _extract_event_session(kind, line)
                if sid and sid != last_session:
                    last_session = sid
                    update_record_session(token, sid, path=rec_path)
                batch.extend(line)
            if pos:
                del buf[:pos]
            if batch:
                try:
                    out.write(bytes(batch))
                    out.flush()
                except OSError:
                    cancel_ev.set()

        def _emit_post_tail_error(err: str, had_partial_tail: bool) -> None:
            if had_partial_tail:
                try:
                    out.write(b"\n")
                    out.flush()
                except OSError:
                    pass
            _emit_error(err, out)

        try:
            stdout_fd = proc.stdout.fileno()
            stdin_fd = proc.stdin.fileno()
            try:
                os.set_blocking(stdout_fd, False)
                os.set_blocking(stdin_fd, False)
            except OSError:
                _close_child_stdin()
                _terminate_child(proc)
                _emit_error("stdin_delivery_failed", out)
                return 2

            sel.register(stdout_fd, selectors.EVENT_READ)
            stdout_registered = True
            if stdin_done:
                _close_child_stdin()
            else:
                sel.register(stdin_fd, selectors.EVENT_WRITE)
                stdin_registered = True

            while not stdout_eof or not stdin_done:
                if cancel_ev.is_set():
                    break
                now = time.monotonic()
                if not stdin_done and now >= stdin_deadline:
                    stdin_error = "stdin_delivery_timeout"
                    break
                if exit_drain_deadline is None:
                    if proc.poll() is not None:
                        if stdin_done:
                            exit_drain_deadline = now + post_exit_grace
                        else:
                            # Attempt one immediate non-blocking write before failing in case kernel pipe was ready
                            try:
                                while stdin_offset < len(stdin_view):
                                    n = os.write(stdin_fd, stdin_view[stdin_offset:stdin_offset + 65536])
                                    if n <= 0:
                                        stdin_error = "stdin_delivery_failed"
                                        break
                                    stdin_offset += n
                                if stdin_error is None:
                                    stdin_done = True
                                    _close_child_stdin()
                                    exit_drain_deadline = now + post_exit_grace
                            except (BlockingIOError, BrokenPipeError, OSError):
                                stdin_error = "stdin_delivery_failed"
                            if stdin_error is not None:
                                _close_child_stdin()
                                break
                    elif wrapper_deadline is not None and now >= wrapper_deadline:
                        timed_out = True
                        break
                elif not stdout_eof and (now >= exit_drain_deadline or post_exit_bytes >= POST_EXIT_DRAIN_MAX_BYTES):
                    post_exit_capped = True
                    break

                sel_timeout = 0.05
                if not stdin_done:
                    sel_timeout = min(sel_timeout, max(0.0, stdin_deadline - now))
                if exit_drain_deadline is not None and not stdout_eof:
                    sel_timeout = min(sel_timeout, max(0.0, exit_drain_deadline - now))
                elif wrapper_deadline is not None:
                    sel_timeout = min(sel_timeout, max(0.0, wrapper_deadline - now))

                events = sel.select(timeout=sel_timeout)
                if not events:
                    if stdin_done and not stdout_eof:
                        if exit_drain_deadline is None and proc.poll() is not None:
                            exit_drain_deadline = time.monotonic() + post_exit_grace
                        if exit_drain_deadline is not None:
                            try:
                                chunk = os.read(stdout_fd, 65536)
                            except OSError:
                                stdout_eof = True
                                _unregister_stdout()
                                break
                            if not chunk:
                                stdout_eof = True
                                _unregister_stdout()
                                break
                            post_exit_bytes += len(chunk)
                            _consume_chunk(chunk)
                            if protocol_error or cancel_ev.is_set():
                                break
                            if (time.monotonic() >= exit_drain_deadline
                                    or post_exit_bytes >= POST_EXIT_DRAIN_MAX_BYTES):
                                post_exit_capped = True
                                break
                    continue

                for key, _mask in events:
                    if key.fileobj == stdin_fd and not stdin_done:
                        try:
                            n = os.write(stdin_fd, stdin_view[stdin_offset:stdin_offset + 65536])
                        except BlockingIOError:
                            pass
                        except (BrokenPipeError, OSError):
                            stdin_error = "stdin_delivery_failed"
                            _close_child_stdin()
                        else:
                            if n <= 0:
                                stdin_error = "stdin_delivery_failed"
                                _close_child_stdin()
                            else:
                                stdin_offset += n
                                if stdin_offset >= len(stdin_view):
                                    stdin_done = True
                                    _close_child_stdin()
                    elif key.fileobj == stdout_fd and not stdout_eof:
                        try:
                            chunk = os.read(stdout_fd, 65536)
                        except BlockingIOError:
                            if exit_drain_deadline is not None:
                                stdout_eof = True
                                _unregister_stdout()
                        except OSError:
                            stdout_eof = True
                            _unregister_stdout()
                        else:
                            if not chunk:
                                stdout_eof = True
                                _unregister_stdout()
                            else:
                                if exit_drain_deadline is None and stdin_done and proc.poll() is not None:
                                    exit_drain_deadline = time.monotonic() + post_exit_grace
                                if exit_drain_deadline is not None:
                                    post_exit_bytes += len(chunk)
                                _consume_chunk(chunk)

                if protocol_error or stdin_error or cancel_ev.is_set():
                    break
                if exit_drain_deadline is not None and not stdout_eof:
                    if (time.monotonic() >= exit_drain_deadline
                            or post_exit_bytes >= POST_EXIT_DRAIN_MAX_BYTES):
                        post_exit_capped = True
                        break

            _close_child_stdin()
            had_partial_tail = False
            if (not protocol_error and not stdin_error and not cancel_ev.is_set() and not timed_out
                    and not post_exit_capped and buf):
                if len(buf) > EVENT_LINE_MAX_BYTES:
                    protocol_error = "event_too_large"
                else:
                    line = bytes(buf)
                    sid = _extract_event_session(kind, line)
                    if sid and sid != last_session:
                        last_session = sid
                        update_record_session(token, sid, path=rec_path)
                    try:
                        out.write(line)
                        out.flush()
                        had_partial_tail = True
                    except OSError:
                        cancel_ev.set()

            if protocol_error:
                _terminate_child(proc)
                _emit_post_tail_error(protocol_error, had_partial_tail)
                code = 2
            elif stdin_error:
                _terminate_child(proc)
                _emit_post_tail_error(stdin_error, had_partial_tail)
                code = 2
            elif cancel_ev.is_set():
                _terminate_child(proc)
                code = 143
            elif timed_out:
                _terminate_child(proc)
                _emit_post_tail_error("turn_timeout", had_partial_tail)
                code = 124
            else:
                while True:
                    rc = proc.poll()
                    if rc is not None:
                        code = rc
                        break
                    if cancel_ev.is_set():
                        _terminate_child(proc)
                        code = 143
                        break
                    if wrapper_deadline is not None:
                        rem = wrapper_deadline - time.monotonic()
                        if rem <= 0:
                            _terminate_child(proc)
                            _emit_post_tail_error("turn_timeout", had_partial_tail)
                            code = 124
                            break
                        step = min(0.05, rem)
                    else:
                        step = 0.05
                    try:
                        code = proc.wait(timeout=step)
                        break
                    except subprocess.TimeoutExpired:
                        continue
                    except OSError:
                        rc = proc.poll()
                        code = rc if rc is not None else 1
                        break
        finally:
            _close_child_stdin()
            try:
                sel.close()
            except Exception:
                pass
            try:
                proc.stdout.close()
            except Exception:
                pass
            if proc.poll() is None:
                _terminate_child(proc)
            drop_record(token, path=rec_path)
        return code
    finally:
        if sys_prompt_dir is not None:
            shutil.rmtree(sys_prompt_dir, ignore_errors=True)
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass


if __name__ == "__main__":  # started as a fixed entrypoint (never shipped as free argv)
    sys.exit(main(sys.stdin.buffer))
