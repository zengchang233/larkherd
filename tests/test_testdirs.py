"""Test-session folders: made under /tmp/lark-bridge-tests-<uid>/, removed with their transcripts and ~/.claude.json
entry when the test session's group ends; ~/.claude.json is changed only under Claude Code's own lock."""
import io
import json
import os
import re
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
import testdirs  # noqa: E402
import test_layer2 as L2  # noqa: E402  (module import: its TestCase classes are not collected twice)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = os.path.realpath(self.tmp.name)
        self.home = os.path.join(base, "home")
        self.root = os.path.join(base, "tmp", "lark-bridge-tests-%d" % os.getuid())
        os.makedirs(os.path.join(self.home, ".claude", "projects"))
        p = patch.object(ra, "test_root", lambda: self.root)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def config(self, projects):
        data = {"numStartups": 3, "oauthAccount": {"emailAddress": "x"}, "projects": projects, "名字": "保持原样"}
        path = os.path.join(self.home, ".claude.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, indent=2, ensure_ascii=False))
        os.chmod(path, 0o600)
        return path

    def read(self):
        with open(os.path.join(self.home, ".claude.json"), encoding="utf-8") as f:
            return f.read()


class ForgetProjectsTests(Base):
    def test_only_entries_of_folders_that_are_gone(self):
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        kept = os.path.join(self.root, "still-here")
        os.makedirs(kept)
        gone = os.path.join(self.root, "lark-trust-test")
        non_test = os.path.join(self.home, "real-project-gone")
        path = self.config({kept: {"hasTrustDialogAccepted": True}, gone: {"hasTrustDialogAccepted": True},
                            non_test: {"hasTrustDialogAccepted": True}})
        removed, why = ra.forget_projects(self.home, [gone, kept, non_test, "/nowhere/else"])
        self.assertEqual((removed, why), ([gone], None))
        text = self.read()
        data = json.loads(text)
        self.assertEqual(list(data["projects"]), [kept, non_test])  # non-test path is never touched
        self.assertEqual(text, json.dumps(data, indent=2, ensure_ascii=False))  # Claude Code's layout, keys in order
        self.assertEqual(list(data), ["numStartups", "oauthAccount", "projects", "名字"])
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(path + ".lock"))
        self.assertEqual(ra.forget_projects(self.home, [gone]), ([], None))

    def test_waits_for_claude_codes_lock_and_never_breaks_it(self):
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        gone = os.path.join(self.root, "gone")
        path = self.config({gone: {}})
        os.mkdir(path + ".lock")
        now = [0.0]
        sleeps = []
        removed, why = ra.forget_projects(self.home, [gone], wait=1.0, clock=lambda: now[0],
                                          sleep=lambda s: (sleeps.append(s), now.__setitem__(0, now[0] + s)))
        self.assertEqual((removed, why), ([], "config_locked"))
        self.assertTrue(sleeps)
        self.assertTrue(os.path.isdir(path + ".lock"))  # someone else's lock stays
        self.assertIn(gone, json.loads(self.read())["projects"])

    def test_unreadable_config_is_left_alone(self):
        os.makedirs(self.root, mode=0o700, exist_ok=True)
        path = os.path.join(self.home, ".claude.json")
        with open(path, "w") as f:
            f.write("{not json")
        gone = os.path.join(self.root, "x")
        self.assertEqual(ra.forget_projects(self.home, [gone])[1], "config_unreadable:JSONDecodeError")
        with open(path) as f:
            self.assertEqual(f.read(), "{not json")
        self.assertFalse(os.path.exists(path + ".lock"))


class CleanupTests(Base):
    def test_made_in_the_test_root_and_removed_with_everything_it_left(self):
        path = ra.make_test_dir("lark file test")
        self.assertEqual(os.path.dirname(path), self.root)
        self.assertEqual(os.stat(self.root).st_mode & 0o777, 0o700)
        self.assertNotEqual(ra.make_test_dir("lark file test"), path)
        with open(os.path.join(path, "notes.md"), "w") as f:
            f.write("x")
        logs = os.path.join(self.home, ".claude", "projects", re.sub(r"[^A-Za-z0-9]", "-", path))
        os.makedirs(logs)
        self.config({path: {"hasTrustDialogAccepted": True}})
        res = ra.cleanup_test_dir(self.home, path)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["forgot"], [path])
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(logs))
        self.assertEqual(json.loads(self.read())["projects"], {})

    def test_anything_outside_the_test_root_is_refused(self):
        outside = os.path.join(self.home, "lark-trust-test")
        os.makedirs(outside)
        os.makedirs(self.root, mode=0o700)
        link = os.path.join(self.root, "sneaky")
        os.symlink(outside, link)
        nested = os.path.join(self.root, "a", "b")
        os.makedirs(nested)
        for bad in (outside, self.home, self.root, link, nested, "", self.root + "/../x"):
            self.assertEqual(ra.cleanup_test_dir(self.home, bad)["reason"], "not_a_test_dir", bad)
        self.assertTrue(os.path.isdir(outside))
        self.assertTrue(os.path.isdir(nested))

    def test_remote_shape_check(self):
        self.assertTrue(testdirs.is_test_path("/tmp/lark-bridge-tests-10010/lark-test", remote_host=True))
        for bad in ("/hm/someone/lark-test", "/tmp/lark-bridge-tests-10010", "/tmp/lark-bridge-tests-x/a",
                    "/tmp/lark-bridge-tests-1/a/b", "/tmp/lark-bridge-tests-1/.."):
            self.assertFalse(testdirs.is_test_path(bad, remote_host=True), bad)

    def test_one_shot_reads_the_agents_result(self):
        class Res:
            returncode, stderr = 0, b""
            stdout = b'{"ev": "hello", "version": 13}\n{"ev": "result", "ok": true, "path": "/tmp/lark-bridge-tests-1/x"}\n'
        sent = []

        def run(cmd, input=None, capture_output=True, timeout=None, start_new_session=False):
            self.assertTrue(start_new_session)
            sent.append(input)
            return Res()
        with patch.object(testdirs.remote, "hosts", lambda: {"ext2": "ext2-ssh"}):
            self.assertEqual(testdirs.make("x", host="ext2", run=run), {"ok": True, "path": "/tmp/lark-bridge-tests-1/x"})
        self.assertIn(b'"mode": "make_test"', sent[0])


class HerdrTabTests(unittest.TestCase):
    def test_closes_only_a_plain_shell_in_a_test_folder_waiting_for_the_agent_to_go(self):
        test_cwd = os.path.join(ra.test_root(), "t")
        states = [{"agent": "claude"}, {"agent": None}]
        calls = []

        def herdr(cfg, *args):
            calls.append(args)
            if args[:2] == ("pane", "list"):
                st = states.pop(0) if len(states) > 1 else states[0]
                return {"panes": [dict(pane_id="w1:pB", tab_id="w1:tB", cwd=test_cwd, **st),
                                  {"pane_id": "w1:p3", "tab_id": "w1:t3", "cwd": "/Volumes/t/proj", "agent": None}]}
            return {"type": "ok"}
        self.assertTrue(testdirs.close_herdr_tab("w1:pB", herdr=herdr, cfg={}, sleep=lambda s: None))
        self.assertEqual(calls[-1], ("tab", "close", "w1:tB"))
        calls.clear()
        self.assertFalse(testdirs.close_herdr_tab("w1:p3", herdr=herdr, cfg={}, sleep=lambda s: None))
        self.assertNotIn(("tab", "close", "w1:t3"), calls)
        states[:] = [{"agent": "claude"}]
        self.assertFalse(testdirs.close_herdr_tab("w1:pB", herdr=herdr, cfg={}, tries=2, sleep=lambda s: None))


class ScratchHerdrTests(unittest.TestCase):
    """testdirs.py herdr <name> -- ...: herdr only ever runs against a scratch session. Every runner is a fake and
    every executable path is a missing one, so no real herdr can start or stop here."""
    PANE_ENV = {"PATH": "/bin", "HOME": "/h", "HERDR_SOCKET_PATH": "/live/herdr.sock", "HERDR_PANE_ID": "w1:p3",
                "HERDR_SESSION": "live1", "HERDR_WORKSPACE_ID": "w1", "HERDR_ENV": "1"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = Path(self.tmp.name) / "herdr.local.json"
        self.cfg.write_text(json.dumps({"executable": "/nonexistent/herdr-offline-test", "session": "live1",
                                        "allowed_workspace_ids": ["w1"]}))
        self.calls = []
        p = patch.object(testdirs, "HERDR_FALLBACK", Path("/nonexistent/fallback-herdr"))
        p.start()
        self.addCleanup(p.stop)

    def fake(self, argv, env=None, **kw):
        self.calls.append((argv, env))
        return type("R", (), {"returncode": 0})()

    def herdr(self, name, args, cfg=None):
        err = io.StringIO()
        code = testdirs.run_herdr(name, args, run=self.fake, environ=self.PANE_ENV, cfg_path=cfg or self.cfg, err=err)
        return code, err.getvalue()

    def test_runs_with_no_inherited_herdr_variables_and_the_scratch_session(self):
        self.assertEqual(self.herdr("scratch1", ["server", "stop"]), (0, ""))
        (argv, env), = self.calls
        self.assertEqual(argv, ["/nonexistent/herdr-offline-test", "server", "stop"])
        self.assertEqual({k: v for k, v in env.items() if k.startswith("HERDR_")}, {"HERDR_SESSION": "scratch1"})
        self.assertEqual((env["PATH"], env["HOME"]), ("/bin", "/h"))

    def test_the_live_session_and_bad_names_are_refused_without_running_herdr(self):
        for name in ("live1", "LIVE1", "", "  ", "default", "../live1", "x/../live1", "-x", ".hidden", "a b"):
            code, err = self.herdr(name, ["server", "stop"])
            self.assertEqual(code, 2, name)
            self.assertIn("拒绝", err)
            self.assertIn("Refused", err)
        self.assertEqual(self.calls, [])

    def test_flags_that_pick_another_session_or_machine_are_refused(self):
        for args in (["--session", "live1", "server", "stop"], ["--session=live1", "server", "stop"],
                     ["--remote", "host-b", "server", "stop"], ["--machine=host-b", "server", "stop"]):
            code, err = self.herdr("scratch1", args)
            self.assertEqual(code, 2, args)
            self.assertIn("Refused", err)
        self.assertEqual(self.calls, [])

    def test_without_a_valid_config_lark_is_refused_and_the_default_executable_runs(self):
        missing = Path(self.tmp.name) / "nope.json"
        self.assertEqual(self.herdr("lark", ["server", "stop"], cfg=missing)[0], 2)
        self.assertEqual(self.herdr("Lark", ["server", "stop"], cfg=missing)[0], 2)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.herdr("scratch1", ["server"], cfg=missing)[0], 0)
        self.assertEqual(self.calls[-1][0], ["/nonexistent/fallback-herdr", "server"])
        incomplete = Path(self.tmp.name) / "incomplete.json"
        incomplete.write_text(json.dumps({"session": "other"}))  # autostart would still start herdr with it
        for name in ("other", "lark"):
            self.assertEqual(self.herdr(name, ["server", "stop"], cfg=incomplete)[0], 2, name)
        invalid = Path(self.tmp.name) / "invalid.json"
        invalid.write_text("{not json")
        self.assertEqual(self.herdr("lark", ["server", "stop"], cfg=invalid)[0], 2)
        self.assertEqual(len(self.calls), 1)

    def test_command_line(self):
        import herdr_config
        with patch.object(herdr_config, "PATH", self.cfg), patch.object(testdirs.subprocess, "run", self.fake), \
                patch.dict(os.environ, {"HERDR_SOCKET_PATH": "/live/herdr.sock", "HERDR_PANE_ID": "w1:p3"}), \
                patch("sys.stderr", io.StringIO()):
            self.assertEqual(testdirs.main(["herdr", "scratch1", "--", "server", "stop"]), 0)
            self.assertEqual(testdirs.main(["herdr", "scratch2", "agent", "list"]), 0)
            for argv in (["herdr", "live1", "--", "server", "stop"], ["herdr", "--", "server", "stop"], ["herdr"]):
                self.assertEqual(testdirs.main(argv), 2, argv)
        self.assertEqual([c[0][1:] for c in self.calls], [["server", "stop"], ["agent", "list"]])
        self.assertEqual([c[1]["HERDR_SESSION"] for c in self.calls], ["scratch1", "scratch2"])
        for _, env in self.calls:
            self.assertNotIn("HERDR_SOCKET_PATH", env)
            self.assertNotIn("HERDR_PANE_ID", env)


class FinalizeTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def prep(self, cwd, remote=False):
        self.ready()
        g = self.gm.groups["w1/alpha"]
        g["cwd"], g["pane_id"] = cwd, "w1:p9"
        if remote:
            g.update(remote=True, workspace_id="ext2")
        self.cleaned, self.closed = [], []
        self.gm.cleanup_test = lambda path, host=None: self.cleaned.append((path, host)) or {"ok": True}
        self.gm.close_tab = self.closed.append
        self.gm.background = lambda fn: fn()

    def dm(self):
        return [s["text"] for s in self.sent if s["user"]]

    def test_test_session_folder_goes_away_when_its_group_ends(self):
        root = ra.test_root()
        self.prep(os.path.join(root, "lark-trust-test"))
        self.gm.finalize("w1/alpha", "群里 /exit")
        self.assertEqual(self.cleaned, [(os.path.join(root, "lark-trust-test"), None)])
        self.assertEqual(self.closed, ["w1:p9"])
        self.assertTrue(any("测试目录" in t and "自动清理" in t and "--resume" not in t for t in self.dm()))

    def test_remote_test_folder_is_cleaned_on_its_host(self):
        self.prep("/tmp/lark-bridge-tests-10010/lark-test", remote=True)
        self.gm.finalize("w1/alpha", "群里 /exit")
        self.assertEqual(self.cleaned, [("/tmp/lark-bridge-tests-10010/lark-test", "ext2")])
        self.assertEqual(self.closed, [])

    def test_ordinary_sessions_are_never_touched(self):
        self.prep("/Volumes/t/proj")
        self.gm.finalize("w1/alpha", "群里 /exit")
        self.assertEqual((self.cleaned, self.closed), ([], []))
        self.assertTrue(any("--resume" in t for t in self.dm()))

    def test_failed_cleanup_is_said(self):
        self.prep(os.path.join(ra.test_root(), "x"))
        self.gm.cleanup_test = lambda path, host=None: {"ok": False, "reason": "config_locked"}
        self.gm.finalize("w1/alpha", "群里 /exit")
        self.assertTrue(any("没能自动清理（config_locked）" in t for t in self.dm()))


if __name__ == "__main__":
    unittest.main()
