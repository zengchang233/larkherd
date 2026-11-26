import copy
import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "router"))
from herdr_adapter import AdapterError, HerdrAdapter


class FakeHerdr:
    """Offline CLI double using the installed 0.9.0 schema's actual fields."""
    def __init__(self):
        self.calls = []
        self.agent = {
            "agent": "claude", "agent_status": "idle", "workspace_id": "w7",
            "pane_id": "w7:p3", "tab_id": "w7:t2", "terminal_id": "terminal-42",
            "focused": False, "revision": 1, "name": "example", "interactive_ready": True,
            "agent_session": {"agent": "claude", "kind": "id", "value": "native-1",
                              "source": "claude-hook"},
        }
        self.pid = 1234
        self.foreground_kind = "claude"
        self.extra_agents = []
        self.prompt_failure = None

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        args = argv[1:]
        if args == ["agent", "list"]:
            value = {"type": "agent_list", "agents": [self.agent] + self.extra_agents}
        elif args == ["agent", "get", "w7:p3"]:
            value = {"type": "agent_info", "agent": self.agent}
        elif args == ["pane", "process-info", "--pane", "w7:p3"]:
            value = {"type": "pane_process_info", "process_info": {
                "pane_id": "w7:p3", "foreground_processes": [{
                    "pid": self.pid, "name": self.foreground_kind,
                    "argv0": "/test/bin/" + self.foreground_kind,
                    "argv": ["test-only-private-argument"],
                    "cmdline": "test-only-private-command-line",
                }]}}
        elif args[:2] == ["agent", "prompt"]:
            # The v0.9.0 parser consumes target + text, with NO extra '--'.
            if len(args) != 4:
                raise AssertionError("incorrect prompt argv")
            if self.prompt_failure:
                raise self.prompt_failure
            value = {"type": "agent_prompted", "agent": self.agent}
        elif args[:2] == ["agent", "send-keys"]:
            value = {"type": "ok"}
        elif args[:2] == ["agent", "read"]:
            return subprocess.CompletedProcess(argv, 0, "screen\n", "")
        else:
            raise AssertionError("unexpected command: " + repr(args))
        return subprocess.CompletedProcess(argv, 0, json.dumps({"id": "test", "result": value}), "")


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeHerdr()
        self.adapter = HerdrAdapter("/test/herdr", "test-server", ["w7"], run=self.fake)
        self.binding = self.adapter.bind("w7:p3")
        self.fake.calls.clear()

    def error(self, expected, fn):
        with self.assertRaises(AdapterError) as cm:
            fn()
        self.assertEqual(cm.exception.code, expected)

    def input_calls(self):
        return [args for args, _ in self.fake.calls if args[1:3] in
                (["agent", "prompt"], ["agent", "send-keys"])]

    def test_prompt_is_single_submission_and_preserves_multiline_text(self):
        text = '--help\n第一行\n$(must_not_execute) `must_not_execute`\n"quoted"'
        self.adapter.prompt(self.binding, text)
        self.assertEqual(self.input_calls(), [["/test/herdr", "agent", "prompt", "w7:p3", text]])
        self.assertFalse(any(args[1:3] == ["pane", "send-keys"] for args, _ in self.fake.calls))

    def test_blocked_agent_receives_no_prompt(self):
        self.fake.agent["agent_status"] = "blocked"
        self.error("agent_blocked", lambda: self.adapter.prompt(self.binding, "task"))
        self.assertEqual(self.input_calls(), [])

    def test_unknown_agent_receives_no_prompt(self):
        self.fake.agent["agent_status"] = "unknown"
        self.error("agent_not_ready", lambda: self.adapter.prompt(self.binding, "task"))
        self.assertEqual(self.input_calls(), [])

    def test_changed_native_session_is_not_reused(self):
        self.fake.agent["agent_session"]["value"] = "native-2"
        self.error("agent_identity_changed", lambda: self.adapter.prompt(self.binding, "task"))
        self.assertEqual(self.input_calls(), [])

    def test_changed_process_is_not_reused(self):
        self.fake.pid = 5678
        self.error("agent_identity_changed", lambda: self.adapter.prompt(self.binding, "task"))
        self.assertEqual(self.input_calls(), [])

    def test_shell_is_never_given_agent_input(self):
        self.fake.foreground_kind = "zsh"
        self.error("claude_foreground_pid_not_unique", lambda: self.adapter.prompt(self.binding, "task"))
        self.assertEqual(self.input_calls(), [])

    def test_unknown_workspace_not_given_process_inspection(self):
        self.fake.agent["workspace_id"] = "w8"
        self.error("workspace_not_allowed", lambda: self.adapter.prompt(self.binding, "task"))
        self.assertEqual(len(self.fake.calls), 1)

    def test_old_server_binding_is_rejected_before_any_call(self):
        self.error("binding_outside_scope", lambda: self.adapter.prompt(
            replace(self.binding, session="another-server"), "task"))
        self.assertEqual(self.fake.calls, [])

    def test_missing_native_identity_fails_closed(self):
        self.fake.agent.pop("agent_session")
        self.error("native_session_identity_required", lambda: self.adapter.bind("w7:p3"))

    def test_bot_cannot_send_menu_keys(self):
        self.error("human_input_required", lambda: self.adapter.send_keys(self.binding, ["2"], human=False))
        self.assertEqual(self.fake.calls, [])

    def test_disallowed_keys_are_rejected_before_any_call(self):
        self.error("key_not_allowed", lambda: self.adapter.send_keys(self.binding, ["ctrl+c"], human=True))
        self.assertEqual(self.fake.calls, [])

    def test_human_keys_use_agent_surface_and_normalize_case(self):
        self.fake.agent["agent_status"] = "blocked"
        self.adapter.send_keys(self.binding, ["Down", "Enter"], human=True)
        self.assertEqual(self.input_calls(), [["/test/herdr", "agent", "send-keys", "w7:p3", "down", "enter"]])

    def test_inherited_socket_and_pane_do_not_override_server(self):
        with patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/wrong/socket", "HERDR_SESSION": "wrong",
                                     "HERDR_ENV": "1", "HERDR_PANE_ID": "wrong:pane"}):
            self.adapter.prompt(self.binding, "task")
        for _, kwargs in self.fake.calls:
            self.assertEqual(kwargs["env"]["HERDR_SESSION"], "test-server")
            self.assertNotIn("HERDR_SOCKET_PATH", kwargs["env"])
            self.assertNotIn("HERDR_PANE_ID", kwargs["env"])
            self.assertFalse(kwargs.get("shell", False))

    def test_timeout_does_not_retry_a_possibly_delivered_prompt(self):
        self.fake.prompt_failure = subprocess.TimeoutExpired("private-prompt", 15)
        self.error("timeout_delivery_may_be_unknown", lambda: self.adapter.prompt(self.binding, "task"))
        self.assertEqual(len(self.input_calls()), 1)

    def test_discovery_filters_agent_kind_and_workspace(self):
        other = copy.deepcopy(self.fake.agent)
        other.update(workspace_id="w8", pane_id="w8:p1")
        codex = copy.deepcopy(self.fake.agent)
        codex.update(agent="codex", pane_id="w7:p9")
        pi = copy.deepcopy(self.fake.agent)
        pi.update(agent="pi", pane_id="w7:p8")
        self.fake.extra_agents = [other, codex, pi]
        agents = self.adapter.list_agents()
        # Claude, Codex and agy in allowlisted workspaces are listed; any other agent kind stays out
        self.assertEqual([(a["pane_id"], a["agent"]) for a in agents], [("w7:p3", "claude"), ("w7:p9", "codex")])

    def test_cli_errors_do_not_disclose_raw_stderr(self):
        def bad_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", json.dumps({
                "error": {"code": "agent_not_found", "message": "test-private-secret"}}))
        adapter = HerdrAdapter("/test/herdr", "test-server", ["w7"], run=bad_run)
        self.error("agent_not_found", lambda: adapter.bind("w7:p3"))

    def test_read_is_plain_text_not_json(self):
        self.assertEqual(self.adapter.read(self.binding, lines=12), "screen\n")

    def test_explicit_server_and_allowlist_are_mandatory(self):
        self.error("explicit_session_required", lambda: HerdrAdapter("herdr", "", ["w7"]))
        self.error("workspace_allowlist_required", lambda: HerdrAdapter("herdr", "default", []))


class ResumeInOwnPaneTests(unittest.TestCase):
    """After herdr restarted, a session goes back into its own old pane only when that pane is surely idle."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = self.tmp.name
        self.pane = {"pane_id": "w7:pG", "workspace_id": "w7", "cwd": self.cwd, "agent_status": "unknown",
                     "tab_id": "w7:tG"}
        self.agents, self.calls = [], []
        self.procs = [{"pid": 50, "argv0": "-zsh", "name": "zsh"}]
        self.adapter = HerdrAdapter("/test/herdr", "test-server", ["w7"], run=self.herdr, home=self.tmp.name)

    def herdr(self, argv, **kw):
        args = argv[1:]
        self.calls.append(args)
        if args == ["pane", "list"]:
            value = {"type": "pane_list", "panes": [self.pane]}
        elif args == ["agent", "list"]:
            value = {"type": "agent_list", "agents": self.agents}
        elif args[:2] == ["pane", "process-info"]:
            value = {"type": "pane_process_info", "process_info": {
                "pane_id": args[-1], "shell_pid": 50, "foreground_process_group_id": 50,
                "foreground_processes": self.procs}}
        elif args[:2] == ["tab", "create"]:
            value = {"type": "tab_created", "root_pane": {"pane_id": "w7:pN"}}
        elif args[:2] == ["agent", "start"]:
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        else:
            raise AssertionError("unexpected command: " + repr(args))
        return subprocess.CompletedProcess(argv, 0, json.dumps({"id": "t", "result": value}), "")

    def resume(self):
        return self.adapter.resume_session("w7", self.cwd, "alpha", ["--resume", "S"], "alpha",
                                           preferred_pane="w7:pG")

    def started_in(self):
        return [a[a.index("--pane") + 1] for a in self.calls if a[:2] == ["agent", "start"]]

    def test_idle_own_pane_is_reused(self):
        self.assertEqual(self.resume(), {"pane": "w7:pG", "reused": True})
        self.assertEqual(self.started_in(), ["w7:pG"])
        self.assertFalse(any(a[:2] == ["tab", "create"] for a in self.calls))

    def test_anything_else_gets_a_new_tab(self):
        cases = {
            "other workspace": lambda: self.pane.update(workspace_id="w8"),
            "other folder": lambda: self.pane.update(cwd="/elsewhere"),
            "agent known": lambda: self.pane.update(agent_status="idle"),
            "agent listed": lambda: self.agents.append({"pane_id": "w7:pG", "agent": "claude"}),
            "busy shell": lambda: self.procs.append({"pid": 51, "argv0": "vim", "name": "vim"}),
            "pane gone": lambda: self.pane.update(pane_id="w7:pX"),
        }
        for what, change in cases.items():
            with self.subTest(what):
                self.setUp()
                change()
                self.assertEqual(self.resume(), {"pane": "w7:pN", "reused": False})
                self.assertEqual(self.started_in(), ["w7:pN"])

    def test_without_a_preferred_pane_a_new_tab_as_before(self):
        res = self.adapter.resume_session("w7", self.cwd, "alpha", ["--resume", "S"], "alpha")
        self.assertEqual(res, {"pane": "w7:pN", "reused": False})
        self.assertFalse(any(a == ["pane", "list"] for a in self.calls))

    def test_fingerprint_is_the_sockets_identity(self):
        self.assertIsNone(self.adapter.server_fingerprint())
        sock = self.adapter.socket_path()
        self.assertEqual(sock, Path(self.tmp.name) / ".config" / "herdr" / "sessions" / "test-server" / "herdr.sock")
        sock.parent.mkdir(parents=True)
        sock.write_text("")
        first = self.adapter.server_fingerprint()
        self.assertEqual(first, self.adapter.server_fingerprint())
        self.assertTrue(first[0].startswith(f"{sock.stat().st_ino}:"))


if __name__ == "__main__":
    unittest.main()
