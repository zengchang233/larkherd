"""Server bridge, credentials: server_bot_setup.py (Mac side) and remote_agent.lark_setup(file="server")."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROUTER = Path(__file__).resolve().parents[1] / "router"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(ROUTER))

import remote  # noqa: E402
import remote_agent as ra  # noqa: E402
import server_bot_setup as sbs  # noqa: E402

NEW_APP = "cli_bb112233445566aa77"
MAC_APP = "cli_macbotapp00000001"
SECRET = "Q" * 10 + "s3cr3tvalue" + "Z" * 11


class FakeLark:
    def __init__(self, code=0):
        self.code, self.calls = code, []

    def __call__(self, req, timeout=None):
        self.calls.append(json.loads(req.data))
        body = {"code": self.code, "tenant_access_token": "t-xyz" if self.code == 0 else None}
        resp = io.BytesIO(json.dumps(body).encode())
        resp.__enter__ = lambda *a: resp
        resp.__exit__ = lambda *a: False
        return resp


class AgentSideTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_server_file_is_separate_private_and_checked_first(self):
        lark = FakeLark()
        res = ra.lark_setup(self.home, {"app_id": NEW_APP, "app_secret": SECRET, "file": "server"}, urlopen=lark)
        self.assertEqual(res, {"ok": True, "path": "~/.config/lark-bridge/server-app.json"})
        self.assertEqual(lark.calls[0]["app_id"], NEW_APP)
        path = os.path.join(self.home, ".config", "lark-bridge", "server-app.json")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "lark-bridge", "app.json")))
        self.assertEqual(ra.load_credentials(self.home, "server")[0]["app_id"], NEW_APP)
        self.assertEqual(ra.load_credentials(self.home)[1], "no_lark_credentials")  # macbot's file untouched
        with patch.dict(os.environ, {ra.CRED_ENV: "server"}):
            self.assertEqual(ra.load_credentials(self.home)[0]["app_id"], NEW_APP)

    def test_wrong_secret_writes_nothing(self):
        res = ra.lark_setup(self.home, {"app_id": NEW_APP, "app_secret": SECRET, "file": "server"},
                            urlopen=FakeLark(code=10014))
        self.assertEqual(res, {"ok": False, "reason": "lark_auth_failed:10014"})
        self.assertFalse(os.path.exists(os.path.join(self.home, ".config", "lark-bridge")))

    def test_only_allowlisted_files(self):
        for bad in ("../../.ssh/authorized_keys", "/tmp/x", "app.json", "other"):
            lark = FakeLark()
            res = ra.lark_setup(self.home, {"app_id": NEW_APP, "app_secret": SECRET, "file": bad}, urlopen=lark)
            self.assertEqual(res, {"ok": False, "reason": "bad_input"}, bad)
            self.assertEqual(lark.calls, [])  # refused before anything leaves the host
        self.assertEqual(ra.load_credentials(self.home, "nope")[1], "lark_credentials_unreadable")

    def test_pairing_record_is_checked_and_private(self):
        res = ra.pairing_setup(self.home, {"salt": "a" * 32, "hash": "b" * 64, "expires": 2000}, now=1000)
        self.assertEqual(res, {"ok": True, "expires": 2000})
        path = os.path.join(self.home, ".config", "lark-bridge", "server-pairing.json")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(json.load(open(path))["attempts"], 0)
        for bad in ({"salt": "a" * 32, "hash": "b" * 64, "expires": 999}, {"salt": "a" * 32, "hash": "b" * 64,
                    "expires": 99999}, {"salt": "../x", "hash": "b" * 64, "expires": 2000},
                    {"salt": "a" * 32, "hash": "B" * 64, "expires": 2000}):
            self.assertEqual(ra.pairing_setup(self.home, bad, now=1000)["reason"], "bad_input", bad)

    def test_bootstrapped_setup_never_echoes_the_secret(self):
        cmd = [sys.executable, "-u", "-c", remote.BOOT]
        hello = (json.dumps({"op": "hello", "mode": "lark_setup", "file": "../x", "app_id": NEW_APP,
                             "app_secret": SECRET}) + "\n").encode()
        res = subprocess.run(cmd, input=remote.payload() + hello, capture_output=True, timeout=30)
        self.assertNotIn(b"s3cr3t", res.stdout + res.stderr)
        self.assertIn(b'"reason":"bad_input"', res.stdout)


class MacSideTests(unittest.TestCase):
    def fake(self, out=b'{"ev":"hello"}\n{"ok":true,"path":"~/.config/lark-bridge/server-app.json","ev":"result"}\n',
             rc=0, err=b""):
        seen = {}

        def run(cmd, input=None, capture_output=True, timeout=None, start_new_session=False):
            seen["cmd"], seen["input"] = cmd, input
            return subprocess.CompletedProcess(cmd, rc, out, err)
        return seen, run

    def test_secret_only_on_stdin_to_the_server_nodes_ssh_name(self):
        seen, run = self.fake()
        res = sbs.run("node8", NEW_APP, SECRET, run=run)
        self.assertEqual(res, {"ok": True, "path": "~/.config/lark-bridge/server-app.json"})
        self.assertEqual(seen["cmd"][:4], ["ssh", "-o", "BatchMode=yes", "node8-ssh"])
        self.assertNotIn("s3cr3t", " ".join(seen["cmd"]))
        head, _, rest = seen["input"].partition(b"\n")
        req = json.loads(rest[int(head.split()[1]):])
        self.assertEqual((req["mode"], req["file"], req["app_id"], req["app_secret"]),
                         ("lark_setup", "server", NEW_APP, SECRET))

    def test_unknown_host_and_gate_refusal(self):
        self.assertEqual(sbs.run("ext1", NEW_APP, SECRET)["reason"], "unknown_host:ext1")
        _, run = self.fake(out=b"", rc=126, err=b"gatectl: approval required: https://x code ABCD\n")
        res = sbs.run("node7", NEW_APP, SECRET, run=run)
        self.assertEqual(res["reason"], "gate:approval_required")
        self.assertIn("gatectl", sbs.explain(res, NEW_APP))
        self.assertNotIn("s3cr3t", json.dumps(res))

    def test_macbot_and_malformed_app_ids_are_refused_locally(self):
        with patch.object(sbs, "mac_app_id", return_value=MAC_APP):
            self.assertIsNone(sbs.check_app_id(NEW_APP))
            self.assertIn("Mac 上那个机器人", sbs.check_app_id(MAC_APP))
            for bad in ("", "cli_", "abc", SECRET, "cli_x y"):
                self.assertIsNotNone(sbs.check_app_id(bad), bad)

    def test_main_never_sends_a_bad_paste_and_never_prints_the_secret(self):
        calls = []
        with patch.object(sbs, "mac_app_id", return_value=MAC_APP), \
                patch.object(sbs, "run", side_effect=lambda *a, **k: calls.append(a) or {"ok": True, "path": "p"}), \
                patch("sys.stdin", io.StringIO(NEW_APP + "\n" + NEW_APP + "\n")), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(sbs.main([]), 2)  # pasted the App ID as the secret
        self.assertEqual(calls, [])
        self.assertIn("App ID", out.getvalue())
        with patch.object(sbs, "mac_app_id", return_value=MAC_APP), \
                patch.object(sbs, "run", side_effect=lambda *a, **k: calls.append(a) or {"ok": True,
                                                                                          "path": "~/x"}), \
                patch.object(sbs, "pair", return_value=("12345678", {"ok": True})) as pair, \
                patch("sys.stdin", io.StringIO(SECRET + "\n")), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(sbs.main(["--app-id", NEW_APP, "--host", "node9"]), 0)
        self.assertEqual(calls, [("node9", NEW_APP, SECRET, "lark")])
        pair.assert_called_once()
        self.assertNotIn("s3cr3t", out.getvalue())
        self.assertIn("✅", out.getvalue())
        self.assertIn("1234 5678", out.getvalue())

    def test_pairing_sends_only_the_salted_hash(self):
        seen, run = self.fake(out=b'{"ev":"hello"}\n{"ok":true,"expires":1,"ev":"result"}\n')
        code, res = sbs.pair("node7", run=run, now=1000)
        self.assertEqual((len(code), res["ok"]), (8, True))
        head, _, rest = seen["input"].partition(b"\n")
        req = json.loads(rest[int(head.split()[1]):])
        self.assertEqual(req["mode"], "server_pairing")
        self.assertNotIn(code, json.dumps(req))
        import server_pairing
        self.assertEqual(server_pairing.digest(req["salt"], code), req["hash"])
        self.assertEqual(req["expires"], 1000 + 30 * 60)
        _, refused = self.fake(out=b"", rc=126, err=b"gatectl: approval required: https://x code ABCD\n")
        self.assertEqual(sbs.pair("node7", run=refused)[0], None)

    def test_pair_only_never_asks_for_the_secret(self):
        with patch.object(sbs, "pair", return_value=("87654321", {"ok": True})), \
                patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(sbs.main(["--pair"]), 0)
        self.assertIn("8765 4321", out.getvalue())


if __name__ == "__main__":
    unittest.main()
