#!/usr/bin/env python3
"""Front desk: open a new Claude Code, Codex or agy session in a herdr tab for a new task.

  spawn_session.py --title "短任务名" --task "完整任务说明" [--quote "用户原话"] [--name s-xxx] [--cwd DIR]
                   [--kind claude|codex|agy] [--host <host label>] [--model M] [--effort E]

Model and reasoning effort default to config.NEW_SESSION_MODEL / NEW_SESSION_EFFORT (Claude: Opus 5.5 + xhigh by
default), NEW_CODEX_MODEL / NEW_CODEX_EFFORT (gpt-6.2-astra + xhigh) and NEW_AGY_MODEL / NEW_AGY_EFFORT
(gemini-4-neon + xhigh); --model / --effort override them for one session. Codex and agy always start with bypass
(no approvals, no sandbox) on their own command line; nothing is written to their global settings.

--host <host label> (a host of clusters.json): the session opens in that server's own herdr (HERDR_SESSION=<host>, one herdr session
per host), through the remote agent (remote_agent.spawn_herdr; the task never travels on an ssh
command line). Its folder-trust question is answered Yes there, only for that folder. The bridge picks it up within
~10 s ("<host>/<name>" group); remote groups take no input until the owner sends /input on, so the task waits there
(30 min) and goes in right after that.

Opens a tab "会话名 · 短任务名" in herdr's spawn workspace, starts `claude -n <name>` there with the same permission
mode as the front desk, registers it in sessions_registry.txt, asks the bridge to sync now (the group is created
within ~10 s) and queues the task; the bridge posts "↪ Lark 前台派来" in the group and types the task in.
If herdr is not configured or not running, exits 3: fall back to spawn_worker.py (headless, DM only).
A new folder makes Claude Code ask whether to trust it; for sessions opened here the bridge answers Yes by itself
(only that dialog, only that folder, within 30 minutes; see groups.GroupManager._auto_trust).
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
import ask  # noqa: E402
import common  # noqa: E402
import herdr_config  # noqa: E402
import identity  # noqa: E402
import registry  # noqa: E402
import remote_agent  # noqa: E402
from envpolicy import clean_env  # noqa: E402

NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
REMINDER = ("\n\n（来自 Lark 前台的派活。回复一律用中文，写给手机看：先结论、短句。你每一轮最后的回复会自动贴回这个"
            "会话的 Lark 群（绿色「结果」卡片），不要再用 notify.py 重复发结论。需要用户拍板或动手时，回复第一行写"
            "「需要你：……」，群里会标红并 @ 用户。任务有变化时，在同一轮里用 "
            "python3 {workdoc} 维护卡片和工作文档：第一次先 init（--session {name}），之后 card / task add / task done 等。）")

REMOTE_REMINDER = ("\n\n（来自 Lark 前台的派活。回复一律用中文，写给手机看：先结论、短句。你每一轮最后的回复会自动贴回这个"
                   "会话的 Lark 群（绿色「结果」卡片）。需要用户拍板或动手时，回复第一行写「需要你：……」，群里会标红并 @ 用户。）")


def herdr(cfg, *args, timeout=60):
    env = {k: v for k, v in clean_env().items() if not k.startswith("HERDR_")}
    env["HERDR_SESSION"] = cfg["session"]
    proc = subprocess.run([cfg.get("executable") or "herdr"] + list(args), capture_output=True, text=True,
                          env=env, timeout=timeout)
    if proc.returncode:
        code = "herdr_command_failed"
        try:
            code = json.loads(proc.stderr).get("error", {}).get("code") or code
        except (ValueError, AttributeError):
            pass
        raise RuntimeError(code)
    return json.loads(proc.stdout).get("result") or {}


def default_name(clock=time.time) -> str:
    return time.strftime("s%m%d-%H%M%S", time.localtime(clock()))


def remember_spawn(name: str, cwd: str, path: Path = None, clock=time.time, remote: bool = False) -> None:
    """The bridge opened this session in this folder at the user's request: the group manager may answer Claude
    Code's folder-trust dialog for it (groups.GroupManager._auto_trust). Entries older than a day are dropped."""
    path = Path(path or HERE / "spawned.json")
    now = int(clock())
    with common.file_lock(path):
        data = {k: v for k, v in (common.read_json(path, {}) or {}).items()
                if isinstance(v, dict) and now - int(v.get("at") or 0) < 86400}
        data[name] = {"cwd": cwd, "at": now, "remote": True} if remote else {"cwd": os.path.realpath(cwd), "at": now}
        common.write_json(path, data)


KIND_DEFAULTS = {"claude": ("NEW_SESSION_MODEL", "NEW_SESSION_EFFORT"),
                 "codex": ("NEW_CODEX_MODEL", "NEW_CODEX_EFFORT"), "agy": ("NEW_AGY_MODEL", "NEW_AGY_EFFORT")}
KIND_EXTRA = {"codex": "CODEX_EXTRA_ARGS", "agy": "AGY_EXTRA_ARGS"}


def agent_args(kind: str, name: str, model: str, effort: str) -> list:
    """Command-line arguments for the new session (ValueError for a bad model, effort, or unsupported site extra args)."""
    if kind == "claude":
        perm = list(common.setting("CLAUDE_PERMISSION_ARGS", ["--dangerously-skip-permissions"]))
        args = ["-n", name] + perm + common.model_args(model, effort)
    else:
        args = remote_agent.kind_start_args(kind, model, effort, common.setting(KIND_EXTRA[kind], []) or [])
    ok, canonical, why = remote_agent.validate_spawn_args(kind, name, args)
    if not ok:
        raise ValueError(f"不支持的会话启动参数配置（{why}）")
    return canonical


def spawn(title: str, task: str, name: str = None, cwd: str = None, cfg=None, run_herdr=herdr,
          quote: str = None, model: str = None, effort: str = None, kind: str = "claude", host: str = None,
          one_shot=None) -> dict:
    if kind not in KIND_DEFAULTS:
        raise ValueError("--kind 只能是 claude、codex、agy")
    model = model or common.setting(KIND_DEFAULTS[kind][0])
    effort = effort or common.setting(KIND_DEFAULTS[kind][1])
    name = name or default_name()
    if not NAME_RE.fullmatch(name):
        raise ValueError("--name 只能是小写字母开头的 [a-z0-9_-]，最长 32")
    args = agent_args(kind, name, model, effort)
    if not host and common.setting("SERVER_NODES"):  # the server bridge has no herdr of its own to open in
        raise ValueError(f"在服务器上开会话要加 --host（{'、'.join(common.setting('SERVER_NODES'))}）")
    if host:
        return spawn_remote(host, title, task, name, cwd, kind, args, quote, model, effort, one_shot)
    cfg = cfg or herdr_config.load()
    workspace = cfg.get("spawn_workspace_id") or cfg["allowed_workspace_ids"][0]
    cwd = str(Path(cwd or cfg.get("spawn_cwd") or common.setting("WORKDIR") or Path.home()).expanduser())
    label = f"{name} · {title}"[:60]
    created = run_herdr(cfg, "tab", "create", "--workspace", workspace, "--cwd", cwd, "--label", label, "--no-focus")
    pane = ((created.get("root_pane") or {}).get("pane_id")) or created.get("pane_id")
    if not pane:
        raise RuntimeError("tab_create_returned_no_pane")
    note = ""
    try:
        run_herdr(cfg, "agent", "start", name, "--kind", kind, "--pane", pane, "--timeout", "60000", "--",
                  *args, timeout=90)
    except RuntimeError as exc:
        if str(exc) != "agent_not_ready":
            raise
        # Started but waiting on a dialog (e.g. folder trust). Not ours to answer: the bridge posts the menu in
        # the new group, the user picks there, and the queued task waits (up to 5 min) until the session is free.
        note = ("会话启动后停在确认界面。如果是「信任这个文件夹」，桥会自动选信任（只限这次新开的会话和目录）；"
                "别的选项会贴在它的群里，请在群里选。")
    registry.upsert(name, cwd, title)
    remember_spawn(name, cwd)
    req = None
    if task:
        body = task + REMINDER.format(workdoc=HERE / "workdoc.py", name=name)
        req = ask.submit(ask.FRONTDESK, name, body, kind="frontdesk", quote=quote)
    (HERE / "sync.now").touch()
    return {"ok": True, "name": name, "pane": pane, "workspace": workspace, "cwd": cwd, "label": label,
            "request": req.name if req else None, "note": note, "model": model, "effort": effort, "kind": kind}


def spawn_remote(host, title, task, name, cwd, kind, args, quote, model, effort, one_shot=None) -> dict:
    """The same on a server host of clusters.json: the server's own herdr, opened by the remote agent (remote_agent.spawn_herdr)."""
    import remote
    import testdirs
    if host not in remote.hosts():
        raise ValueError(f"--host 只能是 {'、'.join(remote.hosts())}")
    label = f"{name} · {title}"[:60]
    # registered first, so the group the bridge makes as soon as it sees the session already carries the task name
    registry.upsert(f"{host}/{name}", f"{host}:{cwd or '~'}", title)
    res = (one_shot or testdirs.one_shot)(host, {"mode": "spawn", "kind": kind, "name": name, "cwd": cwd or "~",
                                                 "label": label, "args": args}, timeout=150)
    if not res.get("ok"):
        registry.upsert(f"{host}/{name}", doing=f"没开成（{res.get('reason') or 'unknown'}）")
        raise RuntimeError(f"remote_spawn_failed:{res.get('reason') or 'unknown'}")
    registry.upsert(f"{host}/{name}", f"{host}:{res.get('cwd')}", title)
    if res.get("cwd"):
        remember_spawn(f"{host}/{name}", res["cwd"], remote=True)  # the bridge may answer its trust question too
    req = None
    if task:
        body = task + REMOTE_REMINDER
        req = ask.submit(ask.FRONTDESK, f"{host}/{name}", body, kind="frontdesk", quote=quote, hold=True)
    (HERE / "sync.now").touch()
    return {"ok": True, "name": name, "host": host, "pane": res.get("pane"), "workspace": res.get("workspace"),
            "cwd": res.get("cwd"), "label": label, "request": req.name if req else None, "kind": kind,
            "model": model, "effort": effort, "trusted": res.get("trusted"), "note": res.get("note") or "",
            "input": "远端群默认只出不进：请用户在新群里发 /input on，任务随后自动打进去（30 分钟内有效）"}


def authorize_caller(caller=None) -> dict:
    """Sensitive dispatch command: requires a verified frontdesk or ordinary session identity (never auto-allowed on TTY)."""
    caller = caller or identity.calling_session  # looked up now, so a patched identity applies
    info = caller()
    if not isinstance(info, dict) or info.get("role") not in ("frontdesk", "session"):
        raise PermissionError("spawn_session.py 只能由活跃的 Lark 前台或已验证会话调用")
    if info.get("role") == "frontdesk" and not ask.is_frontdesk(info):
        raise PermissionError("无效的前台身份，拒绝新建会话")
    return info


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--title", required=True)
    ap.add_argument("--task", required=True)
    ap.add_argument("--name")
    ap.add_argument("--cwd")
    ap.add_argument("--quote", help="用户原话（原文），群里会先贴这一段")
    ap.add_argument("--kind", default="claude", choices=("claude", "codex", "agy"), help="会话种类，默认 claude")
    ap.add_argument("--host", help="clusters.json 里的主机标签：开在那台服务器自己的 herdr 里（默认本机）")
    ap.add_argument("--model", help="模型；默认 claude-opus-5-5 / gpt-6.2-astra / gemini-4-neon（见 config.py）")
    ap.add_argument("--effort", help="推理强度；默认 xhigh（codex 可选 low..ultra，agy 的 Neon 可选 low..xhigh）")
    a = ap.parse_args(argv)
    try:
        authorize_caller()
    except PermissionError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    if a.host and not common.setting("SERVER_NODES"):
        import server_link
        if server_link.owned_by_server(a.host):  # its groups are the server bot's: the server bridge opens it
            out = server_link.request({"kind": "spawn", "host": a.host, "agent": a.kind, "title": a.title,
                                       "task": a.task, "quote": a.quote, "name": a.name, "cwd": a.cwd,
                                       "model": a.model, "effort": a.effort})
            out["via_server"] = True
            print(json.dumps(out, ensure_ascii=False))
            return 0 if out.get("ok") else 3
    try:
        out = spawn(a.title, a.task, a.name, a.cwd, quote=a.quote, model=a.model, effort=a.effort, kind=a.kind,
                    host=a.host)
    except herdr_config.ConfigError as exc:
        print(json.dumps({"ok": False, "error": str(exc), "fallback": str(HERE / "spawn_worker.py")}))
        return 3
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc) or type(exc).__name__,
                          "fallback": str(HERE / "spawn_worker.py")}, ensure_ascii=False))
        return 3
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
