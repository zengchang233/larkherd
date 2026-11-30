"""The server front desk gets the Mac front desk's switchable engine, engine-colored cards, the bot menu labels and
/quota. Everything runs here with temporary folders and fake CLIs; nothing reaches ssh or Lark."""
import json
import os
import stat
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
import test_server_step2 as base  # noqa: E402  (its Tmp, Desk, FakeGM and LeaderDmTests fixture)

import common  # noqa: E402
import config  # noqa: E402
import frontdesk_engine as fde  # noqa: E402
import identity  # noqa: E402
import quota  # noqa: E402
import server_bridge as sb  # noqa: E402
import server_frontdesk as sf  # noqa: E402
import server_frontdesk_exec as sfx  # noqa: E402

FAKE_AGY = """#!%s
import json, os, sys, time
a = sys.argv[1:]
cid = a[a.index('--resume') + 1] if '--resume' in a else 'conv-new'
msg = json.loads(sys.stdin.read().strip().splitlines()[0])
assert msg.get('event') == 'user', msg
prompt = msg['message']['content']
rules = os.path.exists('GEMINI.md') and 'SERVER_ROUTER.md' in open('GEMINI.md').read()
rec = %r
seen = False
if rec:
    for _ in range(40):
        try:
            d = json.load(open(rec))
            if d.get('pid') == os.getpid() and d.get('kind') == 'agy' and d.get('process_start'):
                seen = True
                break
        except Exception:
            pass
        time.sleep(0.01)
print(json.dumps({'event': 'init', 'init': {'conversation_id': cid}}), flush=True)
print(json.dumps({'event': 'result', 'result': {'status': 'SUCCESS', 'conversation_id': cid,
      'response': 'agy:' + prompt[-6:] + ' rules=%%s record=%%s' %% (rules, seen),
      'duration_seconds': 1, 'num_turns': 1}}), flush=True)
"""

FAKE_CLAUDE = """#!%s
import json, os, sys, time
a = sys.argv[1:]
sid = a[a.index('--resume') + 1] if '--resume' in a else 'claude-new'
prompt = sys.stdin.read()
rec = %r
if rec:
    for _ in range(40):
        try:
            d = json.load(open(rec))
            if d.get('pid') == os.getpid() and d.get('kind') == 'claude' and d.get('process_start'):
                break
        except Exception:
            pass
        time.sleep(0.01)
print(json.dumps({'type': 'system', 'session_id': sid}), flush=True)
print(json.dumps({'type': 'result', 'result': 'claude:' + prompt[-6:], 'session_id': sid,
      'num_turns': 1}), flush=True)
"""


class Local:
    """A transport whose own node is the front desk node: turns run as local processes."""

    def __init__(self, epoch):
        self.me = "node7"
        self.nodes = ["node7"]
        self.epoch = epoch


class ServerDeskTests(base.Tmp):
    def setUp(self):
        import shutil
        import server_relay as relay
        super().setUp()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.fd = self.home / "fd"
        self.record = self.home / "frontdesk.process.json"
        for name, body in (("agy", FAKE_AGY), ("claude", FAKE_CLAUDE)):
            f = self.bin / name
            f.write_text(body % (sys.executable, str(self.record)))
            f.chmod(f.stat().st_mode | stat.S_IEXEC)
        shutil.copy2(Path(__file__).resolve().parents[1] / "router" / "server_frontdesk_exec.py",
                     self.home / "server_frontdesk_exec.py")
        manifest = {
            "version": 1,
            "claude_bin": str(self.bin / "claude"),
            "agy_bin": str(self.bin / "agy"),
            "workdir": str(self.fd),
            "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
        }
        sfx.secure_write_atomic(self.home / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest), mode=0o600)
        self.root = self.home / "server"
        epoch = f"node7:{os.getpid()}:sw1"
        relay.private_dir(self.root)
        sfx.secure_write_atomic(
            self.root / "leader.json",
            (json.dumps({"version": 1, "node": "node7", "pid": os.getpid(), "epoch": epoch,
                         "since": time.time(), "active": True}) + "\n").encode("utf-8"),
            mode=0o600, check_parent_private=True,
        )
        relay.write_heartbeat(self.root, "node7", leader=True, bus="running")
        self.patches = [patch.multiple(config, CLAUDE=str(self.bin / "claude"), AGY=str(self.bin / "agy"),
                                       WORKDIR=self.fd, FRONTDESK_KIND="claude", FRONTDESK_NODE="node7",
                                       SERVER_NODES={"node7": "h7"}, create=True),
                        patch.object(sf, "RECORD", self.record),
                        patch.object(sf, "HERE", self.home)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.state, self.logs = {"frontdesk": {"session_id": "claude-old", "fresh_next": False}}, []
        self.desk = sf.FrontDesk(self.state, lambda: None,
                                 sf.spawner(Local(epoch), "node7", root=self.root, log_path=self.home / "e.log"),
                                 node="node7", log=self.logs.append)

    def test_switch_back_and_forth_keeps_both_sessions(self):
        self.assertEqual(self.desk.run("问一下进度"), "claude:问一下进度")
        reply, new = self.desk.switch("agy", busy=False)
        self.assertEqual(new, "agy")
        self.assertIn("下一条消息起生效", reply)
        out = self.desk.run("派个活给甲")
        self.assertEqual(out, "agy:派个活给甲 rules=True record=True")  # server rules file, identity record live
        self.assertFalse(self.record.exists())  # removed when the turn ended
        desk = self.state["frontdesk"]
        self.assertEqual((desk["agy_conversation_id"], desk["session_id"]), ("conv-new", "claude-old"))
        self.assertIn("server_bridge.py sessions", (self.fd / fde.RULES_FILE).read_text())
        self.assertIn("Gemini", self.desk.status(0) + fde.LABEL["agy"])
        self.assertEqual(self.desk.switch("claude", busy=False)[1], "claude")
        self.assertEqual(self.desk.run("再问一次啊"), "claude:再问一次啊")  # resumes its own session
        self.assertEqual(self.desk.switch("agy", busy=False)[1], "agy")
        self.assertIn("--resume", self.desk.command("x"))
        self.assertEqual(self.desk.command("x")[self.desk.command("x").index("--resume") + 1], "conv-new")

    def test_new_resets_only_the_current_engine(self):
        self.state["frontdesk"].update(agy_conversation_id="conv-1", frontdesk_kind="agy")
        self.assertEqual(self.desk.new(), "agy")
        self.assertIsNone(self.state["frontdesk"]["agy_conversation_id"])
        self.assertEqual(self.state["frontdesk"]["session_id"], "claude-old")

    def test_switch_while_busy_waits_for_the_turn(self):
        reply, new = self.desk.switch("agy", busy=True)
        self.assertEqual(new, "agy")
        self.assertIn("当前这一轮做完后生效", reply)
        self.assertEqual(self.desk.switch("bogus", busy=False), ("用法：/frontdesk agy 或 /frontdesk claude；不带参数看当前引擎。",
                                                                None))

    def test_model_labels_follow_the_settings(self):
        with patch.multiple(config, FRONTDESK_AGY_MODEL="gemini-4-neon", FRONTDESK_MODEL="claude-opus-5-5",
                            create=True):
            self.assertEqual(fde.title("agy", sf.model_of("agy")[0]), "Gemini · 4 Neon")
            self.assertEqual(fde.title("claude", sf.model_of("claude")[0]), "Claude · Opus 5.5")


class ExecTests(base.Tmp):
    def test_agy_print_turns_are_allowed_too(self):
        home = str(self.home)
        manifest = {
            "version": 1,
            "claude_bin": home + "/bin/claude",
            "agy_bin": home + "/bin/agy",
            "workdir": home + "/fd",
            "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
        }
        # Reversed: /x/bin/agy from request argv is rejected; legal agy uses manifest binary only
        for bad in (
            {"mode": "frontdesk_turn", "argv": ["/x/bin/agy", "-p", "hi"], "cwd": home + "/fd"},
            {"mode": "frontdesk_turn", "argv": ["agy", "--resume", "x"], "cwd": home + "/fd"},
            {"mode": "frontdesk_turn", "argv": ["agyx", "-p", "x"], "cwd": home + "/fd"},
        ):
            self.assertFalse(sfx.validate_request(bad)[0], bad)
        req = {
            "version": 1,
            "op": "hello",
            "mode": "frontdesk_turn",
            "kind": "agy",
            "prompt": "hi",
            "options": {"permission_mode": "bypass", "model": "gemini-4-neon", "effort": "xhigh",
                        "rules_text": "# rules\n"},
        }
        ok, norm, why = sfx.validate_request(req)
        self.assertTrue(ok, why)
        argv, _, _, err = sfx.build_engine_argv(norm, manifest, home=home, check_executable=False)
        self.assertEqual(err, "")
        self.assertEqual(argv[0], home + "/bin/agy")
        self.assertNotIn("-p", argv)
        self.assertNotIn("hi", argv)
        self.assertEqual(argv[1:5], ["--input-format", "stream-json", "--output-format", "stream-json"])
        self.assertIn("--model", argv)

    def test_record_written_and_only_its_own_removed(self):
        path = str(self.home / "rec.json")
        snap = lambda pid: {"pid": pid, "uid": os.getuid(), "comm": "agy", "process_start": "test:100"}
        rec = sfx.write_record(4242, str(self.home / "fd"), kind="agy", path=path, host="node7", snapshot_fn=snap)
        self.assertEqual((rec["version"], rec["host"], rec["pid"], rec["process_start"], rec["kind"], rec["comm"]),
                         (1, "node7", 4242, "test:100", "agy", "agy"))
        self.assertEqual(oct(Path(path).stat().st_mode & 0o777), "0o600")
        # Any mismatch in (host, pid, process_start, kind) refuses to delete the active record
        for wrong in (("node8", 4242, "test:100", "agy"), ("node7", 9999, "test:100", "agy"),
                      ("node7", 4242, "test:200", "agy"), ("node7", 4242, "test:100", "claude")):
            self.assertFalse(sfx.drop_record(wrong, path=path))
            self.assertTrue(Path(path).exists())
        self.assertTrue(sfx.drop_record(sfx.record_token(rec), path=path))
        self.assertFalse(Path(path).exists())

    def test_identity_ignores_a_record_from_another_host(self):
        import socket
        path = self.home / "rec.json"
        snap = lambda pid: {"pid": pid, "uid": os.getuid(), "comm": "agy", "process_start": "test:77"}
        path.write_text(json.dumps({"version": 1, "pid": 77, "kind": "agy", "cwd": "/h/fd", "comm": "agy",
                                    "process_start": "test:77", "host": "elsewhere"}))
        self.assertIsNone(identity._frontdesk_at(77, path, lambda pid: "agy", snapshot=snap))
        path.write_text(json.dumps({"version": 1, "pid": 77, "kind": "agy", "cwd": "/h/fd", "comm": "agy",
                                    "process_start": "test:77", "host": socket.gethostname()}))
        self.assertEqual(identity._frontdesk_at(77, path, lambda pid: "agy", snapshot=snap)["cwd"], "/h/fd")


class LeaderMenuTests(base.LeaderDmTests):
    def tearDown(self):  # stop the leader's threads before the temporary folder goes
        self.stop.set()
        time.sleep(0.2)
        super().tearDown()

    def test_menu_labels_switch_and_show_the_engine_in_color(self):
        self.paired()
        self.dm("om_m1", "当前模型")
        self.dm("om_m2", "切到 Gemini")
        self.dm("om_m3", "/frontdesk claude")
        self.assertEqual(self.desk.switched, ["", "agy", "claude"])
        colors = [c["header"]["template"] for c in self.cards]
        self.assertEqual(colors, ["orange", "blue", "orange"])  # each reply in the engine it names
        notes = [c["body"]["elements"][-1]["text"]["content"] for c in self.cards]
        self.assertTrue(notes[0].startswith("当前前台") and notes[1].startswith("前台已切换"))
        self.assertEqual(self.desk.ran, [])  # none of them went to the front desk as a task

    def test_quota_from_menu_and_both_commands(self):
        self.paired()
        fake = {"claude": {"ok": True, "rows": [{"label": "本周（全部模型）", "used": 19, "reset": "Dec 2"}]},
                "codex": {"ok": False, "why": "没回应"}, "agy": {"ok": False, "why": "没装"}}
        with patch.object(quota, "collect", return_value=fake):
            for i, text in enumerate(("额度", "/quota", "/usage")):
                self.dm(f"om_q{i}", text)
            deadline = time.time() + 5
            while len([c for c in self.cards if c["header"]["template"] == "purple"]) < 3 and time.time() < deadline:
                time.sleep(0.05)
        quota_cards = [c for c in self.cards if c["header"]["template"] == "purple"]
        self.assertEqual(len(quota_cards), 3)
        self.assertIn("本周（全部模型）：已用 19%", quota_cards[0]["body"]["elements"][0]["content"])
        self.assertEqual(self.desk.ran, [])

    def test_ack_and_reply_cards_and_text_fallback(self):
        self.paired()
        self.desk.engine = "agy"
        self.dm("om_t1", "帮我看看")
        deadline = time.time() + 5
        while ("前台回复：帮我看看", "ou_me") not in self.sent and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual([c["header"]["template"] for c in self.cards][:2], ["blue", "blue"])
        with patch.object(common, "send_card", return_value=(None, "refused")):
            self.lead.say_fd("长" * 9000, "claude")
        self.assertTrue(self.sent[-1][0].startswith("【Claude"))
        head = f"【{fde.title('claude', sf.model_of('claude')[0])}】\n"
        self.assertEqual(self.sent[-1][0], head + "长" * 9000)  # the whole text, once

    def test_menu_text_from_someone_else_is_ignored(self):
        self.paired()
        self.assertEqual(self.dm("om_x", "切到 Gemini", sender="ou_other"), "not_owner")
        self.assertEqual(self.desk.switched, [])


class ConfigTests(base.Tmp):
    def test_server_config_carries_agy_and_the_users_time_zone(self):
        class Mac:
            APP_ID, BOT_NAME, DISPLAY_TZ = "cli_macapp000001", "macbot", "Region/City"
            FRONTDESK_AGY_MODEL, FRONTDESK_KIND = "gemini-4-neon", "claude"
        text = sb.render_config("cli_srvapp000001", {"node7": "host-a"}, mac=Mac)
        self.assertIn('AGY = str(_HOME / ".local/bin/agy")', text)
        self.assertIn("DISPLAY_TZ = 'Region/City'", text)
        self.assertIn("FRONTDESK_AGY_MODEL = 'gemini-4-neon'", text)
        compile(text, "config.py", "exec")

    def test_local_time_zone_name_from_the_link(self):
        zones = self.home / "usr" / "share" / "zoneinfo" / "Region"
        zones.mkdir(parents=True)
        (zones / "City").write_text("TZif")
        link = self.home / "localtime"
        link.symlink_to(zones / "City")
        self.assertEqual(sb.local_tz_name(str(link)), "Region/City")
        (self.home / "plain").write_text("x")
        self.assertEqual(sb.local_tz_name(str(self.home / "plain")), "")


class QuotaTimeZoneTests(unittest.TestCase):
    def test_times_shown_in_the_users_zone(self):
        with patch.object(config, "DISPLAY_TZ", "UTC", create=True):
            self.assertEqual(quota._when(0), "01-01 00:00")
            self.assertEqual(quota._env().get("TZ"), "UTC")
            rows = quota.parse_agy("Gemini Models\tWeekly Limit Remaining\t99%\t2026-12-01T07:14:00Z\n")
            self.assertEqual(rows[0]["reset"], "12-01 07:14")
        with patch.object(config, "DISPLAY_TZ", "", create=True):
            self.assertNotEqual(quota._env().get("TZ"), "UTC") if os.environ.get("TZ") != "UTC" else None


if __name__ == "__main__":
    unittest.main()
