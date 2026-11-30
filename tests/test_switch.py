"""/model and /effort in a session's group: owner only; Claude Code's own commands are never passed through (they
would also change the default for every new session); the switch relaunches the same session id with --model /
--effort while it is idle (queued while busy), and the next turn's transcript entry is what confirms it."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(HERE.parent / "router"))
sys.path.insert(0, str(HERE))

import groups  # noqa: E402
import herdr_adapter as ha  # noqa: E402
import remote_agent as ra  # noqa: E402
import rules  # noqa: E402
from herdr_adapter import AdapterError, Binding  # noqa: E402
import test_layer2 as L2  # noqa: E402  (module import: its TestCase classes are not collected twice)
import test_remote as TR  # noqa: E402


def setUpModule():  # the remote cases need the remote hosts on the Mac side, as in test_remote
    TR.setUpModule()


def tearDownModule():
    TR.tearDownModule()

SID = "2d395b2d-d75a-43a9-80f2-4d8d617a9683"
LINE = "─" * 30


def box(text=""):
    return f"{LINE}\n❯ {text}\n{LINE}\n"


class ParseTests(unittest.TestCase):
    def d(self, text, sender=L2.OWNER, stype="user"):
        return rules.decide(L2.gev(text, sender=sender, stype=stype, at_bot=sender != L2.OWNER), owner=L2.OWNER,
                            bot_open_id=L2.BOT, bot_name="macbot", humans_in_group=2)

    def test_owner_only_and_never_passed_through(self):
        d = self.d("/model Sonnet")
        self.assertEqual((d.kind, d.command, d.arg), ("command", "model", "Sonnet"))
        self.assertEqual((self.d("/effort").command, self.d("/effort").arg), ("effort", ""))
        self.assertEqual(self.d("/model opus", sender="ou_c").kind, "reject")
        self.assertEqual(self.d("/model opus", sender="ou_c", stype="app").kind, "reject")
        self.assertEqual(self.d("//model opus").kind, "reject")
        self.assertEqual(self.d("//effort max").kind, "reject")
        self.assertEqual(self.d("//compact").command, "passthrough:/compact")

    def test_names(self):
        self.assertEqual([ra.resolve_model(x) for x in ("opus", "Fable", "sonnet", "HAIKU", "claude-opus-5-5",
                                                         "claude-fable-5-2[1m]", "gpt-5", "opus; rm", "")],
                         ["claude-opus-5-5", "claude-fable-5-2", "claude-sonnet-5-5", "claude-haiku-5-5",
                          "claude-opus-5-5", "claude-fable-5-2[1m]", None, None, None])
        self.assertEqual(ra.model_label("claude-sonnet-5-5"), "Sonnet 5.5")
        self.assertEqual(ra.model_label("claude-fable-5-2[1m]"), "Fable 5.2 (1M)")

    def test_relaunch_args_keep_the_session_and_its_flags(self):
        argv = ["claude", "-n", "my test", "--dangerously-skip-permissions", "--model", "claude-opus-5-5",
                "--effort", "xhigh", "--resume", "old"]
        self.assertEqual(ra.relaunch_args(argv, SID, "claude-sonnet-5-5", None),
                         ["-n", "my test", "--dangerously-skip-permissions", "--resume", SID,
                          "--model", "claude-sonnet-5-5", "--effort", "xhigh"])
        self.assertEqual(ra.relaunch_args(["claude", "fix the bug", "--permission-mode=plan"], SID, None, "low"),
                         ["--permission-mode=plan", "--resume", SID, "--effort", "low"])
        for flag in ("--add-dir", "--mcp-config", "--settings", "-p"):
            with self.assertRaises(ValueError):
                ra.relaunch_args(["claude", flag, "x"], SID, "claude-opus-5-5", None)


class GroupSwitchTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready
    write = L2.GroupManagerTests.write

    def prep(self, status="idle", fail=None):
        self.ready()
        self.relaunches = []

        def relaunch(b, **kw):
            self.relaunches.append(kw)
            if fail:
                raise AdapterError(fail)
            return {"stage": "submitted"}
        self.adapter.relaunch = relaunch
        self.adapter.status_value = status
        self.gm.background = lambda fn: fn()
        self.g = self.gm.groups["w1/alpha"]
        self.g.update(model_seen="claude-opus-5-5", effort_seen="xhigh")

    def cmd(self, text):
        self.gm.handle(L2.gev(text, at_bot=False))
        return [s["text"] for s in self.sent if s["chat"] == "oc_1"]

    def turn(self, model, effort, ts="2033-05-18T03:40:01.000Z"):
        self.write({"type": "user", "timestamp": ts, "message": {"content": "hi"}},
                   {"type": "assistant", "timestamp": ts, "effort": effort,
                    "message": {"model": model, "content": [{"type": "text", "text": "ok"}]}},
                   {"type": "system", "subtype": "turn_duration", "timestamp": ts})
        self.gm.tail()

    def test_no_argument_shows_the_combination_and_choices_without_a_menu(self):
        self.prep()
        out = self.cmd("/model")
        self.assertTrue(any("Opus 5.5 + xhigh" in t and "sonnet" in t and "xhigh" in t for t in out), out)
        self.cmd("/effort")
        self.assertEqual((self.adapter.prompts, self.adapter.keys, self.relaunches), ([], [], []))
        self.assertIn("模型：Opus 5.5 + xhigh", self.cmd("/status")[-1])
        self.assertIn("会话号：", self.cmd("/status")[-1])

    def test_bad_values_are_refused_with_the_choices(self):
        self.prep()
        self.assertIn("不认识的模型「gpt-5」", self.cmd("/model gpt-5")[-1])
        self.assertIn("low、medium、high、xhigh、max", self.cmd("/effort extreme")[-1])
        self.assertIn("已经是 Opus 5.5 + xhigh", self.cmd("/model opus")[-1])
        self.assertEqual(self.relaunches, [])

    def test_switch_relaunches_then_the_next_turn_confirms_it(self):
        self.prep()
        out = self.cmd("/model sonnet")
        self.assertEqual(self.relaunches, [{"name": "alpha", "sid": "sid-1", "model": "claude-sonnet-5-5",
                                            "effort": "xhigh", "human": True}])  # effort kept as it was
        self.assertTrue(any("🔄" in t and "同一个会话号" in t for t in out))
        self.assertTrue(any("✅ 已重开" in t and "--model claude-sonnet-5-5" in t for t in out))
        self.assertTrue(self.g.get("restarting"))
        self.gm.sync(force=True)  # the same session (new pid in real life) comes back: still the same group
        self.assertNotIn("restarting", self.g) if self.adapter.pid != self.g.get("pid") else None
        self.sent.clear()
        self.turn("claude-sonnet-5-5", "xhigh")
        self.assertTrue(any("✅ 核实：这一轮实际用的是 Sonnet 5.5 + xhigh" in s["text"] for s in self.sent))
        self.sent.clear()
        self.turn("claude-sonnet-5-5", "xhigh")
        self.assertFalse(any("核实" in s["text"] for s in self.sent))  # once

    def test_mismatch_is_reported(self):
        self.prep()
        self.cmd("/effort medium")
        self.assertEqual(self.relaunches[0]["effort"], "medium")
        self.sent.clear()
        self.turn("claude-opus-5-5", "xhigh")
        self.assertTrue(any("⚠️ 核实" in s["text"] and "不一样" in s["text"] for s in self.sent))

    def test_busy_session_is_switched_once_it_is_idle(self):
        self.prep(status="working")
        out = self.cmd("/effort medium")
        self.assertEqual(self.relaunches, [])
        self.assertTrue(any("在干活" in t and "空闲" in t for t in out))
        self.assertIn("排队中", self.cmd("/model")[-1])
        self.cmd("/model sonnet")  # a newer request joins the queued one
        self.gm.tail()
        self.assertEqual(self.relaunches, [])
        self.adapter.status_value = "idle"
        self.gm.tail()
        self.assertEqual([(r["model"], r["effort"]) for r in self.relaunches], [("claude-sonnet-5-5", "medium")])
        self.gm.tail()
        self.assertEqual(len(self.relaunches), 1)

    def test_background_work_keeps_the_request_until_it_is_done(self):
        self.prep(fail="background_work")
        self.cmd("/effort medium")
        self.assertEqual(len(self.relaunches), 1)
        self.assertTrue(any("后台任务在跑" in s["text"] for s in self.sent))
        self.assertNotIn("restarting", self.g)
        self.gm.tail()  # not again right away
        self.assertEqual(len(self.relaunches), 1)
        self.now[0] += 31
        self.gm.tail()
        self.assertEqual(len(self.relaunches), 2)
        self.assertEqual(sum("后台任务在跑" in s["text"] for s in self.sent), 1)  # said once
        self.assertEqual(sum("🔄" in s["text"] for s in self.sent), 1)

    def test_failure_after_exit_says_how_to_start_it_again(self):
        self.prep(fail="relaunch_failed:agent_exists")
        self.g["start_argv"] = ["claude", "-n", "alpha", "--dangerously-skip-permissions"]
        out = self.cmd("/model sonnet")
        self.assertTrue(any("会话已经退出" in t and "claude -n alpha --dangerously-skip-permissions --resume sid-1 "
                            "--model claude-sonnet-5-5 --effort xhigh" in t for t in out), out)
        self.assertFalse(any("照旧在跑" in t for t in out))
        self.assertIn("restarting", self.g)  # not reported missing at once

    def test_failure_says_why_and_leaves_the_session_alone(self):
        self.prep(fail="draft_in_input_box")
        out = self.cmd("/model fable")
        self.assertTrue(any("没切成" in t and "草稿" in t for t in out))
        self.assertNotIn("restarting", self.g)
        self.assertNotIn("switch_expect", self.g)

    def test_relaunching_session_is_not_reported_missing(self):
        self.prep()
        self.g["restarting"] = int(self.now[0])
        self.adapter.agents = []
        self.gm.sync(force=True)
        self.assertNotIn("missing_since", self.g)
        self.now[0] += groups.RESTART_GRACE + 1
        self.gm.sync(force=True)
        self.assertIn("missing_since", self.g)

    def test_other_sessions_and_the_front_desk_cannot_switch(self):
        self.prep()
        self.cmd("/model sonnet")  # owner: fine
        self.relaunches.clear()
        self.gm.handle(L2.gev("/model haiku", sender="ou_c", at_bot=False))
        self.gm.handle(L2.gev("/model haiku", sender="ou_bot2", stype="app"))
        self.assertEqual(self.relaunches, [])
        res = self.gm._ask({"to": "alpha", "from": "Lark 前台", "text": "/model haiku", "kind": "frontdesk",
                            "created": self.now[0]})
        self.assertEqual(res, "refused:model_switch_is_for_the_owner")
        with self.assertRaises(AdapterError):
            self.gm._deliver("w1/alpha", self.g, self.adapter.bind("w1:p1"), " /Effort max", origin="x")
        self.assertEqual(self.adapter.prompts, [])


class FrontdeskExitTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def test_exit_follows_the_group_exit_steps_and_says_who_asked(self):
        import ask
        import common
        self.ready()
        self.adapter.status_value = "working"
        finals = []
        self.gm.finalize = lambda key, reason, **kw: (finals.append((key, reason)), True)[1]
        with patch.object(groups, "pid_alive", lambda pid: False):
            ask.submit(ask.FRONTDESK, "alpha", "", kind="frontdesk", quote="project-c 那个可以退出关闭了", exit=True,
                       asks_dir=self.gm.asks_dir, clock=lambda: self.now[0])
            self.gm.asks()
        self.assertEqual(self.adapter.keys, [["esc"]])
        self.assertEqual(self.adapter.prompts, ["/exit"])  # only /exit: the user's words are never typed in
        self.assertEqual(finals, [("w1/alpha", "用户经前台要求关闭")])
        self.assertTrue(any("用户在私信里让前台关闭" in s["text"] and "project-c 那个可以退出关闭了" in s["text"]
                            for s in self.sent))
        outcome = [common.read_json(p, {})["outcome"] for p in (self.gm.asks_dir / "done").glob("*.json")]
        self.assertEqual(outcome, ["exited"])

    def test_only_the_front_desk(self):
        import ask
        with self.assertRaises(ValueError):
            ask.submit("beta", "alpha", "", exit=True, asks_dir=self.gm.asks_dir)
        self.ready()
        self.assertEqual(self.gm._ask_exit("w1/alpha", self.gm.groups["w1/alpha"], {"exit": True}, False),
                         "refused:exit_is_for_the_front_desk")
        self.assertEqual(self.adapter.prompts, [])


class RemoteSwitchTests(unittest.TestCase):
    setUp = TR.RemoteInputTests.setUp
    tearDown = TR.RemoteInputTests.tearDown
    msg = TR.RemoteInputTests.msg
    open_input = TR.RemoteInputTests.open_input
    fake_ssh = TR.RemoteInputTests.fake_ssh

    def test_question_is_always_answered_a_switch_needs_input_on(self):
        self.backend.on_event("ext2", {"ev": "state", "sid": "sid-r1", "status": "idle"})
        self.gm.groups[self.key].update(model_seen="claude-fable-5-2", effort_seen="medium")
        self.gm.handle(self.msg("/model", at=False))
        self.assertTrue(any("Fable 5.2 + medium" in t for t in self.sent))
        self.gm.handle(self.msg("/model opus", at=False))
        self.assertTrue(any("只出不进" in t for t in self.sent))
        self.assertEqual(self.writes, [])
        self.gm.background = lambda fn: fn()
        self.open_input()
        self.gm.handle(self.msg("/model opus", at=False))
        self.assertEqual([(w["action"], w.get("model"), w.get("effort")) for w in self.writes],
                         [("relaunch", "claude-opus-5-5", "medium")])
        self.assertTrue(any("✅ 已重开" in t for t in self.sent))


class HerdrRelaunchTests(unittest.TestCase):
    def adapter(self, status="idle", screen="❯ \n", alive=(True, False)):
        a = ha.HerdrAdapter("herdr", "lark", ["w1"], run=self.fake_run)
        self.calls, self.states = [], list(alive)
        a.list_agents = lambda: []
        a._check = lambda b: {"agent_status": status}
        a.read = lambda b, n=45: screen
        a.prompt = lambda b, text: self.calls.append(("prompt", text))
        return a

    def fake_run(self, cmd, **kw):
        self.calls.append(tuple(cmd[1:]))

        class R:
            returncode, stdout, stderr = 0, "{}", ""
        return R()

    def go(self, a, **kw):
        b = Binding("lark", "w1", "w1:pF", "t", "id", SID, 51456)
        t = [0.0]
        argv = ["claude", "-n", "lark-switch-test", "--dangerously-skip-permissions", "--model", "claude-opus-5-5"]
        return a.relaunch(b, name="lark-switch-test", sid=SID, model="claude-sonnet-5-5", effort="medium",
                          human=True, sleep=lambda s: t.__setitem__(0, t[0] + s), clock=lambda: t[0],
                          argv_of=lambda pid: argv,
                          shell_of=kw.get("shell_of", lambda pid: True),
                          alive=lambda pid: self.states.pop(0) if self.states else False)

    def test_exit_then_same_session_in_the_same_pane(self):
        a = self.adapter()
        self.assertTrue(self.go(a)["relaunched"])
        self.assertEqual(self.calls[0], ("prompt", "/exit"))
        self.assertEqual(self.calls[1], ("agent", "start", "lark-switch-test", "--kind", "claude", "--pane", "w1:pF",
                                         "--timeout", "60000", "--", "-n", "lark-switch-test",
                                         "--dangerously-skip-permissions", "--resume", SID,
                                         "--model", "claude-sonnet-5-5", "--effort", "medium"))

    def test_waits_for_herdr_to_free_the_pane_and_retries(self):
        a = self.adapter()
        lists = [[{"pane_id": "w1:pF"}], []]
        a.list_agents = lambda: lists.pop(0) if lists else []
        results = [(1, '{"error": {"code": "agent_exists"}}'), (0, "")]

        def run(cmd, **kw):
            self.calls.append(tuple(cmd[1:]))
            rc, err = results.pop(0)

            class R:
                returncode, stdout, stderr = rc, "{}", err
            return R()
        a.run = run
        self.assertTrue(self.go(a)["relaunched"])
        self.assertEqual(sum(c[:2] == ("agent", "start") for c in self.calls), 2)
        self.assertEqual(lists, [])
        a = self.adapter()
        a.list_agents = lambda: []
        a.run = lambda cmd, **kw: type("R", (), {"returncode": 1, "stdout": "", "stderr": '{"error": {"code": "x_y"}}'})()
        self.states = [True, False]
        with self.assertRaises(AdapterError) as cm:
            self.go(a)
        self.assertEqual(cm.exception.code, "relaunch_failed:x_y")

    def test_exit_dialog_is_answered_stay(self):
        a = self.adapter()
        screens = ["❯ \n", "Background work is running\n  ❯ 1. Exit and stop tasks\n"]
        a.read = lambda b, n=45: screens.pop(0) if len(screens) > 1 else screens[0]
        self.states = [True, True, True]
        with self.assertRaises(AdapterError) as cm:
            self.go(a)
        self.assertEqual(cm.exception.code, "background_work")
        self.assertEqual(self.calls[-1], ("agent", "send-keys", "w1:pF", "esc"))
        self.assertFalse(any(c[:2] == ("agent", "start") for c in self.calls))

    def test_refusals_touch_nothing(self):
        for kw, code in (({"status": "working"}, "not_ready:working"),
                         ({"screen": "❯ 还没发的话\n"}, "draft_in_input_box"),
                         ({"screen": "❯ \n  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage\n"}, "background_work")):
            a = self.adapter(**kw)
            with self.assertRaises(AdapterError) as cm:
                self.go(a)
            self.assertEqual(cm.exception.code, code)
            self.assertEqual(self.calls, [])
        a = self.adapter()
        with self.assertRaises(AdapterError) as cm:
            self.go(a, shell_of=lambda pid: False)
        self.assertEqual((cm.exception.code, self.calls), ("no_shell_in_pane", []))
        with self.assertRaises(AdapterError):
            a.relaunch(Binding("lark", "w1", "w1:pF", "t", "id", SID, 1), name="x", sid=SID, model="m", human=False)
        self.assertEqual(ha.input_box_draft('❯ Try "fix lint errors"\n'), "")


class RemoteAgentRelaunchTests(unittest.TestCase):
    def setUp(self):
        self.typed, self.clock = [], [0.0]
        self.alive = [True, True, False]

        class Agent:
            run = None
            proc = "/proc"
            domain, uid = "d", 1000

            def sessions_dir(self):
                return "/s"
        self.agent = Agent()
        self.rec = {"pane": "%3", "pid": 500, "sid": SID}
        self.panes = {"%3": {"pane_pid": 400, "session": "lark"}}
        stats = {500: {"ppid": 400, "comm": "claude"}, 400: {"ppid": 1, "comm": "-bash"}}
        def fake_tmux(args, run, data=None, *, output=None):
            if output is not None:
                r = run(["tmux"] + list(args), capture_output=True, timeout=10)
                if r.returncode != 0:
                    return None
                out = r.stdout
                if output == "bytes":
                    return out.decode("utf-8", "replace") if isinstance(out, (bytes, bytearray)) else str(out or "")
                return out if isinstance(out, str) else out.decode("utf-8", "replace")
            self.typed.append(args)
            return True
        self.patches = [
            patch.object(ra, "proc_stat", lambda pid, proc="/proc": stats.get(pid)),
            patch.object(ra, "_cmdline", lambda pid, proc="/proc": ["/hm/x/.local/bin/claude", "-n", "lark-test",
                                                                   "--dangerously-skip-permissions", "做点事"]),
            patch.object(ra, "_tmux", fake_tmux),
            patch.object(ra, "tmux_panes", lambda run: self.panes),
            patch.object(ra, "discover", lambda *a, **k: ([{"sid": SID, "pid": 777, "pane": "%3"}], [])),
        ]
        for p in self.patches:
            p.start()
            self.addCleanup(p.stop)

    def go(self, req=None, status="idle", escaped=box(), after_exit=box()):
        def run(cmd, **kw):
            class R:
                returncode = 0
                stdout = after_exit.encode() if "capture-pane" in cmd else "bash\n"
            return R()
        self.agent.run = run
        return ra.relaunch(self.agent, self.rec, req or {"model": "claude-opus-5-5"}, escaped, status,
                           lambda: self.alive.pop(0) if self.alive else False, self.panes,
                           sleep=lambda s: self.clock.__setitem__(0, self.clock[0] + s), clock=lambda: self.clock[0])

    def test_exit_and_type_the_same_session_back_into_the_shell(self):
        res = self.go()
        self.assertEqual((res["stage"], res["pid"]), ("submitted", 777))
        self.assertEqual(self.typed[0], ["send-keys", "-t", "%3", "-l", "/exit"])
        line = self.typed[2][-1]
        self.assertEqual(line, "/hm/x/.local/bin/claude -n lark-test --dangerously-skip-permissions --resume "
                               + SID + " --model claude-opus-5-5")
        self.assertNotIn("做点事", line)

    def test_refusals(self):
        self.assertEqual(self.go(status="working")["reason"], "not_ready:working")
        self.assertEqual(self.go(escaped=box("草稿"))["reason"], "draft_in_input_box")
        self.assertEqual(self.go({"model": "opus; rm -rf ~"})["reason"], "bad_request")
        self.assertEqual(self.go({"effort": "ultra"})["reason"], "bad_request")
        self.assertEqual(self.go(escaped=box() + "  ⏵⏵ bypass permissions on · 1 shell · ↓ to manage\n")["reason"],
                         "background_work")
        self.assertEqual(self.typed, [])
        self.alive = [True, True, True]
        res = self.go(after_exit="Background work is running\nThe following will stop when you exit:\n")
        self.assertEqual((res["stage"], res["reason"]), ("not_sent", "background_work"))
        self.assertEqual(self.typed[-1], ["send-keys", "-t", "%3", "Escape"])  # "Stay": nothing is stopped
        self.typed.clear()
        self.panes["%3"]["pane_pid"] = 500  # claude is the pane's own program: nothing to type into after /exit
        self.assertEqual(self.go()["reason"], "no_shell_in_pane")
        self.assertEqual(self.typed, [])


if __name__ == "__main__":
    unittest.main()
