#!/usr/bin/env python3
"""Start (or continue) a background Claude Code worker for a Lark task that no existing session owns (Lark front desk,
ROUTER.md). The worker runs headless and detached; when it finishes, its final answer is sent to the user via
notify.py under the worker's name. Session ids are kept in workers.json, so `--name` again continues the same worker.

  spawn_worker.py --name w-caption-review --task "……"    (new worker, or a follow-up to an existing one)
  spawn_worker.py --list
"""
import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402
import config  # noqa: E402
from envpolicy import clean_env  # noqa: E402

REG = HERE / "workers.json"
CLAUDE = config.CLAUDE
PERM_ARGS = list(getattr(config, "CLAUDE_PERMISSION_ARGS", ["--dangerously-skip-permissions"]))
PY = sys.executable
WORKDIR = str(config.WORKDIR)  # same cwd as the bridge: --resume only finds sessions of this project dir
SYSTEM = (
    "你是用户通过 Lark 前台派出的后台 worker（会话名 {name}），独立完成任务。用户在手机上，看不到你的终端："
    "过程中如需用户拍板，用 {notify} --from {name} '<问题>' 私信问用户，然后先做不依赖这个决定的部分；"
    "你最终的回复会自动私信给用户，写给手机看：先结论、短句，细节写进文件给路径。"
    "长任务用 nohup/setsid 脱管跑。不打印任何凭据。"
)


def load():
    try:
        return json.loads(REG.read_text())
    except (OSError, ValueError):
        return {}


def worker_model_args(a) -> list:
    return common.model_args(a.model or getattr(config, "NEW_SESSION_MODEL", None),
                             a.effort or getattr(config, "NEW_SESSION_EFFORT", None))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name")
    ap.add_argument("--task")
    ap.add_argument("--model", help="模型，默认 config.NEW_SESSION_MODEL")
    ap.add_argument("--effort", help="推理强度 low/medium/high/xhigh/max，默认 config.NEW_SESSION_EFFORT")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--run", action="store_true", help=argparse.SUPPRESS)  # internal: the detached child
    a = ap.parse_args()
    reg = load()
    if a.list:
        for n, w in reg.items():
            print(n, w.get("session_id"), w.get("status"), w.get("started"), w.get("task", "")[:60])
        return
    if not a.name or not a.task:
        sys.exit("--name and --task are required")
    try:
        worker_model_args(a)
    except ValueError as exc:
        sys.exit(str(exc))
    if not a.run:  # parent: detach a child that does the work, return at once
        log = open(HERE / f"worker_{a.name}.log", "a")
        extra = (["--model", a.model] if a.model else []) + (["--effort", a.effort] if a.effort else [])
        p = subprocess.Popen([PY, __file__, "--name", a.name, "--task", a.task, "--run"] + extra, cwd=WORKDIR,
                             stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                             env=clean_env())  # never inherit the calling session's identity
        reg.setdefault(a.name, {}).update(status="running", started=time.strftime("%m-%d %H:%M"), task=a.task[:200], pid=p.pid)
        REG.write_text(json.dumps(reg, ensure_ascii=False, indent=1))
        print(f"worker {a.name} started (pid {p.pid})")
        return
    notify = str(HERE / "notify.py")
    cmd = [CLAUDE, "-p", a.task, "--output-format", "json"] + PERM_ARGS + worker_model_args(a) + [
           "--append-system-prompt", SYSTEM.format(name=a.name, notify=notify)]
    sid = (reg.get(a.name) or {}).get("session_id")
    if sid:
        cmd += ["--resume", sid]
    proc = subprocess.run(cmd, cwd=WORKDIR, capture_output=True, text=True, stdin=subprocess.DEVNULL, env=clean_env())
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        out = {"result": f"worker 异常退出（exit {proc.returncode}）：{(proc.stderr or proc.stdout)[-400:]}", "is_error": True}
    reg = load()
    w = reg.setdefault(a.name, {})
    w.update(status="done" if not out.get("is_error") else "error", finished=time.strftime("%m-%d %H:%M"))
    if out.get("session_id"):
        w["session_id"] = out["session_id"]
    REG.write_text(json.dumps(reg, ensure_ascii=False, indent=1))
    subprocess.run([PY, notify, "--from", a.name, "--dm", out.get("result") or "（没有回复内容）"], timeout=600,
                   env=clean_env())


if __name__ == "__main__":
    main()
