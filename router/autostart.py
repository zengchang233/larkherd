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
import json
import os
import plistlib
import subprocess
import sys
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


def install() -> dict:
    """Write and (re)load both agents. A label whose plist on disk is byte-for-byte the new one and whose job is
    loaded is skipped: booting herdr out stops every session in it, so running install again must not do that."""
    AGENTS.mkdir(parents=True, exist_ok=True)
    out = {}
    for label, spec in plists().items():  # herdr first: the bridge's group sync needs its socket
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
        if is_loaded:
            launchctl("bootout", f"{domain()}/{label}")
        path.write_bytes(content)
        r = launchctl("bootstrap", domain(), str(path))
        out[label] = {"plist": str(path), "skipped": False, "changed": not unchanged, "was_loaded": is_loaded,
                      "bootstrap": r.returncode == 0,
                      "error": (r.stderr or r.stdout).strip()[:200] if r.returncode else ""}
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


def main() -> int:
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    if action not in ("install", "uninstall", "status"):
        print(__doc__)
        return 2
    print(json.dumps({"install": install, "uninstall": uninstall, "status": status}[action](), ensure_ascii=False,
                     indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
