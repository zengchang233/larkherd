"""Server bridge, step 2 (no bot needed): pairing, the server front desk, spawn through the relay, the
/input default. Everything runs here with temporary folders; nothing reaches ssh or Lark."""
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROUTER = Path(__file__).resolve().parents[1] / "router"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(ROUTER))

import common  # noqa: E402
import config  # noqa: E402
import groups  # noqa: E402
import quoted  # noqa: E402
import remote  # noqa: E402
import remote_agent as ra  # noqa: E402
import server_bridge as sb  # noqa: E402
import server_frontdesk as sf  # noqa: E402
import server_frontdesk_exec as sfx  # noqa: E402
import server_pairing as sp  # noqa: E402
import server_relay as relay  # noqa: E402
import testdirs  # noqa: E402

NODES = ["node7", "node8", "node9"]


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()


class PairingTests(Tmp):
    def code(self, now=1000.0):
        code, rec = sp.issue(now)
        res = ra.pairing_setup(str(self.home), rec, now=now)
        self.assertTrue(res["ok"])
        return code

    def desk(self, now):
        return sp.Desk(self.home, clock=lambda: now[0])

    def test_right_code_pairs_once_and_leaves_only_the_owner_file(self):
        now = [1000.0]
        code = self.code()
        outcome, reply = self.desk(now).check("ou_me", "oc_dm", sp.shown(code))
        self.assertEqual((outcome, reply), ("paired", sp.PAIRED))
        owner = self.home / sp.OWNER
        self.assertEqual(json.loads(owner.read_text())["open_id"], "ou_me")
        self.assertEqual(stat.S_IMODE(os.stat(owner).st_mode), 0o600)
        self.assertFalse((self.home / sp.PAIRING).exists())
        self.assertEqual(sp.read_owner(self.home), "ou_me")
        # Consumed code cannot pair another sender; already_paired reports the committed owner.
        out2, rep2, own2 = self.desk(now).check_with_owner("ou_other", "oc_x", code)
        self.assertEqual((out2, rep2, own2), ("already_paired", None, "ou_me"))

    def test_wrong_expired_and_spent_codes_all_get_the_same_answer(self):
        now = [1000.0]
        code = self.code()
        desk = self.desk(now)
        wrong = "0" * 8 if code != "0" * 8 else "1" * 8
        replies = set()
        for _ in range(sp.MAX_ATTEMPTS):
            now[0] += sp.REPLY_EVERY
            outcome, reply = desk.check("ou_x", "oc_dm", wrong)
            self.assertEqual(outcome, "wrong")
            replies.add(reply)
        # 6th try by ou_x is refused before comparison and does not consume another global attempt
        now[0] += sp.REPLY_EVERY
        self.assertEqual(desk.check("ou_x", "oc_dm", wrong), ("wrong", sp.NEUTRAL))
        self.assertEqual(json.loads((self.home / sp.PAIRING).read_text())["attempts"], sp.MAX_ATTEMPTS)
        # Five wrong guesses by ou_x must NOT invalidate the owner's correct code
        now[0] += sp.REPLY_EVERY
        self.assertEqual(desk.check("ou_me", "oc_dm", code), ("paired", sp.PAIRED))
        self.assertEqual(sp.read_owner(self.home), "ou_me")
        self.assertEqual(replies, {sp.NEUTRAL})
        # Fresh unpaired home for expired code check
        home2 = self.home / "expired_case"
        home2.mkdir()
        later, rec2 = sp.issue(5000.0)
        self.assertTrue(ra.pairing_setup(str(home2), rec2, now=5000.0)["ok"])
        now2 = [5000.0 + sp.VALID_FOR + 1]
        self.assertEqual(sp.Desk(home2, clock=lambda: now2[0]).check("ou_me", "oc_dm", later), ("wrong", sp.NEUTRAL))
        self.assertFalse((home2 / sp.OWNER).exists())

    def test_answers_are_spaced_and_shapes_are_strict(self):
        now = [1000.0]
        desk = self.desk(now)
        self.assertEqual(desk.check("ou_x", "oc_dm", "你好"), ("not_code", sp.NOT_PAIRED))
        self.assertEqual(desk.check("ou_x", "oc_dm", "你好")[1], None)  # within REPLY_EVERY: quiet
        self.assertEqual(desk.check("bot", "oc_dm", "12345678"), ("no_sender", None))
        self.assertEqual(sp.normalize("１２３４-５６７８"), "12345678")
        self.assertEqual(sp.normalize(" 1234 5678 "), "12345678")
        for bad in ("1234567", "123456789", "12345678 please", "abcd5678", ""):
            self.assertIsNone(sp.normalize(bad), bad)


class ExecTests(Tmp):
    def test_only_claude_print_turns_inside_home(self):
        home = str(self.home)
        manifest = {
            "version": 1,
            "claude_bin": home + "/bin/claude",
            "agy_bin": home + "/bin/agy",
            "workdir": home + "/fd",
            "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
        }
        # Legacy argv/cwd requests must always fail even when basename and cwd look plausible
        for legacy in (
            {"mode": "frontdesk_turn", "argv": ["/x/bin/claude", "-p", "hi"], "cwd": home + "/fd"},
            {"mode": "frontdesk_turn", "argv": ["bash", "-p", "x"], "cwd": home + "/fd"},
            {"mode": "frontdesk_turn", "argv": ["claude", "--resume", "x"], "cwd": home + "/fd"},
            {"mode": "frontdesk_turn", "argv": ["claude", "-p"], "cwd": "/etc"},
            {"mode": "send", "argv": ["claude", "-p"], "cwd": home + "/fd"},
            {"version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude", "prompt": "hi",
             "options": {}, "argv": ["/x/bin/claude", "-p", "hi"]},
        ):
            self.assertFalse(sfx.validate_request(legacy)[0], legacy)
        # Positive case uses ONLY the manifest binary and a typed v1 request
        req = {
            "version": 1,
            "op": "hello",
            "mode": "frontdesk_turn",
            "kind": "claude",
            "prompt": "hi",
            "options": {"permission_mode": "bypass", "fresh_next": False},
        }
        ok, norm, why = sfx.validate_request(req)
        self.assertTrue(ok, why)
        argv, workdir, _, err = sfx.build_engine_argv(norm, manifest, home=home, check_executable=False)
        self.assertEqual(err, "")
        self.assertEqual(argv[:3], [home + "/bin/claude", "-p", "--output-format"])
        self.assertNotIn("hi", argv)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertEqual(os.path.realpath(workdir), os.path.realpath(home + "/fd"))


FAKE_CLAUDE = """#!%s
import json, sys
prompt = sys.stdin.read()
print(json.dumps({"type": "system", "session_id": "sess-1"}), flush=True)
print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "想一下"}]}}), flush=True)
print(json.dumps({"type": "result", "result": "答：" + prompt, "session_id": "sess-1"}), flush=True)
"""


def _write_active_leader(root: Path, node: str, epoch: str):
    relay.private_dir(root)
    rec = {"version": 1, "node": node, "pid": os.getpid(), "epoch": epoch, "since": time.time(), "active": True}
    sfx.secure_write_atomic(root / "leader.json", (json.dumps(rec) + "\n").encode("utf-8"),
                            mode=0o600, check_parent_private=True)


class FrontDeskTests(Tmp):
    def desk(self, spawn):
        self.state = {}
        self.saves = []
        return sf.FrontDesk(self.state, lambda: self.saves.append(1), spawn, node="node7", log=lambda m: None)

    def test_turn_through_the_relay_with_the_fixed_exec_entrypoint(self):
        import shutil
        bin_dir = self.home / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "claude"
        fake.write_text(FAKE_CLAUDE % sys.executable)
        fake.chmod(0o755)
        exec_dir = self.home / "exec"
        exec_dir.mkdir(mode=0o700)
        shutil.copy2(ROUTER / "server_frontdesk_exec.py", exec_dir / "server_frontdesk_exec.py")
        shutil.copy2(ROUTER / "remote_agent.py", exec_dir / "remote_agent.py")
        manifest = {
            "version": 1,
            "claude_bin": str(fake),
            "agy_bin": str(bin_dir / "agy"),
            "workdir": str(self.home / "frontdesk"),
            "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
        }
        sfx.secure_write_atomic(exec_dir / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest), mode=0o600)
        root = self.home / "server"
        stop = threading.Event()
        epoch = f"node8:{os.getpid()}:fd1"
        _write_active_leader(root, "node8", epoch)
        relay.write_heartbeat(root, "node7", leader=False, bus="stopped")
        relay.write_heartbeat(root, "node8", leader=True, bus="running")
        r = relay.Relay(
            root, "node7",
            argv=lambda: [sys.executable, "-u", "-c", remote.BOOT],
            nodes=NODES, owned_hosts={n: n for n in NODES}, frontdesk_node="node7",
            poll_every=0.03,
        )
        with patch.object(relay, "HERE", exec_dir):
            rt = threading.Thread(target=r.serve, args=(stop,), daemon=True)
            rt.start()
            try:
                transport = relay.Transport(root, "node8", NODES, poll_every=0.03, epoch=epoch)
                with patch.dict(os.environ, {"HOME": str(self.home)}), \
                        patch.multiple(config, CLAUDE=str(fake), WORKDIR=self.home / "frontdesk",
                                       FRONTDESK_NODE="node7", SERVER_NODES={n: n for n in NODES}, create=True):
                    desk = self.desk(sf.spawner(transport, "node7", root))
                    self.assertEqual(desk.run("你好"), "答：你好")
                    self.assertEqual(self.state["frontdesk"]["session_id"], "sess-1")
                    self.assertIn("--resume", desk.command("下一条"))
                    self.assertTrue((self.home / "frontdesk").is_dir())
            finally:
                stop.set()
                rt.join(5)

    def test_node_down_cancel_and_errors(self):
        import io
        root = self.home / "server"
        epoch = f"node8:{os.getpid()}:fd2"
        _write_active_leader(root, "node8", epoch)
        relay.write_heartbeat(root, "node8", leader=True, bus="running")
        transport = relay.Transport(root, "node8", NODES, epoch=epoch)
        with patch.multiple(config, FRONTDESK_NODE="node7", SERVER_NODES={n: n for n in NODES}, create=True):
            desk = self.desk(sf.spawner(transport, "node7", root))
            self.assertIn("node7 现在没有响应", desk.run("x"))

        class Proc:
            def __init__(self, lines):
                self.lines, self.killed = list(lines), False
                self.stdin = io.BytesIO()

            @property
            def stdout(self):
                return self

            def readline(self):
                return self.lines.pop(0) if self.lines else b""

            def wait(self):
                return 2

            def kill(self):
                self.killed = True
        bad = self.desk(lambda req: Proc([b'{"type": "bridge_error", "code": "bad_request"}\n']))
        self.assertIn("bad_request", bad.run("x"))
        holder = {}

        def slow(req):
            holder["p"] = Proc([])
            return holder["p"]
        d = self.desk(slow)
        d.proc = Proc([])
        self.assertTrue(d.cancel())
        self.assertTrue(d.proc.killed)
        self.assertIn("空闲", self.desk(slow).status(2))

    def test_command_uses_server_settings_and_the_server_rules(self):
        desk = self.desk(None)
        with patch.multiple(config, CLAUDE="/h/.local/bin/claude", FRONTDESK_MODEL="claude-opus-5-5",
                            FRONTDESK_EFFORT="xhigh", create=True):
            cmd = desk.command("hi")
        self.assertEqual(cmd[:3], ["/h/.local/bin/claude", "-p", "--output-format"])
        self.assertNotIn("hi", cmd)
        self.assertNotIn("--append-system-prompt", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        system = desk.engine("claude").system
        self.assertIn("SERVER_ROUTER.md", system)
        self.assertIn("服务器上", system)
        self.assertNotIn("--resume", cmd)
        self.assertTrue((ROUTER / "SERVER_ROUTER.md").exists())


class FakeGM:
    def __init__(self):
        self.groups = {"node8/alpha": {"status": "active", "remote": True}}

        class A:
            @staticmethod
            def list_agents():
                return [{"workspace_id": "node8", "name": "alpha", "agent": "claude", "agent_status": "idle",
                         "session_info": {"cwd": "/hm/u/a"}, "bare": False}]
        self.adapter = A()

    def sync(self, force=False):
        pass

    tail = asks = save = sync

    def catch_up(self, since_ms, seen):
        pass

    def handle(self, ev):
        return True

    def list_text(self):
        return "群列表"

    def set_grouped(self, name, on):
        return f"{name}:{on}"


class Desk:
    def __init__(self):
        self.ran, self.cancelled, self.engine, self.kind, self.switched = [], False, "claude", None, []

    def current_kind(self):
        return self.engine

    def switch(self, arg, busy):
        self.switched.append(arg)
        if arg and arg != self.engine:
            self.engine = arg
            return f"切到 {arg}", arg
        return f"当前 {self.engine}", None

    def run(self, text):
        self.ran.append(text)
        return "前台回复：" + text

    def busy(self):
        return ""

    def status(self, queued):
        return f"空闲。排队 {queued} 条。"

    def cancel(self):
        return False

    def new(self):
        self.ran.append("<new>")
        return self.engine


class LeaderDmTests(Tmp):
    def setUp(self):
        super().setUp()
        self.patches = [patch.multiple(config, APP_ID="cli_bb112233445566aa77", USER_OPEN_ID="", create=True,
                                       REMOTE_HOSTS={n: n for n in NODES}),
                        patch.object(common, "USER_OPEN_ID", ""),
                        patch.object(sb, "STATE", self.home / "server_state.json"),
                        patch.object(sb, "SESSIONS", self.home / "server_sessions.json"),
                        patch.object(sb, "HERE", self.home)]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)
        self.sent, self.cards = [], []
        p = patch.object(common, "send", side_effect=lambda text, **kw: self.sent.append((text, kw.get("user_id"))))
        p.start()
        self.addCleanup(p.stop)

        def card(c, **kw):  # a card's body counts as what was said; the card itself is kept for its color
            self.cards.append(c)
            self.sent.append((c["body"]["elements"][0]["content"], kw.get("user_id")))
            return "om_card", ""
        p = patch.object(common, "send_card", side_effect=card)
        p.start()
        self.addCleanup(p.stop)
        self.stop = threading.Event()
        self.gm, self.desk = FakeGM(), Desk()
        self.lead = sb.Leader("node7", NODES, self.home / "server", stop=self.stop, transport=None,
                              log=lambda m: None, build=lambda t, s, l, o=None: self.gm,
                              pairing=sp.Desk(self.home), frontdesk=lambda: self.desk,
                              groups_store=self.home / "groups.json",
                              remote_state_path=self.home / "remote_state.json",
                              style_state_path=self.home / "group_style.json")

    def tearDown(self):
        try:
            self.lead.quiesce()
        finally:
            super().tearDown()

    def dm(self, mid, text, sender="ou_me", mtype="text", reply_to=None):
        ev = {"message_id": mid, "chat_type": "p2p", "sender_id": sender, "chat_id": "oc_dm", "message_type": mtype,
              "content": text}
        return self.lead.route(dict(ev, reply_to=reply_to) if reply_to else ev)

    def test_pairing_then_owner_only_front_desk(self):
        self.lead.claim()
        code, rec = sp.issue()
        ra.pairing_setup(str(self.home), rec)
        self.assertEqual(self.dm("om_1", "派个活"), "not_owner")  # unpaired: only the hint
        self.assertIsNone(self.lead.gm)
        self.assertEqual(self.dm("om_2", code), "paired")
        self.assertEqual((self.lead.owner, config.USER_OPEN_ID, common.USER_OPEN_ID), ("ou_me",) * 3)
        self.assertIs(self.lead.gm, self.gm)  # groups on right away
        self.assertEqual(self.sent[-1], (sp.PAIRED, "ou_me"))
        self.assertEqual(self.dm("om_3", "/ping", sender="ou_stranger"), "not_owner")
        self.assertEqual(self.dm("om_4", "看下 node8 上的日志"), "dm")
        deadline = time.time() + 5
        while not self.desk.ran and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.desk.ran, ["看下 node8 上的日志"])
        while ("前台回复：看下 node8 上的日志", "ou_me") not in self.sent and time.time() < deadline:
            time.sleep(0.05)
        self.assertIn(("收到，开始处理。", "ou_me"), self.sent)
        self.assertIn(("前台回复：看下 node8 上的日志", "ou_me"), self.sent)
        self.assertEqual(self.dm("om_4", "看下 node8 上的日志"), "seen")

    def paired(self):
        lb = self.home / ".config" / "lark-bridge"
        lb.mkdir(parents=True, exist_ok=True)
        os.chmod(lb, 0o700)
        owner_file = lb / "server-owner.json"
        sfx.secure_write_atomic(
            owner_file,
            (json.dumps({"version": 1, "open_id": "ou_me", "chat_id": "oc_dm", "paired_at": 1000}) + "\n").encode(),
            mode=0o600, check_parent_private=True,
        )
        self.lead._reload_owner_dormant()
        if not self.lead._claimed:
            self.lead.claim()
        self.lead.start_owner_side()

    def test_a_forwarded_card_and_the_text_quoting_it_reach_the_front_desk_together(self):
        import test_quoted
        self.paired()
        api = test_quoted.FakeApi({"om_fw": test_quoted.card_item("om_fw")})
        self.lead.dm_quotes = quoted.DmQuotes(self.lead.say, log=lambda m: None, api=api, timer=test_quoted.FakeTimer)
        self.assertEqual(self.dm("om_fw", "", mtype="interactive"), "dm")
        self.assertEqual(self.dm("om_q", "这个要选哪个？", reply_to="om_fw"), "dm")
        deadline = time.time() + 5
        while not self.desk.ran and time.time() < deadline:
            time.sleep(0.05)
        ran = self.desk.ran[0]
        self.assertTrue(ran.startswith("这个要选哪个？\n\n【用户转发来的卡片，上面的话是引用它说的。"))
        self.assertIn("🔴 要你处理 · node8/alpha", ran)
        texts = [t for t, _ in self.sent]
        self.assertFalse(any("收到的是 interactive" in t for t in texts))

    def test_commands_and_unsupported_messages(self):
        self.paired()
        self.dm("om_a", "/status")
        self.dm("om_b", "/new")
        self.dm("om_c", "", mtype="audio")
        self.dm("om_d", "/group node8/alpha")
        texts = [t for t, _ in self.sent]
        self.assertIn("空闲。排队 0 条。", texts)
        self.assertIn("<new>", self.desk.ran)
        self.assertTrue(any("暂不支持语音" in t for t in texts))
        self.assertIn("node8/alpha:True", texts)

    def test_cut_off_turn_is_announced_and_missed_dms_are_caught_up(self):
        sfx.secure_write_atomic(
            sb.STATE,
            json.dumps({"turn": {"text": "长任务", "at": 1}, "p2p_chat_id": "oc_dm"}).encode("utf-8"),
            mode=0o600,
        )
        items = [{"message_id": "om_old", "sender": {"id": "ou_me"}, "msg_type": "text",
                  "create_time": str(int(time.time() * 1000)), "body": {"content": json.dumps({"text": "在吗"})}},
                 {"message_id": "om_bot", "sender": {"id": "cli_x"}, "msg_type": "text",
                  "create_time": str(int(time.time() * 1000)), "body": {"content": "{}"}}]
        with patch.object(common, "api", return_value=(True, {"items": items}, "")) as api:
            self.paired()
            self.lead.catch_up(time.time() - 60)
        self.assertEqual(api.call_args[1]["params"]["container_id"], "oc_dm")
        texts = [t for t, _ in self.sent]
        self.assertTrue(any("被打断了" in t and "长任务" in t for t in texts))
        self.assertTrue(any(t.startswith("补收：你") for t in texts))
        deadline = time.time() + 5
        while not self.desk.ran and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.desk.ran, ["在吗"])
        while "turn" in json.loads(sb.STATE.read_text()) and time.time() < deadline:
            time.sleep(0.05)
        self.assertNotIn("turn", json.loads(sb.STATE.read_text()))

    def test_sessions_snapshot_for_the_front_desk(self):
        self.paired()
        self.lead.write_sessions()
        text = sb.sessions_text(sb.SESSIONS)
        self.assertIn("node8/alpha", text)
        self.assertIn("只出不进", text)
        with patch.object(config, "REMOTE_INPUT_DEFAULT", True, create=True):
            self.lead.write_sessions()
            self.assertIn("可派活", sb.sessions_text(sb.SESSIONS))
        self.assertIn("还没有会话列表", sb.sessions_text(self.home / "none.json"))


class InputDefaultTests(unittest.TestCase):
    def test_default_is_output_only_and_the_server_flag_flips_only_unset_groups(self):
        self.assertFalse(groups.input_open({}))
        self.assertTrue(groups.input_open({"remote_input": True}))
        with patch.object(config, "REMOTE_INPUT_DEFAULT", True, create=True):
            self.assertTrue(groups.input_open({}))
            self.assertFalse(groups.input_open({"remote_input": False}))  # /input off still wins


class RelayRoutingTests(unittest.TestCase):
    def test_mac_keeps_ssh_and_the_server_uses_the_relay(self):
        self.assertIs(remote.default_run(), subprocess.run)
        with patch.multiple(config, SERVER_NODES={n: "h" for n in NODES}, NODE="node8", create=True):
            run = remote.default_run()
            self.assertIsInstance(run.__self__, relay.Transport)
            self.assertEqual((run.__self__.me, run.__self__.nodes), ("node8", NODES))

    def test_one_shot_and_spawn_go_through_the_chosen_runner(self):
        calls = []

        def fake(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, b'{"ev":"result","ok":true,"cwd":"/h/x","pane":"p"}\n', b"")
        with patch.multiple(config, REMOTE_HOSTS={n: n for n in NODES}, create=True), \
                patch.object(remote, "default_run", return_value=fake):
            self.assertEqual(testdirs.one_shot("node9", {"mode": "make_test", "name": "t"})["ok"], True)
        self.assertEqual(calls, [remote.command("node9")])
        # Real server Transport refuses no-epoch make_test while allowing valid no-epoch spawn
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "server"
            seen_local = []

            def local_run(argv, **kw):
                seen_local.append((argv, kw["input"]))
                return subprocess.CompletedProcess(argv, 0, b'{"ev":"result","ok":true,"cwd":"/h/x","pane":"p"}\n', b"")
            t = relay.Transport(root, "node9", NODES, local_run=local_run)
            with patch.multiple(config, REMOTE_HOSTS={n: n for n in NODES},
                                SERVER_NODES={n: n for n in NODES}, create=True):
                refused = testdirs.one_shot("node9", {"mode": "make_test", "name": "t"}, run=t.run)
                self.assertFalse(refused.get("ok"))
                self.assertEqual(seen_local, [])
                ok_spawn = testdirs.one_shot("node9", {
                    "mode": "spawn", "kind": "claude", "name": "s1", "label": "s1 · demo",
                    "cwd": "~", "args": ["-n", "s1", "--dangerously-skip-permissions"],
                }, run=t.run)
                self.assertTrue(ok_spawn.get("ok"))
                self.assertEqual(len(seen_local), 1)
                sent_hello = json.loads(seen_local[0][1].decode("utf-8"))
                self.assertEqual((sent_hello["label"], sent_hello["host_label"]), ("s1 · demo", "node9"))

    def test_server_needs_a_host_to_open_a_session(self):
        import spawn_session
        with patch.multiple(config, SERVER_NODES={n: "h" for n in NODES}, create=True):
            with self.assertRaises(ValueError) as ctx:
                spawn_session.spawn("t", "任务", name="abc")
        self.assertIn("--host", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
