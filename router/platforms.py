"""What differs between macOS and Linux, in one place.

- which platform this is (current);
- reading another process's exact command line (process_argv: sysctl on macOS, /proc elsewhere);
- keeping the machine awake while the Mac bridge runs (keep_awake_command: caffeinate; nothing on Linux);
- what to tell the owner when the local herdr server is down (herdr_down_hint);
- how the Linux bridge starts by itself after a reboot (linux_autostart_kind and the systemd --user unit):
  systemd --user when it is usable and lingering is on for this user (so the user manager runs without a login),
  otherwise an @reboot crontab line (server_keepalive.install_cron). Nothing here uses sudo.

The Mac's own start at login stays in autostart.py (launchd LaunchAgents); install_mac.py calls it.
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Optional

UNIT_NAME = "lark-bridge-server.service"


def current(platform: str = None) -> str:
    """"mac", "linux" or "other"."""
    p = platform or sys.platform
    return "mac" if p == "darwin" else "linux" if p.startswith("linux") else "other"


# ------------------------------------------------------------------ processes
def _proc_cmdline(pid: int, proc: str = "/proc") -> List[str]:
    try:
        with open(f"{proc}/{int(pid)}/cmdline", "rb") as f:
            raw = f.read()
    except (OSError, ValueError):
        return []
    return [x.decode("utf-8", "replace") for x in raw.split(b"\0") if x]


def process_argv(pid: int, platform: str = None) -> List[str]:
    """Exact command line of a local process (macOS: sysctl KERN_PROCARGS2; elsewhere /proc), [] if unreadable."""
    if current(platform) != "mac":
        return _proc_cmdline(pid)
    try:
        import ctypes
        import ctypes.util
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        argmax, size = ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
        if libc.sysctl((ctypes.c_int * 2)(1, 8), 2, ctypes.byref(argmax), ctypes.byref(size), None, 0):  # KERN_ARGMAX
            return []
        buf, size = ctypes.create_string_buffer(argmax.value), ctypes.c_size_t(argmax.value)
        if libc.sysctl((ctypes.c_int * 3)(1, 49, int(pid)), 3, buf, ctypes.byref(size), None, 0):  # KERN_PROCARGS2
            return []
        raw = buf.raw[:size.value]
        argc = int.from_bytes(raw[:4], sys.byteorder)
        rest = raw[4:]
        rest = rest[rest.find(b"\0"):].lstrip(b"\0")  # skip the executable path and its padding
        return [x.decode("utf-8", "replace") for x in rest.split(b"\0")[:argc]]
    except (OSError, ValueError, AttributeError):
        return []


# ------------------------------------------------------------------ keeping the machine awake (Mac bridge)
def keep_awake_command(pid: int, which: Callable = None, exists: Callable = None,
                       platform: str = None) -> Optional[List[str]]:
    """The command that keeps this Mac awake while process `pid` lives; None where there is none (Linux servers do
    not sleep, and nothing is installed for it)."""
    if current(platform) != "mac":
        return None
    awake = (which or shutil.which)("caffeinate") or "/usr/bin/caffeinate"
    return [awake, "-is", "-w", str(pid)] if (exists or os.path.exists)(awake) else None


# ------------------------------------------------------------------ herdr
def herdr_down_hint(job: str, platform: str = None) -> str:
    """How the owner brings the local herdr server back (said in Lark when it has been down for a while)."""
    if current(platform) == "mac":
        return (f"在 Mac 终端运行 launchctl kickstart gui/$(id -u)/{job} 拉起它"
                f"（说找不到这个服务，就运行 launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/{job}.plist）。")
    return ("在这台 Linux 上运行 ~/.local/share/lark-bridge-server/boot.sh 拉起它"
            "（只在 herdr 没在跑时才起一个，不会动已有的会话）。")


# ------------------------------------------------------------------ Linux: start after a reboot
def _ok(run, args) -> subprocess.CompletedProcess:
    try:
        return run(args, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return subprocess.CompletedProcess(args, 127, "", "")


def linger_enabled(run: Callable = subprocess.run, user: str = None) -> bool:
    """loginctl says this user's systemd manager keeps running without a login (Linger=yes). Turning it on usually
    needs an administrator, so the installer only reads it."""
    user = user or os.environ.get("USER") or ""
    res = _ok(run, ["loginctl", "show-user", user, "--property=Linger", "--value"])
    return res.returncode == 0 and (res.stdout or "").strip() == "yes"


def systemd_user_available(run: Callable = subprocess.run) -> bool:
    return _ok(run, ["systemctl", "--user", "show-environment"]).returncode == 0


def linux_autostart_kind(run: Callable = subprocess.run, which: Callable = shutil.which) -> str:
    """"systemd" when systemd --user works and lingering is on; "cron" when crontab exists; "" when neither."""
    if which("systemctl") and which("loginctl") and systemd_user_available(run) and linger_enabled(run):
        return "systemd"
    return "cron" if which("crontab") else ""


def systemd_unit(boot_sh: str) -> str:
    """A oneshot that runs boot.sh at start. KillMode=process: stopping the unit never takes herdr or the sessions
    in it down with it (boot.sh only starts things that are not running)."""
    return ("[Unit]\nDescription=lark-bridge server bridge (herdr + restart loop)\nAfter=network-online.target\n\n"
            f"[Service]\nType=oneshot\nRemainAfterExit=yes\nKillMode=process\nExecStart={boot_sh}\n\n"
            "[Install]\nWantedBy=default.target\n")


def systemd_unit_path(home: str = None) -> Path:
    return Path(home or Path.home()) / ".config" / "systemd" / "user" / UNIT_NAME


def install_systemd(boot_sh: str, run: Callable = subprocess.run, home: str = None) -> dict:
    """Write the unit (only when it changed) and enable it for the next boot; it is not started here (the installer
    starts the bridge itself, the same way boot.sh would)."""
    path = systemd_unit_path(home)
    text = systemd_unit(boot_sh)
    changed = not path.is_file() or path.read_text() != text
    if changed:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_text(text)
        os.replace(tmp, path)
        if _ok(run, ["systemctl", "--user", "daemon-reload"]).returncode != 0:
            return {"ok": False, "reason": "daemon_reload", "unit": str(path)}
    res = _ok(run, ["systemctl", "--user", "enable", UNIT_NAME])
    return {"ok": res.returncode == 0, "unit": str(path), "changed": changed,
            **({} if res.returncode == 0 else {"reason": f"enable:exit{res.returncode}"})}


def systemd_enabled(run: Callable = subprocess.run) -> bool:
    res = _ok(run, ["systemctl", "--user", "is-enabled", UNIT_NAME])
    return res.returncode == 0 and (res.stdout or "").strip() == "enabled"
