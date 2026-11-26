"""Remote sessions running in herdr on the server (remote_agent.py): found through herdr (no tmux in the session file),
state from herdr, screen through `herdr agent read`, writes through herdr's agent/pane commands, and /model or
/effort restarts the same session id in the same herdr pane. tmux sessions keep working as before."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(HERE.parent / "router"))
sys.path.insert(0, str(HERE))

import remote_agent as ra  # noqa: E402
import test_remote as TR  # noqa: E402

SID = "f51b3105-5f37-40b1-a4db-59db007b07cb"
LINE = "─" * 40
EMPTY = f"{LINE}\n❯ \n{LINE}\n  ⏵⏵ bypass permissions on\n"
PLACEHOLDER = f'{LINE}\n❯ Try "fix lint errors"\n{LINE}\n'
DRAFT = f"{LINE}\n❯ 还没发的话\n{LINE}\n"


class FakeHerdr:
    """herdr (and an absent tmux) for remote_agent: agent list / process-info / read / writes."""

    def __init__(self, agents, screens=(EMPTY,), fg=None):
        self.agents, self.screens, self.fg, self.calls = agents, list(screens), fg or {}, []
        self.on_start = None

    def __call__(self, args, input=None, capture_output=True, text=False, timeout=None, env=None):
        args = list(args)
        if args[0] == "tmux":
            return subprocess.CompletedProcess(args, 1, "" if text else b"", "no server running")
        cmd = args[1:]
        self.calls.append(tuple(cmd))
        out = {"id": "x", "result": {}}
        if cmd[:2] == ["agent", "list"]:
            out["result"] = {"type": "agent_list", "agents": self.agents}
        elif cmd[:2] == ["pane", "process-info"]:
            pane = cmd[cmd.index("--pane") + 1]
            out["result"] = {"type": "pane_process_info", "process_info": {
                "pane_id": pane, "foreground_processes": [{"pid": p, "argv0": None} for p in self.fg.get(pane, [])]}}
        elif cmd[:2] in (["agent", "read"], ["pane", "read"]):
            screen = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
            return subprocess.CompletedProcess(args, 0, screen, "")
        elif cmd[:2] == ["pane", "list"]:
            out["result"] = {"type": "pane_list", "panes": getattr(self, "pane_list", [])}
        elif cmd[:2] == ["agent", "start"] and self.on_start:
            self.on_start()
        return subprocess.CompletedProcess(args, 0, json.dumps(out), "")


class HerdrDiscoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.proc = os.path.join(root, "proc")
        self.fp = TR.FakeProc(self.proc)
        self.sessions = os.path.join(root, "sessions")
        os.makedirs(self.sessions)
        self.uid = os.getuid()
        self.fp.add(100, "bash", 1, tpgid=200)                     # the herdr pane's shell
        self.fp.add(200, "claude", 100, starttime=5555)            # the session, in the foreground
        self.fp.add(201, "claude", 200, pgrp=200, starttime=5600)  # one of its own claude children
        self.agents = [{"agent": "claude", "agent_status": "idle", "pane_id": "w1:p2", "name": "lark-herdr-test",
                        "tab_id": "w1:t2", "workspace_id": "w1", "terminal_id": "term_1"},
                       {"agent": "codex", "agent_status": "idle", "pane_id": "w1:p3"}]
        self.fg = {"w1:p2": [200, 201]}
        for p in (patch.object(ra, "herdr_bin", lambda: "/fake/herdr"), patch.object(ra, "HERDR_SESSION_NAME", "ext2")):
            p.start()
            self.addCleanup(p.stop)

    def session(self, pid=200, **over):
        info = {"pid": pid, "sessionId": SID, "cwd": "/tmp/lark-bridge-tests-1/t", "name": "lark-herdr-test",
                "kind": "interactive", "entrypoint": "cli", "pidDomain": TR.DOMAIN, "procStart": 5555}
        info.update(over)
        with open(os.path.join(self.sessions, f"{pid}.json"), "w") as f:
            json.dump(info, f)

    def fake(self, screens=(EMPTY,)):
        return FakeHerdr(self.agents, screens, self.fg)

    def test_session_in_a_herdr_pane_is_eligible(self):
        self.session()
        run = self.fake()
        panes = ra.all_panes(run, self.proc)
        self.assertEqual(list(panes), ["h:w1:p2", "h:w1:p3"])  # missing tmux is skipped; codex panes listed
        self.assertEqual(panes["h:w1:p2"]["claude_pid"], 200)  # not its claude child
        self.assertEqual((panes["h:w1:p3"]["agent"], panes["h:w1:p3"]["agent_pid"]), ("codex", None))
        ok, bad = ra.discover(self.sessions, TR.DOMAIN, self.uid, panes, self.proc)
        self.assertEqual(bad, [])
        self.assertEqual(len(ok), 1)  # the codex pane has no codex process in its foreground: no record
        self.assertEqual((ok[0]["pane"], ok[0]["herdr"], ok[0]["herdr_name"]), ("h:w1:p2", True, "lark-herdr-test"))

    def test_herdr_session_is_the_hosts_own(self):
        envs = []

        def run(args, **kw):
            envs.append(kw.get("env") or {})
            return subprocess.CompletedProcess(args, 0, '{"result": {"agents": []}}', "")
        ra._herdr(["agent", "list"], run)
        self.assertEqual(envs[-1].get("HERDR_SESSION"), "ext2")
        with patch.object(ra, "HERDR_SESSION_NAME", None):  # no label from the bridge: herdr is left alone
            self.assertIsNone(ra._herdr(["agent", "list"], run))
        self.assertEqual(len(envs), 1)

    def test_not_in_herdr_or_tmux_is_bare(self):
        self.session()
        self.fg = {"w1:p2": [999]}
        ok, bad = ra.discover(self.sessions, TR.DOMAIN, self.uid, ra.all_panes(self.fake(), self.proc), self.proc)
        self.assertEqual(bad, [])
        self.assertEqual((ok[0]["bare"], ok[0]["pane"]), (True, None))  # group with a warning, never typed into

    def test_herdr_pane_herdr_does_not_report_yet_is_not_bare(self):
        self.fp.add(90, "herdr", 1)
        self.fp.add(100, "bash", 90, tpgid=200)
        self.session()
        self.fg = {"w1:p2": [999]}
        ok, bad = ra.discover(self.sessions, TR.DOMAIN, self.uid, ra.all_panes(self.fake(), self.proc), self.proc)
        self.assertEqual(ok, [])
        self.assertIn("not_in_tmux", bad[0]["reasons"])

    def test_background_claude_in_herdr_is_not_foreground(self):
        self.fp.add(200, "claude", 100, tpgid=100, starttime=5555)
        self.session()
        ok, bad = ra.discover(self.sessions, TR.DOMAIN, self.uid, ra.all_panes(self.fake(), self.proc), self.proc)
        self.assertIn("not_foreground", bad[0]["reasons"])

    def test_dim_suggestion_is_not_a_draft(self):
        run = self.fake([f"{LINE}\n❯\xa0\x1b[0m\x1b[7m测\x1b[0m\x1b[2m试：只回复「计时1」。\x1b[0m\r\n{LINE}\n"])
        self.assertEqual(ra.real_draft(ra._capture_escaped("h:w1:p2", run)), "")
        self.assertEqual(run.calls[-1], ("pane", "read", "w1:p2", "--source", "visible", "--ansi"))

    def test_screen_and_placeholder(self):
        run = self.fake([PLACEHOLDER])
        self.assertEqual(ra.capture("h:w1:p2", 30, run=run), PLACEHOLDER)
        self.assertEqual(run.calls[-1], ("agent", "read", "w1:p2", "--source", "visible", "--lines", "30"))
        self.assertEqual(ra.real_draft(PLACEHOLDER), "")
        self.assertEqual(ra.real_draft(DRAFT), "还没发的话")

    def test_a_menu_on_screen_is_blocked_whatever_herdr_says(self):
        self.session()
        self.agents[0]["agent_status"] = "idle"  # herdr 0.9.0 in a named session
        a = ra.Agent(out=io.StringIO(), home=self.tmp.name, proc=self.proc, run=self.fake([TR.MENU_SCREEN]))
        a.domain, a.sessions_dir = TR.DOMAIN, lambda: self.sessions
        a.scan()
        a.screen_state(SID)
        states = [json.loads(l) for l in a.out.getvalue().splitlines() if '"ev":"state"' in l]
        self.assertEqual(states[-1]["status"], "blocked")
        self.assertIn("screen", states[-1])  # the menu is sent along, so the group gets it

    def test_state_comes_from_herdr(self):
        self.session()
        self.agents[0]["agent_status"] = "working"
        a = ra.Agent(out=io.StringIO(), home=self.tmp.name, proc=self.proc, run=self.fake([EMPTY]))
        a.domain, a.sessions_dir = TR.DOMAIN, lambda: self.sessions
        a.scan()
        a.screen_state(SID)
        states = [json.loads(l) for l in a.out.getvalue().splitlines() if '"ev":"state"' in l]
        self.assertEqual(states[-1]["status"], "working")  # the screen alone would have said idle


class LostSessionFileTests(HerdrDiscoverTests):
    """~/.claude/sessions/<pid>.json can vanish on the shared /home before the bridge ever saw it."""

    def setUp(self):
        super().setUp()
        self.home = self.tmp.name
        self.sessions = os.path.join(self.home, ".claude", "sessions")
        os.makedirs(self.sessions)
        self.cwd = os.path.join(self.home, "proj")
        os.makedirs(self.cwd)
        with open(os.path.join(self.proc, "stat"), "w") as f:
            f.write("cpu 1 2 3\nbtime 1000\n")
        os.symlink(self.cwd, os.path.join(self.proc, "200", "cwd"))
        self.project = os.path.join(self.home, ".claude", "projects", self.cwd.replace("/", "-").replace(".", "-")
                                    .replace("_", "-"))
        os.makedirs(self.project)

    def argv(self, *args):
        with open(os.path.join(self.proc, "200", "cmdline"), "wb") as f:
            f.write(b"\0".join(a.encode() for a in ("claude",) + args) + b"\0")

    def transcript(self, sid, mtime=10_000):
        path = os.path.join(self.project, sid + ".jsonl")
        open(path, "w").close()
        os.utime(path, (mtime, mtime))

    def found(self):
        ok, bad = ra.discover(self.sessions, TR.DOMAIN, self.uid, ra.all_panes(self.fake(), self.proc), self.proc)
        return ok

    def test_resumed_session_is_recognised_from_its_command_line(self):
        self.argv("-n", "lark-x", "--resume", SID)
        ok = self.found()
        self.assertEqual([(r["sid"], r["name"], r["pane"], r["sid_source"]) for r in ok],
                         [(SID, "lark-x", "h:w1:p2", "argv")])

    def test_only_transcript_since_it_started(self):
        self.argv("-n", "lark-x")
        other = "11111111-2222-3333-4444-555555555555"
        self.transcript(SID)            # written after the process started (btime 1000 + 5555 ticks)
        self.transcript(other, mtime=5)  # an old session in the same folder
        self.assertEqual([r["sid"] for r in self.found()], [SID])
        self.transcript(other)           # two candidates: nothing
        self.assertEqual(self.found(), [])

    def test_a_session_id_another_session_file_names_is_never_taken(self):
        self.argv("-n", "lark-x")
        self.transcript(SID)
        with open(os.path.join(self.sessions, "999.json"), "w") as f:
            json.dump({"pid": 999, "sessionId": SID, "pidDomain": "linux:other:pid:[1]"}, f)
        self.assertEqual(self.found(), [])

    def test_no_transcript_yet_no_group_yet(self):
        self.argv()
        self.assertEqual(self.found(), [])


class ProjectEffortTests(unittest.TestCase):
    def test_effort_of_assistant_entries_is_kept(self):
        e = {"type": "assistant", "effort": "medium", "message": {"model": "claude-sonnet-5-5", "content": []}}
        self.assertEqual(ra.project(e)["effort"], "medium")
        self.assertNotIn("effort", ra.project(dict(e, effort="x" * 40)))
        self.assertNotIn("effort", ra.project({"type": "user", "effort": "high", "message": {"content": "hi"}}))


class CloseTestPaneTests(HerdrDiscoverTests):
    def test_only_shell_panes_left_in_the_test_folder_are_closed(self):
        root = ra.test_root()
        test = os.path.join(root, "lark-herdr-test")
        self.fp.add(300, "bash", 1)
        self.fg.update({"w1:p2": [300], "w1:p3": [200], "w1:p4": [300]})  # p3 still runs claude
        run = self.fake()
        run.pane_list = [{"pane_id": "w1:p2", "cwd": test + " (deleted)"}, {"pane_id": "w1:p3", "cwd": test},
                         {"pane_id": "w1:p4", "cwd": "/hm/x/work"}, {"pane_id": "w1:p5", "cwd": "/tmp/elsewhere"}]
        self.assertEqual(ra.close_herdr_panes([test], run, self.proc), ["w1:p2"])
        self.assertEqual([c for c in run.calls if c[:2] == ("pane", "close")], [("pane", "close", "w1:p2")])


class SshOwnSessionTests(unittest.TestCase):
    def test_the_link_ssh_runs_in_a_session_of_its_own(self):
        import remote
        seen = {}

        class P:
            def __init__(self, cmd, **kw):
                seen.update(kw)
                raise OSError("stop here")
        link = remote.HostLink("ext2", "ext2-ssh", lambda *a: None, lambda *a: None, popen=P)
        try:
            link.run_once()
        except OSError:
            pass
        self.assertIs(seen.get("start_new_session"), True)
        self.assertNotIn("ControlPath", " ".join(remote.command("ext2-ssh")))  # still gatectl's master


class HerdrSendTests(HerdrDiscoverTests):
    def agent(self, screens=(EMPTY,)):
        self.run = self.fake(screens)
        a = ra.Agent(out=io.StringIO(), home=self.tmp.name, proc=self.proc, run=self.run)
        a.domain, a.sessions_dir = TR.DOMAIN, lambda: self.sessions
        return a

    def req(self, **over):
        r = {"action": "prompt", "sid": SID, "pid": 200, "pane": "h:w1:p2", "text": "跑一下测试", "req": "r1"}
        r.update(over)
        return r

    def send(self, agent, req):
        with patch.object(ra, "DELIVERY_WAIT", 0.0):
            return ra.send(agent, req, sleep=lambda s: None)

    def writes(self):
        return [c for c in self.run.calls if c[:2] in (("agent", "prompt"), ("agent", "send-keys"),
                                                       ("pane", "send-text"), ("pane", "send-keys"))]

    def test_prompt_type_keys_and_discard(self):
        self.session()
        self.assertEqual(self.send(self.agent(), self.req())["stage"], "submitted")
        self.assertEqual(self.writes(), [("agent", "prompt", "w1:p2", "跑一下测试")])
        self.send(self.agent(), self.req(action="keys", keys=["down", "enter", "esc"]))
        self.assertEqual(self.writes(), [("agent", "send-keys", "w1:p2", "down"), ("agent", "send-keys", "w1:p2", "enter"),
                                         ("agent", "send-keys", "w1:p2", "esc")])
        self.agents[0]["agent_status"] = "blocked"
        self.send(self.agent([TR.MENU_SCREEN]), self.req(action="type", text="自定义答案"))
        self.assertEqual(self.writes(), [("pane", "send-text", "w1:p2", "自定义答案"), ("pane", "send-keys", "w1:p2", "enter")])
        self.agents[0]["agent_status"] = "idle"
        res = self.send(self.agent([DRAFT, EMPTY]), self.req(action="clear_draft"))
        self.assertEqual((res["stage"], self.writes()[0]), ("submitted", ("pane", "send-keys", "w1:p2", "ctrl+u")))

    def test_refusals_touch_nothing(self):
        self.session()
        for screens, status, req, reason in (
                ([DRAFT], "idle", self.req(), "draft_in_input_box"),
                ([EMPTY], "blocked", self.req(), "not_ready:blocked"),
                ([EMPTY], "idle", self.req(pid=201), "identity_changed"),
                ([EMPTY], "idle", self.req(action="keys", keys=["rm"]), "key_not_allowed")):
            self.agents[0]["agent_status"] = status
            res = self.send(self.agent(screens), req)
            self.assertEqual((res["stage"], res["reason"]), ("not_sent", reason), reason)
            self.assertEqual(self.writes(), [], reason)

    def test_relaunch_in_the_same_herdr_pane(self):
        self.session()
        a = self.agent()

        def started():  # the new process of the same session, in the same pane
            self.fp.add(300, "claude", 100, starttime=7777)
            self.fg["w1:p2"] = [300]
            os.remove(os.path.join(self.sessions, "200.json"))
            self.session(300, procStart=7777)
        self.run.on_start = started
        alive = [True, False]
        with patch.object(ra, "_cmdline", lambda pid, proc="/proc": ["claude", "-n", "lark-herdr-test",
                                                                     "--dangerously-skip-permissions"]):
            req = self.req(action="relaunch", model="claude-sonnet-5-5", effort="medium")
            rec = {"pane": "h:w1:p2", "pid": 200, "sid": SID, "herdr_name": "lark-herdr-test"}
            res = ra._relaunch_herdr(a, rec, ra.relaunch_args(["claude", "-n", "lark-herdr-test",
                                                               "--dangerously-skip-permissions"], SID,
                                                              "claude-sonnet-5-5", "medium"),
                                     "claude ...", lambda: alive.pop(0) if alive else False,
                                     sleep=lambda s: None, clock=iter(range(10000)).__next__)
        self.assertEqual((res["stage"], res["pid"]), ("submitted", 300))
        self.assertEqual(self.writes()[0], ("agent", "prompt", "w1:p2", "/exit"))
        start = next(c for c in self.run.calls if c[:2] == ("agent", "start"))
        self.assertEqual(start[2:], ("lark-herdr-test", "--kind", "claude", "--pane", "w1:p2", "--timeout", "60000", "--",
                                     "-n", "lark-herdr-test", "--dangerously-skip-permissions", "--resume", SID,
                                     "--model", "claude-sonnet-5-5", "--effort", "medium"))
        self.assertIsNotNone(req)

    def test_relaunch_needs_a_shell_under_the_session(self):
        self.fp.add(200, "claude", 1, starttime=5555)  # started by something that is not the pane's shell
        self.session()
        res = self.send(self.agent(), self.req(action="relaunch", model="claude-opus-5-5"))
        self.assertEqual((res["stage"], res["reason"]), ("not_sent", "no_shell_in_pane"))
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()
