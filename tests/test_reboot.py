"""After the Mac or the local herdr server restarted: the bridge starts each local session that was running again
with the same session id (once per restart, never a second writer, never sessions that were already gone), tells the
owner when herdr stays down, and keeps automatic resumes from looping."""
import json
import os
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
from herdr_adapter import AdapterError  # noqa: E402
import platforms  # noqa: E402
import test_layer2 as L2  # noqa: E402  (module import: its TestCase classes are not collected twice)


class TranscriptStateTests(unittest.TestCase):
    def state(self, *entries):
        path = Path(self.tmp) / "t.jsonl"
        path.write_text("".join(json.dumps(e) + "\n" for e in entries))
        return groups.transcript_state(str(path))

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp))

    def test_states(self):
        prompt = {"type": "user", "message": {"content": [{"type": "text", "text": "做点事"}]}}
        reply = {"type": "assistant", "effort": "medium", "message": {"model": "claude-fable-5-2", "content": []}}
        tool = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}
        end = {"type": "system", "subtype": "turn_duration"}
        esc = {"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}
        self.assertEqual(self.state(prompt, reply, end), ("idle", "claude-fable-5-2", "medium"))
        self.assertEqual(self.state(prompt, reply, tool)[0], "interrupted")
        self.assertEqual(self.state(reply, tool)[0], "interrupted")  # the window starts mid-turn
        self.assertEqual(self.state(prompt, reply, esc)[0], "idle")
        self.assertEqual(groups.transcript_state("/nowhere/t.jsonl"), (None, None, None))
        self.assertEqual(groups.transcript_state("remote:ext2:x"), (None, None, None))

    def test_resume_args(self):
        g = {"name": "alpha", "start_argv": ["claude", "-n", "alpha", "--dangerously-skip-permissions", "--model",
                                             "claude-sonnet-5-5", "首个提示"]}
        self.assertEqual(groups.resume_args(g, "S"), (["-n", "alpha", "--dangerously-skip-permissions", "--resume", "S",
                                                       "--model", "claude-sonnet-5-5"], []))
        # fallback_model / fallback_effort never override recorded start_argv flags and never refuse on unknown values
        g_1m = {"name": "alpha", "start_argv": ["claude", "-n", "alpha", "--dangerously-skip-permissions",
                                                "--model", "claude-fable-5-2[1m]", "--effort", "high"]}
        self.assertEqual(
            groups.resume_args(g_1m, "S", fallback_model="claude-fable-5-2", fallback_effort="bogus"),
            (["-n", "alpha", "--dangerously-skip-permissions", "--resume", "S",
              "--model", "claude-fable-5-2[1m]", "--effort", "high"], []),
        )
        # When start_argv omits --model/--effort, valid fallback fills in; invalid fallback is ignored cleanly
        g_nomod = {"name": "alpha", "start_argv": ["claude", "-n", "alpha", "--dangerously-skip-permissions"]}
        self.assertEqual(
            groups.resume_args(g_nomod, "S", fallback_model="claude-fable-5-2", fallback_effort="medium"),
            (["-n", "alpha", "--dangerously-skip-permissions", "--resume", "S",
              "--model", "claude-fable-5-2", "--effort", "medium"], []),
        )
        self.assertEqual(
            groups.resume_args(g_nomod, "S", fallback_model="unrecognized-future-model", fallback_effort="bogus"),
            (["-n", "alpha", "--dangerously-skip-permissions", "--resume", "S"], []),
        )
        g["start_argv"] = ["claude", "--add-dir", "/x"]
        args, reasons = groups.resume_args(g, "S", "claude-opus-5-5", "xhigh")
        self.assertIsNone(args)
        self.assertEqual(reasons, ["unsupported_flag:--add-dir"])


class ResumeBase(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready
    write = L2.GroupManagerTests.write

    def prep(self, running=False, fail=None):
        self.adapter.argv_of = lambda pid: ["claude", "-n", "alpha", "--dangerously-skip-permissions",
                                            "--model", "claude-opus-5-5", "--effort", "xhigh"]
        self.ready()
        self.g = self.gm.groups["w1/alpha"]
        self.g["cwd"] = self.tmp.name
        self.resumed = []

        self.preferred = []

        def resume(ws, cwd, name, args, label, preferred_pane=None):
            if fail:
                raise AdapterError(fail)
            self.resumed.append((ws, cwd, name, list(args), label))
            self.preferred.append(preferred_pane)
            return {"pane": preferred_pane or "w1:p9"}
        self.adapter.resume_session = resume
        self.gm.background = lambda fn: fn()
        self.gm.sid_running = lambda sid: running
        self.boot = [None]
        self.gm.boot_time = lambda: self.boot[0]
        self.gm.resumed_boot = 1  # an earlier boot was already handled
        self.sent.clear()

    def reboot(self, ago=120):
        self.boot[0] = int(self.now[0]) - ago
        self.adapter.agents = []  # nothing runs after the restart
        self.gm.sync(force=True)

    def dms(self):
        return [s["text"] for s in self.sent if s["user"]]

    def group(self):
        return [s["text"] for s in self.sent if s["chat"] == "oc_1"]



class RebootResumeTests(ResumeBase):
    def test_running_sessions_come_back_with_the_same_id_and_flags(self):
        self.prep()
        self.assertEqual(self.g["start_argv"][:3], ["claude", "-n", "alpha"])
        self.write({"type": "user", "message": {"content": "长任务"}},
                   {"type": "assistant", "message": {"model": "claude-opus-5-5", "content": []}})
        self.reboot()
        self.assertEqual(self.resumed, [("w1", self.tmp.name, "alpha",
                                         ["-n", "alpha", "--dangerously-skip-permissions", "--resume", "sid-1",
                                          "--model", "claude-opus-5-5", "--effort", "xhigh"], "alpha · 写报告")])
        self.assertTrue(any("🔁" in t and "原会话号" in t and "被打断" in t for t in self.group()))
        self.assertFalse(any("找不到这个会话" in t for t in self.group()))
        self.assertTrue(any("接回了 1 个会话：alpha" in t for t in self.dms()))
        self.gm.sync(force=True)  # once per boot
        self.assertEqual(len(self.resumed), 1)

    def test_reboot_keeps_recorded_start_model_even_when_transcript_reports_different_or_unknown_id(self):
        self.prep()
        self.g["start_argv"] = ["claude", "-n", "alpha", "--dangerously-skip-permissions",
                                "--model", "claude-fable-5-2[1m]", "--effort", "xhigh"]
        self.write({"type": "user", "message": {"content": "长任务"}},
                   {"type": "assistant", "effort": "bogus_level",
                    "message": {"model": "future-unrecognized-id", "content": []}})
        self.reboot()
        self.assertEqual(self.resumed, [("w1", self.tmp.name, "alpha",
                                         ["-n", "alpha", "--dangerously-skip-permissions", "--resume", "sid-1",
                                          "--model", "claude-fable-5-2[1m]", "--effort", "xhigh"], "alpha · 写报告")])

    def test_first_run_and_sessions_already_gone_are_left_alone(self):
        self.prep()
        self.gm.resumed_boot = None
        self.reboot()
        self.assertEqual(self.resumed, [])  # the feature starts with the next restart
        self.prep()
        self.gm.groups["w1/alpha"]["missing_since"] = int(self.now[0]) - 3600  # gone before the restart
        self.reboot(ago=60)
        self.assertEqual(self.resumed, [])

    def test_never_a_second_writer_test_folders_or_missing_folders(self):
        self.prep(running=True)
        self.reboot()
        self.assertEqual(self.resumed, [])
        self.prep()
        self.g["cwd"] = os.path.join(self.tmp.name, "gone")
        self.reboot()
        self.assertEqual(self.resumed, [])

    def test_failure_tells_how_to_resume_by_hand(self):
        self.prep(fail="resume_failed")
        self.reboot()
        self.assertTrue(any("没能自动接回" in t and "claude --resume sid-1" in t for t in self.group()))
        self.assertTrue(any("没接回：alpha（resume_failed）" in t for t in self.dms()))
        self.assertNotIn("restarting", self.g)


class HerdrRestartTests(ResumeBase):
    """herdr restarted on its own (the Mac did not): noticed by its socket's fingerprint."""

    def prep(self, running=False, fail=None):
        super().prep(running, fail)
        self.fp = [("10:100", 100.0)]
        self.adapter.server_fingerprint = lambda: self.fp[0]
        self.alpha = list(self.adapter.agents)
        self.gm.sync(force=True)  # the first look with a fingerprint only records it
        self.sent.clear()

    def restart(self, value="11:200", ago=30):
        self.fp[0] = (value, self.now[0] - ago)
        self.adapter.agents = []  # its panes came back as empty shells
        self.gm.sync(force=True)

    def back(self):
        self.adapter.agents = list(self.alpha)
        self.now[0] += 61
        self.gm.sync(force=True)

    def test_herdr_restart_alone_resumes_in_the_sessions_own_pane(self):
        self.prep()
        self.assertEqual(self.gm.resumed_herdr, "10:100")
        self.restart()
        self.assertEqual(len(self.resumed), 1)
        self.assertEqual(self.preferred, ["w1:p1"])
        self.assertTrue(any("本机 herdr 服务在" in t and "接回来了" in t for t in self.group()))
        self.assertFalse(any("Mac 在" in t for t in self.dms()))
        self.assertFalse(any("找不到这个会话" in t for t in self.group()))
        self.assertEqual(self.g["status"], "active")
        self.gm.sync(force=True)  # once per restart
        self.assertEqual(len(self.resumed), 1)

    def test_same_fingerprint_or_first_run_resumes_nothing(self):
        self.prep()
        self.adapter.agents = []
        self.gm.sync(force=True)
        self.assertEqual(self.resumed, [])
        super().prep()
        self.gm.resumed_herdr = None
        self.adapter.server_fingerprint = lambda: ("12:300", 300.0)
        self.adapter.agents = []
        self.gm.sync(force=True)
        self.assertEqual((self.resumed, self.gm.resumed_herdr), ([], "12:300"))

    def test_a_restart_during_discover_is_caught_next_time(self):
        self.prep()

        def listing():
            self.fp[0] = ("11:200", self.now[0])  # herdr restarts while the old list is being read
            return list(self.alpha)
        self.adapter.list_agents = listing
        self.gm.sync(force=True)
        self.assertEqual(self.resumed, [])
        self.adapter.list_agents = lambda: []
        self.now[0] += 5
        self.gm.sync(force=True)
        self.assertEqual(len(self.resumed), 1)

    def test_fingerprint_gone_and_back_is_no_restart(self):
        self.prep()
        self.fp[0] = None
        self.gm.sync(force=True)
        self.fp[0] = ("10:100", 100.0)
        self.adapter.agents = []
        self.gm.sync(force=True)
        self.assertEqual(self.resumed, [])

    def test_old_bindings_are_dropped_and_the_resume_limit_is_saved_first(self):
        self.prep()
        self.assertIn("w1/alpha", self.gm.bindings)
        self.gm.background = lambda fn: None  # the bridge dies before resuming anything
        self.restart()
        self.assertNotIn("w1/alpha", self.gm.bindings)
        saved = json.loads(Path(self.gm.store).read_text())
        self.assertEqual(len(saved["resume_history"]), 1)
        self.assertEqual(saved["resumed_herdr"], "11:200")
        self.assertEqual(self.g.get("restarting_reason"), "resume")

    def test_at_most_two_automatic_resumes_in_half_an_hour(self):
        self.prep()
        for i in range(2):
            self.restart(f"2{i}:1")
            self.back()
        self.assertEqual(len(self.resumed), 2)
        self.sent.clear()
        self.restart("29:1")
        self.assertEqual(len(self.resumed), 2)
        self.assertTrue(any("这次停了自动接回" in t for t in self.dms()))
        self.assertTrue(any("不再自动接回" in t and "claude --resume sid-1" in t for t in self.group()))
        self.back()
        self.now[0] += 31 * 60
        self.restart("30:1")
        self.assertEqual(len(self.resumed), 3)  # the window has passed

    def test_two_groups_never_take_the_same_old_pane(self):
        self.prep()
        other = dict(self.g, name="beta", chat_id="oc_2", session_id="sid-2")
        if isinstance(self.g.get("permission_provenance"), dict):
            other["permission_provenance"] = dict(self.g["permission_provenance"], session_id="sid-2")
        self.gm.groups["w1/beta"] = other
        items = [("w1/alpha", self.g, "sid-1", "claude", self.g["cwd"], None, None, "idle"),
                 ("w1/beta", other, "sid-2", "claude", other["cwd"], None, None, "idle")]
        self.gm._resume_all(items, self.now[0], "herdr")
        self.assertEqual(self.preferred, ["w1:p1", None])
        self.assertEqual((self.g["pane_id"], other["pane_id"]), ("w1:p1", "w1:p9"))


class HerdrDownTests(ResumeBase):
    def prep(self, running=False, fail=None):
        super().prep(running, fail)
        self.fp = [("10:100", 100.0)]
        self.adapter.server_fingerprint = lambda: self.fp[0]
        self.alpha = list(self.adapter.agents)
        self.gm.sync(force=True)
        self.sent.clear()

        def down():
            raise AdapterError("server_not_running")
        self.adapter.list_agents = down

    def tick(self, seconds=60):
        self.now[0] += seconds
        self.gm.sync(force=True)

    def test_told_once_after_three_minutes_and_three_failed_syncs(self):
        self.prep()
        self.gm.sync(force=True)
        for _ in range(2):
            self.tick()
        self.assertEqual(self.dms(), [])  # 120 s
        self.tick()
        self.tick()
        told = [t for t in self.dms() if "没在运行" in t]
        self.assertEqual(len(told), 1)
        expected_hint = "launchctl kickstart" if platforms.current() == "mac" else "boot.sh"
        self.assertIn(expected_hint, told[0])
        self.assertIn("主动停的", told[0])

    def test_herdr_down_hint_on_simulated_linux(self):
        with patch.object(platforms, "current", return_value="linux"):
            self.prep()
            self.gm.sync(force=True)
            for _ in range(4):
                self.tick()
            told_linux = [t for t in self.dms() if "没在运行" in t]
            self.assertEqual(len(told_linux), 1)
            self.assertIn("boot.sh", told_linux[0])
            self.assertNotIn("launchctl", told_linux[0])

    def test_herdr_down_hint_on_simulated_mac(self):
        with patch.object(platforms, "current", return_value="mac"):
            self.prep()
            self.gm.sync(force=True)
            for _ in range(4):
                self.tick()
            told_mac = [t for t in self.dms() if "没在运行" in t]
            self.assertEqual(len(told_mac), 1)
            self.assertIn("launchctl kickstart", told_mac[0])

    def test_a_long_gap_with_one_failure_is_not_an_outage(self):
        self.prep()
        self.gm.sync(force=True)
        self.tick(400)  # asleep: two failures, far apart
        self.assertEqual(self.dms(), [])

    def test_back_and_resumed_is_one_message(self):
        self.prep()
        for _ in range(5):
            self.tick()
        self.sent.clear()
        self.adapter.list_agents = lambda: []
        self.fp[0] = ("11:200", self.now[0] - 20)
        self.tick()
        self.assertEqual(len(self.dms()), 1)
        self.assertIn("恢复了", self.dms()[0])
        self.assertIn("接回了 1 个会话：alpha", self.dms()[0])

    def test_back_without_restart_is_told_alone(self):
        self.prep()
        for _ in range(5):
            self.tick()
        self.sent.clear()
        self.adapter.list_agents = lambda: list(self.alpha)
        self.tick()
        self.assertEqual(len(self.dms()), 1)
        self.assertIn("恢复了", self.dms()[0])
        self.assertEqual(self.resumed, [])

    def test_local_group_hears_that_herdr_is_down(self):
        self.prep()
        self.tick()

        def gone(b):
            raise AdapterError("server_not_running")
        self.adapter.status = gone
        self.gm.handle(L2.gev("跑一下"))
        self.assertTrue(any("本机 herdr 服务从" in t and "没有发进去" in t for t in self.group()))
        self.assertEqual(self.gm._wait_text({"remote": True}, "默认"), "默认")

    def test_waiting_for_a_resume_is_not_called_a_model_switch(self):
        self.prep()
        g = {"restarting": int(self.now[0]), "restarting_reason": "resume"}
        self.gm.down_since = None
        self.assertIn("自动接回", self.gm._wait_text(g, "默认"))
        g["restarting_reason"] = "switch"
        self.assertEqual(self.gm._wait_text(g, "默认"), "默认")


class CompositeForwarding(unittest.TestCase):
    def test_fingerprint_comes_from_the_local_adapter(self):
        import remote_backend
        local = type("L", (), {"server_fingerprint": lambda self: ("1:2", 2.0)})()
        self.assertEqual(remote_backend.CompositeAdapter(local, object()).server_fingerprint(), ("1:2", 2.0))
        self.assertIsNone(remote_backend.CompositeAdapter(object(), object()).server_fingerprint())


if __name__ == "__main__":
    unittest.main()
