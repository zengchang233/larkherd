"""/move-herdr: a remote session started straight in an ssh window is moved into the server's herdr from the
phone. The host waits for the turn to end, stops the old process, makes sure it is gone and nothing else holds the
session (never two writers), then resumes the same session id in a new herdr tab with its own flags. Test sessions
(testdirs.py folders) never @ the user and are never red."""
import io
import json
import os
import shutil
import signal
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

import groups  # noqa: E402
import levels  # noqa: E402
import remote_agent as ra  # noqa: E402
import rules  # noqa: E402
from herdr_adapter import AdapterError  # noqa: E402
import test_layer2 as L2  # noqa: E402
import test_remote as TR  # noqa: E402
import test_remote_herdr as TH  # noqa: E402

SID = "9a58f6d6-a2e3-40b8-8ebb-c88e1591dcfc"


class Herdr(TH.FakeHerdr):
    def __init__(self, workspaces=("w1",)):
        super().__init__([], (TH.EMPTY,), {})
        self.workspaces = list(workspaces)

    def __call__(self, args, input=None, capture_output=True, text=False, timeout=None, env=None):
        cmd = list(args)[1:]
        if cmd[:2] == ["workspace", "list"]:
            self.calls.append(tuple(cmd))
            body = {"result": {"workspaces": [{"workspace_id": w} for w in self.workspaces]}}
            return TH.subprocess.CompletedProcess(args, 0, json.dumps(body), "")
        if cmd[:2] == ["tab", "create"]:
            self.calls.append(tuple(cmd))
            return TH.subprocess.CompletedProcess(args, 0, json.dumps({"result": {"root_pane": {"pane_id": "w1:p9"}}}),
                                                  "")
        return super().__call__(args, input, capture_output, text, timeout, env)


class MoveOnHostTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = self.tmp.name
        self.proc = os.path.join(root, "proc")
        self.fp = TR.FakeProc(self.proc)
        self.home = os.path.join(root, "home")
        self.cwd = os.path.join(root, "work", "lark-bare")
        os.makedirs(self.cwd)
        os.makedirs(os.path.join(self.home, ".claude", "sessions"))
        self.fp.add(100, "bash", 1, tty_nr=TR.PTS3, tpgid=200)       # the ssh window's shell
        self.fp.add(200, "claude", 100, tty_nr=TR.PTS3, starttime=5555)
        with open(os.path.join(self.proc, "200", "cmdline"), "wb") as f:
            f.write(b"\0".join([b"claude", b"-n", b"lark-bare", b"--dangerously-skip-permissions",
                                b"--model", b"claude-opus-5-5", b"--effort", b"high"]) + b"\0")
        os.symlink(self.cwd, os.path.join(self.proc, "200", "cwd"))
        info = {"pid": 200, "sessionId": SID, "cwd": self.cwd, "name": "lark-bare", "kind": "interactive",
                "entrypoint": "cli", "pidDomain": TR.DOMAIN, "procStart": 5555}
        with open(os.path.join(self.home, ".claude", "sessions", "200.json"), "w") as f:
            json.dump(info, f)
        self.transcript = Path(self.home, ".claude", "projects", ra.re.sub(r"[^A-Za-z0-9]", "-", self.cwd),
                               SID + ".jsonl")
        self.transcript.parent.mkdir(parents=True)
        self.herdr = Herdr()
        self.agent = ra.Agent(out=io.StringIO(), home=self.home, proc=self.proc, run=self.herdr)
        self.agent.domain, self.agent.uid = TR.DOMAIN, os.getuid()
        self.kills = []
        self.dies_on = signal.SIGTERM
        for p in (patch.object(ra, "herdr_bin", lambda: "/fake/herdr"), patch.object(ra, "HERDR_SESSION_NAME", "ext2"),
                  patch.object(ra.os, "kill", self.kill)):
            p.start()
            self.addCleanup(p.stop)

    def kill(self, pid, sig):
        self.kills.append((pid, sig))
        if self.dies_on is not None and sig == self.dies_on:
            shutil.rmtree(os.path.join(self.proc, str(pid)))

    def history(self, *entries):
        with open(self.transcript, "a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def done_turn(self):
        self.history({"type": "user", "message": {"content": "hi"}},
                     {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
                     {"type": "system", "subtype": "turn_duration"})

    def move(self):
        return ra.move_to_herdr(self.agent, {"sid": SID, "pid": 200, "procStart": 5555}, sleep=lambda s: None)

    def started(self):
        return [c for c in self.herdr.calls if c[:2] == ("agent", "start")]

    def test_idle_session_is_stopped_then_resumed_in_herdr_with_its_flags(self):
        self.done_turn()
        res = self.move()
        self.assertEqual((res["stage"], res["pane"], res["resumed"]), ("submitted", "w1:p9", True))
        self.assertEqual(self.kills, [(200, signal.SIGTERM)])
        start = self.started()[0]
        args = list(start[start.index("--") + 1:])
        self.assertEqual(args, ["-n", "lark-bare", "--dangerously-skip-permissions", "--resume", SID,
                                "--model", "claude-opus-5-5", "--effort", "high"])
        self.assertIn(("tab", "create", "--workspace", "w1", "--cwd", self.cwd, "--label", "lark-bare", "--no-focus"),
                      self.herdr.calls)
        self.assertLess(self.herdr.calls.index(next(c for c in self.herdr.calls if c[:2] == ("tab", "create"))),
                        self.herdr.calls.index(start))

    def test_busy_session_is_left_alone(self):
        self.history({"type": "user", "message": {"content": "do it"}},
                     {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash"}]}})
        self.assertEqual(self.move(), {"stage": "not_sent", "reason": "busy"})
        self.assertEqual((self.kills, self.started()), ([], []))

    def test_old_process_that_will_not_exit_is_never_doubled(self):
        self.done_turn()
        self.dies_on = None
        clock = iter(range(0, 10 ** 6, 5))
        res = ra.move_to_herdr(self.agent, {"sid": SID, "pid": 200, "procStart": 5555}, sleep=lambda s: None,
                               clock=lambda: next(clock))
        self.assertEqual(res["stage"], "unknown")
        self.assertEqual(res["reason"], "old_process_still_running")
        self.assertEqual([s for _, s in self.kills], [signal.SIGTERM, signal.SIGHUP, signal.SIGKILL])
        self.assertEqual(self.started(), [])

    def test_without_history_it_starts_fresh_with_the_same_flags(self):
        res = self.move()  # never ran a turn: `--resume` would only say "No conversation found"
        self.assertEqual((res["stage"], res["resumed"]), ("submitted", False))
        start = self.started()[0]
        self.assertNotIn("--resume", start)
        self.assertIn("--effort", start)

    def test_nowhere_to_go_means_nothing_is_stopped(self):
        self.done_turn()
        self.herdr.workspaces = []
        self.assertEqual(self.move()["stage"], "not_sent")
        self.assertEqual(self.kills, [])

    def test_a_changed_process_is_not_touched(self):
        self.done_turn()
        res = ra.move_to_herdr(self.agent, {"sid": SID, "pid": 200, "procStart": 1}, sleep=lambda s: None)
        self.assertEqual(res, {"stage": "not_sent", "reason": "identity_changed"})
        self.assertEqual(self.kills, [])

    def test_bare_codex_resumes_its_thread_with_its_flags(self):
        self.fp.add(300, "codex", 100, tty_nr=TR.PTS3, starttime=7777)
        argv = [b"codex", b"--dangerously-bypass-approvals-and-sandbox", b"-m", b"gpt-6.2-astra", b"-c",
                b'model_reasoning_effort="high"']
        with open(os.path.join(self.proc, "300", "cmdline"), "wb") as f:
            f.write(b"\0".join(argv) + b"\0")
        rollout = Path(self.home, "rollout.jsonl")
        rollout.write_text("\n".join(json.dumps(e) for e in (
            {"type": "event_msg", "payload": {"type": "task_started"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "ok"}})) + "\n")
        rec = {"pid": 300, "sid": "019a-thread", "name": "codex-019a", "cwd": self.cwd, "agent": "codex",
               "procStart": "7777", "starttime": 7777, "pane": None, "bare": True, "transcript": str(rollout),
               "reasons": []}
        with patch.object(ra, "bare_kind_sessions", lambda *a, **k: [rec]), \
                patch.object(ra, "session_held", lambda *a, **k: False):
            res = ra.move_to_herdr(self.agent, {"sid": "019a-thread", "pid": 300, "procStart": "7777"},
                                   sleep=lambda s: None)
        self.assertEqual((res["stage"], res["resumed"]), ("submitted", True))
        start = self.started()[0]
        self.assertEqual(start[start.index("--kind") + 1], "codex")
        self.assertEqual(list(start[start.index("--") + 1:]),
                         ["resume", "019a-thread", "--dangerously-bypass-approvals-and-sandbox", "-c",
                          "check_for_update_on_startup=false", "-m", "gpt-6.2-astra", "-c",
                          'model_reasoning_effort="high"'])
        self.assertEqual(self.kills, [(300, signal.SIGTERM)])

    def test_turn_state(self):
        self.assertIsNone(ra.turn_state("claude", "/nonexistent"))
        self.done_turn()
        self.assertEqual(ra.turn_state("claude", str(self.transcript)), "idle")
        self.history({"type": "user", "message": {"content": "next"}})
        self.assertEqual(ra.turn_state("claude", str(self.transcript)), "open")
        self.history({"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}})
        self.assertEqual(ra.turn_state("claude", str(self.transcript)), "idle")


class GroupMoveTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def prep(self, results=({"stage": "submitted", "pane": "w1:p9", "resumed": True},)):
        self.ready()
        self.results, self.moves = list(results), []

        def move(b):
            self.moves.append(b)
            r = self.results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        self.adapter.move_to_herdr = move
        self.adapter.status_value = "bare"
        self.gm.background = lambda fn: fn()
        self.g = self.gm.groups["w1/alpha"]
        self.g.update(remote=True, bare=True)

    def cmd(self, text, **kw):
        self.gm.handle(L2.gev(text, at_bot=False, **kw))
        return [s["text"] for s in self.sent if s["chat"] == "oc_1"]

    def test_owner_only_command(self):
        d = rules.decide(L2.gev("/move-herdr", sender="ou_c"), owner=L2.OWNER, bot_open_id=L2.BOT, bot_name="macbot",
                         humans_in_group=2)
        self.assertEqual(d.kind, "reject")
        d = rules.decide(L2.gev("/move-herdr", at_bot=False), owner=L2.OWNER, bot_open_id=L2.BOT, bot_name="macbot",
                         humans_in_group=2)
        self.assertEqual((d.kind, d.command), ("command", "move-herdr"))

    def test_idle_session_is_moved_and_the_group_kept(self):
        self.prep()
        out = self.cmd("/move-herdr")
        self.assertEqual(len(self.moves), 1)
        self.assertTrue(any("开始搬" in t for t in out), out)
        self.assertTrue(any("✅ 已搬到" in t and "用原会话号接回了" in t for t in out), out)
        self.assertNotIn("move_pending", self.g)
        self.assertTrue(self.g.get("moved") and self.g.get("restarting"))

    def test_busy_session_waits_for_the_turn_then_moves(self):
        self.prep()
        self.gm.trackers["w1/alpha"].active = True
        out = self.cmd("/move-herdr")
        self.assertEqual(self.moves, [])
        self.assertTrue(any("这一轮还没做完" in t for t in out), out)
        self.gm.tail()
        self.assertEqual(self.moves, [])
        self.gm.trackers["w1/alpha"].active = False
        self.gm.tail()
        self.assertEqual(len(self.moves), 1)
        self.assertNotIn("move_pending", self.g)

    def test_host_says_busy_retries_later_and_says_so_once(self):
        self.prep([AdapterError("remote_not_sent:busy"), AdapterError("remote_not_sent:busy"),
                   {"stage": "submitted", "pane": "w1:p9", "resumed": True}])
        self.cmd("/move-herdr")
        self.gm.tail()
        self.assertEqual(len(self.moves), 1)  # not before the retry time
        self.now[0] += 21
        self.gm.tail()
        self.now[0] += 21
        self.gm.tail()
        out = [s["text"] for s in self.sent]
        self.assertEqual(len(self.moves), 3)
        self.assertEqual(sum("这一轮还没做完" in t for t in out), 1)
        self.assertTrue(any("✅ 已搬到" in t for t in out))

    def test_refused_move_leaves_the_session_as_it_was(self):
        self.prep([AdapterError("remote_not_sent:session_not_found")])
        out = self.cmd("/move-herdr")
        self.assertTrue(any("没搬成，原来的会话没动" in t and "找不到" in t for t in out), out)
        self.assertNotIn("restarting", self.g)
        self.assertNotIn("move_pending", self.g)

    def test_not_bare_needs_no_move(self):
        self.prep()
        self.g["bare"] = False
        self.assertIn("不用搬", self.cmd("/move-herdr")[-1])
        self.assertEqual(self.moves, [])

    def test_a_test_session_is_never_red_and_never_mentions_the_user(self):
        self.prep()
        posted = []
        self.gm.poster.post = lambda chat, level, text, **kw: posted.append((level, kw.get("mention"))) or []
        self.g["cwd"] = "/tmp/lark-bridge-tests-10010/lark-bare-o2"
        self.gm._post(self.g, "x", mention="ou_me", level=levels.ACTION)
        self.g["cwd"] = "/hm/u/work/real"
        self.gm._post(self.g, "x", mention="ou_me", level=levels.ACTION)
        self.assertEqual(posted, [(levels.RECORD, None), (levels.ACTION, "ou_me")])

    def test_remote_spawned_folder_trust_is_answered_by_the_bridge(self):
        self.prep()
        folder = "/tmp/lark-bridge-tests-10010/lark-agy5-o1"
        self.g.update(workspace_id="ext1", name="alpha", cwd=folder, bare=False)
        self.adapter.screen_text = (f"Accessing workspace:\n\n{folder}\n\nDo you trust the contents of this project?\n\n"
                                    "> Yes, I trust this folder\n  No, exit\n\n  ↑/↓ Navigate · enter Confirm\n")
        spawned = Path(self.tmp.name) / "spawned.json"
        with patch.object(groups, "SPAWNED", spawned):
            spawned.write_text(json.dumps({"ext1/alpha": {"cwd": folder, "at": self.now[0], "remote": True}}))
            self.assertFalse(self.gm._auto_trust("w1/alpha", dict(self.g, cwd=folder + "-other"), None))
            spawned.write_text(json.dumps({"alpha": {"cwd": folder, "at": self.now[0]}}))  # a local entry: not this
            self.assertFalse(self.gm._auto_trust("w1/alpha", self.g, None))
            spawned.write_text(json.dumps({"ext1/alpha": {"cwd": folder, "at": self.now[0], "remote": True}}))
            self.assertTrue(self.gm._auto_trust("w1/alpha", self.g, None))
        self.assertEqual(self.adapter.keys, [["enter"]])

    def test_exit_in_a_group_whose_session_is_gone_closes_it_now(self):
        self.prep()
        self.gm.bindings.pop("w1/alpha", None)
        self.g["missing_since"] = self.g["missing_told"] = int(self.now[0])
        self.adapter.agents = []
        out = self.cmd("/exit")
        self.assertTrue(any("现在解散这个群" in t for t in out), out)
        self.assertEqual(self.gm.groups["w1/alpha"]["status"], "closed")

    def test_warning_puts_the_phone_command_first(self):
        text = groups.BARE_WARNING.format(host="ext2", cwd="/w", sid=SID, resume="claude --resume " + SID)
        self.assertLess(text.index("/move-herdr"), text.index("备选（在电脑上）"))
        self.assertIn("/move-herdr", groups.BARE_REFUSAL)


if __name__ == "__main__":
    unittest.main()
