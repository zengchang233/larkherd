"""Offline tests for the Claude launch policy, sending/outbox, transcripts, group rules, group manager, workdoc,
ask and spawn_session. No real lark-cli, claude or herdr is ever executed: common.CLI points at a missing path and
all Lark/herdr calls go through fakes."""
import datetime
import io
import json
import os
import plistlib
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
sys.path.insert(0, str(Path(__file__).resolve().parent))

import common  # noqa: E402

common.CLI = "/nonexistent/lark-cli-offline-test"  # safety net: nothing below may reach the real CLI
_LOGDIR = tempfile.mkdtemp(prefix="bridge-test-log-")
common.LOG = Path(_LOGDIR) / "bridge.log"  # never write test lines into the live router/bridge.log
common.OUTBOX = Path(_LOGDIR) / "outbox.json"
import envpolicy  # noqa: E402
import groups  # noqa: E402
import registry  # noqa: E402
import rules  # noqa: E402
import transcript  # noqa: E402
import workdoc  # noqa: E402
from herdr_adapter import AdapterError, Binding  # noqa: E402


class EnvPolicyTests(unittest.TestCase):
    def test_identity_variables_never_reach_children(self):
        base = {"HOME": "/h", "PATH": "/bin", "LANG": "en_US.UTF-8", "LC_ALL": "C", "CLAUDECODE": "1",
                "CLAUDE_CODE_SESSION_ID": "abc", "CLAUDE_CODE_MESSAGING_SOCKET": "/s", "CLAUDE_CODE_MESSAGING_TOKEN": "t",
                "CLAUDE_CODE_HOST_SESSION_ID": "h", "CLAUDE_AGENT_SDK_VERSION": "1", "HERDR_PANE_ID": "w1:p1",
                "HERDR_SESSION": "x", "ANTHROPIC_BASE_URL": "https://proxy", "CLAUDE_CODE_ENTRYPOINT": "desktop",
                "ANTHROPIC_MODEL": "m", "CLAUDE_CODE_EFFORT_LEVEL": "high", "HTTPS_PROXY": "http://p:1",
                "GEMINI_API_KEY": "secret"}
        env = envpolicy.clean_env(base)
        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(env["ANTHROPIC_MODEL"], "m")
        self.assertEqual(env["CLAUDE_CODE_EFFORT_LEVEL"], "high")
        self.assertEqual(env["HTTPS_PROXY"], "http://p:1")
        self.assertEqual(env["LC_ALL"], "C")
        for k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_MESSAGING_SOCKET", "CLAUDE_CODE_MESSAGING_TOKEN",
                  "CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_AGENT_SDK_VERSION", "HERDR_PANE_ID", "HERDR_SESSION",
                  "ANTHROPIC_BASE_URL", "CLAUDE_CODE_ENTRYPOINT", "GEMINI_API_KEY"):
            self.assertNotIn(k, env)

    def test_service_starts_bridge_with_clean_env(self):
        import service
        with tempfile.TemporaryDirectory() as d:
            here = Path(d)
            (here / "bridge.py").write_text("import os,time,json\nopen('env.json','w').write(json.dumps(dict(os.environ)))\n"
                                            "time.sleep(5)\n")
            with patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "s", "HERDR_PANE_ID": "p"}):
                with patch("shutil.which", return_value=None):
                    out = service.start(here)
            try:
                for _ in range(50):
                    if (here / "env.json").exists():
                        break
                    time.sleep(0.1)
                env = json.loads((here / "env.json").read_text())
                self.assertNotIn("CLAUDECODE", env)
                self.assertNotIn("CLAUDE_CODE_SESSION_ID", env)
                self.assertNotIn("HERDR_PANE_ID", env)
            finally:
                os.kill(out["pid"], 15)


class FakeLaunchd:
    """Stands in for autostart.launchctl: remembers which labels are loaded and every call made. Nothing reaches the
    real launchctl."""

    def __init__(self, loaded=()):
        self.loaded, self.calls = set(loaded), []

    def __call__(self, *args):
        self.calls.append(args)
        ok = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if args[0] == "print":
            label = args[1].rsplit("/", 1)[1]
            if label in self.loaded:
                ok.stdout = "x = {\n\tstate = running\n\tpid = 7\n}\n"
                return ok
            return type("R", (), {"returncode": 113, "stdout": "", "stderr": "Could not find service"})()
        if args[0] == "bootout":
            self.loaded.discard(args[1].rsplit("/", 1)[1])
        elif args[0] == "bootstrap":
            self.loaded.add(Path(args[2]).name[:-len(".plist")])
        return ok

    def verbs(self, label):
        return [a[0] for a in self.calls if a[0] in ("bootout", "bootstrap") and label in a[-1]]


class AutostartTests(unittest.TestCase):
    def setUp(self):
        self._here_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._here_tmp.cleanup)

    def test_plists_use_login_path_herdr_always_kept_alive_bridge_only_after_crashes(self):
        import autostart
        with patch.object(autostart, "herdr_cfg", return_value={"executable": "/x/herdr", "session": "lark"}):
            specs = autostart.plists()
        herdr, bridge = specs[autostart.HERDR_LABEL], specs[autostart.BRIDGE_LABEL]
        self.assertEqual(herdr["ProgramArguments"], ["/x/herdr", "server"])
        self.assertEqual(herdr["EnvironmentVariables"]["HERDR_SESSION"], "lark")
        self.assertEqual(bridge["ProgramArguments"][-2:], [str(ROUTER / "service.py"), "run"])
        self.assertIs(herdr["KeepAlive"], True)  # a clean `herdr server stop` is started again too
        self.assertEqual(bridge["KeepAlive"], {"SuccessfulExit": False})  # stop.sh / /stop stay stopped
        for spec in (herdr, bridge):
            self.assertEqual(spec["ThrottleInterval"], 30)
            self.assertTrue(spec["RunAtLoad"])
            self.assertIn("/opt/homebrew/bin", spec["EnvironmentVariables"]["PATH"])
            self.assertFalse(any(k.startswith(("CLAUDE", "HERDR_PANE")) for k in spec["EnvironmentVariables"]))

    def install(self, agents, fake, force_restart_herdr=False):
        import autostart

        def no_subprocess(*a, **k):
            raise AssertionError("install reached a real subprocess")
        with patch.object(autostart, "AGENTS", agents), patch.object(autostart, "HERE", Path(self._here_tmp.name)), \
                patch.object(autostart, "launchctl", fake), \
                patch.object(autostart.subprocess, "run", no_subprocess), \
                patch.object(autostart, "herdr_cfg", return_value={"executable": "/x/herdr", "session": "lark"}), \
                patch.dict(os.environ, {"BRIDGE_PYTHON": "/x/python"}):
            return autostart.install(force_restart_herdr=force_restart_herdr)

    def test_install_skips_an_agent_whose_plist_is_unchanged_and_loaded(self):
        import autostart
        with tempfile.TemporaryDirectory() as d:
            agents = Path(d)
            first = FakeLaunchd()
            out = self.install(agents, first)
            for label in (autostart.HERDR_LABEL, autostart.BRIDGE_LABEL):
                self.assertEqual(first.verbs(label), ["bootstrap"])
                self.assertFalse(out[label]["skipped"])
                self.assertTrue(out[label]["bootstrap"])
            written = {p.name: p.read_bytes() for p in agents.iterdir()}
            again = FakeLaunchd(loaded=first.loaded)
            out = self.install(agents, again)
            for label in (autostart.HERDR_LABEL, autostart.BRIDGE_LABEL):
                self.assertEqual(again.verbs(label), [], label)  # herdr's sessions are left running
                self.assertEqual(out[label], {"plist": str(agents / f"{label}.plist"), "skipped": True,
                                              "reason": "unchanged_and_loaded"})
            self.assertEqual({p.name: p.read_bytes() for p in agents.iterdir()}, written)

    def test_install_reloads_an_agent_whose_plist_changed(self):
        import autostart
        with tempfile.TemporaryDirectory() as d:
            agents = Path(d)
            self.install(agents, FakeLaunchd())
            herdr_plist = agents / f"{autostart.HERDR_LABEL}.plist"
            old = plistlib.loads(herdr_plist.read_bytes())
            old["KeepAlive"] = {"SuccessfulExit": False}  # the plist an older install wrote
            old_bytes = plistlib.dumps(old)
            herdr_plist.write_bytes(old_bytes)
            fake = FakeLaunchd(loaded=(autostart.HERDR_LABEL, autostart.BRIDGE_LABEL))
            # Default: non-destructive skip when herdr plist changed while loaded (does not kill running sessions)
            out = self.install(agents, fake)
            self.assertEqual(fake.verbs(autostart.HERDR_LABEL), [])
            self.assertEqual(fake.verbs(autostart.BRIDGE_LABEL), [])
            self.assertEqual(
                out[autostart.HERDR_LABEL],
                {
                    "plist": str(herdr_plist), "skipped": True, "changed": True, "written": False,
                    "was_loaded": True, "restart_required": True, "reason": "herdr_restart_required",
                    "bootstrap": None, "error": "",
                },
            )
            self.assertTrue(out[autostart.BRIDGE_LABEL]["skipped"])
            self.assertEqual(herdr_plist.read_bytes(), old_bytes)
            # Explicit force: bootout -> atomic write -> bootstrap
            forced_fake = FakeLaunchd(loaded=(autostart.HERDR_LABEL, autostart.BRIDGE_LABEL))
            forced = self.install(agents, forced_fake, force_restart_herdr=True)
            self.assertEqual(forced_fake.verbs(autostart.HERDR_LABEL), ["bootout", "bootstrap"])
            self.assertEqual(forced_fake.verbs(autostart.BRIDGE_LABEL), [])
            self.assertEqual((forced[autostart.HERDR_LABEL]["skipped"], forced[autostart.HERDR_LABEL]["changed"],
                              forced[autostart.HERDR_LABEL]["written"]), (False, True, True))
            self.assertIs(plistlib.loads(herdr_plist.read_bytes())["KeepAlive"], True)

    def test_install_loads_an_unchanged_agent_that_is_not_loaded(self):
        import autostart
        with tempfile.TemporaryDirectory() as d:
            agents = Path(d)
            self.install(agents, FakeLaunchd())
            fake = FakeLaunchd(loaded=(autostart.BRIDGE_LABEL,))
            out = self.install(agents, fake)
            self.assertEqual(fake.verbs(autostart.HERDR_LABEL), ["bootstrap"])  # nothing to boot out first
            self.assertEqual(fake.verbs(autostart.BRIDGE_LABEL), [])
            self.assertEqual((out[autostart.HERDR_LABEL]["skipped"], out[autostart.HERDR_LABEL]["changed"],
                              out[autostart.HERDR_LABEL]["was_loaded"]), (False, False, False))
            self.assertIn(autostart.HERDR_LABEL, fake.loaded)

    def test_status_reads_the_jobs_own_state_not_nested_ones(self):
        import autostart
        out = "gui/501/x = {\n\tstate = running\n\tpid = 42\n\tlast exit code = (never exited)\n\tendpoints = {\n\t\tstate = active\n\t}\n}\n"
        fake = type("R", (), {"returncode": 0, "stdout": out, "stderr": ""})()
        with patch.object(autostart, "launchctl", return_value=fake):
            info = autostart.loaded("x")
        self.assertEqual((info["state"], info["pid"]), ("running", 42))

    def test_start_uses_launchd_when_installed(self):
        import service
        with tempfile.TemporaryDirectory() as d:
            here = Path(d)
            calls = []
            states = iter([{"running": False}, {"running": True, "pid": 77}])
            with patch.object(service, "status", lambda h: next(states)), \
                    patch.object(service.subprocess, "run", lambda argv, **k: calls.append(argv)):
                out = service.start(here, use_launchd=True)
            self.assertEqual(out["via"], "launchd")
            self.assertEqual(calls[0][:2], ["/bin/launchctl", "kickstart"])

    def test_run_records_its_own_identity_then_runs_bridge(self):
        import service
        with tempfile.TemporaryDirectory() as d:
            here = Path(d)
            (here / "bridge.py").write_text("ran = []\ndef main():\n    ran.append(1)\n")
            with patch.object(service.platforms, "keep_awake_command", return_value=None), \
                    patch.dict(os.environ, {"CLAUDECODE": "1", "PATH": "/bin"}), \
                    patch.dict(sys.modules, {}):
                sys.modules.pop("bridge", None)
                saved = sys.path[:]
                try:
                    out = service.run(here)
                    self.assertEqual(out["status"], "exited")
                    self.assertNotIn("CLAUDECODE", os.environ)
                finally:
                    sys.path[:] = saved
                    sys.modules.pop("bridge", None)
            rec = json.loads((here / "bridge.process.json").read_text())
            self.assertEqual(rec["pid"], os.getpid())
            self.assertEqual(len(rec["fingerprint"]), 64)


class FakeClaudeRunnerTests(unittest.TestCase):
    """bridge.Runner against a fake claude executable that reports what it inherited."""

    def test_runner_uses_configured_flags_and_clean_env(self):
        import shutil
        import bridge
        import server_frontdesk_exec as sfx
        with tempfile.TemporaryDirectory() as d:
            dp = Path(d)
            fake = dp / "claude"
            fake.write_text("#!/usr/bin/env python3\nimport json,os,sys\n"
                            "print(json.dumps({'type':'system','subtype':'init','session_id':'sid-1'}))\n"
                            "print(json.dumps({'type':'result','result':json.dumps({'argv':sys.argv[1:],"
                            "'claudecode':os.environ.get('CLAUDECODE'),'sid':os.environ.get('CLAUDE_CODE_SESSION_ID'),"
                            "'cwd':os.getcwd()}),'session_id':'sid-1','num_turns':1}))\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            shutil.copy2(Path(__file__).resolve().parents[1] / "router" / "server_frontdesk_exec.py",
                         dp / "server_frontdesk_exec.py")
            manifest = {
                "version": 1,
                "claude_bin": str(fake),
                "agy_bin": str(fake),
                "workdir": str(dp),
                "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
            }
            sfx.secure_write_atomic(dp / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest), mode=0o600)
            state = {"session_id": None, "seen": [], "fresh_next": False}
            with patch.object(bridge, "CLAUDE", str(fake)), patch.object(bridge, "WORKDIR", dp), \
                    patch.object(bridge, "STATE", dp / "state.json"), \
                    patch.object(bridge, "FRONTDESK_RECORD", dp / "frontdesk.process.json"), \
                    patch.object(bridge, "HERE", dp), \
                    patch.object(bridge, "PERM_ARGS", ["--dangerously-skip-permissions"]), \
                    patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "parent"}):
                runner = bridge.Runner(state)
                out = json.loads(runner.run("hello"))
                self.assertIsNone(out["claudecode"])
                self.assertIsNone(out["sid"])
                self.assertEqual(os.path.realpath(out["cwd"]), os.path.realpath(d))
                self.assertIn("--dangerously-skip-permissions", out["argv"])
                self.assertEqual(state["session_id"], "sid-1")
                again = json.loads(runner.run("next"))
                self.assertEqual(again["argv"][again["argv"].index("--resume") + 1], "sid-1")
                i = again["argv"].index("--model")  # the front desk's own model and effort (Opus 5.5 + xhigh)
                self.assertEqual(again["argv"][i:i + 4], ["--model", "claude-opus-5-5", "--effort", "xhigh"])

    def test_model_args(self):
        self.assertEqual(common.model_args("claude-opus-5-5", "xhigh"),
                         ["--model", "claude-opus-5-5", "--effort", "xhigh"])
        self.assertEqual(common.model_args("fable[1m]", None), ["--model", "fable[1m]"])
        self.assertEqual(common.model_args(None, None), [])
        for bad in (("x y", None), ("--dangerously", None), (None, "ultra"), ("a;b", "high")):
            with self.assertRaises(ValueError):
                common.model_args(*bad)

    def test_network_error_detection(self):
        import bridge
        self.assertTrue(bridge.is_api_net_error("（出错）API Error: Connection error. getaddrinfo ENOTFOUND"))
        self.assertTrue(bridge.is_api_net_error("API Error: fetch failed"))
        self.assertFalse(bridge.is_api_net_error("API Error: 400 invalid_request"))
        self.assertFalse(bridge.is_api_net_error("network is fine; API Error later"))


class SendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.outbox = patch.object(common, "OUTBOX", Path(self.tmp.name) / "outbox.json")
        self.logf = patch.object(common, "LOG", Path(self.tmp.name) / "log")
        self.outbox.start()
        self.logf.start()

    def tearDown(self):
        self.outbox.stop()
        self.logf.stop()
        self.tmp.cleanup()

    def test_retry_uses_the_same_idempotency_key_and_outbox_keeps_order(self):
        calls = []
        fail = {"n": 2}

        def sender(item):
            calls.append(item["key"])
            if fail["n"]:
                fail["n"] -= 1
                return False, None, "HTTP 429 too many"
            return True, "om_1", ""
        mids = common.send("hello", user_id="ou_x", sender=sender, sleep=lambda s: None, seed="s1")
        self.assertEqual(mids, ["om_1"])
        self.assertEqual(len(set(calls)), 1)

        def down(item):
            return False, None, "dial tcp: i/o timeout"
        text = "\n".join(["x" * 3000, "y" * 3000])
        self.assertEqual(common.send(text, user_id="ou_x", sender=down, sleep=lambda s: None, seed="s2"), [])
        box = common.read_json(common.OUTBOX, [])
        self.assertEqual([b["body"][:5] for b in box], ["(1/2)", "(2/2)"])
        sent = []
        self.assertEqual(common.flush_outbox(sender=lambda item: (sent.append(item["body"][:5]) or True, "m", "")), 2)
        self.assertEqual(sent, ["(1/2)", "(2/2)"])
        self.assertEqual(common.read_json(common.OUTBOX, []), [])

    def test_progress_lines_are_dropped_while_offline(self):
        common.send("还在处理中", user_id="ou_x", progress=True, sleep=lambda s: None,
                    sender=lambda item: (False, None, "ECONNRESET"))
        self.assertEqual(common.read_json(common.OUTBOX, []), [])

    def test_non_retryable_rejects_are_dropped_after_three_flushes(self):
        common.write_json(common.OUTBOX, [{"kind": "user", "target": "ou", "mode": "text", "body": "b", "key": "k"}])
        for _ in range(3):
            common.flush_outbox(sender=lambda item: (False, None, "230002 bot not in chat"))
        self.assertEqual(common.read_json(common.OUTBOX, []), [])

    def test_redaction(self):
        text = ("key sk-abcdefghijklmnopqrstuvwx and AKIAABCDEFGHIJKLMNOP token=supersecretvalue "
                "jwt eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4 t-g1044ab1234567890abcdefghijklmnopqrst")
        out = common.redact(text)
        for leaked in ("sk-abcdefghijkl", "AKIAABCDEFGHIJKLMNOP", "supersecretvalue", "eyJhbGciOiJIUzI1",
                       "t-g1044ab1234567890abcdef"):
            self.assertNotIn(leaked, out)
        self.assertIn("token=[已隐藏]", out)

    def test_exact_secret_from_local_file(self):
        f = Path(self.tmp.name) / "key"
        f.write_text("KEY=zzexact-secret-value-123\n")
        with patch.object(common.config, "REDACT_FILES", [str(f)], create=True):
            common._exact_cache["mtime"] = None
            self.assertEqual(common.redact("x zzexact-secret-value-123 y"), "x [已隐藏] y")


def entry(kind, **kw):
    return dict(type=kind, **kw)


def assistant(*blocks, **kw):
    return entry("assistant", message={"content": list(blocks)}, **kw)


class TranscriptTests(unittest.TestCase):
    def test_pasted_content_wrapper_is_removed(self):
        raw = '\n\n<pasted_content id="8c13">\n第六轮测试\n\n【图片】\n- /home/x.jpg\n</pasted_content id="8c13">\n'
        self.assertEqual(transcript.prompt_text({"type": "user", "message": {"content": raw}}),
                         "第六轮测试\n\n【图片】\n- /home/x.jpg")
        self.assertTrue(transcript.delivered([{"type": "user", "message": {"content": raw}}], "第六轮测试 【图片】"))

    def test_tail_keeps_half_line(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.jsonl"
            p.write_text('{"a":1}\n')
            tail = transcript.Tail(p, 0)
            with open(p, "a") as f:
                f.write('{"b":2}\n{"c":')
            self.assertEqual(tail.read(), [{"a": 1}, {"b": 2}])
            with open(p, "a") as f:
                f.write('3}\n')
            self.assertEqual(tail.read(), [{"c": 3}])
            self.assertEqual(transcript.Tail(p).read(), [])  # attaches at the end, never replays

    def test_synthetic_placeholder_is_not_part_of_a_reply(self):
        tr = transcript.TurnTracker()
        entries = [{"type": "assistant", "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "No response requested."}]}},
                   {"type": "user", "message": {"content": "q"}, "turnOrigin": "human"},
                   {"type": "assistant", "message": {"model": "claude-x", "content": [{"type": "text", "text": "real answer"}]}},
                   {"type": "system", "subtype": "turn_duration"}]
        turns = [t for t in (tr.feed(e) for e in entries) if t]
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].reply, "real answer")

    def test_reply_is_text_after_last_tool_call(self):
        tr = transcript.TurnTracker()
        feed = [entry("user", message={"content": "do it"}, turnOrigin="human"),
                assistant({"type": "text", "text": "let me look"}, {"type": "tool_use", "name": "Bash"}),
                entry("user", message={"content": [{"type": "tool_result", "content": "ok"}]}),
                assistant({"type": "text", "text": "sub"}, isSidechain=True),
                assistant({"type": "text", "text": "Done: 3 files."}),
                entry("system", subtype="turn_duration")]
        turns = [t for t in (tr.feed(e) for e in feed) if t]
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0].reply, "Done: 3 files.")
        self.assertEqual(turns[0].prompt, "do it")
        self.assertEqual(turns[0].origin, "human")

    def test_api_error_ends_turn(self):
        tr = transcript.TurnTracker()
        tr.feed(entry("user", message={"content": "x"}))
        t = tr.feed(assistant({"type": "text", "text": "API Error: Connection error ECONNRESET"}, isApiErrorMessage=True))
        self.assertTrue(t.error)
        self.assertTrue(transcript.is_network_error(t))

    def test_delivery_seen_as_prompt_or_queue_entry(self):
        self.assertTrue(transcript.delivered([entry("queue-operation", operation="enqueue",
                                                    content="【来自 Bob】please  check")], "【来自 Bob】please check"))
        self.assertTrue(transcript.delivered([entry("user", message={"content": "hello there"})], "hello there"))
        self.assertFalse(transcript.delivered([entry("user", message={"content": "other"})], "hello there"))

    def test_project_dir_mangling(self):
        self.assertEqual(transcript.project_dir("/Volumes/a/work/x_y.z", Path("/r")).name, "-Volumes-a-work-x-y-z")


OWNER, BOT = "ou_owner", "ou_bot"


def gev(text, sender=OWNER, stype="user", at_bot=True, mtype="text", chat="oc_1", mid="om_1"):
    mentions = [{"id": BOT, "key": "@_user_1", "name": "macbot"}] if at_bot else []
    return {"chat_id": chat, "chat_type": "group", "message_id": mid, "message_type": mtype,
            "content": ("@macbot " if at_bot else "") + text, "mentions": mentions, "sender_id": sender,
            "sender_type": stype}


class RulesTests(unittest.TestCase):
    def d(self, ev, humans=1):
        return rules.decide(ev, owner=OWNER, bot_open_id=BOT, bot_name="macbot", humans_in_group=humans)

    def test_only_mentions_count_except_owner_slash(self):
        self.assertEqual(self.d(gev("hello", at_bot=False)).kind, "ignore")
        self.assertEqual(self.d(gev("hello", sender="ou_c", at_bot=False)).kind, "ignore")
        self.assertEqual(self.d(gev("/status", at_bot=False)).command, "status")
        self.assertEqual(self.d(gev("/status", sender="ou_c", at_bot=False)).kind, "ignore")
        t = self.d(gev("run tests", sender="ou_c"))
        self.assertEqual((t.kind, t.text, t.owner, t.mention_back), ("task", "run tests", False, "ou_c"))

    def test_bots_only_send_text_tasks(self):
        for text in ("/esc", "2", "/keys Down", "/type yes", "/clear", "//status"):
            self.assertEqual(self.d(gev(text, sender="ou_b2", stype="bot")).kind, "reject", text)
        t = self.d(gev("summarize", sender="ou_b2", stype="bot"))
        self.assertEqual(t.kind, "task")
        self.assertIsNone(t.mention_back)
        self.assertEqual(self.d(gev("summarize", sender="ou_b2", stype="app")).human, False)

    def test_owner_only_commands_and_key_whitelist(self):
        self.assertEqual(self.d(gev("/exit", sender="ou_c")).kind, "reject")
        self.assertEqual(self.d(gev("/bots off", sender="ou_c")).kind, "reject")
        self.assertEqual(self.d(gev("/clear", sender="ou_c")).kind, "reject")
        self.assertEqual(self.d(gev("/exit")).command, "exit")
        self.assertEqual(self.d(gev("/keys Down Enter")).keys, ["down", "enter"])
        self.assertEqual(self.d(gev("/keys ctrl+c")).kind, "reject")
        self.assertEqual(self.d(gev("3")).keys, ["3"])
        self.assertEqual(self.d(gev("//help")).command, "passthrough:/help")
        self.assertEqual(self.d(gev("/compact")).command, "passthrough:/compact")

    def test_owner_voice_without_mention_only_when_alone(self):
        self.assertEqual(self.d(gev("", at_bot=False, mtype="audio"), humans=1).kind, "voice")
        self.assertEqual(self.d(gev("", at_bot=False, mtype="audio"), humans=2).kind, "ignore")

    def test_own_messages_ignored(self):
        self.assertEqual(self.d(gev("x", sender=BOT, stype="bot")).kind, "ignore")

    def test_bot_rate_limit(self):
        now = [1000.0]
        lim = rules.BotLimiter(clock=lambda: now[0])
        self.assertEqual([lim.check("c") for _ in range(8)], ["ok"] * 8)
        self.assertEqual(lim.check("c"), "paused_now")
        self.assertEqual(lim.check("c"), "paused")
        now[0] += 1801
        self.assertEqual(lim.check("c"), "ok")
        lim.set("c", False)
        self.assertEqual(lim.check("c"), "disabled")
        lim.set("c", True)
        self.assertEqual(lim.check("c"), "ok")


class FakeAdapter:
    def __init__(self, transcript_dir):
        self.agents = [{"pane_id": "w1:p1", "workspace_id": "w1", "agent_status": "idle", "name": None}]
        self.pid = 4242
        self.status_value = "idle"
        self.prompts, self.keys, self.typed = [], [], []
        self.screen_text = "line\n" * 50
        self.fail_bind = None
        self.dir = transcript_dir

    def list_agents(self):
        return self.agents

    def bind(self, pane):
        if self.fail_bind:
            raise AdapterError(self.fail_bind)
        return Binding("lark", "w1", pane, "term-1", "id", "sid-1", self.pid)

    def status(self, b):
        return self.status_value

    def prompt(self, b, text):
        self.prompts.append(text)
        return {}

    def send_keys(self, b, keys, *, human, require_blocked=False, expected_menu=None):
        if human is not True:
            raise AdapterError("human_input_required")
        self.last_expected_menu = expected_menu
        self.keys.append(list(keys))

    def type_text(self, b, text, *, human, expected_menu=None):
        self.last_expected_menu = expected_menu
        self.typed.append(text)

    def read(self, b, lines=45):
        return self.screen_text

    def read_for_trust(self, b, lines=45):
        return self.screen_text


class GroupManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.projects = root / "projects"
        self.sessions = {}
        self.reg = root / "sessions_registry.txt"
        self.sent, self.api_calls = [], []
        self.adapter = FakeAdapter(self.projects)
        self.now = [1_000_000.0]
        self.sync_flag = patch.object(groups, "SYNC_FLAG", root / "sync.now")
        self.sync_flag.start()

        def session_file(pid):
            return self.sessions.get(pid)

        def send(text, chat_id=None, user_id=None, mention=None, progress=False):
            self.sent.append({"text": text, "chat": chat_id, "user": user_id, "mention": mention})
            return ["om_sent"]

        def api(method, path, params=None, data=None, timeout=90):
            self.api_calls.append((method, path, params, data))
            if method == "POST" and path == "/open-apis/im/v1/chats":
                return True, {"chat_id": "oc_1"}, ""
            return True, {}, ""

        def lark(args, data=None, timeout=90):
            if "+chat-members-list" in args:
                if args[args.index("--member-types") + 1] == "bot":
                    return True, {"data": {"bots": [{"member_id": BOT}]}}, ""
                return True, {"data": {"users": [{"member_id": OWNER, "name": "Me"},
                                                 {"member_id": "ou_c", "name": "Colleague"}]}}, ""
            return True, {}, ""
        self.gm = groups.GroupManager(self.adapter, owner=OWNER, bot_name="macbot", send=send, api=api, lark=lark,
                                      clock=lambda: self.now[0], sleep=lambda s: None, store=root / "groups.json",
                                      asks_dir=root / "asks", registry_path=self.reg, session_file=session_file,
                                      projects_root=self.projects, log=lambda m: None)
        self.cwd = "/Volumes/t/proj"
        self.sessions[4242] = {"sessionId": "sid-1", "cwd": self.cwd, "name": "alpha"}
        self.tpath = transcript.transcript_path(self.cwd, "sid-1", self.projects)
        self.tpath.parent.mkdir(parents=True)
        self.tpath.write_text("")

    def tearDown(self):
        self.sync_flag.stop()
        self.tmp.cleanup()

    def write(self, *entries):
        with open(self.tpath, "a") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def test_group_only_for_registered_sessions(self):
        self.gm.sync(force=True)
        self.assertEqual(self.api_calls, [])
        registry.upsert("alpha", "/Volumes/t/proj", "写报告", path=self.reg)
        self.gm.sync(force=True)
        create = [c for c in self.api_calls if c[1] == "/open-apis/im/v1/chats"]
        self.assertEqual(len(create), 1)
        _, _, params, data = create[0]
        self.assertEqual(data["owner_id"], OWNER)
        self.assertEqual(data["user_id_list"], [OWNER])
        self.assertEqual(data["chat_type"], "private")
        self.assertTrue(params["set_bot_manager"])
        self.assertTrue(params["uuid"])
        self.assertEqual(data["name"], "alpha · 写报告")
        self.assertEqual(self.gm.bot_open_id, BOT)
        self.assertEqual(self.gm.groups["w1/alpha"]["status"], "active")
        self.gm.sync(force=True)
        self.assertEqual(len([c for c in self.api_calls if c[1] == "/open-apis/im/v1/chats"]), 1)

    def ready(self):
        registry.upsert("alpha", "/Volumes/t/proj", "写报告", path=self.reg)
        self.gm.sync(force=True)
        self.sent.clear()

    def test_renamed_session_keeps_its_group(self):
        self.ready()
        self.sessions[4242]["name"] = "beta"
        self.gm.sync(force=True)
        self.assertNotIn("w1/alpha", self.gm.groups)
        g = self.gm.groups["w1/beta"]
        self.assertEqual((g["status"], g["chat_id"], g["name"]), ("active", "oc_1", "beta"))
        self.assertEqual(len([c for c in self.api_calls if c[0] == "POST" and c[1] == "/open-apis/im/v1/chats"]), 1)
        self.assertIn(("PUT", "/open-apis/im/v1/chats/oc_1", None, {"name": "beta · 写报告"}), self.api_calls)
        self.assertTrue(registry.find("beta", "w1", self.reg))
        self.gm.sync(force=True)  # the old key is gone, so nothing is reported missing
        self.assertFalse(any("找不到这个会话" in s["text"] for s in self.sent))

    def test_colleague_task_gets_source_prefix_and_reply_mentions_them(self):
        self.ready()
        self.assertTrue(self.gm.handle(gev("跑一下测试", sender="ou_c")))
        self.assertEqual(self.adapter.prompts, ["【来自 Colleague】跑一下测试"])
        self.write({"type": "user", "message": {"content": "【来自 Colleague】跑一下测试"}, "turnOrigin": "human"},
                   {"type": "assistant", "message": {"content": [{"type": "text", "text": "测试全过 sk-abcdefghijklmnopqrstuv"}]}},
                   {"type": "system", "subtype": "turn_duration"})
        self.gm.tail()
        replies = [s for s in self.sent if s["chat"] == "oc_1" and "测试全过" in s["text"]]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0]["mention"], "ou_c")
        self.assertFalse(replies[0]["text"].startswith("↪"))

    def test_terminal_input_is_labelled(self):
        self.ready()
        self.write({"type": "user", "message": {"content": "local thing"}, "turnOrigin": "human"},
                   {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
                   {"type": "system", "subtype": "turn_duration"})
        self.gm.tail()
        self.assertTrue(any(s["text"].startswith("🟢【结果】 ↪ 终端输入：local thing") for s in self.sent))

    def test_history_copied_into_a_forked_transcript_is_not_replayed(self):
        self.ready()
        iso = lambda t: datetime.datetime.utcfromtimestamp(t).strftime("%Y-%m-%dT%H:%M:%S.%fZ")[:-4] + "Z"
        old, new = iso(self.now[0] - 86400), iso(self.now[0] + 10)
        self.write({"type": "user", "message": {"content": "old question"}, "timestamp": old},
                   {"type": "assistant", "message": {"content": [{"type": "text", "text": "old answer"}]}, "timestamp": old},
                   {"type": "system", "subtype": "turn_duration", "timestamp": old},
                   {"type": "user", "message": {"content": "new question"}, "turnOrigin": "human", "timestamp": new},
                   {"type": "assistant", "message": {"content": [{"type": "text", "text": "new answer"}]}, "timestamp": new},
                   {"type": "system", "subtype": "turn_duration", "timestamp": new})
        self.gm.tail()
        texts = " ".join(s["text"] for s in self.sent)
        self.assertIn("new answer", texts)
        self.assertNotIn("old answer", texts)

    def agy_mid_turn(self):
        """alpha as an agy session in the middle of a turn: a prompt and a tool call so far, herdr saying idle."""
        self.ready()
        self.gm.trackers["w1/alpha"] = transcript.tracker_for("agy")
        iso = lambda t: datetime.datetime.utcfromtimestamp(t).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.write({"type": "USER_INPUT", "status": "DONE", "source": "USER_EXPLICIT", "created_at": iso(self.now[0] + 1),
                    "content": "<USER_REQUEST>\n跑一下\n</USER_REQUEST>"},
                   {"type": "PLANNER_RESPONSE", "status": "DONE", "source": "MODEL", "created_at": iso(self.now[0] + 2),
                    "content": "", "tool_calls": [{"name": "run_command"}]})
        self.adapter.status_value = "idle"  # herdr says idle in the middle of agy's work
        self.gm.tail()
        self.assertTrue(self.gm.trackers["w1/alpha"].active)
        self.sent.clear()
        return iso

    def closing_cards(self):
        return [s["text"] for s in self.sent if "没有文字回复" in s["text"] or "出错" in s["text"]]

    def test_an_agy_turn_still_writing_is_not_closed_on_herdr_idle(self):
        """Seen on a server: herdr said idle while agy wrote a step every few seconds; every 20 s or so the group got
        an empty "no text reply" card."""
        iso = self.agy_mid_turn()
        for _ in range(40):  # ten minutes, a tool output line every 15 s
            self.now[0] += 15
            self.write({"type": "GENERIC", "status": "DONE", "source": "MODEL", "created_at": iso(self.now[0]),
                        "content": "ok"})
            self.gm.tail()
        self.assertEqual(self.closing_cards(), [])
        self.now[0] += groups.GroupManager.FLUSH_AFTER - 1
        self.gm.tail()
        self.assertEqual(self.closing_cards(), [])
        self.now[0] += 2  # idle and silent for the whole wait: the turn really stopped
        self.gm.tail()
        cards = self.closing_cards()
        self.assertEqual(len(cards), 1)
        self.assertIn("（这一轮没有文字回复）", cards[0])
        self.assertFalse(self.gm.trackers["w1/alpha"].active)

    def test_a_tail_batch_whose_lines_were_all_left_on_the_host_still_counts(self):
        """A server tail leaves agy's tool output on the host; the batch still moves the offset (at most a minute
        apart, remote_agent.EMPTY_EVERY), and that is progress."""
        self.agy_mid_turn()

        class HostFiltered:
            offset, moving = 0, True

            def read(self, limit=0):
                if self.moving:
                    self.offset += 100
                return []
        tail = self.gm.tails["w1/alpha"] = HostFiltered()
        for _ in range(12):
            self.now[0] += 60
            self.gm.tail()
        self.assertEqual(self.closing_cards(), [])
        tail.moving = False
        self.now[0] += groups.GroupManager.FLUSH_AFTER + 1
        self.gm.tail()
        self.assertEqual(len(self.closing_cards()), 1)

    def test_a_busy_status_resets_the_wait(self):
        self.agy_mid_turn()
        self.now[0] += groups.GroupManager.FLUSH_AFTER - 10
        self.adapter.status_value = "working"
        self.gm.tail()
        self.adapter.status_value = "idle"
        self.now[0] += 20
        self.gm.tail()
        self.assertEqual(self.closing_cards(), [])

    def test_blocked_session_gets_menu_instead_of_task(self):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "work\n──────────\nAllow?\n❯ 1. Yes\n  2. No\n  3. Type something\n"
        self.gm.handle(gev("do more"))
        self.assertEqual(self.adapter.prompts, [])
        self.assertTrue(any("没看懂要选哪一项" in s["text"] and "1. Yes  2. No  3. Type something" in s["text"]
                            for s in self.sent))
        self.gm.handle(gev("2", mid="om_2"))
        self.assertEqual(self.adapter.keys, [["2"]])
        self.assertIn("已选第 2 项「No」。", self.sent[-1]["text"])
        self.gm.handle(gev("/type custom answer", mid="om_3"))
        self.assertEqual(self.adapter.keys[-1], ["3"])
        self.assertEqual(self.adapter.typed, ["custom answer"])

    def test_menu_posted_once_per_menu(self):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "───────\n1. Yes\n2. No\n"
        self.gm.tail()
        self.gm.tail()
        self.assertEqual(len([s for s in self.sent if "⏸" in s["text"]]), 1)

    def test_startup_dialog_menu_reaches_group_before_any_transcript(self):
        # Folder-trust dialog: no session file yet, so no transcript and no tail; the menu must still be posted.
        del self.sessions[4242]
        self.adapter.agents[0]["name"] = "beta"
        registry.upsert("beta", "/Volumes/t/proj", "搬迁", path=self.reg)
        self.gm.sync(force=True)
        self.assertIn("w1/beta", self.gm.groups)
        self.assertNotIn("w1/beta", self.gm.tails)
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "Do you trust this folder?\n───────\n❯ No, exit\n  Yes, I trust this folder\n"
        self.gm.tail()
        self.assertTrue(any("⏸ 它在等你选" in s["text"] and "Yes, I trust this folder" in s["text"] for s in self.sent))

    def test_bot_cannot_press_keys_and_is_rate_limited(self):
        self.ready()
        self.gm.handle(gev("2", sender="ou_b2", stype="bot"))
        self.assertEqual(self.adapter.keys, [])
        for i in range(9):
            self.gm.handle(gev(f"task {i}", sender="ou_b2", stype="bot", mid=f"om_b{i}"))
        self.assertEqual(len(self.adapter.prompts), 8)
        self.assertTrue(any(s["user"] == OWNER and "暂停" in s["text"] for s in self.sent))

    def test_clear_follows_new_session_id(self):
        self.ready()
        self.sessions[4242] = {"sessionId": "sid-2", "cwd": self.cwd, "name": "alpha"}
        new = transcript.transcript_path(self.cwd, "sid-2", self.projects)
        new.write_text("")
        self.gm.sync(force=True)
        self.assertEqual(self.gm.groups["w1/alpha"]["session_id"], "sid-2")
        self.assertEqual(self.gm.groups["w1/alpha"]["chat_id"], "oc_1")
        with open(new, "a") as f:
            for e in ({"type": "user", "message": {"content": "hi"}},
                      {"type": "assistant", "message": {"content": [{"type": "text", "text": "after clear"}]}},
                      {"type": "system", "subtype": "turn_duration"}):
                f.write(json.dumps(e) + "\n")
        self.gm.tail()
        self.assertTrue(any("after clear" in s["text"] for s in self.sent))

    def test_missing_session_is_finalized_after_grace(self):
        self.ready()
        self.adapter.agents = []
        self.gm.sync(force=True)
        self.assertFalse(any("找不到这个会话" in s["text"] for s in self.sent))  # quiet for the first 90 s
        self.now[0] += 91
        self.gm.sync(force=True)
        self.assertTrue(any("找不到这个会话" in s["text"] for s in self.sent))
        self.now[0] += 31 * 60
        self.gm.sync(force=True)
        self.assertEqual(self.gm.groups["w1/alpha"]["status"], "closed")
        self.assertIn(("DELETE", "/open-apis/im/v1/chats/oc_1", None, None), self.api_calls)
        dm = [s for s in self.sent if s["user"] == OWNER and "claude --resume sid-1" in s["text"]]
        self.assertEqual(len(dm), 1)
        self.assertIn("已退出", registry.find("alpha", path=self.reg)["doing"])

    def test_a_closed_session_back_again_keeps_its_task_and_gets_a_new_chat(self):
        self.ready()
        posts = lambda: [c for c in self.api_calls if c[:2] == ("POST", "/open-apis/im/v1/chats")]  # noqa: E731
        first = posts()[0][2]["uuid"]
        self.gm.finalize("w1/alpha", "群里 /exit")
        self.assertEqual(registry.find("alpha", path=self.reg)["doing"], "写报告（已退出，群已解散）")
        self.now[0] += 60
        self.gm.sync(force=True)  # the same session id under the same name again (spawn_session.py --resume)
        self.assertEqual(len(posts()), 2)
        self.assertNotEqual(posts()[1][2]["uuid"], first)  # the dissolved chat's creation uuid is not reused
        self.assertEqual(posts()[1][3]["name"], "alpha · 写报告")  # without the exit note
        self.assertEqual(self.gm.groups["w1/alpha"]["status"], "active")

    def test_style_hooks_on_create_and_before_the_group_is_dissolved(self):
        seen = []

        class Style:
            def on_created(s, key, g):
                seen.append(("created", key, g["chat_id"]))

            def on_closing(s, key, g):
                seen.append(("closing", key, len([c for c in self.api_calls if c[0] == "DELETE"])))
        self.gm.style = Style()
        self.ready()
        self.gm.sync(force=True)
        self.assertEqual(seen, [("created", "w1/alpha", "oc_1")])
        self.gm.finalize("w1/alpha", "测试")
        self.assertEqual(seen[1], ("closing", "w1/alpha", 0))  # before the DELETE
        self.assertIn(("DELETE", "/open-apis/im/v1/chats/oc_1", None, None), self.api_calls)

    def test_session_back_within_the_quiet_minute_and_a_half_is_not_announced(self):
        self.ready()
        agents = self.adapter.agents
        self.adapter.agents = []
        self.gm.sync(force=True)
        self.now[0] += 60
        self.adapter.agents = agents  # e.g. moved from tmux to herdr with the same session id
        self.gm.sync(force=True)
        self.now[0] += 120
        self.gm.sync(force=True)
        self.assertFalse(any("找不到这个会话" in s["text"] or "会话回来了" in s["text"] for s in self.sent))
        self.assertEqual(self.gm.groups["w1/alpha"]["status"], "active")
        self.assertIsNone(self.gm.groups["w1/alpha"].get("missing_since"))

    def test_identity_failure_never_types(self):
        registry.upsert("alpha", "/Volumes/t/proj", "x", path=self.reg)
        self.adapter.fail_bind = "claude_foreground_pid_not_unique"
        self.gm.sync(force=True)
        self.assertEqual(self.api_calls, [])
        self.assertEqual(self.adapter.prompts, [])

    def test_ask_and_frontdesk_requests(self):
        import ask
        self.ready()
        ask.submit("beta", "alpha", "看一下日志", asks_dir=self.gm.asks_dir, clock=lambda: self.now[0])
        ask.submit("beta", "alpha", "仅通知", info=True, asks_dir=self.gm.asks_dir, clock=lambda: self.now[0] + 1)
        ask.submit("Lark 前台", "alpha", "新任务", kind="frontdesk", asks_dir=self.gm.asks_dir,
                   clock=lambda: self.now[0] + 2)
        self.gm.asks()
        self.assertEqual(self.adapter.prompts, ["【来自 beta】看一下日志", "新任务"])
        posted = [s["text"] for s in self.sent]
        self.assertIn("⚪ 【来自 beta】看一下日志", posted)  # records: one line each
        self.assertIn("⚪ 【来自 beta】（仅通知）仅通知", posted)
        self.assertIn("⚪ 前台派活：新任务", posted)
        outcomes = sorted(common.read_json(p, {})["outcome"] for p in (self.gm.asks_dir / "done").glob("*.json"))
        self.assertEqual(outcomes, ["delivered", "delivered", "posted"])
        self.write({"type": "user", "message": {"content": "新任务"}},
                   {"type": "assistant", "message": {"content": [{"type": "text", "text": "已开工"}]}},
                   {"type": "system", "subtype": "turn_duration"})
        self.gm.tail()
        self.assertTrue(any(s["text"].startswith("🟢【结果】 ↪ Lark 前台派来：新任务") and s["mention"] is None
                            for s in self.sent))

    def test_frontdesk_task_shows_users_own_words_first(self):
        import ask
        self.ready()
        quote = "把这三个会话也搬到 herdr 里"
        note = "背景：" + "前台查到的细节。" * 60
        ask.submit(ask.FRONTDESK, "alpha", note, kind="frontdesk", quote=quote, asks_dir=self.gm.asks_dir,
                   clock=lambda: self.now[0])
        self.gm.asks()
        post = [s["text"] for s in self.sent if s["text"].startswith("⚪ 前台派活")][0]
        lines = post.split("\n")
        self.assertTrue(lines[0].startswith(f"⚪ 前台派活：「{quote}」 · 背景：前台查到的细节"))
        self.assertLess(len(lines[0]), 120)  # one line; the rest is the collapsed full text (here: plain text)
        self.assertIn(f"用户原话：「{quote}」", post)
        self.assertIn(note, post)
        typed = self.adapter.prompts[-1]
        self.assertTrue(typed.startswith(f"Lark 前台转达用户原话：「{quote}」"))
        self.assertIn(note, typed)
        # the note already quotes the user: not repeated in the terminal, shown once in the group
        self.sent.clear()
        ask.submit(ask.FRONTDESK, "alpha", f"用户原话：「{quote}」 请处理", kind="frontdesk", quote=quote,
                   asks_dir=self.gm.asks_dir, clock=lambda: self.now[0] + 1)
        self.gm.asks()
        self.assertEqual(self.adapter.prompts[-1], f"用户原话：「{quote}」 请处理")
        post = [s["text"] for s in self.sent if s["text"].startswith("⚪ 前台派活")][0]
        self.assertEqual(post.split("\n")[0].count(quote), 1)

    def test_frontdesk_flag_requires_verified_frontdesk_record_not_cwd(self):
        import ask
        import server_frontdesk_exec as fdexec
        with tempfile.TemporaryDirectory() as d, patch.object(ask, "ASKS", Path(d) / "asks"):
            rec_path = Path(d) / "frontdesk.process.json"
            workdir = str(common.setting("WORKDIR"))
            snap = {"pid": os.getpid(), "uid": os.getuid(), "comm": "claude", "process_start": "test:1"}
            rec = fdexec.write_record(os.getpid(), workdir, kind="claude", path=rec_path,
                                      host="test-host", snapshot_fn=lambda pid: snap)
            token = fdexec.record_token(rec)
            fd_info = {"role": "frontdesk", "name": "frontdesk", "cwd": workdir, "pid": os.getpid(),
                       "host": "test-host", "process_start": "test:1", "kind": "claude", "comm": "claude",
                       "record_token": token}
            with patch.object(ask.identity, "FRONTDESK_RECORD", rec_path), \
                    patch.object(ask.identity, "calling_session", return_value=fd_info), \
                    patch.object(ask.identity, "comm_of", lambda pid: "claude"), \
                    patch.object(fdexec, "process_snapshot", lambda pid: snap), \
                    patch("socket.gethostname", return_value="test-host"), \
                    patch("sys.stdout", new_callable=io.StringIO):
                rc = ask.main(["--frontdesk", "--to", "alpha", "--quote", "原话", "--wait", "0", "说明"])
            self.assertEqual(rc, 0)
            req = common.read_json(next((Path(d) / "asks").glob("*.json")), {})
            self.assertEqual((req["kind"], req["from"], req["quote"]), ("frontdesk", ask.FRONTDESK, "原话"))
            # Same WORKDIR from a non-frontdesk session (e.g. background worker) is refused
            with patch.object(ask.identity, "FRONTDESK_RECORD", rec_path), \
                    patch.object(ask.identity, "calling_session",
                                 return_value={"role": "session", "cwd": workdir, "pid": 99999}), \
                    patch("sys.stdout", new_callable=io.StringIO):
                rc = ask.main(["--frontdesk", "--to", "alpha", "--wait", "0", "说明"])
            self.assertEqual(rc, 2)
            # No session even with interactive TTY is refused for --frontdesk
            with patch.object(ask.identity, "FRONTDESK_RECORD", rec_path), \
                    patch.object(ask.identity, "calling_session", return_value=None), \
                    patch.object(sys.stdin, "isatty", return_value=True), \
                    patch("sys.stdout", new_callable=io.StringIO):
                rc = ask.main(["--frontdesk", "--to", "alpha", "--wait", "0", "说明"])
            self.assertEqual(rc, 2)
            self.assertEqual(len(list((Path(d) / "asks").glob("*.json"))), 1)

    def test_blocked_target_is_announced_once_then_delivered(self):
        import ask
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "─────────\n Is this a folder you trust?\n ❯ No, exit\n   Yes, I trust this folder\n"
        ask.submit("Lark 前台", "alpha", "新任务", kind="frontdesk", asks_dir=self.gm.asks_dir, clock=lambda: self.now[0])
        for _ in range(5):
            self.gm.asks()
            self.gm.tail()
        posted = [s["text"] for s in self.sent]
        self.assertEqual(sum(t.startswith("⚪ 前台派活") for t in posted), 1)
        self.assertEqual(sum("⏸ 它在等你选" in t for t in posted), 1)
        self.assertEqual(sum("选完以后这条任务会自动打进去" in t for t in posted), 1)
        self.assertEqual(self.adapter.prompts, [])
        self.adapter.status_value = "idle"
        self.gm.asks()
        self.assertEqual(self.adapter.prompts, ["新任务"])
        self.assertEqual(sum(s["text"].startswith("⚪ 前台派活") for s in self.sent), 1)

    def test_exit_flow(self):
        self.ready()
        self.adapter.status_value = "working"
        self.adapter.pid = 999_999_999  # not a live pid
        self.gm.bindings["w1/alpha"] = Binding("lark", "w1", "w1:p1", "t", "id", "sid-1", 999_999_999)
        self.gm.handle(gev("/exit", at_bot=False))
        self.assertEqual(self.adapter.keys, [["esc"]])
        self.assertEqual(self.adapter.prompts, ["/exit"])
        self.assertEqual(self.gm.groups["w1/alpha"]["status"], "closed")

    def test_exit_is_not_reported_as_a_vanished_session(self):
        self.ready()
        self.adapter.pid = 999_999_999
        self.gm.bindings["w1/alpha"] = Binding("lark", "w1", "w1:p1", "t", "id", "sid-1", 999_999_999)
        prompt = self.adapter.prompt

        def gone_first(b, text):  # the sync thread notices the session is gone before exit() does
            prompt(b, text)
            self.adapter.agents = []
            self.gm.sync(force=True)
            return {}
        self.adapter.prompt = gone_first
        self.gm.handle(gev("/exit", at_bot=False))
        self.assertEqual(self.gm.groups["w1/alpha"]["status"], "closed")
        self.assertFalse(any("找不到这个会话" in s["text"] for s in self.sent))

    def test_history_conversion_for_catch_up(self):
        item = {"message_id": "om_9", "msg_type": "text", "create_time": "1700000000000",
                "body": {"content": json.dumps({"text": "@_user_1 补一下"})},
                "mentions": [{"key": "@_user_1", "id": BOT, "name": "macbot"}],
                "sender": {"id": "ou_c", "sender_type": "user"}}
        ev = groups.history_to_event(item)
        d = rules.decide(ev, owner=OWNER, bot_open_id=BOT, bot_name="macbot", humans_in_group=2)
        self.assertEqual((d.kind, d.text), ("task", "补一下"))

    def test_natural_language_choice_and_unnumbered_menus(self):
        for text in ("2", "选2", "第2项", "选第二项", "第二个", "选择2"):
            self.assertEqual(rules.parse_choice(text), "2", text)
        self.assertIsNone(rules.parse_choice("选第二项然后继续写报告"))
        trust = (" Quick safety check: Is this a project you trust?\n Security guide\n\n ❯ No, exit\n"
                 "   Yes, I trust this folder\n\n Enter to confirm · Esc to cancel\n")
        self.assertEqual(groups.choice_keys(trust, "2"), ["down", "enter"])
        self.assertEqual(groups.choice_keys(trust, "1"), ["enter"])
        self.assertIsNone(groups.choice_keys(trust, "3"))
        numbered = "Allow?\n ❯ 1. Yes\n   2. No\n"
        self.assertEqual(groups.choice_keys(numbered, "2"), ["2"])
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = trust
        self.gm.handle(gev("选第二项", mid="om_c1"))
        self.assertEqual(self.adapter.keys, [["down", "enter"]])

    def test_menu_extraction(self):
        screen = "noise\n───────────────\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        self.assertTrue(groups.menu_from_screen(screen).startswith("───"))


class WorkdocTests(unittest.TestCase):
    XML = ('<title id="t1">alpha · 写报告</title><callout id="c1"><p>出发点</p></callout>'
           '<h2 id="h1">✅ 子任务</h2><checkbox id="k1" done="true">读数据</checkbox>'
           '<checkbox id="k2" done="false">写结论 &lt;草稿&gt;</checkbox>'
           '<h2 id="h2">📊 图表与数据</h2><h3 id="n1">分布</h3><table id="tb1"><tr><td>a</td></tr></table>'
           '<h2 id="h3">💬 用户原话与引用</h2><p id="p3">（暂无）</p><h2 id="h4">📎 资料与附件</h2><p id="p4">x</p>')

    def test_block_parsing_and_sections(self):
        blocks = workdoc.parse_blocks(self.XML)
        self.assertEqual([b["tag"] for b in blocks][:4], ["title", "callout", "h2", "checkbox"])
        tasks = workdoc.tasks_of(blocks)
        self.assertEqual([(t["id"], workdoc.is_done(t)) for t in tasks], [("k1", True), ("k2", False)])
        self.assertEqual(tasks[1]["text"], "写结论 <草稿>")
        sec, heads = workdoc.sections(blocks)
        self.assertEqual(heads["📎 资料与附件"]["id"], "h4")
        self.assertEqual([b["id"] for b in sec["📊 图表与数据"]], ["n1", "tb1"])

    def test_task_done_and_card_refresh(self):
        calls = []

        def fake_lark(args, data=None, timeout=90):
            calls.append((args, data))
            if "+fetch" in args:
                return True, {"data": {"document": {"content": self.XML}}}, ""
            if "+update" in args:
                return True, {"data": {"result": "success"}}, ""
            if "/open-apis/im/v1/messages" in args:
                return True, {"ok": True, "data": {"message_id": "om_card"}}, ""
            return True, {"data": {}}, ""
        with tempfile.TemporaryDirectory() as d, patch.object(workdoc, "STATE_DIR", Path(d)), \
                patch.object(workdoc, "GROUPS", Path(d) / "groups.json"), patch.object(common, "lark", fake_lark):
            workdoc.save_state("alpha", {"doc_id": "doc1", "doc_url": "https://x/docx/doc1", "chat_id": "oc_1",
                                         "title": "写报告"})
            notes = workdoc.cmd_task("alpha", "done", "2")
            upd = [c for c, _ in calls if "+update" in c][0]
            self.assertEqual(upd[upd.index("--block-id") + 1], "k2")
            self.assertIn('done="true"', upd[upd.index("--content") + 1])
            send_args, send_data = [(c, dt) for c, dt in calls if "/open-apis/im/v1/messages" in c][0]
            self.assertNotIn("写报告", " ".join(send_args))
            self.assertEqual(send_data["msg_type"], "interactive")
            card = json.loads(send_data["content"])
            self.assertTrue(card["config"]["update_multi"])
            self.assertEqual(card["header"]["template"], "blue")
            self.assertIn("1/2", json.dumps(card, ensure_ascii=False))
            pin = [c for c, _ in calls if "put_top_notice" in " ".join(c)]
            self.assertEqual(pin[0][1], "POST")
            self.assertEqual(notes, [])
            with self.assertRaises(workdoc.WorkdocError):
                workdoc.cmd_task("alpha", "done", "9")

    def test_failed_write_is_not_reported_as_success(self):
        def fake_lark(args, data=None, timeout=90):
            return True, {"data": {"result": "failed", "warnings": ["x"]}}, ""
        with patch.object(common, "lark", fake_lark):
            with self.assertRaises(workdoc.WorkdocError):
                workdoc.update("doc1", "append", content="<p>x</p>")

    def test_session_name_must_be_callers_own(self):
        with tempfile.TemporaryDirectory() as d, patch.object(workdoc, "GROUPS", Path(d) / "groups.json"):
            workdoc.check_caller("alpha", caller=lambda: {"name": "alpha", "sessionId": "s"}, tty=False)
            with self.assertRaises(workdoc.WorkdocError):
                workdoc.check_caller("beta", caller=lambda: {"name": "alpha", "sessionId": "s"}, tty=False)
            with self.assertRaises(workdoc.WorkdocError):
                workdoc.check_caller("alpha", caller=lambda: None, tty=False)
            workdoc.check_caller("alpha", caller=lambda: None, tty=True)

    def test_tables_from_files_are_escaped(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "t.md"
            p.write_text("| a | b |\n|---|---|\n| <x> | 2 |\n")
            xml = workdoc.table_xml(workdoc.read_table(p))
            self.assertIn("&lt;x&gt;", xml)
            self.assertIn("<th", xml)


class SpawnTests(unittest.TestCase):
    def test_spawn_opens_tab_starts_claude_registers_and_queues_task(self):
        import spawn_session
        calls = []

        def fake_herdr(cfg, *args, timeout=60):
            calls.append(args)
            if args[:2] == ("tab", "create"):
                return {"tab": {"tab_id": "w1:t9"}, "root_pane": {"pane_id": "w1:p9"}}
            return {"type": "agent_started"}
        with tempfile.TemporaryDirectory() as d, patch.object(registry, "PATH", Path(d) / "reg.txt"), \
                patch.object(spawn_session.ask, "ASKS", Path(d) / "asks"), \
                patch.object(spawn_session, "HERE", Path(d)):
            if True:
                out = spawn_session.spawn("写报告", "完整说明", name="s-test", cwd=d,
                                          cfg={"session": "lark", "allowed_workspace_ids": ["w1"],
                                               "spawn_workspace_id": "w1"}, run_herdr=fake_herdr,
                                          quote="帮我写个报告")
            self.assertEqual(out["pane"], "w1:p9")
            self.assertEqual(calls[0][:4], ("tab", "create", "--workspace", "w1"))
            start = calls[1]
            self.assertEqual(start[:6], ("agent", "start", "s-test", "--kind", "claude", "--pane"))
            self.assertIn("-n", start)
            self.assertIn("--dangerously-skip-permissions", start)
            self.assertEqual(start[start.index("--model"):start.index("--model") + 4],
                             ("--model", "claude-opus-5-5", "--effort", "xhigh"))  # config defaults
            self.assertEqual((out["model"], out["effort"]), ("claude-opus-5-5", "xhigh"))
            calls.clear()
            out = spawn_session.spawn("x", "", name="s-test2", cwd=d, model="claude-fable-5-2", effort="medium",
                                      cfg={"session": "lark", "allowed_workspace_ids": ["w1"]}, run_herdr=fake_herdr)
            self.assertIn(("--model", "claude-fable-5-2", "--effort", "medium"),
                          [tuple(calls[1][i:i + 4]) for i in range(len(calls[1]))])
            for bad in (dict(effort="ultra"), dict(model="opus; rm -rf ~")):
                n = len(calls)
                with self.assertRaises(ValueError):
                    spawn_session.spawn("x", "", name="s-test3", cwd=d, run_herdr=fake_herdr,
                                        cfg={"session": "lark", "allowed_workspace_ids": ["w1"]}, **bad)
                self.assertEqual(len(calls), n)  # refused before anything was opened
            self.assertEqual(registry.find("s-test", path=Path(d) / "reg.txt")["doing"], "写报告")
            req = common.read_json(next((Path(d) / "asks").glob("*.json")), {})
            self.assertEqual((req["kind"], req["to"], req["quote"]), ("frontdesk", "s-test", "帮我写个报告"))
            self.assertTrue((Path(d) / "sync.now").exists())
            with self.assertRaises(ValueError):
                spawn_session.spawn("x", "y", name="Bad Name", cfg={"session": "l", "allowed_workspace_ids": ["w1"]},
                                    run_herdr=fake_herdr)


class AdapterResolverTests(unittest.TestCase):
    def test_pid_resolver_supplies_identity_without_hook(self):
        from test_herdr_adapter import FakeHerdr
        from herdr_adapter import HerdrAdapter
        fake = FakeHerdr()
        fake.agent = dict(fake.agent)
        fake.agent.pop("agent_session")
        a = HerdrAdapter("herdr", "lark", ["w7"], run=fake, native_resolver=lambda pid: ("id", f"sid-{pid}"))
        b = a.bind("w7:p3")
        self.assertEqual((b.native_session_kind, b.native_session_value, b.pid), ("id", "sid-1234", 1234))
        no = HerdrAdapter("herdr", "lark", ["w7"], run=fake, native_resolver=lambda pid: None)
        with self.assertRaises(AdapterError) as ctx:
            no.bind("w7:p3")
        self.assertEqual(ctx.exception.code, "native_session_identity_required")

    def test_provisional_pid_identity_until_session_file_exists(self):
        with patch.object(transcript, "session_file", return_value=None):
            self.assertEqual(groups._sid_resolver(77), ("pid", "77"))
        with patch.object(transcript, "session_file", return_value={"sessionId": "s1", "cwd": "/x"}):
            self.assertEqual(groups._sid_resolver(77), ("id", "s1"))

    def test_type_text_requires_human(self):
        from test_herdr_adapter import FakeHerdr
        from herdr_adapter import HerdrAdapter
        a = HerdrAdapter("herdr", "lark", ["w7"], run=FakeHerdr())
        with self.assertRaises(AdapterError):
            a.type_text(a.bind("w7:p3"), "x", human=False)


if __name__ == "__main__":
    unittest.main()
