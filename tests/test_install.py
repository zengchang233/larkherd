"""install.py: each platform installs only its own part. Linux needs no Mac; the Mac needs no server. Everything here
runs in a temporary HOME and a temporary copy of the code, with fake tools: no real Linux, crontab, systemd, herdr or
Lark is touched."""
import io
import json
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

import autostart  # noqa: E402
import clusters  # noqa: E402
import install_linux as il  # noqa: E402
import install_mac as im  # noqa: E402
import platforms  # noqa: E402
import remote_agent  # noqa: E402

ROUTER = Path(il.__file__).resolve().parent
ROOT = ROUTER.parent
sys.path.insert(0, str(ROOT))
import install  # noqa: E402

APP = "cli_testbot0001"
SECRET = "A" * 32


def done(args, code=0, out="", err=""):
    return subprocess.CompletedProcess(args, code, out, err)


class FakeUrl:
    """Lark's tenant token endpoint, as the credential check sees it."""
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    def __call__(self, req, timeout=20):
        self.calls.append(req.full_url)
        body = {"code": 0, "tenant_access_token": "t-x", "expire": 7200} if self.ok else {"code": 10014}
        return _Resp(json.dumps(body).encode())


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class LinuxHelpersTests(unittest.TestCase):
    def test_tools_and_what_stops_the_install(self):
        found = {"lark-cli": "/opt/n/bin/lark-cli", "herdr": "/usr/local/bin/herdr", "claude": None, "agy": None}
        tools = il.find_tools(lambda n: found.get(n), home="/nonexistent")
        self.assertEqual(tools["lark-cli"], "/opt/n/bin/lark-cli")
        bad = il.problems(tools, version=(3, 12, 3))
        self.assertEqual(len(bad), 1)
        self.assertIn("claude 和 agy 至少要有一个", bad[0])
        self.assertIn("python3 至少要 3.9", il.problems(dict(tools, claude="/x/claude"), version=(3, 8, 10))[0])
        self.assertIn("缺 herdr", il.problems(dict(tools, herdr=None, agy="/x/agy"), version=(3, 12))[0])

    def test_node_label_from_hostname(self):
        self.assertEqual(il.node_label("host-192-0-2-1"), "host-192-0-2-1")
        self.assertEqual(il.node_label("My_Box.example.com"), "my-box")
        self.assertEqual(il.node_label("192.0.2.7"), "n-192")
        self.assertTrue(clusters._LABEL.match(il.node_label("x" * 80)))

    def test_a_hostname_the_server_bridge_can_match(self):
        self.assertEqual(il.usable_hostname("box.example.com"), "box.example.com")
        self.assertEqual(il.usable_hostname("box." + "d" * 70 + ".example.com"), "box")  # too long: the short name
        self.assertEqual(il.usable_hostname("My_Box.example.com"), "")  # server_bridge never matches an underscore
        self.assertEqual(il.usable_hostname(""), "")

    def test_the_start_after_a_reboot_finds_its_tools(self):
        tools = {"lark-cli": "/opt/n/bin/lark-cli", "herdr": "/usr/local/bin/herdr", "claude": None, "agy": None}
        here = lambda name, path: sys.executable
        self.assertEqual(il.reboot_gaps(tools, "/h", find=here), [])
        gaps = il.reboot_gaps(dict(tools, herdr="/h/.cargo/bin/herdr"), "/h", find=here)
        self.assertEqual(gaps, ["重启后找不到 herdr（它在 /h/.cargo/bin/herdr）：ln -s /h/.cargo/bin/herdr /h/.local/bin/herdr"])
        self.assertIn("PATH 里没有 python3", il.reboot_gaps(tools, "/h", find=lambda n, p: None)[0])
        old = lambda args, **kw: done(args, 0, "3.8\n")
        self.assertIn("是 3.8，要 3.9 以上", il.reboot_gaps(tools, "/h", run=old, find=lambda n, p: "/usr/bin/python3")[0])
        new = lambda args, **kw: done(args, 0, "3.12\n")
        self.assertEqual(il.reboot_gaps(tools, "/h", run=new, find=lambda n, p: "/usr/bin/python3"), [])

    def test_clusters_json_new_kept_or_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "clusters.json"
            res = il.ensure_clusters(path, "box", "box.example.com", "home")
            self.assertEqual((res["ok"], res["node"], res["nodes"]), (True, "box", {"box": "box.example.com"}))
            self.assertEqual(clusters.server_nodes(path), {"box": "box.example.com"})
            self.assertEqual(clusters.owned_hosts("server", path), {"box": "box"})
            self.assertTrue(il.ensure_clusters(path, "other", "box.example.com", "x")["kept"])  # this host is in it
            refused = il.ensure_clusters(path, "two", "other-host", "x")
            self.assertFalse(refused["ok"])
            self.assertIn("没有这台机器", refused["reason"])
            self.assertEqual(clusters.server_nodes(path), {"box": "box.example.com"})  # never overwritten


class LinuxInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.checkout = Path(self.tmp.name) / "repo" / "router"
        self.checkout.mkdir(parents=True)
        for f in ROUTER.glob("*.py"):
            if f.name not in ("config.py", "asr_local.py"):
                shutil.copy(f, self.checkout / f.name)
        for f in ("SERVER_ROUTER.md",):
            shutil.copy(ROUTER / f, self.checkout / f)
        self.calls, self.said, self.secrets, self.envs = [], [], [], []
        self.bin = {"lark-cli": "/opt/node/bin/lark-cli", "herdr": "/usr/local/bin/herdr", "claude": "/opt/c/claude",
                    "agy": None, "crontab": "/usr/bin/crontab", "systemctl": None}
        self.url = FakeUrl()

    def run_fake(self, args, **kw):
        self.calls.append(list(args))
        if args[-1:] in (["install-cron"], ["boot"]):
            self.envs.append(kw.get("env"))
        if args[-1:] == ["install-cron"]:
            return done(args, 0, json.dumps({"ok": True, "added": True}) + "\n")
        if args[-1:] == ["boot"]:
            return done(args, 0, json.dumps({"ok": True, "node": "box", "pane": "p1"}) + "\n")
        return done(args, 1)

    def go(self, **kw):
        def secret():
            self.secrets.append(1)
            return SECRET
        args = dict(app_id=APP, home=str(self.home), hostname="box.example.com", run=self.run_fake,
                    which=lambda n: self.bin.get(n), read_secret=secret, say=self.said.append,
                    lark_setup=lambda home, req: remote_agent.lark_setup(home, req, urlopen=self.url),
                    version=(3, 12, 3), checkout=self.checkout)
        args.update(kw)
        return il.install(**args)

    def base(self):
        return self.home / ".local" / "share" / "lark-bridge-server"

    def test_a_fresh_machine_is_installed_on_its_own(self):
        self.assertEqual(self.go(), 0, "\n".join(self.said))
        cred = json.loads((self.home / ".config/lark-bridge/server-app.json").read_text())
        self.assertEqual((cred["app_id"], cred["app_secret"]), (APP, SECRET))
        self.assertEqual(oct((self.home / ".config/lark-bridge/server-app.json").stat().st_mode & 0o777), "0o600")
        self.assertEqual(self.url.calls, ["https://open.larksuite.com/open-apis/auth/v3/tenant_access_token/internal"])
        self.assertEqual(clusters.server_nodes(self.checkout / "clusters.json"), {"box": "box.example.com"})
        code = self.base() / "router"
        config = (code / "config.py").read_text()
        self.assertIn(f"APP_ID = {APP!r}", config)
        self.assertIn("LARK_CLI = '/opt/node/bin/lark-cli'", config)
        self.assertIn("CLAUDE = '/opt/c/claude'", config)
        self.assertIn('AGY = str(_HOME / ".local/bin/agy")', config)
        self.assertIn("FRONTDESK_NODE = 'box'", config)
        self.assertIn("MAC_APP_ID = ''", config)
        self.assertIn("MAC_BOT_NAME = ''", config)
        self.assertIn("ACCESS_GATE = {}", config)
        self.assertTrue((code / "clusters.json").is_file())
        self.assertTrue((code / "server_bridge.py").is_file())
        self.assertEqual(oct((code / "frontdesk-exec.json").stat().st_mode & 0o777), "0o600")
        manifest = json.loads((code / "frontdesk-exec.json").read_text())
        self.assertEqual(manifest["version"], 1)
        self.assertEqual(manifest["claude_bin"], "/opt/c/claude")
        self.assertEqual(manifest["agy_bin"], "~/.local/bin/agy")
        self.assertEqual(manifest["workdir"], "~/lark-bridge-frontdesk")
        self.assertTrue(os.access(self.base() / "boot.sh", os.X_OK))
        self.assertEqual([c[-1] for c in self.calls if c[-1] in ("install-cron", "boot")], ["install-cron", "boot"])
        pairing = json.loads((self.home / ".config/lark-bridge/server-pairing.json").read_text())
        self.assertEqual(sorted(pairing), ["attempts", "expires", "hash", "issued_at", "legacy_attempts",
                                           "salt", "senders", "version", "window", "window_attempts"])
        self.assertEqual(pairing["version"], 1)
        text = "\n".join(self.said)
        self.assertIn("配对码：", text)
        self.assertNotIn(SECRET, text)
        self.assertIn("python3 install.py --platform linux --check", text)

    def test_the_steps_run_without_the_installers_claude_session(self):
        with patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s", "HERDR_SESSION": "x"}):
            self.assertEqual(self.go(), 0, "\n".join(self.said))
        self.assertEqual(len(self.envs), 2)
        for env in self.envs:
            self.assertIn("PATH", env)
            self.assertFalse({"CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "HERDR_SESSION"} & set(env))

    def test_a_hostname_it_cannot_use_stops_before_anything_is_written(self):
        self.assertEqual(self.go(hostname="My_Box"), 2)
        self.assertIn("主机名 'My_Box' 用不了", self.said[-1])
        self.assertEqual(self.secrets, [])
        self.assertFalse((self.home / ".config").exists())
        self.assertFalse((self.checkout / "clusters.json").exists())

    def test_the_brand_goes_into_the_config_and_is_kept(self):
        self.assertEqual(self.go(brand="feishu"), 0, "\n".join(self.said))
        self.assertEqual(self.url.calls, ["https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"])
        config = self.base() / "router" / "config.py"
        self.assertIn("LARK_BRAND = 'feishu'", config.read_text())
        self.assertEqual(self.go(), 0)  # again, without --brand: the stored credentials' brand
        self.assertIn("LARK_BRAND = 'feishu'", config.read_text())

    def test_running_it_again_upgrades_without_asking_again(self):
        self.assertEqual(self.go(), 0)
        owner = self.home / ".config/lark-bridge/server-owner.json"
        owner.write_text(json.dumps({"version": 1, "open_id": "ou_me", "chat_id": "oc_dm", "paired_at": 1000}))
        owner.chmod(0o600)
        self.said.clear()
        self.assertEqual(self.go(), 0, "\n".join(self.said))
        self.assertEqual(len(self.secrets), 1)  # the secret was asked for once only
        text = "\n".join(self.said)
        self.assertIn("凭据已经有了", text)
        self.assertIn("沿用已有的", text)
        self.assertIn("旧的备份在 .prev-", text)
        self.assertIn("已配对主人", text)
        self.assertNotIn("配对码：", text)
        self.assertNotIn("要换人，运行 install.py --platform linux --pair", text)
        # Manifest-only change (discovered tool path changes) updates manifest and backs up previous copy
        self.bin["claude"] = "/opt/c2/claude"
        self.said.clear()
        self.assertEqual(self.go(), 0, "\n".join(self.said))
        manifest = json.loads((self.base() / "router" / "frontdesk-exec.json").read_text())
        self.assertEqual(manifest["claude_bin"], "/opt/c2/claude")
        # Unsafe owner file (e.g. 0644) refuses install explicitly instead of pretending unpaired
        owner.chmod(0o644)
        self.said.clear()
        self.assertEqual(self.go(), 1)
        self.assertIn("状态异常", "\n".join(self.said))

    def test_nothing_changes_on_a_dry_run_or_a_refusal(self):
        self.assertEqual(self.go(dry_run=True), 0)
        self.assertIn("演练（什么都不改）", "\n".join(self.said))
        self.assertFalse((self.home / ".config").exists())
        self.assertFalse((self.checkout / "clusters.json").exists())
        self.assertEqual(self.secrets, [])
        self.bin["herdr"] = None
        self.assertEqual(self.go(), 2)
        self.assertIn("缺 herdr", self.said[-1])
        self.bin["herdr"] = "/usr/local/bin/herdr"
        self.url.ok = False
        self.assertEqual(self.go(), 1)
        self.assertIn("凭据没存上：lark_auth_failed:10014", self.said[-1])
        self.assertFalse((self.home / ".config/lark-bridge/server-app.json").exists())
        self.assertFalse(self.base().exists())

    def test_a_secret_that_is_not_one_never_leaves_the_machine(self):
        self.assertEqual(self.go(read_secret=lambda: APP), 1)
        self.assertIn("这是 App ID，不是 App Secret", self.said[-1])
        self.assertEqual(self.url.calls, [])

    def test_systemd_when_lingering_else_cron_and_flags_to_skip(self):
        self.bin["systemctl"], self.bin["loginctl"] = "/usr/bin/systemctl", "/usr/bin/loginctl"

        def run(args, **kw):
            self.calls.append(list(args))
            if args[:3] == ["loginctl", "show-user", os.environ.get("USER") or ""]:
                return done(args, 0, "yes\n")
            if args[:2] == ["systemctl", "--user"]:
                return done(args, 0, "")
            return self.run_fake(args, **kw)
        with patch.object(platforms, "systemd_unit_path", lambda home=None: self.home / ".config/systemd/user/x.service"):
            self.assertEqual(self.go(run=run), 0, "\n".join(self.said))
        unit = (self.home / ".config/systemd/user/x.service").read_text()
        self.assertIn(f"ExecStart={self.base() / 'boot.sh'}", unit)
        self.assertIn("KillMode=process", unit)
        self.assertIn(["systemctl", "--user", "enable", platforms.UNIT_NAME], self.calls)
        self.assertNotIn("install-cron", [c[-1] for c in self.calls])
        self.calls.clear()
        self.assertEqual(self.go(no_autostart=True, no_start=True), 0)
        self.assertEqual([c for c in self.calls if c[-1] in ("install-cron", "boot")], [])

    def test_check_reports_what_is_there(self):
        self.go()

        def run(args, **kw):
            if args[:2] == ["crontab", "-l"]:
                return done(args, 0, f"@reboot {self.base() / 'boot.sh'} # lark-bridge-server\n"
                                     "@reboot /other/home/boot.sh # lark-bridge-server\n")
            if args[-1:] == ["status"]:
                return done(args, 0, "box（主）：心跳 3 秒前，事件总线 running，pid 42\n")
            return done(args, 1)
        rows = il.check(str(self.home), run, lambda n: self.bin.get(n))
        self.assertEqual([ok for ok, _ in rows], [True, True, False, True, True, False])
        self.assertIn("还没配对", rows[2][1])
        self.assertIn("先别开会话", rows[5][1])
        stale = lambda args, **kw: (done(args, 0, "box（主）：心跳 3600 秒前，事件总线 running，pid 42\n")
                                    if args[-1:] == ["status"] else run(args, **kw))
        self.assertFalse(il.check(str(self.home), stale, lambda n: self.bin.get(n))[4][0])  # an hour old: not running
        (self.base() / "router" / "remote_state.json").write_text(json.dumps({"box": {"baseline_done": True}}))
        self.assertEqual(il.ready_for_sessions(self.base()),
                         (True, "可以开会话了：在 HERDR_SESSION=box 的 herdr 里新开的会话会自动建群"))

    def test_an_upgrade_says_how_to_put_the_new_code_to_work(self):
        self.assertEqual(self.go(), 0)
        boot = self.run_fake

        def run(args, **kw):
            if args[-1:] == ["boot"]:
                return done(args, 0, json.dumps({"ok": True, "node": "box", "already": True}) + "\n")
            return boot(args, **kw)
        self.said.clear()
        self.assertEqual(self.go(run=run), 0)
        self.assertNotIn("在跑的桥还是旧代码", "\n".join(self.said))  # nothing changed: nothing to restart
        with open(self.checkout / "quota.py", "a") as f:
            f.write("\n# a new line\n")
        self.said.clear()
        self.assertEqual(self.go(run=run), 0)
        text = "\n".join(self.said)
        self.assertIn("在跑的桥还是旧代码", text)
        self.assertIn("-f '^python3 server_bridge.py run --node box$'", text)

    def test_an_existing_cron_start_is_kept_when_lingering_comes_later(self):
        self.assertEqual(self.go(), 0)
        self.bin["systemctl"], self.bin["loginctl"] = "/usr/bin/systemctl", "/usr/bin/loginctl"
        line = f"@reboot {self.base() / 'boot.sh'} # lark-bridge-server\n"

        def run(args, **kw):
            self.calls.append(list(args))
            if args[:2] == ["crontab", "-l"]:
                return done(args, 0, line)
            if args[:1] == ["loginctl"]:
                return done(args, 0, "yes\n")
            if args[:2] == ["systemctl", "--user"]:
                return done(args, 1 if "is-enabled" in args else 0, "")
            return self.run_fake(args, **kw)
        unit = self.home / ".config/systemd/user/x.service"
        with patch.object(platforms, "systemd_unit_path", lambda home=None: unit):
            self.calls.clear()
            self.assertEqual(self.go(run=run), 0, "\n".join(self.said))
            self.assertFalse(unit.exists())
            self.assertIn("install-cron", [c[-1] for c in self.calls])
            rows = il.check(str(self.home), run, lambda n: self.bin.get(n))
        self.assertIn((True, "重启后自动拉起：crontab @reboot"), rows)

    def test_check_without_a_deployed_clusters_json_does_not_crash(self):
        self.assertEqual(self.go(), 0)
        (self.base() / "router" / "clusters.json").unlink()
        self.assertFalse(il.ready_for_sessions(self.base())[0])


class MacInstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "router").mkdir()
        shutil.copy(ROUTER / "config.example.py", self.root / "router" / "config.example.py")
        self.calls, self.said = [], []
        self.pre = patch("preflight.check", return_value={"checks": [{"check": "herdr_available", "ok": True}],
                                                          "local_prerequisites_ok": True})
        self.pre.start()
        self.addCleanup(self.pre.stop)
        self.agents = self.root / "LaunchAgents"  # never this Mac's real ones
        p = patch.object(autostart, "AGENTS", self.agents)
        p.start()
        self.addCleanup(p.stop)
        self.envs, self.bootstrap = [], True

    def run_fake(self, args, **kw):
        if args[1:3] == ["-m", "venv"]:
            self.calls.append(["venv"] + list(args[3:]))
            self.make_python()
            return done(args, 0)
        self.calls.append([Path(args[1]).name] + list(args[2:]))
        if Path(args[1]).name == "autostart.py":
            self.envs.append(kw.get("env"))
            return done(args, 0, json.dumps({
                "local.x.herdr": {"skipped": True, "reason": "unchanged_and_loaded"},
                "local.x.bridge": {"skipped": False, "bootstrap": self.bootstrap,
                                   "error": "" if self.bootstrap else "Bootstrap failed: 5"}}, indent=2) + "\n")
        return done(args, 0, '{"ok": true}\n')

    def make_python(self):
        py = self.root / ".venv" / "bin" / "python"
        py.parent.mkdir(parents=True, exist_ok=True)
        py.write_text("#!/bin/sh\n")
        py.chmod(0o755)

    def filled(self, profile=True, venv=True):
        lark = self.root / "lark-cli"
        lark.mkdir()
        (self.root / "router" / "config.py").write_text(
            f'APP_ID = "cli_a1b2c3d4e5f6"\nUSER_OPEN_ID = "ou_123456"\nLARK_PROFILE = "p"\nLARK_CONFIG_DIR = "{lark}"\n')
        (self.root / "herdr.local.json").write_text("{}")
        apps = [{"name": "p", "appId": "cli_a1b2c3d4e5f6", "appSecret": "never-read"}] if profile else []
        (lark / "config.json").write_text(json.dumps({"apps": apps}))
        if venv:
            self.make_python()

    def go(self, **kw):
        return im.install(root=self.root, run=self.run_fake, say=self.said.append, **kw)

    def test_a_fresh_checkout_gets_the_template_and_stops(self):
        self.assertEqual(self.go(), 2)
        self.assertTrue((self.root / "router" / "config.py").is_file())
        text = "\n".join(self.said)
        self.assertIn("APP_ID", text)
        self.assertIn("herdr.local.json", text)
        self.assertEqual(self.calls, [])

    def test_mac_only_needs_no_server(self):
        self.filled()
        with patch.dict(os.environ, {"BRIDGE_PYTHON": ""}):
            self.assertEqual(self.go(), 0, "\n".join(self.said))
        self.assertEqual(self.calls, [["autostart.py", "install"]])

    def test_a_launch_agent_that_did_not_start_is_not_reported_as_done(self):
        self.filled()
        self.bootstrap = False
        with patch.dict(os.environ, {"BRIDGE_PYTHON": ""}):
            self.assertEqual(self.go(), 1)
        self.assertEqual(self.said[-1], "❌ 登录自启：bridge 没起来（Bootstrap failed: 5）")
        self.bootstrap = True
        with patch.dict(os.environ, {"BRIDGE_PYTHON": ""}):
            self.assertEqual(self.go(), 0)
        self.assertIn("✅ 登录自启：herdr 已在跑，没动；bridge 已装好", self.said)

    def test_running_it_again_keeps_the_python_the_launch_agent_runs(self):
        """Installed once with BRIDGE_PYTHON and run again without it: the LaunchAgent must not change (that would
        restart the bridge), and no .venv is made."""
        self.filled(venv=False)
        other = self.root / "py" / "python3"
        other.parent.mkdir()
        other.write_text("#!/bin/sh\n")
        other.chmod(0o755)
        self.agents.mkdir()
        with open(self.agents / f"{autostart.BRIDGE_LABEL}.plist", "wb") as f:
            plistlib.dump({"Label": autostart.BRIDGE_LABEL, "ProgramArguments": [str(other), "-u", "service.py", "run"]}, f)
        with patch.dict(os.environ, {"BRIDGE_PYTHON": ""}):
            self.assertEqual(self.go(), 0, "\n".join(self.said))
            self.assertEqual(im.bridge_python(self.root), (str(other), "plist"))
        self.assertEqual(self.calls, [["autostart.py", "install"]])
        self.assertEqual(self.envs[-1]["BRIDGE_PYTHON"], str(other))

    def test_a_fresh_clone_gets_its_venv_before_the_launch_agent(self):
        """autostart.py writes <repo>/.venv/bin/python into the LaunchAgent: without it the bridge never starts."""
        self.filled(venv=False)
        with patch.dict(os.environ, {"BRIDGE_PYTHON": ""}):
            self.assertEqual(self.go(dry_run=True), 0)
            self.assertIn("会新建：", "\n".join(self.said))
            self.assertEqual(self.calls, [])
            self.assertEqual(self.go(), 0, "\n".join(self.said))
        self.assertEqual(self.calls, [["venv", "--without-pip", str(self.root / ".venv")], ["autostart.py", "install"]])
        self.assertIn("新建了", "\n".join(self.said))
        with patch.dict(os.environ, {"BRIDGE_PYTHON": str(self.root / "nope")}):
            self.assertEqual(self.go(), 2)
        self.assertIn("BRIDGE_PYTHON=", self.said[-1])

    def test_the_lark_cli_profile_is_checked_not_made(self):
        self.filled(profile=False)
        self.assertEqual(self.go(), 2)
        text = "\n".join(self.said)
        self.assertIn("lark-cli 的 profile p 还没初始化", text)
        self.assertIn("config init --app-id cli_a1b2c3d4e5f6 --app-secret-stdin --brand lark --name p", text)
        self.assertNotIn("never-read", text)
        self.assertEqual(self.calls, [])

    def test_with_a_server_the_old_three_steps_run_in_order(self):
        self.filled()
        data = {"home": dict(il.cluster_entry("node1", "h1"), reach={"server": "local", "mac": "ssh"})}
        data["home"]["hosts"]["node2"] = {"ssh": "node2", "hostname": "h2"}
        with patch.object(clusters, "load", return_value=data), patch.dict(os.environ, {"BRIDGE_PYTHON": ""}):
            self.assertEqual(self.go(server="home", app_id=APP, bot_name="Srv"), 0, "\n".join(self.said))
            self.assertEqual(self.calls, [
                ["autostart.py", "install"],
                ["server_bot_setup.py", "--app-id", APP, "--brand", "lark"],
                ["server_deploy.py", "push", "--app-id", APP, "--bot-name", "Srv"],
                ["server_deploy.py", "keepalive", "--hosts", "node1,node2"]])
            self.calls.clear()
            self.assertEqual(self.go(server="home", app_id=APP, skip_bot_setup=True), 0)
            self.assertNotIn("server_bot_setup.py", [c[0] for c in self.calls])
            self.assertEqual(self.go(server="other", app_id=APP), 2)
            self.assertIn("不是 clusters.json 里服务器桥自己的集群", self.said[-1])

    def test_dry_run_and_check(self):
        self.filled()
        with patch.dict(os.environ, {"BRIDGE_PYTHON": ""}):
            self.assertEqual(self.go(dry_run=True), 0)
        self.assertEqual(self.calls, [])

        def run(args, **kw):
            if Path(args[1]).name == "autostart.py":
                return done(args, 0, json.dumps({"local.x.herdr": {"loaded": True, "state": "running"},
                                                 "local.x.bridge": {"loaded": True, "state": "running"}}))
            return done(args, 0, json.dumps({"running": True, "pid": 7}))
        with patch.dict(os.environ, {"BRIDGE_PYTHON": ""}):
            rows = im.check(self.root, run)  # a dry run writes no front desk manifest, and every turn needs one
            self.assertEqual([line for ok, line in rows if not ok],
                             ["前台执行清单：manifest_missing（前台每一轮都要它：再运行一次 install.py --platform mac 会写好）"])
            self.assertTrue(im.provision_manifest(self.root)["ok"])
            rows = im.check(self.root, run)
            self.assertTrue(all(ok for ok, _ in rows), rows)
            self.assertIn("在跑（pid 7）", rows[-1][1])
            (self.root / ".venv" / "bin" / "python").unlink()
            rows = im.check(self.root, run)
        bad = [line for ok, line in rows if not ok]
        self.assertEqual(len(bad), 1)
        self.assertIn("不存在：再运行一次 install.py --platform mac 会建 .venv", bad[0])


class EntryTests(unittest.TestCase):
    def test_platform_defaults_to_this_machine(self):
        _, a = install.parse([])
        self.assertEqual(a.platform, platforms.current())
        _, a = install.parse(["--platform", "linux", "--app-id", APP, "--no-autostart"])
        self.assertEqual((a.platform, a.app_id, a.no_autostart), ("linux", APP, True))

    def test_each_platform_goes_to_its_own_installer(self):
        with patch.object(il, "install", return_value=0) as lin, patch.object(im, "install", return_value=0) as mac:
            install.main(["--platform", "linux", "--app-id", APP])
            install.main(["--platform", "mac"])
        self.assertEqual(lin.call_args[0][0], APP)
        self.assertEqual(mac.call_count, 1)


class PlatformTests(unittest.TestCase):
    def test_which_platform(self):
        self.assertEqual([platforms.current(p) for p in ("darwin", "linux", "win32")], ["mac", "linux", "other"])

    def test_keep_awake_only_on_a_mac(self):
        self.assertIsNone(platforms.keep_awake_command(7, platform="linux"))
        self.assertEqual(platforms.keep_awake_command(7, which=lambda n: "/usr/bin/caffeinate", exists=lambda p: True,
                                                      platform="darwin"), ["/usr/bin/caffeinate", "-is", "-w", "7"])

    def test_herdr_hint_per_platform(self):
        self.assertIn("launchctl kickstart gui/$(id -u)/job", platforms.herdr_down_hint("job", platform="darwin"))
        self.assertIn("boot.sh", platforms.herdr_down_hint("job", platform="linux"))

    def test_proc_cmdline(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "42").mkdir()
            (Path(d) / "42" / "cmdline").write_bytes(b"python3\0server_bridge.py\0run\0")
            self.assertEqual(platforms._proc_cmdline(42, d), ["python3", "server_bridge.py", "run"])
            self.assertEqual(platforms._proc_cmdline(43, d), [])

    def test_autostart_kind(self):
        def run_with(linger):
            return lambda args, **kw: done(args, 0, linger + "\n") if args[0] == "loginctl" else done(args, 0)
        every = lambda n: "/usr/bin/" + n  # noqa: E731
        self.assertEqual(platforms.linux_autostart_kind(run_with("yes"), every), "systemd")
        self.assertEqual(platforms.linux_autostart_kind(run_with("no"), every), "cron")
        self.assertEqual(platforms.linux_autostart_kind(run_with("no"), lambda n: None), "")

    def test_systemd_unit_is_written_once(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            run = lambda args, **kw: calls.append(args) or done(args, 0)  # noqa: E731
            r1 = platforms.install_systemd("/h/boot.sh", run, home=d)
            r2 = platforms.install_systemd("/h/boot.sh", run, home=d)
        self.assertEqual((r1["ok"], r1["changed"], r2["changed"]), (True, True, False))
        self.assertEqual(sum(a[:3] == ["systemctl", "--user", "daemon-reload"] for a in calls), 1)


if __name__ == "__main__":
    unittest.main()
