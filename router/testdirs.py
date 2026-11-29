#!/usr/bin/env python3
"""Folders for test sessions: made in /tmp/lark-bridge-tests-<uid>/ (here or on a remote host), never at the top of
the home folder, and removed by themselves when the test session ends.

    testdirs.py make lark-file-test               -> {"ok": true, "path": "/private/tmp/lark-bridge-tests-<uid>/..."}
    testdirs.py make lark-test --host host-b
    testdirs.py cleanup <path> [--host host-b]   (normally automatic: groups.GroupManager.finalize)
    testdirs.py forget <path>... [--host host-b] drop ~/.claude.json entries of folders that are gone

Open the session in that folder (spawn_session.py --cwd <path>, or tmux on the host). When its group ends (/exit in
the group, or the session gone for 30 minutes) the bridge removes the folder, the session's transcripts under
~/.claude/projects/, its ~/.claude.json entry (under Claude Code's own lock, see remote_agent.forget_projects) and,
here, the herdr tab left behind. The rules live in remote_agent.py, shared with the remote hosts.

Scratch herdr servers for experiments (never the live one):

    testdirs.py herdr <name> -- <herdr args...>   e.g. testdirs.py herdr scratch1 -- server stop

runs herdr (herdr.local.json's executable, else ~/.local/bin/herdr) with every HERDR_* variable removed and
HERDR_SESSION=<name>. Inside a herdr pane HERDR_SOCKET_PATH beats HERDR_SESSION, so a bare
`HERDR_SESSION=x herdr server stop` there stops the live server and every session in it. Refused: an empty or odd
name, "default", the live session's name (herdr.local.json's "session"; "lark" when that file is missing or
invalid), and herdr flags that pick another session or machine (--session, --remote, --machine). To stop or start
the live herdr use launchctl bootout/bootstrap (see autostart.py).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import remote  # noqa: E402
import remote_agent as ra  # noqa: E402

REMOTE_PREFIX = "/tmp/lark-bridge-tests-"


def is_test_path(path: str, remote_host: bool = False) -> bool:
    """Cheap check before cleaning up: here the real rule (ra.is_test_dir); for a remote path only its shape, the
    host checks the rest itself."""
    if not path:
        return False
    if not remote_host:
        return ra.is_test_dir(path)
    parts = path.rstrip("/").split("/")
    return path.startswith(REMOTE_PREFIX) and len(parts) == 4 and parts[2][len("lark-bridge-tests-"):].isdigit() \
        and parts[3] not in ("", ".", "..")


def one_shot(host: str, req: dict, run=None, timeout: int = 60) -> dict:
    """Run one agent request on a host (ssh on Mac; shared-folder relay on server via remote.default_run).
    For mode='spawn', req['label'] is the tab title and the route host label travels in 'host_label'."""
    target = remote.hosts().get(host)
    if not target:
        return {"ok": False, "reason": f"unknown_host:{host}"}
    run = run or remote.default_run()
    if req.get("mode") == "spawn":
        payload_obj = dict(req, op="hello", host_label=host)
    else:
        payload_obj = dict(req, op="hello", label=host)
    body = remote.payload() + (json.dumps(payload_obj) + "\n").encode()
    try:
        res = run(remote.command(target), input=body, capture_output=True, timeout=timeout, start_new_session=remote.SSH_OWN_SESSION)
    except subprocess.TimeoutExpired:
        return {"ok": False, "reason": "ssh_timeout"}
    for raw in res.stdout.decode("utf-8", "replace").splitlines():
        try:
            ev = json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("ev") == "result":
            return {k: v for k, v in ev.items() if k != "ev"}
    kind, line = remote.classify(res.returncode, res.stderr.decode("utf-8", "replace"))
    return {"ok": False, "reason": f"gate:{kind}" if kind else "no_result", "line": common.redact(line)[:200]}


def make(name: str, host: str = None, run=None) -> dict:
    if host:
        return one_shot(host, {"mode": "make_test", "name": name}, run=run)
    return {"ok": True, "path": ra.make_test_dir(name)}


def cleanup(path: str, host: str = None, run=None) -> dict:
    if host:
        return one_shot(host, {"mode": "cleanup_test", "path": path}, run=run, timeout=120)
    return ra.cleanup_test_dir(str(Path.home()), path)


def forget(paths, host: str = None, run=None) -> dict:
    if host:
        return one_shot(host, {"mode": "forget_projects", "paths": list(paths)}, run=run)
    gone, why = ra.forget_projects(str(Path.home()), list(paths))
    return {"ok": why is None, "forgot": gone, "reason": why}


def close_herdr_tab(pane_id: str, herdr=None, cfg=None, tries: int = 6, sleep=time.sleep) -> bool:
    """The herdr tab a finished test session leaves behind (a plain shell in a test folder). herdr may still list
    the agent for a few seconds after Claude exits, so look a few times; never close a tab that runs an agent."""
    try:
        if herdr is None:
            import herdr_config
            import spawn_session
            herdr, cfg = spawn_session.herdr, herdr_config.load()
        for attempt in range(tries):
            out = herdr(cfg, "pane", "list")
            panes = (out.get("result") or out).get("panes") or []
            pane = next((p for p in panes if p.get("pane_id") == pane_id), None)
            if not pane or not is_test_path(pane.get("cwd") or pane.get("foreground_cwd") or ""):
                return False
            if not pane.get("agent"):
                herdr(cfg, "tab", "close", pane["tab_id"])
                return True
            sleep(3)
        return False
    except Exception:
        return False


DEFAULT_LIVE_SESSION = "lark"
HERDR_FALLBACK = Path.home() / ".local" / "bin" / "herdr"
# session names become folders under ~/.config/herdr/sessions/: no "/" or "..", and compared without case (the
# Mac's disk ignores it). "default" is refused too in case herdr reads it as the default session, which is the user's.
SCRATCH_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
OTHER_TARGET_FLAGS = ("--session", "--remote", "--machine")


def live_herdr(path=None):
    """(herdr executable, session names a scratch run must never use) from herdr.local.json."""
    import herdr_config
    path = herdr_config.PATH if path is None else path
    try:
        cfg = herdr_config.load(path)
        return cfg.get("executable") or str(HERDR_FALLBACK), {cfg["session"]}
    except herdr_config.ConfigError:
        pass
    live = {DEFAULT_LIVE_SESSION}
    try:  # incomplete for the bridge, but autostart still starts herdr with its "session"
        raw = json.loads(Path(path).read_text()).get("session")
        if isinstance(raw, str) and raw:
            live.add(raw)
    except (OSError, ValueError, AttributeError):
        pass
    return str(HERDR_FALLBACK), live


def herdr_refusal(name: str, args, live) -> str:
    """Why this scratch herdr run must not happen (Chinese / English), or ""."""
    if not name or not name.strip():
        return "拒绝：临时 herdr 会话名不能为空。/ Refused: the scratch herdr session name must not be empty."
    if name.casefold() == "default":
        return ("拒绝：default 可能就是 herdr 的默认会话（用户自己的），请换一个临时名。/ Refused: \"default\" may mean "
                "herdr's default session (the user's own); use another scratch name.")
    if name.casefold() in {s.casefold() for s in live}:
        return (f"拒绝：{name} 是本机正在用的 herdr 会话（herdr.local.json），停/起它只用 launchctl bootout/bootstrap；"
                f"实验请换一个临时名。/ Refused: {name} is the live herdr session (herdr.local.json); stop or start it "
                f"only with launchctl bootout/bootstrap, and use another name for experiments.")
    if not SCRATCH_NAME.fullmatch(name):
        return (f"拒绝：临时会话名 {name!r} 只能用字母、数字、- 和 _，以字母或数字开头。/ Refused: scratch session name "
                f"{name!r} may use only letters, digits, - and _, starting with a letter or digit.")
    bad = [a for a in args if a.split("=", 1)[0] in OTHER_TARGET_FLAGS]
    if bad:
        return (f"拒绝：herdr 参数里不能带 {' '.join(bad)}，它会绕过临时会话名。/ Refused: herdr arguments may not "
                f"include {' '.join(bad)}, which would bypass the scratch session.")
    return ""


def run_herdr(name: str, args, run=None, environ=None, cfg_path=None, err=None) -> int:
    """`herdr <args>` against the scratch session <name> only; its exit code, or 2 when refused (herdr not run)."""
    run, err = run or subprocess.run, err or sys.stderr
    exe, live = live_herdr(cfg_path)
    why = herdr_refusal(name, list(args), live)
    if why:
        print(why, file=err)
        return 2
    env = {k: v for k, v in (os.environ if environ is None else environ).items() if not k.startswith("HERDR_")}
    env["HERDR_SESSION"] = name
    try:
        return run([exe] + list(args), env=env).returncode
    except OSError as exc:
        print(f"herdr 启动失败 / could not run herdr ({exe}): {exc}", file=err)
        return 127


def herdr_main(rest) -> int:
    """testdirs.py herdr <name> [--] <herdr args...>"""
    name, args = (rest[0], rest[1:]) if rest and rest[0] != "--" else ("", rest)
    if args[:1] == ["--"]:
        args = args[1:]
    return run_herdr(name, args)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    if argv[:1] == ["herdr"]:  # by hand: argparse would eat herdr's own flags after "--" differently per version
        return herdr_main(argv[1:])
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    mk = sub.add_parser("make")
    mk.add_argument("name")
    cl = sub.add_parser("cleanup")
    cl.add_argument("path")
    fg = sub.add_parser("forget")
    fg.add_argument("path", nargs="+")
    sub.add_parser("herdr", help="herdr <临时名> -- <herdr 参数...>：只对临时 herdr 会话跑 herdr（见上）")
    for p in (mk, cl, fg):
        p.add_argument("--host", help="远端主机名（REMOTE_HOSTS 里的）；不填是本机")
    a = ap.parse_args(argv)
    if a.cmd == "make":
        res = make(a.name, a.host)
    elif a.cmd == "cleanup":
        res = cleanup(a.path, a.host)
    else:
        res = forget(a.path, a.host)
    print(json.dumps(res, ensure_ascii=False))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
