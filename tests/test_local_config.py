"""Everything site-specific comes from the local config: the example files work, a missing clusters.json is
safe on the Mac and stops the server bridge, speech-to-text is a pluggable module, and the ssh access gate is optional
(plain ssh without it)."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
ROUTER = _bootstrap.ROUTER

import access_gate  # noqa: E402
import clusters  # noqa: E402
import common  # noqa: E402
import config  # noqa: E402
import remote  # noqa: E402
import remote_backend  # noqa: E402
import server_bridge as sb  # noqa: E402
import server_link  # noqa: E402
import server_relay as relay  # noqa: E402
import voice  # noqa: E402


class MissingClusters(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        saved = clusters.FILE
        clusters.FILE = Path(self.tmp.name) / "clusters.json"  # does not exist
        clusters._cache.clear()

        def restore():
            clusters.FILE = saved
            clusters._cache.clear()
        self.addCleanup(restore)

    def test_the_mac_owns_nothing_and_never_connects(self):
        self.assertEqual(clusters.safe_owned("mac"), [])
        with patch.object(config, "REMOTE_HOSTS", None, create=True):
            self.assertEqual(remote.hosts(), {})
        self.assertFalse(server_link.owned_by_server("node8/x"))
        res = server_link.request({"kind": "sessions"}, run=lambda *a, **k: self.fail("ssh started"))
        self.assertEqual(res, {"ok": False, "reason": "no_server_entry"})
        ns = {}
        exec(compile((ROUTER / "config.example.py").read_text(), "config.py", "exec"), ns)
        self.assertEqual(ns["REMOTE_GROUPS"], [])

    def test_the_server_bridge_refuses_to_start_and_says_what_to_copy(self):
        err = io.StringIO()
        with patch.object(sb, "run_node", side_effect=AssertionError("started")), \
                patch.object(common, "log", lambda m: None), redirect_stderr(err):
            self.assertEqual(sb.main(["run", "--node", "node7"]), 2)
        self.assertIn("clusters.example.json", err.getvalue())
        self.assertIn("clusters_missing", err.getvalue())

    def test_a_broken_file_is_a_problem_too(self):
        clusters.FILE.write_text('{"c": {"hosts": {}, "reach": {}, "groups_by": "server"}}')
        self.assertTrue(clusters.problem().startswith("no_hosts"))


class ExampleFiles(unittest.TestCase):
    def test_example_clusters_file_is_valid(self):
        path = ROUTER / "clusters.example.json"
        self.assertEqual(sorted(clusters.load(path)), ["cluster-a", "cluster-b"])
        self.assertEqual(clusters.gateways(path), {"cluster-b-gpu-1": "node1"})
        self.assertIn("_doc", json.loads(path.read_text()))

    def test_the_tests_run_on_the_example_config(self):
        self.assertTrue(getattr(config, "__test_config__", False))
        self.assertEqual(clusters.FILE, Path(_bootstrap.HERE) / "clusters.test.json")

    def test_rendered_server_config_carries_the_local_site_values(self):
        mac = type("Mac", (), {"APP_ID": "cli_macbotapp00000001", "BOT_NAME": "mybot",
                               "ACCESS_GATE": {"prefix": "gatectl:", "refused_exit": 126}})
        text = sb.render_config("cli_serverbotapp00002", {"node7": "h-node7", "node9": "h-node9"}, mac=mac)
        ns = {}
        with patch("socket.gethostname", return_value="h-node9"):
            exec(compile(text, "config.py", "exec"), ns)
        self.assertEqual((ns["MAC_APP_ID"], ns["MAC_BOT_NAME"], ns["ASR_MODULE"]), ("cli_macbotapp00000001", "mybot", ""))
        self.assertEqual(ns["ACCESS_GATE"], {"prefix": "gatectl:", "refused_exit": 126})
        self.assertEqual(ns["FRONTDESK_NODE"], "node7")  # the gateway node of tests/clusters.test.json
        with self.assertRaises(ValueError):
            sb.render_config("cli_macbotapp00000001", {"node7": "h-node7"}, mac=mac)

    def test_extra_path_comes_first(self):
        import autostart
        with patch.object(config, "EXTRA_PATH", ["/opt/py/bin"], create=True):
            self.assertEqual(autostart._extra_path(), ["/opt/py/bin"])
        with patch.object(config, "EXTRA_PATH", [], create=True):
            self.assertEqual(autostart._extra_path(), [])


class SpeechToText(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        Path(self.tmp.name, "fake_asr_mod.py").write_text(
            "seen = []\ndef transcribe(path):\n    seen.append(str(path))\n    return '  你好  '\n")
        sys.path.insert(0, self.tmp.name)
        self.addCleanup(sys.path.remove, self.tmp.name)
        self.addCleanup(sys.modules.pop, "fake_asr_mod", None)

    def test_the_configured_module_transcribes(self):
        wav = Path(self.tmp.name, "a.wav")
        wav.write_bytes(b"RIFF")
        with patch.object(config, "ASR_MODULE", "fake_asr_mod"):
            self.assertEqual(voice.transcribe_wav(wav), "你好")
            with patch.object(voice, "download", return_value=(Path(self.tmp.name, "m.opus"), 900)), \
                    patch.object(voice, "to_wav", return_value=wav):
                self.assertEqual(voice.transcribe_message("om_1"), "你好")
        import fake_asr_mod
        self.assertEqual(fake_asr_mod.seen, [str(wav), str(wav)])

    def test_without_a_module_voice_is_off(self):
        with patch.object(config, "ASR_MODULE", ""), self.assertRaises(RuntimeError) as cm:
            voice.transcribe_wav("x.wav")
        self.assertIn("ASR_MODULE", str(cm.exception))

    def test_its_key_file_is_masked(self):
        key = Path(self.tmp.name, "asr.key")
        key.write_text("zzasr-secret-value-456\n")
        with patch.object(config, "ASR_KEY_FILE", str(key)), patch.object(config, "REDACT_FILES", [], create=True):
            common._exact_cache["mtime"] = None
            self.assertEqual(common.redact("a zzasr-secret-value-456 b"), "a [已隐藏] b")
        common._exact_cache["mtime"] = None


class AccessGate(unittest.TestCase):
    def test_without_a_gate_ssh_is_plain(self):
        calls = []
        with patch.object(config, "ACCESS_GATE", {}):
            self.assertEqual(remote.classify(126, "gatectl: approval required: open the portal")[0], None)
            self.assertFalse(access_gate.is_refusal_line("gatectl: approval required"))
            self.assertIsNone(access_gate.command("renew"))
            self.assertIsNone(access_gate.auth_time(run=lambda *a, **k: calls.append(a)))
            t = relay.Transport(Path(tempfile.gettempdir()), "node7", ["node7"], gateways={"ext1-ssh": "node7"})
            with self.assertRaises(ValueError):
                t.gate_command("renew")
        self.assertEqual(calls, [])

    def test_kinds_come_from_the_configured_needles_in_order(self):
        self.assertEqual(remote.classify(255, "x\ngatectl: approval required: https://portal/a\n"),
                         ("approval_required", "gatectl: approval required: https://portal/a"))
        self.assertEqual(remote.classify(126, "gatectl: client outdated")[0], "client_outdated")
        self.assertEqual(remote.classify(126, "gatectl: something new")[0], "refused")
        self.assertEqual(remote.classify(126, "no prefix line at all")[0], "refused")  # refused_exit alone
        self.assertIsNone(remote.classify(255, "Connection reset by peer")[0])

    def test_configured_wording_replaces_the_generic_text(self):
        gate = dict(config.ACCESS_GATE, notices={"renew_required": "R {host} {line}"},
                    server_notices={"refused": "S {gw} {host} {again}"}, renew_reply="done?")
        with patch.object(config, "ACCESS_GATE", gate):
            self.assertEqual(remote_backend.gate_notices()["renew_required"], "R {host} {line}")
            self.assertIn("gatectl", remote_backend.gate_notices()["blocked"])  # generic, named after the gate
            s = sb.server_notices()["refused"]
            self.assertTrue(s.startswith("S ") and "{host}" in s and "{gw}" not in s and "只试这一次" in s)
            self.assertEqual(access_gate.renew_reply(), "done?")


if __name__ == "__main__":
    unittest.main()
