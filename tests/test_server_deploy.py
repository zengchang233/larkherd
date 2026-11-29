"""Server bridge: deploy (server_deploy.py -> server_install.py) and keep-alive (server_keepalive.py), offline
only: a temporary HOME stands in for the server, fake runners for herdr, crontab and ssh."""
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROUTER = Path(__file__).resolve().parents[1] / "router"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(ROUTER))

import remote  # noqa: E402
import server_deploy as sd  # noqa: E402
import server_install as si  # noqa: E402
import server_keepalive as sk  # noqa: E402

APP = "cli_bb112233445566aa77"


def tar_of(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class InstallTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = os.path.join(self.tmp.name, "lark-bridge-server")

    def tearDown(self):
        self.tmp.cleanup()

    def hello(self, blob, files, config=None):
        if config is None:
            import server_bridge as sb
            config, _ = sb.render_config(APP, {"node7": "h7"}, with_manifest=True)
        return {"mode": "install", "files": files, "tar_len": len(blob),
                "tar_sha256": hashlib.sha256(blob).hexdigest(), "config": config}

    def real_bundle(self, app_id=APP, tools=None):
        import server_bridge as sb
        cfg, manifest = sb.render_config(app_id, {"node7": "h7"}, tools=tools, with_manifest=True)
        names, blob = sd.bundle(frontdesk_manifest=manifest)
        return names, blob, cfg, manifest

    def test_install_places_code_config_and_scripts_and_keeps_the_old_files(self):
        names, blob, cfg1, _ = self.real_bundle()
        self.assertIn("server_bridge.py", names)
        self.assertIn("SERVER_ROUTER.md", names)
        self.assertIn("frontdesk-exec.json", names)
        self.assertNotIn("config.py", names)
        res = si.install(self.hello(blob, names, cfg1), blob, base=self.base, stamp="t1")
        self.assertEqual((res["ok"], res["files"], res["replaced"]), (True, len(names), 0))
        code = os.path.join(self.base, "router")
        self.assertTrue(os.path.isfile(os.path.join(code, "server_relay.py")))
        self.assertEqual(open(os.path.join(code, "config.py")).read(), cfg1)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(code, "frontdesk-exec.json")).st_mode), 0o600)
        for script in ("run-node.sh", "boot.sh"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.base, script)).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.base).st_mode), 0o700)
        names2, blob2, cfg2, _ = self.real_bundle(app_id="cli_cc223344556677bb88")
        again = si.install(self.hello(blob2, names2, cfg2), blob2, base=self.base, stamp="t2")
        self.assertEqual((again["replaced"], again["backup"]), (len(names) + 1, ".prev-t2"))
        self.assertEqual(open(os.path.join(code, ".prev-t2", "config.py")).read(), cfg1)
        self.assertTrue(os.path.isfile(os.path.join(code, ".prev-t2", "frontdesk-exec.json")))
        self.assertFalse([d for d in os.listdir(self.base) if d.startswith(".staging")])

    def test_bad_bundles_change_nothing(self):
        import server_bridge as sb
        import server_frontdesk_exec as sfx
        cfg, manifest = sb.render_config(APP, {"node7": "h7"}, with_manifest=True)
        mbytes = sfx.canonical_manifest_bytes(manifest)
        base_files = {"a.py": b"x = 1\n", "server_frontdesk_exec.py": b"x = 1\n", "frontdesk-exec.json": mbytes}
        base_names = sorted(base_files)
        blob = tar_of(base_files)
        cases = [
            (dict(self.hello(blob, base_names, cfg), tar_sha256="0" * 64), blob, "bad_bundle"),
            (self.hello(blob, ["b.py", "server_frontdesk_exec.py", "frontdesk-exec.json"], cfg), blob, "bad_bundle"),
            (self.hello(blob, ["../a.py"], cfg), blob, "bad_request"),
            (self.hello(blob, ["config.py", "server_frontdesk_exec.py", "frontdesk-exec.json"], cfg), blob, "bad_request"),
            (self.hello(blob, base_names, config="print('no app id')"), blob, "bad_request"),
            (self.hello(tar_of({"a.py": b"x = 1\n"}), ["a.py"], cfg), tar_of({"a.py": b"x = 1\n"}),
             "missing_required_artifact"),
        ]
        bad_py_files = dict(base_files, **{"a.py": b"def broken(:\n"})
        bad_py = tar_of(bad_py_files)
        cases.append((self.hello(bad_py, sorted(bad_py_files), cfg), bad_py, "syntax:a.py:1"))
        evil = tar_of({"../a.py": b"x = 1\n"})
        cases.append((self.hello(evil, ["../a.py"], cfg), evil, "bad_request"))
        for hello, data, why in cases:
            self.assertEqual(si.install(hello, data, base=self.base)["reason"], why)
        self.assertFalse(os.path.exists(self.base))

    def test_bootstrapped_install_end_to_end(self):
        names, blob, cfg, _ = self.real_bundle()
        hello = self.hello(blob, names, cfg)
        body = remote.payload(sd.INSTALLER.read_bytes()) + (json.dumps(hello) + "\n").encode() + blob
        env = dict(os.environ, HOME=self.tmp.name)
        res = subprocess.run([sys.executable, "-u", "-c", remote.BOOT], input=body, capture_output=True,
                             timeout=60, env=env)
        out = json.loads(res.stdout.decode().splitlines()[-1])
        self.assertEqual((out["ok"], out["files"]), (True, len(names)), res.stderr)
        self.assertTrue(os.path.isfile(os.path.join(self.tmp.name, ".local", "share", "lark-bridge-server",
                                                    "router", "server_bridge.py")))
        self.assertEqual(
            stat.S_IMODE(os.stat(os.path.join(self.tmp.name, ".local", "share", "lark-bridge-server",
                                              "router", "frontdesk-exec.json")).st_mode),
            0o600,
        )


class DeployTests(unittest.TestCase):
    def test_push_sends_installer_and_bundle_on_stdin_to_the_managed_name(self):
        seen = {}

        def run(cmd, input=None, **kw):
            seen["cmd"], seen["input"] = cmd, input
            return subprocess.CompletedProcess(cmd, 0, b'{"ok": true, "files": 3, "ev": "result"}\n', b"")
        res = sd.push(APP, host="node8", bot_name="cluster-a", run=run)
        self.assertEqual(res, {"ok": True, "files": 3})
        self.assertEqual(seen["cmd"], remote.command("node8-ssh"))
        head, _, rest = seen["input"].partition(b"\n")
        size = int(head.split()[1])
        hello_line, _, tail = rest[size:].partition(b"\n")
        hello = json.loads(hello_line)
        self.assertEqual(len(tail), hello["tar_len"])
        self.assertIn(f"APP_ID = '{APP}'", hello["config"])
        self.assertNotIn("secret'", hello["config"].lower())

    def test_dry_run_and_refusals(self):
        res = sd.push(APP, dry_run=True, run=None)
        self.assertTrue(res["dry_run"])
        self.assertIn("REMOTE_INPUT_DEFAULT = False", res["config"])
        self.assertIn("REMOTE_INPUT_DEFAULT = True", sd.push(APP, dry_run=True, input_open=True)["config"])
        with self.assertRaises(ValueError):
            sd.push(__import__("config").APP_ID, dry_run=True)  # the Mac bot
        self.assertEqual(sd._call("ext1", {})["reason"], "unknown_host:ext1")


class FakeRun:
    """Plays herdr and crontab."""

    def __init__(self, crontab=None, running=True, workspaces=("w1",)):
        self.crontab, self.running, self.workspaces, self.calls = crontab, running, list(workspaces), []

    def __call__(self, argv, input=None, **kw):
        self.calls.append((argv, input, kw.get("env", {}).get("HERDR_SESSION")))
        out, rc, err = "", 0, ""
        if argv[0] == "crontab":
            if argv[1] == "-l":
                if self.crontab is None:
                    rc, err = 1, "no crontab for u"
                else:
                    out = self.crontab
            else:
                self.crontab = input
        elif argv[1:3] == ["status", "server"]:
            out = "status: running\n" if self.running else "status: not running\n"
        elif argv[1:3] == ["workspace", "list"]:
            out = json.dumps({"result": {"workspaces": [{"workspace_id": w} for w in self.workspaces]}})
        elif argv[1:3] == ["workspace", "create"]:
            out = json.dumps({"result": {"workspace": {"workspace_id": "wnew"}}})
        elif argv[1:3] == ["tab", "create"]:
            out = json.dumps({"result": {"root_pane": {"pane_id": "w1:p9"}}})
        return subprocess.CompletedProcess(argv, rc, out, err)


class KeepaliveTests(unittest.TestCase):
    def test_cron_line_is_appended_once_and_existing_entries_pass_through(self):
        existing = "0 3 * * * something private\n"
        fake = FakeRun(crontab=existing)
        res = sk.install_cron(run=fake)
        self.assertEqual(res, {"ok": True, "before": 1, "after": 2, "added": True})
        self.assertTrue(fake.crontab.startswith(existing))
        self.assertEqual(fake.crontab.count(sk.MARKER), 1)
        self.assertNotIn("private", json.dumps(res))
        self.assertEqual(sk.install_cron(run=fake), {"ok": True, "before": 2, "after": 2, "added": False})
        empty = FakeRun(crontab=None)
        self.assertEqual(sk.install_cron(run=empty)["after"], 1)
        unterminated = FakeRun(crontab="0 3 * * * x")
        sk.install_cron(run=unterminated)
        self.assertEqual(unterminated.crontab.splitlines()[0], "0 3 * * * x")

    def test_boot_starts_herdr_then_a_tab_with_the_loop(self):
        fake = FakeRun(running=False, workspaces=())
        started = []

        class Starter:
            def __init__(self, argv, **kw):
                started.append((argv, kw["env"]["HERDR_SESSION"], kw["start_new_session"]))
                fake.running = True
        with tempfile.TemporaryDirectory() as tmp, patch.object(sk, "BASE", Path(tmp)):
            res = sk.boot("node8", run=fake, popen=Starter, sleep=lambda s: None, free=lambda n: True)
        self.assertEqual((res["ok"], res["pane"], res["workspace"]), (True, "w1:p9", "wnew"))
        self.assertEqual(started[0][0][1:], ["server"])
        self.assertEqual(started[0][1:], ("node8", True))
        run_call = [c for c in fake.calls if c[0][1:3] == ["pane", "run"]][0]
        self.assertTrue(run_call[0][-1].endswith("run-node.sh"))
        self.assertEqual({c[2] for c in fake.calls if c[0][0] != "crontab"}, {"node8"})

    def test_boot_leaves_a_running_bridge_alone(self):
        fake = FakeRun()
        res = sk.boot("node7", run=fake, free=lambda n: False)
        self.assertEqual(res, {"ok": True, "node": "node7", "already": True})
        self.assertEqual(fake.calls, [])

    def test_restart_loop_script_stops_on_lock_and_config_errors(self):
        self.assertIn("server_bridge.py run --node", sk.RUN_NODE_SH)
        self.assertIn("3) ", sk.RUN_NODE_SH)
        self.assertIn("2) ", sk.RUN_NODE_SH)
        res = subprocess.run(["bash", "-n"], input=sk.RUN_NODE_SH, text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        res = subprocess.run(["bash", "-n"], input=sk.BOOT_SH, text=True, capture_output=True)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
