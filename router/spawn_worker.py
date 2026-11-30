#!/usr/bin/env python3
"""Start (or continue) a background Claude Code worker for a Lark task that no existing session owns (Lark front desk,
ROUTER.md). The worker runs headless and detached; when it finishes, its final answer is sent to the user via
notify.py over stdin under the worker's verified registered name. Session ids are kept in workers.json under a
cross-process lock, so `--name` again continues the same worker.

  printf '%s' "……" | spawn_worker.py --name w-caption-review --task -    (new worker, or a follow-up to an existing one)
  spawn_worker.py --list
"""
import argparse
import json
import os
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import ask  # noqa: E402
import common  # noqa: E402
import config  # noqa: E402
import identity  # noqa: E402
import server_frontdesk_exec as fdexec  # noqa: E402
from envpolicy import clean_env  # noqa: E402

REG = HERE / "workers.json"
CLAUDE = config.CLAUDE
PERM_ARGS = list(getattr(config, "CLAUDE_PERMISSION_ARGS", ["--dangerously-skip-permissions"]))
PY = sys.executable
WORKDIR = str(config.WORKDIR)  # same cwd as the bridge: --resume only finds sessions of this project dir
NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
RESERVED_NAMES = frozenset({"frontdesk", "lark-frontdesk"})
TASK_MAX_BYTES = 256 * 1024
SYSTEM = (
    "你是用户通过 Lark 前台派出的后台 worker（会话名 {name}），独立完成任务。用户在手机上，看不到你的终端："
    "过程中如需用户拍板，用 {notify} --from {name} 私信问用户（通过 stdin 传入内容），然后先做不依赖这个决定的部分；"
    "你最终的回复会自动私信给用户，写给手机看：先结论、短句，细节写进文件给路径。"
    "长任务用 nohup/setsid 脱管跑。不打印任何凭据。"
)


def validate_name(name: str, *, groups_path: Path = None) -> str:
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ValueError("--name 只能是小写字母开头的 [a-z0-9_-]，最长 32")
    if name in RESERVED_NAMES:
        raise ValueError(f"--name 不能使用保留名：{name}")
    groups = common.read_json(groups_path or (HERE / "groups.json"), {}).get("groups", {})
    for key, g in (groups or {}).items():
        if isinstance(g, dict) and g.get("status") != "closed":
            gname = g.get("name") or key.split("/", 1)[-1]
            if gname == name:
                raise ValueError(f"--name 与现有会话名冲突：{name}")
    return name


def _check_safe_file(path: Path) -> None:
    if path.is_symlink():
        raise RuntimeError(f"unsafe symlink: {path}")
    if path.exists():
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise RuntimeError(f"unsafe file: {path}")


def _read_registry_unlocked(path: Path = None) -> dict:
    p = Path(path or REG)
    if not p.exists() and not p.is_symlink():
        return {}
    _check_safe_file(p)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"corrupt workers registry: {exc}") from None
    if not isinstance(data, dict):
        raise RuntimeError("corrupt workers registry: not an object")
    return data


def _write_registry_unlocked(reg: dict, path: Path = None) -> None:
    p = Path(path or REG)
    _check_safe_file(p)
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + p.name + ".", dir=str(p.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def load(path: Path = None) -> dict:
    p = Path(path or REG)
    if not p.exists() and not p.is_symlink():
        return {}
    with common.file_lock(p):
        return _read_registry_unlocked(p)


def _worker_alive(entry: dict, *, host: str = None, snapshot_fn=None) -> bool:
    if not isinstance(entry, dict) or entry.get("status") not in ("running", "reporting"):
        return False
    my_host = host or socket.gethostname()
    entry_host = entry.get("host")
    if entry_host is not None:
        if not isinstance(entry_host, str) or not entry_host:
            return False
        if entry_host != my_host:
            return True  # another host's active record: treat conservatively as busy
    pid = entry.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    snap = (snapshot_fn or fdexec.process_snapshot)(pid)
    if not snap or snap.get("uid") != os.getuid():
        return False
    start = entry.get("process_start")
    if start:
        return snap.get("process_start") == start
    if entry_host is None:
        # Legacy local record without host/process_start: busy only while the local python wrapper is still alive
        comm = str(snap.get("comm") or "").lower()
        return "python" in comm
    return False


def _caller_owner_id(info: dict) -> str:
    if info.get("role") == "frontdesk":
        return "frontdesk"
    return f"session:{info.get('sessionId') or info.get('name') or info.get('pid')}"


def authorize_spawn(name: str, existing: dict = None, *, caller=None) -> dict:
    """Require a verified frontdesk or ordinary session caller; bind continuation to owner (or frontdesk)."""
    caller = caller or identity.calling_session  # looked up now, so a patched identity applies
    info = caller()
    if not isinstance(info, dict) or info.get("role") not in ("frontdesk", "session"):
        raise PermissionError("spawn_worker.py 只能由活跃的 Lark 前台或已验证会话调用")
    if info.get("role") == "frontdesk" and not ask.is_frontdesk(info):
        raise PermissionError("无效的前台身份，拒绝启动 worker")
    if isinstance(existing, dict) and existing.get("owner"):
        if info.get("role") != "frontdesk" and existing["owner"] != _caller_owner_id(info):
            raise PermissionError(f"worker {name} 归属其他调用方，拒绝续接")
    return info


def worker_model_args(a) -> list:
    return common.model_args(a.model or getattr(config, "NEW_SESSION_MODEL", None),
                             a.effort or getattr(config, "NEW_SESSION_EFFORT", None))


def _validate_task_text(text: str, max_bytes: int = TASK_MAX_BYTES) -> str:
    if not isinstance(text, str):
        raise ValueError("task_invalid")
    if "\x00" in text:
        raise ValueError("task_contains_nul")
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("task_invalid_utf8") from None
    if len(raw) > max_bytes:
        raise ValueError("task_too_large")
    if not text.strip():
        raise ValueError("task_empty")
    return text


def _read_task_stream(stream, max_bytes: int = TASK_MAX_BYTES) -> str:
    buf = getattr(stream, "buffer", None)
    data = buf.read(max_bytes + 1) if buf is not None else stream.read(max_bytes + 1)
    if buf is not None and not isinstance(data, (bytes, bytearray)):
        data = str(data or "").encode("utf-8")
    if isinstance(data, (bytes, bytearray)):
        if len(data) > max_bytes:
            raise ValueError("task_too_large")
        try:
            text = bytes(data).decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("task_invalid_utf8") from None
        return _validate_task_text(text, max_bytes=max_bytes)
    return _validate_task_text(str(data or ""), max_bytes=max_bytes)


def _create_unlinked_task_fd(task_text: str) -> int:
    """Write validated task bytes into a private 0600 temp file, unlink it immediately, and rewind to offset 0.
    Passing this fd as child stdin avoids pipe-buffer deadlocks while the detached wrapper waits on ready_fd."""
    raw = _validate_task_text(task_text).encode("utf-8")
    tmp_root = common.ensure_managed_dir(HERE / ".tmp-tasks")
    dir_flags = (os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
                 | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    dfd = os.open(str(tmp_root), dir_flags)
    fd = -1
    fname = f"task-{os.getpid()}-{uuid.uuid4().hex[:12]}"
    try:
        oflags = (os.O_RDWR | os.O_CREAT | os.O_EXCL
                  | getattr(os, "O_NOFOLLOW", 0)
                  | getattr(os, "O_CLOEXEC", 0))
        fd = os.open(fname, oflags, 0o600, dir_fd=dfd)
        try:
            os.unlink(fname, dir_fd=dfd)
        except OSError:
            os.close(fd)
            fd = -1
            raise
        os.fchmod(fd, 0o600)
        view = memoryview(raw)
        sent = 0
        while sent < len(view):
            n = os.write(fd, view[sent:])
            if n <= 0:
                raise OSError("short_write_task_file")
            sent += n
        os.lseek(fd, 0, os.SEEK_SET)
        out_fd, fd = fd, -1
        return out_fd
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        os.close(dfd)


def _open_worker_log(name: str):
    return common.open_private_append(HERE / f"worker_{name}.log")


def _verify_self_run(name: str, run_id: str, *, reg_path: Path = None, snapshot_fn=None) -> tuple:
    """Verify `--run` matches the registered wrapper's exact (host, pid, process_start, run_id)."""
    if not run_id:
        return None, None
    my_pid = os.getpid()
    my_host = socket.gethostname()
    snap = (snapshot_fn or fdexec.process_snapshot)(my_pid)
    if not snap or snap.get("uid") != os.getuid():
        return None, None
    p = Path(reg_path or REG)
    with common.file_lock(p):
        reg = _read_registry_unlocked(p)
        w = reg.get(name)
        if (not isinstance(w, dict) or w.get("run_id") != run_id or w.get("status") != "running"
                or w.get("host") != my_host or w.get("pid") != my_pid
                or w.get("process_start") != snap["process_start"]):
            return None, None
        return dict(w), snap


def _run_worker(a, *, reg_path: Path = None, claude_bin: str = None, notify_script: str = None,
                run_fn=subprocess.run, popen_fn=subprocess.Popen, task_stream=None) -> int:
    if a.ready_fd is not None:
        try:
            while os.read(a.ready_fd, 64):
                pass
        finally:
            try:
                os.close(a.ready_fd)
            except OSError:
                pass
    p = Path(reg_path or REG)
    entry, _ = _verify_self_run(a.name, a.run_id, reg_path=p)
    if entry is None:
        print(json.dumps({"ok": False, "error": "unregistered_worker_run"}, ensure_ascii=False), file=sys.stderr)
        return 2

    try:
        if task_stream is not None or not getattr(a, "task", None) or a.task == "-":
            task_text = _read_task_stream(sys.stdin if task_stream is None else task_stream)
        else:
            task_text = _validate_task_text(a.task)
    except (ValueError, OSError) as exc:
        with common.file_lock(p):
            reg = _read_registry_unlocked(p)
            w = reg.get(a.name)
            if isinstance(w, dict) and w.get("run_id") == a.run_id:
                w.update(status="error", finished=time.strftime("%m-%d %H:%M"))
                _write_registry_unlocked(reg, p)
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2

    notify = notify_script or str(HERE / "notify.py")
    sid = entry.get("session_id")
    system_text = SYSTEM.format(name=a.name, notify=notify)
    with common.private_prompt_file(system_text) as sys_file:
        cmd = [claude_bin or CLAUDE, "-p", "--output-format", "json"] + PERM_ARGS + worker_model_args(a) + [
               "--append-system-prompt-file", str(sys_file)]
        if sid:
            cmd += ["--resume", sid]
        child = popen_fn(cmd, cwd=WORKDIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                         stdin=subprocess.PIPE, env=clean_env())
        try:
            child_snap = fdexec.process_snapshot(child.pid)
            if child_snap and child_snap.get("uid") == os.getuid():
                with common.file_lock(p):
                    reg = _read_registry_unlocked(p)
                    w = reg.get(a.name)
                    if isinstance(w, dict) and w.get("run_id") == a.run_id:
                        w["child_pid"] = child.pid
                        w["child_process_start"] = child_snap["process_start"]
                        w["child_comm"] = child_snap["comm"]
                        _write_registry_unlocked(reg, p)
            stdout, stderr = child.communicate(input=task_text)
        except BaseException:
            for fn in (getattr(child, "kill", None), getattr(child, "wait", None)):
                if callable(fn):
                    try:
                        fn()
                    except Exception:
                        pass
            raise
    try:
        out = json.loads(stdout)
    except ValueError:
        raw_err = stderr if (stderr or "").strip() else (stdout or "")
        err_detail = common.redact(raw_err).strip()[-400:]
        out = {"result": f"worker 异常退出（exit {child.returncode}）：{err_detail}", "is_error": True}
    reply = str(out.get("result") or "（没有回复内容）")
    final_status = "done" if not out.get("is_error") else "error"

    # Transition to "reporting" while keeping this wrapper's identity active so notify.py accepts the final stdin report
    with common.file_lock(p):
        reg = _read_registry_unlocked(p)
        w = reg.get(a.name)
        if not isinstance(w, dict) or w.get("run_id") != a.run_id:
            return 0  # superseded by another run; do not clobber newer metadata
        w["status"] = "reporting"
        w.pop("child_pid", None)
        w.pop("child_process_start", None)
        w.pop("child_comm", None)
        if out.get("session_id"):
            w["session_id"] = out["session_id"]
        _write_registry_unlocked(reg, p)

    try:
        run_fn([PY, notify, "--from", a.name, "--dm"], input=reply, text=True, timeout=600, env=clean_env())
    finally:
        with common.file_lock(p):
            reg = _read_registry_unlocked(p)
            w = reg.get(a.name)
            if isinstance(w, dict) and w.get("run_id") == a.run_id:
                w.update(status=final_status, finished=time.strftime("%m-%d %H:%M"))
                _write_registry_unlocked(reg, p)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name")
    ap.add_argument("--task", help="任务说明；传 '-' 从标准输入读取（推荐，不出现在命令行参数中）")
    ap.add_argument("--model", help="模型，默认 config.NEW_SESSION_MODEL")
    ap.add_argument("--effort", help="推理强度 low/medium/high/xhigh/max，默认 config.NEW_SESSION_EFFORT")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--run", action="store_true", help=argparse.SUPPRESS)  # internal: the detached child
    ap.add_argument("--run-id", default="", help=argparse.SUPPRESS)
    ap.add_argument("--ready-fd", type=int, default=None, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.list:
        reg = load()
        for n, w in reg.items():
            if isinstance(w, dict):
                print(n, w.get("session_id"), w.get("status"), w.get("started"), str(w.get("task", ""))[:60])
        return 0
    if not a.name or (not a.run and not a.task):
        sys.exit("--name and --task are required")
    try:
        validate_name(a.name)
        worker_model_args(a)
    except ValueError as exc:
        sys.exit(str(exc))

    if a.run:
        return _run_worker(a)

    try:
        task_text = _read_task_stream(sys.stdin) if a.task == "-" else _validate_task_text(a.task)
    except (ValueError, OSError) as exc:
        sys.exit(str(exc))

    _check_safe_file(Path(str(REG) + ".lock"))
    run_id = uuid.uuid4().hex
    with common.file_lock(REG):
        reg = _read_registry_unlocked(REG)
        existing = reg.get(a.name)
        try:
            caller_info = authorize_spawn(a.name, existing)
        except PermissionError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
            return 2
        if _worker_alive(existing):
            print(json.dumps({"ok": False, "error": f"worker {a.name} 正在运行中"}, ensure_ascii=False), file=sys.stderr)
            return 1
        r_fd, w_fd = os.pipe()
        task_fd = -1
        log_fh = _open_worker_log(a.name)
        try:
            task_fd = _create_unlinked_task_fd(task_text)
            extra = (["--model", a.model] if a.model else []) + (["--effort", a.effort] if a.effort else [])
            p = subprocess.Popen(
                [PY, __file__, "--name", a.name, "--run", "--run-id", run_id,
                 "--ready-fd", str(r_fd)] + extra,
                cwd=WORKDIR, stdin=task_fd, stdout=log_fh, stderr=subprocess.STDOUT,
                start_new_session=True, pass_fds=(r_fd,), env=clean_env(),
            )
            os.close(r_fd)
            r_fd = -1
            os.close(task_fd)
            task_fd = -1
            snap = fdexec.process_snapshot(p.pid)
            if not snap or snap.get("uid") != os.getuid():
                p.terminate()
                raise RuntimeError("failed_to_snapshot_worker")
            entry = dict(existing) if isinstance(existing, dict) else {}
            entry.update(
                status="running",
                started=time.strftime("%m-%d %H:%M"),
                task=common.redact(task_text)[:200],
                pid=p.pid,
                host=socket.gethostname(),
                process_start=snap["process_start"],
                comm=snap["comm"],
                kind="worker",
                cwd=os.path.realpath(WORKDIR),
                run_id=run_id,
                owner=entry.get("owner") or _caller_owner_id(caller_info),
            )
            entry.pop("child_pid", None)
            entry.pop("child_process_start", None)
            entry.pop("child_comm", None)
            reg[a.name] = entry
            _write_registry_unlocked(reg, REG)
        finally:
            if r_fd >= 0:
                os.close(r_fd)
            if task_fd >= 0:
                os.close(task_fd)
            os.close(w_fd)
            log_fh.close()
    print(f"worker {a.name} started (pid {p.pid})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
