#!/usr/bin/env python3
"""Keep the server bridge running on one node. Not run by the Mac
bridge; server_deploy.py keepalive runs it on each node through the agent bootstrap, and crontab runs boot.sh at boot.

  server_keepalive.py boot          this node's herdr server (headless) if it is not up, then a tab of its own with the
                                    restart loop run-node.sh, unless a node process already holds this node's lock
  server_keepalive.py install-cron  add "@reboot .../boot.sh" to this node's crontab once; the existing entries are
                                    passed through untouched and never printed, only counted

The node lock (server_bridge.node_lock) is what says whether this node's bridge runs: run-node.sh exits by itself
(exit 3) when another copy holds it, so a second boot never makes a second bridge.
"""
import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
from envpolicy import clean_env  # noqa: E402  (pure stdlib module; safe before config.py exists)

BASE = Path.home() / ".local" / "share" / "lark-bridge-server"
LABEL = "lark-bridge 服务器桥"
MARKER = "# lark-bridge-server"
_NODE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# cron's @reboot (and a herdr server it starts) has PATH=/usr/bin:/bin only, while lark-cli and claude are node
# scripts ("#!/usr/bin/env node") and node usually sits in ~/.local/bin: put it first, or nothing starts after a reboot.
PATH_LINE = 'export PATH="$HOME/.local/bin:$PATH"'

RUN_NODE_SH = """#!/bin/bash
# Restart loop of the server bridge on this node (written by server_install.py; runs in its own herdr tab).
umask 077
""" + PATH_LINE + """
cd "$HOME/.local/share/lark-bridge-server/router" || exit 1
NODE="$(python3 server_bridge.py whoami)"
[ -n "$NODE" ] || { echo "这台机器不在 SERVER_NODES 里，不启动"; exit 2; }
while true; do
  python3 server_bridge.py run --node "$NODE"
  rc=$?
  case $rc in
    3) echo "$(date '+%F %T') 这台已经有一份在跑（节点锁被占用），这个循环退出"; exit 0;;
    2) echo "$(date '+%F %T') 配置不对（exit 2），不再重启"; exit 2;;
  esac
  echo "$(date '+%F %T') server_bridge 退出（exit $rc），10 秒后重启"
  sleep 10
done
"""

BOOT_SH = """#!/bin/bash
# @reboot entry of the server bridge (server_keepalive.py install-cron).
umask 077
""" + PATH_LINE + """
exec python3 -I -c '
import os, stat, sys
base = sys.argv[1]
uid = os.getuid()
try:
    if os.path.islink(base):
        raise SystemExit(1)
    parent = os.path.dirname(base)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    if not os.path.exists(base):
        try:
            os.mkdir(base, 0o700)
        except FileExistsError:
            pass
    dflags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    dfd = os.open(base, dflags)
    try:
        dst = os.fstat(dfd)
        if not stat.S_ISDIR(dst.st_mode) or dst.st_uid != uid:
            raise SystemExit(1)
        if stat.S_IMODE(dst.st_mode) != 0o700:
            os.fchmod(dfd, 0o700)
        lflags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND
                  | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
        lfd = os.open("boot.log", lflags, 0o600, dir_fd=dfd)
        try:
            lst = os.fstat(lfd)
            if not stat.S_ISREG(lst.st_mode) or lst.st_uid != uid or lst.st_nlink != 1:
                raise SystemExit(1)
            if stat.S_IMODE(lst.st_mode) != 0o600:
                os.fchmod(lfd, 0o600)
            try:
                os.set_blocking(lfd, True)
            except OSError:
                pass
            os.dup2(lfd, 1)
            os.dup2(lfd, 2)
        finally:
            os.close(lfd)
    finally:
        os.close(dfd)
except OSError:
    raise SystemExit(1)
os.execv(sys.executable, [sys.executable, os.path.join(base, "router", "server_keepalive.py"), "boot"])
' "$HOME/.local/share/lark-bridge-server"
"""


def herdr_bin():
    for p in (Path.home() / ".local" / "bin" / "herdr", Path("/usr/local/bin/herdr")):
        if os.access(p, os.X_OK):
            return str(p)
    return "herdr"


def tool_path(current: str = None) -> str:
    """PATH for everything boot starts: ~/.local/bin and the folders of the configured lark-cli / claude / agy first,
    then whatever PATH there was (cron's is only /usr/bin:/bin)."""
    first = [str(Path.home() / ".local" / "bin")]
    try:
        sys.path.insert(0, str(HERE))
        import common
        for key in ("LARK_CLI", "CLAUDE", "AGY"):
            value = str(common.setting(key, "") or "")
            if value.startswith("/"):
                first.append(str(Path(value).parent))
    except Exception:
        pass
    rest = (os.environ.get("PATH", "/usr/bin:/bin") if current is None else current).split(os.pathsep)
    return os.pathsep.join(dict.fromkeys(p for p in first + rest if p))


def _env(node):
    if not isinstance(node, str) or not _NODE_RE.fullmatch(node):
        raise ValueError("invalid_node")
    env = clean_env(extra={"HERDR_SESSION": node})
    env["PATH"] = tool_path(env.get("PATH"))
    return env


def _ensure_private_base(path: Path) -> Path:
    """Create and tighten only the bridge-managed BASE directory (never chmodding $HOME or ~/.local/share)."""
    path = Path(path)
    if path.is_symlink():
        raise PermissionError(f"unsafe symlink dir: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
    dir_flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(str(path), dir_flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise PermissionError(f"unsafe dir: {path}")
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    finally:
        os.close(fd)
    return path


def _open_private_log(path: Path):
    flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND
             | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(str(path), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise PermissionError(f"unsafe log file: {path}")
        os.fchmod(fd, 0o600)
        try:
            os.set_blocking(fd, True)
        except OSError:
            pass
        return os.fdopen(fd, "a", encoding="utf-8")
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def herdr(node, *args, run=subprocess.run, timeout=30):
    """One herdr CLI call against this node's session -> (result dict or None, short error)."""
    try:
        res = run([herdr_bin()] + list(args), capture_output=True, text=True, timeout=timeout, env=_env(node))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, type(exc).__name__
    if res.returncode != 0:
        return None, f"exit{res.returncode}"
    try:
        value = json.loads(res.stdout)
    except ValueError:
        return {"text": res.stdout}, ""
    return (value.get("result") if isinstance(value, dict) and isinstance(value.get("result"), dict) else value), ""


def server_running(node, run=subprocess.run) -> bool:
    out, _ = herdr(node, "status", "server", run=run)
    return "status: running" in ((out or {}).get("text") or "")


def ensure_herdr(node, run=subprocess.run, popen=subprocess.Popen, sleep=time.sleep, wait=30) -> str:
    """"" once this node's headless herdr server answers; it is started detached when it is not up."""
    if server_running(node, run):
        return ""
    _ensure_private_base(BASE)
    with _open_private_log(BASE / f"herdr-{node}.log") as log:
        popen([herdr_bin(), "server"], stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=_env(node),
              cwd=str(Path.home()), start_new_session=True)
    for _ in range(wait):
        sleep(1)
        if server_running(node, run):
            return ""
    return "herdr_server_not_up"


def node_free(node, root=None) -> bool:
    """True when no bridge process of this node holds its lock (checked by taking and releasing it)."""
    sys.path.insert(0, str(HERE))
    import server_bridge
    lock = server_bridge.node_lock(root or server_bridge.ROOT, node)
    if not lock.try_acquire():
        return False
    lock.release()
    return True


def ensure_tab(node, run=subprocess.run) -> dict:
    """A new tab running run-node.sh (the caller checked that no bridge runs on this node)."""
    spaces, err = herdr(node, "workspace", "list", run=run)
    ids = [w.get("workspace_id") for w in (spaces or {}).get("workspaces") or [] if isinstance(w, dict)]
    if not ids:
        made, err = herdr(node, "workspace", "create", "--cwd", str(Path.home()), "--label", "lark-bridge",
                          "--no-focus", run=run)
        ws = (made or {}).get("workspace_id") or ((made or {}).get("workspace") or {}).get("workspace_id")
        if not ws:
            return {"ok": False, "reason": "workspace_create:" + (err or "no_id")}
        ids = [ws]
    tab, err = herdr(node, "tab", "create", "--workspace", ids[0], "--cwd", str(BASE / "router"), "--label",
                     LABEL, "--no-focus", run=run)
    pane = ((tab or {}).get("root_pane") or {}).get("pane_id") or (tab or {}).get("pane_id")
    if not pane:
        return {"ok": False, "reason": "tab_create:" + (err or "no_pane")}
    _, err = herdr(node, "pane", "run", pane, str(BASE / "run-node.sh"), run=run)
    if err:
        return {"ok": False, "reason": "pane_run:" + err, "pane": pane}
    return {"ok": True, "pane": pane, "workspace": ids[0]}


def boot(node=None, run=subprocess.run, popen=subprocess.Popen, sleep=time.sleep, free=node_free) -> dict:
    if node is None:
        sys.path.insert(0, str(HERE))
        import server_bridge
        node = server_bridge.this_node()
    if not node:
        return {"ok": False, "reason": "not_a_server_node"}
    if not free(node):
        return {"ok": True, "node": node, "already": True}
    why = ensure_herdr(node, run, popen, sleep)
    if why:
        return {"ok": False, "node": node, "reason": why}
    return dict(ensure_tab(node, run), node=node)


def install_cron(run=subprocess.run) -> dict:
    """Append the @reboot line once. Existing entries go back exactly as they were; only counts are reported."""
    line = f"@reboot {BASE / 'boot.sh'} {MARKER}"
    cenv = clean_env()
    cur = run(["crontab", "-l"], capture_output=True, text=True, timeout=30, env=cenv)
    if cur.returncode != 0 and "no crontab" not in (cur.stderr or "").lower():
        return {"ok": False, "reason": f"crontab_l:exit{cur.returncode}"}
    old = cur.stdout if cur.returncode == 0 else ""
    before = len(old.splitlines())
    if any(MARKER in ln for ln in old.splitlines()):
        return {"ok": True, "before": before, "after": before, "added": False}
    new = old + ("" if not old or old.endswith("\n") else "\n") + line + "\n"
    put = run(["crontab", "-"], input=new, capture_output=True, text=True, timeout=30, env=cenv)
    if put.returncode != 0:
        return {"ok": False, "reason": f"crontab_install:exit{put.returncode}", "before": before}
    check = run(["crontab", "-l"], capture_output=True, text=True, timeout=30, env=cenv)
    lines = (check.stdout or "").splitlines()
    after = len(lines)
    ok = check.returncode == 0 and after == before + 1 and sum(MARKER in ln for ln in lines) == 1
    return {"ok": ok, "before": before, "after": after, "added": True}


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["boot"]:
        res = boot()
    elif argv[:1] == ["install-cron"]:
        res = install_cron()
    else:
        print(__doc__)
        return 2
    print(json.dumps(dict(res, at=time.strftime("%F %T")), ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
