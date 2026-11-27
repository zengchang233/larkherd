import contextlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
import service


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="bridge-test-")
        self.addCleanup(self.tmp.cleanup)
        self.here = Path(self.tmp.name)

    def record(self, pid=12345, fingerprint="a" * 64):
        (self.here / "bridge.pid").write_text(str(pid))
        (self.here / "bridge.process.json").write_text(
            json.dumps({"pid": pid, "fingerprint": fingerprint}))

    def test_stale_pid_cannot_signal_an_unrelated_process(self):
        self.record()
        with patch.object(service, "process_signature", return_value="b" * 64), \
                patch.object(service.os, "kill") as kill:
            with self.assertRaisesRegex(service.ServiceError, "pid_identity_changed"):
                service.stop(self.here)
            kill.assert_not_called()

    def test_live_legacy_pid_never_gets_adopted_or_killed(self):
        (self.here / "bridge.pid").write_text("12345")
        with patch.object(service, "process_signature", return_value="a" * 64), \
                patch.object(service.subprocess, "Popen") as popen, \
                patch.object(service.os, "kill") as kill:
            for action in (service.start, service.stop):
                with self.assertRaisesRegex(service.ServiceError, "unverified_legacy"):
                    action(self.here)
            popen.assert_not_called()
            kill.assert_not_called()

    def test_invalid_pid_never_reaches_signal(self):
        for pid in (0, -1, 1, True, "123"):
            with self.subTest(pid=pid), patch.object(service.os, "kill") as kill:
                with self.assertRaisesRegex(service.ServiceError, "invalid_pid"):
                    service.process_signature(pid)
                kill.assert_not_called()

    def test_concurrent_control_operation_is_rejected(self):
        with service.control_lock(self.here), patch.object(service.subprocess, "Popen") as popen:
            with self.assertRaisesRegex(service.ServiceError, "another_control_operation"):
                service.start(self.here)
            popen.assert_not_called()

    def test_work_child_prevents_stop(self):
        self.record()
        with patch.object(service, "process_signature", return_value="a" * 64), \
                patch.object(service, "has_work_children", return_value=True), \
                patch.object(service.os, "kill") as kill:
            with self.assertRaisesRegex(service.ServiceError, "work_child_running"):
                service.stop(self.here)
            kill.assert_not_called()

    def test_stop_timeout_keeps_record_and_never_uses_sigkill(self):
        self.record()
        with patch.object(service, "process_signature", return_value="a" * 64), \
                patch.object(service, "has_work_children", return_value=False), \
                patch.object(service.os, "kill") as kill:
            with self.assertRaisesRegex(service.ServiceError, "stop_timeout"):
                service.stop(self.here, timeout=0)
            kill.assert_called_once_with(12345, signal.SIGTERM)
            self.assertTrue((self.here / "bridge.process.json").exists())

    def test_busy_wait_deadline_exits_without_restart(self):
        with patch.object(service, "wait_until_idle", side_effect=service.ServiceError(
                "idle_wait_timeout_no_restart_performed")), \
                patch.object(service, "stop") as stop, \
                patch.object(service, "start") as start, \
                patch.object(sys, "argv", ["service.py", "restart-when-idle"]), \
                patch.object(service.os, "umask"), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(service.main(), 1)
            stop.assert_not_called()
            start.assert_not_called()

    def test_busy_wait_reaches_its_deadline(self):
        clock = [0.0]
        def now():
            return clock[0]
        def sleep(seconds):
            clock[0] += seconds
        with patch.object(service, "status", return_value={
                "running": True, "pid": 12345, "fingerprint": "a" * 64}), \
                patch.object(service, "has_work_children", return_value=True), \
                patch.object(service.time, "monotonic", side_effect=now), \
                patch.object(service.time, "sleep", side_effect=sleep):
            with self.assertRaisesRegex(service.ServiceError, "idle_wait_timeout"):
                service.wait_until_idle(self.here, idle_seconds=30, timeout=2)
            self.assertEqual(clock[0], 2)

    def test_unknown_grandchildren_count_as_work(self):
        snapshot = "100 1 Python\n101 100 /opt/homebrew/bin/lark-cli\n102 101 /test/worker\n200 1 claude\n"
        with patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, snapshot, "")):
            self.assertTrue(service.has_work_children(100))
        snapshot = "100 1 Python\n101 100 /opt/homebrew/bin/lark-cli\n200 1 claude\n"
        with patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, snapshot, "")):
            self.assertFalse(service.has_work_children(100))

    def test_exited_children_not_yet_reaped_are_not_work(self):
        snapshot = "100 1 Python\n101 100 (herdr)\n102 100 /usr/bin/caffeinate\n"
        with patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, snapshot, "")):
            self.assertFalse(service.has_work_children(100))

    def test_recorded_group_is_reaped_only_while_identity_matches(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        try:
            path = self.here / "consumer.process.json"
            service.record_group(path, child.pid)
            self.assertTrue(path.exists())
            rec = json.loads(path.read_text())
            path.write_text(json.dumps({"pid": child.pid, "fingerprint": "0" * 64}))
            self.assertFalse(service.reap_recorded_group(path))  # identity changed: leave it alone
            self.assertIsNone(child.poll())
            path.write_text(json.dumps(rec))
            self.assertTrue(service.reap_recorded_group(path))
            self.assertEqual(child.wait(timeout=5), -signal.SIGTERM)
            self.assertFalse(path.exists())
            self.assertFalse(service.reap_recorded_group(path))  # nothing recorded
        finally:
            if child.poll() is None:
                child.kill()

    def test_identity_change_while_exiting_counts_as_stopped(self):
        self.record(fingerprint="a" * 64)
        sigs = iter(["a" * 64, "a" * 64, "a" * 64, "e" * 64])  # status, stop's re-check, ..., then "(Python)"
        with patch.object(service, "process_signature", side_effect=lambda pid: next(sigs)), \
                patch.object(service, "has_work_children", return_value=False), \
                patch.object(service.os, "kill") as kill:
            out = service.stop(self.here, timeout=2)
        self.assertEqual(out["status"], "stopped")
        kill.assert_called_once_with(12345, signal.SIGTERM)
        self.assertFalse((self.here / "bridge.process.json").exists())

    def test_npm_lark_cli_wrapper_is_transport_not_work(self):
        # Real layout with the npm-installed lark-cli: bridge -> node (lark-cli run.js) -> lark-cli -> lark-cli (bus daemon).
        wrapped = ("100 1 Python\n101 100 node\n102 101 /opt/homebrew/lib/node_modules/@larksuite/cli/bin/lark-cli\n"
                   "103 102 /opt/homebrew/lib/node_modules/@larksuite/cli/bin/lark-cli\n")
        with patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, wrapped, "")):
            self.assertFalse(service.has_work_children(100))
        for extra in ("104 100 /opt/homebrew/bin/claude\n", "104 100 node\n", "104 102 /bin/zsh\n"):
            with patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, wrapped + extra, "")):
                self.assertTrue(service.has_work_children(100), extra)

    def test_remote_link_ssh_is_transport_but_other_ssh_is_work(self):
        # as its own master connection the link ssh runs its ProxyCommand (gatectl) as a child
        table = "100 1 Python\n105 100 /usr/bin/ssh\n106 105 /Volumes/x/.local/bin/gatectl\n"
        def fake(args, **kw):
            if args[:3] == ["/bin/ps", "-o", "args="]:
                line = ("ssh -o BatchMode=yes ext2-ssh -- python3 -u -c 'h[0]==b'LARKAGENT1''"
                        if self.remote else "ssh somehost make deploy")
                return subprocess.CompletedProcess(args, 0, line + "\n", "")
            return subprocess.CompletedProcess(args, 0, table, "")
        for remote_link, busy in ((True, False), (False, True)):
            self.remote = remote_link
            with patch.object(service.subprocess, "run", side_effect=fake):
                self.assertEqual(service.has_work_children(100), busy)

    def test_actual_dummy_process_start_duplicate_and_stop(self):
        # The temporary bridge is a sleep loop: no Lark, Claude or user files.
        (self.here / "bridge.py").write_text("import time\nwhile True: time.sleep(0.1)\n")
        children = []
        real_popen = subprocess.Popen
        def spawn(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            if str(self.here / "bridge.py") in args[0]:
                children.append(child)
            return child
        try:
            with patch.object(service.platforms, "keep_awake_command", return_value=None), \
                    patch.object(service.subprocess, "Popen", side_effect=spawn):
                first = service.start(self.here, python=sys.executable)
                second = service.start(self.here, python=sys.executable)
                self.assertEqual(first["pid"], children[0].pid)
                self.assertFalse(first["delivery_verified"])
                self.assertEqual(second["status"], "already_running")
                self.assertEqual(len(children), 1)
                self.assertEqual((self.here / "bridge.process.json").stat().st_mode & 0o777, 0o600)
                self.assertEqual(service.stop(self.here, timeout=3)["status"], "stopped")
                self.assertFalse(service.status(self.here)["running"])
        finally:
            for child in children:
                if child.poll() is None:
                    child.terminate()
                child.wait(timeout=3)

    def test_caffeinate_watches_bridge_pid_instead_of_wrapping_it(self):
        with patch.object(service.subprocess, "Popen") as popen, \
                patch.object(service, "process_signature", return_value="a" * 64), \
                patch.object(service.platforms, "keep_awake_command",
                             side_effect=lambda pid: ["/usr/bin/caffeinate", "-is", "-w", str(pid)]), \
                patch.object(service.time, "sleep"):
            popen.return_value.pid = 12345
            popen.return_value.poll.return_value = None
            result = service.start(self.here, python="/test/python")
            self.assertEqual(result["pid"], 12345)
            self.assertEqual(popen.call_args_list[0].args[0],
                             ["/test/python", "-u", str(self.here / "bridge.py")])
            self.assertEqual(popen.call_args_list[1].args[0],
                             ["/usr/bin/caffeinate", "-is", "-w", "12345"])

    def test_early_exit_is_not_reported_as_started(self):
        with patch.object(service.subprocess, "Popen") as popen, \
                patch.object(service.time, "sleep"):
            popen.return_value.poll.return_value = 1
            with self.assertRaisesRegex(service.ServiceError, "exited_during_start"):
                service.start(self.here)
            self.assertFalse((self.here / "bridge.pid").exists())


if __name__ == "__main__":
    unittest.main()
