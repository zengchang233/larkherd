"""Clusters (shared config, server ownership, hand-over) and their hardening:
fixed relay entrypoints, the gateway pause for gatectl approvals (one DM per gateway, one retry per 「好了」),
handing pictures and files over on stdin, the Mac front desk's requests to the server bridge, 「送达未知」."""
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

import ask  # noqa: E402
import clusters  # noqa: E402
import common  # noqa: E402
import filepush  # noqa: E402
import remote  # noqa: E402
import remote_agent as ra  # noqa: E402
import server_bridge as sb  # noqa: E402
import server_link  # noqa: E402
import server_macdesk as md  # noqa: E402
import server_relay as relay  # noqa: E402

NODES = ["node7", "node8", "node9"]
GW = {"ext1-ssh": "node7", "ext2-ssh": "node7"}
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 100


def spec(data, name="a.png", kind="image", shown=None):
    return {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "kind": kind,
            "shown": shown}


class Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.root = self.home / "server"

    def tearDown(self):
        self.tmp.cleanup()


# ---------------------------------------------------------------------------------------------- P0-1: entrypoints
class FixedEntrypointTests(Tmp):
    def _write_leader(self, node="node7", epoch="node7:1:ok"):
        import server_frontdesk_exec as sfx
        relay.private_dir(self.root)
        sfx.secure_write_atomic(
            self.root / "leader.json",
            (json.dumps({"version": 1, "node": node, "pid": os.getpid(), "epoch": epoch,
                         "since": time.time(), "active": True}) + "\n").encode("utf-8"),
            mode=0o600, check_parent_private=True,
        )
        relay.write_heartbeat(self.root, node, leader=True, bus="running")
        return epoch

    def _auth(self, me, spec_obj, *, hello=None, eof=True, body_len=0):
        import access_gate
        owned = {n: n for n in NODES}
        owned.update({"ext1": "ext1-ssh", "ext2": "ext2-ssh"})

        def _leader_ok(owner):
            return relay._check_admission_leader(self.root, owner, me=me, now=time.time())

        def _gate_paused(node):
            return bool(relay.Gate(self.root, node).paused())

        ok, dec, why = relay.authorize_request(
            spec_obj, hello, body_len,
            has_eof=eof, me=me,
            nodes=NODES, gateways=GW, owned_hosts=owned,
            frontdesk_node="node7",
            leader_check_fn=_leader_ok,
            gate_paused_fn=_gate_paused,
            gate_cmd_fn=access_gate.command,
        )
        if not ok:
            return {"ok": False, "reason": why}
        kind = dec["kind"]
        if kind == "agent":
            argv, prefix = ["AGENT"], b""
        elif kind == "ssh":
            argv = remote.command(dec["spec"]["target"])
            prefix = remote.payload((ROUTER / "remote_agent.py").read_bytes())
        elif kind == "gate":
            argv, prefix = dec["cmd"], b""
        else:
            argv, prefix = relay.entry_argv("frontdesk"), b""
        return {"ok": True, "argv": argv, "prefix": prefix, "decision": dec, "reason": ""}

    def _owner(self, epoch=None, node="node7"):
        return {"node": node, "pid": os.getpid(), "epoch": epoch}

    def test_only_named_kinds_run_and_never_code_from_the_folder(self):
        res = self._auth(
            "node7",
            {"version": 1, "kind": "agent", "owner": self._owner(None)},
            hello={"op": "hello", "mode": "probe", "label": "node7"},
            eof=True,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual((res["argv"], res["prefix"]), (["AGENT"], b""))
        # Kind-only spec (no version/owner), unknown kinds, bad ssh targets, and bad gate ops all fail closed
        for bad_spec, hello in (
            ({"kind": "agent"}, {"op": "hello", "mode": "probe"}),
            ({"version": 1, "kind": "python", "code": "print(1)", "owner": self._owner(None)}, None),
            ({"version": 1, "kind": "ssh", "target": "evil-host", "owner": self._owner(None)},
             {"op": "hello", "mode": "probe"}),
            ({"version": 1, "kind": "gate", "op": "login", "owner": self._owner(None)}, None),
        ):
            r = self._auth("node7", bad_spec, hello=hello, eof=True)
            self.assertFalse(r["ok"], bad_spec)
            self.assertTrue(r["reason"])

    def test_ssh_only_to_this_gateways_hosts_with_its_own_agent_copy(self):
        probe = {"op": "hello", "mode": "probe", "label": "ext2"}
        res = self._auth("node7", {"version": 1, "kind": "ssh", "target": "ext2-ssh", "owner": self._owner(None)},
                         hello=probe, eof=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["argv"], remote.command("ext2-ssh"))
        self.assertEqual(res["prefix"], remote.payload((ROUTER / "remote_agent.py").read_bytes()))
        denied = self._auth("node8", {"version": 1, "kind": "ssh", "target": "ext2-ssh", "owner": self._owner(None)},
                            hello=probe, eof=True)
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["reason"], "target_not_reached_from_here")

    def test_gate_only_the_configured_status_and_renew_commands(self):
        ep = self._write_leader("node7")
        # Gate renewal without epoch fails closed
        no_ep = self._auth("node7", {"version": 1, "kind": "gate", "op": "renew", "owner": self._owner(None)},
                           hello=None, eof=True)
        self.assertFalse(no_ep["ok"])
        # Valid epoch-bearing renew runs configured gatectl command
        ok = self._auth("node7", {"version": 1, "kind": "gate", "op": "renew", "owner": self._owner(ep)},
                        hello=None, eof=True)
        self.assertTrue(ok["ok"], ok)
        self.assertEqual(ok["argv"], ["gatectl", "renew"])
        # Extra args/cmd fields in spec.json must now be REJECTED
        extra = self._auth("node7", {"version": 1, "kind": "gate", "op": "renew", "args": ["--wait"], "cmd": ["sh"],
                                     "owner": self._owner(ep)}, hello=None, eof=True)
        self.assertFalse(extra["ok"])
        # Disallowed gate op rejected
        bad_op = self._auth("node7", {"version": 1, "kind": "gate", "op": "login", "owner": self._owner(ep)},
                            hello=None, eof=True)
        self.assertFalse(bad_op["ok"])
        import config
        with patch.object(config, "ACCESS_GATE", {}):  # no gate configured: nothing to run
            no_cfg = self._auth("node7", {"version": 1, "kind": "gate", "op": "renew", "owner": self._owner(ep)},
                                hello=None, eof=True)
        self.assertFalse(no_cfg["ok"])
        self.assertEqual(no_cfg["reason"], "gate_command_not_allowed")

    def test_stale_leader_epoch_and_paused_gateway_are_refused(self):
        self._write_leader("node8", epoch="node8:2:3")
        stale = self._auth("node7", {"version": 1, "kind": "agent", "owner": self._owner("node7:1:1")},
                           hello={"op": "hello", "mode": "probe", "label": "node7"}, eof=True)
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["reason"], "stale_leader")
        relay.Gate(self.root, "node7").pause("renew_required", "gatectl: renewal required: run gatectl renew")
        paused = self._auth("node7", {"version": 1, "kind": "ssh", "target": "ext1-ssh", "owner": self._owner(None)},
                            hello={"op": "hello", "mode": "probe", "label": "ext1"}, eof=True)
        self.assertFalse(paused["ok"])
        self.assertEqual(paused["reason"], "gateway_paused")

    def test_callers_payload_is_stripped_unknown_payload_refused(self):
        known = relay.known_payloads()
        agent = remote.payload((ROUTER / "remote_agent.py").read_bytes())
        self.assertEqual(relay.strip_payload(agent + b'{"op":"hello"}\n', known), ("agent", b'{"op":"hello"}\n'))
        # another version's (or anyone's) program is dropped, never run: the node starts its own entrypoint
        self.assertEqual(relay.strip_payload(remote.payload(b"print('evil')") + b"x", known), ("other", b"x"))
        self.assertEqual(relay.strip_payload(remote.MAGIC.encode() + b" 99 abc\nshort", known), ("refused", b""))
        self.assertEqual(relay.strip_payload(b'{"op":"hello"}\n', known), (None, b'{"op":"hello"}\n'))
        with self.assertRaises(ValueError):
            relay.FsProcess(self.root, "node8", initial=remote.MAGIC.encode() + b" 5 x\n", eof=True)
        p = relay.FsProcess(self.root, "node8", initial=remote.payload(b"print(1)") + b"HELLO\n", eof=True)
        conn = next((self.root / "nodes" / "node8" / "conn").iterdir())
        self.assertEqual((conn / "in").read_bytes(), b"HELLO\n")
        p.kill()

    def test_a_write_from_code_older_than_the_deploy_still_goes_through(self):
        calls = []

        def local_run(argv, **kw):
            calls.append((argv, kw["input"]))
            return subprocess.CompletedProcess(argv, 0, b"ok", b"")
        t = relay.Transport(self.root, "node8", NODES, gateways=GW, local_run=local_run)
        # Missing explicit mode fails closed (no protocol downgrade)
        res_bad = t.run(remote.command("node8"), input=remote.payload(b"# old") + b'{"op":"hello"}\n')
        self.assertEqual(res_bad.returncode, 125)
        self.assertEqual(calls, [])
        # Valid typed request after stripping old payload succeeds
        probe = b'{"op":"hello","mode":"probe","label":"node8"}\n'
        res_ok = t.run(remote.command("node8"), input=remote.payload(b"# the agent before this deploy") + probe)
        self.assertEqual(res_ok.returncode, 0)
        self.assertEqual(calls[0][0], relay.entry_argv("agent"))
        self.assertEqual(json.loads(calls[0][1].decode("utf-8")), {"op": "hello", "mode": "probe", "label": "node8"})

    def test_route_names_only_the_agent_or_ssh_through_the_gateway(self):
        self.assertEqual(relay.route(remote.command("node8"), NODES, GW), ("agent", "node8", None))
        self.assertEqual(relay.route(remote.command("ext1-ssh"), NODES, GW),
                         ("ssh", "node7", "ext1-ssh"))
        with self.assertRaises(ValueError):
            relay.route(["bash", "-c", "id"], NODES, GW)
        with self.assertRaises(ValueError):
            relay.route(remote.command("elsewhere"), NODES, GW)

    def test_folder_spec_always_written_with_its_owner(self):
        p = relay.FsProcess(self.root, "node8", spec={"kind": "frontdesk"}, epoch="node7:1:1")
        conn = next((self.root / "nodes" / "node8" / "conn").iterdir())
        s = json.loads((conn / "spec.json").read_text())
        self.assertEqual(s["kind"], "frontdesk")
        self.assertEqual(s["owner"]["epoch"], "node7:1:1")
        self.assertEqual(s["owner"]["pid"], os.getpid())
        p.kill()


# ------------------------------------------------------------------------------------------- P0-3: the gateway
class GateTests(Tmp):
    LINE = "gatectl: approval required: https://access.example/ui/approve/abc code WXYZ"

    def test_first_refusal_pauses_notice_once_then_line_is_dropped(self):
        g = relay.Gate(self.root, "node7")
        self.assertTrue(g.pause("approval_required", self.LINE))
        self.assertFalse(g.pause("renew_required", "gatectl: other"))
        self.assertEqual(g.paused(), "approval_required")
        self.assertEqual(g.take_notice(), {"kind": "approval_required", "line": self.LINE})
        self.assertIsNone(g.take_notice())
        self.assertNotIn("WXYZ", (self.root / "gateways" / "node7.json").read_text())
        self.assertTrue(g.clear())
        self.assertIsNone(g.paused())

    def test_paused_gateway_starts_nothing_and_a_refusal_pauses_it(self):
        calls = []

        def local_run(argv, **kw):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 255, b"", (self.LINE + "\n").encode())
        t = relay.Transport(self.root, "node7", NODES, gateways=GW, local_run=local_run)
        probe = b'{"op":"hello","mode":"probe"}\n'
        res = t.run(remote.command("ext1-ssh"), input=probe, timeout=5)
        self.assertEqual(len(calls), 1)
        self.assertEqual(relay.Gate(self.root, "node7").paused(), "approval_required")
        res = t.run(remote.command("ext2-ssh"), input=probe, timeout=5)
        self.assertEqual(len(calls), 1)  # nothing started: no new approval request
        self.assertEqual(res.returncode, 125)
        self.assertIsNone(remote.classify(res.returncode, res.stderr.decode())[0])
        with self.assertRaises(relay.GatePaused):
            t.popen(remote.command("ext1-ssh"))

    def test_relay_refusal_code_is_not_a_gate_refusal(self):
        self.assertIsNone(remote.classify(125, "relay: refused (expired)")[0])


class FakeProc:
    def __init__(self, err=b"", out=b'{"ev":"hello"}\n'):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(out)
        self.stderr = io.BytesIO(err)
        self.returncode = 255

    def wait(self, timeout=None):
        return self.returncode

    def poll(self):
        return self.returncode

    def kill(self):
        pass


class ApprovalFlowTests(Tmp):
    """A refusal stops both hosts behind node7, one DM, nothing on a timer; 「好了」: exactly one more try each."""

    def link(self, label, target, events, popen, waits):
        logs, n = [], [0]

        def wait(seconds):
            n[0] += 1
            if n[0] >= waits:
                lk.stop.set()
        lk = remote.HostLink(label, target, lambda lb, ev: events.append((lb, ev)), logs.append, popen=popen,
                             whoami=lambda: sb.approval_token(self.root), wait=wait, renew_retry=None,
                             gate=relay.gate_for(self.root, GW, target))
        return lk, logs

    def test_refusal_pauses_the_gateway_and_never_retries_by_itself(self):
        line = b"gatectl: renewal required: run gatectl renew (7 days)\n"
        events = []
        lk, logs = self.link("ext1", "ext1-ssh", events, lambda *a, **k: FakeProc(line), waits=8)
        lk.run()
        self.assertEqual(lk.stats["connects"], 1)
        refused = [ev for _, ev in events if ev["ev"] == "refused"]
        self.assertEqual(refused[0]["notify"], False)  # the leader DMs, once per gateway
        self.assertNotIn("7 days", " ".join(logs))  # the printed line stays out of logs
        self.assertEqual(relay.Gate(self.root, "node7").paused(), "renew_required")
        # the other host behind the same gateway does not even connect
        events2 = []
        started = []
        lk2, _ = self.link("ext2", "ext2-ssh", events2,
                           lambda *a, **k: started.append(1) or FakeProc(line), waits=3)
        lk2.run()
        self.assertEqual(started, [])
        self.assertEqual(lk2.stats["state"], "refused:renew_required")

    def test_reply_retries_exactly_once(self):
        line = b"gatectl: approval required: https://x/approve/1 code AAAA\n"
        events, n = [], [0]

        def popen(*a, **k):
            n[0] += 1
            return FakeProc(line)

        def wait(seconds):
            wait.calls += 1
            if wait.calls == 2:  # the person replies 「好了」 while the link waits
                sb.bump_approval(self.root)
            if wait.calls >= 10:
                lk.stop.set()
        wait.calls = 0
        with patch.object(sb, "gateway_nodes", return_value=["node7"]):
            lk = remote.HostLink("ext1", "ext1-ssh", lambda lb, ev: events.append(ev), lambda m: None,
                                 popen=popen, whoami=lambda: sb.approval_token(self.root), wait=wait,
                                 renew_retry=None, gate=relay.gate_for(self.root, GW, "ext1-ssh"))
            lk.run()
        self.assertEqual(n[0], 2)  # the first try, and one more after the reply; then it waits again
        self.assertEqual(relay.Gate(self.root, "node7").paused(), "approval_required")

    def test_leader_dms_each_pause_once_with_the_line_as_printed(self):
        said = []
        leader = sb.Leader.__new__(sb.Leader)
        leader.root, leader.log, leader.say = self.root, lambda m: None, said.append
        line = "gatectl: approval required: https://access.example/ui/approve/xyz code QWER-1234"
        relay.Gate(self.root, "node7").pause("approval_required", line)
        with patch.object(sb, "gateway_nodes", return_value=["node7"]), \
                patch.object(sb, "hosts_behind", return_value=["ext1", "ext2"]):
            leader.gate_notices()
            leader.gate_notices()
        self.assertEqual(len(said), 1)
        self.assertIn(line, said[0])
        self.assertIn("ext1、ext2", said[0])
        self.assertIn("好了", said[0])

    def test_reply_words_only_count_while_something_waits(self):
        leader = sb.Leader.__new__(sb.Leader)
        said, queued = [], []
        leader.root, leader.say, leader.gm = self.root, said.append, None
        leader.enqueue = lambda text, mid, prefix="": queued.append(text)
        leader.dm_files = type("D", (), {"with_pending": staticmethod(lambda raw: raw)})()
        leader.dm_quotes = type("Q", (), {"context": staticmethod(lambda text, parent=None: text)})()
        leader.owner = "ou_x"
        with patch.object(sb, "gateway_nodes", return_value=["node7"]), \
                patch.object(sb, "hosts_behind", return_value=["ext1"]):
            leader.handle_dm("m1", "text", "好了")
            self.assertEqual(queued, ["好了"])  # nothing waits: an ordinary message for the front desk
            relay.Gate(self.root, "node7").pause("renew_required", "gatectl: x")
            leader.handle_dm("m2", "text", "好了")
        self.assertIsNone(relay.Gate(self.root, "node7").paused())
        self.assertEqual(sb.approval_token(self.root), "n1")
        self.assertIn("只试这一次", said[-1])

    def test_no_gate_call_from_the_leader(self):
        with patch.object(remote, "gate_auth_time", side_effect=AssertionError("gatectl called")):
            self.assertEqual(sb.approval_token(self.root), "n0")


# ------------------------------------------------------------------------------- P1-6: files over ssh stdin
class StoreFilesTests(Tmp):
    def test_stores_checked_bytes_privately(self):
        doc = b"%PDF-1.4 hello"
        res = ra.store_files(str(self.home), {"day": "20261126", "files": [spec(PNG), spec(doc, "r.pdf", "file",
                                                                                            "报告 (1).pdf")]},
                             io.BytesIO(PNG + doc))
        self.assertTrue(res["ok"], res)
        p = Path(res["entries"][0]["path"])
        self.assertEqual(p.read_bytes(), PNG)
        self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual(p.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(res["entries"][1]["name"], "报告 (1).pdf")
        again = ra.store_files(str(self.home), {"day": "20261126", "files": [spec(PNG)]}, io.BytesIO(PNG))
        self.assertTrue(again["ok"])  # the same bytes handed over again: reused
        other = ra.store_files(str(self.home), {"day": "20261126", "files": [spec(PNG + b"!")]},
                               io.BytesIO(PNG + b"!"))
        self.assertEqual(other["reason"], "file_exists")

    def test_refusals_leave_nothing_behind(self):
        cases = [
            ({"day": "20261126", "files": [spec(PNG, "a.png"), spec(b"zz", "b.png")]}, PNG + b"zy", "bad_bytes"),
            ({"day": "20261126", "files": [spec(PNG, "a.png"), spec(b"zz", "b.png")]}, PNG + b"z", "bad_bytes"),
            ({"day": "20261126", "files": [spec(b"\x7fELF....", "x.bin", "file")]}, b"\x7fELF....",
             "file_refused:executable"),
            ({"day": "20261126", "files": [spec(b"MZ\x90\x00", "setup.exe", "file")]}, b"MZ\x90\x00",
             "file_refused:blocked"),
            ({"day": "20261126", "files": [spec(b"MZ\x90\x00", "a.png")]}, b"MZ\x90\x00", "file_refused:executable"),
            ({"day": "20261126", "files": [spec(PNG, "../a.png")]}, PNG, "bad_file_spec"),
            ({"day": "20261126", "files": [spec(PNG, f"{i}.png") for i in range(10)]}, PNG * 10, "too_many_files"),
            ({"day": "../x", "files": [spec(PNG)]}, PNG, "bad_day"),
            ({"day": "20261126", "files": [dict(spec(PNG), size=ra.FILE_CAP + 1)]}, PNG, "bad_file_spec"),
            ({"day": "20261126", "files": [dict(spec(PNG, "a.pdf", "file"), size=ra.FILE_CAP + 1)]}, PNG,
             "bad_file_spec"),
        ]
        for req, data, why in cases:
            res = ra.store_files(str(self.home), req, io.BytesIO(data))
            self.assertFalse(res["ok"])
            self.assertTrue(res["reason"].startswith(why), (why, res))
            inbox = self.home / ra.INBOX_DIR
            self.assertEqual([p for p in inbox.rglob("*") if p.is_file()] if inbox.exists() else [], [])

    def test_stored_entries_are_checked_before_their_paths_are_typed(self):
        res = ra.store_files(str(self.home), {"day": "20261126", "files": [spec(PNG)]}, io.BytesIO(PNG))
        e = res["entries"]
        self.assertEqual(ra.stored_attachments(str(self.home), e)[1], None)
        self.assertEqual(ra.stored_attachments(str(self.home), [dict(e[0], size=1)])[1], "bad_stored_file")
        outside = self.home / "x.png"
        outside.write_bytes(PNG)
        self.assertEqual(ra.stored_attachments(str(self.home), [dict(e[0], path=str(outside))])[1],
                         "bad_stored_file")

    def test_push_sends_hello_then_raw_bytes(self):
        f = self.home / "om_1-1.png"
        f.write_bytes(PNG)
        got = {}

        def run(cmd, input=None, **kw):
            got["cmd"], got["input"] = cmd, input
            body = input[len(remote.payload()):]
            hello, rest = body.split(b"\n", 1)
            res = ra.store_files(str(self.home / "cluster-b"), json.loads(hello), io.BytesIO(rest))
            return subprocess.CompletedProcess(cmd, 0, (json.dumps(dict(res, ev="result")) + "\n").encode(), b"")
        entries, why = filepush.push(run, "ext1-ssh", [{"path": str(f), "kind": "image"}],
                                     day="20261126")
        self.assertIsNone(why)
        self.assertEqual(got["cmd"], remote.command("ext1-ssh"))
        self.assertTrue(got["input"].endswith(PNG))  # raw, not JSON-in-JSON
        self.assertTrue(entries[0]["path"].startswith(str(self.home / "cluster-b" / ra.INBOX_DIR)))

    def test_push_reports_a_gate_refusal(self):
        f = self.home / "a.png"
        f.write_bytes(PNG)
        run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 255, b"", b"gatectl: renewal required: run gatectl renew\n")
        self.assertEqual(filepush.push(run, "t", [{"path": str(f), "kind": "image"}])[1], "gate:renew_required")

    def test_send_types_stored_paths_with_the_note(self):
        res = ra.store_files(str(self.home), {"day": "20261126", "files": [spec(PNG)]}, io.BytesIO(PNG))
        got, why = ra.stored_attachments(str(self.home), res["entries"])
        self.assertIsNone(why)
        self.assertEqual(got[0]["path"], res["entries"][0]["path"])


class FetchAndPushTests(Tmp):
    def test_outside_files_are_fetched_on_the_server_pushed_and_the_transit_copy_removed(self):
        import remote_backend as rb
        backend = rb.RemoteBackend.__new__(rb.RemoteBackend)
        backend.hosts = {"ext1": "ext1-ssh"}
        pushed = {}

        def fake_fetch(home, refs, urlopen=None, now=None, which=None, inbox=None):
            pushed["which"], pushed["inbox"] = which, inbox
            os.makedirs(inbox, exist_ok=True)
            p = Path(inbox) / "om_1-1.png"
            p.write_bytes(PNG)
            return [{"path": str(p), "kind": "image", "name": None, "size": len(PNG)}], None

        def fake_push(run, target, items, label=None, day=None):
            pushed["target"], pushed["items"] = target, items
            return [{"path": "/hm/u/.lark-inbox/20261126/om_1-1.png", "kind": "image", "size": len(PNG)}], None
        with patch.object(Path, "home", return_value=self.home), patch.object(ra, "fetch_attachments", fake_fetch), \
                patch.object(filepush, "push", fake_push):
            backend.run = None
            entries = backend.fetch_and_push("ext1", [{"message_id": "om_1", "file_key": "k", "index": 1,
                                                          "day": "20261126"}])
        self.assertEqual(pushed["which"], "server")
        self.assertEqual(pushed["target"], "ext1-ssh")
        self.assertFalse(Path(pushed["inbox"]).exists())
        self.assertEqual(entries[0]["path"], "/hm/u/.lark-inbox/20261126/om_1-1.png")


# --------------------------------------------------------------------------------- the Mac -> server requests
class ServerRequestTests(Tmp):
    def test_files_stored_privately_handed_to_mac_request_then_removed(self):
        code = self.home / ra.SERVER_CODE
        code.mkdir(parents=True)
        (code / "server_bridge.py").write_text("")
        seen = {}

        def run(argv, input=None, **kw):
            payload = json.loads(input)
            seen["argv"], seen["payload"] = argv, payload
            seen["bytes"] = Path(payload["files"][0]["path"]).read_bytes()
            seen["mode"] = Path(payload["files"][0]["path"]).parent.stat().st_mode & 0o777
            return subprocess.CompletedProcess(argv, 0, b'{"ok": true, "outcome": "delivered"}\n', b"")
        hello = {"rid": "0123456789ab", "request": {"kind": "ask", "to": "node8/x"}, "files": [spec(PNG)]}
        out = ra.server_request(str(self.home), hello, io.BytesIO(PNG), run=run)
        self.assertEqual(out["outcome"], "delivered")
        self.assertEqual(seen["argv"][1:], [str(code / "server_bridge.py"), "mac-request"])
        self.assertEqual(seen["bytes"], PNG)
        self.assertEqual(seen["mode"], 0o700)
        self.assertFalse(Path(seen["payload"]["files"][0]["path"]).parent.exists())

    def test_bad_requests(self):
        self.assertEqual(ra.server_request(str(self.home), {"rid": "../x", "request": {}}, io.BytesIO())["reason"],
                         "bad_request")
        self.assertEqual(ra.server_request(str(self.home), {"rid": "0123456789ab", "request": {}},
                                           io.BytesIO())["reason"], "server_bridge_not_deployed")


class ServerLinkTests(Tmp):
    def test_falls_back_to_the_next_node_but_not_after_a_gate_refusal(self):
        tried = []

        def run(cmd, **kw):
            tried.append(cmd[3])
            if cmd[3] == "node7-ssh":
                raise subprocess.TimeoutExpired(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0, b'{"ev": "result", "ok": true, "text": "list"}\n', b"")
        out = server_link.request({"kind": "sessions"}, run=run, targets=["node7-ssh", "node8-ssh"])
        self.assertEqual((out["ok"], out["via"]), (True, "node8-ssh"))
        tried.clear()
        refuse = lambda cmd, **kw: (tried.append(cmd[3]), subprocess.CompletedProcess(
            cmd, 255, b"", b"gatectl: renewal required: run gatectl renew\n"))[1]
        out = server_link.request({"kind": "sessions"}, run=refuse, targets=["node7-ssh", "node8-ssh"])
        self.assertEqual(out["reason"], "gate:renew_required")
        self.assertEqual(tried, ["node7-ssh"])

    def test_attachment_bytes_follow_the_hello(self):
        f = self.home / "a.png"
        f.write_bytes(PNG)
        got = {}

        def run(cmd, input=None, **kw):
            got["input"] = input
            return subprocess.CompletedProcess(cmd, 0, b'{"ev": "result", "ok": true}\n', b"")
        server_link.request({"kind": "ask", "to": "ext1/x"}, files=[{"path": str(f), "kind": "image"}], run=run,
                            targets=["node7-ssh"])
        body = got["input"][len(remote.payload()):]
        hello, rest = body.split(b"\n", 1)
        self.assertEqual(json.loads(hello)["files"][0]["sha256"], hashlib.sha256(PNG).hexdigest())
        self.assertEqual(rest, PNG)
        link = self.home / "l.png"
        link.symlink_to(f)
        self.assertTrue(server_link.request({"kind": "ask"}, files=[{"path": str(link)}], run=run,
                                            targets=["x"])["reason"].startswith("bad_local_file"))

    def test_owner_from_clusters(self):
        with patch.object(clusters, "owner_of", side_effect=lambda h: {"node8": "server", "ext1": "mac"}[h]):
            self.assertTrue(server_link.owned_by_server("node8/x"))
            self.assertFalse(server_link.owned_by_server("ext1/x"))


class MacDeskTests(Tmp):
    def setUp(self):
        super().setUp()
        self.sessions = self.home / "sessions.json"
        self.groups = self.home / "groups.json"
        common.write_json(self.groups, {"groups": {"ext1/t": {"status": "active", "chat_id": "oc_1"},
                                                   "node8/t": {"status": "active", "chat_id": "oc_2"}}})
        self.rows = [{"key": "ext1/t", "sid": "s1", "group": "active", "input": True},
                     {"key": "node8/t", "sid": "s2", "group": "active", "input": True},
                     {"key": "ext1/closed", "sid": "s3", "group": "active", "input": False}]
        common.write_json(self.sessions, {"at": time.time(), "sessions": self.rows})
        self.p = [patch.object(Path, "home", return_value=self.home),
                  patch.object(md, "SESSIONS", self.sessions), patch.object(md, "GROUPS", self.groups),
                  patch.object(md, "_owned", side_effect=lambda h: h in ("ext1", "node8")),
                  patch.object(ask, "ASKS", self.home / "asks")]
        for p in self.p:
            p.start()

    def tearDown(self):
        for p in self.p:
            p.stop()
        super().tearDown()

    def incoming(self, rid="0123456789ab"):
        d = self.home / ".cache" / "lark-bridge" / "server" / "incoming" / rid
        d.mkdir(parents=True, exist_ok=True)
        for p in (self.home / ".cache" / "lark-bridge",
                  self.home / ".cache" / "lark-bridge" / "server",
                  self.home / ".cache" / "lark-bridge" / "server" / "incoming",
                  d):
            os.chmod(p, 0o700)
        f = d / "a.png"
        f.write_bytes(PNG)
        os.chmod(f, 0o600)
        return [{"path": str(f), "kind": "image", "name": None, "size": len(PNG)}]

    def test_checks_before_anything(self):
        rid = "0123456789ab"
        self.assertEqual(md.ask({"to": "ext2/t"}, [], "bad")["reason"], "bad_rid")
        self.assertEqual(md.ask({"to": "ext2/t"}, [], rid)["reason"], "not_owned_by_server")
        self.assertEqual(md.ask({"to": "ext1/none"}, [], rid)["reason"], "no_such_session")
        self.assertEqual(md.ask({"to": "ext1/t", "sid": "other"}, [], rid)["reason"], "session_changed")
        common.write_json(self.sessions, {"at": time.time() - 999, "sessions": self.rows})
        self.assertEqual(md.ask({"to": "ext1/t"}, [], rid)["reason"], "session_list_stale")

    def test_dispatch_with_a_picture_to_an_outside_host_goes_over_the_gateway_and_is_posted(self):
        pushed, sent = {}, []

        def push(run, target, items, label=None, day=None):
            pushed["target"] = target
            pushed["names"] = [Path(i["path"]).name for i in items]
            return [{"path": "/ext/home/.lark-inbox/20261126/" + pushed["names"][0], "kind": "image",
                     "size": len(PNG)}], None
        with patch.object(filepush, "push", push), \
                patch.object(clusters, "safe_hosts", return_value={"ext1": "ext1-ssh"}), \
                patch.object(clusters, "safe_server_nodes", return_value={"node8": "h"}), \
                patch.object(ask, "wait_outcome", return_value="delivered"), \
                patch.object(common, "send", lambda text, **kw: sent.append((text, kw))):
            out = md.ask({"to": "ext1/t", "text": "看图", "quote": "帮我看这张图"}, self.incoming(), "0123456789ab",
                         transport=type("T", (), {"run": None})(), send_image=lambda chat, path: (False, "im:resource"))
        self.assertEqual(pushed["target"], "ext1-ssh")
        self.assertEqual(pushed["names"], ["mac-0123456789ab-1.png"])
        req = json.loads(next((self.home / "asks").glob("*.json")).read_text())
        self.assertEqual(req["from"], "Mac 前台")
        self.assertEqual(req["quote"], "帮我看这张图")
        self.assertIn("/ext/home/.lark-inbox/20261126/mac-0123456789ab-1.png", req["text"])
        self.assertEqual(out["pictures"]["error"], "im:resource")
        self.assertEqual(sent, [("📎 附 1 张图（已存到 ext1）", {"chat_id": "oc_1"})])

    def test_server_node_target_gets_a_local_copy_in_its_inbox(self):
        with patch.object(Path, "home", return_value=self.home), \
                patch.object(clusters, "safe_server_nodes", return_value={"node8": "h"}), \
                patch.object(ask, "wait_outcome", return_value="delivered"):
            out = md.ask({"to": "node8/t", "text": "看图"}, self.incoming(), "0123456789ab",
                         send_image=lambda chat, path: (True, None))
        p = Path(out["files"][0])
        self.assertEqual(p.parent.parent, self.home / ra.INBOX_DIR)
        self.assertEqual(p.read_bytes(), PNG)
        self.assertEqual(out["pictures"]["posted"], 1)

    def test_closed_input_keeps_the_files_and_lets_the_group_refuse(self):
        with patch.object(ask, "wait_outcome", return_value="refused:remote_read_only"), \
                patch.object(filepush, "push", side_effect=AssertionError("pushed")):
            out = md.ask({"to": "ext1/closed", "text": "x"}, self.incoming(), "0123456789ab")
        self.assertEqual(out["outcome"], "refused:remote_read_only")
        self.assertFalse(out["ok"])


class MacForwardTests(Tmp):
    def test_front_desk_dispatch_to_a_server_host_is_forwarded(self):
        sent = {}

        def request(req, files=()):
            sent["req"], sent["files"] = req, files
            return {"ok": True, "outcome": "delivered"}
        a = type("A", (), {"to": "ext1/t", "text": "做事", "quote": "原话", "info": False, "exit": False,
                           "image": []})()
        buf = io.StringIO()
        with patch("sys.stdout", buf):
            rc = ask.forward(a, request=request)
        self.assertEqual(rc, 0)
        self.assertEqual(sent["req"], {"kind": "ask", "to": "ext1/t", "text": "做事", "quote": "原话",
                                       "info": False, "exit": False})
        self.assertTrue(json.loads(buf.getvalue())["via_server"])
        a.image = [str(self.home / "elsewhere.png")]  # not one of the bridge's inbox copies
        with patch("sys.stdout", io.StringIO()):
            self.assertEqual(ask.forward(a, request=request), 2)


# ------------------------------------------------------------------------------- P1-5: leader loss, P1-4: hash
class UnknownDeliveryTests(Tmp):
    def test_an_ask_caught_mid_typing_is_reported_not_retyped(self):
        import groups
        gm = groups.GroupManager.__new__(groups.GroupManager)
        gm.asks_dir = self.home / "asks"
        gm.asks_dir.mkdir()
        posted = []
        gm.by_name = lambda name: ("k", {"chat_id": "oc"})
        gm._post = lambda g, text, **kw: posted.append(text)
        gm._ask = lambda req: (_ for _ in ()).throw(AssertionError("typed again"))
        gm.clock = time.time
        common.write_json(gm.asks_dir / "1-a.json", {"id": "1-a", "to": "ext1/t", "text": "x", "typing": True})
        gm.asks()
        done = json.loads((gm.asks_dir / "done" / "1-a.json").read_text())
        self.assertEqual(done["outcome"], "unknown_delivery")
        self.assertIn("送达未知", posted[0])

    def test_typing_mark_is_on_disk_before_delivery(self):
        import groups
        gm = groups.GroupManager.__new__(groups.GroupManager)
        path = self.home / "r.json"
        gm._typing_path = path
        req = {"id": "r"}
        gm._mark_typing(req)
        self.assertTrue(json.loads(path.read_text())["typing"])


class NeverSilentTests(Tmp):
    def test_a_group_message_that_fails_is_answered_in_its_group(self):
        import queue
        leader = sb.Leader.__new__(sb.Leader)
        leader.stop, leader.work, leader.log = threading.Event(), queue.Queue(), lambda m: None

        class GM:
            def handle(self, ev):
                leader.stop.set()
                raise ValueError("unknown payload")
        leader.gm = GM()
        leader.work.put({"chat_id": "oc_g", "message_id": "om_1"})
        sent = []
        with patch.object(common, "send", lambda text, **kw: sent.append((text, kw))):
            leader.group_worker()
        self.assertEqual(sent[0][1], {"chat_id": "oc_g"})
        self.assertIn("没有打进会话，请重发", sent[0][0])


class TrustQuestionTests(unittest.TestCase):
    SCREEN = """ Accessing workspace:

 /tmp/lark-bridge-tests-10010/ct-d-claude

 Quick safety check: Is this a project you created or one you trust? (Like your own code, a well-known open source
 project, or work from your team). If not, take a moment to review what's in this folder first.

 Claude Code'll be able to read, edit, and execute files here.

 Security guide

 ❯ No, exit
   Yes, I trust this folder

 Enter to confirm · Esc to cancel"""

    def test_new_claude_trust_layout_is_answered_for_its_own_folder_only(self):
        self.assertEqual(ra.trust_answer(self.SCREEN, "/tmp/lark-bridge-tests-10010/ct-d-claude"), ["down", "enter"])
        self.assertIsNone(ra.trust_answer(self.SCREEN, "/tmp/lark-bridge-tests-10010/other"))
        other = self.SCREEN.replace("Yes, I trust this folder", "Yes, and run the hooks too")
        self.assertIsNone(ra.trust_answer(other, "/tmp/lark-bridge-tests-10010/ct-d-claude"))


class ClustersHashTests(Tmp):
    def test_live_nodes_must_agree(self):
        relay.write_heartbeat(self.root, "node7", clusters=relay.clusters_hash())
        relay.write_heartbeat(self.root, "node8", clusters=relay.clusters_hash())
        self.assertEqual(relay.clusters_agree(self.root, NODES), [])
        relay.write_heartbeat(self.root, "node9")  # old code: no hash
        self.assertEqual(relay.clusters_agree(self.root, NODES), ["node9"])


class QueuedTurnsTests(Tmp):
    def test_accepted_turns_are_on_disk_until_they_start(self):
        import server_frontdesk_exec as sfx
        lb = self.home / ".config" / "lark-bridge"
        lb.mkdir(parents=True, exist_ok=True)
        os.chmod(lb, 0o700)
        sfx.secure_write_atomic(
            lb / "server-owner.json",
            (json.dumps({"version": 1, "open_id": "ou_me", "chat_id": "oc_dm", "paired_at": 1000}) + "\n").encode(),
            mode=0o600, check_parent_private=True,
        )
        stop = threading.Event()
        state_file = self.home / "state.json"
        leader = sb.Leader(
            "node7", NODES, self.root, stop=stop, transport=None, log=lambda m: None, home=self.home,
            state_path=state_file,
            groups_store=self.home / "groups.json",
            remote_state_path=self.home / "remote_state.json",
            style_state_path=self.home / "group_style.json",
        )
        leader.say = leader.say_fd = lambda *a, **k: None
        leader.claim()
        try:
            self.assertTrue(leader.enqueue("帮我做事", "om_1"))
            on_disk = json.loads(state_file.read_text())
            self.assertEqual(on_disk["queued"][0]["mid"], "om_1")
            # Supersede epoch: subsequent enqueue must fail without mutating disk
            sfx.secure_write_atomic(
                self.root / "leader.json",
                (json.dumps({"version": 1, "node": "node8", "pid": os.getpid(), "epoch": "node8:9:other",
                             "since": time.time(), "active": True}) + "\n").encode("utf-8"),
                mode=0o600, check_parent_private=True,
            )
            self.assertFalse(leader.enqueue("过期任务", "om_2"))
            self.assertEqual(len(json.loads(state_file.read_text())["queued"]), 1)
        finally:
            leader.quiesce()


if __name__ == "__main__":
    unittest.main()
