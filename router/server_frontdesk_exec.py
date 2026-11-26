"""One front-desk turn (`claude -p` or `agy -p`) on the node the server bridge keeps its front desk on (FRONTDESK_NODE).

Not imported anywhere: the leader ships this file as the payload of the agent bootstrap (remote.BOOT) through the
shared-folder relay, exactly like remote_agent.py, so it must stay standalone (standard library only). It reads one
JSON line {"mode": "frontdesk_turn", "argv": [...], "cwd": "..."}, runs that command in the front desk's folder and
copies its stream-json output back. It stays in the relay's process group, so the leader's /cancel (the relay's kill)
ends the agent too. For an agy turn it writes frontdesk.process.json (the agy pid, this host) while the turn runs:
agy has no session file, and identity.py recognizes the front desk by that record (ask.py --frontdesk).
"""
import json
import os
import socket
import subprocess
import sys

IDENTITY_PREFIXES = ("CLAUDECODE", "CLAUDE_CODE_SESSION", "CLAUDE_CODE_MESSAGING", "CLAUDE_CODE_HOST",
                     "CLAUDE_CODE_CHILD", "CLAUDE_CODE_SDK", "CLAUDE_AGENT_SDK", "CLAUDE_PID", "HERDR_")
DROP = ("TMUX", "TMUX_PANE", "LARK_BRIDGE_CRED")
AGENTS = ("claude", "agy")
RECORD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frontdesk.process.json")


def check(hello, home):
    """-> (argv, cwd) or None: only a claude or agy print-mode turn, only in a folder inside the home folder."""
    argv, cwd = hello.get("argv"), hello.get("cwd")
    if hello.get("mode") != "frontdesk_turn" or not isinstance(argv, list) or not 2 <= len(argv) <= 60 \
            or not all(isinstance(a, str) and "\x00" not in a for a in argv) or not isinstance(cwd, str):
        return None
    if os.path.basename(argv[0]) not in AGENTS or argv[1] != "-p":
        return None
    cwd = os.path.realpath(os.path.expanduser(cwd))
    if not cwd.startswith(os.path.realpath(home) + os.sep):
        return None
    return argv, cwd


def main(stream):
    try:
        hello = json.loads(stream.readline().decode("utf-8", "replace") or "{}")
    except ValueError:
        hello = {}
    home = os.path.expanduser("~")
    ok = check(hello if isinstance(hello, dict) else {}, home)
    if ok is None:
        sys.stdout.write(json.dumps({"type": "bridge_error", "code": "bad_request"}) + "\n")
        sys.stdout.flush()
        sys.exit(2)
    argv, cwd = ok
    os.makedirs(cwd, mode=0o700, exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(IDENTITY_PREFIXES) and k not in DROP}
    try:
        proc = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=env)
    except OSError as exc:
        sys.stdout.write(json.dumps({"type": "bridge_error", "code": "start_failed:" + type(exc).__name__}) + "\n")
        sys.stdout.flush()
        sys.exit(127)
    agy = os.path.basename(argv[0]) == "agy"
    if agy:
        write_record(proc.pid, cwd)
    out = sys.stdout.buffer
    fd = proc.stdout.fileno()
    try:
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            out.write(chunk)
            out.flush()
        code = proc.wait()
    finally:
        if agy:
            drop_record(proc.pid)
    sys.exit(code)


def write_record(pid, cwd, path=RECORD):
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"pid": pid, "kind": "agy", "cwd": cwd, "comm": "agy", "host": socket.gethostname()}, f)
    os.replace(tmp, path)


def drop_record(pid, path=RECORD):
    try:
        with open(path) as f:
            if json.load(f).get("pid") != pid:
                return  # a newer turn's record
        os.unlink(path)
    except (OSError, ValueError, AttributeError):
        pass


if __name__ == "__main__":  # started by server_relay as a fixed entrypoint (never shipped as code)
    main(sys.stdin.buffer)
