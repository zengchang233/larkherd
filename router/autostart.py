#!/usr/bin/env python3
"""Start the herdr `lark` session server and the bridge when you log in (macOS LaunchAgents).

  autostart.py install     write ~/Library/LaunchAgents/local.lark-cc-bridge.{herdr,bridge}.plist and load them
  autostart.py uninstall   unload and remove both (running processes are stopped by launchd)
  autostart.py status      show whether each agent is installed / loaded / running

LaunchAgents run after login (not before): keep the Mac logged in, on power, lid open.
The herdr agent is always kept alive: launchd starts herdr again about 30 s after any exit, a clean one included.
To stop or start herdr by hand use only
  launchctl bootout gui/$(id -u)/local.lark-cc-bridge.herdr
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.lark-cc-bridge.herdr.plist
never `herdr server stop` (launchd starts it again) and never install for that.
The bridge agent restarts the bridge after a crash but not after a clean stop (stop.sh or /stop in Lark).
install reloads an agent only when its plist changed or it is not loaded; an unchanged, loaded agent is skipped,
because reloading herdr stops every session running in it.
The environment is launchd's plain one plus your login PATH, so nothing inherits a Claude session's identity.
"""
import argparse
import errno
import json
import os
import plistlib
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
AGENTS = Path.home() / "Library" / "LaunchAgents"
HERDR_LABEL = "local.lark-cc-bridge.herdr"
BRIDGE_LABEL = "local.lark-cc-bridge.bridge"
def _extra_path() -> list:
    """config.EXTRA_PATH: folders of yours to put first on the agents' PATH (e.g. a Python distribution's bin)."""
    try:
        sys.path.insert(0, str(HERE))
        import config
        return [str(Path(p).expanduser()) for p in getattr(config, "EXTRA_PATH", None) or []]
    except ImportError:
        return []


LOGIN_PATH = ":".join(_extra_path() + [
    str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin",
])


def herdr_cfg() -> dict:
    return json.loads((ROOT / "herdr.local.json").read_text())


def plists() -> dict:
    cfg = herdr_cfg()
    env = {"PATH": LOGIN_PATH, "LANG": "en_US.UTF-8", "HOME": str(Path.home())}
    python = os.environ.get("BRIDGE_PYTHON") or str(ROOT / ".venv/bin/python")
    return {
        HERDR_LABEL: {
            "Label": HERDR_LABEL,
            "ProgramArguments": [cfg.get("executable") or "herdr", "server"],
            "EnvironmentVariables": dict(env, HERDR_SESSION=cfg["session"]),
            "WorkingDirectory": str(Path.home()),
            "RunAtLoad": True,
            # always: a clean `herdr server stop` must not leave every session down. A second server for the same
            # session exits at once with an error, so this cannot loop faster than the throttle.
            "KeepAlive": True,
            "ThrottleInterval": 30,
            "StandardOutPath": str(HERE / "herdr-server.out"),
            "StandardErrorPath": str(HERE / "herdr-server.out"),
            "ProcessType": "Interactive",
        },
        BRIDGE_LABEL: {
            "Label": BRIDGE_LABEL,
            "ProgramArguments": [python, "-u", str(HERE / "service.py"), "run"],
            "EnvironmentVariables": env,
            "WorkingDirectory": str(HERE),
            "RunAtLoad": True,
            "KeepAlive": {"SuccessfulExit": False},
            "ThrottleInterval": 30,
            "StandardOutPath": str(HERE / "bridge.out"),
            "StandardErrorPath": str(HERE / "bridge.out"),
            "ProcessType": "Interactive",
        },
    }


def launchctl(*args):
    return subprocess.run(["/bin/launchctl"] + list(args), capture_output=True, text=True, timeout=30)


def domain() -> str:
    return f"gui/{os.getuid()}"


def loaded(label: str) -> dict:
    r = launchctl("print", f"{domain()}/{label}")
    if r.returncode:
        return {"loaded": False}
    info = {"loaded": True}
    for line in r.stdout.splitlines():
        line = line.strip()  # nested sections repeat "state = active"; the job's own values come first
        if line.startswith("state = ") and "state" not in info:
            info["state"] = line.split("=", 1)[1].strip()
        elif line.startswith("pid = ") and "pid" not in info:
            info["pid"] = int(line.split("=", 1)[1].strip())
        elif line.startswith("last exit code = ") and "last_exit" not in info:
            info["last_exit"] = line.split("=", 1)[1].strip()
    return info


def _write_plist_atomic(path: Path, content: bytes) -> None:
    if path.is_symlink():
        raise PermissionError(f"unsafe symlink plist: {path}")
    fd, tmp = tempfile.mkstemp(prefix="." + path.name + ".", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _prepare_private_log(path: Path) -> None:
    """Create or tighten a LaunchAgent log file to 0600 without following symlinks, hardlinks, or blocking on FIFOs."""
    if not hasattr(os, "O_NOFOLLOW"):
        raise PermissionError("nofollow_unsupported")
    target = Path(path)
    if target.is_symlink():
        raise PermissionError(f"unsafe log symlink: {target}")
    flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))
    fd = -1
    try:
        fd = os.open(str(target), flags, 0o600)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise PermissionError(f"unsafe log file: {target}")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO, errno.ENOTDIR):
            raise PermissionError(f"unsafe log file: {target}") from exc
        raise
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass


def install(force_restart_herdr: bool = False) -> dict:
    """Write and (re)load both agents. A label whose plist on disk is byte-for-byte the new one and whose job is
    loaded is skipped. When herdr's plist changed while herdr is already loaded, default behavior is non-destructive
    (no write, no bootout, no bootstrap) so active sessions are not terminated; pass force_restart_herdr=True
    (--force-restart-herdr) to explicitly bootout, update, and bootstrap herdr."""
    AGENTS.mkdir(parents=True, exist_ok=True)
    out = {}
    for label, spec in plists().items():  # herdr first: the bridge's group sync needs its socket
        for lp in dict.fromkeys(p for p in (spec.get("StandardOutPath"), spec.get("StandardErrorPath")) if p):
            _prepare_private_log(Path(lp))
        path = AGENTS / f"{label}.plist"
        content = plistlib.dumps(spec)
        try:
            unchanged = path.read_bytes() == content
        except OSError:
            unchanged = False
        is_loaded = loaded(label)["loaded"]
        if unchanged and is_loaded:
            out[label] = {"plist": str(path), "skipped": True, "reason": "unchanged_and_loaded"}
            continue
        if label == HERDR_LABEL and is_loaded and not force_restart_herdr:
            out[label] = {
                "plist": str(path),
                "skipped": True,
                "changed": True,
                "written": False,
                "was_loaded": True,
                "restart_required": True,
                "reason": "herdr_restart_required",
                "bootstrap": None,
                "error": "",
            }
            continue
        if is_loaded:
            r_out = launchctl("bootout", f"{domain()}/{label}")
            if label == HERDR_LABEL and r_out.returncode != 0:
                out[label] = {
                    "plist": str(path),
                    "skipped": False,
                    "changed": not unchanged,
                    "written": False,
                    "was_loaded": True,
                    "restart_required": True,
                    "reason": "bootout_failed",
                    "bootout": False,
                    "bootstrap": False,
                    "error": (r_out.stderr or r_out.stdout or "").strip()[:200],
                }
                continue
        _write_plist_atomic(path, content)
        r = launchctl("bootstrap", domain(), str(path))
        out[label] = {
            "plist": str(path),
            "skipped": False,
            "changed": not unchanged,
            "written": True,
            "was_loaded": is_loaded,
            "restart_required": False,
            "bootstrap": r.returncode == 0,
            "error": (r.stderr or r.stdout or "").strip()[:200] if r.returncode else "",
        }
    return out


def uninstall() -> dict:
    out = {}
    for label in (BRIDGE_LABEL, HERDR_LABEL):
        r = launchctl("bootout", f"{domain()}/{label}")
        path = AGENTS / f"{label}.plist"
        existed = path.exists()
        if existed:
            path.unlink()
        out[label] = {"bootout": r.returncode == 0, "removed_plist": existed}
    return out


def status() -> dict:
    return {label: dict(installed=(AGENTS / f"{label}.plist").exists(), **loaded(label))
            for label in (HERDR_LABEL, BRIDGE_LABEL)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="action")
    p_ins = sub.add_parser("install")
    p_ins.add_argument("--force-restart-herdr", action="store_true",
                       help="明确强制 bootout 并重启已加载的 herdr（会中断其内所有会话）")
    sub.add_parser("uninstall")
    sub.add_parser("status")
    raw = sys.argv[1:] if argv is None else list(argv)
    if not raw:
        raw = ["status"]
    try:
        a = ap.parse_args(raw)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2
    if a.action == "install":
        res = install(force_restart_herdr=bool(a.force_restart_herdr))
    elif a.action == "uninstall":
        res = uninstall()
    else:
        res = status()
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
