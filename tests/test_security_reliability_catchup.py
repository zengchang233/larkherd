"""Deterministic reliability, catch-up pagination, replay-refusal, and transport tests."""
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

import access_gate  # noqa: E402
import bridge  # noqa: E402
import common  # noqa: E402
import frontdesk_engine as fde  # noqa: E402
import groups  # noqa: E402
import levels  # noqa: E402
import quota  # noqa: E402
import remote  # noqa: E402
import remote_agent  # noqa: E402
import rules  # noqa: E402
import server_bridge as sb  # noqa: E402
import server_frontdesk_exec as sfx  # noqa: E402
import server_link  # noqa: E402
import server_relay as sr  # noqa: E402
import service  # noqa: E402
import transcript  # noqa: E402
import test_layer2 as L2  # noqa: E402


class TranscriptReliabilityTests(unittest.TestCase):
    def test_tail_skips_oversized_line_over_4mib_and_reads_following_entries(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "big.jsonl"
            big_payload = "x" * ((4 << 20) + 1024)
            line1 = json.dumps({"type": "user", "message": {"content": "before"}}) + "\n"
            oversized = json.dumps({"type": "user", "message": {"content": big_payload}}) + "\n"
            line3 = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "after"}]}}) + "\n"
            p.write_bytes(line1.encode() + oversized.encode() + line3.encode())

            tail = transcript.Tail(p, 0)
            first = tail.read()
            self.assertEqual([e["type"] for e in first], ["user"])
            self.assertEqual(tail.skipped_oversized, 0)

            second = tail.read()
            self.assertEqual([e["type"] for e in second], ["assistant"])
            self.assertEqual(tail.skipped_oversized, 1)
            self.assertEqual(tail.offset, p.stat().st_size)

            # A trailing <4 MiB half-line must still wait for its newline.
            with open(p, "ab") as f:
                f.write(b'{"type":"system"')
            self.assertEqual(tail.read(), [])
            with open(p, "ab") as f:
                f.write(b',"subtype":"turn_duration"}\n')
            third = tail.read()
            self.assertEqual(len(third), 1)
            self.assertEqual(third[0]["subtype"], "turn_duration")

    def test_entry_time_parses_9_digit_nanoseconds_and_offsets(self):
        t_ns = transcript.entry_time({"timestamp": "2026-11-20T05:38:56.123456789Z"})
        t_us = transcript.entry_time({"timestamp": "2026-11-20T05:38:56.123456Z"})
        self.assertIsNotNone(t_ns)
        self.assertAlmostEqual(t_ns, t_us, places=6)

        # Truncate rather than rounding .999999999 into second 60.
        t_edge = transcript.entry_time({"created_at": "2026-11-20T05:38:59.999999999Z"})
        self.assertIsNotNone(t_edge)

        t_off_colon = transcript.entry_time({"timestamp": "2026-11-20T13:38:56.123456789+08:00"})
        t_off_plain = transcript.entry_time({"timestamp": "2026-11-20T13:38:56.123456789+0800"})
        self.assertAlmostEqual(t_off_colon, t_ns, places=6)
        self.assertAlmostEqual(t_off_plain, t_ns, places=6)

        t_sec = transcript.entry_time({"timestamp": "2026-11-20T05:38:56Z"})
        self.assertIsNotNone(t_sec)
        self.assertAlmostEqual(t_ns - t_sec, 0.123456, places=6)

        # Invalid or naive timestamps still return None.
        self.assertIsNone(transcript.entry_time({"timestamp": "2026-11-20T05:38:56"}))
        self.assertIsNone(transcript.entry_time({"timestamp": "2026-13-99T05:38:56Z"}))
        self.assertIsNone(transcript.entry_time({"timestamp": 12345}))

    def test_claude_turn_tracker_no_empty_turn_after_api_error_or_idle(self):
        tr = transcript.TurnTracker()
        # Idle orphan turn_duration must not emit an empty turn.
        self.assertIsNone(tr.feed({"type": "system", "subtype": "turn_duration"}))

        tr.feed({"type": "user", "message": {"content": "run"}, "timestamp": "2026-11-20T05:00:00Z"})
        err_turn = tr.feed({
            "type": "assistant",
            "isApiErrorMessage": True,
            "message": {"content": [{"type": "text", "text": "API Error: ECONNRESET"}]},
        })
        self.assertIsNotNone(err_turn)
        self.assertTrue(err_turn.error)
        # Trailing turn_duration emitted after isApiErrorMessage must be ignored.
        self.assertIsNone(tr.feed({"type": "system", "subtype": "turn_duration"}))

    def test_claude_turn_tracker_interrupt_prevents_cross_talk(self):
        for interrupt_entry in (
            {"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result",
                                                      "content": "[Request interrupted by user for tool use]"}]}},
        ):
            for projected in (False, True):
                tr = transcript.TurnTracker()
                seq = [
                    {"type": "user", "timestamp": "2026-11-20T05:00:00Z", "turnOrigin": "human",
                     "message": {"content": "old aborted task"}},
                    {"type": "assistant", "timestamp": "2026-11-20T05:00:01Z",
                     "message": {"content": [{"type": "text", "text": "partial stale output"}]}},
                    interrupt_entry,
                    {"type": "user", "timestamp": "2026-11-20T05:01:00Z", "turnOrigin": "human",
                     "message": {"content": "new clean task"}},
                    {"type": "assistant", "timestamp": "2026-11-20T05:01:02Z",
                     "message": {"content": [{"type": "text", "text": "fresh answer"}]}},
                    {"type": "system", "subtype": "turn_duration", "timestamp": "2026-11-20T05:01:03Z"},
                ]
                turns = []
                for e in seq:
                    ev = remote_agent.project(e) if projected else e
                    if ev is not None:
                        t = tr.feed(ev)
                        if t is not None:
                            turns.append(t)
                self.assertEqual(len(turns), 1)
                self.assertEqual(turns[0].prompt, "new clean task")
                self.assertEqual(turns[0].prompts, ["new clean task"])
                self.assertEqual(turns[0].reply, "fresh answer")
                self.assertNotIn("partial stale output", turns[0].reply)

    def test_codex_and_agy_trackers_reset_cleanly_on_new_turn_boundaries(self):
        # Codex: orphan turn_aborted / empty task_complete ignored; stale active turn reset on new task_started.
        cx = transcript.CodexTracker()
        self.assertIsNone(cx.feed({"type": "event_msg", "payload": {"type": "turn_aborted"}}))
        self.assertIsNone(cx.feed({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": ""}}))
        cx.feed({"type": "event_msg", "timestamp": "2026-11-20T05:00:00Z", "payload": {"type": "task_started"}})
        cx.feed({"type": "event_msg", "payload": {"type": "user_message", "message": "abandoned codex prompt"}})
        cx.feed({"type": "event_msg", "payload": {"type": "error", "message": "stale error"}})
        # New turn starts without previous task_complete: must reset cleanly.
        cx.feed({"type": "event_msg", "timestamp": "2026-11-20T05:02:00Z", "payload": {"type": "task_started"}})
        cx.feed({"type": "event_msg", "payload": {"type": "user_message", "message": "fresh codex prompt"}})
        done = cx.feed({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "codex ok"}})
        self.assertIsNotNone(done)
        self.assertEqual(done.prompts, ["fresh codex prompt"])
        self.assertEqual(done.reply, "codex ok")
        self.assertFalse(done.error)

        # Codex: user_message arriving before task_started for the same turn is preserved.
        cx2 = transcript.CodexTracker()
        cx2.feed({"type": "event_msg", "payload": {"type": "user_message", "message": "early user msg"}})
        cx2.feed({"type": "event_msg", "payload": {"type": "task_started"}})
        done2 = cx2.feed({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}})
        self.assertEqual(done2.prompts, ["early user msg"])

        # Agy: USER_INPUT after interrupted tool/model activity resets stale prompt, after_tool, and tool_error.
        ag = transcript.AgyTracker()
        ag.feed({"type": "USER_INPUT", "created_at": "2026-11-20T05:00:00.123456789Z",
                 "content": "<USER_REQUEST>\nstale agy prompt\n</USER_REQUEST>"})
        ag.feed({"type": "PLANNER_RESPONSE", "status": "DONE", "content": "halfway narration",
                 "tool_calls": [{"name": "run"}]})
        ag.feed({"type": "GENERIC", "status": "ERROR", "error": "stale tool failure"})
        # Interrupted before reply/flush; user sends a new prompt.
        ag.feed({"type": "USER_INPUT", "created_at": "2026-11-20T05:05:00.123456789Z",
                 "content": "<USER_REQUEST>\nfresh agy prompt\n</USER_REQUEST>"})
        flushed = ag.flush()
        self.assertEqual(flushed.prompts, ["fresh agy prompt"])
        self.assertFalse(flushed.error)
        self.assertNotIn("stale tool failure", flushed.reply)
        self.assertNotIn("halfway narration", flushed.reply)


class RemoteAndGateReliabilityTests(unittest.TestCase):
    def test_hostlink_drains_large_stderr_over_128kb_on_native_popen_without_deadlock(self):
        # Child emits a refusal line + >256 KiB stderr BEFORE writing stdout hello and exiting rc=126.
        child_code = (
            "import sys\n"
            "sys.stderr.write('gatectl: renewal required: run gatectl renew\\n')\n"
            "sys.stderr.write(('noise line 0123456789abcdef\\n' * 10000))\n"
            "sys.stderr.flush()\n"
            "sys.stdout.write('{\"ev\":\"hello\",\"version\":1}\\n')\n"
            "sys.stdout.flush()\n"
            "sys.exit(126)\n"
        )
        events = []

        def fake_popen(_argv, **kw):
            return subprocess.Popen([sys.executable, "-u", "-c", child_code], **kw)

        link = remote.HostLink("ext1", "ext1-ssh", lambda _l, ev: events.append(ev), lambda _m: None,
                               popen=fake_popen)
        t0 = time.monotonic()
        kind, line = link.run_once(mode="probe")
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 8.0, "stderr >pipe-buffer must not deadlock HostLink.run_once")
        self.assertEqual(kind, "renew_required")
        self.assertIn("renewal required", line)
        self.assertTrue(any(e.get("ev") == "hello" for e in events))
        self.assertTrue(link.cleanup_ok)

    def test_proxy_pipe_fileno_and_fsprocess_err_diagnostics_over_1mib(self):
        # 1. _ProxyPipe exposes fileno() so HostLink treats it as a real non-blocking pipe.
        r_fd, w_fd = os.pipe()
        pp = sr._ProxyPipe(r_fd)
        try:
            self.assertEqual(pp.fileno(), r_fd)
            self.assertEqual(remote._pipe_fd(pp), r_fd)
        finally:
            os.close(w_fd)
            pp.close()

        # 2. FsProcess._Err.feed_diagnostics reads past 1 MiB without triggering proc.cleanup().
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fp = sr.FsProcess(root, "node8", poll_every=0.01, claim_wait=1.0,
                              spec={"kind": "ssh", "target": "ext1"}, owner_node="node7")
            err_path = fp.dir / "err"
            with open(err_path, "wb") as f:
                f.write(b"gatectl: approval required: https://access.example/approve code ABCD\n")
                f.write(b"padding-stderr-chunk\n" * 65000)  # > 1.3 MiB
            self.assertGreater(err_path.stat().st_size, 1 << 20)
            fp.returncode = 255
            fp.cleanup_confirmed = True

            collector = remote._StderrCollector()
            fp.stderr.feed_diagnostics(collector.feed)
            kind, line = collector.finish(255)
            self.assertEqual(kind, "approval_required")
            self.assertIn("code ABCD", line)
            self.assertGreater(collector.total_bytes, 1 << 20)
            self.assertTrue(fp.dir.exists(), "feed_diagnostics must not prematurely delete conn dir")
            self.assertTrue(fp.cleanup())
            self.assertFalse(fp.dir.exists())

    def test_await_person_signed_out_baseline_none_reconnects_immediately(self):
        # Case 1: signed_out starts with baseline=None, then user signs in -> reconnects on first non-None value.
        seq = iter([None, None, "2026-11-30T14:00:00Z"])
        waits = []
        logs = []
        link = remote.HostLink(
            "ext1", "ext1-ssh", lambda _l, _e: None, logs.append,
            whoami=lambda: next(seq, "2026-11-30T14:00:00Z"),
            wait=lambda s: waits.append(s),
            renew_retry=None,
        )
        self.assertTrue(link._await_person("signed_out"))
        self.assertEqual(len(waits), 2)
        self.assertTrue(any("approval renewed" in m for m in logs))

        # Case 2: non-None baseline survives transient None without spuriously reconnecting, reconnects on change.
        seq2 = iter(["T1", None, "T1", "T2"])
        waits2 = []
        link2 = remote.HostLink(
            "ext1", "ext1-ssh", lambda _l, _e: None, lambda _m: None,
            whoami=lambda: next(seq2, "T2"),
            wait=lambda s: waits2.append(s),
            renew_retry=None,
        )
        self.assertTrue(link2._await_person("approval_required"))
        self.assertEqual(len(waits2), 3)

    def test_gate_paused_fails_closed_on_oserror_and_unsafe_state(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            g = sr.Gate(root, "node7")
            self.assertIsNone(g.paused())

            # Simulated OSError from secure_read_json -> fail closed (truthy).
            with patch.object(sfx, "secure_read_json", side_effect=OSError("nfs stale")):
                self.assertEqual(g.paused(), "gate_unreadable")

            # Corrupt JSON -> fail closed.
            g.pause("approval_required", "gatectl: approval required")
            g.clear()
            self.assertIsNone(g.paused())
            g.path.write_text("{corrupt", encoding="utf-8")
            os.chmod(g.path, 0o600)
            self.assertEqual(g.paused(), "gate_unreadable")

            # Unsafe permissions (world-readable 0644) -> fail closed.
            g.path.write_text(json.dumps({"paused": None}), encoding="utf-8")
            os.chmod(g.path, 0o644)
            self.assertEqual(g.paused(), "gate_unreadable")

    def test_gate_clear_timestamp_ignores_stale_refusals_and_accepts_fresh_ones(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            g = sr.Gate(root, "node7")
            t_start = time.time() - 5.0
            # clear() records cleared timestamp even when gate was not currently paused.
            self.assertFalse(g.clear())
            cleared_at = g.state().get("cleared")
            self.assertIsInstance(cleared_at, float)

            # In-flight request started BEFORE clear() must be ignored as stale.
            self.assertEqual(g.pause_status("approval_required", "gatectl: approval required", started_at=t_start),
                             "stale")
            self.assertIsNone(g.paused())

            # Fresh request started AFTER clear() pauses the gate normally.
            self.assertEqual(
                g.pause_status("approval_required", "gatectl: approval required", started_at=cleared_at + 1.0),
                "paused",
            )
            self.assertEqual(g.paused(), "approval_required")

            # HostLink.run() ignores a stale refusal and reconnects without entering _await_person.
            g.clear()
            await_calls = []
            run_calls = [0]

            class StaleThenStopLink(remote.HostLink):
                def run_once(self, mode="watch"):
                    run_calls[0] += 1
                    if run_calls[0] == 1:
                        # Gate cleared while this connection was in flight -> stale refusal.
                        time.sleep(0.02)
                        self.gate.clear()
                        return "approval_required", "gatectl: approval required: https://x code OLD"
                    self.stop.set()
                    return None, "done"

                def _await_person(self, kind):
                    await_calls.append(kind)
                    self.stop.set()
                    return False

            lk = StaleThenStopLink("ext1", "ext1-ssh", lambda _l, _e: None, lambda _m: None, gate=g)
            lk.run()
            self.assertEqual(run_calls[0], 2)
            self.assertEqual(await_calls, [], "stale refusal must not block HostLink in _await_person")
            self.assertIsNone(g.paused())


class CatchUpPaginationAndReplayTests(unittest.TestCase):
    def setUp(self):
        L2.GroupManagerTests.setUp(self)

    def tearDown(self):
        L2.GroupManagerTests.tearDown(self)

    def _msg_item(self, mid, text, create_ms, sender=L2.OWNER, at_bot=True):
        mentions = [{"id": L2.BOT, "key": "@_user_1", "name": "macbot"}] if at_bot else []
        body = {"text": ("@_user_1 " if at_bot else "") + text}
        return {
            "message_id": mid,
            "msg_type": "text",
            "create_time": str(int(create_ms)),
            "deleted": False,
            "sender": {"id": sender, "sender_type": "user"},
            "mentions": mentions,
            "body": {"content": json.dumps(body, ensure_ascii=False)},
        }

    def test_group_catchup_paginates_all_pages_handles_same_timestamp_and_empty_page(self):
        L2.GroupManagerTests.ready(self)
        now_ms = int(self.now[0] * 1000)
        same_ts = now_ms - 5000
        pages = {
            None: {
                "items": [self._msg_item("om_1", "task-1", same_ts), self._msg_item("om_2", "task-2", same_ts)],
                "has_more": True,
                "page_token": "tok_2",
            },
            "tok_2": {
                "items": [],  # empty intermediate page with has_more=True must still advance
                "has_more": True,
                "page_token": "tok_3",
            },
            "tok_3": {
                "items": [self._msg_item("om_3", "task-3", same_ts)],  # same timestamp on page 3!
                "has_more": False,
                "page_token": "",
            },
        }
        calls = []

        def fake_api(method, path, params=None, **kw):
            calls.append(dict(params or {}))
            tok = (params or {}).get("page_token")
            return True, pages[tok], ""

        self.gm.api = fake_api
        seen = set()
        res = self.gm.catch_up(now_ms - 60_000, lambda mid: False if mid in seen else (seen.add(mid) or True))
        self.assertIsInstance(res, common.CatchUpResult)
        self.assertTrue(res.complete)
        self.assertEqual(int(res), 3)
        self.assertEqual(res.pages, 3)
        self.assertEqual(len(calls), 3)
        self.assertEqual(self.adapter.prompts, ["task-1", "task-2", "task-3"])

    def test_group_catchup_page_cap_preserves_cursor_and_watermark_until_resumed_pass_completes(self):
        L2.GroupManagerTests.ready(self)
        t1 = self.now[0]
        ts = int(t1 * 1000) - 5000
        pages = {
            None: {"items": [self._msg_item("om_p1", "p1", ts)], "has_more": True, "page_token": "t2"},
            "t2": {"items": [self._msg_item("om_p2", "p2", ts)], "has_more": True, "page_token": "t3"},
            "t3": {"items": [self._msg_item("om_p3", "p3", ts)], "has_more": True, "page_token": "t4"},
            "t4": {"items": [self._msg_item("om_p4", "p4", ts)], "has_more": True, "page_token": "t5"},
            "t5": {"items": [self._msg_item("om_p5", "p5", ts)], "has_more": False, "page_token": ""},
        }
        tokens_seen = []

        def fake_api(method, path, params=None, **kw):
            tok = (params or {}).get("page_token")
            tokens_seen.append(tok)
            return True, pages[tok], ""

        self.gm.api = fake_api
        seen = set()
        accept = lambda mid: False if mid in seen else (seen.add(mid) or True)

        # Pass 1 hits max_pages=2 -> incomplete, no watermark advancement, saves token "t3".
        r1 = self.gm.catch_up(int((t1 - 60) * 1000), accept, max_pages=2)
        self.assertFalse(r1.complete)
        self.assertIsNone(r1.through_ms)
        self.assertEqual(int(r1), 2)
        self.assertEqual(tokens_seen, [None, "t2"])

        # Advance clock before Pass 2: must resume directly at "t3" (no starvation of later pages).
        self.now[0] = t1 + 120
        r2 = self.gm.catch_up(int((t1 - 60) * 1000), accept, max_pages=2)
        self.assertFalse(r2.complete)
        self.assertIsNone(r2.through_ms)
        self.assertEqual(tokens_seen, [None, "t2", "t3", "t4"])

        # Pass 3 completes page 5 -> watermark bounded by Pass 1's sweep start time (t1), NOT t1+240!
        self.now[0] = t1 + 240
        r3 = self.gm.catch_up(int((t1 - 60) * 1000), accept, max_pages=2)
        self.assertTrue(r3.complete)
        self.assertEqual(tokens_seen, [None, "t2", "t3", "t4", "t5"])
        self.assertLessEqual(r3.through_ms, int(t1 * 1000))
        self.assertEqual(self.adapter.prompts, ["p1", "p2", "p3", "p4", "p5"])

    def test_catchup_mid_page_failure_invalid_token_and_expired_token_recovery(self):
        L2.GroupManagerTests.ready(self)
        now_ms = int(self.now[0] * 1000)
        ts = now_ms - 5000
        seen = set()
        accept = lambda mid: False if mid in seen else (seen.add(mid) or True)

        # 1. Mid-page API failure preserves failed token and returns complete=False.
        fail_p2 = [True]
        req_tokens = []

        def flaky_api(method, path, params=None, **kw):
            tok = (params or {}).get("page_token")
            req_tokens.append(tok)
            if tok is None:
                return True, {"items": [self._msg_item("om_a", "a", ts)], "has_more": True, "page_token": "p2"}, ""
            if tok == "p2" and fail_p2[0]:
                return False, None, "HTTP 503 temporary"
            return True, {"items": [self._msg_item("om_b", "b", ts)], "has_more": False, "page_token": ""}, ""

        self.gm.api = flaky_api
        r1 = self.gm.catch_up(now_ms - 60_000, accept)
        self.assertFalse(r1.complete)
        self.assertIsNone(r1.through_ms)
        self.assertEqual(self.adapter.prompts, ["a"])

        fail_p2[0] = False
        r2 = self.gm.catch_up(now_ms - 60_000, accept)
        self.assertTrue(r2.complete)
        self.assertEqual(req_tokens, [None, "p2", "p2"])
        self.assertEqual(self.adapter.prompts, ["a", "b"])

        # 2. has_more=True with missing or repeated page_token -> incomplete, zero infinite loop.
        def bad_token_api(method, path, params=None, **kw):
            return True, {"items": [], "has_more": True, "page_token": ""}, ""

        self.gm.api = bad_token_api
        r_bad = self.gm.catch_up(now_ms - 60_000, accept)
        self.assertFalse(r_bad.complete)
        self.assertEqual(r_bad.error, "invalid_page_token")

        # 3. Saved expired page_token restarts same interval from page 1 with dedup intact.
        cursors = {"oc_dm": {"start_time": int(self.now[0] - 1800), "end_time": int(self.now[0] + 1),
                             "page_token": "expired_tok", "seen_tokens": {"expired_tok"}}}
        dm_calls = []
        dm_handled = []

        def expired_api(method, path, params=None, **kw):
            tok = (params or {}).get("page_token")
            dm_calls.append(tok)
            if tok == "expired_tok":
                return False, None, "invalid page_token expired"
            return True, {
                "items": [self._msg_item("om_dm1", "hello", ts, at_bot=False)],
                "has_more": False,
            }, ""

        res = bridge._catch_up_dm_chat(
            "oc_dm", self.now[0] - 60, owner=L2.OWNER, accept_fn=accept,
            handle_fn=lambda mid, mtype, text, **kw: (dm_handled.append((mid, text, kw.get("caught_up"))), True)[1],
            cursors=cursors, api_fn=expired_api, clock=lambda: self.now[0], log_fn=lambda _m: None,
        )
        self.assertTrue(res.complete)
        self.assertEqual(dm_calls, ["expired_tok", None])
        self.assertEqual(dm_handled, [("om_dm1", "hello", True)])
        self.assertNotIn("page_token", cursors.get("oc_dm", {}))
        self.assertNotIn("start_time", cursors.get("oc_dm", {}))
        self.assertEqual(cursors["oc_dm"]["dispositions"]["om_dm1"]["d"], "done")

    def test_dm_catchup_replay_refusal_rules_and_server_bridge_handle_dm(self):
        # Pure rule matrix: controls, engine switches, menu labels, approvals, renew words refused; read-only allowed.
        for head, arg, raw in (
            ("/new", "", "/new"),
            ("/cancel", "", "/cancel"),
            ("/stop", "", "/stop"),
            ("/group", "alpha", "/group alpha"),
            ("/ungroup", "alpha", "/ungroup alpha"),
            ("/frontdesk", "codex", "/frontdesk codex"),
            ("/approved", "", "/approved"),
        ):
            self.assertIsNotNone(rules.dm_catchup_refusal(head, arg, raw), (head, arg))

        # Menu labels normalize before dm_catchup_refusal: engine switches refused, read-only queries allowed.
        menu_switch = fde.menu_arg("切到 gemini")
        self.assertEqual(menu_switch, ("/frontdesk", "agy"))
        self.assertIsNotNone(rules.dm_catchup_refusal(menu_switch[0], menu_switch[1], "切到 gemini"))
        menu_cur = fde.menu_arg("当前模型")
        self.assertEqual(menu_cur, ("/frontdesk", ""))
        self.assertIsNone(rules.dm_catchup_refusal(menu_cur[0], menu_cur[1], "当前模型"))

        # Renew word & APPROVED_WORDS when waiting for approval are refused.
        self.assertIsNotNone(rules.dm_catchup_refusal("renew", "", "renew", renew_words=("renew",)))
        self.assertIsNotNone(rules.dm_catchup_refusal("好了", "", "好了", approved_words=sb.APPROVED_WORDS,
                                                      has_approval_wait=True))
        # Ordinary "好了" when NOT waiting for approval is allowed (normal chat message).
        self.assertIsNone(rules.dm_catchup_refusal("好了", "", "好了", approved_words=sb.APPROVED_WORDS,
                                                   has_approval_wait=False))

        # Read-only commands and plain tasks are allowed during catch-up.
        for head, arg, raw in (
            ("/ping", "", "/ping"),
            ("ping", "", "ping"),
            ("/help", "", "/help"),
            ("/status", "", "/status"),
            ("/quota", "", "/quota"),
            ("/usage", "", "/usage"),
            ("/groups", "", "/groups"),
            ("/frontdesk", "", "/frontdesk"),
            ("帮我查下日志", "", "帮我查下日志"),
        ):
            self.assertIsNone(rules.dm_catchup_refusal(head, arg, raw), (head, arg))

        # Verify server_bridge.Leader.handle_dm(..., caught_up=True) refuses controls & approvals without side effects.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            leader = sb.Leader.__new__(sb.Leader)
            leader.root = root
            leader.me = "node7"
            leader.owner = L2.OWNER
            leader.log = lambda _m: None
            said = []
            leader.say = lambda text, **kw: said.append(text)
            leader.say_fd = lambda text, *a, **kw: said.append(text)
            leader.refused_hosts = lambda: ["ext1"]
            leader.renew = lambda prefix="": self.fail("historical renew must not run")
            leader.enqueue = lambda *a, **kw: said.append(("ENQ", a[0]))
            desk_calls = []

            class FakeDesk:
                def new(self):
                    desk_calls.append("new")
                    return "claude"

                def cancel(self):
                    desk_calls.append("cancel")
                    return True

                def switch(self, arg, busy=False):
                    desk_calls.append(("switch", arg))
                    return "switched", arg or None

                def status(self, n):
                    return "idle"

                def busy(self):
                    return ""

            leader.desk = FakeDesk()
            leader.desk_kind = lambda running=False: "claude"
            leader.turns = type("Q", (), {"empty": lambda self: True, "qsize": lambda self: 0})()
            leader.gm = type("GM", (), {"set_grouped": lambda self, *a: desk_calls.append("group")})()
            leader.dm_files = type("DF", (), {"with_pending": lambda self, x: x})()
            leader.dm_quotes = type("DQ", (), {"context": lambda self, b, p: b})()

            with patch.object(sb, "paused_gateways", return_value=["node7"]), \
                 patch.object(sb, "bump_approval", side_effect=AssertionError("historical approval must not bump")), \
                 patch.object(access_gate, "renew_words", return_value=("重新认证",)):
                for body in ("/new", "/cancel", "/frontdesk codex", "/group node8/a", "/approved", "好了", "重新认证",
                             "切到 gemini", "切到 claude"):
                    leader.handle_dm("om_h", "text", body, prefix="补收：", caught_up=True)
                self.assertEqual(desk_calls, [])
                self.assertEqual(len(said), 9)
                self.assertTrue(all("不自动补执行" in s for s in said))

                # Read-only /frontdesk (no arg), menu "当前模型", and ordinary task still execute on caught_up=True.
                said.clear()
                leader.handle_dm("om_ro", "text", "/frontdesk", prefix="补收：", caught_up=True)
                leader.handle_dm("om_ro2", "text", "当前模型", prefix="补收：", caught_up=True)
                leader.handle_dm("om_task", "text", "跑一下回归", prefix="补收：", caught_up=True)
                self.assertEqual(desk_calls, [("switch", ""), ("switch", "")])
                self.assertIn(("ENQ", "跑一下回归"), said)

    def test_net_retry_pending_cleared_on_new_task_and_non_error_turn(self):
        L2.GroupManagerTests.ready(self)
        g = self.gm.groups["w1/alpha"]
        net_ok = [False]
        with patch.object(groups, "common_net_ok", side_effect=lambda: net_ok[0]):
            # 1. API network error sets net_retry_pending while offline; new user task clears it so stale
            # "continue" is NEVER injected when network returns.
            L2.GroupManagerTests.write(
                self,
                {"type": "user", "timestamp": "2026-11-20T05:00:00Z", "message": {"content": "old task"}},
                {"type": "assistant", "timestamp": "2026-11-20T05:00:01Z", "isApiErrorMessage": True,
                 "message": {"content": [{"type": "text", "text": "API Error: ECONNRESET"}]}},
            )
            self.gm.tail()
            self.assertTrue(g.get("net_retry_pending"))
            self.gm.handle(L2.gev("brand new task", mid="om_new_task"))
            self.assertFalse(g.get("net_retry_pending"))
            net_ok[0] = True
            self.gm.tail()
            self.assertNotIn("continue", self.adapter.prompts)

            # 2. A non-error turn completion also clears net_retry_pending so stale "continue" never fires.
            net_ok[0] = False
            g["net_retry_pending"] = True
            L2.GroupManagerTests.write(
                self,
                {"type": "user", "timestamp": "2026-11-20T05:01:00Z", "message": {"content": "brand new task"}},
                {"type": "assistant", "timestamp": "2026-11-20T05:01:02Z",
                 "message": {"content": [{"type": "text", "text": "all good"}]}},
                {"type": "system", "subtype": "turn_duration", "timestamp": "2026-11-20T05:01:03Z"},
            )
            self.gm.tail()
            self.assertFalse(g.get("net_retry_pending"))
            net_ok[0] = True
            self.gm.tail()
            self.assertNotIn("continue", self.adapter.prompts)

    def test_server_leader_maintenance_preserves_watermark_until_catchup_complete(self):
        leader = sb.Leader.__new__(sb.Leader)
        leader.stop = threading.Event()
        leader.lock = threading.RLock()
        leader.state = {}
        leader._save_locked = lambda: None
        leader.still_leading = lambda: True
        leader.write_sessions = lambda: None
        leader.log = lambda _m: None
        leader._catchup_pending_since = 1000.0
        seen_since = []
        outcomes = [
            common.CatchUpResult(2, complete=False, through_ms=None, error="page_cap_reached"),
            common.CatchUpResult(1, complete=True, through_ms=1100_000),
            common.CatchUpResult(0, complete=True, through_ms=1400_000),
        ]
        now_box = [1050.0]

        def fake_wait(_s):
            if len(seen_since) >= 3:
                leader.stop.set()
                return True
            if len(seen_since) == 2:
                now_box[0] = 1400.0  # trigger periodic catch-up after previous completion
            return False

        def fake_catch_up(since):
            seen_since.append(since)
            return outcomes[len(seen_since) - 1]

        leader.stop.wait = fake_wait
        leader.catch_up = fake_catch_up
        with patch.object(sb.time, "time", side_effect=lambda: now_box[0]), \
             patch.object(common, "outbox_size", return_value=0):
            leader.maintenance()
        # Tick 1 uses pending 1000.0 (incomplete) -> Tick 2 retries 1000.0 (complete through 1100.0) -> Tick 3 starts at 1100.0!
        self.assertEqual(seen_since, [1000.0, 1000.0, 1100.0])
        self.assertIsNone(leader._catchup_pending_since)

    def test_large_overlap_over_2000_messages_with_bounded_seen_and_restart_never_repeats(self):
        now = 1_000_000.0
        items = [
            dict(
                message_id=f"om_{i}",
                sender={"id": L2.OWNER},
                msg_type="text",
                create_time=str(int((now - 5) * 1000)),
                body={"content": json.dumps({"text": f"task {i}"})},
            )
            for i in range(2050)
        ]
        seen, executed, cursors = [], [], {}

        # Exact bounded history policy of bridge.main.accept().
        def accept(mid):
            if not mid or mid in seen:
                return False
            seen[:] = (seen + [mid])[-2000:]
            return True

        def api(*a, params, **kw):
            start = int(params.get("page_token", 0))
            end = min(start + 50, len(items))
            return True, {"items": items[start:end], "has_more": end < len(items), "page_token": str(end)}, ""

        def sweep(since, cur_store, cur_accept):
            for _ in range(10):
                r = bridge._catch_up_dm_chat(
                    "oc_dm", since, owner=L2.OWNER, accept_fn=cur_accept,
                    handle_fn=lambda mid, *a, **kw: executed.append(mid),
                    cursors=cur_store, api_fn=api, clock=lambda: now, log_fn=lambda _: None,
                )
                if r.complete:
                    return r
            self.fail("did not finish")

        r1 = sweep(now - 60, cursors, accept)
        self.assertEqual(len(executed), 2050)
        # Overlap sweep right after: must NOT replay the first 50 evicted from seen[-2000:]!
        sweep(r1.through_ms / 1000.0, cursors, accept)
        self.assertEqual(len(executed), 2050)

        # Simulate process/leader restart: serialize catchup dict to JSON, clear in-memory `seen`, reload!
        persisted = json.loads(json.dumps(cursors))
        fresh_seen = []

        def fresh_accept(mid):
            if not mid or mid in fresh_seen:
                return False
            fresh_seen[:] = (fresh_seen + [mid])[-2000:]
            return True

        sweep(r1.through_ms / 1000.0, persisted, fresh_accept)
        self.assertEqual(len(executed), 2050, "reloaded persistent catchup dispositions must prevent overlap replay")

        # Advance time well past the 30m overlap horizon -> old dispositions are pruned cleanly.
        later = now + common.CATCHUP_LOOKBACK_S + 300
        r_later = bridge._catch_up_dm_chat(
            "oc_dm", later - 10, owner=L2.OWNER, accept_fn=fresh_accept,
            handle_fn=lambda mid, *a, **kw: executed.append(mid),
            cursors=persisted,
            api_fn=lambda *a, **kw: (True, {"items": [], "has_more": False}, ""),
            clock=lambda: later, log_fn=lambda _: None,
        )
        self.assertTrue(r_later.complete)
        self.assertEqual(persisted["oc_dm"]["dispositions"], {})

    def test_catchup_uncertain_disposition_persisted_before_handle_prevents_crash_replay(self):
        now = 2_000_000.0
        item = {
            "message_id": "om_crash_1",
            "sender": {"id": L2.OWNER},
            "msg_type": "text",
            "create_time": str(int((now - 5) * 1000)),
            "body": {"content": json.dumps({"text": "run once"})},
        }
        cursors = {}
        disk_snapshots = []

        def persist():
            disk_snapshots.append(json.loads(json.dumps(cursors)))

        calls = []

        def crashing_handle(mid, *a, **kw):
            calls.append(mid)
            raise RuntimeError("crash_mid_delivery")

        with self.assertRaises(RuntimeError):
            bridge._catch_up_dm_chat(
                "oc_dm", now - 60, owner=L2.OWNER, accept_fn=lambda _m: True,
                handle_fn=crashing_handle, cursors=cursors,
                api_fn=lambda *a, **kw: (True, {"items": [item], "has_more": False}, ""),
                clock=lambda: now, log_fn=lambda _: None, persist_fn=persist,
            )
        self.assertEqual(calls, ["om_crash_1"])
        self.assertTrue(disk_snapshots, "must persist uncertain disposition BEFORE calling handle_fn")
        reloaded = disk_snapshots[-1]
        self.assertEqual(reloaded["oc_dm"]["dispositions"]["om_crash_1"]["d"], "uncertain")

        # After restart with reloaded catchup state, om_crash_1 must NOT be replayed.
        replay_calls = []
        r2 = bridge._catch_up_dm_chat(
            "oc_dm", now - 60, owner=L2.OWNER, accept_fn=lambda _m: True,
            handle_fn=lambda mid, *a, **kw: replay_calls.append(mid),
            cursors=reloaded,
            api_fn=lambda *a, **kw: (True, {"items": [item], "has_more": False}, ""),
            clock=lambda: now, log_fn=lambda _: None,
        )
        self.assertTrue(r2.complete)
        self.assertEqual(replay_calls, [])

    def test_server_leader_persists_catchup_state_across_claim_restart(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shared = root / "shared"
            shared.mkdir(mode=0o700)
            state_path = root / "server_state.json"
            groups_path = root / "groups.json"
            sessions_path = root / "sessions.json"
            (shared / "server-owner.json").write_text(json.dumps({"owner": L2.OWNER}), encoding="utf-8")
            os.chmod(shared / "server-owner.json", 0o600)

            now = 3_000_000.0
            dm_item = {
                "message_id": "om_srv_1",
                "sender": {"id": L2.OWNER},
                "msg_type": "text",
                "create_time": str(int((now - 5) * 1000)),
                "body": {"content": json.dumps({"text": "run once on server"})},
            }
            delivered = []

            with patch.object(sb, "STATE", state_path), \
                 patch.object(sb, "SESSIONS", sessions_path), \
                 patch.object(sb.common, "HERE", root), \
                 patch.object(groups, "STORE", groups_path), \
                 patch.object(sb.common, "api", return_value=(True, {"items": [dm_item], "has_more": False}, "")), \
                 patch.object(sb.time, "time", return_value=now):
                ldr1 = sb.Leader("n1", ["n1"], shared, stop=threading.Event(),
                                 transport=sr.Transport(shared, "n1", ["n1"]), log=lambda _m: None)
                ldr1.claim()
                ldr1.owner = L2.OWNER
                ldr1.state["p2p_chat_id"] = "oc_srv_dm"
                ldr1.handle_dm = lambda mid, *a, **kw: delivered.append(mid)
                r1 = ldr1.catch_up_dm(now - 60)
                self.assertTrue(r1.complete)
                self.assertEqual(delivered, ["om_srv_1"])
                with ldr1.lock:
                    ldr1._save_locked()
                ldr1.quiesce()

                # New leader instance claims leadership from persisted server_state.json with empty in-memory seen.
                ldr2 = sb.Leader("n1", ["n1"], shared, stop=threading.Event(),
                                 transport=sr.Transport(shared, "n1", ["n1"]), log=lambda _m: None)
                ldr2.claim()
                ldr2.owner = L2.OWNER
                ldr2.state["seen"] = []
                ldr2.handle_dm = lambda mid, *a, **kw: delivered.append(mid)
                r2 = ldr2.catch_up_dm(now - 60)
                self.assertTrue(r2.complete)
                self.assertEqual(delivered, ["om_srv_1"], "restarted Leader must not replay persisted catchup disposition")
                ldr2.quiesce()

    def test_late_old_network_error_does_not_continue_new_task_and_valid_retry_still_works(self):
        L2.GroupManagerTests.ready(self)
        self.gm._spawn_bg = lambda fn: None
        g = self.gm.groups["w1/alpha"]

        # 1. Old task then new task; late network error for old task must NOT inject "continue" into new task.
        self.gm.handle(L2.gev("old task", mid="om_old"))
        self.gm.handle(L2.gev("new task", mid="om_new"))
        old_turn = transcript.Turn("old task", "human", "API Error: ECONNRESET", True, ["old task"])
        self.gm._post_turn("w1/alpha", g, old_turn)
        self.assertFalse(g.get("net_retry_pending"))
        self.assertFalse(g.get("net_retry_used"))
        with patch.object(groups, "common_net_ok", return_value=True):
            self.gm.tail()
        self.assertNotIn("continue", self.adapter.prompts)

        # 2. Race between tail() net_ok check and _deliver(origin="netretry"): new task increments turn_gen -> stale_net_retry.
        new_turn_err = transcript.Turn("new task", "human", "API Error: ECONNRESET", True, ["new task"])
        self.gm._post_turn("w1/alpha", g, new_turn_err)
        self.assertTrue(g.get("net_retry_pending"))
        retry_gen = g["net_retry_turn_gen"]
        self.gm.handle(L2.gev("third task", mid="om_third"))
        with self.assertRaises(groups.AdapterError) as cm:
            self.gm._deliver("w1/alpha", g, self.gm.bindings["w1/alpha"], "continue",
                             origin="netretry", expected_turn_gen=retry_gen)
        self.assertEqual(cm.exception.code, "stale_net_retry")
        self.assertNotIn("continue", self.adapter.prompts)

        # 3. Positive: current turn ("third task") gets a fresh 1-retry budget and DOES retry once!
        third_err = transcript.Turn("third task", "human", "API Error: ECONNRESET", True, ["third task"])
        self.gm._post_turn("w1/alpha", g, third_err)
        self.assertTrue(g.get("net_retry_pending"))
        with patch.object(groups, "common_net_ok", return_value=True):
            self.gm.tail()
        self.assertEqual(self.adapter.prompts[-1], "continue")

        # Second failure on the retry stops retrying; a genuinely new fourth task resets net_retry_used.
        retry_err = transcript.Turn("continue", "human", "API Error: ECONNRESET", True, ["continue"])
        self.gm._post_turn("w1/alpha", g, retry_err)
        self.assertFalse(g.get("net_retry_pending"))
        self.gm.handle(L2.gev("fourth task", mid="om_fourth"))
        fourth_err = transcript.Turn("fourth task", "human", "API Error: ECONNRESET", True, ["fourth task"])
        self.gm._post_turn("w1/alpha", g, fourth_err)
        self.assertTrue(g.get("net_retry_pending"))

    def test_hostlink_approval_clear_races_and_unreadable_gate_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            gate = sr.Gate(Path(td), "node1")
            # 1. Clear + token advance during on_event("refused") BEFORE _await_person starts.
            token = ["old"]
            calls, waits = [], []
            link = remote.HostLink(
                "x", "x", lambda *a: None, lambda *a: None,
                whoami=lambda: token[0], gate=gate, renew_retry=None,
            )

            def once_notify(*a, **kw):
                calls.append(1)
                if len(calls) > 1:
                    link.stop.set()
                    return None, ""
                return "approval_required", "gatectl: approval required"

            def on_ev(label, ev):
                if ev.get("ev") == "refused":
                    gate.clear()
                    token[0] = "new"

            def wait_fn(_):
                waits.append(1)
                if len(waits) >= 3:
                    link.stop.set()

            link.run_once = once_notify
            link.on_event = on_ev
            link.wait = wait_fn
            link.run()
            self.assertEqual(len(calls), 2, "clear/token advance during refusal notification must reconnect")
            self.assertEqual(waits, [], "already-approved refusal must reconnect without sleeping")

            # 2. Clear between gate.paused() check and _await_person entry.
            gate.pause("approval_required", "gatectl: approval required")
            token2 = ["t1"]
            calls2, waits2 = [], []
            orig_paused = gate.paused
            checked = [0]

            def paused_then_clear():
                res = orig_paused()
                checked[0] += 1
                if checked[0] == 1:
                    gate.clear()
                    token2[0] = "t2"
                return res

            link2 = remote.HostLink(
                "x", "x", lambda *a: None, lambda *a: None,
                whoami=lambda: token2[0], gate=gate, renew_retry=None,
            )
            link2.run_once = lambda *a, **kw: (calls2.append(1), link2.stop.set(), (None, ""))[2]
            link2.wait = lambda _: (waits2.append(1), link2.stop.set() if len(waits2) >= 2 else None)
            with patch.object(gate, "paused", side_effect=paused_then_clear):
                link2.run()
            self.assertEqual(len(calls2), 1, "clear between pause check and wait must reconnect")
            self.assertEqual(waits2, [])

            # 3. gate_unreadable stays fail-closed in _await_person even if cleared_at/whoami probed.
            gate.clear()
            waits3 = []
            link3 = remote.HostLink(
                "x", "x", lambda *a: None, lambda *a: None,
                whoami=lambda: "same", gate=gate, renew_retry=None,
            )

            def wait3(_):
                waits3.append(1)
                if len(waits3) >= 2:
                    link3.stop.set()

            link3.wait = wait3
            with patch.object(gate, "paused", return_value="gate_unreadable"):
                self.assertFalse(link3._await_person("approval_required", baseline="same", cleared_baseline=None))
            self.assertEqual(len(waits3), 2)


class ServerLinkLevelsServiceQuotaTests(unittest.TestCase):
    def test_server_link_no_failover_on_write_timeout_or_no_result_but_sessions_fails_over(self):
        # Non-idempotent writes (ask, spawn, unknown) MUST NOT fail over on TimeoutExpired or no_result.
        for req in (
            {"kind": "ask", "to": "node8/alpha", "text": "deploy"},
            {"kind": "ask", "to": "node8/alpha", "info": True},
            {"kind": "ask", "to": "node8/alpha", "exit": True},
            {"kind": "spawn", "host": "node8", "agent": "claude", "title": "t", "task": "go"},
            {"kind": "unknown_write"},
        ):
            tried = []

            def timeout_run(cmd, **kw):
                tried.append(cmd[3])
                raise subprocess.TimeoutExpired(cmd, 1)

            out = server_link.request(req, run=timeout_run, targets=["node7-ssh", "node8-ssh"])
            self.assertFalse(out["ok"], req)
            self.assertEqual(out["reason"], "timeout", req)
            self.assertTrue(out.get("delivery_unknown"), req)
            self.assertIn("送达未知", out.get("line", ""))
            self.assertEqual(tried, ["node7-ssh"], f"must not fail over write {req}")

            tried.clear()

            def no_result_run(cmd, **kw):
                tried.append(cmd[3])
                return subprocess.CompletedProcess(cmd, 255, b"", b"Connection closed by remote host\n")

            out2 = server_link.request(req, run=no_result_run, targets=["node7-ssh", "node8-ssh"])
            self.assertFalse(out2["ok"], req)
            self.assertEqual(out2["reason"], "no_result", req)
            self.assertTrue(out2.get("delivery_unknown"), req)
            self.assertIn("送达未知", out2.get("line", ""))
            self.assertEqual(tried, ["node7-ssh"], f"must not fail over write {req}")

            # Pre-spawn OSError: delivery_unknown=False, still no failover for writes.
            tried.clear()

            def oserr_run(cmd, **kw):
                tried.append(cmd[3])
                raise OSError("ssh not found")

            out3 = server_link.request(req, run=oserr_run, targets=["node7-ssh", "node8-ssh"])
            self.assertFalse(out3["ok"])
            self.assertEqual(out3["reason"], "start_failed")
            self.assertFalse(out3.get("delivery_unknown"))
            self.assertEqual(tried, ["node7-ssh"])

        # Read-only "sessions" STILL fails over across nodes on timeout / no_result.
        tried_ro = []

        def ro_run(cmd, **kw):
            tried_ro.append(cmd[3])
            if cmd[3] == "node7-ssh":
                raise subprocess.TimeoutExpired(cmd, 1)
            return subprocess.CompletedProcess(cmd, 0, b'{"ev":"result","ok":true,"text":"ok"}\n', b"")

        out_ro = server_link.request({"kind": "sessions"}, run=ro_run, targets=["node7-ssh", "node8-ssh"])
        self.assertTrue(out_ro["ok"])
        self.assertEqual(out_ro["via"], "node8-ssh")
        self.assertEqual(tried_ro, ["node7-ssh", "node8-ssh"])

    def test_levels_near_same_does_not_swallow_short_final_replies(self):
        long_note = "已完成数据准备与环境检查，接下来开始执行主构建，完成后会自动汇报结果（ok）。"
        for short_reply in ("完成", "好了", "ok", "结果", "已完成", "主构建"):
            self.assertFalse(levels.near_same(long_note, short_reply),
                             f"short reply {short_reply!r} must not be swallowed by substring match")

        # Exact normalized match (even short) still deduplicates.
        self.assertTrue(levels.near_same("【alpha】\n完成了", "完成了"))
        # Substantial verbatim excerpt (>=20 chars AND >=50% length ratio) still deduplicates.
        base = "执行指导已更新，链接 https://example.com/doc ，还剩两件待你定，先看第一件。"
        excerpt = "执行指导已更新，链接 https://example.com/doc ，还剩两件待你定"
        self.assertTrue(levels.near_same(base, excerpt))

    def test_service_process_signature_invariant_under_locale_change(self):
        seen_envs = []
        real_run = subprocess.run

        def spy_run(cmd, **kw):
            seen_envs.append(dict(kw.get("env") or {}))
            return real_run(cmd, **kw)

        with patch.object(service.subprocess, "run", side_effect=spy_run):
            with patch.dict(os.environ, {"LC_TIME": "zh_CN.UTF-8", "LANG": "zh_CN.UTF-8"}, clear=False):
                sig1 = service.process_signature(os.getpid())
            with patch.dict(os.environ, {"LC_TIME": "C", "LANG": "en_US.UTF-8"}, clear=False):
                sig2 = service.process_signature(os.getpid())
        self.assertIsNotNone(sig1)
        self.assertEqual(sig1, sig2)
        self.assertEqual(len(seen_envs), 2)
        for env in seen_envs:
            self.assertEqual(env.get("LC_ALL"), "C")
            self.assertEqual(env.get("LANG"), "C")
            self.assertNotIn("LC_TIME", env)

    def test_quota_codex_from_rpc_handles_multiline_buffered_pipe_without_select_stall(self):
        # Real child writes TWO lines in ONE os.write() for each RPC step, then sleeps without closing stdout.
        # Buffered TextIOWrapper + select() would block until timeout; raw byte buffer drains immediately.
        server_code = (
            "import json, os, sys, time\n"
            "for line in sys.stdin:\n"
            "    m = json.loads(line)\n"
            "    if m.get('id') == 1:\n"
            "        os.write(1, b'{\"method\":\"notice\",\"params\":{}}\\n{\"id\":1,\"result\":{}}\\n')\n"
            "    elif m.get('id') == 2:\n"
            "        resp = {'id': 2, 'result': {'rateLimits': {'primary': {'usedPercent': 12}}}}\n"
            "        os.write(1, ('{\"method\":\"notice2\"}\\n' + json.dumps(resp) + '\\n').encode())\n"
            "        time.sleep(30)\n"
        )

        def fake_popen(_argv, **kw):
            return subprocess.Popen([sys.executable, "-u", "-c", server_code], **kw)

        t0 = time.monotonic()
        res = quota.codex_from_rpc(popen=fake_popen, timeout=6)
        elapsed = time.monotonic() - t0
        self.assertIsInstance(res, dict)
        self.assertEqual(res["rateLimits"]["primary"]["usedPercent"], 12)
        self.assertLess(elapsed, 3.0, "multi-line pipe write must not stall select()")


class LiveCatchupFloorAndStderrSupervisionTests(unittest.TestCase):
    def _make_history(self, count=2050, now=2_000_000.0):
        items = [
            {
                "message_id": f"om_u_{i:04d}",
                "sender": {"id": L2.OWNER},
                "msg_type": "text",
                "create_time": str(int((now - 10) * 1000)),
                "body": {"content": json.dumps({"text": f"task {i}"})},
            }
            for i in range(count)
        ]

        def api(*args, params=None, **kwargs):
            offset = int((params or {}).get("page_token") or 0)
            page = items[offset:offset + 50]
            end = offset + 50
            return True, {"items": page, "has_more": end < len(items), "page_token": str(end)}, ""

        return now, items, api

    def test_unified_live_and_history_disposition_ledger_prevents_replays_beyond_seen_cap_bridge_and_server(self):
        now, items, api = self._make_history(count=2050)
        # 1. Mac bridge live DM admission (>2000 messages) -> save/reload -> first overlap sweep replays 0.
        with tempfile.TemporaryDirectory() as td:
            st_path = Path(td) / "state.json"
            state = {"seen": [], "catchup": {}}
            state_lock = threading.RLock()
            handled = []

            def save_st():
                common.write_json(st_path, state)

            for item in items:
                ok = bridge.admit_live_message(
                    state, "oc_dm", item["message_id"],
                    create_ms=int(item["create_time"]),
                    state_lock=state_lock, save_fn=None, now_sec=now,
                )
                self.assertTrue(ok)
                handled.append(item["message_id"])
                bridge.finish_live_message(
                    state, "oc_dm", item["message_id"],
                    create_ms=int(item["create_time"]),
                    state_lock=state_lock, save_fn=None, now_sec=now,
                )
            save_st()
            self.assertEqual(len(state["seen"]), 2000)

            reloaded = common.read_json(st_path, {})
            cursors = reloaded["catchup"]

            def accept_reloaded(mid, *, chat_id=None, create_ms=None):
                return bridge.admit_live_message(
                    reloaded, chat_id, mid, create_ms=create_ms, state_lock=state_lock, save_fn=None, now_sec=now,
                )

            for _ in range(5):
                res = bridge._catch_up_dm_chat(
                    "oc_dm", now - 60, owner=L2.OWNER, accept_fn=accept_reloaded,
                    handle_fn=lambda mid, *a, **kw: handled.append(mid),
                    cursors=cursors, api_fn=api, clock=lambda: now, log_fn=lambda _: None,
                )
                if res.complete:
                    break
            self.assertTrue(res.complete)
            self.assertEqual(len(handled), 2050, "live messages evicted from seen[-2000:] must not replay on first catch-up")

            # 2. Interleaved live (odd indices) + history catch-up (even indices) -> each handled exactly once.
            state2 = {"seen": [], "catchup": {}}
            handled2 = []
            for idx, item in enumerate(items[:120]):
                if idx % 2 == 1:
                    self.assertTrue(bridge.admit_live_message(
                        state2, "oc_mix", item["message_id"], create_ms=int(item["create_time"]), now_sec=now,
                    ))
                    handled2.append(item["message_id"])

            def api_120(*args, params=None, **kwargs):
                off = int((params or {}).get("page_token") or 0)
                sub = items[:120]
                page = sub[off:off + 50]
                end = off + 50
                return True, {"items": page, "has_more": end < len(sub), "page_token": str(end)}, ""

            for _ in range(3):
                r2 = bridge._catch_up_dm_chat(
                    "oc_mix", now - 60, owner=L2.OWNER,
                    accept_fn=lambda mid, chat_id=None, create_ms=None: bridge.admit_live_message(
                        state2, chat_id, mid, create_ms=create_ms, now_sec=now,
                    ),
                    handle_fn=lambda mid, *a, **kw: handled2.append(mid),
                    cursors=state2["catchup"], api_fn=api_120, clock=lambda: now, log_fn=lambda _: None,
                )
                if r2.complete:
                    break
            self.assertEqual(len(handled2), 120)
            self.assertEqual(len(set(handled2)), 120)

            # 3. Server Leader live DM + group admission (>2000 messages) -> failover reload -> catch-up replays 0.
            root = Path(td) / "shared"
            root.mkdir(mode=0o700)
            (root / "server-owner.json").write_text(json.dumps({"owner": L2.OWNER}))
            os.chmod(root / "server-owner.json", 0o600)
            srv_state_p = Path(td) / "server_state.json"
            srv_sess_p = Path(td) / "sessions.json"
            srv_grp_p = Path(td) / "groups.json"
            with patch.object(sb, "STATE", srv_state_p), \
                 patch.object(sb, "SESSIONS", srv_sess_p), \
                 patch.object(sb.common, "HERE", Path(td)), \
                 patch.object(groups, "STORE", srv_grp_p):
                ldr1 = sb.Leader("n1", ["n1"], root, stop=threading.Event(),
                                 transport=sr.Transport(root, "n1", ["n1"]), log=lambda _: None)
                ldr1.claim()
                ldr1.state["p2p_chat_id"] = "oc_dm"
                # Admit 2050 live messages through Leader's unified ledger (batching save for speed after 2049).
                with patch.object(ldr1, "_save_locked", side_effect=lambda: None):
                    for item in items:
                        self.assertTrue(ldr1.accept(
                            item["message_id"], chat_id="oc_dm", create_ms=int(item["create_time"]),
                        ))
                ldr1.save()
                self.assertEqual(len(ldr1.state["seen"]), 2000)

                # New leader claims and reloads authoritative server_state.json, then runs DM catch-up.
                ldr2 = sb.Leader("n2", ["n1", "n2"], root, stop=threading.Event(),
                                 transport=sr.Transport(root, "n2", ["n1", "n2"]), log=lambda _: None)
                ldr2.claim()
                srv_replayed = []
                ldr2.handle_dm = lambda mid, *a, **kw: srv_replayed.append(mid)
                with patch.object(sb.common, "api", side_effect=api), \
                     patch.object(sb.time, "time", return_value=now):
                    for _ in range(5):
                        sr_res = ldr2.catch_up_dm(now - 60)
                        if sr_res.complete:
                            break
                self.assertTrue(sr_res.complete)
                self.assertEqual(srv_replayed, [], "failover leader must not replay live messages evicted from seen")

    def test_aggregate_replay_floor_retains_chat_a_dispositions_while_chat_b_fails_and_prunes_after_recovery(self):
        now, items, api_a = self._make_history(count=2050)
        seen, cursors, handled = [], {}, []

        def bounded_accept(mid):
            if not mid or mid in seen:
                return False
            seen[:] = (seen + [mid])[-2000:]
            return True

        def sweep_dm(since, t_now, shared_floor=None):
            for _ in range(5):
                r = bridge._catch_up_dm_chat(
                    "oc_dm", since, owner=L2.OWNER, accept_fn=bounded_accept,
                    handle_fn=lambda mid, *a, **kw: handled.append(mid),
                    cursors=cursors, api_fn=api_a, clock=lambda: t_now, log_fn=lambda _: None,
                    shared_floor_sec=shared_floor,
                )
                if r.complete:
                    return r
            self.fail("DM pagination did not complete")

        since = now - 60
        # Sweep 1 at now: Chat A completes, Chat B fails -> aggregate incomplete, floor stays at `since`.
        r_a1 = sweep_dm(since, now, shared_floor=since)
        r_b1 = common.CatchUpResult(0, complete=False, error="chat_b_down")
        m1 = common.merge_catchup_results([r_a1, r_b1], int(now * 1000))
        self.assertFalse(m1.complete)
        self.assertEqual(len(handled), 2050)

        # Sweep 2 (>30m later at now + 1900): Chat B still down, global `since` unchanged -> Chat A must retain IDs.
        r_a2 = sweep_dm(since, now + 1900, shared_floor=since)
        self.assertTrue(r_a2.complete)
        self.assertEqual(len(handled), 2050)

        # Sweep 3 (at now + 1910): Chat A still 0 replays; Chat B recovers -> aggregate completes and advances floor.
        r_a3 = sweep_dm(since, now + 1910, shared_floor=since)
        r_b3 = common.CatchUpResult(0, complete=True, through_ms=int((now + 1910) * 1000))
        m3 = common.merge_catchup_results([r_a3, r_b3], int((now + 1910) * 1000))
        self.assertTrue(m3.complete)
        self.assertEqual(len(handled), 2050, "Chat A IDs inside global replay window must not be pruned early")
        self.assertEqual(len(cursors["oc_dm"]["dispositions"]), 2050)

        # Once aggregate floor advances to now + 1910, prune_catchup_store safely retires old entries (now - 10).
        removed = common.prune_catchup_store(cursors, shared_floor_sec=m3.through_ms / 1000.0)
        self.assertEqual(removed, 2050)
        self.assertEqual(cursors["oc_dm"]["dispositions"], {})

    def test_hostlink_stderr_drain_setup_midrun_and_read_errors_unblock_supervisor_real_pipe_and_fsprocess(self):
        # 1. Selector setup error aborts before writing init bytes and never hangs supervisor.
        children = []

        def popen_burst(_cmd, **kw):
            code = "import sys,os; sys.stdin.buffer.read(); os.write(2,b'x'*262144); print('done')"
            proc = subprocess.Popen([sys.executable, "-u", "-c", code], **kw)
            children.append(proc)
            return proc

        link = remote.HostLink("fake", "fake", lambda *a: None, lambda *a: None, popen=popen_burst)
        out_box = []

        def run_setup_fail():
            out_box.append(link.run_once(mode="probe"))

        th = threading.Thread(target=run_setup_fail, daemon=True)
        with patch.object(remote.selectors, "DefaultSelector", side_effect=OSError("selector setup failed")):
            th.start()
            th.join(3.0)
            hung = th.is_alive()
            for c in children:
                if c.poll() is None:
                    c.kill()
            th.join(3.0)
        self.assertFalse(hung, "stderr drainer setup failure must not hang run_once")
        self.assertEqual(len(out_box), 1)
        self.assertIsNone(out_box[0][0])
        self.assertIn("stderr drain failed", out_box[0][1])

        # 2. Mid-run os.read EIO on stderr pipe actively cancels child, unblocks run_once, and returns error.
        children2 = []

        def popen_midrun(_cmd, **kw):
            code = (
                "import os, sys, time\n"
                "os.write(2, b'first line\\n')\n"
                "time.sleep(60)\n"
            )
            proc = subprocess.Popen([sys.executable, "-u", "-c", code], **kw)
            children2.append(proc)
            return proc

        link2 = remote.HostLink("fake", "fake", lambda *a: None, lambda *a: None, popen=popen_midrun)
        real_os_read = os.read
        err_reads = [0]

        def flaky_stderr_read(fd, n):
            if threading.current_thread().name == "stderr-fake":
                err_reads[0] += 1
                if err_reads[0] >= 2:
                    raise OSError(5, "simulated stderr EIO")
            return real_os_read(fd, n)

        out_box2 = []
        th2 = threading.Thread(target=lambda: out_box2.append(link2.run_once(mode="probe")), daemon=True)
        with patch.object(remote.os, "read", side_effect=flaky_stderr_read):
            th2.start()
            th2.join(5.0)
            hung2 = th2.is_alive()
            for c in children2:
                if c.poll() is None:
                    c.kill()
            th2.join(3.0)
        self.assertFalse(hung2, "mid-run stderr read EIO must cancel child and unblock run_once")
        self.assertEqual(len(out_box2), 1)
        self.assertIsNone(out_box2[0][0])
        self.assertIn("stderr drain failed", out_box2[0][1])

        # 2b. Mid-run selector.select error cancels child, unblocks run_once, and returns error.
        children2b = []

        def popen_sel_fail(_cmd, **kw):
            code = "import os, time; os.write(2, b'hello\\n'); time.sleep(60)"
            proc = subprocess.Popen([sys.executable, "-u", "-c", code], **kw)
            children2b.append(proc)
            return proc

        real_sel_cls = remote.selectors.DefaultSelector

        class _FlakySel:
            def __init__(self):
                self._inner = real_sel_cls()
                self._calls = 0

            def register(self, *a, **kw):
                return self._inner.register(*a, **kw)

            def select(self, timeout=None):
                self._calls += 1
                if self._calls >= 2:
                    raise OSError("mid-run selector failure")
                return self._inner.select(timeout=timeout)

            def close(self):
                return self._inner.close()

        link2b = remote.HostLink("fake", "fake", lambda *a: None, lambda *a: None, popen=popen_sel_fail)
        out_box2b = []
        th2b = threading.Thread(target=lambda: out_box2b.append(link2b.run_once(mode="probe")), daemon=True)
        with patch.object(remote.selectors, "DefaultSelector", _FlakySel):
            th2b.start()
            th2b.join(5.0)
            hung2b = th2b.is_alive()
            for c in children2b:
                if c.poll() is None:
                    c.kill()
            th2b.join(3.0)
        self.assertFalse(hung2b, "mid-run selector failure must cancel child and unblock run_once")
        self.assertEqual(len(out_box2b), 1)
        self.assertIsNone(out_box2b[0][0])
        self.assertIn("stderr drain failed", out_box2b[0][1])

        # 3. FsProcess-like proxy stderr (no fileno) failing on .read() or feed_diagnostics() returns explicit error.
        class _ProxyOut:
            def __init__(self):
                self._lines = [b'{"ev":"probe"}\n']

            def readline(self):
                return self._lines.pop(0) if self._lines else b""

            def close(self):
                pass

        class _ProxyErr:
            def read(self, n=-1):
                raise OSError("proxy stderr read failure")

            def close(self):
                pass

        class _ProxyIn:
            def write(self, data):
                pass

            def flush(self):
                pass

            def close(self):
                pass

        class _ProxyProc:
            def __init__(self):
                self.stdin = _ProxyIn()
                self.stdout = _ProxyOut()
                self.stderr = _ProxyErr()
                self.returncode = 0

            def poll(self):
                return self.returncode

            def terminate(self):
                self.returncode = -15

            def kill(self):
                self.returncode = -9

            def wait(self, timeout=None):
                return self.returncode

        link3 = remote.HostLink("fake", "fake", lambda *a: None, lambda *a: None, popen=lambda *a, **kw: _ProxyProc())
        res3 = link3.run_once(mode="probe")
        self.assertIsNone(res3[0])
        self.assertIn("stderr drain failed", res3[1])

        # 4. Positive control: large >256 KiB stderr burst with healthy child drains cleanly without deadlock.
        def popen_ok_burst(_cmd, **kw):
            code = (
                "import os, sys\n"
                "sys.stdin.buffer.read()\n"
                "os.write(2, b'y' * 262144)\n"
                "print('{\"ev\":\"probe\",\"ok\":true}', flush=True)\n"
            )
            return subprocess.Popen([sys.executable, "-u", "-c", code], **kw)

        events4 = []
        link4 = remote.HostLink("fake", "fake", lambda lb, ev: events4.append((lb, ev)), lambda *a: None, popen=popen_ok_burst)
        kind4, err4 = link4.run_once(mode="probe")
        self.assertIsNone(kind4)
        self.assertEqual(err4, "")
        self.assertEqual(events4, [("fake", {"ev": "probe", "ok": True})])


if __name__ == "__main__":
    unittest.main()
