"""Remote plan step 1: the read-only agent (remote_agent.py) and its local driver (remote.py)."""
import base64
import hashlib
import io
import json
import os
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

import attachments  # noqa: E402
import common  # noqa: E402
import remote  # noqa: E402
import remote_agent as ra  # noqa: E402
import transcript  # noqa: E402


def turns(entries):
    tracker, out = transcript.TurnTracker(), []
    for e in entries:
        t = tracker.feed(e)
        if t:
            out.append((t.prompt, t.origin, t.reply, t.error, tuple(t.prompts)))
    return out


SAMPLE = [
    {"type": "user", "timestamp": "2026-11-23T01:00:00.000Z", "turnOrigin": "human",
     "message": {"role": "user", "content": "看一下日志"}},
    {"type": "assistant", "timestamp": "2026-11-23T01:00:01.000Z", "message": {"model": "m", "content": [
        {"type": "thinking", "thinking": "secret thoughts"},
        {"type": "text", "text": "我先看看。"},
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat ~/.env HF_TOKEN"}}]}},
    {"type": "user", "timestamp": "2026-11-23T01:00:02.000Z", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": "HF_TOKEN=hf_abcdefghijklmnopqrstuvwxyz0123456789"}]}},
    {"type": "assistant", "isSidechain": True, "message": {"content": [{"type": "text", "text": "子代理的话"}]}},
    {"type": "user", "isMeta": True, "message": {"content": "<meta>"}},
    {"type": "queue-operation", "operation": "enqueue", "timestamp": "2026-11-23T01:00:03.000Z",
     "content": "排队的那句话"},
    {"type": "queue-operation", "operation": "dequeue", "timestamp": "2026-11-23T01:00:03.500Z"},
    {"type": "attachment", "attachment": {"big": "x" * 1000}},
    {"type": "assistant", "timestamp": "2026-11-23T01:00:04.000Z", "message": {"model": "m", "content": [
        {"type": "text", "text": "日志里没有错误。"}]}},
    {"type": "system", "subtype": "stop_hook_summary"},
    {"type": "system", "subtype": "turn_duration", "timestamp": "2026-11-23T01:00:05.000Z"},
    {"type": "assistant", "message": {"model": "<synthetic>", "content": [{"type": "text", "text": "No response"}]}},
    {"type": "user", "turnOrigin": "task_notification", "message": {"content": [{"type": "text", "text": "通知"}]}},
    {"type": "assistant", "isApiErrorMessage": True, "message": {"model": "<synthetic>", "content": [
        {"type": "text", "text": "API Error: ECONNRESET"}]}},
]


_PINNED = []


def setUpModule():
    """These tests are about the Mac side owning the remote hosts' groups (clusters.json groups_by: mac), whatever
    clusters.json says."""
    import config
    p = patch.object(config, "REMOTE_GROUPS", ["ext1", "ext2"], create=True)
    p.start()
    _PINNED.append(p)


def tearDownModule():
    while _PINNED:
        _PINNED.pop().stop()


class ProjectionTests(unittest.TestCase):
    def test_turns_and_delivery_match_raw_transcript(self):
        projected = [p for p in (ra.project(e) for e in SAMPLE) if p is not None]
        self.assertEqual(turns(SAMPLE), turns(projected))
        self.assertEqual(len(turns(SAMPLE)), 2)
        for probe in ("看一下日志", "排队的那句话", "通知", "不存在的话"):
            self.assertEqual(transcript.delivered(SAMPLE, probe), transcript.delivered(projected, probe), probe)
        self.assertEqual([transcript.entry_time(e) for e in SAMPLE if ra.project(e)],
                         [transcript.entry_time(e) for e in projected])

    def test_tool_input_output_and_thinking_never_leave_the_host(self):
        blob = json.dumps([ra.project(e) for e in SAMPLE], ensure_ascii=False)
        for secret in ("cat ~/.env", "hf_abcdefghijklmnopqrstuvwxyz0123456789", "secret thoughts", "x" * 100):
            self.assertNotIn(secret, blob)

    def test_long_text_is_capped(self):
        p = ra.project({"type": "assistant", "message": {"content": [{"type": "text", "text": "a" * 50000}]}})
        self.assertLess(len(p["message"]["content"][0]["text"]), ra.TEXT_CAP + 10)


class RedactTests(unittest.TestCase):
    def test_agent_redaction_covers_the_local_one_and_remote_formats(self):
        samples = ["key sk-abcdefghijklmnopqrstuvwxyz", "AKIAABCDEFGHIJKLMNOP", "ghp_" + "a" * 36,
                   "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----", "token=abcdefgh123"]
        for s in samples:
            self.assertNotEqual(common.redact(s), s)
            self.assertIn("[已隐藏]", ra.redact(s), s)
        for s, kept in (("export HF_TOKEN=abcdefgh12345", "export HF_TOKEN="),
                        ("AWS_SECRET_ACCESS_KEY: wJalrXUtnFEMIK7MDENG", "AWS_SECRET_ACCESS_KEY: "),
                        ("WANDB_API_KEY=0123456789abcdef", "WANDB_API_KEY="),
                        ("hf_" + "B" * 34, "")):
            out = ra.redact(s)
            self.assertIn("[已隐藏]", out, s)
            self.assertTrue(out.startswith(kept), out)

    def test_terminal_control_sequences_are_removed(self):
        self.assertEqual(ra.redact("\x1b[31mred\x1b[0m \x1b]0;title\x07ok"), "red ok")


class FileTailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "s.jsonl")
        with open(self.path, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "old history"}}) + "\n")

    def tearDown(self):
        self.tmp.cleanup()

    def append(self, raw):
        with open(self.path, "a") as f:
            f.write(raw)

    def test_attach_at_end_then_read_only_new_complete_lines(self):
        t = ra.FileTail(self.path)
        first = t.read()
        self.assertEqual(first[0]["items"], [])
        self.assertTrue(first[0]["attached"])
        self.append(json.dumps({"type": "user", "message": {"content": "new"}}) + "\n" + '{"type": "assi')
        ev = t.read()
        self.assertEqual([i["message"]["content"] for i in ev[0]["items"]], ["new"])
        self.assertEqual(t.read(), [])  # half line: wait
        self.append('stant", "message": {"content": []}}\n')
        self.assertEqual(t.read()[0]["items"][0]["type"], "assistant")

    def test_transcript_created_after_attach_is_read_from_the_start(self):
        path = os.path.join(self.tmp.name, "new.jsonl")
        t = ra.FileTail(path)
        ev = t.read()
        self.assertEqual((ev[0]["attached"], ev[0]["end"], ev[0]["fgen"]), (True, 0, None))
        self.assertEqual(t.read(), [])
        with open(path, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "第一句"}}) + "\n")
        ev = t.read()
        self.assertEqual(ev[0]["items"][0]["message"]["content"], "第一句")
        self.assertIsNotNone(ev[0]["fgen"])
        # the local side resends offset 0 without a generation after a reconnect: same result
        again = ra.FileTail(path, None, 0).read()
        self.assertEqual(again[0]["items"][0]["message"]["content"], "第一句")

    def test_small_transcript_is_read_from_the_start_but_only_after_the_floor(self):
        with open(self.path, "a") as f:
            f.write(json.dumps({"type": "user", "timestamp": "2026-11-23T11:00:00.000Z",
                                "message": {"content": "建群之前"}}) + "\n")
            f.write(json.dumps({"type": "user", "timestamp": "2026-11-23T11:21:05.000Z",
                                "message": {"content": "建群之后"}}) + "\n")
        since = 1795432860  # 2026-11-23T11:21:00Z
        t = ra.FileTail(self.path, since=since)
        self.assertEqual(t.read()[0]["start"], 0)
        items = t.read()[0]["items"]
        self.assertEqual([i["message"]["content"] for i in items], ["建群之后"])
        big = ra.FileTail(self.path, since=since)
        with patch.object(ra.FileTail, "SMALL", 10):
            self.assertEqual(big.read()[0]["start"], os.path.getsize(self.path))

    def test_resume_from_offset_reports_cursor_even_without_items(self):
        size = os.path.getsize(self.path)
        fgen, _ = ra.FileTail.generation(self.path)
        self.append(json.dumps({"type": "attachment"}) + "\n")
        ev = ra.FileTail(self.path, fgen, size).read()
        self.assertEqual((ev[0]["start"], ev[0]["end"], ev[0]["items"]), (size, os.path.getsize(self.path), []))

    def test_replaced_and_truncated_files_reset_without_replay(self):
        t = ra.FileTail(self.path)
        t.read()
        os.replace(self._other(), self.path)
        ev = t.read()
        self.assertEqual((ev[0]["ev"], ev[0]["reason"]), ("reset", "replaced"))
        with open(self.path, "w") as f:
            f.write("")
        t2_ev = t.read()
        self.assertEqual(t2_ev[0]["ev"], "reset")

    def _other(self):
        other = os.path.join(self.tmp.name, "other.jsonl")
        with open(other, "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "a different file " * 20}}) + "\n" * 3)
        return other

    def test_line_longer_than_the_window_is_skipped_not_stuck(self):
        t = ra.FileTail(self.path)
        t.read()
        self.append(json.dumps({"type": "user", "message": {"content": "z" * 5000}}) + "\n")
        self.append(json.dumps({"type": "user", "message": {"content": "after"}}) + "\n")
        ev = t.read(limit=1024)
        self.assertEqual(ev[0]["ev"], "skipped")
        ev = t.read(limit=1024)
        self.assertEqual(ev[0]["items"][0]["message"]["content"], "after")


class FakeProc:
    """A /proc tree in a temp dir: stat lines, environ, owned by the test user."""

    def __init__(self, root):
        self.root = root
        os.makedirs(os.path.join(root, "self", "ns"), exist_ok=True)

    def add(self, pid, comm, ppid, pgrp=None, tpgid=None, tty_nr=0, starttime=1000, environ=b""):
        d = os.path.join(self.root, str(pid))
        os.makedirs(d, exist_ok=True)
        pgrp = pid if pgrp is None else pgrp
        tpgid = pgrp if tpgid is None else tpgid
        fields = ["S", ppid, pgrp, pgrp, tty_nr, tpgid] + [0] * 13 + [starttime] + [0] * 10
        with open(os.path.join(d, "stat"), "w") as f:
            f.write("%d (%s) %s\n" % (pid, comm, " ".join(str(x) for x in fields)))
        with open(os.path.join(d, "environ"), "wb") as f:
            f.write(environ)


DOMAIN = "linux:abc:pid:[4026531836]"
PTS3 = (136 << 8) | 3


class DiscoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = self.tmp.name
        self.proc = os.path.join(root, "proc")
        self.fp = FakeProc(self.proc)
        self.sessions = os.path.join(root, "sessions")
        os.makedirs(self.sessions)
        self.uid = os.getuid()
        sock = ("TMUX=/tmp/tmux-%d/default,123,0\0HOME=/home/x\0SECRET=nope\0" % self.uid).encode()
        self.fp.add(100, "zsh", 1, tty_nr=PTS3, tpgid=200)          # pane shell
        self.fp.add(200, "claude", 100, tty_nr=PTS3, starttime=5555, environ=sock)
        self.panes = {"%0": {"pane_pid": 100, "session": "work", "window": "@0", "tty": "/dev/pts/3",
                             "in_mode": False}}
        self.rdev = lambda path: os.makedev(136, 3) if path == "/dev/pts/3" else os.makedev(136, 9)

    def tearDown(self):
        self.tmp.cleanup()

    def session(self, pid, **over):
        info = {"pid": pid, "sessionId": f"sid-{pid}", "cwd": "/hm/x/p", "name": f"n{pid}", "kind": "interactive",
                "entrypoint": "cli", "pidDomain": DOMAIN, "procStart": 5555, "tmux": "work:@0.%0"}
        info.update(over)
        with open(os.path.join(self.sessions, f"{pid}.json"), "w") as f:
            json.dump(info, f)
        with open(os.path.join(self.sessions, f"{pid}.abc.key"), "w") as f:
            f.write("KEY-MATERIAL")

    def discover(self):
        return ra.discover(self.sessions, DOMAIN, self.uid, self.panes, self.proc, rdev=self.rdev)

    def test_eligible_session_in_foreground_of_its_pane(self):
        self.session(200)
        ok, bad = self.discover()
        self.assertEqual([r["name"] for r in ok], ["n200"])
        self.assertEqual(bad, [])
        self.assertTrue(ok[0]["foreground"])
        self.assertNotIn("KEY-MATERIAL", json.dumps(ok))
        self.assertNotIn("SECRET", json.dumps(ok))

    def test_other_host_on_the_shared_home_is_ignored(self):
        self.session(200, pidDomain="linux:otherhost:pid:[4026531836]")
        self.assertEqual(self.discover(), ([], []))

    def test_reasons(self):
        cases = {
            "process_gone": dict(pid=999),
            "procstart_mismatch": dict(procStart=1),
            "not_interactive": dict(kind="print"),
            "pane_not_found": dict(tmux="work:@0.%7"),
            "pane_moved": dict(tmux="other:@3.%0"),
        }
        for reason, over in cases.items():
            for name in os.listdir(self.sessions):
                os.remove(os.path.join(self.sessions, name))
            self.session(over.pop("pid", 200), **over)
            ok, bad = self.discover()
            self.assertEqual(ok, [], reason)
            self.assertIn(reason, bad[0]["reasons"], reason)

    def test_bare_ssh_session_gets_a_group_but_no_pane(self):
        # A session started straight in an ssh window (no tmux, no herdr) is listed as "bare": the bridge
        # reads its transcript and warns in its group, but has no pane to ever type into
        self.session(200, tmux=None)
        ok, bad = self.discover()
        self.assertEqual(bad, [])
        self.assertEqual((ok[0]["bare"], ok[0]["pane"], ok[0]["reasons"]), (True, None, []))

    def test_not_in_tmux_but_under_a_multiplexer_is_not_bare(self):
        self.fp.add(90, "tmux: server", 1)
        self.fp.add(100, "zsh", 90, tty_nr=PTS3, tpgid=200)
        self.session(200, tmux=None)
        ok, bad = self.discover()
        self.assertEqual(ok, [])
        self.assertIn("not_in_tmux", bad[0]["reasons"])

    def test_suspended_claude_is_not_foreground(self):
        self.fp.add(200, "claude", 100, tty_nr=PTS3, tpgid=100, starttime=5555)  # shell has the terminal again
        self.session(200)
        ok, bad = self.discover()
        self.assertIn("not_foreground", bad[0]["reasons"])

    def test_wrong_tty_and_other_tmux_socket(self):
        self.fp.add(200, "claude", 100, tty_nr=(136 << 8) | 9, starttime=5555, environ=b"TMUX=/tmp/other.sock,1,0\0")
        self.session(200)
        ok, bad = self.discover()
        self.assertIn("tty_mismatch", bad[0]["reasons"])
        self.assertIn("non_default_tmux_socket", bad[0]["reasons"])

    def test_orphan_claude_without_session_file(self):
        self.fp.add(300, "claude", 100, tty_nr=PTS3)
        self.fp.add(301, "claude", 200, tty_nr=PTS3)  # child of a claude: not a session of its own
        self.session(200)
        ok, _ = self.discover()
        found = ra.orphans(ok, self.panes, self.uid, self.proc)
        self.assertEqual([o["pid"] for o in found], [300])


class AgentLoopTests(unittest.TestCase):
    def test_exits_when_the_local_side_stops_pinging(self):
        with tempfile.TemporaryDirectory() as home, patch.object(ra, "LEASE", 0.3), \
                patch.object(ra, "SCAN_EVERY", 0.05), patch.object(ra, "HEARTBEAT_EVERY", 0.1):
            out = io.StringIO()
            agent = ra.Agent(out=out, home=home, proc=home, run=lambda *a, **k: subprocess.CompletedProcess(a, 1))
            agent.domain = DOMAIN
            r, w = os.pipe()
            reader = os.fdopen(r, "rb")
            t = threading.Thread(target=agent.watch, args=(reader,), daemon=True)
            t.start()
            t.join(5)
            self.assertFalse(t.is_alive())
            os.close(w)
            reader.close()
            events = [json.loads(line)["ev"] for line in out.getvalue().splitlines()]
            self.assertIn("hb", events)
            self.assertEqual(events[-1], "bye")

    def test_tail_only_inside_claude_projects(self):
        with tempfile.TemporaryDirectory() as home:
            out = io.StringIO()
            agent = ra.Agent(out=out, home=home, proc=home)
            agent.handle(json.dumps({"op": "tail", "sid": "abc", "path": "/etc/passwd"}))
            agent.handle(json.dumps({"op": "tail", "sid": "abc", "path": home + "/.claude/projects/../../x/abc.jsonl"}))
            self.assertEqual(agent.tails, {})
            ok = os.path.join(home, ".claude", "projects", "-p", "abc.jsonl")
            agent.handle(json.dumps({"op": "tail", "sid": "abc", "path": ok}))
            self.assertIn("abc", agent.tails)


class DriverTests(unittest.TestCase):
    def test_bootstrap_runs_the_real_agent_and_rejects_a_tampered_script(self):
        cmd = [sys.executable, "-u", "-c", remote.BOOT]
        hello = (json.dumps({"op": "hello", "mode": "probe"}) + "\n").encode()
        res = subprocess.run(cmd, input=remote.payload() + hello, capture_output=True, timeout=30)
        events = [json.loads(line) for line in res.stdout.decode().splitlines()]
        self.assertEqual(events[0]["ev"], "hello")
        self.assertEqual(events[0]["version"], ra.VERSION)
        good = remote.payload()
        bad = good[:-5] + bytes([good[-5] ^ 1]) + good[-4:]  # one flipped bit in the compressed agent
        res = subprocess.run(cmd, input=bad + hello, capture_output=True, timeout=30)
        self.assertEqual(res.returncode, 3)
        self.assertIn(b"bad_bootstrap", res.stdout)

    def test_remote_command_line_is_constant_and_uses_managed_target(self):
        cmd = remote.command("ext1-ssh")
        self.assertEqual(cmd[:5], ["ssh", "-o", "BatchMode=yes", "ext1-ssh", "--"])
        for forbidden in ("-A", "-R", "-J", "-O", "ControlPath"):
            self.assertNotIn(forbidden, cmd)
        self.assertEqual(cmd, remote.command("ext1-ssh"))

    def test_classify_gate_refusals(self):
        cases = {
            "gatectl: renewal required: run gatectl renew": "renew_required",
            "gatectl: approval required: https://x code ABCD": "approval_required",
            "gatectl: rm -rf / confirmation required; see request 12": "confirmation_required",
            "gatectl: signed out": "signed_out",
            "gatectl: account blocked": "blocked",
            "gatectl: access denied on x; request access in the portal": "no_access",
            "gatectl: client outdated: update the client": "client_outdated",
            "gatectl: something new": "refused",
        }
        for line, kind in cases.items():
            self.assertEqual(remote.classify(126, "noise\n" + line)[0], kind, line)
        self.assertEqual(remote.classify(255, "Connection closed by remote host")[0], None)
        self.assertEqual(remote.classify(0, "")[0], None)

    def test_link_counts_output_and_stops_on_refusal(self):
        class FakeProcess:
            def __init__(self, *a, **k):
                self.stdin = io.BytesIO()
                self.stdout = io.BytesIO(b'{"ev":"hello","version":1}\n{"ev":"hb","seq":1}\n')
                self.stderr = io.BytesIO(b"gatectl: renewal required: run gatectl renew\n")
                self.returncode = 126

            def wait(self):
                return self.returncode

            def poll(self):
                return self.returncode

            def kill(self):
                pass

        def make(whoami, waits, kind_line=b"gatectl: renewal required: run gatectl renew\n", clock=None):
            seen, logs, calls = [], [], []

            class P(FakeProcess):
                def __init__(self, *a, **k):
                    super().__init__()
                    self.stderr = io.BytesIO(kind_line)

            def wait(seconds):
                calls.append(seconds)
                if len(calls) >= waits:
                    link.stop.set()
            link = remote.HostLink("ext1", "ext1-ssh", lambda lb, ev: seen.append(ev["ev"]),
                                   logs.append, popen=P, whoami=whoami, wait=wait, clock=clock or time.monotonic)
            link.run()
            return link, seen, logs

        # refused, then the person approves (auth_time moves): one more connection
        answers = iter(["2026-11-17T12:13", "2026-11-17T12:13", "2026-11-24T12:20"])
        link, seen, logs = make(lambda: next(answers, "2026-11-24T12:20"), waits=3)
        self.assertEqual(seen[:3], ["hello", "hb", "refused"])
        self.assertEqual(link.stats["connects"], 2)
        self.assertEqual(link.stats["lines"], 4)
        self.assertEqual(link.stats["state"], "refused:renew_required")
        self.assertTrue(any("approval renewed" in m for m in logs))
        # a new approval is needed: never retried while nothing changes
        link, seen, _ = make(lambda: "2026-11-17T12:13", waits=6,
                             kind_line=b"gatectl: approval required: https://x code ABC\n")
        self.assertEqual(link.stats["connects"], 1)
        # renewal required with no change: tried again only after 30 minutes
        now = [0.0]

        def clock():
            now[0] += 400
            return now[0]
        link, seen, _ = make(lambda: "2026-11-17T12:13", waits=6, clock=clock)
        self.assertEqual(link.stats["connects"], 2)


if __name__ == "__main__":
    unittest.main()


# ====================================================================== step 2: output-only groups
import groups  # noqa: E402
import registry  # noqa: E402
import remote_backend as rb  # noqa: E402
from herdr_adapter import AdapterError  # noqa: E402

IDLE_SCREEN = ("  之前的回复\n" + "─" * 40 + " lark-test ─\n❯ \n" + "─" * 50 + "\n  📁 lark-test | 🤖 O5.5\n"
               "  ⏵⏵ bypass permissions on (shift+tab to cycle)\n")
WORKING_SCREEN = "✻ Thinking… (12s · esc to interrupt)\n" + IDLE_SCREEN
MENU_SCREEN = (" Bash command\n   echo hi\n Do you want to proceed?\n ❯ 1. Yes\n   2. Yes, and don't ask again\n"
               "   3. No, and tell Claude what to do differently (esc)\n")
TRUST_SCREEN = (" Accessing workspace:\n /hm/x/lark-test\n Quick safety check: Is this a project you created or one "
                "you trust?\n ❯ Yes, I trust this folder\n   No, exit\n Enter to confirm · Esc to cancel\n")


class ScreenTests(unittest.TestCase):
    def test_classify(self):
        self.assertEqual(ra.classify_screen(IDLE_SCREEN), ("idle", ""))
        self.assertEqual(ra.classify_screen(WORKING_SCREEN)[0], "working")
        self.assertEqual(ra.classify_screen(MENU_SCREEN)[0], "blocked")
        self.assertEqual(ra.classify_screen(TRUST_SCREEN)[0], "blocked")
        self.assertEqual(ra.classify_screen(IDLE_SCREEN.replace("❯ \n", "❯ 开服\n")), ("idle", "开服"))
        self.assertEqual(ra.classify_screen("loading...\n")[0], "unknown")

    def test_state_events_carry_the_screen_only_on_a_menu_and_only_when_it_changes(self):
        out = io.StringIO()
        screens = iter([IDLE_SCREEN, IDLE_SCREEN, MENU_SCREEN + "AKIAABCDEFGHIJKLMNOP\n", IDLE_SCREEN])
        agent = ra.Agent(out=out, home="/nonexistent", proc="/nonexistent",
                         run=lambda args, **k: subprocess.CompletedProcess(args, 0, next(screens), ""))
        agent.panes_by_sid = {"sid-1": ("%3", False)}
        for _ in range(4):
            agent.screen_state("sid-1")
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([e["status"] for e in events], ["idle", "blocked", "idle"])
        self.assertNotIn("screen", events[0])
        self.assertIn("1. Yes", events[1]["screen"])
        self.assertNotIn("AKIA", events[1]["screen"])

    def test_screen_requests_only_for_tailed_sessions(self):
        out = io.StringIO()
        agent = ra.Agent(out=out, home="/nonexistent", proc="/nonexistent",
                         run=lambda args, **k: subprocess.CompletedProcess(args, 0, IDLE_SCREEN, ""))
        agent.panes_by_sid = {"sid-1": ("%3", False), "sid-2": ("%4", False)}
        agent.tails["sid-1"] = ra.FileTail("/nonexistent")
        agent.answer_screen({"sid": "sid-2", "req": "a"})
        agent.answer_screen({"sid": "sid-1", "req": "b", "lines": 12})
        events = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(events[0]["error"], "not_tailed")
        self.assertIn("❯", events[1]["text"])


class FakeLink:
    def __init__(self, label, target, on_event, log):
        self.label, self.target, self.on_event = label, target, on_event
        self.stats = {"state": "connecting"}
        self.sent = []

    def _send(self, obj):
        self.sent.append(obj)

    def up(self):
        self.stats["state"] = "connected"
        self.on_event(self.label, {"ev": "hello", "version": ra.VERSION})

    def down(self):
        self.stats["state"] = "disconnected"

    def close(self):
        pass


def rec(sid="sid-r1", name="lark-test", pane="%1", pid=777, cwd="/hm/x/lark-test"):
    return {"sid": sid, "name": name, "pane": pane, "pid": pid, "cwd": cwd, "tmux": f"lark-test:@0.{pane}",
            "kind": "interactive", "reasons": []}


def _fake_ssh(self, cmd, input=None, capture_output=True, timeout=None, start_new_session=False):
    self.ssh_sessions = getattr(self, "ssh_sessions", []) + [start_new_session]
    head, _, rest = input.partition(b"\n")
    req = json.loads(rest[int(head.split()[1]):].decode("utf-8"))
    self.writes.append(req)
    result = getattr(self, "ssh_result", {"ev": "result", "stage": "submitted", "delivered": True})
    return subprocess.CompletedProcess(cmd, 0, (json.dumps(result) + "\n").encode(), b"")


class BackendTests(unittest.TestCase):
    fake_ssh = _fake_ssh
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.dms = []
        self.reg = root / "reg.txt"
        self.flag = patch.object(rb, "SYNC_FLAG", root / "sync.now")
        self.flag.start()
        self.backend = rb.RemoteBackend({"ext2": "ext2-ssh"}, owner="ou_owner",
                                        send=lambda text, **k: self.dms.append(text), log=lambda m: None,
                                        link_factory=FakeLink, state_path=root / "state.json",
                                        registry_path=self.reg, stats_path=root / "stats.json",
                                        run=self.fake_ssh)
        self.writes = []
        self.link = self.backend.links["ext2"]
        self.root = root

    def tearDown(self):
        self.flag.stop()
        self.tmp.cleanup()

    def snapshot(self, *sessions):
        self.backend.on_event("ext2", {"ev": "sessions", "gen": 1, "sessions": list(sessions)})

    def test_first_snapshot_is_a_baseline_then_new_sessions_register(self):
        self.link.up()
        self.snapshot(rec("sid-old", "mega-proj-99"))
        self.assertEqual(registry.load(self.reg), [])
        self.assertIn("mega-proj-99", self.dms[0])
        self.assertIn("/group ext2/名字", self.dms[0])
        self.snapshot(rec("sid-old", "mega-proj-99"), rec("sid-new", "lark-test"))
        rows = registry.load(self.reg)
        self.assertEqual([r["name"] for r in rows], ["ext2/lark-test"])
        self.assertTrue((self.root / "sync.now").exists())
        self.snapshot(rec("sid-old", "mega-proj-99"), rec("sid-new", "lark-test"))
        self.assertEqual(len(registry.load(self.reg)), 1)

    def test_hosts_left_out_of_remote_groups_never_auto_join(self):
        # server bridge: all nodes connected, only REMOTE_GROUPS nodes get groups by themselves
        real = common.setting
        with patch.object(common, "setting", lambda k, d=None: ["node8"] if k == "REMOTE_GROUPS" else real(k, d)):
            self.link.up()
            self.snapshot(rec("sid-old", "mega-proj-99"))
            self.snapshot(rec("sid-old", "mega-proj-99"), rec("sid-new", "lark-test"))
        self.assertEqual(registry.load(self.reg), [])
        self.assertEqual(self.dms, [])

    def test_identities_are_remembered_and_handed_back(self):
        self.link.up()
        self.snapshot(dict(rec(), procStart="5555"))
        book = common.read_json(self.backend.state_path, {})["ext2"]["remember"]
        self.assertEqual((book["sid-r1"]["pid"], book["sid-r1"]["procStart"]), (777, "5555"))
        self.link.sent.clear()
        self.link.up()  # reconnect: the agent gets the list
        sent = [m for m in self.link.sent if m.get("op") == "remember"]
        self.assertEqual([r["sid"] for r in sent[0]["records"]], ["sid-r1"])
        self.snapshot(dict(rec(), procStart="5555"))
        ad = rb.RemoteAdapter(self.backend)
        ad.prompt(ad.bind("ext2:%1"), "x")
        self.assertEqual(self.writes[-1]["remember"]["procStart"], "5555")

    def test_status_reads_the_last_12_lines(self):
        ad = rb.RemoteAdapter(self.backend)
        self.link.up()
        self.snapshot(rec())
        b = ad.bind("ext2:%1")
        with patch.object(self.backend, "screen", lambda label, sid, lines=None: "\n".join(f"L{i}" for i in range(40))):
            self.assertEqual(ad.read(b, 12).splitlines(), [f"L{i}" for i in range(28, 40)])
            self.assertEqual(len(ad.read(b, 45).splitlines()), 40)

    def test_adapter_view_is_read_only_and_offline_keeps_the_last_list(self):
        ad = rb.RemoteAdapter(self.backend)
        self.assertEqual(ad.list_agents(), [])
        self.assertEqual(ad.unknown_hosts(), {"ext2"})
        self.link.up()
        self.snapshot(rec())
        self.assertEqual(ad.unknown_hosts(), set())
        [agent] = ad.list_agents()
        self.assertEqual((agent["pane_id"], agent["workspace_id"], agent["session_info"]["sessionId"]),
                         ("ext2:%1", "ext2", "sid-r1"))
        self.assertTrue(agent["transcript"].startswith("remote:ext2:~/.claude/projects/-hm-x-lark-test/"))
        b = ad.bind("ext2:%1")
        self.assertEqual(ad.status(b), "unknown")
        self.backend.on_event("ext2", {"ev": "state", "sid": "sid-r1", "status": "blocked", "screen": MENU_SCREEN})
        self.assertEqual(ad.status(b), "blocked")
        self.assertEqual(ad.read(b), MENU_SCREEN)  # pushed with the state: no extra command
        ad.prompt(b, "x")
        ad.send_keys(b, ["Escape", "1"], human=True)
        ad.type_text(b, "x", human=True)
        self.assertEqual([(w["action"], w["sid"], w["pid"], w["pane"]) for w in self.writes],
                         [("prompt", "sid-r1", 777, "%1"), ("keys", "sid-r1", 777, "%1"), ("type", "sid-r1", 777, "%1")])
        self.assertEqual(self.writes[1]["keys"], ["esc", "1"])
        with self.assertRaises(AdapterError):
            ad.send_keys(b, ["1"], human=False)
        self.ssh_result = {"ev": "result", "stage": "not_sent", "reason": "draft_in_input_box"}
        with self.assertRaises(AdapterError) as cm:
            ad.prompt(b, "x")
        self.assertEqual(cm.exception.code, "remote_not_sent:draft_in_input_box")
        self.ssh_result = {"ev": "result", "stage": "unknown", "reason": "enter_failed"}
        with self.assertRaises(AdapterError) as cm:
            ad.prompt(b, "x")
        self.assertEqual(cm.exception.code, "delivery_unknown:enter_failed")
        self.link.down()
        self.assertEqual(ad.status(b), "disconnected")
        self.assertEqual(len(ad.list_agents()), 1)
        self.assertEqual(ad.unknown_hosts(), {"ext2"})

    def test_reconnect_resends_tails_from_the_committed_offset(self):
        self.link.up()
        tail = self.backend.open_tail("ext2", "sid-r1", "~/.claude/projects/p/sid-r1.jsonl")
        self.assertEqual(self.link.sent[-1]["op"], "tail")
        self.backend.on_event("ext2", {"ev": "entries", "sid": "sid-r1", "fgen": "g", "start": 100, "end": 100,
                                          "items": [], "attached": True})
        self.backend.on_event("ext2", {"ev": "entries", "sid": "sid-r1", "fgen": "g", "start": 100, "end": 150,
                                          "items": [{"type": "user"}]})
        self.assertEqual(tail.offset, 100)       # queued, not yet handed over
        self.backend.on_event("ext2", {"ev": "entries", "sid": "sid-r1", "fgen": "g", "start": 150, "end": 200,
                                          "items": [{"type": "assistant"}]})
        self.assertEqual([e["type"] for e in tail.read()], ["user", "assistant"])
        self.assertEqual(tail.offset, 200)
        self.backend.on_event("ext2", {"ev": "entries", "sid": "sid-r1", "fgen": "g", "start": 200, "end": 260,
                                          "items": [{"type": "user"}]})
        self.link.up()  # reconnect before read(): the queued batch is dropped and re-read from 200
        self.assertEqual(tail.read(), [])
        self.assertEqual((self.link.sent[-1]["op"], self.link.sent[-1]["offset"]), ("tail", 200))

    def test_first_list_after_connecting_triggers_a_sync(self):
        self.link.up()
        self.snapshot(rec())
        self.assertTrue((self.root / "sync.now").exists())
        (self.root / "sync.now").unlink()
        self.snapshot(rec())
        self.assertFalse((self.root / "sync.now").exists())
        self.link.up()  # reconnect
        self.snapshot(rec())
        self.assertTrue((self.root / "sync.now").exists())

    def test_duplicate_names_on_one_host_get_a_suffix(self):
        a, b = rec("sid-aaaaaa1", "x"), rec("sid-bbbbbb2", "x", pane="%2")
        self.assertEqual({rb.RemoteBackend.display_name("h", r, [a, b]) for r in (a, b)}, {"x-sid-aa", "x-sid-bb"})


class RemoteGroupTests(unittest.TestCase):
    """GroupManager with a remote host behind the CompositeAdapter."""
    fake_ssh = _fake_ssh

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.sent, self.api_calls, self.dms = [], [], []
        self.reg = root / "reg.txt"
        self.patches = [patch.object(rb, "SYNC_FLAG", root / "rb.now"), patch.object(groups, "SYNC_FLAG", root / "g.now")]
        for p in self.patches:
            p.start()
        self.backend = rb.RemoteBackend({"ext2": "ext2-ssh"}, owner="ou_owner",
                                        send=lambda text, **k: self.dms.append(text), log=lambda m: None,
                                        link_factory=FakeLink, state_path=root / "state.json",
                                        registry_path=self.reg, stats_path=root / "stats.json",
                                        run=self.fake_ssh)
        self.writes, self.ssh_result = [], {"ev": "result", "stage": "submitted", "delivered": True}
        self.link = self.backend.links["ext2"]

        class NoLocal:
            def list_agents(self):
                return []
        self.adapter = rb.CompositeAdapter(NoLocal(), rb.RemoteAdapter(self.backend))

        def send(text, chat_id=None, user_id=None, mention=None, progress=False):
            self.sent.append(text)
            return ["om"]

        def api(method, path, params=None, data=None, timeout=90):
            self.api_calls.append((method, path, data))
            if method == "POST" and path == "/open-apis/im/v1/chats":
                return True, {"chat_id": "oc_r"}, ""
            return True, {}, ""

        def lark(args, data=None, timeout=90):
            if "+chat-members-list" in args:
                return True, {"data": {"users": [{"member_id": "ou_owner", "name": "Me"}],
                                       "bots": [{"member_id": "ou_bot"}]}}, ""
            return True, {}, ""
        self.now = [2_000_000_000.0]
        self.gm = groups.GroupManager(self.adapter, owner="ou_owner", bot_name="macbot", send=send, api=api, lark=lark,
                                      clock=lambda: self.now[0], sleep=lambda s: None, store=root / "groups.json",
                                      asks_dir=root / "asks", registry_path=self.reg, log=lambda m: None)
        self.gm.bot_open_id = "ou_bot"
        self.link.up()
        self.backend.on_event("ext2", {"ev": "sessions", "gen": 1, "sessions": []})  # baseline: nothing running
        self.backend.on_event("ext2", {"ev": "sessions", "gen": 2, "sessions": [rec()]})
        self.gm.sync(force=True)
        self.key = "ext2/lark-test"

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def feed(self, *items, start=0, end=0):
        self.backend.on_event("ext2", {"ev": "entries", "sid": "sid-r1", "fgen": "g", "start": start, "end": end,
                                          "items": list(items)})

    def test_new_remote_session_gets_a_prefixed_output_only_group(self):
        g = self.gm.groups[self.key]
        self.assertEqual(g["status"], "active")
        create = [c for c in self.api_calls if c[1] == "/open-apis/im/v1/chats"][0]
        self.assertEqual(create[2]["name"], "ext2/lark-test · lark-test")
        self.assertTrue(any("只出不进" in t for t in self.sent))
        tail_req = [m for m in self.link.sent if m["op"] == "tail"][-1]
        self.assertEqual(tail_req["path"], "~/.claude/projects/-hm-x-lark-test/sid-r1.jsonl")

    def test_replies_are_posted_and_nothing_is_typed(self):
        self.backend.on_event("ext2", {"ev": "state", "sid": "sid-r1", "status": "idle"})
        self.feed({"type": "user", "timestamp": "2033-05-18T03:40:00.000Z", "message": {"content": "hi"}},
                  {"type": "assistant", "timestamp": "2033-05-18T03:40:01.000Z",
                   "message": {"content": [{"type": "text", "text": "远端的回复"}]}},
                  {"type": "system", "subtype": "turn_duration", "timestamp": "2033-05-18T03:40:02.000Z"},
                  start=0, end=300)
        self.gm.tail()
        self.assertTrue(any("远端的回复" in t for t in self.sent))
        self.assertEqual(self.gm.groups[self.key]["offset"], 300)
        self.sent.clear()
        self.gm.handle({"chat_id": "oc_r", "chat_type": "group", "message_id": "om_1", "message_type": "text",
                        "content": "@macbot 做点事", "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "macbot"}],
                        "sender_id": "ou_owner", "sender_type": "user"})
        self.assertTrue(any("只出不进" in t and "/input on" in t for t in self.sent))
        self.assertIn(self.key, self.gm.bindings)
        self.assertEqual(self.writes, [])

    def test_menu_is_posted_with_terminal_instruction(self):
        self.backend.on_event("ext2", {"ev": "state", "sid": "sid-r1", "status": "blocked", "screen": MENU_SCREEN})
        self.gm.tail()
        menu = [t for t in self.sent if t.startswith("🔴【要你处理】") and "⏸" in t]
        self.assertEqual(len(menu), 1)
        self.assertIn("请在终端里选", menu[0])
        self.gm.tail()
        self.assertEqual(len([t for t in self.sent if "⏸" in t]), 1)

    def test_ask_is_refused_without_waiting(self):
        import ask
        ask.submit(ask.FRONTDESK, self.key, "派个活", kind="frontdesk", quote="原话", asks_dir=self.gm.asks_dir,
                   clock=lambda: self.now[0])
        self.gm.asks()
        done = list((self.gm.asks_dir / "done").glob("*.json"))
        self.assertEqual(common.read_json(done[0], {})["outcome"], "refused:remote_read_only")
        self.assertTrue(any("前台派活：「原话」" in t for t in self.sent))

    def test_offline_is_not_missing_and_notices_post_once(self):
        self.gm.tail()
        self.link.down()
        self.backend.snapshots.clear()  # e.g. right after a bridge restart: the host's list is not known yet
        self.now[0] += 3600
        self.gm.sync(force=True)
        self.gm.tail()
        self.assertEqual(len([t for t in self.sent if "连接断了" in t]), 0)  # not for a short drop (handover)
        self.now[0] += self.gm.DOWN_GRACE
        self.gm.tail()
        self.gm.tail()
        g = self.gm.groups[self.key]
        self.assertEqual(g["status"], "active")
        self.assertNotIn("missing_since", g)
        self.assertEqual(len([t for t in self.sent if "连接断了" in t]), 1)
        self.link.up()
        self.backend.on_event("ext2", {"ev": "sessions", "gen": 3, "sessions": [rec()]})
        self.gm.sync(force=True)
        self.gm.tail()
        self.assertEqual(len([t for t in self.sent if "远端连上了" in t]), 1)

    def test_a_drop_shorter_than_the_grace_posts_nothing_either_way(self):
        self.gm.tail()
        self.link.down()
        self.gm.tail()
        self.now[0] += self.gm.DOWN_GRACE - 5
        self.gm.tail()
        self.link.up()
        self.gm.tail()
        self.assertEqual([t for t in self.sent if "连接断了" in t or "远端连上了" in t], [])

    def test_refusal_is_explained_in_the_group(self):
        self.gm.tail()
        self.link.stats["state"] = "refused:renew_required"
        self.backend.on_event("ext2", {"ev": "refused", "kind": "renew_required", "line": "gatectl: renewal required"})
        self.gm.tail()
        self.assertTrue(any("gatectl: renewal required" in t for t in self.sent))  # the line as printed
        self.assertTrue(any("renewal required" in t for t in self.dms))


# ====================================================================== step 3: typing into remote sessions
ESC = "\x1b"
EMPTY_BOX = "─" * 30 + "\n" + ESC + "[39m❯\xa0" + ESC + "[7mT" + ESC + "[0;2mry \"how does <filepath> work?\"" + \
    ESC + "[0m\n" + "─" * 30 + "\n  📁 lark-test\n"
DRAFT_BOX = "─" * 30 + "\n" + ESC + "[39m❯\xa0开服" + ESC + "[7m \x1b[0m\n" + "─" * 30 + "\n"
PLAIN_EMPTY = "─" * 30 + "\n❯\xa0\n" + "─" * 30 + "\n"


class DraftTests(unittest.TestCase):
    def test_placeholder_is_not_a_draft_but_typed_text_is(self):
        self.assertEqual(ra.real_draft(EMPTY_BOX), "")
        self.assertEqual(ra.real_draft(PLAIN_EMPTY), "")
        self.assertEqual(ra.real_draft(DRAFT_BOX), "开服")
        self.assertIsNone(ra.real_draft("no box here\n"))


class FakeTmux:
    """tmux for send(): records commands, serves screens in order."""

    def __init__(self, screens, panes):
        self.screens, self.panes, self.calls = list(screens), panes, []

    def __call__(self, args, input=None, capture_output=True, text=False, timeout=None, env=None):
        self.calls.append((tuple(args), input))
        if args[:2] == ["tmux", "list-panes"]:
            out = "\n".join("\t".join([pid, str(p["pane_pid"]), p["session"], p["window"], p["tty"], "0"])
                            for pid, p in self.panes.items())
            return subprocess.CompletedProcess(args, 0, out + "\n", "")
        if args[:2] == ["tmux", "capture-pane"]:
            screen = self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]
            return subprocess.CompletedProcess(args, 0, screen.encode() if "-e" in args else screen, b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")


class SendTests(DiscoverTests):
    discover = DiscoverTests.discover
    def agent(self, screens):
        self.tmux = FakeTmux(screens, self.panes)
        a = ra.Agent(out=io.StringIO(), home=self.tmp.name, proc=self.proc, run=self.tmux)
        a.domain = DOMAIN
        a.rdev = self.rdev
        a.sessions_dir = lambda: self.sessions
        return a

    def req(self, **over):
        r = {"action": "prompt", "sid": "sid-200", "pid": 200, "pane": "%0", "text": "跑一下测试", "req": "r1"}
        r.update(over)
        return r

    def run_send(self, agent, req):
        with patch.object(ra, "DELIVERY_WAIT", 0.0):
            return ra.send(agent, req, sleep=lambda s: None)

    def test_types_into_an_empty_box_with_a_named_buffer_then_enter(self):
        self.session(200)
        typed = EMPTY_BOX.replace("❯\xa0", "❯\xa0跑一下测试 ")
        res = self.run_send(self.agent([EMPTY_BOX, typed]), self.req())
        self.assertEqual(res["stage"], "submitted")
        cmds = [c[0][1] for c in self.tmux.calls]
        self.assertIn("load-buffer", cmds)
        load = next(c for c in self.tmux.calls if c[0][1] == "load-buffer")
        self.assertEqual((load[0][2:4], load[1]), (("-b", "lark-r1"), "跑一下测试".encode()))
        paste = next(c[0] for c in self.tmux.calls if c[0][1] == "paste-buffer")
        self.assertIn("-p", paste)
        self.assertIn("-d", paste)
        self.assertEqual(self.tmux.calls[-1][0][1:], ("send-keys", "-t", "%0", "Enter"))
        self.assertLess(cmds.index("paste-buffer"), len(cmds) - 1)

    def test_refusals_before_anything_reaches_the_terminal(self):
        self.session(200)
        for screens, req, reason in (
                ([DRAFT_BOX], self.req(), "draft_in_input_box"),
                ([MENU_SCREEN], self.req(), "not_ready:blocked"),
                (["loading\n"], self.req(), "not_ready:unknown"),
                ([EMPTY_BOX], self.req(pid=201), "identity_changed"),
                ([EMPTY_BOX], self.req(sid="sid-nope"), "session_not_found"),
                ([EMPTY_BOX], self.req(text="a\x1b[201~b"), "control_characters"),
                ([EMPTY_BOX], self.req(action="keys", keys=["rm"]), "key_not_allowed")):
            res = self.run_send(self.agent(screens), req)
            self.assertEqual((res["stage"], res["reason"]), ("not_sent", reason), reason)
            self.assertFalse(any(c[0][1] in ("load-buffer", "paste-buffer", "send-keys") for c in self.tmux.calls),
                             reason)

    def test_text_not_seen_after_paste_is_unknown_and_enter_is_not_pressed(self):
        self.session(200)
        res = self.run_send(self.agent([EMPTY_BOX, EMPTY_BOX]), self.req())
        self.assertEqual((res["stage"], res["reason"]), ("unknown", "text_not_seen_in_input_box"))
        self.assertFalse(any(c[0][1:] == ("send-keys", "-t", "%0", "Enter") for c in self.tmux.calls))

    def test_discard_clears_the_draft_only_when_idle(self):
        self.session(200)
        res = self.run_send(self.agent([DRAFT_BOX, DRAFT_BOX, EMPTY_BOX]), self.req(action="clear_draft"))
        self.assertEqual((res["stage"], res["dropped"]), ("submitted", "开服"))
        self.assertEqual([c[0][4] for c in self.tmux.calls if c[0][1] == "send-keys"], ["C-u", "BSpace"])
        res = self.run_send(self.agent([EMPTY_BOX]), self.req(action="clear_draft"))
        self.assertEqual((res["stage"], res["reason"]), ("not_sent", "no_draft"))
        res = self.run_send(self.agent([MENU_SCREEN]), self.req(action="clear_draft"))
        self.assertEqual((res["stage"], res["reason"]), ("not_sent", "not_ready:blocked"))
        self.assertFalse(any(c[0][1] == "send-keys" for c in self.tmux.calls))

    def test_leading_bang_is_never_pasted(self):
        self.session(200)
        typed = EMPTY_BOX.replace("❯\xa0", "❯\xa0！ls ")
        res = self.run_send(self.agent([EMPTY_BOX, typed]), self.req(text="!ls"))
        self.assertEqual(res["stage"], "submitted")
        load = next(c for c in self.tmux.calls if c[0][1] == "load-buffer")
        self.assertEqual(load[1].decode(), "！ls")

    def test_slow_paste_placeholder_is_waited_for(self):
        self.session(200)
        pasted = EMPTY_BOX.replace("❯\xa0", "❯\xa0[Pasted text #1 +3 lines] ")
        res = self.run_send(self.agent([EMPTY_BOX, EMPTY_BOX, EMPTY_BOX, pasted]), self.req(text="多行\n任务\n说明"))
        self.assertEqual(res["stage"], "submitted")
        self.assertEqual(self.tmux.calls[-1][0][1:], ("send-keys", "-t", "%0", "Enter"))

    def test_claude_suspended_after_paste_is_unknown(self):
        self.session(200)
        agent = self.agent([EMPTY_BOX, EMPTY_BOX.replace("❯\xa0", "❯\xa0跑一下测试 ")])
        real = self.tmux.__call__

        def suspend_after_paste(args, **kw):
            out = real(args, **kw)
            if args[:2] == ["tmux", "paste-buffer"]:
                self.fp.add(200, "claude", 100, tty_nr=PTS3, tpgid=100, starttime=5555)
            return out
        agent.run = suspend_after_paste
        res = self.run_send(agent, self.req())
        self.assertEqual((res["stage"], res["reason"]), ("unknown", "identity_changed_after_paste"))

    def test_delivery_is_confirmed_from_the_transcript(self):
        self.session(200)
        proj = os.path.join(self.tmp.name, ".claude", "projects", "-hm-x-p")
        os.makedirs(proj)
        with open(os.path.join(proj, "sid-200.jsonl"), "w") as f:
            f.write(json.dumps({"type": "user", "message": {"content": "旧的"}}) + "\n")
        agent = self.agent([EMPTY_BOX, EMPTY_BOX.replace("❯\xa0", "❯\xa0跑一下测试 ")])
        real = agent.run

        def write_prompt_on_enter(args, **kw):
            if args[1:] == ["send-keys", "-t", "%0", "Enter"]:
                with open(os.path.join(proj, "sid-200.jsonl"), "a") as f:
                    f.write(json.dumps({"type": "user", "message": {"content": "跑一下测试"}}) + "\n")
            return real(args, **kw)
        agent.run = write_prompt_on_enter
        res = self.run_send(agent, self.req())
        self.assertEqual((res["stage"], res["delivered"]), ("submitted", True))

    def test_keys_wait_after_escape(self):
        self.session(200)
        pauses = []
        agent = self.agent([MENU_SCREEN])
        res = ra.send(agent, self.req(action="keys", keys=["esc", "2"]), sleep=pauses.append)
        self.assertEqual(res["stage"], "submitted")
        self.assertEqual(pauses[0], ra.ESC_PAUSE)
        sent = [c[0][4] for c in self.tmux.calls if c[0][1] == "send-keys"]
        self.assertEqual(sent, ["Escape", "2"])


class RemoteInputTests(RemoteGroupTests):
    def msg(self, text, sender="ou_owner", mid="om_1", at=True):
        return {"chat_id": "oc_r", "chat_type": "group", "message_id": mid, "message_type": "text",
                "content": ("@macbot " if at else "") + text,
                "mentions": [{"id": "ou_bot", "key": "@_user_1", "name": "macbot"}] if at else [],
                "sender_id": sender, "sender_type": "user"}

    def open_input(self):
        self.backend.on_event("ext2", {"ev": "state", "sid": "sid-r1", "status": "idle"})
        self.gm.handle(self.msg("/input on", at=False))
        self.assertTrue(self.gm.groups[self.key]["remote_input"])

    def test_owner_task_is_typed_after_input_on(self):
        self.open_input()
        self.gm.handle(self.msg("跑一下测试"))
        self.assertEqual([(w["action"], w["text"]) for w in self.writes], [("prompt", "跑一下测试")])
        self.assertTrue(any(c[1].endswith("/reactions") for c in self.api_calls))

    def test_who_and_when(self):
        self.open_input()
        self.gm.handle(self.msg("同事的活", sender="ou_c"))
        self.gm.handle(self.msg("旧消息"), caught_up="补收：19:00 发的这条。")
        self.assertEqual(self.writes, [])
        self.assertTrue(any("只认群主" in t for t in self.sent))
        self.assertTrue(any("不补执行" in t for t in self.sent))
        self.gm.handle(self.msg("/input off", at=False))
        self.gm.handle(self.msg("关了以后"))
        self.assertEqual(self.writes, [])

    def test_draft_and_unknown_delivery_are_explained_and_not_retried(self):
        self.open_input()
        self.ssh_result = {"ev": "result", "stage": "not_sent", "reason": "draft_in_input_box"}
        self.gm.handle(self.msg("第一条任务"))
        self.ssh_result = {"ev": "result", "stage": "unknown", "reason": "ssh_timeout"}
        self.gm.handle(self.msg("第二条任务", mid="om_2"))
        self.assertEqual(len(self.writes), 2)
        self.assertTrue(any("草稿" in t for t in self.sent))
        self.assertTrue(any("别急着重发" in t for t in self.sent))
        self.gm.tail()
        self.assertEqual(len(self.writes), 2)

    def test_front_desk_yes_other_sessions_no(self):
        import ask
        self.open_input()
        ask.submit(ask.FRONTDESK, self.key, "说明", kind="frontdesk", quote="用户原话", asks_dir=self.gm.asks_dir,
                   clock=lambda: self.now[0])
        ask.submit("lark-bridge", self.key, "我也想派", asks_dir=self.gm.asks_dir, clock=lambda: self.now[0] + 1)
        self.gm.asks()
        outcomes = sorted(common.read_json(p, {})["outcome"] for p in (self.gm.asks_dir / "done").glob("*.json"))
        self.assertEqual(outcomes, ["delivered", "refused:remote_only_owner_or_frontdesk"])
        self.assertEqual(len(self.writes), 1)
        self.assertIn("用户原话", self.writes[0]["text"])

    def test_discard_is_owner_only_and_needs_input_on(self):
        self.gm.handle(self.msg("/discard", at=False))
        self.assertEqual(self.writes, [])
        self.assertTrue(any("只出不进" in t for t in self.sent))
        self.open_input()
        self.gm.handle(self.msg("/discard", sender="ou_c", at=False))
        self.assertEqual(self.writes, [])
        self.ssh_result = {"ev": "result", "stage": "submitted", "dropped": "被放回输入框的那句"}
        self.gm.handle(self.msg("/discard", at=False))
        self.assertEqual([w["action"] for w in self.writes], ["clear_draft"])
        self.assertIn("已清掉输入框里的草稿：「被放回输入框的那句」", self.sent[-1])
        self.ssh_result = {"ev": "result", "stage": "not_sent", "reason": "no_draft"}
        self.gm.handle(self.msg("/discard", at=False))
        self.assertIn("输入框是空的", self.sent[-1])

    def test_menu_choice_and_exit(self):
        self.open_input()
        self.backend.on_event("ext2", {"ev": "state", "sid": "sid-r1", "status": "blocked", "screen": MENU_SCREEN})
        self.gm.handle(self.msg("2"))
        self.assertEqual([(w["action"], w["keys"]) for w in self.writes], [("keys", ["2"])])
        self.backend.on_event("ext2", {"ev": "state", "sid": "sid-r1", "status": "idle"})
        self.writes.clear()

        def gone_after_exit(cmd, input=None, **kw):
            out = _fake_ssh(self, cmd, input=input)
            self.backend.on_event("ext2", {"ev": "sessions", "gen": 9, "sessions": []})
            return out
        self.backend.run = gone_after_exit
        self.gm.handle(self.msg("/exit", at=False))
        self.assertEqual([(w["action"], w["text"]) for w in self.writes], [("prompt", "/exit")])
        self.assertEqual(self.gm.groups[self.key]["status"], "closed")

    def inbox_image(self, name="om_img-1.png", size=100):
        day = Path(self.inbox_root.name) / "20261124"
        day.mkdir(parents=True, exist_ok=True)
        path = day / name
        path.write_bytes(b"\x89PNG" + b"x" * size)
        return str(path)

    def picture_setup(self):
        self.inbox_root = tempfile.TemporaryDirectory()
        self.addCleanup(self.inbox_root.cleanup)
        patcher = patch.object(attachments, "INBOX", Path(self.inbox_root.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lookups, self.downloads = [], []

        def refs(mid):
            self.lookups.append(mid)
            return [{"message_id": mid, "file_key": "img_k_" + mid, "index": 1}]
        self.gm.image_refs = refs
        self.gm.images = lambda mid: self.downloads.append(mid) or []  # must never be used for remote groups

        def api(method, path, params=None, data=None, timeout=90):  # message lookups for front desk pictures
            mid = path.rsplit("/", 1)[-1]
            return True, {"items": [{"msg_type": "image",
                                     "body": {"content": json.dumps({"image_key": "img_k_" + mid})}}]}, ""
        self.gm.api = api

    def image_ev(self, mid="om_img"):
        return dict(self.msg("", at=False), message_type="image", message_id=mid)

    def test_files_inside_a_post_go_out_as_references(self):
        # Newer Lark clients put a file sent with text into the post's "files" list.
        # Valid files go out as references; any refused attachment aborts delivery of the entire post.
        self.picture_setup()
        self.open_input()
        self.gm.image_refs = lambda mid: []
        ref = {"kind": "file", "message_id": "om_p", "file_key": "file_k", "index": 1, "name": "note.pdf",
               "ref": "lark-file:om_p:1"}
        self.gm.post_files = lambda mid: ([ref], [])
        self.gm.handle(dict(self.msg("这个文件里写了什么", mid="om_p"), message_type="post"))
        w = self.writes[-1]
        self.assertEqual([(f["message_id"], f["file_key"]) for f in w["files"]], [("om_p", "file_k")])
        self.assertEqual(self.downloads, [])

        # If a post contains any refused file (e.g. blocked executable), the whole post is refused with zero writes
        self.writes.clear()
        self.sent.clear()
        self.gm.post_files = lambda mid: ([ref], [{"index": 2, "name": "a.exe", "code": "file_refused:blocked"}])
        self.gm.handle(dict(self.msg("这个文件里写了什么", mid="om_p2"), message_type="post"))
        self.assertEqual(self.writes, [])
        self.assertTrue(any("a.exe" in t and "没有交给会话" in t for t in self.sent))
        self.assertEqual(self.downloads, [])

    def test_server_fetches_the_picture_itself_with_the_next_task(self):
        self.picture_setup()
        self.open_input()
        self.gm.handle(self.image_ev())
        self.assertTrue(any("📎 收到图片" in t and "不经过电脑" in t for t in self.sent))
        self.assertEqual((self.writes, self.downloads), ([], []))
        self.gm.handle(self.msg("看看这张图", mid="om_t"))
        w = self.writes[-1]
        self.assertEqual((w["action"], w["text"]), ("prompt", "看看这张图"))
        self.assertEqual([(f["message_id"], f["file_key"], f["index"]) for f in w["files"]],
                         [("om_img", "img_k_om_img", 1)])
        self.assertRegex(w["files"][0]["day"], r"^\d{8}$")
        self.assertNotIn("data", w["files"][0])  # only references go out, never picture bytes
        self.assertIn("群主随这条消息发了 1 张图片", w["files_note"])
        self.assertEqual(self.downloads, [])
        self.gm.handle(self.msg("下一条", mid="om_t2"))
        self.assertNotIn("files", self.writes[-1])

    def test_picture_needs_input_on_and_is_kept_when_nothing_went_out(self):
        self.picture_setup()
        self.gm.handle(self.image_ev())
        self.assertEqual(self.lookups, [])
        self.assertTrue(any("只出不进" in t for t in self.sent))
        self.open_input()
        self.gm.handle(self.image_ev())
        self.ssh_result = {"ev": "result", "stage": "not_sent", "reason": "no_lark_credentials"}
        self.gm.handle(self.msg("第一次", mid="om_t"))
        self.assertTrue(any("还没配飞书机器人凭据" in t and "附件还留着" in t for t in self.sent))
        self.ssh_result = {"ev": "result", "stage": "submitted", "delivered": True}
        self.gm.handle(self.msg("第二次", mid="om_t2"))
        self.assertEqual(len(self.writes[-1]["files"]), 1)
        self.gm.handle(self.image_ev("om_img2"), caught_up="补收：00:04 发的这条。")
        self.assertEqual(self.lookups, ["om_img"])

    def test_download_failures_on_the_server_are_said_out_loud(self):
        self.picture_setup()
        self.open_input()
        for reason, words in (("download_failed:http400", "从飞书取附件失败"), ("file_too_large", "图片最大 10MB"),
                              ("lark_credentials_unsafe", "权限不对")):
            self.gm.handle(self.image_ev())
            self.ssh_result = {"ev": "result", "stage": "not_sent", "reason": reason}
            self.gm.handle(self.msg("看图", mid="om_t"))
            self.assertIn(words, self.sent[-1])
            self.gm.pending_images.clear()

    def file_ev(self, mid="om_file", mtype="file"):
        return dict(self.msg("", at=False), message_type=mtype, message_id=mid)

    def test_owner_file_goes_as_a_reference_with_its_name(self):
        self.picture_setup()
        downloads = []
        self.gm.file_ref = lambda mid: {"kind": "file", "message_id": mid, "file_key": "file_k_" + mid, "index": 1,
                                        "name": "设计 稿.pdf", "ref": "lark-file:" + mid}
        self.gm.download_file = lambda ref: downloads.append(ref) or ref  # must never be used for remote groups
        self.gm.handle(self.file_ev())
        self.assertEqual(self.writes, [])
        self.assertTrue(any("只出不进" in t for t in self.sent))
        self.open_input()
        self.gm.handle(self.file_ev())
        self.assertTrue(any("📎 收到文件「设计 稿.pdf」（PDF）" in t and "不经过电脑" in t for t in self.sent))
        self.gm.handle(self.msg("看看这份设计稿", mid="om_t"))
        w = self.writes[-1]
        self.assertEqual(w["files"], [{"message_id": "om_file", "file_key": "file_k_om_file", "index": 1,
                                       "day": w["files"][0]["day"], "kind": "file", "name": "设计 稿.pdf"}])
        self.assertEqual(w["files_note"], "【群主随这条消息发了 1 个文件，已存到这台服务器上：】")
        self.assertEqual(downloads, [])
        self.gm.handle(self.file_ev(mid="om_vid", mtype="media"))
        self.assertIn("暂不支持视频", self.sent[-1])

    def test_front_desk_file_reference_goes_to_the_server_untouched(self):
        import ask
        self.picture_setup()
        self.open_input()

        def api(method, path, params=None, data=None, timeout=90):
            return True, {"items": [{"msg_type": "file", "sender": {"id": "ou_owner", "sender_type": "user"},
                                     "body": {"content": json.dumps({"file_key": "file_k", "file_name": "a.xlsx"})}}]}, ""
        self.gm.api = api
        with patch.object(attachments.config, "USER_OPEN_ID", "ou_owner"):
            ask.submit(ask.FRONTDESK, self.key, "对一下表", kind="frontdesk", quote="帮我对表", images=["lark-file:om_x"],
                       asks_dir=self.gm.asks_dir, clock=lambda: self.now[0])
            self.gm.asks()
        w = self.writes[-1]
        self.assertEqual([(f["kind"], f["message_id"], f["name"]) for f in w["files"]], [("file", "om_x", "a.xlsx")])
        self.assertTrue(any("附 1 个文件" in t for t in self.sent))
        self.assertEqual(list(Path(attachments.INBOX).rglob("*")), [])  # nothing downloaded here

    def test_front_desk_pictures_go_as_references(self):
        import ask
        self.picture_setup()
        self.open_input()
        img = self.inbox_image("om_fd-1.jpg")
        ask.submit(ask.FRONTDESK, self.key, "看这张截图", kind="frontdesk", quote="就是这个概览", images=[img],
                   asks_dir=self.gm.asks_dir, clock=lambda: self.now[0])
        self.gm.asks()
        w = self.writes[-1]
        self.assertEqual([(f["message_id"], f["file_key"]) for f in w["files"]], [("om_fd", "img_k_om_fd")])
        self.assertIn("用户随这条消息发了 1 张图片", w["files_note"])
        self.assertTrue(any("附 1 张图片" in t for t in self.sent))
        with self.assertRaises(ValueError):
            ask.submit(ask.FRONTDESK, self.key, "x", kind="frontdesk", images=["/etc/hosts"], asks_dir=self.gm.asks_dir)
        common.write_json(self.gm.asks_dir / "999-forged.json",
                          {"id": "999-forged", "from": "前台", "to": self.key, "text": "x", "kind": "frontdesk",
                           "created": int(self.now[0]), "images": ["/etc/hosts"]})
        n = len(self.writes)
        self.gm.asks()
        self.assertEqual(len(self.writes), n)
        self.assertEqual(common.read_json(self.gm.asks_dir / "done" / "999-forged.json", {})["outcome"],
                         "refused:bad_images")


class FakeResponse:
    def __init__(self, body, ctype, length=None):
        self.body, self.headers, self.pos = body, {"Content-Type": ctype}, 0
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def read(self, n=-1):
        end = len(self.body) if n < 0 else self.pos + n
        out, self.pos = self.body[self.pos:end], min(end, len(self.body))
        return out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeLark:
    """urlopen for the remote agent: the token endpoint and message resources."""

    def __init__(self, token_code=0, image=b"\x89PNG-data", ctype="image/png"):
        self.token_code, self.image, self.ctype, self.calls = token_code, image, ctype, []

    def __call__(self, req, timeout=None):
        url = req.full_url
        self.calls.append((url, dict(req.header_items()), req.data))
        if url.endswith("/auth/v3/tenant_access_token/internal"):
            return FakeResponse(json.dumps({"code": self.token_code, "tenant_access_token": "t-fake",
                                            "expire": 7200}).encode(), "application/json")
        return FakeResponse(self.image, self.ctype)


class FetchFilesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def creds(self, mode=0o600, **over):
        cred = {"app_id": "cli_macbotapp00000001", "app_secret": "s3cr3t-value", "brand": "lark"}
        cred.update(over)
        path = os.path.join(self.home, ".config", "lark-bridge", "app.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump(cred, f)
        os.chmod(path, mode)

    def ref(self, mid="om_a", key="img_v3_k1", index=1, day="20261124"):
        return {"message_id": mid, "file_key": key, "index": index, "day": day}

    def test_fetched_from_lark_with_a_fresh_token_and_saved_privately(self):
        self.creds()
        lark = FakeLark()
        paths, why = ra.fetch_files(self.home, [self.ref(), self.ref(key="img_v3_k2", index=2)], urlopen=lark)
        self.assertIsNone(why)
        inbox = os.path.join(self.home, ".lark-inbox", "20261124")
        self.assertEqual(paths, [os.path.join(inbox, "om_a-1.png"), os.path.join(inbox, "om_a-2.png")])
        with open(paths[0], "rb") as f:
            self.assertEqual(f.read(), b"\x89PNG-data")
        self.assertEqual(os.stat(paths[0]).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.join(self.home, ".lark-inbox")).st_mode & 0o777, 0o700)
        token_url, _, body = lark.calls[0]
        self.assertEqual(token_url, "https://open.larksuite.com/open-apis/auth/v3/tenant_access_token/internal")
        self.assertEqual(json.loads(body)["app_id"], "cli_macbotapp00000001")
        url, headers, _ = lark.calls[1]
        self.assertEqual(url, "https://open.larksuite.com/open-apis/im/v1/messages/om_a/resources/img_v3_k1?type=image")
        self.assertEqual(headers["Authorization"], "Bearer t-fake")

    def test_refusals_write_nothing(self):
        cases = [(None, [self.ref()], "no_lark_credentials"),
                 (dict(mode=0o644), [self.ref()], "lark_credentials_unsafe"),
                 (dict(app_id="evil"), [self.ref()], "lark_credentials_unreadable"),
                 ({}, [self.ref(mid="../x")], "bad_file_ref"),
                 ({}, [self.ref(key="img_a/../../b")], "bad_file_ref"),
                 ({}, [self.ref(day="../x")], "bad_file_ref"),
                 ({}, [self.ref()] * 10, "too_many_files")]
        for creds, files, why in cases:
            path = os.path.join(self.home, ".config", "lark-bridge", "app.json")
            if os.path.exists(path):
                os.unlink(path)
            if creds is not None:
                self.creds(**creds)
            self.assertEqual(ra.fetch_files(self.home, files, urlopen=FakeLark()), (None, why), why)
        self.creds()
        self.assertEqual(ra.fetch_files(self.home, [self.ref()], urlopen=FakeLark(token_code=10003)),
                         (None, "lark_auth_failed:10003"))
        self.assertEqual(ra.fetch_files(self.home, [self.ref()], urlopen=FakeLark(ctype="application/json")),
                         (None, "download_failed:not_an_image"))
        with patch.object(ra, "FILE_CAP", 3):
            self.assertEqual(ra.fetch_files(self.home, [self.ref()], urlopen=FakeLark()), (None, "file_too_large"))
        left = [f for _, _, fs in os.walk(os.path.join(self.home, ".lark-inbox")) for f in fs]
        self.assertEqual(left, [])

    def fref(self, name="季度 报告.pdf", key="file_v3_k9", mid="om_f"):
        return {"kind": "file", "message_id": mid, "file_key": key, "index": 1, "day": "20261124", "name": name}

    def test_files_stream_to_a_safe_name_with_their_size(self):
        self.creds()
        lark = FakeLark(image=b"%PDF-1.4 body", ctype="application/pdf")
        got, why = ra.fetch_attachments(self.home, [self.fref("../../x/季度 报告.pdf")], urlopen=lark)
        self.assertIsNone(why)
        self.assertEqual(lark.calls[1][0], "https://open.larksuite.com/open-apis/im/v1/messages/om_f/resources/"
                                           "file_v3_k9?type=file")
        f = got[0]
        self.assertEqual(f["path"], os.path.join(self.home, ".lark-inbox", "20261124", "om_f-1-季度_报告.pdf"))
        self.assertEqual((f["kind"], f["name"], f["size"]), ("file", "../../x/季度 报告.pdf", 13))
        self.assertEqual(os.stat(f["path"]).st_mode & 0o777, 0o600)
        self.assertEqual(ra.attachment_line(f["path"], "file", f["name"], f["size"]),
                         "- %s（PDF，13 B，原名：../../x/季度 报告.pdf）" % f["path"])

    def test_file_refusals_leave_nothing(self):
        import io
        import urllib.error
        self.creds()
        for name, why in (("clip.mp4", "file_refused:video"), ("setup.exe", "file_refused:blocked")):
            lark = FakeLark()
            self.assertEqual(ra.fetch_attachments(self.home, [self.fref(name)], urlopen=lark), (None, why))
            self.assertEqual(lark.calls, [])  # decided on the name: not even a token
        self.assertEqual(ra.fetch_attachments(self.home, [self.fref(key="img_v3_x")], urlopen=FakeLark()),
                         (None, "bad_file_ref"))
        self.assertEqual(ra.fetch_attachments(self.home, [self.ref(), self.fref()],
                                              urlopen=FakeLark(image=b"MZ\x90\x00prog", ctype="image/png")),
                         (None, "file_refused:executable"))

        class Big(FakeLark):
            def __call__(self, req, timeout=None):
                if "resources" in req.full_url:
                    self.calls.append((req.full_url, {}, None))
                    return FakeResponse(b"", "application/pdf", length=ra.DOC_CAP + 1)
                return FakeLark.__call__(self, req, timeout)
        self.assertEqual(ra.fetch_attachments(self.home, [self.fref()], urlopen=Big()), (None, "file_too_large"))
        with patch.object(ra, "DOC_CAP", 5):
            self.assertEqual(ra.fetch_attachments(self.home, [self.fref()], urlopen=FakeLark(image=b"0123456789")),
                             (None, "file_too_large"))

        class LarkLimit(FakeLark):
            def __call__(self, req, timeout=None):
                if "resources" in req.full_url:
                    raise urllib.error.HTTPError(req.full_url, 400, "Bad Request", {},
                                                 io.BytesIO(b'{"code":234037,"msg":"over 100M"}'))
                return FakeLark.__call__(self, req, timeout)
        self.assertEqual(ra.fetch_attachments(self.home, [self.fref()], urlopen=LarkLimit()), (None, "file_too_large"))
        left = [f for _, _, fs in os.walk(os.path.join(self.home, ".lark-inbox")) for f in fs]
        self.assertEqual(left, [])

    def test_old_days_removed_and_linked_inbox_refused(self):
        self.creds()
        old = os.path.join(self.home, ".lark-inbox", "20200101")
        os.makedirs(old)
        os.utime(old, (0, 0))
        ra.fetch_files(self.home, [self.ref()], urlopen=FakeLark())
        self.assertFalse(os.path.exists(old))
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        import shutil
        shutil.rmtree(os.path.join(self.home, ".lark-inbox"))
        os.symlink(other.name, os.path.join(self.home, ".lark-inbox"))
        paths, why = ra.fetch_files(self.home, [self.ref()], urlopen=FakeLark())
        self.assertEqual((paths, why[:17]), (None, "file_write_failed"))
        self.assertEqual(os.listdir(other.name), [])

    def test_setup_checks_with_lark_then_stores_privately(self):
        lark = FakeLark()
        res = ra.lark_setup(self.home, {"app_id": "cli_macbotapp00000001", "app_secret": "s3cr3t-value"}, urlopen=lark)
        self.assertEqual(res, {"ok": True, "path": "~/.config/lark-bridge/app.json"})
        path = os.path.join(self.home, ".config", "lark-bridge", "app.json")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
        self.assertEqual(ra.load_credentials(self.home)[0]["app_secret"], "s3cr3t-value")
        bad = ra.lark_setup(self.home, {"app_id": "cli_macbotapp00000001", "app_secret": "wrong-one"},
                            urlopen=FakeLark(token_code=10014))
        self.assertEqual(bad, {"ok": False, "reason": "lark_auth_failed:10014"})
        self.assertEqual(ra.load_credentials(self.home)[0]["app_secret"], "s3cr3t-value")  # untouched
        self.assertNotIn("s3cr3t", json.dumps(res) + json.dumps(bad))

    def test_setup_mode_never_echoes_the_secret(self):
        cmd = [sys.executable, "-u", "-c", remote.BOOT]
        hello = (json.dumps({"op": "hello", "mode": "lark_setup", "app_id": "bad", "app_secret": "s3cr3t-value"})
                 + "\n").encode()
        res = subprocess.run(cmd, input=remote.payload() + hello, capture_output=True, timeout=30)
        self.assertNotIn(b"s3cr3t", res.stdout + res.stderr)
        self.assertIn(b'"reason":"bad_input"', res.stdout)


class SendWithFilesTests(SendTests):
    def file_req(self, **over):
        return self.req(files=[{"message_id": "om_a", "file_key": "img_v3_k1", "index": 1, "day": "20261124"}],
                        files_note="【群主随这条消息发了 1 张图片，已存到这台服务器上，用 Read 工具可以直接看：】", **over)

    def creds(self):
        path = os.path.join(self.tmp.name, ".config", "lark-bridge", "app.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({"app_id": "cli_macbotapp00000001", "app_secret": "s3cr3t-value", "brand": "lark"}, f)
        os.chmod(path, 0o600)

    def test_pictures_fetched_then_their_paths_typed_with_the_text(self):
        self.session(200)
        self.creds()
        typed = EMPTY_BOX.replace("❯\xa0", "❯\xa0跑一下测试 ")
        agent = self.agent([EMPTY_BOX, typed])
        agent.urlopen = FakeLark()
        res = self.run_send(agent, self.file_req())
        self.assertEqual(res["stage"], "submitted")
        saved = os.path.join(self.tmp.name, ".lark-inbox", "20261124", "om_a-1.png")
        self.assertEqual(res["files"], [saved])
        load = next(c for c in self.tmux.calls if c[0][1] == "load-buffer")
        self.assertEqual(load[1].decode(), "跑一下测试\n\n【群主随这条消息发了 1 张图片，已存到这台服务器上，用 Read 工具可以直接看：】\n- "
                         + saved)
        self.assertNotIn("s3cr3t", json.dumps(res))

    def test_file_path_type_size_and_hint_typed_with_the_text(self):
        self.session(200)
        self.creds()
        typed = EMPTY_BOX.replace("❯\xa0", "❯\xa0看下这份文档 ")
        agent = self.agent([EMPTY_BOX, typed])
        agent.urlopen = FakeLark(image=b"PK\x03\x04docx", ctype="application/octet-stream")
        req = self.req(text="看下这份文档", files=[{"kind": "file", "message_id": "om_f", "file_key": "file_v3_k",
                                                    "index": 1, "day": "20261124", "name": "需求.docx"}],
                       files_note="【群主随这条消息发了 1 个文件，已存到这台服务器上：】")
        res = self.run_send(agent, req)
        self.assertEqual(res["stage"], "submitted")
        saved = os.path.join(self.tmp.name, ".lark-inbox", "20261124", "om_f-1-需求.docx")
        typed_text = next(c for c in self.tmux.calls if c[0][1] == "load-buffer")[1].decode()
        self.assertEqual(typed_text, "看下这份文档\n\n【群主随这条消息发了 1 个文件，已存到这台服务器上：】\n- " + saved
                         + "（Word 文档，8 B）\n" + ra.FILE_HINT)
        self.assertEqual(res["sizes"], [8])

    def test_refused_prompt_fetches_nothing(self):
        self.session(200)
        self.creds()
        agent = self.agent([DRAFT_BOX])
        agent.urlopen = lark = FakeLark()
        res = self.run_send(agent, self.file_req())
        self.assertEqual(res["reason"], "draft_in_input_box")
        self.assertEqual(lark.calls, [])
        agent = self.agent([EMPTY_BOX])
        agent.urlopen = FakeLark(token_code=99991663)
        res = self.run_send(agent, self.file_req())
        self.assertEqual((res["stage"], res["reason"]), ("not_sent", "lark_auth_failed:99991663"))
        self.assertFalse(any(c[0][1] in ("load-buffer", "paste-buffer", "send-keys") for c in self.tmux.calls))


class SetupScriptTests(unittest.TestCase):
    def test_secret_travels_only_on_stdin_and_only_the_result_comes_back(self):
        import remote_lark_setup as rls
        seen = {}

        def fake(cmd, input=None, capture_output=True, timeout=None, start_new_session=False):
            seen["cmd"], seen["input"] = cmd, input
            out = b'{"ev":"hello"}\n{"ok":true,"path":"~/.config/lark-bridge/app.json","ev":"result"}\n'
            return subprocess.CompletedProcess(cmd, 0, out, b"")
        with patch.object(rls, "bot_app", return_value=("cli_macbotapp00000001", "lark")):
            res = rls.run("ext2", "s3cr3t-value", run=fake)
        self.assertEqual(res, {"ok": True, "path": "~/.config/lark-bridge/app.json"})
        self.assertNotIn("s3cr3t", " ".join(seen["cmd"]))
        head, _, rest = seen["input"].partition(b"\n")
        req = json.loads(rest[int(head.split()[1]):])
        self.assertEqual((req["mode"], req["app_id"], req["app_secret"]),
                         ("lark_setup", "cli_macbotapp00000001", "s3cr3t-value"))

    def test_wrong_clipboard_never_leaves_this_machine(self):
        import remote_lark_setup as rls
        app = "cli_macbotapp00000001"
        self.assertIsNone(rls.check_shape("Abc123" * 5 + "xy", app))
        for bad in ("", app, "pbpaste | ~/lark-bridge/.venv/bin/python router/remote_lark_setup.py",
                    '{"ok": false, "reason": "lark_auth_failed:10014"}', "short"):
            self.assertIsNotNone(rls.check_shape(bad, app), bad)


class VanishedSessionFileTests(DiscoverTests):
    """Claude Code's session file can disappear while the session runs (e.g. on a shared /home)."""

    def remembered(self, **over):
        rec = {"pid": 200, "sid": "sid-200", "name": "n200", "cwd": "/hm/x/p", "kind": "interactive",
               "entrypoint": "cli", "tmux": "work:@0.%0", "procStart": 5555}
        rec.update(over)
        return ra.remember_info(rec)

    def disc(self, remembered):
        return ra.discover(self.sessions, DOMAIN, self.uid, self.panes, self.proc, rdev=self.rdev,
                           remembered=remembered)

    def test_same_process_in_same_pane_is_still_recognised(self):
        eligible, rejected = self.disc([self.remembered()])
        self.assertEqual([(r["sid"], r["pane"], r.get("file_missing")) for r in eligible], [("sid-200", "%0", True)])
        self.assertEqual(rejected, [])

    def test_anything_else_is_not(self):
        for over in ({"procStart": 9999}, {"procStart": None}, {"tmux": "work:@0.%7"}, {"pid": 4242}):
            eligible, _ = self.disc([self.remembered(**over)])
            self.assertEqual(eligible, [], over)
        self.fp.add(200, "claude", 100, tty_nr=PTS3, tpgid=999, starttime=5555)  # in the background now
        self.assertEqual(self.disc([self.remembered()])[0], [])

    def test_the_file_wins_when_it_is_there(self):
        self.session(200)
        eligible, _ = self.disc([self.remembered()])
        self.assertEqual([(r["sid"], r["file"], r.get("file_missing")) for r in eligible],
                         [("sid-200", "200.json", None)])

    def test_agent_keeps_it_while_the_process_lives_then_forgets(self):
        self.session(200)
        agent = ra.Agent(out=io.StringIO(), home=self.tmp.name, proc=self.proc, run=FakeTmux(["x"], self.panes))
        agent.domain, agent.rdev = DOMAIN, self.rdev
        agent.sessions_dir = lambda: self.sessions
        agent.scan()
        os.unlink(os.path.join(self.sessions, "200.json"))
        agent.scan()
        self.assertEqual([r["sid"] for r in json.loads(agent.last_snapshot)["sessions"]], ["sid-200"])
        self.fp.add(200, "claude", 100, tty_nr=PTS3, starttime=7777)  # pid reused by another process
        agent.scan()
        self.assertEqual(json.loads(agent.last_snapshot)["sessions"], [])
        self.assertEqual(agent.remembered, {})

    def test_bridge_sent_records_and_writes(self):
        agent = ra.Agent(out=io.StringIO(), home=self.tmp.name, proc=self.proc, run=FakeTmux(["x"], self.panes))
        agent.domain, agent.rdev = DOMAIN, self.rdev
        agent.sessions_dir = lambda: self.sessions
        agent.handle(json.dumps({"op": "remember", "records": [
            {"pid": 200, "sid": "sid-200", "cwd": "/hm/x/p", "kind": "interactive", "tmux": "work:@0.%0",
             "procStart": 5555}]}))
        agent.scan()
        self.assertEqual([r["sid"] for r in json.loads(agent.last_snapshot)["sessions"]], ["sid-200"])
        tmux = FakeTmux([EMPTY_BOX, EMPTY_BOX.replace("❯\xa0", "❯\xa0hi ")], self.panes)
        agent.run = tmux
        req = {"action": "prompt", "sid": "sid-200", "pid": 200, "pane": "%0", "text": "hi", "req": "r1"}
        with patch.object(ra, "DELIVERY_WAIT", 0.0):
            self.assertEqual(ra.send(agent, dict(req), sleep=lambda s: None)["reason"], "session_not_found")
            req["remember"] = {"pid": 200, "sid": "sid-200", "cwd": "/hm/x/p", "kind": "interactive",
                               "tmux": "work:@0.%0", "procStart": 5555}
            self.assertEqual(ra.send(agent, req, sleep=lambda s: None)["stage"], "submitted")
