"""Install the bridge on one Linux machine, entirely on that machine (no Mac): `python3 install.py --platform linux`.

It runs the server bridge (server_bridge.py) as a cluster of one node, with its own bot, and the front desk on the same
machine. Each step is skipped when it is already done, so running it again (after `git pull`) upgrades:

 1. checks: python3 >= 3.9, lark-cli, herdr, claude and/or agy, and crontab or systemd --user. Nothing is downloaded:
    what is missing is listed with where to get it.
 2. the bot: --app-id, and the App Secret on stdin (a hidden prompt in a terminal); never on the command line. Checked
    with Lark from here, stored 0600 in ~/.config/lark-bridge/server-app.json (remote_agent.lark_setup).
 3. router/clusters.json: this machine as a one-node cluster (an existing file that lists this host is kept as it is).
 4. config.py rendered (server_bridge.render_config, the template's model defaults) and the code installed to
    ~/.local/share/lark-bridge-server/router/ (server_install.install): the layout a Mac-driven deploy makes.
 5. start after a reboot: systemd --user when lingering is on (platforms.py), else an @reboot crontab line. No sudo.
 6. start now: boot.sh starts a headless herdr server only if none is running (it never stops or restarts one), then
    the restart loop in a tab of its own (server_keepalive.boot).
 7. the owner: a one-time 8-digit pairing code (30 minutes) to send to the bot in a private chat (server_pairing).

`--check` only reports; `--dry-run` shows what would be done and changes nothing.
"""
import getpass
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import types
from pathlib import Path
from typing import Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
MIN_PY = (3, 9)
# The Mac's identity and site settings in a config.py: not this machine's (no Mac bot, no ssh access control, the
# machine's own time zone)
MAC_ONLY = ("APP_ID", "BOT_NAME", "ACCESS_GATE", "DISPLAY_TZ", "USER_OPEN_ID")
TOOLS = ("lark-cli", "herdr", "claude", "agy", "crontab", "systemctl")
HINTS = {
    "lark-cli": "装 node（官方二进制包，链接进 ~/.local/bin），再 npm i -g --prefix ~/.local @larksuite/cli",
    "herdr": "curl -fsSL https://herdr.dev/install.sh | sh（先读一遍脚本），装好后 herdr --version",
    "claude": "按 Claude Code 官方文档装，装好后交互运行一次 claude 登录",
    "agy": "下载 https://antigravity.google/cli/install.sh 读一遍再 sh 运行，装好后运行一次 agy 登录",
    "crontab": "用系统包管理器装 cron（重启后自动拉起要用；没有它也没有 systemd 时，重启后要手动运行 boot.sh）",
}


def stand_in_config():
    """A Linux-only checkout has no router/config.py (that is the Mac bridge's own file): the template stands in, so
    the shared modules import and render_config takes the template's model defaults."""
    if "config" in sys.modules:
        return sys.modules["config"]
    if (HERE / "config.py").is_file():
        import config
        return config
    spec = importlib.util.spec_from_file_location("config", HERE / "config.example.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["config"] = mod
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------------------ 1. checks
def find_tools(which: Callable = shutil.which, home: str = None) -> dict:
    """Absolute paths of the tools (PATH first, then ~/.local/bin), None when missing."""
    local = Path(home or Path.home()) / ".local" / "bin"
    out = {}
    for name in TOOLS:
        found = which(name)
        if not found and os.access(local / name, os.X_OK):
            found = str(local / name)
        out[name] = str(Path(found).absolute()) if found else None
    return out


def problems(tools: dict, version=None) -> list:
    """What stops the install (each with how to fix it)."""
    out = []
    if tuple((version or sys.version_info)[:2]) < MIN_PY:
        out.append(f"python3 至少要 {MIN_PY[0]}.{MIN_PY[1]}（现在是 {'.'.join(map(str, (version or sys.version_info)[:3]))}）")
    for name in ("lark-cli", "herdr"):
        if not tools.get(name):
            out.append(f"缺 {name}：{HINTS[name]}")
    if not tools.get("claude") and not tools.get("agy"):
        out.append(f"claude 和 agy 至少要有一个：{HINTS['claude']}；或 {HINTS['agy']}")
    return out


# ------------------------------------------------------------------ 3. clusters.json
def node_label(hostname: str) -> str:
    """A node label clusters.json accepts (lowercase letters, digits and -, starting with a letter, 32 at most)."""
    label = re.sub(r"[^a-z0-9-]+", "-", hostname.split(".")[0].lower()).strip("-")
    label = label if label[:1].isalpha() else "n-" + label
    return label[:32].rstrip("-") or "node"


def usable_hostname(hostname: str) -> str:
    """The name the server bridge will know this machine by (server_bridge._HOSTNAME), "" when there is none. A name
    that is too long falls back to its short name: clusters.host_matches compares short names as well."""
    import server_bridge
    for name in dict.fromkeys((hostname or "").strip() for hostname in (hostname, (hostname or "").split(".")[0])):
        if name and server_bridge._HOSTNAME.match(name):
            return name
    return ""


def cluster_entry(label: str, hostname: str) -> dict:
    return {"hosts": {label: {"ssh": label, "hostname": hostname}}, "herdr_session": "{host}", "shared_home": False,
            "reach": {"server": "local"}, "groups_by": "server", "auto_group": [label]}


def ensure_clusters(path: Path, label: str, hostname: str, cluster: str, write: bool = True) -> dict:
    """This machine as the server bridge's own (local) cluster. A clusters.json that already lists this host there is
    kept; one that does not is never overwritten (it is the user's file)."""
    import clusters
    if path.is_file():
        try:
            clusters.load(path)
        except ValueError as exc:
            return {"ok": False, "reason": f"clusters.json 有问题（{exc}），先修好或挪走它"}
        nodes = clusters.server_nodes(path)
        mine = {n: h for n, h in nodes.items() if clusters.host_matches(h, hostname)}
        if not mine:
            return {"ok": False, "reason": f"{path} 已经有了，但里面服务器桥自己的集群没有这台机器（{hostname}）。"
                                           "只装 Linux 时可以把它挪走再装；多节点集群放在第二版"}
        return {"ok": True, "kept": True, "nodes": nodes, "node": next(iter(mine))}
    data = {cluster: cluster_entry(label, hostname)}
    if write:
        tmp = path.with_suffix(".json.part")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        try:
            clusters.load(tmp)
        except ValueError as exc:
            tmp.unlink()
            return {"ok": False, "reason": f"生成的 clusters.json 不合格（{exc}）"}
        os.replace(tmp, path)
    return {"ok": True, "written": write, "nodes": {label: hostname}, "node": label}


# ------------------------------------------------------------------ 2. credentials, 7. pairing
def stored(home: str) -> tuple:
    """(app_id, brand) of the stored bot credentials, ("", "") when there are none. The secret is not looked at."""
    import remote_agent
    cred, why = remote_agent.load_credentials(home, "server")
    return ("", "") if why else (cred.get("app_id") or "", cred.get("brand") or "lark")


def stored_app(home: str) -> str:
    return stored(home)[0]


def store_credentials(home: str, app_id: str, read_secret: Callable, brand: str = "lark",
                      lark_setup: Callable = None) -> dict:
    import remote_agent
    import remote_lark_setup
    secret = (read_secret() or "").strip()
    bad = remote_lark_setup.check_shape(secret, app_id)
    if bad:
        return {"ok": False, "reason": bad}
    res = (lark_setup or remote_agent.lark_setup)(home, {"file": "server", "app_id": app_id, "app_secret": secret,
                                                         "brand": brand})
    secret = None
    return res


def owner_status(home: str):
    import server_pairing
    return server_pairing.read_owner_status(home)


def paired(home: str) -> bool:
    return owner_status(home)[0] == "ok"


def new_pairing_code(home: str, issue: Callable = None, setup: Callable = None) -> dict:
    import remote_agent
    import server_pairing
    code, record = (issue or server_pairing.issue)()
    res = (setup or remote_agent.pairing_setup)(home, record)
    return {"ok": bool(res.get("ok")), "code": server_pairing.shown(code) if res.get("ok") else None,
            "reason": res.get("reason")}


# ------------------------------------------------------------------ 4. config + code
def _hashes(code: Path, names) -> dict:
    """Content digest plus safety metadata (regular file, UID, mode) without following symlinks."""
    import stat
    out = {}
    for name in names:
        p = code / name
        try:
            st = os.lstat(p)
            if not stat.S_ISREG(st.st_mode):
                out[name] = ("nonreg", stat.S_IFMT(st.st_mode), st.st_uid, stat.S_IMODE(st.st_mode))
                continue
            fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
            try:
                fst = os.fstat(fd)
                chunks = []
                while True:
                    c = os.read(fd, 65536)
                    if not c:
                        break
                    chunks.append(c)
                digest = hashlib.sha256(b"".join(chunks)).hexdigest()
                out[name] = (digest, fst.st_uid, stat.S_IMODE(fst.st_mode))
            finally:
                os.close(fd)
        except OSError:
            out[name] = None
    return out


def install_code(app_id: str, nodes: dict, node: str, tools: dict, bot_name: str = "", input_open: bool = False,
                 base: str = None, checkout: Path = HERE, brand: str = "lark") -> dict:
    """Render config.py + paired frontdesk-exec.json and install the code. "changed": some installed file
    (including frontdesk-exec.json or its safety metadata) differs from what was there."""
    import server_bridge
    import server_deploy
    import server_install
    paths = {k: tools.get(n) for k, n in (("LARK_CLI", "lark-cli"), ("CLAUDE", "claude"), ("AGY", "agy"))}
    src = stand_in_config()
    site = types.SimpleNamespace(**{k: v for k, v in vars(src).items() if k.isupper() and k not in MAC_ONLY})
    site.LARK_BRAND = brand  # the bot's tenant (lark / feishu), as its credentials were checked with
    try:
        text, manifest = server_bridge.render_config(app_id, nodes, bot_name, mac=site, input_default=input_open,
                                                     frontdesk_node=node, tools=paths, with_manifest=True)
    except ValueError as exc:
        return {"ok": False, "reason": f"render_config:{exc}"}
    names, blob = server_deploy.bundle(Path(checkout), frontdesk_manifest=manifest)
    hello = {"mode": "install", "files": names, "tar_len": len(blob), "tar_sha256": hashlib.sha256(blob).hexdigest(),
             "config": text}
    code = Path(base or base_dir()) / "router"
    tracked = list(names) + ["config.py"]
    before = _hashes(code, tracked)
    res = server_install.install(hello, blob, base=base)
    if res.get("ok"):
        res["changed"] = before != _hashes(code, tracked)
    return res


# ------------------------------------------------------------------ 5. autostart, 6. start
def base_dir(home: str = None) -> Path:
    return Path(home or Path.home()) / ".local" / "share" / "lark-bridge-server"


def _child(run: Callable, argv: list, cwd: Path, timeout: int) -> subprocess.CompletedProcess:
    """Run a step of the install. Its environment is envpolicy.clean_env(): herdr, the restart loop and every session
    later opened in that herdr inherit it, so a Claude Code session the installer was run from must not leak in."""
    import envpolicy
    try:
        return run(argv, capture_output=True, text=True, timeout=timeout, cwd=str(cwd), env=envpolicy.clean_env())
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(argv, 124 if isinstance(exc, subprocess.TimeoutExpired) else 127, "",
                                           type(exc).__name__)


def has_cron(base: Path, run: Callable = subprocess.run, which: Callable = shutil.which) -> bool:
    """This install's @reboot line is in the user's crontab (not another install's boot.sh of the same user)."""
    if not which("crontab"):
        return False
    try:
        cron = run(["crontab", "-l"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    mine = f"@reboot {base / 'boot.sh'} "
    return cron.returncode == 0 and any(ln.startswith(mine) and "# lark-bridge-server" in ln
                                        for ln in (cron.stdout or "").splitlines())


def autostart_kind(base: Path, run: Callable = subprocess.run, which: Callable = shutil.which, home: str = None) -> str:
    """The way already set up for this install, else the one this machine offers. Keeping the existing one means a
    machine that got lingering after a cron install does not start the bridge twice after a reboot."""
    import platforms
    if platforms.systemd_unit_path(home).is_file() and platforms.systemd_enabled(run):
        return "systemd"
    if has_cron(base, run, which):
        return "cron"
    return platforms.linux_autostart_kind(run, which)


def autostart(base: Path, run: Callable = subprocess.run, which: Callable = shutil.which, home: str = None) -> dict:
    import platforms
    kind = autostart_kind(base, run, which, home)
    if kind == "systemd":
        return dict(platforms.install_systemd(str(base / "boot.sh"), run, home), kind="systemd")
    if kind == "cron":
        res = _child(run, [sys.executable, str(base / "router" / "server_keepalive.py"), "install-cron"],
                     base / "router", 60)
        return dict(_last_json(res.stdout) or {"ok": False, "reason": f"install-cron:exit{res.returncode}"}, kind="cron")
    return {"ok": False, "kind": "", "reason": "没有 systemd --user（或没开 linger），也没有 crontab"}


def reboot_gaps(tools: dict, home: str = None, run: Callable = subprocess.run, find: Callable = None) -> list:
    """What the start after a reboot would not find. It runs with a bare PATH: ~/.local/bin, the folders of lark-cli,
    claude and agy, then /usr/bin:/bin (server_keepalive.tool_path), and takes `python3` and herdr from there."""
    find = find or (lambda name, path: shutil.which(name, path=path))
    local = str(Path(home or Path.home()) / ".local" / "bin")
    dirs = list(dict.fromkeys([local] + [str(Path(tools[n]).parent) for n in ("lark-cli", "claude", "agy")
                                         if tools.get(n)] + ["/usr/local/bin", "/usr/bin", "/bin"]))
    out = []
    herdr = tools.get("herdr")
    if herdr and str(Path(herdr).parent) not in dirs:
        out.append(f"重启后找不到 herdr（它在 {herdr}）：ln -s {herdr} {local}/herdr")
    py = find("python3", os.pathsep.join(dirs))
    if not py:
        out.append(f"重启后的 PATH 里没有 python3：ln -s {sys.executable} {local}/python3")
    elif os.path.realpath(py) != os.path.realpath(sys.executable):
        try:
            res = run([py, "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], capture_output=True, text=True,
                      timeout=20)
            ver = tuple(int(x) for x in (res.stdout or "").strip().split("."))
        except (OSError, subprocess.SubprocessError, ValueError):
            ver = ()
        if len(ver) == 2 and ver < MIN_PY:
            out.append(f"重启后用的 {py} 是 {ver[0]}.{ver[1]}，要 {MIN_PY[0]}.{MIN_PY[1]} 以上："
                       f"ln -s {sys.executable} {local}/python3")
    return out


def start_now(base: Path, run: Callable = subprocess.run) -> dict:
    """What boot.sh does at a reboot, now: herdr only if it is not up, then the restart loop unless one runs."""
    res = _child(run, [sys.executable, str(base / "router" / "server_keepalive.py"), "boot"], base / "router", 300)
    return _last_json(res.stdout) or {"ok": False, "reason": f"boot:exit{res.returncode}"}


def _last_json(out: str) -> dict:
    for line in reversed((out or "").splitlines()):
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return {}


# ------------------------------------------------------------------ --check
def check(home: str = None, run: Callable = subprocess.run, which: Callable = shutil.which) -> list:
    """[(ok, line)] for an installed machine; read-only."""
    import platforms
    home = str(home or Path.home())
    base = base_dir(home)
    out = [(base.joinpath("router", "config.py").is_file(), f"代码和配置在 {base}/router/")]
    app = stored_app(home)
    out.append((bool(app), f"机器人凭据：{app or '没有'}（~/.config/lark-bridge/server-app.json）"))
    ost, _, oreason = owner_status(home)
    if ost == "ok":
        out.append((True, "已配对主人"))
    elif ost == "missing":
        out.append((False, "还没配对：运行 install.py --platform linux --pair 拿配对码"))
    else:
        out.append((False, f"主人状态文件异常（{ost}: {oreason}）：请检查 ~/.config/lark-bridge/server-owner.json"))
    kind = autostart_kind(base, run, which, home)
    if kind == "systemd":
        out.append((platforms.systemd_enabled(run), f"重启后自动拉起：systemd --user（{platforms.UNIT_NAME}）"))
    else:
        has = has_cron(base, run, which)
        out.append((has, "重启后自动拉起：crontab @reboot" + ("" if has else "（没装）")))
    if base.joinpath("router", "server_bridge.py").is_file():
        res = run([sys.executable, "server_bridge.py", "status"], capture_output=True, text=True, timeout=60,
                  cwd=str(base / "router"))
        text = (res.stdout or "").strip()
        ages = [int(a) for a in re.findall(r"心跳 (\d+) 秒前", text)]
        out.append((bool(ages) and min(ages) < 60, "节点：" + (text or "没有输出").replace("\n", "；")))
        out.append(ready_for_sessions(base))
    return out


def ready_for_sessions(base: Path) -> tuple:
    """(ok, line): the bridge has taken this machine's first session list (remote_state.json baseline_done). Sessions
    already running then are only listed (they get a group by /group in a DM); the ones opened afterwards in the
    node's herdr session get a group by themselves."""
    import clusters
    try:
        nodes = clusters.server_nodes(base / "router" / "clusters.json")
    except (OSError, ValueError):
        nodes = {}
    try:
        state = json.loads((base / "router" / "remote_state.json").read_text())
    except (OSError, ValueError):
        state = {}
    done = bool(nodes) and all((state.get(n) or {}).get("baseline_done") for n in nodes)
    where = "、".join(f"HERDR_SESSION={n}" for n in nodes) or "（还不知道节点名）"
    return (done, f"可以开会话了：在 {where} 的 herdr 里新开的会话会自动建群" if done else
            f"先别开会话：桥还没拿到这台的第一份会话列表（启动后约 1 分钟），等这一行变 ✅；之前开的只会被列出来")


# ------------------------------------------------------------------ the whole install
def read_secret_default() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("App Secret（粘贴后看不到字是正常的）: ")
    return sys.stdin.readline()


def install(app_id: str = "", bot_name: str = "", node: str = "", cluster: str = "", brand: str = "",
            input_open: bool = False, no_autostart: bool = False, no_start: bool = False, pair: bool = False,
            dry_run: bool = False, home: str = None, hostname: str = None, run: Callable = subprocess.run,
            which: Callable = shutil.which, read_secret: Callable = read_secret_default, say: Callable = print,
            lark_setup: Callable = None, version=None, checkout: Path = HERE) -> int:
    stand_in_config()
    home = str(home or Path.home())
    hostname = hostname or socket.gethostname()
    tools = find_tools(which, home)
    bad = problems(tools, version)
    say("工具：" + "，".join(f"{n} {'✅' if p else '—'}" for n, p in tools.items()))
    if bad:
        say("❌ 还不能装：\n- " + "\n- ".join(bad))
        return 2
    host = usable_hostname(hostname)
    if not host:
        say(f"❌ 主机名 {hostname!r} 用不了：服务器桥只认字母、数字、. 和 -（开头是字母或数字，最多 63 个）。"
            "先改主机名再装；什么都没改。")
        return 2
    hostname = host
    have, have_brand = stored(home)
    app_id = (app_id or have).strip()
    brand = brand or (have_brand if have == app_id else "") or "lark"
    if not app_id:
        say("❌ 要 --app-id（新机器人的 App ID，cli_ 开头）。")
        return 2
    import remote_agent
    if not remote_agent._APP_ID.match(app_id):
        say("❌ App ID 应该以 cli_ 开头，后面是一串字母和数字。")
        return 2
    label = node or node_label(hostname)
    import clusters
    if not clusters._LABEL.match(label):
        say(f"❌ 节点名 {label!r} 不合格：小写字母开头，只用小写字母、数字和 -，最多 32 个。")
        return 2
    cpath = Path(checkout) / "clusters.json"
    base = base_dir(home)
    ost, _, oreason = owner_status(home)
    if ost not in ("ok", "missing"):
        say(f"❌ ~/.config/lark-bridge/server-owner.json 状态异常（{ost}: {oreason}），请先人工检查修复后再安装。")
        return 1
    if dry_run:
        import platforms
        kind = "（跳过）" if no_autostart else platforms.linux_autostart_kind(run, which) or "没有可用的方式"
        say("演练（什么都不改）：\n"
            f"- 机器人：{app_id}（凭据{'已存，不用再输' if have == app_id else '要从 stdin 读 App Secret'}）\n"
            f"- 节点：{label} = {hostname}，集群 {cluster or label}；clusters.json：{cpath}"
            f"{'（已有，会检查）' if cpath.is_file() else '（会新建）'}\n"
            f"- 代码装到：{base}/router/（LARK_BRAND={brand}）\n- 重启后自动拉起：{kind}\n"
            f"- 现在启动：{'跳过' if no_start else 'boot.sh（herdr 没在跑才起，然后起重启循环）'}\n"
            f"- 配对：{'已配对（--pair 不会覆盖已有主人）' if ost == 'ok' else '会给一个 8 位配对码'}"
            + "".join(f"\n- ⚠️ {g}" for g in ([] if no_autostart else reboot_gaps(tools, home, run))))
        return 0
    if have != app_id:
        res = store_credentials(home, app_id, read_secret, brand, lark_setup)
        if not res.get("ok"):
            say(f"❌ 凭据没存上：{res.get('reason')}。什么都没改。")
            return 1
        say(f"✅ 凭据已核对并存好（{res.get('path')}，只有你能读）。")
    else:
        say(f"✅ 凭据已经有了（{app_id}），不用再输 App Secret。")
    cl = ensure_clusters(cpath, label, hostname, cluster or label)
    if not cl.get("ok"):
        say("❌ " + cl["reason"])
        return 1
    say(f"✅ clusters.json：{'沿用已有的' if cl.get('kept') else '新建'}，这台是节点 {cl['node']}。")
    res = install_code(app_id, cl["nodes"], cl["node"], tools, bot_name, input_open, base=str(base), checkout=checkout,
                       brand=brand)
    if not res.get("ok"):
        say(f"❌ 代码没装上：{res.get('reason')}。")
        return 1
    say(f"✅ 代码装到 {base}/router/（{res.get('files')} 个文件" + (f"，旧的备份在 {res['backup']}" if res.get("backup")
                                                                   else "") + "）。")
    if no_autostart:
        say("— 跳过重启后自动拉起（--no-autostart）。")
    else:
        auto = autostart(base, run, which, home)
        say(("✅ " if auto.get("ok") else "⚠️ ") + f"重启后自动拉起：{auto.get('kind') or '没有'}"
            + ("" if auto.get("ok") else f"（{auto.get('reason')}；重启后要手动运行 {base}/boot.sh）"))
        for gap in reboot_gaps(tools, home, run):
            say("⚠️ " + gap)
    if no_start:
        say("— 跳过现在启动（--no-start）。")
    else:
        up = start_now(base, run)
        if up.get("already") and res.get("changed"):
            say(f"⚠️ 在跑的桥还是旧代码。空闲时（没有前台在处理）运行\n  pkill -TERM -u \"$(id -u)\" -f "
                f"'^python3 server_bridge.py run --node {cl['node']}$'\n  重启循环约 10 秒后用新代码拉起；"
                "单节点时大约 30–60 秒收不到新消息，新进程当上主节点后会补收这段时间的私信和群消息。")
        say(("✅ " if up.get("ok") else "❌ ") + ("桥已经在跑，没再起一份" if up.get("already") else
                                                 f"已启动（herdr + 重启循环，节点 {up.get('node')}）" if up.get("ok")
                                                 else f"没启动：{up.get('reason')}"))
        if not up.get("ok"):
            return 1
    ost_after, _, oreason_after = owner_status(home)
    if ost_after not in ("ok", "missing"):
        say(f"❌ ~/.config/lark-bridge/server-owner.json 状态异常（{ost_after}: {oreason_after}），请人工修复。")
        return 1
    if ost_after == "ok" and not pair:
        say("✅ 已配对主人。如需更换主人，请先人工备份并移除 ~/.config/lark-bridge/server-owner.json 后再重新配对"
            "（--pair 不会重置已有主人）。")
    else:
        code = new_pairing_code(home)
        if not code["ok"]:
            if code.get("reason") == "already_paired":
                say("❌ 已配对主人，--pair 不会覆盖已有主人。如需更换主人，请先人工备份并移除 "
                    "~/.config/lark-bridge/server-owner.json 后再运行 --pair。")
            else:
                say(f"❌ 配对码没存上：{code['reason']}。稍后运行 install.py --platform linux --pair 再拿。")
            return 1
        say(f"\n配对码：{code['code']}（30 分钟内有效，只能用一次）\n在飞书里给这个机器人发私信，内容就是这 8 位数字。"
            "它回「配对好了」以后，就只听你的。")
    say(f"\n验证：python3 install.py --platform linux --check")
    return 0


def pair_only(home: str = None, say: Callable = print) -> int:
    stand_in_config()
    code = new_pairing_code(str(home or Path.home()))
    if not code["ok"]:
        if code.get("reason") == "already_paired":
            say("❌ 已配对主人，--pair 不会覆盖已有主人。如需更换主人，请先人工备份并移除 "
                "~/.config/lark-bridge/server-owner.json 后再运行 --pair。")
        else:
            say(f"❌ 配对码没存上：{code['reason']}。")
        return 1
    say(f"配对码：{code['code']}（30 分钟内有效，只能用一次）。在飞书里私信发给机器人。")
    return 0


def check_only(home: str = None, say: Callable = print, run: Callable = subprocess.run,
               which: Callable = shutil.which) -> int:
    stand_in_config()
    rows = check(home, run, which)
    for ok, line in rows:
        say(("✅ " if ok else "❌ ") + line)
    return 0 if all(ok for ok, _ in rows) else 1
