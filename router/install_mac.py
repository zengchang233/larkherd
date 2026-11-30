"""Install the bridge on this Mac: `python3 install.py --platform mac`. No server is needed for it.

 1. checks (tools/preflight.py): python3, herdr, lark-cli; nothing is downloaded.
 2. router/config.py filled in (copied from the template when missing, then you fill it in and run this again),
    herdr.local.json present, and lark-cli's profile for APP_ID initialised. Making that profile (lark-cli config
    init, which takes the App Secret) and finding USER_OPEN_ID stay manual: this only checks and says the command.
 3. the Python the LaunchAgent runs: $BRIDGE_PYTHON; else the one the installed LaunchAgent already runs (so running
    this again never changes it and restarts the bridge); else <repo>/.venv/bin/python, made here with
    `python3 -m venv --without-pip .venv` when missing (the bridge uses the standard library only).
 4. start at login: autostart.py install (two LaunchAgents; one that is loaded and unchanged is left alone, so a
    running bridge or herdr is not restarted by running this again).

With --server <cluster> --app-id <server bot> it also sets up that cluster's server bridge from this Mac, as before:
server_bot_setup.py (the second bot's App Secret, pasted in this Terminal; skipped with --skip-bot-setup), then
server_deploy.py push and keepalive. Those three commands still work on their own.
"""
import ast
import json
import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools"))


def _py(script: str, *args) -> list:
    return [sys.executable, str(HERE / script), *args]


def gaps(root: Path = ROOT) -> list:
    """What must be done by hand before the bridge can run: config.py (preflight's reading, which never executes it),
    herdr.local.json, and lark-cli's profile for APP_ID (read from lark-cli's config.json: names and app ids only)."""
    import preflight
    cfg = root / "router" / "config.py"
    out = [f"router/config.py：{g}" for g in preflight.configuration_gaps(cfg)]
    if not (root / "herdr.local.json").is_file():
        out.append("herdr.local.json（从 herdr.example.json 复制，写上桥专用的 session 和 allowed_workspace_ids）")
    if not out:
        why = profile_gap(preflight.literal_settings(cfg))
        if why:
            out.append(why)
    return out


def profile_gap(values: dict) -> str:
    """"" when lark-cli has the profile LARK_PROFILE for APP_ID, else what to run (the App Secret goes on stdin)."""
    name, app, folder = values.get("LARK_PROFILE"), values.get("APP_ID"), values.get("LARK_CONFIG_DIR")
    brand = values.get("LARK_BRAND") or "lark"
    try:
        apps = json.loads((Path(str(folder)).expanduser() / "config.json").read_text()).get("apps") or []
    except (OSError, ValueError, AttributeError, TypeError):
        apps = []
    if any(isinstance(a, dict) and a.get("name") == name and a.get("appId") == app for a in apps):
        return ""
    return (f"lark-cli 的 profile {name} 还没初始化（要粘贴 App Secret，install 不代做）：\n  "
            f"LARKSUITE_CLI_CONFIG_DIR={folder} lark-cli config init --app-id {app} --app-secret-stdin "
            f"--brand {brand} --name {name}")


def installed_python() -> str:
    """ProgramArguments[0] of the bridge's installed LaunchAgent, "" when there is none."""
    import autostart
    try:
        with open(autostart.AGENTS / f"{autostart.BRIDGE_LABEL}.plist", "rb") as f:
            return str((plistlib.load(f).get("ProgramArguments") or [""])[0] or "")
    except (OSError, ValueError, plistlib.InvalidFileException, AttributeError, IndexError, TypeError):
        return ""


def bridge_python(root: Path = ROOT, env: dict = None) -> tuple:
    """(path, source): the Python autostart.py writes into the bridge's LaunchAgent. source "env" ($BRIDGE_PYTHON),
    "plist" (the installed LaunchAgent's, still usable) or "" (<repo>/.venv/bin/python)."""
    env = os.environ if env is None else env
    if env.get("BRIDGE_PYTHON"):
        return env["BRIDGE_PYTHON"], "env"
    venv = str(root / ".venv" / "bin" / "python")
    have = installed_python()
    if have and have != venv and os.access(have, os.X_OK):
        return have, "plist"
    return venv, ""


def ensure_python(root: Path, run: Callable, dry_run: bool = False, env: dict = None) -> dict:
    path, source = bridge_python(root, env)
    if os.access(path, os.X_OK):
        return {"ok": True, "path": path, "source": source}
    if source == "env":
        return {"ok": False, "reason": f"BRIDGE_PYTHON={path} 不存在或不能执行"}
    argv = [sys.executable, "-m", "venv", "--without-pip", str(root / ".venv")]
    if dry_run:
        return {"ok": True, "path": path, "would": " ".join(argv)}
    res = run(argv, capture_output=True, text=True, timeout=300)
    if res.returncode != 0 or not os.access(path, os.X_OK):
        return {"ok": False, "reason": f"建 .venv 失败（exit {res.returncode}）：{_short(res.stderr)}"}
    return {"ok": True, "path": path, "made": True}


def server_cluster(name: str) -> dict:
    """The server bridge's own (local) cluster, if `name` is it; the Mac can set up only that one."""
    import clusters
    try:
        data = clusters.load()
    except ValueError as exc:
        return {"ok": False, "reason": f"router/clusters.json 用不了（{exc}）"}
    c = data.get(name)
    if not c or (c.get("reach") or {}).get("server") != "local":
        local = [n for n, x in data.items() if (x.get("reach") or {}).get("server") == "local"]
        return {"ok": False, "reason": f"{name} 不是 clusters.json 里服务器桥自己的集群（reach.server: local）"
                                       + (f"，那个是 {local[0]}" if local else "")}
    return {"ok": True, "nodes": sorted(c["hosts"])}


def autostart_result(res) -> tuple:
    """(ok, line) from `autostart.py install`, which exits 0 even when launchctl bootstrap failed: read its JSON."""
    try:
        value = json.loads(res.stdout or "")
    except ValueError:
        value = None
    agents = {k: v for k, v in value.items() if isinstance(v, dict)} if isinstance(value, dict) else {}
    if res.returncode != 0 or not agents:
        return False, _short(res.stderr or res.stdout) or f"：exit {res.returncode}"
    bad = [f"{k.rsplit('.', 1)[-1]} 没起来（{v.get('error') or 'launchctl bootstrap 失败'}）" for k, v in agents.items()
           if not v.get("skipped") and not v.get("bootstrap")]
    if bad:
        return False, "：" + "；".join(bad)
    return True, "：" + "；".join(f"{k.rsplit('.', 1)[-1]} {'已在跑，没动' if v.get('skipped') else '已装好'}"
                                 for k, v in agents.items())


_MANIFEST_CONFIG_KEYS = ("CLAUDE", "AGY", "WORKDIR")


def _is_path_ctor(func) -> bool:
    return (
        (isinstance(func, ast.Name) and func.id == "Path")
        or (isinstance(func, ast.Attribute) and func.attr == "Path"
            and isinstance(func.value, ast.Name) and func.value.id == "pathlib")
    )


def _eval_path_ast(node, *, home: Path):
    """Restricted static AST path evaluator for Mac manifest settings (never executes config.py).
    Supports string literals, `~/`, `Path(...)`, `str(expr)`, `Path.home()`, `/` joins, and
    `.expanduser()`, always expanding home against the supplied target `home`.
    Returns `(ok, value_str, is_path_expr)`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return True, node.value, False

    if isinstance(node, ast.Call):
        if node.keywords:
            return False, None, False
        if isinstance(node.func, ast.Name) and node.func.id == "str" and len(node.args) == 1:
            ok, val, _ = _eval_path_ast(node.args[0], home=home)
            return (True, val, False) if ok else (False, None, False)
        if (not node.args and isinstance(node.func, ast.Attribute)
                and node.func.attr == "home" and _is_path_ctor(node.func.value)):
            return True, str(Path(home)), True
        if node.args and _is_path_ctor(node.func):
            parts = []
            for arg in node.args:
                ok, val, _ = _eval_path_ast(arg, home=home)
                if not ok or not isinstance(val, str) or not val:
                    return False, None, False
                parts.append(val)
            acc = parts[0]
            for seg in parts[1:]:
                if seg.startswith("/"):
                    acc = seg
                elif acc == "~" or acc.startswith("~/"):
                    acc = acc.rstrip("/") + "/" + seg.lstrip("/")
                else:
                    acc = str(Path(acc) / seg)
            return True, acc, True
        if not node.args and isinstance(node.func, ast.Attribute) and node.func.attr == "expanduser":
            ok, val, is_p = _eval_path_ast(node.func.value, home=home)
            if not ok or not is_p or not isinstance(val, str):
                return False, None, False
            if val == "~":
                return True, str(Path(home)), True
            if val.startswith("~/"):
                return True, str(Path(home) / val[2:]), True
            return True, val, True
        return False, None, False

    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        ok_l, val_l, is_p_l = _eval_path_ast(node.left, home=home)
        ok_r, val_r, _ = _eval_path_ast(node.right, home=home)
        if not ok_l or not is_p_l or not ok_r or not val_l or not val_r:
            return False, None, False
        if val_r.startswith("/"):
            joined = val_r
        elif val_l == "~" or val_l.startswith("~/"):
            joined = val_l.rstrip("/") + "/" + val_r.lstrip("/")
        else:
            joined = str(Path(val_l) / val_r)
        return True, joined, True

    return False, None, False


def _mark_nested_stores(node, seen: dict) -> None:
    """Mark any module-level conditional/dynamic assignment to manifest keys as unverifiable."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return
    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and node.id in _MANIFEST_CONFIG_KEYS:
        seen[node.id] = ("unverifiable", None, False)
    for child in ast.iter_child_nodes(node):
        _mark_nested_stores(child, seen)


def _parse_manifest_path_settings(cfg_path: Path, *, home: Path) -> dict:
    """Parse explicit CLAUDE/AGY/WORKDIR assignments from `cfg_path` without executing it.
    Returns `{key: ('ok', value_str, is_path_expr) | ('unverifiable', None, False)}` for explicitly assigned keys."""
    tree = ast.parse(Path(cfg_path).read_text(encoding="utf-8"))
    seen = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            matched = [t.id for t in stmt.targets if isinstance(t, ast.Name) and t.id in _MANIFEST_CONFIG_KEYS]
            if matched:
                ok, val, is_p = _eval_path_ast(stmt.value, home=home)
                entry = ("ok", val, is_p) if ok else ("unverifiable", None, False)
                for key in matched:
                    seen[key] = entry
            for t in stmt.targets:
                if not isinstance(t, ast.Name):
                    _mark_nested_stores(t, seen)
        elif isinstance(stmt, ast.AnnAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id in _MANIFEST_CONFIG_KEYS:
                if stmt.value is not None:
                    ok, val, is_p = _eval_path_ast(stmt.value, home=home)
                    seen[stmt.target.id] = ("ok", val, is_p) if ok else ("unverifiable", None, False)
        elif isinstance(stmt, ast.AugAssign):
            if isinstance(stmt.target, ast.Name) and stmt.target.id in _MANIFEST_CONFIG_KEYS:
                seen[stmt.target.id] = ("unverifiable", None, False)
        else:
            _mark_nested_stores(stmt, seen)
    return seen


def _resolve_local_tool(raw_val, default_name: str, *, home: Path, which: Callable,
                        required_if_set: bool = True, is_path_expr: bool = False) -> str:
    """Resolve one configured local tool setting into a normalized manifest path.
    Bare command names explicitly configured in config.py are resolved once during install and frozen as absolute
    paths; missing resolution fails installation. An empty/unset optional tool freezes locally discovered path or
    the absolute local ~/.local/bin/<name> fallback."""
    sys.path.insert(0, str(HERE))
    import server_frontdesk_exec as sfx
    val = str(raw_val or "").strip() if raw_val is not None else ""
    if val and ".." in val.split("/"):
        raise ValueError(f"工具路径不能包含上级目录跳转：{val!r}")
    if not val:
        if required_if_set:
            raise ValueError(f"{default_name.upper()} 显式赋值为空，安装已拒绝")
        found = which(default_name)
        cand = os.path.normpath(os.path.abspath(found)) if found else str((home / ".local" / "bin" / default_name).absolute())
    elif val.startswith("~/"):
        cand = val
    elif val.startswith("/"):
        cand = os.path.normpath(val)
    elif not is_path_expr and "/" not in val:
        found = which(val)
        if not found:
            if required_if_set:
                raise ValueError(f"无法解析本地命令 {val!r}（请安装或在 router/config.py 里写绝对路径）")
            cand = str((home / ".local" / "bin" / default_name).absolute())
        else:
            cand = os.path.normpath(os.path.abspath(found))
    else:
        raise ValueError(f"工具路径必须是绝对路径、~/ 开头或命令名：{val!r}")
    if not sfx.validate_manifest_path(cand):
        raise ValueError(f"工具路径格式不合法：{cand!r}")
    return cand


def build_local_manifest(cfg_path: Path, *, home: Path = None, which: Callable = shutil.which) -> dict:
    """Build the Mac frontdesk-exec.json manifest from actual local CLAUDE/AGY/WORKDIR settings in config.py
    using restricted AST evaluation (never executes config.py and never silently falls back on unverifiable settings)."""
    sys.path.insert(0, str(HERE))
    import server_frontdesk_exec as sfx
    target_home = Path(home or Path.home())
    parsed = _parse_manifest_path_settings(cfg_path, home=target_home)

    for key in _MANIFEST_CONFIG_KEYS:
        if key in parsed and parsed[key][0] != "ok":
            raise ValueError(f"{key} 使用了无法静态验证的表达式，安装已拒绝（请改写为绝对路径、~/、Path(...) 或 Path.home() / ...）")

    if "CLAUDE" in parsed:
        _, claude_raw, claude_is_p = parsed["CLAUDE"]
        claude_bin = _resolve_local_tool(
            claude_raw, "claude", home=target_home, which=which,
            required_if_set=True, is_path_expr=claude_is_p,
        )
    else:
        claude_bin = _resolve_local_tool(None, "claude", home=target_home, which=which, required_if_set=False)

    if "AGY" in parsed:
        _, agy_raw, agy_is_p = parsed["AGY"]
        agy_empty_allowed = (not agy_is_p) and (str(agy_raw or "").strip() == "")
        agy_bin = _resolve_local_tool(
            agy_raw, "agy", home=target_home, which=which,
            required_if_set=not agy_empty_allowed, is_path_expr=agy_is_p,
        )
    else:
        agy_bin = _resolve_local_tool(None, "agy", home=target_home, which=which, required_if_set=False)

    if "WORKDIR" in parsed:
        _, raw_wd, _ = parsed["WORKDIR"]
        wd_str = str(raw_wd or "").strip()
        if not wd_str:
            raise ValueError("WORKDIR 不能为空")
        if ".." in wd_str.split("/"):
            raise ValueError(f"WORKDIR 不能包含上级目录跳转：{wd_str!r}")
        if wd_str.startswith("~/"):
            workdir = wd_str
        elif wd_str.startswith("/"):
            workdir = os.path.normpath(wd_str)
        else:
            raise ValueError(f"WORKDIR 必须是绝对路径或 ~/ 开头：{wd_str!r}")
    else:
        workdir = str((target_home / "lark-cc-bridge" / "frontdesk").absolute())

    manifest = {
        "version": sfx.MANIFEST_VERSION,
        "claude_bin": claude_bin,
        "agy_bin": agy_bin,
        "workdir": workdir,
        "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
    }
    ok, norm, why = sfx.validate_manifest(manifest)
    if not ok:
        raise ValueError(f"frontdesk-exec.json 校验失败：{why}")
    resolved_wd = sfx.resolve_manifest_path(norm["workdir"], str(target_home))
    if (resolved_wd == "/" or os.path.realpath(resolved_wd) == "/"
            or os.path.abspath(resolved_wd) == os.path.abspath(str(target_home))
            or os.path.realpath(resolved_wd) == os.path.realpath(str(target_home))):
        raise ValueError("WORKDIR 不能是根目录或家目录本身")
    return norm


def provision_manifest(root: Path = ROOT, *, home: Path = None, which: Callable = shutil.which,
                       dry_run: bool = False) -> dict:
    """Provision <root>/router/frontdesk-exec.json (0600) from <root>/router/config.py under frontdesk-exec.lock."""
    sys.path.insert(0, str(HERE))
    import server_frontdesk_exec as sfx
    cfg = Path(root) / "router" / "config.py"
    try:
        manifest = build_local_manifest(cfg, home=home, which=which)
        raw = sfx.canonical_manifest_bytes(manifest)
    except (OSError, ValueError, SyntaxError) as exc:
        return {"ok": False, "reason": str(exc)}
    path = Path(root) / "router" / sfx.MANIFEST_NAME
    if dry_run:
        return {"ok": True, "path": str(path), "manifest": manifest, "dry_run": True}
    lock_path = Path(root) / "router" / sfx.MANIFEST_LOCK_NAME
    try:
        with sfx.secure_file_lock(lock_path, shared=False, check_parent_private=False):
            sfx.secure_write_atomic(path, raw, mode=0o600, check_parent_private=False, reject_unsafe_existing=True)
    except (OSError, PermissionError) as exc:
        return {"ok": False, "reason": f"写 frontdesk-exec.json 失败：{exc}"}
    return {"ok": True, "path": str(path), "manifest": manifest}


def install(server: str = "", app_id: str = "", bot_name: str = "", brand: str = "", frontdesk_node: str = "",
            input_open: bool = False, skip_bot_setup: bool = False, dry_run: bool = False, root: Path = ROOT,
            run: Callable = subprocess.run, say: Callable = print, which: Callable = shutil.which) -> int:
    import preflight
    brand = brand or "lark"
    pre = preflight.check(root)
    failed = [c["check"] for c in pre["checks"] if not c["ok"]]
    say("检查：" + ("✅ 工具齐了" if not failed else "❌ " + "，".join(failed)))
    if failed:
        say("先装好缺的工具（README「各工具怎么装」），再运行一次。")
        return 2
    cfg = root / "router" / "config.py"
    if not cfg.is_file() and not dry_run:
        shutil.copyfile(root / "router" / "config.example.py", cfg)
        say("已从模板复制 router/config.py。")
    missing = gaps(root)
    if missing:
        say("❌ 还要先填好：\n- " + "\n- ".join(missing) + "\n填完再运行一次。")
        return 2
    if server:
        cl = server_cluster(server)
        if not cl["ok"]:
            say("❌ " + cl["reason"])
            return 2
        if not app_id:
            say("❌ --server 还要 --app-id（服务器机器人的 App ID）。")
            return 2
    py = ensure_python(root, run, dry_run)
    if not py["ok"]:
        say("❌ " + py["reason"])
        return 2
    mf = provision_manifest(root, which=which, dry_run=dry_run)
    if not mf["ok"]:
        say("❌ " + mf["reason"])
        return 2
    if dry_run:
        say("演练（什么都不改）：\n- 桥用的 Python：" + (f"会新建：{py['would']}" if py.get("would") else py["path"]
                                                    + ("（LaunchAgent 里现有的）" if py.get("source") == "plist" else ""))
            + f"\n- 前台执行清单：{mf['path']}（claude={mf['manifest']['claude_bin']}，agy={mf['manifest']['agy_bin']}）"
            + "\n- 登录自启：autostart.py install（已加载且没变的 LaunchAgent 不动）"
            + (f"\n- 服务器 {server}（{'、'.join(cl['nodes'])}）："
               + ("" if skip_bot_setup else "server_bot_setup.py（要你粘贴 App Secret）→ ")
               + "server_deploy.py push → keepalive" if server else ""))
        return 0
    if py.get("made"):
        say(f"✅ 新建了 {root / '.venv'}（桥只用标准库，没装任何包）。")
    say(f"✅ 前台执行清单已写好：{mf['path']}（0600）")
    keep = dict(os.environ, BRIDGE_PYTHON=py["path"]) if py.get("source") == "plist" else None
    res = run(_py("autostart.py", "install"), capture_output=True, text=True, timeout=120, env=keep)
    ok, line = autostart_result(res)
    say(("✅ " if ok else "❌ ") + "登录自启" + line)
    if not ok:
        return 1
    if server:
        steps = [] if skip_bot_setup else [("机器人凭据和配对码", _py("server_bot_setup.py", "--app-id", app_id,
                                                                      "--brand", brand), True)]
        push = _py("server_deploy.py", "push", "--app-id", app_id) + (["--bot-name", bot_name] if bot_name else []) \
            + (["--frontdesk-node", frontdesk_node] if frontdesk_node else []) + (["--input-open"] if input_open else [])
        steps += [("推代码", push, False), ("保活", _py("server_deploy.py", "keepalive", "--hosts", ",".join(cl["nodes"])),
                                          False)]
        for label, argv, interactive in steps:
            res = run(argv, timeout=900) if interactive else run(argv, capture_output=True, text=True, timeout=900)
            say(("✅ " if res.returncode == 0 else "❌ ") + label + ("" if interactive else _short(res.stdout)))
            if res.returncode != 0:
                return 1
        say("服务器上已经在跑的节点不会被重启；要让新代码生效，按安静窗口逐台重启（先非主节点，最后主节点）。")
    say("\n验证：python3 install.py --platform mac --check")
    return 0


def _short(out: str) -> str:
    lines = [l for l in (out or "").strip().splitlines() if l.strip()]
    return f"：{lines[-1][:200]}" if lines else ""


def check(root: Path = ROOT, run: Callable = subprocess.run) -> list:
    """[(ok, line)]; read-only."""
    import preflight
    pre = preflight.check(root)
    out = [(pre["local_prerequisites_ok"], "工具：" + ("齐了" if pre["local_prerequisites_ok"] else "缺 " + "，".join(
        c["check"] for c in pre["checks"] if not c["ok"])))]
    missing = gaps(root)
    out.append((not missing, "配置：" + ("填好了" if not missing else "；".join(missing))))
    path, source = bridge_python(root)
    usable = os.access(path, os.X_OK)
    out.append((usable, f"桥用的 Python：{path}" + ("（LaunchAgent 里现有的）" if source == "plist" else "") + (
        "" if usable else "（不存在：再运行一次 install.py --platform mac 会建 .venv"
        + ("，或改 BRIDGE_PYTHON" if source == "env" else "") + "）")))
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import server_frontdesk_exec as sfx
    mst, _, merr = sfx.load_manifest(str(Path(root) / "router"))
    out.append((mst == "ok", "前台执行清单：" + ("有" if mst == "ok" else
                                           f"{merr}（前台每一轮都要它：再运行一次 install.py --platform mac 会写好）")))
    for script, label in (("autostart.py", "登录自启"), ("service.py", "桥")):
        res = run(_py(script, "status"), capture_output=True, text=True, timeout=60)
        try:
            value = json.loads(res.stdout)
        except ValueError:
            value = None
        if script == "autostart.py":
            ok = isinstance(value, dict) and value and all(v.get("loaded") and v.get("state") == "running"
                                                          for v in value.values())
            line = "；".join(f"{k.rsplit('.', 1)[-1]} {v.get('state')}" for k, v in (value or {}).items())
        else:
            ok = isinstance(value, dict) and bool(value.get("running"))
            line = f"在跑（pid {value.get('pid')}）" if ok else "没在跑"
        out.append((bool(ok), f"{label}：{line or '没有输出'}"))
    return out


def check_only(root: Path = ROOT, run: Callable = subprocess.run, say: Callable = print) -> int:
    rows = check(root, run)
    for ok, line in rows:
        say(("✅ " if ok else "❌ ") + line)
    return 0 if all(ok for ok, _ in rows) else 1
