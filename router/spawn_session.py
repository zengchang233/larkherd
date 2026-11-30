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

Closed sessions (their group was dissolved after /exit or when they went missing) can be taken up again:

  spawn_session.py --history [--query "关键词 …"] [--host <host label>] [--limit N]
  spawn_session.py --resume <session id | old session name> [--title ..] [--task ..] [--quote ..] [--host ..]
                   [--model M] [--effort E]

--history (read only) lists them, newest first: name, title, group, folder, kind, session id, when it closed and a
short summary (redacted); test sessions are left out. Here: this machine's; with --host: that server host's (asked
of the server bridge when the server bot owns its groups); on the server bridge: every host's.
--resume starts that very session again (same folder, same session id, same name and start flags; --model / --effort
override them for this start only) in a new herdr tab, so the bridge makes it a new group, and queues --task there.
It refuses rather than open a new session in its place: no such closed record, a test session, the folder or the
session's own transcript gone, a group still open on it, or any process already holding that session id.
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
    env = clean_env(extra={"HERDR_SESSION": cfg["session"]})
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
    pane, note = _open_tab(cfg, run_herdr, workspace, cwd, label, name, kind, args)
    registry.upsert(name, cwd, title)
    remember_spawn(name, cwd)
    req = None
    if task:
        body = task + REMINDER.format(workdoc=HERE / "workdoc.py", name=name)
        req = ask.submit(ask.FRONTDESK, name, body, kind="frontdesk", quote=quote)
    (HERE / "sync.now").touch()
    return {"ok": True, "name": name, "pane": pane, "workspace": workspace, "cwd": cwd, "label": label,
            "request": req.name if req else None, "note": note, "model": model, "effort": effort, "kind": kind}


def _open_tab(cfg, run_herdr, workspace, cwd, label, name, kind, args):
    """A new tab in herdr's spawn workspace with `<kind> <args>` started in it -> (pane, note)."""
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
    return pane, note


def _flag(args, names):
    """The value after the first of these flags (or in -c model_reasoning_effort=…), None if absent."""
    for i, a in enumerate(args[:-1]):
        if a in names:
            return args[i + 1]
        if "effort" in names and a == "-c" and args[i + 1].startswith("model_reasoning_effort="):
            return args[i + 1].split("=", 1)[1].strip('"')
    for a in args:
        flag, eq, val = a.partition("=")
        if eq and flag in names:
            return val
    return None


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


# ------------------------------------------------------------------ closed sessions: --history and --resume
HISTORY_LIMIT = 20
SUMMARY_CAP = 160
_TEST_SHAPE = re.compile(r"(?:^|/)tmp/lark-bridge-tests-\d+(?:/|$)")
REMOTE_REASONS = {"no_history": "服务器上找不到这个会话的记录文件，不能按原会话恢复",
                  "session_held": "服务器上还有进程在用这个会话号（不能两处同时写）",
                  "no_such_folder": "服务器上的原目录不在了", "bad_request": "请求没通过服务器端的参数检查"}


class ResumeRefused(ValueError):
    """--resume or --history could not be done as asked; nothing was started in its place."""


def load_groups(path=None) -> dict:
    data = common.read_json(Path(path or HERE / "groups.json"), {}) or {}
    found = data.get("groups") if isinstance(data, dict) else None
    return {k: g for k, g in (found or {}).items() if isinstance(k, str) and isinstance(g, dict)}


def host_of(key: str, g: dict) -> str:
    """The host label of a server session's record; "" for a session of this machine."""
    return str(g.get("workspace_id") or key.split("/", 1)[0]) if g.get("remote") else ""


def test_shaped(cwd) -> bool:
    """A test folder (/tmp/lark-bridge-tests-<uid>/…), here or on a host, even once it is gone."""
    return bool(_TEST_SHAPE.search(str(cwd or "")))


def _server_side(server=None) -> bool:
    return bool(common.setting("SERVER_NODES")) if server is None else bool(server)


def _in_scope(key, g, host=None, server=None) -> bool:
    """host given: that host's sessions; else this machine's (the server bridge has none: every host's)."""
    h = host_of(key, g)
    return h == host if host else bool(h) == _server_side(server)


def _live_sids(groups) -> set:
    return {g.get("session_id") for g in groups.values() if g.get("status") != "closed" and g.get("session_id")}


def closed_sessions(groups, host=None, server=None) -> dict:
    """{session id: (key, record)} of the closed sessions in scope that could be taken up again (the latest record
    of each id; none whose id an open group still has; no test sessions)."""
    live, best = _live_sids(groups), {}
    for key, g in groups.items():
        sid, cwd = g.get("session_id"), g.get("cwd")
        if (g.get("status") != "closed" or not isinstance(sid, str) or not remote_agent._SID.fullmatch(sid)
                or not cwd or sid in live or not _in_scope(key, g, host, server) or test_shaped(cwd)):
            continue
        if sid not in best or int(best[sid][1].get("closed") or 0) < int(g.get("closed") or 0):
            best[sid] = (key, g)
    return best


def _workdoc(g) -> dict:
    name = str(g.get("name") or "")
    if not name or g.get("remote"):  # server sessions keep no work doc on this side
        return {}
    doc = common.read_json(HERE / "workdocs" / (re.sub(r"[^\w.-]", "_", name) + ".json"), {})
    return doc if isinstance(doc, dict) else {}


def _title(g, doc, registry_path=None) -> str:
    line = registry.find(str(g.get("name") or ""), str(g.get("workspace_id") or ""), registry_path) or {}
    title = registry.task_of(line.get("doing") or "") or str(doc.get("title") or "")
    if not title and " · " in str(g.get("group_name") or ""):
        title = str(g["group_name"]).split(" · ", 1)[1]
    return title


def history_row(key, g, registry_path=None) -> dict:
    h, doc = host_of(key, g), _workdoc(g)
    summary = "；".join(s for s in (str(doc.get("goal") or "").strip(), str(doc.get("summary") or "").strip()) if s)
    if not summary and g.get("last_reply"):
        summary = " ".join(str(g["last_reply"]).split())
    closed = int(g.get("closed") or 0)
    sid = g["session_id"]
    return {"name": g.get("name"), "host": h or None, "kind": g.get("kind") or "claude",
            "title": common.redact(_title(g, doc, registry_path))[:60],
            "group": common.redact(str(g.get("group_name") or ""))[:60],
            "cwd": common.redact(str(g.get("cwd") or "")), "session_id": sid,
            "closed": closed, "closed_at": time.strftime("%m-%d %H:%M", time.localtime(closed)) if closed else "",
            "summary": common.redact(summary)[:SUMMARY_CAP],
            "resume": f"spawn_session.py --resume {sid}" + (f" --host {h}" if h else "")}


def history(host=None, query=None, limit=HISTORY_LIMIT, groups_path=None, registry_path=None, server=None) -> list:
    """Closed sessions that can be taken up again, newest first (read only). query: words that must all appear
    (name, title, group, folder, summary, session id; case does not matter)."""
    rows = [history_row(k, g, registry_path) for k, g in
            closed_sessions(load_groups(groups_path), host, server).values()]
    terms = [t.lower() for t in str(query or "").split()]
    if terms:
        fields = ("name", "host", "kind", "title", "group", "cwd", "session_id", "summary")
        rows = [r for r in rows if all(t in " ".join(str(r.get(f) or "") for f in fields).lower() for t in terms)]
    rows.sort(key=lambda r: -r["closed"])
    return rows[:max(1, min(int(limit or HISTORY_LIMIT), 100))]


def find_closed(ref, groups, host=None, server=None):
    """(key, record) of the closed session `ref` names: its session id, or its old name when only one closed
    session in scope had it. ResumeRefused otherwise, saying why."""
    ref = str(ref or "").strip()
    if not ref:
        raise ResumeRefused("--resume 要给会话号或旧会话名（先用 --history 查）")
    bare = ref.split("/", 1)[1] if host and ref.startswith(host + "/") else ref
    scoped = {k: g for k, g in groups.items() if _in_scope(k, g, host, server)}
    if any(g.get("status") != "closed" and (g.get("session_id") == ref or g.get("name") == bare or k == ref)
           for k, g in scoped.items()):
        raise ResumeRefused(f"{ref} 现在还开着（有群），直接在它的群里接着聊，不用恢复")
    if any(g.get("session_id") == ref and g.get("status") != "closed" for g in groups.values()):
        raise ResumeRefused(f"会话号 {ref} 现在有开着的群，不能再开一份")
    closed = closed_sessions(groups, host, server)
    if ref in closed:
        return closed[ref]
    hits = [(k, g) for k, g in closed.values() if g.get("name") == bare or k == ref]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise ResumeRefused(f"叫 {bare} 的旧会话有 {len(hits)} 个，请改用会话号："
                            + "、".join(g["session_id"] for _, g in hits))
    if any(test_shaped(g.get("cwd")) and (g.get("session_id") == ref or g.get("name") == bare)
           for g in scoped.values()):
        raise ResumeRefused(f"{ref} 是测试会话，测试会话不恢复")
    raise ResumeRefused(f"没找到可恢复的旧会话 {ref}（要有关闭记录，不含测试会话）；先用 spawn_session.py --history 查")


def _check_override(kind, model, effort):
    """--model / --effort for a resumed session -> the model id to start it with (ValueError if not valid)."""
    if kind == "claude":
        resolved = remote_agent.resolve_model(model) if model else None
        if model and not resolved:
            raise ResumeRefused(f"模型名不对：{model!r}")
        try:
            common.model_args(resolved, effort)
        except ValueError as exc:
            raise ResumeRefused(str(exc)) from None
        return resolved
    try:
        remote_agent.kind_start_args(kind, model, effort)  # the same checks a new codex / agy session gets
    except ValueError:
        raise ResumeRefused(f"{kind} 不支持这个模型或推理强度：{model or '默认'} / {effort or '默认'}") from None
    return model


def resume_argv(g, name, sid, model=None, effort=None):
    """(args, start flags not carried over): strictly validated start flags plus the engine's resume flag;
    never clears start_argv or silently escalates to bypass when provenance is missing or restricted."""
    import groups as gm
    kind = g.get("kind") or "claude"
    args, reasons = gm.resume_args(g, sid, model, effort)
    if args is None:
        why = ", ".join(reasons) if reasons else "missing_permission_provenance"
        manual = gm._manual_resume_command(kind, str(g.get("cwd") or ""), sid)
        raise ResumeRefused(
            f"为避免改变原权限或限制设置，拒绝自动恢复（{why}）。请手动在终端接回并按需补回原权限参数：{manual}"
        )
    if kind == "claude" and "-n" not in args and "--name" not in args:
        args = ["-n", name] + args
    return args, []


def local_transcript(kind, cwd, sid, home=None):
    """The session's own record on this machine (what claude --resume / codex resume / agy --conversation read)."""
    if kind == "claude":
        import transcript
        path = transcript.transcript_path(cwd, sid, transcript.PROJECTS)
    else:
        path = remote_agent.kind_transcript(kind, str(home or Path.home()), sid)
    return str(path) if path and os.path.isfile(path) and os.path.getsize(path) > 0 else None


def _own_pids() -> set:
    """This process and its parents: their command lines name the session id only to ask for it."""
    pids, pid = set(), os.getpid()
    while pid and pid > 1 and pid not in pids and len(pids) < 64:
        pids.add(pid)
        pid = identity.parent_of(pid)
    return pids


def held_here(kind, sid) -> bool:
    """Some process on this machine already runs this session (never two writers); True when it cannot be told."""
    import groups as gm
    try:
        if kind in ("codex", "agy") and remote_agent.session_held(kind, sid, str(Path.home())):
            return True
        return gm.session_running(sid, skip_pids=_own_pids())
    except Exception:
        return True


def resume(ref, title=None, task=None, quote=None, model=None, effort=None, host=None, cfg=None, run_herdr=herdr,
           one_shot=None, groups_path=None, held=None, server=None) -> dict:
    """Take a closed session up again under its own session id, in its own folder (see the module doc)."""
    if not host and _server_side(server):
        raise ResumeRefused(f"在服务器上恢复会话要加 --host（{'、'.join(common.setting('SERVER_NODES') or [])}）")
    with common.file_lock(HERE / "resume"):  # one resume at a time: the checks and the start belong together
        groups = load_groups(groups_path)
        key, g = find_closed(ref, groups, host, server)
        sid, kind, name, cwd = g["session_id"], g.get("kind") or "claude", str(g.get("name") or ""), str(g["cwd"])
        if kind not in KIND_DEFAULTS:
            raise ResumeRefused(f"不认识的会话种类 {kind}")
        if not NAME_RE.fullmatch(name):
            raise ResumeRefused(f"旧会话名 {name!r} 不合规，不能按原名恢复")
        if any(k != key and v.get("status") != "closed" and v.get("name") == name and _in_scope(k, v, host, server)
               for k, v in groups.items()):
            raise ResumeRefused(f"会话名 {name} 现在被另一个开着的会话占用，不能同名恢复")
        model = _check_override(kind, model, effort)
        old = registry.find(name if not host else f"{host}/{name}", "" if host else str(g.get("workspace_id") or ""))
        title = title or _title(g, _workdoc(g)) or name
        if host:
            return _resume_remote(host, key, g, title, task, quote, model, effort, old, one_shot)
        if not os.path.isdir(cwd):
            raise ResumeRefused(f"原目录 {cwd} 不在了，不能按原会话恢复")
        if not local_transcript(kind, cwd, sid):
            raise ResumeRefused(f"找不到这个会话的记录文件（{kind}，{sid}），不能按原会话恢复")
        if (held or held_here)(kind, sid):
            raise ResumeRefused(f"已经有进程在用会话号 {sid}（不能两处同时写），没有恢复")
        args, dropped = resume_argv(g, name, sid, model, effort)
        cfg = cfg or herdr_config.load()
        allowed = list(cfg.get("allowed_workspace_ids") or [])
        workspace = g.get("workspace_id") if g.get("workspace_id") in allowed else (
            cfg.get("spawn_workspace_id") or allowed[0])
        label = f"{name} · {title}"[:60]
        registry.upsert(name, cwd, title)  # before the start: the group the bridge makes carries this title
        try:
            pane, note = _open_tab(cfg, run_herdr, workspace, cwd, label, name, kind, args)
        except Exception:
            registry.upsert(name, cwd, (old or {}).get("doing") or registry.exit_doing("", True))
            raise
    remember_spawn(name, cwd)
    req = None
    if task:
        req = ask.submit(ask.FRONTDESK, name, task + REMINDER.format(workdoc=HERE / "workdoc.py", name=name),
                         kind="frontdesk", quote=quote)
    (HERE / "sync.now").touch()
    return {"ok": True, "resumed": True, "name": name, "session_id": sid, "kind": kind, "cwd": cwd, "pane": pane,
            "workspace": workspace, "label": label, "request": req.name if req else None, "note": note,
            "closed_at": history_row(key, g)["closed_at"], "dropped": dropped,
            "model": _flag(args, ("--model", "-m")), "effort": _flag(args, ("--effort", "effort"))}


_REMOTE_BYPASS_ARGS = {
    "claude": ["--dangerously-skip-permissions"],
    "codex": list(remote_agent.KIND_BYPASS["codex"]),
    "agy": list(remote_agent.KIND_BYPASS["agy"]),
}


def _remote_resume_policy(g, kind: str, sid: str):
    """Determine whether remote --resume may include bypass flags without ever silently escalating.
    When start_argv / permission_provenance / start_argv_refused is recorded, enforce the exact same
    sanitization and provenance checks as groups.resume_args; when unrecorded on a remote record,
    resume without bypass and disclose that in `dropped`."""
    import groups as gm
    has_record = any(k in g for k in ("start_argv", "permission_provenance", "start_argv_refused"))
    if not has_record:
        return False, ["原权限参数未记录（为避免静默提权，本次未带跳过权限参数）"]
    manual = gm._manual_resume_command(kind, str(g.get("cwd") or ""), sid)
    raw_argv = g.get("start_argv")
    if not raw_argv:
        why = str(g.get("start_argv_refused") or "missing_permission_provenance")
        raise ResumeRefused(
            f"为避免改变原权限或限制设置，拒绝自动恢复（{why}）。请手动在终端接回并按需补回原权限参数：{manual}"
        )
    _, perm_info, refusal = gm.sanitize_start_argv(kind, raw_argv)
    if refusal:
        raise ResumeRefused(
            f"为避免改变原权限或限制设置，拒绝自动恢复（{refusal}）。请手动在终端接回并按需补回原权限参数：{manual}"
        )
    prov = g.get("permission_provenance")
    if prov is not None:
        if not gm._provenance_matches(prov, kind, perm_info, sid=sid):
            raise ResumeRefused(
                f"为避免改变原权限或限制设置，拒绝自动恢复（conflicting_permission_provenance）。"
                f"请手动在终端接回并按需补回原权限参数：{manual}"
            )
    elif not perm_info["explicit"]:
        raise ResumeRefused(
            f"为避免改变原权限或限制设置，拒绝自动恢复（missing_permission_provenance）。"
            f"请手动在终端接回并按需补回原权限参数：{manual}"
        )
    perm_args = list(perm_info["perm_args"])
    if perm_args == _REMOTE_BYPASS_ARGS[kind]:
        return True, []
    if not perm_args:
        return False, []
    raise ResumeRefused(
        f"为避免丢失原权限或限制模式（{' '.join(perm_args)}），拒绝自动恢复。"
        f"请手动在终端接回并按需补回原权限参数：{manual}"
    )


def _remote_resume_args(kind: str, name: str, model: str, effort: str, *, bypass: bool) -> list:
    if kind == "claude":
        perm = list(_REMOTE_BYPASS_ARGS["claude"]) if bypass else []
        args = ["-n", name] + perm + common.model_args(model, effort)
    elif kind == "codex":
        perm = list(_REMOTE_BYPASS_ARGS["codex"]) if bypass else []
        args = perm + remote_agent.kind_effort_args("codex", model, effort) + list(remote_agent.CODEX_QUIET)
    else:
        perm = list(_REMOTE_BYPASS_ARGS["agy"]) if bypass else []
        args = perm + remote_agent.kind_effort_args("agy", model, effort)
    ok, canonical, why = remote_agent.validate_spawn_args(kind, name, args)
    if not ok:
        raise ValueError(f"不支持的会话启动参数配置（{why}）")
    return canonical


def _resume_remote(host, key, g, title, task, quote, model, effort, old, one_shot=None) -> dict:
    """The same on a server host: its agent checks the session's record and that nothing holds the id there."""
    import remote
    import testdirs
    if host not in remote.hosts():
        raise ResumeRefused(f"--host 只能是 {'、'.join(remote.hosts())}")
    sid, kind, name, cwd = g["session_id"], g.get("kind") or "claude", g["name"], str(g["cwd"])
    bypass, dropped = _remote_resume_policy(g, kind, sid)
    if bypass and common.setting("SERVER_NODES"):
        # No-epoch server relay refuses bypass flags on resumed sessions: safely downgrade to default approval mode.
        bypass = False
        dropped.append("服务器中转不带跳过权限参数（请在终端或群里确认操作）")
    m = model or g.get("model_seen") or common.setting(KIND_DEFAULTS[kind][0])
    e = effort or g.get("effort_seen") or common.setting(KIND_DEFAULTS[kind][1])
    try:
        args = _remote_resume_args(kind, name, m, e, bypass=bypass)
    except ValueError:
        if model or effort:
            raise
        dropped.append(f"上次的模型 {m} / {e}")
        m, e = common.setting(KIND_DEFAULTS[kind][0]), common.setting(KIND_DEFAULTS[kind][1])
        args = _remote_resume_args(kind, name, m, e, bypass=bypass)
    label = f"{name} · {title}"[:60]
    full = f"{host}/{name}"
    registry.upsert(full, f"{host}:{cwd}", title)
    res = (one_shot or testdirs.one_shot)(host, {"mode": "spawn", "kind": kind, "name": name, "cwd": cwd,
                                                 "label": label, "args": args, "resume": sid}, timeout=150)
    if not res.get("ok") or res.get("resumed") != sid:
        registry.upsert(full, f"{host}:{cwd}", (old or {}).get("doing") or registry.exit_doing("", True))
        why = str(res.get("reason") or ("not_confirmed" if res.get("ok") else "unknown"))
        raise ResumeRefused(f"{REMOTE_REASONS.get(why, '服务器上没恢复成')}（{why}）")
    remember_spawn(full, res.get("cwd") or cwd, remote=True)
    req = None
    if task:
        req = ask.submit(ask.FRONTDESK, full, task + REMOTE_REMINDER, kind="frontdesk", quote=quote, hold=True)
    (HERE / "sync.now").touch()
    return {"ok": True, "resumed": True, "name": name, "host": host, "session_id": sid, "kind": kind,
            "cwd": res.get("cwd") or cwd, "pane": res.get("pane"), "label": label,
            "request": req.name if req else None, "closed_at": history_row(key, g)["closed_at"], "model": m,
            "effort": e, "dropped": dropped, "note": res.get("note") or "",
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


def _forward(req) -> dict:
    """A request about a host whose groups the server bot owns: the server bridge does it (server_link)."""
    import server_link
    out = server_link.request(req)
    out["via_server"] = True
    return out


def _owned_by_server(host) -> bool:
    if not host or common.setting("SERVER_NODES"):
        return False
    import server_link
    return server_link.owned_by_server(host)


STDIN_JSON_MAX_BYTES = 256 * 1024


def _read_stdin_json(stream=None) -> dict:
    src = sys.stdin if stream is None else stream
    buf = getattr(src, "buffer", None)
    if buf is not None:
        raw = buf.read(STDIN_JSON_MAX_BYTES + 1)
        if len(raw) > STDIN_JSON_MAX_BYTES:
            raise ValueError("stdin_json_too_large")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("stdin_json_invalid_utf8") from None
    else:
        text = src.read(STDIN_JSON_MAX_BYTES + 1)
        if len(text.encode("utf-8")) > STDIN_JSON_MAX_BYTES:
            raise ValueError("stdin_json_too_large")
    try:
        obj = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("stdin_json_invalid") from None
    if not isinstance(obj, dict):
        raise ValueError("stdin_json_not_object")
    return obj


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--title")
    ap.add_argument("--task")
    ap.add_argument("--name")
    ap.add_argument("--cwd")
    ap.add_argument("--quote", help="用户原话（原文），群里会先贴这一段")
    ap.add_argument("--kind", choices=("claude", "codex", "agy"), help="会话种类，默认 claude（--resume 时按原会话）")
    ap.add_argument("--host", help="clusters.json 里的主机标签：开在那台服务器自己的 herdr 里（默认本机）")
    ap.add_argument("--model", help="模型；默认 claude-opus-5-5 / gpt-6.2-astra / gemini-4-neon（见 config.py）")
    ap.add_argument("--effort", help="推理强度；默认 xhigh（codex 可选 low..ultra，agy 的 Neon 可选 low..xhigh）")
    ap.add_argument("--resume", metavar="会话号或旧会话名", help="按原会话号恢复一个已关闭的会话（新群）")
    ap.add_argument("--history", action="store_true", help="列出可恢复的已关闭会话（只读）")
    ap.add_argument("--query", help="--history 的关键词（空格隔开，都要出现）")
    ap.add_argument("--limit", type=int, default=HISTORY_LIMIT, help="--history 最多列几条")
    ap.add_argument("--stdin-json", action="store_true", help="从标准输入读取 JSON 参数对象（不把任务文本放在命令行参数中）")
    a = ap.parse_args(argv)
    if a.stdin_json:
        if a.history:
            ap.error("--history 只查不开，不和 --stdin-json 一起用")
        try:
            data = _read_stdin_json()
        except ValueError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
            return 2
        allowed_fields = {"title", "task", "name", "cwd", "quote", "kind", "host", "model", "effort", "resume"}
        if not set(data.keys()).issubset(allowed_fields):
            print(json.dumps({"ok": False, "error": "stdin_json_unknown_fields"}, ensure_ascii=False))
            return 2
        for field in allowed_fields:
            if field in data and data[field] is not None:
                val = data[field]
                if not isinstance(val, str):
                    print(json.dumps({"ok": False, "error": f"stdin_json_bad_{field}"}, ensure_ascii=False))
                    return 2
                setattr(a, field, val)
        if a.kind is not None and a.kind not in ("claude", "codex", "agy"):
            print(json.dumps({"ok": False, "error": "stdin_json_bad_kind"}, ensure_ascii=False))
            return 2
    if a.history and (a.resume or a.task or a.title):
        ap.error("--history 只查不开，不和 --resume / --task / --title 一起用")
    if a.resume and (a.name or a.cwd or a.kind):
        ap.error("--resume 沿用原会话的名字、目录和种类，不能再给 --name / --cwd / --kind")
    if not a.history and not a.resume and (a.title is None or a.task is None):
        ap.error("新开会话要给 --title 和 --task（或用 --stdin-json）")
    try:
        authorize_caller()
    except PermissionError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 2
    if a.history:
        if _owned_by_server(a.host):
            out = _forward({"kind": "history", "host": a.host, "query": a.query, "limit": a.limit})
        else:
            out = {"ok": True, "sessions": history(a.host, a.query, a.limit)}
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out.get("ok") else 3
    if a.resume:
        if _owned_by_server(a.host):
            out = _forward({"kind": "resume", "host": a.host, "resume": a.resume, "title": a.title,
                            "task": a.task, "quote": a.quote, "model": a.model, "effort": a.effort})
            print(json.dumps(out, ensure_ascii=False))
            return 0 if out.get("ok") else 4
        try:
            out = resume(a.resume, a.title, a.task, a.quote, a.model, a.effort, a.host)
        except (herdr_config.ConfigError, RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
            # never a fallback: a new session in its place would only look like the old one
            print(json.dumps({"ok": False, "resumed": False, "error": common.redact(str(exc) or type(exc).__name__)},
                             ensure_ascii=False))
            return 4
        print(json.dumps(out, ensure_ascii=False))
        return 0
    kind = a.kind or "claude"
    if _owned_by_server(a.host):  # its groups are the server bot's: the server bridge opens it
        out = _forward({"kind": "spawn", "host": a.host, "agent": kind, "title": a.title, "task": a.task,
                        "quote": a.quote, "name": a.name, "cwd": a.cwd, "model": a.model, "effort": a.effort})
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out.get("ok") else 3
    try:
        out = spawn(a.title, a.task, a.name, a.cwd, quote=a.quote, model=a.model, effort=a.effort, kind=kind,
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
