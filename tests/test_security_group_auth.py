"""Security tests for group role authorization, menu approval gating, terminal input sanitization,
herdr name/argv contracts, and two-phase attachment admission and byte caps."""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: E402,F401
sys.path.insert(0, str(HERE.parent / "router"))

import attachments  # noqa: E402
import groups  # noqa: E402
import herdr_adapter as ha  # noqa: E402
import remote_agent as ra  # noqa: E402
import remote_backend as rb  # noqa: E402
import rules  # noqa: E402
import test_herdr_adapter as THA  # noqa: E402
import test_layer2 as L2  # noqa: E402
import test_menus as TM  # noqa: E402
import test_remote as TR  # noqa: E402
import test_remote_herdr as TRH  # noqa: E402
from test_herdr_adapter import FakeHerdr  # noqa: E402


class GroupAuthMatrixTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def texts(self):
        return [s["text"] for s in self.sent if s["chat"] == "oc_1"]

    def test_colleague_denied_all_controls_menus_passthrough_and_status(self):
        self.ready()
        blocked_screen = "──────────\nAllow?\n❯ 1. Yes\n  2. No\n  3. Type something\n"
        colleague_denied_idle = [
            "/type !id",
            "/type /exit",
            "/type /model haiku",
            "/type custom",
            "//exit",
            "//status",
            "//help",
            "/permissions",
            "/config",
            "/hooks",
            "/keys shift+tab",
            "/esc",
            "/enter",
            "/screen",
            "/status",
            "/help",
            "/exit",
            "/model",
            "/model sonnet",
            "/effort",
            "/effort low",
            "/discard",
            "/bots off",
            "/input on",
            "/move-herdr",
        ]
        for idx, body in enumerate(colleague_denied_idle):
            self.gm.handle(L2.gev(body, sender="ou_c", mid=f"om_ci_{idx}"))
        self.assertEqual(self.adapter.prompts, [])
        self.assertEqual(self.adapter.keys, [])
        self.assertEqual(self.adapter.typed, [])
        # Screen/status output must never be leaked to colleague requests
        self.assertFalse(any("状态：" in t or "```" in t for t in self.texts()))

        # While blocked on a menu: colleague digit and natural language approvals are refused
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = blocked_screen
        self.sent.clear()
        for idx, body in enumerate(("1", "2", "选第一项", "yes", "Yes", "同意", "允许", "/type custom")):
            self.gm.handle(L2.gev(body, sender="ou_c", mid=f"om_cb_{idx}"))
        self.assertEqual(self.adapter.prompts, [])
        self.assertEqual(self.adapter.keys, [])
        self.assertEqual(self.adapter.typed, [])

    def test_colleague_plain_text_and_non_menu_digit_allowed_in_local_group(self):
        self.ready()
        self.adapter.status_value = "idle"
        self.gm.handle(L2.gev("帮我跑单测", sender="ou_c", mid="om_ok1"))
        self.gm.handle(L2.gev("2", sender="ou_c", mid="om_ok2"))
        self.assertEqual(self.adapter.keys, [])
        self.assertEqual(self.adapter.prompts, ["【来自 Colleague】帮我跑单测", "【来自 Colleague】2"])

    def test_owner_blocked_menu_controls_and_multiline_prompts_succeed(self):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "──────────\nAllow?\n❯ 1. Yes\n  2. No\n  3. Type something\n"
        self.gm.handle(L2.gev("/type custom answer", mid="om_o1"))
        self.assertEqual(self.adapter.keys[-1], ["3"])
        self.assertEqual(self.adapter.typed[-1], "custom answer")
        self.gm.handle(L2.gev("yes", mid="om_o2"))
        self.assertEqual(self.adapter.keys[-1], ["1"])
        self.gm.handle(L2.gev("2", mid="om_o3"))
        self.assertEqual(self.adapter.keys[-1], ["2"])
        self.gm.handle(L2.gev("/keys shift+tab", mid="om_o4"))
        self.assertEqual(self.adapter.keys[-1], ["shift+tab"])

        # Multiline CRLF + tab prompt works when idle, normalized to LF
        self.adapter.status_value = "idle"
        self.gm.handle(L2.gev("line1\r\n\tline2\nline3", mid="om_o5"))
        self.assertEqual(self.adapter.prompts[-1], "line1\n\tline2\nline3")
        # Plain digit when idle becomes ordinary prompt
        self.gm.handle(L2.gev("2", mid="om_o6"))
        self.assertEqual(self.adapter.prompts[-1], "2")

    def test_owner_type_rejected_when_not_blocked_or_dangerous_payload(self):
        self.ready()
        self.adapter.status_value = "idle"
        self.gm.handle(L2.gev("/type hello", mid="om_t1"))
        self.assertEqual(self.adapter.typed, [])
        self.assertEqual(self.adapter.keys, [])
        self.assertTrue(any("没有停在菜单上" in t for t in self.texts()))

        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "──────────\nAllow?\n❯ 1. Yes\n  2. Type something\n"
        for idx, bad in enumerate(("/type !id", "/type /exit", "/type /model haiku", "/type /effort high",
                                   "/type a\nb", "/type a\tb", "/type a\rb", "/type \x08!id", "/type \x1b[31mx")):
            self.gm.handle(L2.gev(bad, mid=f"om_tb_{idx}"))
        self.assertEqual(self.adapter.typed, [])
        self.assertEqual(self.adapter.keys, [])

    def test_type_in_menu_rechecks_blocked_state_after_selecting_type_something(self):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "──────────\nAllow?\n❯ 1. Yes\n  2. Type something\n"
        orig_send_keys = self.adapter.send_keys

        def flip_to_idle(b, keys, *, human, **kw):
            orig_send_keys(b, keys, human=human, **kw)
            self.adapter.status_value = "idle"
        self.adapter.send_keys = flip_to_idle
        self.gm.handle(L2.gev("/type custom", mid="om_race"))
        self.assertEqual(self.adapter.keys, [["2"]])
        self.assertEqual(self.adapter.typed, [])

    def test_catch_up_refuses_local_controls_and_menu_confirmations(self):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = TM.TRUST
        for idx, body in enumerate(("/exit", "/keys enter", "/esc", "/type hi", "2", "yes", "/bots off")):
            self.gm.handle(L2.gev(body, mid=f"om_cu_{idx}"), caught_up="补收：12:00 发的这条。")
        self.assertEqual(self.adapter.keys, [])
        self.assertEqual(self.adapter.typed, [])
        self.assertEqual(self.adapter.prompts, [])

        # Read-only status still allowed for owner during catch-up
        self.gm.handle(L2.gev("/status", mid="om_cu_st"), caught_up="补收：12:00 发的这条。")
        self.assertTrue(any("状态：blocked" in t for t in self.texts()))


class RemoteGroupAuthTests(unittest.TestCase):
    fake_ssh = TR._fake_ssh
    msg = TR.RemoteInputTests.msg
    open_input = TR.RemoteInputTests.open_input

    def setUp(self):
        self._rg_patch = patch.object(groups.common.config, "REMOTE_GROUPS", ["ext2"], create=True)
        self._rg_patch.start()
        self.addCleanup(self._rg_patch.stop)
        TR.RemoteGroupTests.setUp(self)

    def tearDown(self):
        TR.RemoteGroupTests.tearDown(self)

    def test_remote_colleague_cannot_read_status_screen_help_or_catchup_mutate(self):
        self.open_input()
        self.sent.clear()
        for idx, body in enumerate(("/status", "/screen", "/help", "跑测试")):
            self.gm.handle(self.msg(body, sender="ou_c", mid=f"om_rc_{idx}"))
        self.assertEqual(self.writes, [])
        self.assertFalse(any("状态：" in t or "```" in t for t in self.sent))

        # Remote catch-up must refuse /input on and /bots off even from owner
        self.gm.groups[self.key]["remote_input"] = False
        self.gm.handle(self.msg("/input on", at=False, mid="om_rcu1"), caught_up="补收：12:00 发的这条。")
        self.assertFalse(self.gm.groups[self.key]["remote_input"])
        self.gm.handle(self.msg("/bots off", at=False, mid="om_rcu2"), caught_up="补收：12:00 发的这条。")
        self.assertFalse(self.gm.limiter.disabled.get("oc_r"))


class TerminalSanitizationAndHerdrContractTests(unittest.TestCase):
    def _make_fake(self):
        fake = FakeHerdr()
        orig = fake.__call__

        def extended(argv, **kw):
            if argv[1:3] == ["pane", "send-text"]:
                fake.calls.append((argv, kw))
                return subprocess.CompletedProcess(argv, 0, json.dumps({"id": "t", "result": {"type": "ok"}}), "")
            return orig(argv, **kw)
        fake_fn = extended
        return fake, fake_fn

    def test_herdr_adapter_control_chars_and_model_refused(self):
        fake, run_fn = self._make_fake()
        adapter = ha.HerdrAdapter("/test/herdr", "test-server", ["w7"], run=run_fn)
        binding = adapter.bind("w7:p3")
        fake.calls.clear()

        for bad in ("\x08!id", "\x15!id", "\r!id", "hi\x1b[31m", "a\x00b", "a\x03b", "a\x04b"):
            with self.assertRaises(ha.AdapterError) as cm:
                adapter.prompt(binding, bad)
            self.assertEqual(cm.exception.code, "control_characters", repr(bad))
        for bad in ("/model haiku", "  /MODEL opus", "/effort low"):
            with self.assertRaises(ha.AdapterError) as cm:
                adapter.prompt(binding, bad)
            self.assertEqual(cm.exception.code, "model_command_refused", repr(bad))
        self.assertEqual(fake.calls, [])

        # Valid multiline prompt with CRLF + tab + leading bang gets normalized & shell-safe without '--'
        adapter.prompt(binding, "!echo hi\r\n\tsecond line")
        prompt_calls = [a for a, _ in fake.calls if a[1:3] == ["agent", "prompt"]]
        self.assertEqual(prompt_calls, [["/test/herdr", "agent", "prompt", "w7:p3", "！echo hi\n\tsecond line"]])

    def test_herdr_adapter_type_text_requires_blocked_and_rechecks_before_enter(self):
        fake, run_fn = self._make_fake()
        adapter = ha.HerdrAdapter("/test/herdr", "test-server", ["w7"], run=run_fn)
        binding = adapter.bind("w7:p3")
        fake.calls.clear()

        # Idle state refuses type_text
        fake.agent["agent_status"] = "idle"
        with self.assertRaises(ha.AdapterError) as cm:
            adapter.type_text(binding, "custom", human=True)
        self.assertEqual(cm.exception.code, "not_in_menu")
        self.assertFalse(any(a[1:3] in (["pane", "send-text"], ["agent", "send-keys"]) for a, _ in fake.calls))

        # Blocked state allows valid custom text
        fake.calls.clear()
        fake.agent["agent_status"] = "blocked"
        adapter.type_text(binding, "custom answer", human=True)
        writes = [a[1:] for a, _ in fake.calls if a[1:3] in (["pane", "send-text"], ["agent", "send-keys"])]
        self.assertEqual(writes, [["pane", "send-text", "w7:p3", "custom answer"], ["agent", "send-keys", "w7:p3", "enter"]])

        # State leaving blocked between send-text and Enter suppresses Enter
        fake.calls.clear()
        def race_run(argv, **kw):
            res = run_fn(argv, **kw)
            if argv[1:3] == ["pane", "send-text"]:
                fake.agent["agent_status"] = "idle"
            return res
        adapter2 = ha.HerdrAdapter("/test/herdr", "test-server", ["w7"], run=race_run)
        with self.assertRaises(ha.AdapterError) as cm:
            adapter2.type_text(binding, "custom", human=True)
        self.assertEqual(cm.exception.code, "delivery_unknown:left_menu_before_enter")
        self.assertFalse(any(a[1:3] == ["agent", "send-keys"] for a, _ in fake.calls))

    def test_herdr_session_and_agent_name_validation(self):
        for bad in ("-evil", "bad name", "a/b", "x;y", ""):
            with self.assertRaises(ha.AdapterError):
                ha.HerdrAdapter("/test/herdr", bad, ["w7"])
        self.assertEqual(ra.safe_herdr_name("--weird name!"), "weird-name-")
        self.assertEqual(ra.safe_herdr_name("---", "claude"), "claude")
        self.assertFalse(ra.safe_herdr_name("中文名", "claude").startswith("-"))


class RemoteSendSanitizationTests(unittest.TestCase):
    setUp = TRH.HerdrSendTests.setUp
    session = TRH.HerdrSendTests.session
    fake = TRH.HerdrSendTests.fake
    agent = TRH.HerdrSendTests.agent
    req = TRH.HerdrSendTests.req
    send = TRH.HerdrSendTests.send
    writes = TRH.HerdrSendTests.writes

    def test_remote_send_blocks_control_chars_type_when_idle_and_race_before_enter(self):
        self.session()
        for bad in ("\x08!id", "\x15!id", "\r!id", "x\x1b[0m", "/model haiku", "/effort low"):
            res = self.send(self.agent(), self.req(text=bad))
            self.assertEqual(res["stage"], "not_sent", repr(bad))
            self.assertEqual(self.writes(), [], repr(bad))

        # type while idle is refused
        self.agents[0]["agent_status"] = "idle"
        res = self.send(self.agent([TRH.EMPTY]), self.req(action="type", text="custom"))
        self.assertEqual((res["stage"], res["reason"]), ("not_sent", "not_ready:idle"))
        self.assertEqual(self.writes(), [])

        # type with ! or / or newline is refused even while blocked
        self.agents[0]["agent_status"] = "blocked"
        for bad in ("!id", "/exit", "/model opus", "a\nb", "a\tb", "\x08!id"):
            res = self.send(self.agent([TR.MENU_SCREEN]), self.req(action="type", text=bad))
            self.assertEqual(res["stage"], "not_sent", repr(bad))
            self.assertEqual(self.writes(), [], repr(bad))

        # If agent leaves blocked between send-text and Enter, Enter is NOT sent
        self.agents[0]["agent_status"] = "blocked"
        ag = self.agent([TR.MENU_SCREEN])
        real_run = ag.run

        def leave_menu_after_text(args, **kw):
            out = real_run(args, **kw)
            if args[1:3] == ["pane", "send-text"]:
                self.agents[0]["agent_status"] = "idle"
            return out
        ag.run = leave_menu_after_text
        res = self.send(ag, self.req(action="type", text="custom"))
        self.assertEqual((res["stage"], res["reason"]), ("unknown", "left_menu_before_enter"))
        self.assertEqual(self.writes(), [("pane", "send-text", "w1:p2", "custom")])

    def test_remote_herdr_type_and_menu_keys_fail_closed_when_state_missing_unknown_or_pane_changed(self):
        self.session()
        # 1. Empty agents list / vanished pane after send-text suppresses Enter and returns unknown
        self.agents[0]["agent_status"] = "blocked"
        ag = self.agent([TR.MENU_SCREEN])
        real_run = ag.run

        def vanish_after_text(args, **kw):
            out = real_run(args, **kw)
            if args[1:3] == ["pane", "send-text"]:
                self.agents.clear()
            return out
        ag.run = vanish_after_text
        res = self.send(ag, self.req(action="type", text="custom"))
        self.assertEqual((res["stage"], res["reason"]), ("unknown", "pane_gone"))
        self.assertEqual(self.writes(), [("pane", "send-text", "w1:p2", "custom")])

        # 2. agent list command fails after send-text -> no Enter
        self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude",
                        "agent_status": "blocked", "terminal_id": "term_1",
                        "agent_session": {"agent": "claude", "kind": "id", "value": TRH.SID}}]
        ag2 = self.agent([TR.MENU_SCREEN])
        real_run2 = ag2.run
        fail_list = [False]

        def fail_list_after_text(args, **kw):
            if fail_list[0] and args[1:3] == ["agent", "list"]:
                return subprocess.CompletedProcess(args, 1, "", "boom")
            out = real_run2(args, **kw)
            if args[1:3] == ["pane", "send-text"]:
                fail_list[0] = True
            return out
        ag2.run = fail_list_after_text
        res2 = self.send(ag2, self.req(action="type", text="custom"))
        self.assertEqual((res2["stage"], res2["reason"]), ("unknown", "herdr_list_failed"))
        self.assertEqual(self.writes(), [("pane", "send-text", "w1:p2", "custom")])

        # 3. Missing agent_status field after send-text -> no Enter
        self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude",
                        "agent_status": "blocked", "terminal_id": "term_1",
                        "agent_session": {"agent": "claude", "kind": "id", "value": TRH.SID}}]
        ag3 = self.agent([TR.MENU_SCREEN])
        real_run3 = ag3.run

        def drop_status_after_text(args, **kw):
            out = real_run3(args, **kw)
            if args[1:3] == ["pane", "send-text"]:
                self.agents[0].pop("agent_status", None)
            return out
        ag3.run = drop_status_after_text
        res3 = self.send(ag3, self.req(action="type", text="custom"))
        self.assertEqual((res3["stage"], res3["reason"]), ("unknown", "herdr_status_missing"))
        self.assertEqual(self.writes(), [("pane", "send-text", "w1:p2", "custom")])

        # 4. Coordinated herdr 0.9.0 Claude menu: herdr reports "working" while screen shows menu -> succeeds when
        #    screen stays blocked, and refuses Enter if refreshed screen becomes unknown/empty AFTER send-text
        self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude",
                        "agent_status": "working", "terminal_id": "term_1"}]
        res_ok = self.send(self.agent([TR.MENU_SCREEN]), self.req(action="type", text="custom"))
        self.assertEqual(res_ok["stage"], "submitted")
        self.assertEqual(self.writes(), [("pane", "send-text", "w1:p2", "custom"), ("pane", "send-keys", "w1:p2", "enter")])

        ag_unk = self.agent([TR.MENU_SCREEN])
        real_unk = ag_unk.run
        after_text = [False]

        def drop_menu_after_text(args, **kw):
            if after_text[0] and args[1:3] in (["pane", "read"], ["agent", "read"]):
                return subprocess.CompletedProcess(args, 0, "custom only\n", "")
            out = real_unk(args, **kw)
            if args[1:3] == ["pane", "send-text"]:
                after_text[0] = True
            return out
        ag_unk.run = drop_menu_after_text
        res_unk = self.send(ag_unk, self.req(action="type", text="custom"))
        self.assertEqual((res_unk["stage"], res_unk["reason"]), ("unknown", "left_menu_before_enter"))
        self.assertEqual(self.writes(), [("pane", "send-text", "w1:p2", "custom")])

        # 5. Multi-key menu choice re-checks blocked state before subsequent submit key
        self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude",
                        "agent_status": "blocked", "terminal_id": "term_1"}]
        ag4 = self.agent([TR.MENU_SCREEN])
        real_run4 = ag4.run

        def vanish_after_down(args, **kw):
            out = real_run4(args, **kw)
            if args[1:4] == ["agent", "send-keys", "w1:p2"] and args[4:] == ["down"]:
                self.agents.clear()
            return out
        ag4.run = vanish_after_down
        res4 = self.send(ag4, self.req(action="keys", keys=["down", "enter"], require_blocked=True))
        self.assertEqual((res4["stage"], res4["reason"]), ("unknown", "pane_gone"))
        self.assertEqual(self.writes(), [("agent", "send-keys", "w1:p2", "down")])

        # 6. Missing terminal_id is refused BEFORE first write (stage=not_sent)
        self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude", "agent_status": "blocked"}]
        res_no_tid = self.send(self.agent([TR.MENU_SCREEN]), self.req(action="type", text="custom"))
        self.assertEqual((res_no_tid["stage"], res_no_tid["reason"]), ("not_sent", "terminal_identity_required"))
        self.assertEqual(self.writes(), [])

        # 7. Real protocol shape (agent list has NO pid field): old process 200 stays alive while pane's
        #    foreground_processes switches to [999] (or terminal_id / agent_session changes, or fg pids become
        #    non-unique, or process-info fails) -> Enter MUST NOT be sent on type OR require_blocked multi-key!
        self.fp.add(999, "claude", 100, starttime=8888)
        self.fp.add(300, "claude", 100, starttime=7777)

        def run_herdr_rebind(mutate_after_first, req, first_cmd_check):
            self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude",
                            "agent_status": "blocked", "terminal_id": "term_1",
                            "agent_session": {"agent": "claude", "kind": "id", "value": TRH.SID}}]
            self.fg = {"w1:p2": [200, 201]}
            ag_r = self.agent([TR.MENU_SCREEN])
            real_r = ag_r.run
            fail_pi = [False]

            def wrapped(args, **kw):
                if fail_pi[0] and args[1:3] == ["pane", "process-info"]:
                    return subprocess.CompletedProcess(args, 1, "", "err")
                out = real_r(args, **kw)
                if first_cmd_check(args):
                    mutate_after_first(fail_pi)
                return out
            ag_r.run = wrapped
            return self.send(ag_r, req), self.writes()

        for mutator, expected_reason in (
            (lambda fp: self.fg.__setitem__("w1:p2", [999]), "foreground_pid_changed"),
            (lambda fp: self.fg.__setitem__("w1:p2", [200, 300]), "foreground_pid_not_unique"),
            (lambda fp: self.agents[0].__setitem__("terminal_id", "term_2"), "terminal_changed"),
            (lambda fp: self.agents[0].__setitem__("agent_session", {"agent": "claude", "kind": "id", "value": "sid-other"}),
             "session_changed"),
            (lambda fp: fp.__setitem__(0, True), "process_info_failed"),
        ):
            # type path
            r_t, w_t = run_herdr_rebind(mutator, self.req(action="type", text="custom"),
                                        lambda a: a[1:3] == ["pane", "send-text"])
            self.assertEqual((r_t["stage"], r_t["reason"]), ("unknown", expected_reason), ("type", expected_reason))
            self.assertEqual(w_t, [("pane", "send-text", "w1:p2", "custom")], ("type", expected_reason))
            # require_blocked multi-key path
            r_k, w_k = run_herdr_rebind(mutator, self.req(action="keys", keys=["down", "enter"], require_blocked=True),
                                        lambda a: a[1:4] == ["agent", "send-keys", "w1:p2"] and a[4:] == ["down"])
            self.assertEqual((r_k["stage"], r_k["reason"]), ("unknown", expected_reason), ("keys", expected_reason))
            self.assertEqual(w_k, [("agent", "send-keys", "w1:p2", "down")], ("keys", expected_reason))

    def test_remote_tmux_type_and_menu_keys_require_fresh_blocked_state_and_pane(self):
        with tempfile.TemporaryDirectory() as tmp:
            fp = TR.FakeProc(tmp)
            fp.add(100, "bash", 1, tty_nr=TR.PTS3, tpgid=200, starttime=100)
            fp.add(200, "claude", 100, tty_nr=TR.PTS3, tpgid=200, starttime=5555)
            sessions = os.path.join(tmp, ".claude", "sessions")
            os.makedirs(sessions)
            with open(os.path.join(sessions, "200.json"), "w") as f:
                json.dump({"pid": 200, "sessionId": "sid-200", "cwd": "/hm/x/p", "kind": "interactive",
                           "entrypoint": "cli", "pidDomain": TR.DOMAIN, "procStart": 5555, "tmux": "work:@0.%0"}, f)
            panes = {"%0": {"pane_pid": 100, "session": "work", "window": "@0", "tty": "/dev/pts/3", "in_mode": False}}

            class ModeAwareTmux(TR.FakeTmux):
                def __call__(self, args, input=None, capture_output=True, text=False, timeout=None, env=None):
                    if args[:2] == ["tmux", "list-panes"]:
                        self.calls.append((tuple(args), input))
                        out = "\n".join("\t".join([pid, str(p["pane_pid"]), p["session"], p["window"], p["tty"],
                                                   "1" if p.get("in_mode") else "0"])
                                        for pid, p in self.panes.items())
                        return subprocess.CompletedProcess(args, 0, out + "\n", "")
                    return super().__call__(args, input=input, capture_output=capture_output, text=text,
                                            timeout=timeout, env=env)

            def make_agent(screens):
                tmux = ModeAwareTmux(screens, panes)
                a = ra.Agent(out=io.StringIO(), home=tmp, proc=fp.root, run=tmux)
                a.domain = TR.DOMAIN
                a.rdev = lambda tty: ra.tty_rdev(TR.PTS3) if tty == "/dev/pts/3" else -1
                a.sessions_dir = lambda: sessions
                return a, tmux

            req_type = {"action": "type", "sid": "sid-200", "pid": 200, "pane": "%0", "text": "custom", "req": "r1"}

            # 1. Screen after paste only shows "custom" (unknown state) -> Enter MUST NOT be sent
            a1, t1 = make_agent([TR.MENU_SCREEN])
            real_t1 = t1.__call__
            pasted1 = [False]

            def unknown_after_paste(args, **kw):
                if pasted1[0] and args[:2] == ["tmux", "capture-pane"]:
                    t1.calls.append((tuple(args), kw.get("input")))
                    return subprocess.CompletedProcess(args, 0, b"custom\n" if "-e" in args else "custom\n", b"")
                out = real_t1(args, **kw)
                if args[:2] == ["tmux", "paste-buffer"]:
                    pasted1[0] = True
                return out
            a1.run = unknown_after_paste
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                res1 = ra.send(a1, req_type, sleep=lambda s: None)
            self.assertEqual((res1["stage"], res1["reason"]), ("unknown", "menu_state_unknown"))
            self.assertFalse(any(c[0][1:] == ("send-keys", "-t", "%0", "Enter") for c in t1.calls))

            # 2. Screen after paste still shows blocked menu with typed text -> Enter IS sent
            menu_with_text = TR.MENU_SCREEN + "\n❯ 3. custom\n"
            a2, t2 = make_agent([TR.MENU_SCREEN])
            real_t2 = t2.__call__
            pasted2 = [False]

            def menu_after_paste(args, **kw):
                if pasted2[0] and args[:2] == ["tmux", "capture-pane"]:
                    t2.calls.append((tuple(args), kw.get("input")))
                    return subprocess.CompletedProcess(args, 0, menu_with_text.encode() if "-e" in args else menu_with_text, b"")
                out = real_t2(args, **kw)
                if args[:2] == ["tmux", "paste-buffer"]:
                    pasted2[0] = True
                return out
            a2.run = menu_after_paste
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                res2 = ra.send(a2, req_type, sleep=lambda s: None)
            self.assertEqual(res2["stage"], "submitted")
            self.assertTrue(any(c[0][1:] == ("send-keys", "-t", "%0", "Enter") for c in t2.calls))

            # 3. Pane disappears or switches owner before Enter -> Enter NOT sent
            a3, t3 = make_agent([TR.MENU_SCREEN])
            real_t3 = t3.__call__
            pasted3 = [False]

            def switch_pane_after_paste(args, **kw):
                if pasted3[0] and args[:2] == ["tmux", "capture-pane"]:
                    t3.calls.append((tuple(args), kw.get("input")))
                    return subprocess.CompletedProcess(args, 0, menu_with_text.encode() if "-e" in args else menu_with_text, b"")
                out = real_t3(args, **kw)
                if args[:2] == ["tmux", "paste-buffer"]:
                    pasted3[0] = True
                    panes["%0"]["pane_pid"] = 999  # unrelated pane shell
                return out
            a3.run = switch_pane_after_paste
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                res3 = ra.send(a3, req_type, sleep=lambda s: None)
            self.assertEqual((res3["stage"], res3["reason"]), ("unknown", "pane_changed"))
            self.assertFalse(any(c[0][1:] == ("send-keys", "-t", "%0", "Enter") for c in t3.calls))
            panes["%0"]["pane_pid"] = 100

            # 4. Multi-key menu choice stops before Enter when refreshed screen is unknown after Down
            a4, t4 = make_agent([TR.MENU_SCREEN])
            real_t4 = t4.__call__
            down_sent = [False]

            def unknown_after_down(args, **kw):
                if down_sent[0] and args[:2] == ["tmux", "capture-pane"]:
                    t4.calls.append((tuple(args), kw.get("input")))
                    return subprocess.CompletedProcess(args, 0, b"not a menu\n" if "-e" in args else "not a menu\n", b"")
                out = real_t4(args, **kw)
                if args[1:5] == ["send-keys", "-t", "%0", "Down"]:
                    down_sent[0] = True
                return out
            a4.run = unknown_after_down
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                res4 = ra.send(a4, {"action": "keys", "sid": "sid-200", "pid": 200, "pane": "%0",
                                    "keys": ["down", "enter"], "require_blocked": True, "req": "r2"},
                               sleep=lambda s: None)
            self.assertEqual((res4["stage"], res4["reason"]), ("unknown", "menu_state_unknown"))
            sent_keys = [c[0][4] for c in t4.calls if c[0][1] == "send-keys"]
            self.assertEqual(sent_keys, ["Down"])

            # 5. Dynamic tmux copy mode (list-panes column 6 flips 0 -> 1 -> in_mode=True) stops Enter on BOTH
            #    type and require_blocked multi-key paths, and initial in_mode=True refuses before paste
            panes["%0"]["in_mode"] = True
            a_init_cm, t_init_cm = make_agent([TR.MENU_SCREEN])
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                res_cm0 = ra.send(a_init_cm, req_type, sleep=lambda s: None)
            self.assertEqual((res_cm0["stage"], res_cm0["reason"]), ("not_sent", "copy_mode"))
            self.assertFalse(any(c[0][1] in ("load-buffer", "paste-buffer", "send-keys") for c in t_init_cm.calls))
            panes["%0"]["in_mode"] = False

            a5, t5 = make_agent([TR.MENU_SCREEN])
            real_t5 = t5.__call__
            pasted5 = [False]

            def enter_copy_mode_after_paste(args, **kw):
                if pasted5[0] and args[:2] == ["tmux", "capture-pane"]:
                    t5.calls.append((tuple(args), kw.get("input")))
                    return subprocess.CompletedProcess(args, 0, menu_with_text.encode() if "-e" in args else menu_with_text, b"")
                out = real_t5(args, **kw)
                if args[:2] == ["tmux", "paste-buffer"]:
                    pasted5[0] = True
                    panes["%0"]["in_mode"] = True
                return out
            a5.run = enter_copy_mode_after_paste
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                res5 = ra.send(a5, req_type, sleep=lambda s: None)
            self.assertEqual((res5["stage"], res5["reason"]), ("unknown", "copy_mode"))
            self.assertFalse(any(c[0][1:] == ("send-keys", "-t", "%0", "Enter") for c in t5.calls))
            panes["%0"]["in_mode"] = False

            a6, t6 = make_agent([TR.MENU_SCREEN])
            real_t6 = t6.__call__

            def enter_copy_mode_after_down(args, **kw):
                out = real_t6(args, **kw)
                if args[1:5] == ["send-keys", "-t", "%0", "Down"]:
                    panes["%0"]["in_mode"] = True
                return out
            a6.run = enter_copy_mode_after_down
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                res6 = ra.send(a6, {"action": "keys", "sid": "sid-200", "pid": 200, "pane": "%0",
                                    "keys": ["down", "enter"], "require_blocked": True, "req": "r3"},
                               sleep=lambda s: None)
            self.assertEqual((res6["stage"], res6["reason"]), ("unknown", "copy_mode"))
            self.assertEqual([c[0][4] for c in t6.calls if c[0][1] == "send-keys"], ["Down"])
            panes["%0"]["in_mode"] = False

            # 6. Initial-read race on tmux: in_mode flips 0 -> 1 during initial capture-pane (BEFORE first write) ->
            #    single-key Enter, multi-key menu choice, and type ALL refuse with stage=not_sent and ZERO writes!
            for label, req in (
                ("single_enter", {"action": "keys", "sid": "sid-200", "pid": 200, "pane": "%0",
                                  "keys": ["enter"], "require_blocked": True, "req": "r4"}),
                ("multi_key", {"action": "keys", "sid": "sid-200", "pid": 200, "pane": "%0",
                               "keys": ["down", "enter"], "require_blocked": True, "req": "r5"}),
                ("type", req_type),
            ):
                panes["%0"]["in_mode"] = False
                ax, tx = make_agent([TR.MENU_SCREEN])
                real_tx = tx.__call__

                def flip_during_initial_capture(args, **kw):
                    out = real_tx(args, **kw)
                    if args[:2] == ["tmux", "capture-pane"]:
                        panes["%0"]["in_mode"] = True
                    return out
                ax.run = flip_during_initial_capture
                with patch.object(ra, "DELIVERY_WAIT", 0.0):
                    rx = ra.send(ax, req, sleep=lambda s: None)
                self.assertEqual((rx["stage"], rx["reason"]), ("not_sent", "copy_mode"), label)
                self.assertFalse(any(c[0][1] in ("load-buffer", "paste-buffer", "send-keys") for c in tx.calls), label)
            panes["%0"]["in_mode"] = False

            # 7. Stable binding & mode, but menu DISAPPEARS (idle / unknown / capture failure) right after initial
            #    capture-pane -> single-key Enter, multi-key, and type MUST all return not_sent with ZERO writes!
            for scr_after, expected_reason in (
                (TR.EMPTY_BOX, "left_menu_before_enter"),
                ("plain text no menu\n", "menu_state_unknown"),
                (None, "capture_failed"),
            ):
                for label, req in (
                    ("single_enter", {"action": "keys", "sid": "sid-200", "pid": 200, "pane": "%0",
                                      "keys": ["enter"], "require_blocked": True, "req": "r7"}),
                    ("multi_key", {"action": "keys", "sid": "sid-200", "pid": 200, "pane": "%0",
                                   "keys": ["down", "enter"], "require_blocked": True, "req": "r8"}),
                    ("type", req_type),
                ):
                    ascr, tscr = make_agent([TR.MENU_SCREEN])
                    real_tscr = tscr.__call__
                    cap_count = [0]

                    def leave_menu_after_initial_capture(args, **kw):
                        if args[:2] == ["tmux", "capture-pane"]:
                            cap_count[0] += 1
                            if cap_count[0] > 1:
                                tscr.calls.append((tuple(args), kw.get("input")))
                                if scr_after is None:
                                    return subprocess.CompletedProcess(args, 1, b"" if "-e" in args else "", b"err")
                                body = scr_after.encode() if "-e" in args else scr_after
                                return subprocess.CompletedProcess(args, 0, body, b"")
                        return real_tscr(args, **kw)
                    ascr.run = leave_menu_after_initial_capture
                    with patch.object(ra, "DELIVERY_WAIT", 0.0):
                        rscr = ra.send(ascr, req, sleep=lambda s: None)
                    self.assertEqual((rscr["stage"], rscr["reason"]), ("not_sent", expected_reason),
                                     (label, expected_reason))
                    self.assertFalse(any(c[0][1] in ("load-buffer", "paste-buffer", "send-keys")
                                         for c in tscr.calls), (label, expected_reason))

            # Positive controls: clean single-key Enter and multi-key ["down", "enter"] succeed on stable blocked menu
            a_ok, t_ok = make_agent([TR.MENU_SCREEN])
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                r_ok = ra.send(a_ok, {"action": "keys", "sid": "sid-200", "pid": 200, "pane": "%0",
                                      "keys": ["enter"], "require_blocked": True, "req": "r6"}, sleep=lambda s: None)
            self.assertEqual(r_ok["stage"], "submitted")
            self.assertEqual([c[0][4] for c in t_ok.calls if c[0][1] == "send-keys"], ["Enter"])

            a_ok2, t_ok2 = make_agent([TR.MENU_SCREEN])
            with patch.object(ra, "DELIVERY_WAIT", 0.0):
                r_ok2 = ra.send(a_ok2, {"action": "keys", "sid": "sid-200", "pid": 200, "pane": "%0",
                                        "keys": ["down", "enter"], "require_blocked": True, "req": "r9"},
                                sleep=lambda s: None)
            self.assertEqual(r_ok2["stage"], "submitted")
            self.assertEqual([c[0][4] for c in t_ok2.calls if c[0][1] == "send-keys"], ["Down", "Enter"])

    def test_remote_herdr_initial_read_rebind_blocks_first_write_with_not_sent(self):
        self.session()
        self.fp.add(999, "claude", 100, starttime=8888)

        # Positive control: unchanged blocked pane succeeds on single-key Enter (both reported-blocked and 0.9.0 screen)
        for rep_status in ("blocked", "idle"):
            self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude",
                            "agent_status": rep_status, "terminal_id": "term_1",
                            "agent_session": {"agent": "claude", "kind": "id", "value": TRH.SID}}]
            self.fg = {"w1:p2": [200, 201]}
            res_ok = self.send(self.agent([TR.MENU_SCREEN]),
                               self.req(action="keys", keys=["enter"], require_blocked=True))
            self.assertEqual(res_ok["stage"], "submitted", rep_status)
            self.assertEqual(self.writes(), [("agent", "send-keys", "w1:p2", "enter")], rep_status)

        # Stable binding & PID on herdr 0.9.0 (agent_status="idle"), but menu DISAPPEARS right after initial read
        # (idle / unknown / read failure) -> single-key Enter, multi-key, and type MUST all return not_sent, ZERO writes!
        for scr_after, expected_reason in (
            (TRH.EMPTY, "left_menu_before_enter"),
            ("plain non-menu text\n", "left_menu_before_enter"),
            (None, "capture_failed"),
        ):
            for label, req in (
                ("single_enter", self.req(action="keys", keys=["enter"], require_blocked=True)),
                ("multi_key", self.req(action="keys", keys=["down", "enter"], require_blocked=True)),
                ("type", self.req(action="type", text="custom")),
            ):
                self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude",
                                "agent_status": "idle", "terminal_id": "term_1",
                                "agent_session": {"agent": "claude", "kind": "id", "value": TRH.SID}}]
                self.fg = {"w1:p2": [200, 201]}
                ag_m = self.agent([TR.MENU_SCREEN])
                real_m = ag_m.run
                read_count = [0]

                def leave_menu_after_first_read(args, **kw):
                    if args[1:3] in (["pane", "read"], ["agent", "read"]):
                        read_count[0] += 1
                        if read_count[0] > 1:
                            if scr_after is None:
                                return subprocess.CompletedProcess(args, 1, "", "read_failed")
                            return subprocess.CompletedProcess(args, 0, scr_after, "")
                    return real_m(args, **kw)
                ag_m.run = leave_menu_after_first_read
                res_m = self.send(ag_m, req)
                self.assertEqual((res_m["stage"], res_m["reason"]), ("not_sent", expected_reason),
                                 (label, expected_reason))
                self.assertEqual(self.writes(), [], (label, expected_reason))

        # Mutation during initial pane/agent read (BEFORE any write): single-key Enter, multi-key, and type
        # MUST all return stage="not_sent" with ZERO terminal writes!
        for mutator, expected_reason in (
            (lambda: self.fg.__setitem__("w1:p2", [999]), "foreground_pid_changed"),
            (lambda: self.agents[0].__setitem__("terminal_id", "term_2"), "terminal_changed"),
            (lambda: self.agents[0].__setitem__("agent_session", {"agent": "claude", "kind": "id", "value": "sid-other"}),
             "session_changed"),
        ):
            for label, req in (
                ("single_enter", self.req(action="keys", keys=["enter"], require_blocked=True)),
                ("multi_key", self.req(action="keys", keys=["down", "enter"], require_blocked=True)),
                ("type", self.req(action="type", text="custom")),
            ):
                self.agents = [{"pane_id": "w1:p2", "workspace_id": "w1", "agent": "claude",
                                "agent_status": "blocked", "terminal_id": "term_1",
                                "agent_session": {"agent": "claude", "kind": "id", "value": TRH.SID}}]
                self.fg = {"w1:p2": [200, 201]}
                ag = self.agent([TR.MENU_SCREEN])
                real_run = ag.run

                def mutate_on_initial_read(args, **kw):
                    out = real_run(args, **kw)
                    if args[1:3] in (["pane", "read"], ["agent", "read"]):
                        mutator()
                    return out
                ag.run = mutate_on_initial_read
                res = self.send(ag, req)
                self.assertEqual((res["stage"], res["reason"]), ("not_sent", expected_reason), (label, expected_reason))
                self.assertEqual(self.writes(), [], (label, expected_reason))


class PostPlaceholderControlCharTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def test_post_placeholder_never_swallows_forbidden_controls_in_rules_or_group_manager(self):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "Allow?\n ❯ 1. Yes\n   2. No\n   3. Type something.\n"
        # Exact forbidden controls combined with image placeholder in /type, plus trailing tab/LF, blank lines,
        # image-only lines, leading blank lines, and tab inside placeholder (both @bot and bare slash)
        bad_type_payloads = [
            f"/type custom{c}answer ![Image](img_synthetic)"
            for c in ("\r", "\x0b", "\x0c", "\x7f", "\x1b", "\x08", "\x00", "\t", "\n")
        ] + [
            "/type custom\t",
            "/type custom\n",
            "/type custom\n\n",
            "\n/type custom",
            "/type custom\n![Image](img_synthetic)",
            "![Image](img_synthetic)\n/type custom",
            "/type custom ![Image\t](img_synthetic)",
            "/type\tcustom",
        ]
        for content in bad_type_payloads:
            for at_bot in (True, False):
                for mtype in ("text", "post"):
                    ev = L2.gev(content, mtype=mtype, at_bot=at_bot, mid="om_ctrl_type")
                    d = rules.decide(ev, owner=L2.OWNER, bot_open_id=L2.BOT, bot_name="macbot", humans_in_group=1)
                    self.assertEqual(d.kind, "reject", repr((content, at_bot, mtype)))
                    self.gm.handle(ev)
        # ZERO preselection keys ("3") and ZERO type_text calls
        self.assertEqual(self.adapter.keys, [])
        self.assertEqual(self.adapter.typed, [])
        self.assertEqual(self.adapter.prompts, [])

        # Clean single-line /type still succeeds
        ev_type_ok = L2.gev("/type custom answer", mtype="text", at_bot=False, mid="om_ok_type")
        self.gm.handle(ev_type_ok)
        self.assertEqual(self.adapter.keys, [["3"]])
        self.assertEqual(self.adapter.typed, ["custom answer"])
        self.adapter.keys.clear()
        self.adapter.typed.clear()

        # Plain post tasks reject bare CR/VT/FF/DEL/ESC (including inside placeholder alt text), while keeping LF/tab
        self.adapter.status_value = "idle"
        for bad in ("\r", "\x0b", "\x0c", "\x7f", "\x1b"):
            for content in (f"hello{bad}world ![Image](img_synthetic)", f"hello ![img{bad}](img_synthetic)"):
                ev = L2.gev(content, mtype="post", mid="om_ctrl_post")
                d = rules.decide(ev, owner=L2.OWNER, bot_open_id=L2.BOT, bot_name="macbot", humans_in_group=1)
                self.assertEqual(d.kind, "reject", repr((bad, content)))
                self.gm.handle(ev)
        self.assertEqual(self.adapter.prompts, [])

        # Legal CRLF -> LF, multiline LF and tab with image placeholder succeed in prompt mode
        self.gm.images = lambda mid: []
        self.gm.post_files = lambda mid: ([], [])
        ev_ok = L2.gev("line1\r\n\tline2 ![Image](img_synthetic)", mtype="post", mid="om_ok_post")
        d_ok = rules.decide(ev_ok, owner=L2.OWNER, bot_open_id=L2.BOT, bot_name="macbot", humans_in_group=1)
        self.assertEqual((d_ok.kind, d_ok.text), ("task", "line1\n\tline2"))
        self.gm.handle(ev_ok)
        self.assertEqual(self.adapter.prompts, ["line1\n\tline2"])


class AttachmentAdmissionAndByteCapTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def _setup_inbox(self):
        self.inbox_dir = Path(self.tmp.name) / "inbox"
        p_inbox = patch.object(attachments, "INBOX", self.inbox_dir)
        p_here = patch.object(attachments, "HERE", Path(self.tmp.name))
        p_inbox.start()
        p_here.start()
        self.addCleanup(p_inbox.stop)
        self.addCleanup(p_here.stop)

    def _inbox_files(self):
        if not self.inbox_dir.exists():
            return []
        return [p for p in self.inbox_dir.rglob("*") if p.is_file() or p.is_symlink()]

    def _post_api(self, sender, imgs=(), files=()):
        content = {"title": "", "content": [[{"tag": "text", "text": "hello"}]
                                            + [{"tag": "img", "image_key": k} for k in imgs]]}
        if files:
            content["files"] = files
        item = {"msg_type": "post", "body": {"content": json.dumps(content)},
                "sender": {"id": sender, "sender_type": "user"}}
        def api(method, path, params=None, data=None, timeout=90):
            if method == "GET" and "/messages/" in path:
                return True, {"items": [item]}, ""
            return True, {}, ""
        return api

    def test_colleague_post_with_image_or_file_rejected_before_download(self):
        self.ready()
        self._setup_inbox()
        downloads = []
        self.gm.download_images = lambda *a, **k: downloads.append(("img", a)) or []
        self.gm.download_file = lambda *a, **k: downloads.append(("file", a)) or {}

        # Case 1: colleague post with embedded image placeholder
        self.gm.api = self._post_api("ou_c", imgs=["img_k1"])
        self.gm.handle(L2.gev("![Image](img_k1)\n帮我看图", sender="ou_c", mtype="post", mid="om_cp1"))
        self.assertEqual(downloads, [])
        self.assertEqual(self._inbox_files(), [])
        self.assertEqual(self.adapter.prompts, [])

        # Case 2: colleague post with top-level file attachment (no image placeholder in text)
        self.gm.api = self._post_api("ou_c", files=[{"file_key": "file_k1", "file_name": "a.pdf", "is_folder": False}])
        self.gm.handle(L2.gev("帮我看文件", sender="ou_c", mtype="post", mid="om_cp2"))
        self.assertEqual(downloads, [])
        self.assertEqual(self._inbox_files(), [])
        self.assertEqual(self.adapter.prompts, [])

    def test_owner_count_cap_rejected_before_any_download(self):
        self.ready()
        self._setup_inbox()
        downloads = []
        self.gm.download_images = lambda *a, **k: downloads.append(a) or []
        # Stage 7 existing pending images
        self.gm.pending_images["oc_1"] = ([f"/fake/img-{i}.png" for i in range(7)], self.now[0])
        # Post carries 3 more images -> 7 + 3 = 10 > 9 -> rejected before download
        self.gm.api = self._post_api(L2.OWNER, imgs=["img_1", "img_2", "img_3"])
        self.gm.handle(L2.gev("看这些图", mtype="post", mid="om_overcnt"))
        self.assertEqual(downloads, [])
        self.assertEqual(self._inbox_files(), [])
        self.assertEqual(self.adapter.prompts, [])
        # Previously staged valid pending items stay intact
        self.assertEqual(len(self.gm.pending_images["oc_1"][0]), 7)

    def test_owner_byte_cap_cleans_up_temp_files_and_aborts_delivery(self):
        self.ready()
        self._setup_inbox()
        # Write one valid staged 60-byte file
        day_dir = self.inbox_dir / "20261128"
        day_dir.mkdir(parents=True)
        staged_file = day_dir / "om_prev-1.png"
        staged_file.write_bytes(b"a" * 60)
        self.gm.pending_images["oc_1"] = ([str(staged_file)], self.now[0])

        # Post brings 2 files: 30 bytes + 30 bytes; with TOTAL_ATTACH_CAP=100, 60+30+30=120 > 100
        def fake_dl_run(args, timeout=None):
            rel = args[args.index("--output") + 1]
            p = Path(self.tmp.name) / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"%PDF" + b"x" * 26)  # 30 bytes each
            return {"ok": True, "data": {"saved_path": str(p)}}

        self.gm.api = self._post_api(L2.OWNER, files=[
            {"file_key": "file_k1", "file_name": "a.pdf", "is_folder": False},
            {"file_key": "file_k2", "file_name": "b.pdf", "is_folder": False},
        ])
        self.gm.download_file = lambda ref, remaining_bytes=None: attachments.download_file(
            ref, run=fake_dl_run, remaining_bytes=remaining_bytes)
        with patch.object(attachments, "TOTAL_ATTACH_CAP", 100):
            self.gm.handle(L2.gev("看这两个文件", mtype="post", mid="om_overbytes"))

        # Delivery aborted, ZERO terminal prompts, ZERO newly created files left in inbox (only staged_file remains)
        self.assertEqual(self.adapter.prompts, [])
        self.assertEqual(self._inbox_files(), [staged_file])

    def test_owner_valid_post_with_multiple_images_and_files_succeeds(self):
        self.ready()
        self._setup_inbox()

        def fake_dl_run(args, timeout=None):
            rel = args[args.index("--output") + 1]
            ext = ".png" if args[args.index("--type") + 1] == "image" else ""
            p = Path(self.tmp.name) / (rel + ext)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"\x89PNGdata" if ext else b"%PDF-1.4 body")
            return {"ok": True, "data": {"saved_path": str(p)}}

        self.gm.api = self._post_api(
            L2.OWNER,
            imgs=["img_1", "img_2"],
            files=[{"file_key": "file_k1", "file_name": "notes.pdf", "is_folder": False}],
        )
        self.gm.download_images = lambda mid, keys, remaining_bytes=None: attachments.download(
            mid, keys, run=fake_dl_run, remaining_bytes=remaining_bytes)
        self.gm.download_file = lambda ref, remaining_bytes=None: attachments.download_file(
            ref, run=fake_dl_run, remaining_bytes=remaining_bytes)

        self.gm.handle(L2.gev("分析这些附件", mtype="post", mid="om_goodpost"))
        self.assertEqual(len(self.adapter.prompts), 1)
        prompt = self.adapter.prompts[0]
        self.assertIn("2 张图片、1 个文件", prompt)
        self.assertIn("om_goodpost-1.png", prompt)
        self.assertIn("om_goodpost-2.png", prompt)
        self.assertIn("om_goodpost-1-notes.pdf", prompt)
        files = self._inbox_files()
        self.assertEqual(len(files), 3)
        for f in files:
            self.assertEqual(os.stat(f).st_mode & 0o777, 0o600)

    def test_remote_fetch_attachments_enforces_aggregate_cap_and_rolls_back(self):
        with tempfile.TemporaryDirectory() as home:
            cred = Path(home) / ".config" / "lark-bridge" / "app.json"
            cred.parent.mkdir(parents=True)
            cred.write_text(json.dumps({"app_id": "cli_macbotapp00000001", "app_secret": "s3cr3t", "brand": "lark"}))
            os.chmod(cred, 0o600)
            refs = [
                {"message_id": "om_a", "file_key": "img_v3_1", "index": 1, "day": "20261128"},
                {"message_id": "om_a", "file_key": "img_v3_2", "index": 2, "day": "20261128"},
            ]
            lark = TR.FakeLark(image=b"\x89PNG" + b"0" * 16, ctype="image/png")  # 20 bytes each
            with patch.object(ra, "TOTAL_ATTACH_CAP", 30):
                got, why = ra.fetch_attachments(home, refs, urlopen=lark)
            self.assertEqual((got, why), (None, "file_too_large"))
            left = [f for _, _, fs in os.walk(os.path.join(home, ".lark-inbox")) for f in fs]
            self.assertEqual(left, [])

    def _inbox_entries(self):
        """All files, symlinks, and staging dirs inside inbox/<day>/."""
        if not self.inbox_dir.exists():
            return []
        entries = []
        for p in self.inbox_dir.rglob("*"):
            if p.parent == self.inbox_dir and p.is_dir():
                continue  # ignore the <YYYYMMDD> day dir itself
            entries.append(p)
        return sorted(entries)

    def test_download_partial_write_failures_clean_staging_and_abort_delivery(self):
        self.ready()
        self._setup_inbox()
        day = time.strftime("%Y%m%d")
        prev_file = self.inbox_dir / day / "om_prev-1.png"
        prev_file.parent.mkdir(parents=True, exist_ok=True)
        prev_file.write_bytes(b"\x89PNGprev")
        os.chmod(prev_file, 0o600)
        self.gm.pending_images["oc_1"] = ([str(prev_file)], self.now[0])

        def write_partial(args, suffix=""):
            rel = args[args.index("--output") + 1]
            p = Path(self.tmp.name) / (rel + suffix)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"partial-bytes")
            return p

        # 1. File partial write + 234037 RuntimeError -> Refused('file_too_large'), zero new files/dirs
        def fail_234037(args, timeout=None):
            write_partial(args)
            raise RuntimeError("code 234037: file too large")
        ref = {"kind": "file", "message_id": "om_f1", "file_key": "fk1", "index": 1, "name": "big.pdf"}
        with self.assertRaises(attachments.Refused) as cm:
            attachments.download_file(ref, run=fail_234037)
        self.assertEqual(str(cm.exception), "file_too_large")
        self.assertEqual(self._inbox_entries(), [prev_file])

        # 2. Image partial write (with appended .png) + timeout -> zero new files/dirs
        def fail_timeout_img(args, timeout=None):
            write_partial(args, suffix=".png")
            raise subprocess.TimeoutExpired(args, 120)
        with self.assertRaises(subprocess.TimeoutExpired):
            attachments.download("om_i1", ["img_k1"], run=fail_timeout_img)
        self.assertEqual(self._inbox_entries(), [prev_file])

        # 3. Malformed CLI response after partial write -> zero new files/dirs
        def fail_malformed(args, timeout=None):
            write_partial(args, suffix=".png")
            return "not-a-dict"
        with self.assertRaises(RuntimeError):
            attachments.download("om_i2", ["img_k1"], run=fail_malformed)
        self.assertEqual(self._inbox_entries(), [prev_file])

        # 4. Atomic os.replace failure on second image -> rolls back BOTH image 1 and staging of image 2
        def ok_img_run(args, timeout=None):
            p = write_partial(args, suffix=".png")
            return {"ok": True, "data": {"saved_path": str(p)}}
        real_replace = os.replace
        calls = [0]

        def fail_second_replace(src, dst, **kw):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("simulated replace failure")
            return real_replace(src, dst, **kw)
        with patch.object(attachments.os, "replace", side_effect=fail_second_replace):
            with self.assertRaises(OSError):
                attachments.download("om_i3", ["img_k1", "img_k2"], run=ok_img_run)
        self.assertEqual(self._inbox_entries(), [prev_file])

        # 5. End-to-end GroupManager post: image 1 downloads OK, file 2 fails (timeout or 234037) ->
        #    image 1 and partial file 2 both rolled back, ZERO terminal writes, prior pending preserved!
        for file_runner, mid in ((fail_234037, "om_p_234037"), (fail_timeout_img, "om_p_timeout")):
            self.gm.api = self._post_api(
                L2.OWNER, imgs=["img_k1"],
                files=[{"file_key": "fk2", "file_name": "report.pdf", "is_folder": False}],
            )
            self.gm.download_images = lambda m, ks, remaining_bytes=None: attachments.download(
                m, ks, run=ok_img_run, remaining_bytes=remaining_bytes)
            self.gm.download_file = lambda r, remaining_bytes=None, fr=file_runner: attachments.download_file(
                r, run=fr, remaining_bytes=remaining_bytes)
            self.gm.handle(L2.gev("看附件", mtype="post", mid=mid))
            self.assertEqual(self.adapter.prompts, [], mid)
            self.assertEqual(self._inbox_entries(), [prev_file], mid)
            self.assertEqual(self.gm.pending_images["oc_1"][0], [str(prev_file)], mid)

    def test_herdr_adapter_multi_key_menu_and_type_text_post_write_errors_return_delivery_unknown(self):
        fake = THA.FakeHerdr()
        adapter = THA.HerdrAdapter(executable="/test/herdr", session="test-server", allowed_workspace_ids=["w7"],
                                   run=fake)
        binding = adapter.bind("w7:p3")

        # Multi-key menu choice stops before "enter" if agent leaves blocked after "down"
        fake.agent["agent_status"] = "blocked"
        real_call = fake.__call__

        def drop_after_down(args, **kw):
            out = real_call(args, **kw)
            if args[1:4] == ["agent", "send-keys", "w7:p3"] and args[4:] == ["down"]:
                fake.agent["agent_status"] = "idle"
            return out
        adapter2 = THA.HerdrAdapter(executable="/test/herdr", session="test-server", allowed_workspace_ids=["w7"],
                                    run=drop_after_down)
        with self.assertRaises(THA.AdapterError) as cm:
            adapter2.send_keys(binding, ["down", "enter"], human=True, require_blocked=True)
        self.assertTrue(cm.exception.code.startswith("delivery_unknown:"), cm.exception.code)
        sent = [a[4:] for a, _ in fake.calls if a[1:3] == ["agent", "send-keys"]]
        self.assertEqual(sent, [["down"]])

        # type_text wraps post-send-text check failure as delivery_unknown and never sends enter
        fake.calls.clear()
        fake.agent["agent_status"] = "blocked"
        vanish = [False]

        def vanish_after_send_text(args, **kw):
            if args[1:3] == ["pane", "send-text"]:
                fake.calls.append((args, kw))
                vanish[0] = True
                return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True, "result": {}}), "")
            if vanish[0] and args[1:3] in (["agent", "list"], ["agent", "get"]):
                fake.calls.append((args, kw))
                return subprocess.CompletedProcess(args, 1, "", json.dumps({"ok": False, "error": {"code": "not_found"}}))
            return real_call(args, **kw)
        adapter3 = THA.HerdrAdapter(executable="/test/herdr", session="test-server", allowed_workspace_ids=["w7"],
                                    run=vanish_after_send_text)
        with self.assertRaises(THA.AdapterError) as cm:
            adapter3.type_text(binding, "custom", human=True)
        self.assertTrue(cm.exception.code.startswith("delivery_unknown:"), cm.exception.code)
        self.assertFalse(any(a[1:3] == ["agent", "send-keys"] for a, _ in fake.calls))

    def test_post_metadata_refusal_aborts_entire_message_across_all_three_branches(self):
        # 1. Local production default branch (post_attachments)
        self.ready()
        self._setup_inbox()
        day = time.strftime("%Y%m%d")
        prev = self.inbox_dir / day / "om_prev-1.png"
        prev.parent.mkdir(parents=True, exist_ok=True)
        prev.write_bytes(b"\x89PNGprev")
        os.chmod(prev, 0o600)
        self.gm.pending_images["oc_1"] = ([str(prev)], self.now[0])
        downloads = []
        self.gm.download_images = lambda *a, **kw: downloads.append(("img", a)) or []
        self.gm.download_file = lambda *a, **kw: downloads.append(("file", a)) or {}
        self.gm.api = self._post_api(
            L2.OWNER, imgs=["img_k1"],
            files=[
                {"file_key": "fk_ok", "file_name": "ok.pdf", "is_folder": False},
                {"file_key": "fk_exe", "file_name": "installer.exe", "is_folder": False},
            ],
        )
        self.gm.handle(L2.gev("run the attached setup", mtype="post", mid="om_ref_local"))
        self.assertEqual(downloads, [])
        self.assertEqual(self._inbox_entries(), [prev])
        self.assertEqual(self.adapter.prompts, [])
        self.assertEqual(self.adapter.keys, [])
        self.assertEqual(self.adapter.typed, [])
        self.assertEqual(self.gm.pending_images["oc_1"][0], [str(prev)])

        # 2. Injected adapter branch (custom self.images + self.post_files)
        self.gm.images = lambda *a, **kw: downloads.append(("inj_img", a)) or []
        self.gm.post_files = lambda mid, api=None, owner=None: (
            [{"kind": "file", "message_id": mid, "file_key": "fk_ok", "index": 1, "name": "ok.pdf"}],
            [{"index": 2, "name": "dir", "code": "file_refused:folder"}],
        )
        self.gm.handle(L2.gev("check folder", mtype="post", mid="om_ref_inj"))
        self.assertEqual(downloads, [])
        self.assertEqual(self._inbox_entries(), [prev])
        self.assertEqual(self.adapter.prompts, [])
        self.assertEqual(self.gm.pending_images["oc_1"][0], [str(prev)])

        # 3. Remote branch (g["remote"] = True)
        g = self.gm.groups["w1/alpha"]
        g["remote"] = True
        g["remote_input"] = True
        self.gm.image_refs = lambda mid, api=None, owner=None: [{"message_id": mid, "file_key": "img_k1", "index": 1}]
        self.gm.post_files = lambda mid, api=None, owner=None: (
            [{"kind": "file", "message_id": mid, "file_key": "fk_ok", "index": 1, "name": "ok.pdf"}],
            [{"index": 2, "name": "installer.exe", "code": "file_refused:blocked"}],
        )
        self.gm.handle(L2.gev("run remote setup", mtype="post", mid="om_ref_remote"))
        self.assertEqual(downloads, [])
        self.assertEqual(self._inbox_entries(), [prev])
        self.assertEqual(self.adapter.prompts, [])
        self.assertEqual(self.gm.pending_images["oc_1"][0], [str(prev)])


if __name__ == "__main__":
    unittest.main()
