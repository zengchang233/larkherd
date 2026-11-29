"""Install / keep-alive step of the server bridge, on the node (server_deploy.py ships it).

Standalone (standard library only, zero local imports for validation): server_deploy.py sends this file as
the payload of the agent bootstrap (remote.BOOT) over the usual ssh command line, so nothing user-provided is
ever on a command line. The first JSON line says what to do:

  {"mode": "install", "files": [...], "tar_len": n, "tar_sha256": h, "config": "<config.py text>"} + n bytes of tar
      validates the entire bundle, frontdesk-exec.json manifest, Python syntax, and AST config-vs-manifest path
      agreement BEFORE touching installed files; acquires install.lock -> frontdesk-exec.lock, backs up prior
      files into router/.prev-<stamp>/, commits frontdesk-exec.json first, then code/config, and writes
      run-node.sh and boot.sh when server_keepalive.py is present.
  {"mode": "keepalive", "cron": true|false}
      runs the deployed server_keepalive.py: boot (herdr tab with the restart loop) and, with cron, install-cron.
"""
import ast
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import io
import json
import math
import os
import re
import secrets
import shutil
import stat
import sys
import tarfile
import threading
import time

NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,80}$")
MAX_TAR = 8 * 1024 * 1024
MANIFEST_NAME = "frontdesk-exec.json"
EXECUTOR_NAME = "server_frontdesk_exec.py"
INSTALL_LOCK_NAME = "install.lock"
MANIFEST_LOCK_NAME = "frontdesk-exec.lock"
SECURITY_FILE_MAX_BYTES = 16384
JSON_MAX_DEPTH = 8
PATH_MAX_BYTES = 4096

_IDENTITY_PREFIXES = ("CLAUDECODE", "CLAUDE_CODE_SESSION", "CLAUDE_CODE_MESSAGING", "CLAUDE_CODE_HOST",
                      "CLAUDE_CODE_CHILD", "CLAUDE_CODE_SDK", "CLAUDE_AGENT_SDK", "CLAUDE_PID", "HERDR_")
_DROP = ("TMUX", "TMUX_PANE", "LARK_BRIDGE_CRED")
_ALLOWED_ENV_CEILING = frozenset({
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
_MANIFEST_KEYS = frozenset({"version", "claude_bin", "agy_bin", "workdir", "allowed_env_keys"})
_ENV_KEY_RE = re.compile(r"^[A-Z_a-z][A-Z_a-z0-9_]{0,63}$")

_LOCK_TABLE_GUARD = threading.Lock()
_LOCK_TABLE = {}


def _mutex(path: str) -> threading.Lock:
    key = os.path.abspath(str(path))
    with _LOCK_TABLE_GUARD:
        lk = _LOCK_TABLE.get(key)
        if lk is None:
            lk = threading.Lock()
            _LOCK_TABLE[key] = lk
        return lk


def base_dir():
    return os.path.join(os.path.expanduser("~"), ".local", "share", "lark-bridge-server")


def _is_strict_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _check_json_depth(text: str, max_depth: int) -> None:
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


def _reject_constant(_tok):
    raise ValueError("bad_constant")


def _check_tree(obj, depth: int, max_depth: int) -> None:
    if isinstance(obj, dict):
        if depth + 1 > max_depth:
            raise ValueError("nesting_too_deep")
        for k, v in obj.items():
            if not isinstance(k, str):
                raise ValueError("bad_key")
            k.encode("utf-8")
            _check_tree(v, depth + 1, max_depth)
    elif isinstance(obj, list):
        if depth + 1 > max_depth:
            raise ValueError("nesting_too_deep")
        for item in obj:
            _check_tree(item, depth + 1, max_depth)
    elif isinstance(obj, str):
        obj.encode("utf-8")
    elif isinstance(obj, float) and not math.isfinite(obj):
        raise ValueError("bad_float")


def _strict_loads(raw: bytes, *, max_depth: int = JSON_MAX_DEPTH):
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise ValueError("bad_utf8") from exc
    if "\x00" in text:
        raise ValueError("nul_byte")
    _check_json_depth(text, max_depth)
    try:
        obj = json.loads(text, object_pairs_hook=_no_dup_pairs, parse_constant=_reject_constant)
        _check_tree(obj, 0, max_depth)
    except (ValueError, UnicodeEncodeError, RecursionError) as exc:
        raise ValueError("bad_json") from exc
    if not isinstance(obj, dict):
        raise ValueError("not_object")
    return obj


def _validate_manifest_path(value) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    if not 1 <= len(encoded) <= PATH_MAX_BYTES:
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value) or "$" in value or "`" in value:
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


def validate_manifest_bytes(raw: bytes):
    """Standalone parity validator for frontdesk-exec.json bytes. -> (ok, manifest_dict_or_None, reason)."""
    if not isinstance(raw, (bytes, bytearray)) or not 0 < len(raw) <= SECURITY_FILE_MAX_BYTES:
        return False, None, "bad_manifest_size"
    try:
        obj = _strict_loads(bytes(raw), max_depth=JSON_MAX_DEPTH)
    except ValueError as exc:
        return False, None, f"bad_manifest_json:{exc}"
    if set(obj.keys()) != _MANIFEST_KEYS:
        return False, None, "bad_manifest_keys"
    if not _is_strict_int(obj["version"]) or obj["version"] != 1:
        return False, None, "bad_manifest_version"
    for field in ("claude_bin", "agy_bin", "workdir"):
        if not _validate_manifest_path(obj[field]):
            return False, None, f"bad_manifest_{field}"
    keys = obj["allowed_env_keys"]
    if not isinstance(keys, list) or len(keys) > 64:
        return False, None, "bad_manifest_env_keys"
    for k in keys:
        if (not isinstance(k, str) or not _ENV_KEY_RE.fullmatch(k)
                or k not in _ALLOWED_ENV_CEILING
                or k.startswith(_IDENTITY_PREFIXES) or k in _DROP):
            return False, None, "bad_manifest_env_key"
    if keys != sorted(set(keys)):
        return False, None, "bad_manifest_env_order"
    return True, obj, ""


def _ast_path_expr(node):
    """Bounded allowlisted AST reader for CLAUDE / AGY / WORKDIR assignments in generated config.py."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("str", "Path") and len(node.args) == 1 and not node.keywords):
        inner = node.args[0]
        if node.func.id == "Path" and isinstance(inner, ast.Constant) and isinstance(inner.value, str):
            return inner.value
        node = inner
    parts = []
    cur = node
    while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
        if not (isinstance(cur.right, ast.Constant) and isinstance(cur.right.value, str)):
            return None
        seg = cur.right.value
        if not seg or seg.startswith("/") or seg.endswith("/") or "//" in seg:
            return None
        if any(p in ("", ".", "..") for p in seg.split("/")):
            return None
        parts.insert(0, seg)
        cur = cur.left
    if not parts:
        return None
    is_home_name = isinstance(cur, ast.Name) and cur.id == "_HOME"
    is_path_home = (isinstance(cur, ast.Call) and not cur.args and not cur.keywords
                    and isinstance(cur.func, ast.Attribute) and cur.func.attr == "home"
                    and isinstance(cur.func.value, ast.Name) and cur.func.value.id == "Path")
    if is_home_name or is_path_home:
        return "~/" + "/".join(parts)
    return None


def verify_config_manifest_match(config_text: str, manifest: dict):
    """Verify via AST (never exec) that CLAUDE, AGY, and WORKDIR in config_text match manifest exactly."""
    try:
        tree = ast.parse(config_text, "config.py")
    except SyntaxError:
        return False, "syntax:config.py"
    wanted = {"CLAUDE": "claude_bin", "AGY": "agy_bin", "WORKDIR": "workdir"}
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in wanted:
                    if target.id in found:
                        return False, f"duplicate_config_assignment:{target.id}"
                    expr = _ast_path_expr(node.value)
                    if expr is None:
                        return False, f"unverifiable_config_assignment:{target.id}"
                    found[target.id] = expr
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in wanted:
            if node.target.id in found or node.value is None:
                return False, f"unverifiable_config_assignment:{node.target.id}"
            expr = _ast_path_expr(node.value)
            if expr is None:
                return False, f"unverifiable_config_assignment:{node.target.id}"
            found[node.target.id] = expr
    for cfg_key, m_key in wanted.items():
        if cfg_key not in found or found[cfg_key] != manifest[m_key]:
            return False, f"config_manifest_mismatch:{cfg_key}"
    return True, ""


def _fsync_dir(path: str) -> None:
    try:
        dfd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    except OSError:
        return
    try:
        os.fsync(dfd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.EBADF, errno.EPERM, errno.EROFS):
            raise
    finally:
        os.close(dfd)


def _private_dir_strict(path: str, *, create: bool = True) -> None:
    """Require an existing managed directory to be a real current-UID 0700 directory (never auto-repairing
    permissive modes or following symlinks). Creates 0700 when missing and create=True."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        if not create:
            raise
        parent = os.path.dirname(os.path.abspath(path))
        if parent and parent != path and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError("unsafe_dir:" + os.path.basename(path))
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(path, 0o700)
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise PermissionError("unsafe_dir:" + os.path.basename(path))
    if stat.S_IMODE(st.st_mode) != 0o700:
        raise PermissionError("unsafe_dir_mode:" + os.path.basename(path))


@contextmanager
def _persistent_lock(lock_path: str):
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    abs_lock = os.path.abspath(lock_path)
    with _mutex(abs_lock):
        fd = -1
        try:
            cloexec = getattr(os, "O_CLOEXEC", 0)
            for _ in range(8):
                try:
                    fd = os.open(abs_lock, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | cloexec, 0o600)
                    break
                except FileExistsError:
                    try:
                        fd = os.open(abs_lock, os.O_RDWR | os.O_NOFOLLOW | cloexec)
                        break
                    except FileNotFoundError:
                        continue
            if fd < 0:
                raise PermissionError("unsafe_lock:" + os.path.basename(abs_lock))
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
                raise PermissionError("unsafe_lock:" + os.path.basename(abs_lock))
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield fd
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise PermissionError("unsafe_lock:" + os.path.basename(abs_lock)) from exc
            raise
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


def _write_atomic_bytes(path: str, data: bytes, mode: int = 0o600) -> None:
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    parent = os.path.dirname(os.path.abspath(path))
    base = os.path.basename(os.path.abspath(path))
    tmp = None
    fd = -1
    try:
        try:
            est = os.lstat(path)
        except FileNotFoundError:
            est = None
        if est is not None and (not stat.S_ISREG(est.st_mode) or est.st_uid != os.getuid()):
            raise PermissionError("unsafe_destination:" + base)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
        for _ in range(16):
            cand = os.path.join(parent, f".{base}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
            try:
                fd = os.open(cand, flags, mode)
                tmp = cand
                break
            except FileExistsError:
                continue
        if fd < 0 or tmp is None:
            raise OSError(errno.EEXIST, "temp_create_failed")
        os.fchmod(fd, mode)
        view = memoryview(data)
        sent = 0
        while sent < len(view):
            n = os.write(fd, view[sent:])
            if n <= 0:
                raise OSError(errno.EIO, "short_write")
            sent += n
        os.fsync(fd)
        os.close(fd)
        fd = -1
        os.replace(tmp, path)
        tmp = None
        _fsync_dir(parent)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def _write(path, text, mode=0o600):
    _write_atomic_bytes(path, text.encode("utf-8"), mode=mode)


def _read_existing_safe(path: str, *, exact_0600: bool = False):
    """Safely inspect and read an existing regular file without following symlinks.
    Returns (exists, bytes_or_None, error_reason)."""
    try:
        st1 = os.lstat(path)
    except FileNotFoundError:
        return False, None, ""
    except OSError:
        return True, None, "unsafe_existing_file"
    uid = os.getuid()
    if not stat.S_ISREG(st1.st_mode) or st1.st_uid != uid:
        return True, None, "unsafe_existing_file"
    mode = stat.S_IMODE(st1.st_mode)
    if exact_0600:
        if mode != 0o600:
            return True, None, "unsafe_existing_manifest_mode"
    elif mode & 0o022:
        return True, None, "unsafe_existing_mode"
    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = -1
    try:
        fd = os.open(path, flags)
        st2 = os.fstat(fd)
        if (not stat.S_ISREG(st2.st_mode) or st2.st_uid != uid
                or (st2.st_dev, st2.st_ino) != (st1.st_dev, st1.st_ino)
                or st2.st_size > MAX_TAR):
            return True, None, "unsafe_existing_file"
        if exact_0600 and stat.S_IMODE(st2.st_mode) != 0o600:
            return True, None, "unsafe_existing_manifest_mode"
        chunks = []
        total = 0
        while total <= MAX_TAR:
            c = os.read(fd, 65536)
            if not c:
                break
            chunks.append(c)
            total += len(c)
        if total > MAX_TAR:
            return True, None, "unsafe_existing_file"
        return True, b"".join(chunks), ""
    except OSError:
        return True, None, "unsafe_existing_file"
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def install(hello, blob, base=None, stamp=None, *, _commit_hook=None):
    base = base or base_dir()
    if not isinstance(hello, dict):
        return {"ok": False, "reason": "bad_request"}
    files = hello.get("files")
    config = hello.get("config")
    tar_len = hello.get("tar_len")
    tar_sha = hello.get("tar_sha256")
    if (not isinstance(files, list) or not files or len(files) > 200
            or not all(isinstance(f, str) and NAME.match(f) and "/" not in f and f != "config.py" for f in files)
            or len(set(files)) != len(files)
            or not isinstance(config, str) or "APP_ID" not in config):
        return {"ok": False, "reason": "bad_request"}
    if (not isinstance(blob, (bytes, bytearray)) or not _is_strict_int(tar_len)
            or not 0 < len(blob) <= MAX_TAR or len(blob) != tar_len
            or not isinstance(tar_sha, str) or hashlib.sha256(blob).hexdigest() != tar_sha):
        return {"ok": False, "reason": "bad_bundle"}
    if MANIFEST_NAME not in files or EXECUTOR_NAME not in files:
        return {"ok": False, "reason": "missing_required_artifact"}
    try:
        tar = tarfile.open(fileobj=io.BytesIO(blob), mode="r:")
        members = tar.getmembers()
    except tarfile.TarError:
        return {"ok": False, "reason": "bad_bundle"}
    member_names = [m.name for m in members]
    if (len(member_names) != len(set(member_names))
            or sorted(member_names) != sorted(files)
            or not all(m.isreg() and not m.issym() and not m.islnk() and NAME.match(m.name) and "/" not in m.name
                       for m in members)):
        return {"ok": False, "reason": "bad_bundle"}
    contents = {}
    for m in members:
        ef = tar.extractfile(m)
        if ef is None:
            return {"ok": False, "reason": "bad_bundle"}
        data = ef.read()
        if len(data) != m.size:
            return {"ok": False, "reason": "bad_bundle"}
        contents[m.name] = data
    ok_m, manifest, m_why = validate_manifest_bytes(contents[MANIFEST_NAME])
    if not ok_m:
        return {"ok": False, "reason": m_why}
    for name, data in contents.items():
        if name.endswith(".py"):
            try:
                compile(data, name, "exec")
            except SyntaxError as exc:
                return {"ok": False, "reason": f"syntax:{name}:{exc.lineno}"}
    try:
        compile(config, "config.py", "exec")
    except SyntaxError:
        return {"ok": False, "reason": "syntax:config.py"}
    ok_cfg, cfg_why = verify_config_manifest_match(config, manifest)
    if not ok_cfg:
        return {"ok": False, "reason": cfg_why}

    try:
        _private_dir_strict(base, create=True)
    except (OSError, PermissionError) as exc:
        return {"ok": False, "reason": f"unsafe_base:{exc}"}

    install_lock = os.path.join(base, INSTALL_LOCK_NAME)
    code = os.path.join(base, "router")
    try:
        with _persistent_lock(install_lock):
            _private_dir_strict(code, create=True)
            manifest_lock = os.path.join(code, MANIFEST_LOCK_NAME)
            with _persistent_lock(manifest_lock):
                all_names = list(contents) + ["config.py"]
                existing = {}
                for name in all_names:
                    target = os.path.join(code, name)
                    exists, old_bytes, why = _read_existing_safe(target, exact_0600=(name == MANIFEST_NAME))
                    if why:
                        return {"ok": False, "reason": f"{why}:{name}"}
                    if exists:
                        existing[name] = old_bytes

                stage = os.path.join(base, ".staging-" + secrets.token_hex(6))
                _private_dir_strict(stage, create=True)
                prev = os.path.join(code, ".prev-" + (stamp or time.strftime("%Y%m%d-%H%M%S")))
                replaced = 0
                try:
                    for name, data in contents.items():
                        _write_atomic_bytes(os.path.join(stage, name), data, mode=0o600)
                    _write_atomic_bytes(os.path.join(stage, "config.py"), config.encode("utf-8"), mode=0o600)

                    if existing:
                        _private_dir_strict(prev, create=True)
                        for name, old_bytes in existing.items():
                            _write_atomic_bytes(os.path.join(prev, name), old_bytes, mode=0o600)
                            replaced += 1

                    # Commit order: validated manifest FIRST, then executor, remaining files, and config.py
                    rest_names = [n for n in contents if n != MANIFEST_NAME]
                    commit_order = [MANIFEST_NAME] + rest_names + ["config.py"]
                    for name in commit_order:
                        if _commit_hook is not None:
                            _commit_hook(name)
                        os.replace(os.path.join(stage, name), os.path.join(code, name))
                    _fsync_dir(code)
                except Exception as exc:
                    return {
                        "ok": False,
                        "reason": f"commit_failed:{type(exc).__name__}",
                        "backup": os.path.basename(prev) if replaced else None,
                    }
                finally:
                    shutil.rmtree(stage, ignore_errors=True)

            if "server_keepalive.py" in contents:
                sys.path.insert(0, code)
                try:
                    import server_keepalive
                    _write(os.path.join(base, "run-node.sh"), server_keepalive.RUN_NODE_SH, 0o700)
                    _write(os.path.join(base, "boot.sh"), server_keepalive.BOOT_SH, 0o700)
                finally:
                    sys.path.remove(code)
    except (OSError, PermissionError) as exc:
        return {"ok": False, "reason": f"install_error:{exc}"}

    return {"ok": True, "files": len(contents), "replaced": replaced,
            "backup": os.path.basename(prev) if replaced else None}


def rollback(base, backup_name: str):
    """Restore code, config.py, and frontdesk-exec.json together from router/<backup_name> under
    install.lock -> frontdesk-exec.lock."""
    base = base or base_dir()
    if (not isinstance(backup_name, str) or not backup_name.startswith(".prev-")
            or "/" in backup_name or ".." in backup_name):
        return {"ok": False, "reason": "bad_backup_name"}
    code = os.path.join(base, "router")
    try:
        _private_dir_strict(base, create=False)
        with _persistent_lock(os.path.join(base, INSTALL_LOCK_NAME)):
            _private_dir_strict(code, create=False)
            prev = os.path.join(code, backup_name)
            _private_dir_strict(prev, create=False)
            with _persistent_lock(os.path.join(code, MANIFEST_LOCK_NAME)):
                names = sorted(os.listdir(prev))
                if not names or not all(NAME.match(n) and "/" not in n for n in names):
                    return {"ok": False, "reason": "bad_backup_contents"}
                blobs = {}
                for name in names:
                    exists, data, why = _read_existing_safe(os.path.join(prev, name), exact_0600=True)
                    if not exists or why:
                        return {"ok": False, "reason": f"unsafe_backup_file:{name}"}
                    blobs[name] = data
                if MANIFEST_NAME in blobs:
                    ok_m, manifest, m_why = validate_manifest_bytes(blobs[MANIFEST_NAME])
                    if not ok_m:
                        return {"ok": False, "reason": m_why}
                    if "config.py" in blobs:
                        ok_cfg, cfg_why = verify_config_manifest_match(blobs["config.py"].decode("utf-8"), manifest)
                        if not ok_cfg:
                            return {"ok": False, "reason": cfg_why}
                restore_order = ([MANIFEST_NAME] if MANIFEST_NAME in blobs else []) + [
                    n for n in names if n != MANIFEST_NAME
                ]
                for name in restore_order:
                    _write_atomic_bytes(os.path.join(code, name), blobs[name], mode=0o600)
                _fsync_dir(code)
                return {"ok": True, "restored": len(restore_order)}
    except (OSError, PermissionError, UnicodeDecodeError) as exc:
        return {"ok": False, "reason": f"rollback_failed:{type(exc).__name__}"}


def keepalive(hello, base=None):
    code = os.path.join(base or base_dir(), "router")
    if not os.path.isfile(os.path.join(code, "server_keepalive.py")):
        return {"ok": False, "reason": "not_installed"}
    sys.path.insert(0, code)
    import server_keepalive
    out = {"boot": server_keepalive.boot()}
    if hello.get("cron"):
        out["cron"] = server_keepalive.install_cron()
    out["ok"] = all(v.get("ok") for v in out.values() if isinstance(v, dict))
    return out


def main(stream):
    try:
        hello = json.loads(stream.readline().decode("utf-8", "replace") or "{}")
    except ValueError:
        hello = {}
    try:
        if isinstance(hello, dict) and hello.get("mode") == "install":
            n = hello.get("tar_len")
            blob = stream.read(n) if _is_strict_int(n) and 0 < n <= MAX_TAR else b""
            result = install(hello, blob)
        elif isinstance(hello, dict) and hello.get("mode") == "keepalive":
            result = keepalive(hello)
        else:
            result = {"ok": False, "reason": "bad_request"}
    except Exception as exc:
        result = {"ok": False, "reason": "install_error:" + type(exc).__name__}
    sys.stdout.write(json.dumps(dict(result, ev="result"), ensure_ascii=False) + "\n")
    sys.stdout.flush()
