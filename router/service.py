#!/usr/bin/env python3
"""Local process control; never imports bridge/config or calls Lark APIs.

Only manages a process this launcher recorded. No PID-only or forced kills.
Child checks are OS snapshots, not proof that the bridge's queue is empty.
"""
import argparse
from contextlib import contextmanager
import errno
import fcntl
import hashlib
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from envpolicy import clean_env  # noqa: E402  (pure module: imports nothing from bridge/config)
import platforms  # noqa: E402  (pure module too: keep-awake differs by platform)


class ServiceError(RuntimeError):
    pass


def process_signature(pid):
    """Hash start time and full command; never expose command arguments."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        raise ServiceError("invalid_pid")
    env = dict(os.environ)
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env.pop("LC_TIME", None)
    result = subprocess.run(
        ["/bin/ps", "-ww", "-p", str(pid), "-o", "stat=", "-o", "lstart=", "-o", "command="],
        capture_output=True, text=True, timeout=5, env=env,
    )
    if result.returncode not in (0, 1):
        raise ServiceError("process_inspection_failed")
    snapshot = result.stdout.strip()
    if not snapshot:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        except PermissionError:
            pass
        raise ServiceError("process_identity_unavailable")
    state, identity = snapshot.split(None, 1)
    if state.startswith("Z"):
        return None
    return hashlib.sha256(identity.encode()).hexdigest()


def atomic_write(path, value):
    path = Path(path)
    if path.is_symlink():
        raise ServiceError("unsafe_symlink_target")
    fd, name = tempfile.mkstemp(prefix="." + path.name, dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(value)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _open_private_append(path):
    """Open a regular current-UID non-symlink log file for append with mode 0600 (never blocks on FIFOs)."""
    path = Path(path)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_APPEND
             | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO, errno.ENOTDIR):
            raise ServiceError("unsafe_log_target") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise ServiceError("unsafe_log_target")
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


@contextmanager
def control_lock(here):
    flags = (os.O_CREAT | os.O_RDWR
             | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0))
    fd = os.open(str(here / ".bridge-control.lock"), flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise ServiceError("unsafe_lock_target")
        os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise
    with os.fdopen(fd, "w") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ServiceError("another_control_operation_is_running")
        yield


def status(here=HERE):
    record_path = here / "bridge.process.json"
    pid_path = here / "bridge.pid"
    if not record_path.exists():
        if pid_path.exists():
            try:
                pid = int(pid_path.read_text().strip())
            except (OSError, ValueError):
                raise ServiceError("invalid_legacy_pid_file")
            if process_signature(pid) is not None:
                raise ServiceError("unverified_legacy_pid_refusing_control")
        return {"running": False}
    try:
        record = json.loads(record_path.read_text())
        pid = record["pid"]
        fingerprint = record["fingerprint"]
        if not isinstance(fingerprint, str) or len(fingerprint) != 64:
            raise ValueError()
        if int(pid_path.read_text().strip()) != pid:
            raise ValueError()
    except (OSError, ValueError, KeyError, TypeError):
        raise ServiceError("invalid_process_record_refusing_control")
    current = process_signature(pid)
    if current is None:
        return {"running": False}
    if current != fingerprint:
        raise ServiceError("pid_identity_changed_refusing_control")
    return {"running": True, "pid": pid, "fingerprint": fingerprint}


def has_work_children(pid):
    """Only CLI transport children are safe to ignore; unknown children are busy."""
    result = subprocess.run(["/bin/ps", "-axo", "pid=,ppid=,comm="],
                            capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise ServiceError("child_inspection_failed")
    rows = []
    for line in result.stdout.splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) != 3:
            raise ServiceError("invalid_process_table")
        try:
            rows.append((int(fields[0]), int(fields[1]), Path(fields[2]).name))
        except ValueError:
            raise ServiceError("invalid_process_table")
    descendants = {pid}
    while True:
        added = {child for child, parent, _ in rows if parent in descendants} - descendants
        if not added:
            break
        descendants.update(added)
    names = {child: name for child, _, name in rows}
    # lark-cli is an npm script: the consumer shows up as `node` (scripts/run.js) whose child is the lark-cli binary.
    wrappers = {parent for child, parent, name in rows if name == "lark-cli" and names.get(parent) == "node"}
    # "(herdr)": macOS shows an exited, not yet reaped child in parentheses (the bridge's own short herdr polls);
    # it has nothing left to finish, but sampled every second it kept "idle for 30 s" from ever happening.
    busy = [child for child, _, name in rows if child in descendants and child != pid
            and name not in {"lark-cli", "caffeinate"} and child not in wrappers
            and not (name.startswith("(") and name.endswith(")"))]
    # The remote-session links (remote.py) are long-lived ssh transports, not work: recognised by the agent marker
    # in their command line, together with everything under them (the ProxyCommand, the access gate, when that ssh is
    # its own master connection). Any other ssh still counts as busy.
    transport = {child for child in busy if names.get(child) == "ssh" and is_remote_link(child)}
    while True:
        added = {child for child, parent, _ in rows if parent in transport} - transport
        if not added:
            break
        transport.update(added)
    return any(child not in transport for child in busy)


REMOTE_LINK_MARKER = "LARKAGENT1"


def is_remote_link(pid) -> bool:
    try:
        out = subprocess.run(["/bin/ps", "-o", "args=", "-p", str(int(pid))], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    return "BatchMode=yes" in out and REMOTE_LINK_MARKER in out


def clear_record(here):
    for name in ("bridge.pid", "bridge.process.json"):
        try:
            (here / name).unlink()
        except FileNotFoundError:
            pass


def record_group(path, pid, settle=2.0):
    """Remember a child we started in its own process group, by identity, so a later run can clean it up.
    Popen returns after the first exec; `#!/usr/bin/env node` (and Python.app) exec again, so wait until two
    samples agree or the recorded command would never match the live one."""
    fingerprint = process_signature(pid)
    deadline = time.monotonic() + settle
    while fingerprint and time.monotonic() < deadline:
        time.sleep(0.25)
        again = process_signature(pid)
        if again == fingerprint:
            break
        fingerprint = again
    if fingerprint:
        atomic_write(path, json.dumps({"pid": pid, "fingerprint": fingerprint}) + "\n")


def reap_recorded_group(path):
    """After a crash the recorded group (e.g. the event consumer, own session, dead stdout) is still alive and
    would take events it can never hand over. Signal it only if the recorded identity still matches."""
    try:
        record = json.loads(path.read_text())
        pid, fingerprint = record["pid"], record["fingerprint"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    reaped = False
    try:
        if process_signature(pid) == fingerprint:
            os.killpg(pid, signal.SIGTERM)
            reaped = True
    except (ServiceError, ProcessLookupError, PermissionError):
        pass
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    return reaped


LAUNCHD_LABEL = "local.lark-cc-bridge.bridge"


def launchd_loaded(label=LAUNCHD_LABEL) -> bool:
    plist = Path.home() / "Library/LaunchAgents" / f"{label}.plist"
    if not plist.exists():
        return False
    result = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{label}"],
                            capture_output=True, text=True, timeout=10)
    return result.returncode == 0


def start(here=HERE, python=None, use_launchd=None):
    if use_launchd is None:
        use_launchd = here == HERE and launchd_loaded()
    if use_launchd:
        # Autostart installed: launchd owns the bridge (restarts it after a crash, not after a clean stop).
        with control_lock(here):
            current = status(here)
            if current["running"]:
                return {"status": "already_running", "pid": current["pid"]}
            with _open_private_append(here / "bridge.out"):
                pass
        subprocess.run(["/bin/launchctl", "kickstart", f"gui/{os.getuid()}/{LAUNCHD_LABEL}"],
                       capture_output=True, text=True, timeout=15)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            current = status(here)
            if current["running"]:
                return {"status": "started", "pid": current["pid"], "via": "launchd", "delivery_verified": False}
            time.sleep(0.3)
        raise ServiceError("launchd_kickstart_did_not_start_bridge_check_bridge_out")
    with control_lock(here):
        current = status(here)
        if current["running"]:
            return {"status": "already_running", "pid": current["pid"]}
        clear_record(here)
        with _open_private_append(here / "bridge.out") as output:
            # Started from a Claude Code session, the bridge (and every remote turn) would
            # otherwise carry that session's identity variables. Allowlisted environment only.
            child = subprocess.Popen([python or sys.executable, "-u", str(here / "bridge.py")],
                                     cwd=str(here), stdin=subprocess.DEVNULL, stdout=output,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     env=clean_env())
            time.sleep(0.3)
            if child.poll() is not None:
                raise ServiceError("bridge_exited_during_start_check_bridge_out")
            fingerprint = process_signature(child.pid)
            if fingerprint is None:
                raise ServiceError("bridge_exited_during_start_check_bridge_out")
            atomic_write(here / "bridge.pid", str(child.pid) + "\n")
            atomic_write(here / "bridge.process.json", json.dumps(
                {"pid": child.pid, "fingerprint": fingerprint}) + "\n")
            # Keep-awake watches the bridge; it is not the bridge's parent/PID.
            awake = platforms.keep_awake_command(child.pid)
            if awake:
                try:
                    subprocess.Popen(awake, stdin=subprocess.DEVNULL, stdout=output,
                                     stderr=subprocess.STDOUT, start_new_session=True,
                                     env=clean_env())
                except OSError:
                    return {"status": "started", "pid": child.pid, "keep_awake": False,
                            "delivery_verified": False}
        return {"status": "started", "pid": child.pid, "keep_awake": bool(awake),
                "delivery_verified": False}


def run(here=HERE):
    """Foreground mode for launchd: record our own identity, keep the Mac awake while we live, run the bridge."""
    with control_lock(here):
        current = status(here)
        if current["running"]:
            return {"status": "already_running", "pid": current["pid"]}
        clear_record(here)
        pid = os.getpid()
        fingerprint = process_signature(pid)
        atomic_write(here / "bridge.pid", str(pid) + "\n")
        atomic_write(here / "bridge.process.json", json.dumps({"pid": pid, "fingerprint": fingerprint}) + "\n")
        awake = platforms.keep_awake_command(pid)
        if awake:
            subprocess.Popen(awake, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True,
                             env=clean_env())
    env = clean_env()  # launchd's environment is already plain; this also covers a manual `service.py run`
    os.environ.clear()
    os.environ.update(env)
    sys.path.insert(0, str(here))
    import bridge  # noqa: E402  (only imported in run mode)
    bridge.main()
    return {"status": "exited", "pid": os.getpid()}


def stop(here=HERE, timeout=15):
    with control_lock(here):
        current = status(here)
        if not current["running"]:
            clear_record(here)
            return {"status": "already_stopped"}
        if has_work_children(current["pid"]):
            raise ServiceError("work_child_running_refusing_stop")
        if process_signature(current["pid"]) != current["fingerprint"]:
            raise ServiceError("pid_identity_changed_refusing_control")
        try:
            os.kill(current["pid"], signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + timeout
        while True:
            try:
                check = status(here)
            except ServiceError as exc:
                if str(exc) != "pid_identity_changed_refusing_control":
                    raise
                # We already signalled the verified process once and never signal again. While it exits, ps shows
                # its command as "(Python)" for a moment, so a changed identity here means it is going or gone.
                check = {"running": False}
            if not check["running"]:
                clear_record(here)
                return {"status": "stopped", "pid": current["pid"]}
            if time.monotonic() >= deadline:
                raise ServiceError("stop_timeout_process_left_running")
            time.sleep(0.2)


def wait_until_idle(here=HERE, idle_seconds=30, timeout=4 * 3600):
    deadline = time.monotonic() + timeout
    idle_since = None
    identity = None
    while True:
        now = time.monotonic()
        if now >= deadline:
            raise ServiceError("idle_wait_timeout_no_restart_performed")
        current = status(here)
        if not current["running"]:
            return
        key = (current["pid"], current["fingerprint"])
        if key != identity:
            idle_since, identity = None, key
        if has_work_children(current["pid"]):
            idle_since = None
        elif idle_since is None:
            idle_since = now
        elif now - idle_since >= idle_seconds:
            return
        time.sleep(min(1, max(0, deadline - now)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["start", "stop", "status", "restart-when-idle", "run"])
    args = parser.parse_args()
    os.umask(0o077)
    try:
        if args.action == "restart-when-idle":
            wait_until_idle()
            stop()
            result = start()
        else:
            result = {"start": start, "stop": stop, "status": status, "run": run}[args.action]()
        result.pop("fingerprint", None)
        print(json.dumps(result))
    except (ServiceError, OSError, subprocess.TimeoutExpired) as exc:
        code = str(exc) if isinstance(exc, ServiceError) else type(exc).__name__
        print(json.dumps({"ok": False, "error": code}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
