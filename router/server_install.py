"""Install / keep-alive step of the server bridge, on the node (server_deploy.py ships it).

Not imported anywhere: server_deploy.py sends this file as the payload of the agent bootstrap (remote.BOOT) over the
usual ssh command line, so nothing user-provided is ever on a command line and it must stay standalone. The first
JSON line says what to do:

  {"mode": "install", "files": [...], "tar_len": n, "tar_sha256": h, "config": "<config.py text>"} + n bytes of tar
      the code goes to ~/.local/share/lark-bridge-server/router/ (flat file names from the list only, each .py compiled
      first); files it replaces are kept in router/.prev-<time>/; config.py, run-node.sh and boot.sh are written
  {"mode": "keepalive", "cron": true|false}
      runs the deployed server_keepalive.py: boot (herdr tab with the restart loop) and, with cron, install-cron
"""
import hashlib
import io
import json
import os
import re
import secrets
import shutil
import sys
import tarfile
import time

NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,80}$")
MAX_TAR = 8 * 1024 * 1024


def base_dir():
    return os.path.join(os.path.expanduser("~"), ".local", "share", "lark-bridge-server")


def _private(path):
    if os.path.islink(path):
        raise OSError("link: " + path)
    os.makedirs(path, mode=0o700, exist_ok=True)
    if os.lstat(path).st_uid != os.getuid():
        raise OSError("owner: " + path)


def _write(path, text, mode=0o600):
    tmp = path + ".part"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), mode)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def install(hello, blob, base=None, stamp=None):
    base = base or base_dir()
    files = hello.get("files")
    config = hello.get("config")
    if (not isinstance(files, list) or not files or len(files) > 200
            or not all(isinstance(f, str) and NAME.match(f) and f not in ("config.py",) for f in files)
            or not isinstance(config, str) or "APP_ID" not in config):
        return {"ok": False, "reason": "bad_request"}
    if len(blob) != hello.get("tar_len") or hashlib.sha256(blob).hexdigest() != hello.get("tar_sha256"):
        return {"ok": False, "reason": "bad_bundle"}
    try:
        tar = tarfile.open(fileobj=io.BytesIO(blob), mode="r:")
        members = tar.getmembers()
    except tarfile.TarError:
        return {"ok": False, "reason": "bad_bundle"}
    if sorted(m.name for m in members) != sorted(files) or not all(m.isfile() for m in members):
        return {"ok": False, "reason": "bad_bundle"}
    contents = {m.name: tar.extractfile(m).read() for m in members}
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
    _private(base)
    code = os.path.join(base, "router")
    _private(code)
    stage = os.path.join(base, ".staging-" + secrets.token_hex(4))
    _private(stage)
    try:
        for name, data in contents.items():
            fd = os.open(os.path.join(stage, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        prev = os.path.join(code, ".prev-" + (stamp or time.strftime("%Y%m%d-%H%M%S")))
        replaced = 0
        for name in list(contents) + ["config.py"]:
            target = os.path.join(code, name)
            if os.path.isfile(target) and not os.path.islink(target):
                _private(prev)
                shutil.copy2(target, os.path.join(prev, name))
                replaced += 1
        for name in contents:
            os.replace(os.path.join(stage, name), os.path.join(code, name))
        _write(os.path.join(code, "config.py"), config)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    sys.path.insert(0, code)
    try:
        import server_keepalive
        _write(os.path.join(base, "run-node.sh"), server_keepalive.RUN_NODE_SH, 0o700)
        _write(os.path.join(base, "boot.sh"), server_keepalive.BOOT_SH, 0o700)
    finally:
        sys.path.remove(code)
    return {"ok": True, "files": len(contents), "replaced": replaced, "backup": os.path.basename(prev) if replaced
            else None}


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
        if hello.get("mode") == "install":
            n = hello.get("tar_len")
            blob = stream.read(n) if isinstance(n, int) and 0 < n <= MAX_TAR else b""
            result = install(hello, blob)
        elif hello.get("mode") == "keepalive":
            result = keepalive(hello)
        else:
            result = {"ok": False, "reason": "bad_request"}
    except Exception as exc:
        result = {"ok": False, "reason": "install_error:" + type(exc).__name__}
    sys.stdout.write(json.dumps(dict(result, ev="result"), ensure_ascii=False) + "\n")
    sys.stdout.flush()
