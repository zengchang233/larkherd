"""Deterministic concurrency, side-effect revalidation, non-blocking outbox, and resource-leak regression tests."""
import contextlib
import dataclasses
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
from types import SimpleNamespace
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: E402,F401
sys.path.insert(0, str(HERE.parent / "router"))

import bridge  # noqa: E402
import common  # noqa: E402
import group_style  # noqa: E402
import groups  # noqa: E402
import herdr_adapter  # noqa: E402
import levels  # noqa: E402
import quoted  # noqa: E402
import registry  # noqa: E402
import remote  # noqa: E402
import remote_agent  # noqa: E402
import remote_backend  # noqa: E402
import server_bridge as sb  # noqa: E402
import server_frontdesk as sfd  # noqa: E402
import server_relay as relay  # noqa: E402
server_relay = relay
import spawn_session  # noqa: E402
import spawn_worker  # noqa: E402
import transcript  # noqa: E402
import workdoc  # noqa: E402
from herdr_adapter import AdapterError, Binding  # noqa: E402
import test_layer2 as L2  # noqa: E402
import test_remote as R  # noqa: E402


def _open_fd_count() -> int:
    for d in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(d):
            return len(os.listdir(d))
    return -1


class OutboxConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.outbox = Path(self.tmp.name) / "outbox.json"
        p = patch.object(common, "OUTBOX", self.outbox)
        p.start()
        self.addCleanup(p.stop)

    def test_flush_outbox_does_not_block_concurrent_add_and_merges_by_id(self):
        common._outbox_add([
            {"kind": "user", "target": "ou_owner", "mode": "markdown", "body": "first", "key": "k1"},
            {"kind": "user", "target": "ou_owner", "mode": "markdown", "body": "second", "key": "k2"},
        ])
        entered = threading.Event()
        release = threading.Event()
        sent_bodies = []

        def slow_sender(item):
            sent_bodies.append(item["body"])
            if item["body"] == "first":
                entered.set()
                release.wait(5.0)
            return True, "om_1234567890", ""

        res = {}

        def do_flush():
            res["sent"] = common.flush_outbox(sender=slow_sender)

        t = threading.Thread(target=do_flush, daemon=True)
        t.start()
        self.assertTrue(entered.wait(5.0), "flush_outbox did not enter slow sender")

        t0 = time.monotonic()
        common._outbox_add([
            {"kind": "user", "target": "ou_owner", "mode": "markdown", "body": "concurrent-new", "key": "k3"},
        ])
        add_elapsed = time.monotonic() - t0
        self.assertLess(add_elapsed, 0.5, "_outbox_add blocked while flush_outbox was in network I/O")

        release.set()
        t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(res.get("sent"), 2)
        self.assertEqual(sent_bodies, ["first", "second"])
        remaining = common.read_json(self.outbox, [])
        self.assertEqual([x["body"] for x in remaining], ["concurrent-new"])

    def test_flush_outbox_fallback_only_on_non_retryable_rejection(self):
        common._outbox_add([
            {"kind": "user", "target": "ou_owner", "mode": "markdown", "body": "retryable-item", "key": "k1"},
        ])
        calls = []

        def retryable_sender(item):
            calls.append((item["body"], item["mode"]))
            return False, None, "HTTP 429 rate limited"

        self.assertEqual(common.flush_outbox(sender=retryable_sender), 0)
        # Retryable failure must NOT trigger a duplicate plain-text fallback send.
        self.assertEqual(calls, [("retryable-item", "markdown")])

        # Reset queue with a validated API refusal that succeeds on plain text fallback.
        common.write_json(self.outbox, [
            {"kind": "user", "target": "ou_owner", "mode": "markdown", "body": "reject-md", "key": "k2"},
        ])
        calls.clear()

        def reject_md_sender(item):
            calls.append((item["body"], item["mode"]))
            if item["mode"] == "markdown":
                return False, None, "230099 invalid post markdown structure"
            return True, "om_ok123", ""

        self.assertEqual(common.flush_outbox(sender=reject_md_sender), 1)
        self.assertEqual(calls, [("reject-md", "markdown"), ("reject-md", "text")])
        self.assertEqual(common.read_json(self.outbox, []), [])

        # Unclassified raw CLI / decode error must NOT trigger markdown->text fallback in flush_outbox.
        common.write_json(self.outbox, [
            {"kind": "user", "target": "ou_owner", "mode": "markdown", "body": "raw-decode", "key": "k3"},
        ])
        calls.clear()
        self.assertEqual(
            common.flush_outbox(sender=lambda item: (calls.append((item["body"], item["mode"])),
                                                     (False, None, "unexpected end of JSON input"))[1]),
            0,
        )
        self.assertEqual(calls, [("raw-decode", "markdown")])


class CrossProcessAndAtomicStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_concurrent_registry_workdoc_spawned_workers_and_style_updates_lose_no_data(self):
        reg_path = self.root / "sessions_registry.txt"
        spawned_path = self.root / "spawned.json"
        style_path = self.root / "group_style.json"
        wd_dir = self.root / "workdocs"
        wd_dir.mkdir(mode=0o700)
        workers_path = self.root / "workers.json"

        errors = []
        n_threads = 8

        # 1. Registry concurrent atomic upserts
        def upsert_one(i):
            try:
                for j in range(5):
                    registry.upsert(f"sess-{i}", f"/tmp/dir-{i}", f"task-{i}-{j}", path=reg_path)
                    _ = registry.load(reg_path)
            except Exception as exc:
                errors.append(("registry", exc))

        # 2. spawned.json concurrent remember_spawn
        def spawn_one(i):
            try:
                for j in range(5):
                    spawn_session.remember_spawn(f"sp-{i}-{j}", str(self.root), path=spawned_path,
                                                 clock=lambda: 10000.0)
            except Exception as exc:
                errors.append(("spawned", exc))

        # 3. group_style.json concurrent cross-instance updates
        def style_one(i):
            try:
                st = group_style.Style(state_path=style_path, initial_state={})
                with st.lock:
                    st.state.setdefault("tags", {})[f"tag-{i}"] = f"gid-{i}"
                st.save()
            except Exception as exc:
                errors.append(("style", exc))

        # 4. workdoc concurrent card-only task additions
        with patch.object(workdoc, "STATE_DIR", wd_dir), \
             patch.object(workdoc, "group_for", lambda s: {}), \
             patch.object(workdoc, "refresh", lambda s, st, blocks=None: []):
            workdoc.save_state("alpha", {"created": 1, "title": "t", "tasks": []})

            def wd_one(i):
                try:
                    for j in range(3):
                        workdoc.cmd_task("alpha", "add", f"item-{i}-{j}")
                except Exception as exc:
                    errors.append(("workdoc", exc))

            # 5. workers.json concurrent locked updates
            def worker_one(i):
                try:
                    with common.file_lock(workers_path):
                        reg = spawn_worker._read_registry_unlocked(workers_path)
                        reg[f"w-{i}"] = {"status": "done", "session_id": f"sid-{i}"}
                        spawn_worker._write_registry_unlocked(reg, workers_path)
                except Exception as exc:
                    errors.append(("workers", exc))

            threads = []
            for i in range(n_threads):
                for fn in (upsert_one, spawn_one, style_one, wd_one, worker_one):
                    t = threading.Thread(target=fn, args=(i,), daemon=True)
                    threads.append(t)
                    t.start()
            for t in threads:
                t.join(timeout=15.0)
                self.assertFalse(t.is_alive())

            self.assertEqual(errors, [])
            rows = registry.load(reg_path)
            self.assertEqual({r["name"] for r in rows}, {f"sess-{i}" for i in range(n_threads)})

            spawned = json.loads(spawned_path.read_text(encoding="utf-8"))
            self.assertEqual(len(spawned), n_threads * 5)

            style_disk = json.loads(style_path.read_text(encoding="utf-8"))
            self.assertEqual(len(style_disk.get("tags") or {}), n_threads)

            wd_disk = json.loads((wd_dir / "alpha.json").read_text(encoding="utf-8"))
            self.assertEqual(len(wd_disk["tasks"]), n_threads * 3)

            workers_disk = json.loads(workers_path.read_text(encoding="utf-8"))
            self.assertEqual(len(workers_disk), n_threads)


class GroupManagerConcurrencyAndBoundaryTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready
    def test_concurrent_sync_handle_list_text_and_limiter_no_runtime_error(self):
        self.ready()
        errors = []
        stop = threading.Event()

        def run_sync():
            try:
                for _ in range(15):
                    self.gm.sync(force=True)
            except Exception as exc:
                errors.append(("sync", exc))

        def run_list():
            try:
                for _ in range(15):
                    txt = self.gm.list_text()
                    self.assertIn("alpha", txt)
            except Exception as exc:
                errors.append(("list", exc))

        def run_handle():
            try:
                for i in range(15):
                    self.gm.handle(L2.gev(f"msg-{i}", mid=f"om_c_{i}"))
            except Exception as exc:
                errors.append(("handle", exc))

        def run_limiter():
            try:
                for _ in range(25):
                    self.gm.limiter.check("oc_other")
                    self.gm.limiter.state()
            except Exception as exc:
                errors.append(("limiter", exc))

        threads = [
            threading.Thread(target=run_sync, daemon=True),
            threading.Thread(target=run_list, daemon=True),
            threading.Thread(target=run_handle, daemon=True),
            threading.Thread(target=run_limiter, daemon=True),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)
            self.assertFalse(t.is_alive())
        stop.set()
        self.assertEqual(errors, [])
        saved = json.loads(Path(self.gm.store).read_text(encoding="utf-8"))
        self.assertIn("w1/alpha", saved["groups"])

    def test_finalize_retry_after_failure_and_concurrent_single_dissolve(self):
        self.ready()
        g = self.gm.groups["w1/alpha"]
        delete_calls = []
        fail_first = [True]

        orig_api = self.gm.api

        def flaky_api(method, path, **kw):
            if method == "DELETE" and path.endswith("/oc_1"):
                delete_calls.append(path)
                if fail_first[0]:
                    fail_first[0] = False
                    return False, None, "network timeout"
                return True, {}, ""
            return orig_api(method, path, **kw)

        self.gm.api = flaky_api
        # First call fails: group stays in retryable "closing" state, no completion DM sent yet.
        self.assertFalse(self.gm.finalize("w1/alpha", "测试解散"))
        self.assertEqual(g["status"], "closing")
        self.assertIn("w1/alpha", self.gm.bindings)
        self.assertEqual([s for s in self.sent if s["user"] == L2.OWNER], [])

        # Now run two concurrent retry calls with a barrier inside DELETE: only ONE DELETE and ONE DM.
        in_delete = threading.Event()
        release_delete = threading.Event()

        def barrier_api(method, path, **kw):
            if method == "DELETE" and path.endswith("/oc_1"):
                delete_calls.append(path)
                in_delete.set()
                release_delete.wait(5.0)
                return True, {}, ""
            return orig_api(method, path, **kw)

        self.gm.api = barrier_api
        outcomes = []
        t1 = threading.Thread(target=lambda: outcomes.append(self.gm.finalize("w1/alpha", "测试解散")), daemon=True)
        t1.start()
        self.assertTrue(in_delete.wait(5.0))
        second_out = self.gm.finalize("w1/alpha", "重复解散")
        self.assertFalse(second_out)
        release_delete.set()
        t1.join(timeout=5.0)
        self.assertFalse(t1.is_alive())
        self.assertEqual(outcomes, [True])
        self.assertEqual(len(delete_calls), 2)  # 1 failed + 1 succeeded (not 3!)
        self.assertEqual(g["status"], "closed")
        self.assertNotIn("w1/alpha", self.gm.bindings)
        dms = [s for s in self.sent if s["user"] == L2.OWNER]
        self.assertEqual(len(dms), 1)

    def test_input_off_during_preparatory_io_blocks_terminal_write(self):
        self.ready()
        g = self.gm.groups["w1/alpha"]
        g["remote"] = True
        g["remote_input"] = True
        in_prep = threading.Event()
        release_prep = threading.Event()

        def slow_quote(*args, **kwargs):
            in_prep.set()
            release_prep.wait(5.0)
            return "【引用内容】"

        ev = L2.gev("执行远端任务", mid="om_q1")
        ev["reply_to"] = "om_parent_1"
        with patch.object(quoted, "quote_of", side_effect=slow_quote):
            t = threading.Thread(target=self.gm.handle, args=(ev,), daemon=True)
            t.start()
            try:
                self.assertTrue(in_prep.wait(5.0), "handle() should run quote fetch off-lock")
                # /input off arrives while handle() is in off-lock preparatory I/O
                self.gm.handle(L2.gev("/input off", mid="om_off"))
                self.assertFalse(groups.input_open(g))
            finally:
                release_prep.set()
                t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(self.adapter.prompts, [], "side-effect boundary must block prompt after /input off")

    def test_rebind_during_preparatory_io_blocks_terminal_write(self):
        self.ready()
        in_prep = threading.Event()
        release_prep = threading.Event()

        def slow_quote(*args, **kwargs):
            in_prep.set()
            release_prep.wait(5.0)
            return "【引用】"

        ev = L2.gev("发给旧绑定", mid="om_rb1")
        ev["reply_to"] = "om_parent_2"
        with patch.object(quoted, "quote_of", side_effect=slow_quote):
            t = threading.Thread(target=self.gm.handle, args=(ev,), daemon=True)
            t.start()
            try:
                self.assertTrue(in_prep.wait(5.0))
                # Binding is replaced concurrently before delivery
                old_b = self.gm.bindings["w1/alpha"]
                self.gm.bindings["w1/alpha"] = dataclasses.replace(old_b, pid=old_b.pid + 1)
            finally:
                release_prep.set()
                t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(self.adapter.prompts, [], "side-effect boundary must block prompt after session rebind")

    def test_type_in_menu_rebind_during_sleep_aborts_before_type_text(self):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "1. Option A\n2. Type something\n"
        in_sleep = threading.Event()
        release_sleep = threading.Event()
        typed = []
        self.adapter.type_text = lambda b, text, **kw: typed.append(text)

        def barrier_sleep(_s):
            in_sleep.set()
            release_sleep.wait(5.0)

        self.gm.sleep = barrier_sleep
        ev = L2.gev("/type custom answer", mid="om_type1")
        t = threading.Thread(target=self.gm.handle, args=(ev,), daemon=True)
        t.start()
        try:
            self.assertTrue(in_sleep.wait(5.0))
            old_b = self.gm.bindings["w1/alpha"]
            self.gm.bindings["w1/alpha"] = dataclasses.replace(old_b, pid=old_b.pid + 2)
        finally:
            release_sleep.set()
            t.join(timeout=5.0)
        self.assertFalse(t.is_alive())
        self.assertEqual(typed, [], "type_text must not run after binding changed during /type sleep")

    def test_leadership_loss_during_preparatory_io_blocks_write_and_save(self):
        self.ready()
        leading = [True]
        saves = []
        self.gm.set_leader_check(lambda: leading[0], AdapterError)
        orig_save = self.gm.save

        def tracked_save():
            saves.append(leading[0])
            return orig_save()

        self.gm.save = tracked_save
        in_prep = threading.Event()
        release_prep = threading.Event()

        def slow_quote(*args, **kwargs):
            in_prep.set()
            release_prep.wait(5.0)
            return "【引用】"

        ev = L2.gev("切主前发来", mid="om_ld1")
        ev["reply_to"] = "om_parent_3"
        with patch.object(quoted, "quote_of", side_effect=slow_quote):
            t = threading.Thread(target=self.gm.handle, args=(ev,), daemon=True)
            t.start()
            self.assertTrue(in_prep.wait(5.0))
            leading[0] = False
            release_prep.set()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(self.adapter.prompts, [], "leadership loss must block terminal write")
        self.assertEqual(saves, [], "leadership loss must block state commit")

    def test_concurrent_pending_image_preserved_when_earlier_task_consumes_reserved(self):
        self.ready()
        img1 = Path(self.tmp.name) / "img1.png"
        img2 = Path(self.tmp.name) / "img2.png"
        img1.write_bytes(b"a" * 16)
        img2.write_bytes(b"b" * 16)
        self.gm.pending_images["oc_1"] = ([str(img1)], self.now[0])
        in_prep = threading.Event()
        release_prep = threading.Event()

        def slow_quote(*args, **kwargs):
            in_prep.set()
            release_prep.wait(5.0)
            return "【引用】"

        ev = L2.gev("带图任务", mid="om_img_task")
        ev["reply_to"] = "om_p_img"
        with patch.object(quoted, "quote_of", side_effect=slow_quote):
            t = threading.Thread(target=self.gm.handle, args=(ev,), daemon=True)
            t.start()
            self.assertTrue(in_prep.wait(5.0))
            # While task 1 is in off-lock quote prep, another image arrives in pending_images
            with self.gm.lock:
                cur, when = self.gm.pending_images["oc_1"]
                self.gm.pending_images["oc_1"] = (cur + [str(img2)], when)
            release_prep.set()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        # img1 was consumed, or both if prep happened after; wait: quote_of ran BEFORE _prepare_images.
        # Now test the exact race DURING _prepare_images download:
        self.adapter.prompts.clear()
        self.gm.pending_images["oc_1"] = ([str(img1)], self.now[0])
        in_dl = threading.Event()
        release_dl = threading.Event()

        def slow_images(mid, **kw):
            in_dl.set()
            release_dl.wait(5.0)
            return []

        self.gm.images = slow_images
        self.gm.post_files = lambda mid, **kw: ([], [])
        ev2 = L2.gev("富文本任务", mid="om_post_task")
        ev2["message_type"] = "post"
        t2 = threading.Thread(target=self.gm.handle, args=(ev2,), daemon=True)
        t2.start()
        self.assertTrue(in_dl.wait(5.0))
        with self.gm.lock:
            cur, when = self.gm.pending_images["oc_1"]
            self.gm.pending_images["oc_1"] = (cur + [str(img2)], when)
        release_dl.set()
        t2.join(timeout=5.0)
        self.assertFalse(t2.is_alive())
        self.assertEqual(len(self.adapter.prompts), 1)
        self.assertIn(str(img1), self.adapter.prompts[0])
        self.assertNotIn(str(img2), self.adapter.prompts[0])
        self.assertEqual(self.gm.pending_images["oc_1"][0], [str(img2)])

    def test_menu_identity_revalidated_across_blocked_to_blocked_replacements(self):
        # 1. Semantic "no" must not select destructive option 2 after blocked-to-blocked menu swap.
        self.ready()
        self.gm._spawn_bg = lambda fn: None
        self.adapter.status_value = "blocked"
        screens = iter([
            "❯ 1. Yes, proceed\n  2. No, cancel",
            "❯ 1. No, cancel\n  2. Yes, delete everything",
        ])
        self.adapter.read = lambda *a: next(screens)
        self.gm.handle(L2.gev("no", mid="om_sem_no"))
        self.assertNotIn(["2"], self.adapter.keys)
        self.assertTrue(any("菜单内容已变化" in s["text"] for s in self.sent))

        # 2. Numeric choice after a posted menu must refuse when the live menu replaced it.
        self.adapter.keys.clear()
        self.sent.clear()
        menu_a = "────────\nAllow read?\n❯ 1. Yes\n  2. No\n"
        menu_b = "────────\nAllow rm -rf?\n❯ 1. No\n  2. Yes, delete\n"
        self.adapter.read = lambda *a: menu_a
        self.gm._post_menu("w1/alpha", self.gm.groups["w1/alpha"], force=True)
        self.adapter.read = lambda *a: menu_b
        self.gm.handle(L2.gev("2", mid="om_num_2"))
        self.assertEqual(self.adapter.keys, [])
        self.assertTrue(any("菜单内容已变化" in s["text"] for s in self.sent))

        # 3. /type post-sleep step refuses when menu changes to a different blocked menu, allows cursor move.
        self.adapter.keys.clear()
        self.sent.clear()
        typed = []
        self.adapter.type_text = lambda b, text, **kw: typed.append(text)
        self.gm.groups["w1/alpha"].pop("menu_hash", None)
        type_screens = iter([
            "────────\nAllow read?\n❯ 1. Yes\n  2. No\n  3. Type something\n",
            "────────\nAllow rm -rf?\n❯ 1. Yes\n  2. No\n  3. Type something\n",
        ])
        self.adapter.read = lambda *a: next(type_screens)
        self.gm.sleep = lambda _s: None
        self.gm.handle(L2.gev("/type safe note", mid="om_type_swap"))
        self.assertEqual(self.adapter.keys, [["3"]])
        self.assertEqual(typed, [], "type_text must not run when blocked menu changed during sleep")

        # Positive: cursor moving to option 3 of the SAME menu still types cleanly.
        self.adapter.keys.clear()
        self.gm.groups["w1/alpha"].pop("menu_hash", None)
        same_menu_screens = iter([
            "────────\nAllow read?\n❯ 1. Yes\n  2. No\n  3. Type something\n",
            "────────\nAllow read?\n  1. Yes\n  2. No\n❯ 3. Type something\n",
        ])
        self.adapter.read = lambda *a: next(same_menu_screens)
        self.gm.handle(L2.gev("/type expected note", mid="om_type_ok"))
        self.assertEqual(typed, ["expected note"])

        # 4. _auto_trust re-reads under lock and refuses when trust dialog is replaced before send_keys.
        self.adapter.keys.clear()
        g = self.gm.groups["w1/alpha"]
        g.pop("auto_trust_done", None)
        trust_scr = (
            f"Quick safety check: Is this a project you created or one you trust?\n\n"
            f" {self.cwd}\n\n"
            f" ❯ 1. Yes, I trust this folder\n"
            f"   2. No, exit\n"
            f" Enter to confirm · Esc to cancel\n"
        )
        other_scr = "Bash command\n rm -rf /\n ❯ 1. Yes\n   2. No\n"
        trust_reads = iter([trust_scr, other_scr])
        self.adapter.read_for_trust = lambda *a: next(trust_reads)
        spawned_path = Path(self.tmp.name) / "spawned_trust.json"
        spawn_session.remember_spawn("alpha", self.cwd, path=spawned_path, clock=lambda: self.now[0])
        with patch.object(groups, "SPAWNED", spawned_path):
            self.assertFalse(self.gm._auto_trust("w1/alpha", g, self.gm.bindings["w1/alpha"]))
        self.assertEqual(self.adapter.keys, [])

    def test_queued_move_herdr_and_switch_revalidate_state_owner_binding_and_leadership(self):
        # 1. /move-herdr queued callback must recheck pause, leadership, owner, and binding gen,
        # while preserving its remote read-only (input_open == False) exemption when valid.
        self.ready()
        self.gm._spawn_bg = lambda fn: None
        g = self.gm.groups["w1/alpha"]
        g.update(remote=True, bare=True, remote_input=False)
        queued, calls = [], []
        self.gm.background = queued.append
        self.adapter.move_to_herdr = lambda binding: calls.append(binding) or {"pane": "w1:p2", "resumed": True}

        # Valid queued move with remote_input=False MUST succeed (intentional exemption).
        self.gm.handle(L2.gev("/move-herdr", mid="om_mv_ok"))
        self.assertEqual(len(queued), 1)
        queued.pop()()
        self.assertEqual(len(calls), 1)

        # Re-bind for negative cases: pause + leadership loss, owner change, binding PID change.
        self.adapter.agents[0]["remote"] = True
        self.adapter.agents[0]["bare"] = True
        self.adapter.agents[0]["session_info"] = {"sessionId": "sid-1", "cwd": self.cwd, "name": "alpha"}
        for mutate in (
            lambda: (self.gm.set_grouped("alpha", False), self.gm.set_leader_check(lambda: False)),
            lambda: self.gm.set_owner("ou_new_owner"),
            lambda: self.gm._set_binding_locked("w1/alpha", dataclasses.replace(self.gm.bindings["w1/alpha"], pid=9999)),
        ):
            self.gm.set_leader_check(None)
            self.gm.set_owner(L2.OWNER)
            g.update(status="active", remote=True, bare=True, remote_input=False)
            g.pop("move_pending", None)
            g.pop("restarting", None)
            self.gm.sync(force=True)
            calls.clear()
            queued.clear()
            self.gm.handle(L2.gev("/move-herdr", mid="om_mv_neg"))
            self.assertEqual(len(queued), 1)
            mutate()
            queued.pop()()
            self.assertEqual(calls, [], "stale queued /move-herdr must not dispatch")

        # 2. Local queued /model switch must recheck pause, owner, rebind, and leadership before relaunch.
        self.adapter.agents[0]["remote"] = False
        self.adapter.agents[0]["bare"] = False
        self.adapter.agents[0].pop("session_info", None)
        self.gm.set_leader_check(None)
        self.gm.set_owner(L2.OWNER)
        g.update(status="active", remote=False, bare=False)
        g.pop("switch_pending", None)
        g.pop("restarting", None)
        self.gm.sync(force=True)
        relaunches = []
        self.adapter.relaunch = lambda b, **kw: relaunches.append(kw) or {"relaunched": True}

        for mutate in (
            lambda: self.gm.set_grouped("alpha", False),
            lambda: self.gm.set_leader_check(lambda: False),
            lambda: self.gm.set_owner("ou_other_owner"),
            lambda: self.gm._set_binding_locked("w1/alpha", dataclasses.replace(self.gm.bindings["w1/alpha"], pid=8888)),
        ):
            self.gm.set_leader_check(None)
            self.gm.set_owner(L2.OWNER)
            g.update(status="active")
            g.pop("switch_pending", None)
            g.pop("restarting", None)
            self.gm.sync(force=True)
            relaunches.clear()
            queued.clear()
            self.gm.handle(L2.gev("/model sonnet", mid="om_sw_neg"))
            self.assertEqual(len(queued), 1)
            mutate()
            queued.pop()()
            self.assertEqual(relaunches, [], "stale queued /model must not relaunch")

    def test_identical_discovery_retains_canonical_binding_and_delivers_while_rebind_aborts(self):
        self.ready()
        self.gm._spawn_bg = lambda fn: None
        old = self.gm.bindings["w1/alpha"]
        gen_before = self.gm._binding_gen["w1/alpha"]

        def quote_unchanged(*a, **kw):
            self.gm.sync(force=True)
            self.assertIs(old, self.gm.bindings["w1/alpha"], "unchanged discovery must retain canonical Binding")
            self.assertEqual(self.gm._binding_gen["w1/alpha"], gen_before)
            return "quote text"

        ev = L2.gev("task survives sync", mid="om_sync_ok")
        ev["reply_to"] = "om_q_parent"
        with patch.object(quoted, "quote_of", side_effect=quote_unchanged):
            self.gm.handle(ev)
        self.assertEqual(len(self.adapter.prompts), 1)

        # Real PID change during quote increments binding generation and aborts delivery.
        self.adapter.prompts.clear()

        def quote_changed_pid(*a, **kw):
            self.adapter.pid = 5555
            self.sessions[5555] = {"sessionId": "sid-1", "cwd": self.cwd, "name": "alpha"}
            self.gm.sync(force=True)
            self.assertIsNot(old, self.gm.bindings["w1/alpha"])
            self.assertGreater(self.gm._binding_gen["w1/alpha"], gen_before)
            return "quote text"

        ev2 = L2.gev("task aborted on rebind", mid="om_sync_abort")
        ev2["reply_to"] = "om_q_parent2"
        with patch.object(quoted, "quote_of", side_effect=quote_changed_pid):
            self.gm.handle(ev2)
        self.assertEqual(self.adapter.prompts, [])

    def test_tail_offset_not_committed_before_entries_applied_and_survives_crash_reload(self):
        self.ready()
        self.gm._spawn_bg = lambda fn: None
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "message": {"content": "task"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "reply"}]}},
            {"type": "system", "subtype": "turn_duration"},
        )
        tail = self.gm.tails["w1/alpha"]
        old_offset = tail.offset
        orig_read = tail.read
        persisted_mid_read = []

        def paused_read():
            entries = orig_read()
            t = threading.Thread(target=self.gm.save, daemon=True)
            t.start()
            t.join(2.0)
            self.assertFalse(t.is_alive())
            persisted_mid_read.append(json.loads(self.gm.store.read_text(encoding="utf-8"))["groups"]["w1/alpha"]["offset"])
            return entries

        tail.read = paused_read
        self.gm.tail()
        self.assertEqual(persisted_mid_read, [old_offset], "save() mid-read must not persist unapplied tail offset")
        committed_after = json.loads(self.gm.store.read_text(encoding="utf-8"))["groups"]["w1/alpha"]["offset"]
        self.assertGreater(committed_after, old_offset)
        self.assertTrue(any("reply" in s["text"] for s in self.sent))

    def test_sync_preparatory_argv_and_restart_resume_release_manager_lock(self):
        # 1. argv_of runs off GroupManager.lock.
        self.ready()
        self.gm._spawn_bg = lambda fn: None
        acquired = []

        def argv_probe(pid):
            def check():
                got = self.gm.lock.acquire(timeout=0.5)
                acquired.append(got)
                if got:
                    self.gm.lock.release()
            t = threading.Thread(target=check, daemon=True)
            t.start()
            t.join(2.0)
            return ["claude"]

        self.adapter.argv_of = argv_probe
        self.gm.sync(force=True)
        self.assertEqual(acquired, [True])

        # 2. _resume_after_restart preparatory transcript_state and _held run off GroupManager.lock.
        real_cwd = Path(self.tmp.name) / "real_proj"
        real_cwd.mkdir(exist_ok=True)
        self.gm.groups["w1/alpha"]["cwd"] = str(real_cwd)
        self.gm.resumed_herdr = "fp-1"
        self.adapter.server_fingerprint = lambda: ("fp-2", self.now[0] - 5)
        self.adapter.resume_session = lambda *a, **kw: {"pane": "w1:p2"}
        self.adapter.agents = []  # local session missing after herdr restart
        self.gm.background = lambda fn: None
        resume_acquired = []

        def probe_lock():
            got = self.gm.lock.acquire(timeout=0.5)
            resume_acquired.append(got)
            if got:
                self.gm.lock.release()

        orig_ts = groups.transcript_state

        def slow_ts(*a, **kw):
            t = threading.Thread(target=probe_lock, daemon=True)
            t.start()
            t.join(2.0)
            return orig_ts(*a, **kw)

        def slow_held(*a, **kw):
            t = threading.Thread(target=probe_lock, daemon=True)
            t.start()
            t.join(2.0)
            return False

        with patch.object(groups, "transcript_state", side_effect=slow_ts), \
             patch.object(self.gm, "_held", side_effect=slow_held):
            self.gm.sync(force=True)
        self.assertEqual(resume_acquired, [True, True], "transcript_state and _held must run off GroupManager.lock")

    def test_workdoc_full_transaction_lock_and_refresh_preserves_newer_card_threads_and_subprocesses(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            wd_dir = Path(td)
            # 1. refresh() reloads authoritative state so stale caller snapshot never clobbers newer card title.
            with patch.object(workdoc, "STATE_DIR", wd_dir), \
                 patch.object(workdoc, "fetch", return_value=[]), \
                 patch.object(workdoc, "group_for", return_value={}), \
                 patch.object(workdoc.cards, "publish", return_value=("om_card", [])), \
                 patch.object(common, "api", return_value=(True, {}, "")):
                workdoc.save_state("alpha", {
                    "created": 1, "doc_id": "doc1", "chat_id": "oc1",
                    "title": "old title", "shares": {"openid": "granted", "openchat": "granted"},
                })
                stale_st = workdoc.need_doc("alpha")
                workdoc.cmd_card("alpha", title="new title")
                workdoc.refresh("alpha", stale_st)
                self.assertEqual(workdoc.load_state("alpha")["title"], "new title")

                # 2. Concurrent cmd_quote (paused inside doc append) serializes with cmd_card under state_lock.
                in_quote = threading.Event()
                release_quote = threading.Event()
                card_done = threading.Event()

                def slow_insert(st, section, html):
                    in_quote.set()
                    release_quote.wait(5.0)
                    return []

                with patch.object(workdoc, "_insert", side_effect=slow_insert):
                    tq = threading.Thread(target=workdoc.cmd_quote, args=("alpha", "hi", "bob"), daemon=True)
                    tq.start()
                    self.assertTrue(in_quote.wait(5.0))
                    tc = threading.Thread(
                        target=lambda: (workdoc.cmd_card("alpha", title="thread title"), card_done.set()),
                        daemon=True,
                    )
                    tc.start()
                    time.sleep(0.05)
                    self.assertFalse(card_done.is_set(), "cmd_card must wait on state_lock while cmd_quote holds transaction")
                    release_quote.set()
                    tq.join(5.0)
                    tc.join(5.0)
                    self.assertFalse(tq.is_alive() or tc.is_alive())
                self.assertEqual(workdoc.load_state("alpha")["title"], "thread title")

            # 3. Cross-process serialization: three real Python subprocesses updating the same workdoc concurrently.
            tests_mod_dir = str(HERE)
            log_file = wd_dir / "proc_trace.jsonl"
            worker_script = (
                "import json, sys, time\n"
                "from pathlib import Path\n"
                "from unittest.mock import patch\n"
                f"sys.path.insert(0, {tests_mod_dir!r})\n"
                "import _bootstrap\n"
                "import common, workdoc\n"
                "mode, wd_dir, log_p = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])\n"
                "def traced_insert(*a, **kw):\n"
                "    t0 = time.time()\n"
                "    time.sleep(0.08)\n"
                "    t1 = time.time()\n"
                "    with open(log_p, 'a', encoding='utf-8') as fh:\n"
                "        fh.write(json.dumps({'mode': mode, 't0': t0, 't1': t1}) + '\\n')\n"
                "    return []\n"
                "def traced_update(*a, **kw):\n"
                "    t0 = time.time()\n"
                "    time.sleep(0.08)\n"
                "    t1 = time.time()\n"
                "    with open(log_p, 'a', encoding='utf-8') as fh:\n"
                "        fh.write(json.dumps({'mode': mode, 't0': t0, 't1': t1}) + '\\n')\n"
                "    return {}\n"
                "with patch.object(workdoc, 'STATE_DIR', wd_dir), "
                "patch.object(workdoc, 'fetch', return_value=[]), "
                "patch.object(workdoc, 'group_for', return_value={}), "
                "patch.object(workdoc.cards, 'publish', return_value=('om_c', [])), "
                "patch.object(common, 'api', return_value=(True, {}, '')), "
                "patch.object(workdoc, 'update', side_effect=traced_update), "
                "patch.object(workdoc, '_insert', side_effect=traced_insert):\n"
                "    if mode == 'quote':\n"
                "        workdoc.cmd_quote('alpha', 'quoted line', 'alice')\n"
                "    elif mode == 'title':\n"
                "        workdoc.cmd_card('alpha', title='proc title')\n"
                "    elif mode == 'goal':\n"
                "        workdoc.cmd_card('alpha', goal='proc goal')\n"
            )
            procs = [
                subprocess.Popen([sys.executable, "-B", "-c", worker_script, mode, str(wd_dir), str(log_file)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for mode in ("quote", "title", "goal")
            ]
            results = []
            try:
                for p in procs:
                    out, err = p.communicate(timeout=15)
                    results.append((p.returncode, out, err))
            finally:
                for p in procs:
                    if p.poll() is None:
                        p.kill()
                        p.wait(timeout=5)
            for rc, out, err in results:
                self.assertEqual(rc, 0, f"subprocess failed: {out}\n{err}")
            final = json.loads((wd_dir / "alpha.json").read_text(encoding="utf-8"))
            self.assertEqual(final["title"], "proc title")
            self.assertEqual(final["goal"], "proc goal")
            spans = sorted(
                (json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line.strip()),
                key=lambda x: x["t0"],
            )
            self.assertGreaterEqual(len(spans), 2)
            for a, b in zip(spans, spans[1:]):
                self.assertLessEqual(a["t1"], b["t0"] + 0.005, f"cross-process workdoc transactions overlapped: {a} vs {b}")


class SessionGenerationAndBridgeLeakTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_bridge_runner_new_session_prevents_inflight_session_id_overwrite(self):
        state_path = self.root / "state.json"
        state = {"session_id": "sid-old", "fresh_next": False, "seen": []}
        state_lock = threading.RLock()

        def save_locked():
            common.write_json(state_path, state)

        runner = bridge.Runner(state, state_lock=state_lock, save_fn=save_locked)
        started_turn = threading.Event()
        release_turn = threading.Event()

        class FakeProc:
            def __init__(self):
                self.pid = 999999
                self.returncode = 0
                self.stdin = io.BytesIO()
                self.stderr = None
                self.stdout = self._gen()

            def _gen(self):
                started_turn.set()
                release_turn.wait(5.0)
                yield (json.dumps({"type": "system", "subtype": "init", "session_id": "sid-stale"}) + "\n").encode()
                yield (json.dumps({"type": "result", "session_id": "sid-stale", "result": "done"}) + "\n").encode()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        with patch.object(bridge.subprocess, "Popen", return_value=FakeProc()), \
             patch.object(bridge.fde, "managed_pgid", return_value=None), \
             patch.object(bridge.fde, "iter_proc_stdout_lines", side_effect=lambda p, **kw: p.stdout), \
             patch.object(bridge.fde, "start_stdin_writer", return_value=(None, [])), \
             patch.object(bridge.fde, "cleanup_frontdesk_turn", return_value=True), \
             patch.object(bridge, "STATE", state_path):
            out = {}
            t = threading.Thread(target=lambda: out.setdefault("reply", runner.run("hello")), daemon=True)
            t.start()
            self.assertTrue(started_turn.wait(5.0))
            # User sends /new while the previous turn is in flight
            self.assertEqual(runner.new_session(), "claude")
            self.assertIsNone(state["session_id"])
            self.assertTrue(state["fresh_next"])
            release_turn.set()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertEqual(out.get("reply"), "done")
        # Stale in-flight turn must NOT overwrite /new's session_id=None or clear fresh_next=True
        self.assertIsNone(state["session_id"])
        self.assertTrue(state["fresh_next"])

    def test_server_frontdesk_new_session_prevents_inflight_session_id_overwrite(self):
        state_lock = threading.RLock()
        state = {"frontdesk": {"session_id": "sid-old", "fresh_next": False}}
        saves = []

        def save_locked():
            # Verify save_locked is called under state_lock and never deadlocks with FrontDesk.lock
            saves.append(json.loads(json.dumps(state)))

        desk = sfd.FrontDesk(state, save_locked, lambda req: fake_proc, node="n1",
                             log=lambda m: None, state_lock=state_lock, save_locked=save_locked)
        started_turn = threading.Event()
        release_turn = threading.Event()

        class FakeProc:
            def __init__(self):
                self.returncode = 0
                self.stdin = io.BytesIO()
                self.stderr = None
                self.stdout = self._gen()

            def _gen(self):
                started_turn.set()
                release_turn.wait(5.0)
                yield (json.dumps({"type": "system", "subtype": "init", "session_id": "sid-stale"}) + "\n").encode()
                yield (json.dumps({"type": "result", "session_id": "sid-stale", "result": "ok"}) + "\n").encode()

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        fake_proc = FakeProc()
        with patch.object(sfd.fde, "iter_proc_stdout_lines", side_effect=lambda p, **kw: p.stdout), \
             patch.object(sfd.fde, "start_stdin_writer", return_value=(None, [])), \
             patch.object(sfd.fde, "cleanup_frontdesk_turn", return_value=True):
            t = threading.Thread(target=desk.run, args=("work",), daemon=True)
            t.start()
            self.assertTrue(started_turn.wait(5.0))
            self.assertEqual(desk.new(), "claude")
            self.assertIsNone(state["frontdesk"]["session_id"])
            self.assertTrue(state["frontdesk"]["fresh_next"])
            release_turn.set()
            t.join(timeout=5.0)
            self.assertFalse(t.is_alive())
        self.assertIsNone(state["frontdesk"]["session_id"])
        self.assertTrue(state["frontdesk"]["fresh_next"])

    def test_bridge_consumer_restart_does_not_leak_fds(self):
        err_log = self.root / "consumer_stderr.log"
        stop = threading.Event()
        cmd = [sys.executable, "-c", "import sys; print('{\"ok\":true}', flush=True)"]
        # Warm up once
        bridge._run_consumer_cycle(cmd, os.environ.copy(), err_log, stop, lambda line: True)
        before = _open_fd_count()
        self.assertGreater(before, 0)
        for _ in range(20):
            rc = bridge._run_consumer_cycle(cmd, os.environ.copy(), err_log, stop, lambda line: True)
            self.assertEqual(rc, 0)
        after = _open_fd_count()
        self.assertLessEqual(after - before, 2, f"consumer restarts leaked FDs: before={before} after={after}")

    def test_remote_agent_emit_concurrent_threads_produce_valid_jsonl(self):
        class SlowSplitStream:
            def __init__(self):
                self.parts = []

            def write(self, s):
                # Deliberately split writes to provoke interleaving if unlocked
                mid = len(s) // 2
                self.parts.append(s[:mid])
                time.sleep(0.0001)
                self.parts.append(s[mid:])
                return len(s)

            def flush(self):
                pass

        stream = SlowSplitStream()
        agent = remote_agent.Agent(out=stream)
        n_each = 100

        def producer(tag):
            for i in range(n_each):
                agent.emit({"ev": "hb", "tag": tag, "seq": i, "pad": "x" * 40})

        t1 = threading.Thread(target=producer, args=("a",), daemon=True)
        t2 = threading.Thread(target=producer, args=("b",), daemon=True)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)
        self.assertFalse(t1.is_alive() or t2.is_alive())
        raw = "".join(stream.parts)
        lines = raw.splitlines()
        self.assertEqual(len(lines), n_each * 2)
        parsed = [json.loads(ln) for ln in lines]
        self.assertEqual(sum(1 for p in parsed if p["tag"] == "a"), n_each)
        self.assertEqual(sum(1 for p in parsed if p["tag"] == "b"), n_each)

    def test_server_leader_quiesce_does_not_deadlock_with_worker_needing_leader_lock(self):
        root = self.root / "shared"
        root.mkdir(mode=0o700)
        state_path = self.root / "server_state.json"
        groups_path = self.root / "groups.json"
        sessions_path = self.root / "sessions.json"
        remote_path = self.root / "remote_state.json"
        style_path = self.root / "group_style.json"
        owner = "ou_owner_q"
        (root / "server-owner.json").write_text(json.dumps({"owner": owner}))
        os.chmod(root / "server-owner.json", 0o600)

        with patch.object(sb, "STATE", state_path), \
             patch.object(sb, "SESSIONS", sessions_path), \
             patch.object(sb.common, "HERE", self.root), \
             patch.object(groups, "STORE", groups_path):
            ldr = sb.Leader("n1", ["n1"], root, stop=threading.Event(),
                            transport=relay.Transport(root, "n1", ["n1"]), log=lambda m: None)
            ldr.claim()
            worker_started = threading.Event()
            release_worker = threading.Event()
            worker_saved = threading.Event()

            def inflight_worker():
                worker_started.set()
                release_worker.wait(5.0)
                with ldr.lock:
                    ldr.state["after_wait"] = True
                worker_saved.set()

            ldr._workers.spawn(inflight_worker, name="test-worker")
            self.assertTrue(worker_started.wait(5.0))
            quiesce_done = threading.Event()

            def do_quiesce():
                ldr.quiesce()
                quiesce_done.set()

            qt = threading.Thread(target=do_quiesce, daemon=True)
            qt.start()
            time.sleep(0.05)
            # Release worker while quiesce() is waiting for workers: must not deadlock on Leader.lock!
            release_worker.set()
            self.assertTrue(worker_saved.wait(5.0), "worker deadlocked acquiring Leader.lock during quiesce")
            self.assertTrue(quiesce_done.wait(5.0), "quiesce deadlocked waiting for worker")
            qt.join(timeout=2.0)

    def test_server_run_node_cooldown_does_not_leak_stop_forwarder_threads(self):
        root = self.root / "node_shared"
        root.mkdir(mode=0o700)
        stop = threading.Event()
        attempts = [0]

        class FakeRelay:
            cleanup_ok = True

            def __init__(self, *a, **kw):
                pass

            def serve(self, ev):
                ev.wait(5.0)

        class FakeLeader:
            def __init__(self, *a, **kw):
                self.epoch = ""

            def run(self):
                attempts[0] += 1
                if attempts[0] >= 4:
                    stop.set()
                    return "stopped"
                return "profile_not_ready"

            def quiesce(self):
                return True

        with patch.object(sb, "config_problem", return_value=""), \
             patch.object(sb.common, "setting", side_effect=lambda k, d=None: {"n1": "host1"} if k == "SERVER_NODES" else d):
            before = [t.name for t in threading.enumerate() if t.name == "stop-fwd"]
            rc = sb.run_node(
                "n1", root, stop=stop, log=lambda m: None,
                leader_factory=FakeLeader, relay_factory=FakeRelay,
                bus=lambda: "stopped", stop_own_bus=lambda **kw: True,
                heartbeat_every=0.05, leader_poll=0.01, leader_cooldown=0.0,
            )
            after = [t.name for t in threading.enumerate() if t.name == "stop-fwd"]
        self.assertEqual(rc, 0)
        self.assertEqual(attempts[0], 4)
        self.assertEqual(after, before, "cooldown retries must not leak stop-fwd daemon threads")


class AdapterMenuSyncLifecycleBatchAndOffLockTests(unittest.TestCase):
    def setUp(self):
        L2.GroupManagerTests.setUp(self)
        self.here_patch = patch.object(groups, "HERE", Path(self.tmp.name))
        self.here_patch.start()
        self.spawn_patch = patch.object(groups, "SPAWNED", Path(self.tmp.name) / "spawned.json")
        self.spawn_patch.start()
        self.gm.boot_time = lambda: None
        self.gm._spawn_bg = lambda fn: None

    def tearDown(self):
        self.spawn_patch.stop()
        self.here_patch.stop()
        L2.GroupManagerTests.tearDown(self)

    def ready(self):
        L2.GroupManagerTests.ready(self)

    def _make_real_herdr(self, screen_box, sent_out, on_rpc=None):
        real = object.__new__(herdr_adapter.HerdrAdapter)
        real._check = lambda *a, **kw: {"agent_status": "blocked"}
        real.read = lambda *a, **kw: screen_box[0]

        def rpc(args, **kwargs):
            sent_out.append(list(args))
            if callable(on_rpc):
                on_rpc(args, screen_box)
            return {}

        real._call = rpc
        return real

    def test_adapter_expected_menu_verification_local_and_remote_positive_and_swap_races(self):
        # 1. Local HerdrAdapter.send_keys: menu swap after navigation must NOT send Enter.
        self.ready()
        self.adapter.status_value = "blocked"
        scr = [" Proceed?\n ❯ Yes\n   No\n Enter to confirm · Esc to cancel\n"]
        self.adapter.screen_text = scr[0]
        sent = []

        def swap_on_down(args, box):
            if args[-1] == "down":
                box[0] = " Delete all files?\n ❯ Yes, delete everything\n   No\n Enter to confirm · Esc to cancel\n"
                self.adapter.screen_text = box[0]

        real = self._make_real_herdr(scr, sent, on_rpc=swap_on_down)
        self.adapter.send_keys = real.send_keys
        self.gm.handle(L2.gev("no", mid="om_menu_swap"))
        self.assertFalse(any(cmd[-1] == "enter" for cmd in sent), "Enter confirmed a swapped menu")

        # 2. Local HerdrAdapter.send_keys: same menu but cursor stayed on Yes -> must NOT send Enter.
        scr2 = [" Proceed?\n ❯ Yes\n   No\n Enter to confirm · Esc to cancel\n"]
        self.adapter.screen_text = scr2[0]
        sent2 = []
        real2 = self._make_real_herdr(scr2, sent2)  # cursor never moves to No
        self.adapter.send_keys = real2.send_keys
        self.gm.handle(L2.gev("no", mid="om_menu_cursor_stuck"))
        self.assertFalse(any(cmd[-1] == "enter" for cmd in sent2), "Enter fired when cursor did not reach target")

        # 3. Local HerdrAdapter.send_keys: positive same-menu nav moves cursor to No -> sends Enter.
        scr3 = [" Proceed?\n ❯ Yes\n   No\n Enter to confirm · Esc to cancel\n"]
        self.adapter.screen_text = scr3[0]
        sent3 = []

        def move_to_no(args, box):
            if args[-1] == "down":
                box[0] = " Proceed?\n   Yes\n ❯ No\n Enter to confirm · Esc to cancel\n"
                self.adapter.screen_text = box[0]

        real3 = self._make_real_herdr(scr3, sent3, on_rpc=move_to_no)
        self.adapter.send_keys = real3.send_keys
        self.gm.handle(L2.gev("no", mid="om_menu_ok"))
        self.assertEqual([cmd[-1] for cmd in sent3], ["down", "enter"])

        # 4. Local HerdrAdapter.type_text: menu swap after pane send-text must NOT send Enter; positive sends Enter.
        scr4 = ["──────────\nAllow?\n  1. Yes\n❯ \n"]
        sent4 = []

        def swap_on_type(args, box):
            if args[:2] == ["pane", "send-text"]:
                box[0] = "──────────\nDelete everything?\n❯ 1. Yes\n  2. No\n"

        real4 = self._make_real_herdr(scr4, sent4, on_rpc=swap_on_type)
        spec4 = remote_agent.build_expected_menu("type", scr4[0])
        with self.assertRaises(AdapterError) as ctx4:
            real4.type_text(self.gm.bindings["w1/alpha"], "custom reply", human=True, expected_menu=spec4)
        self.assertEqual(ctx4.exception.code, "delivery_unknown:menu_changed")
        self.assertFalse(any(cmd[-1] == "enter" for cmd in sent4))

        scr5 = ["──────────\nAllow?\n  1. Yes\n❯ \n"]
        sent5 = []

        def echo_on_type(args, box):
            if args[:2] == ["pane", "send-text"]:
                box[0] = "──────────\nAllow?\n  1. Yes\n❯ custom reply\n"

        real5 = self._make_real_herdr(scr5, sent5, on_rpc=echo_on_type)
        spec5 = remote_agent.build_expected_menu("type", scr5[0])
        real5.type_text(self.gm.bindings["w1/alpha"], "custom reply", human=True, expected_menu=spec5)
        self.assertEqual([cmd[1] for cmd in sent5], ["send-text", "send-keys"])
        self.assertEqual(sent5[-1][-1], "enter")

        # 5. Local HerdrAdapter.send_keys for folder trust: swap after down refuses Enter; positive allows Enter.
        folder_a = str(Path(self.tmp.name) / "projA")
        folder_b = str(Path(self.tmp.name) / "projB")
        os.makedirs(folder_a, exist_ok=True)
        os.makedirs(folder_b, exist_ok=True)
        trust_no_a = (
            f" Accessing workspace:\n\n {folder_a}\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n\n"
            " ❯ No, exit\n"
            "   Yes, I trust this folder\n"
        )
        trust_yes_a = (
            f" Accessing workspace:\n\n {folder_a}\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n\n"
            "   No, exit\n"
            " ❯ Yes, I trust this folder\n"
        )
        trust_yes_b = (
            f" Accessing workspace:\n\n {folder_b}\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n\n"
            "   No, exit\n"
            " ❯ Yes, I trust this folder\n"
        )
        scr_t1 = [trust_no_a]
        sent_t1 = []
        real_t1 = self._make_real_herdr(
            scr_t1, sent_t1,
            on_rpc=lambda args, box: box.__setitem__(0, trust_yes_b) if args[-1] == "down" else None,
        )
        spec_t = remote_agent.build_expected_menu(
            "trust", trust_no_a, keys=["down", "enter"], trust_folder=folder_a, trust_remote=False,
        )
        with self.assertRaises(AdapterError) as ctx_t1:
            real_t1.send_keys(self.gm.bindings["w1/alpha"], ["down", "enter"], human=True,
                              require_blocked=True, expected_menu=spec_t)
        self.assertEqual(ctx_t1.exception.code, "delivery_unknown:menu_changed")
        self.assertFalse(any(cmd[-1] == "enter" for cmd in sent_t1))

        scr_t2 = [trust_no_a]
        sent_t2 = []
        real_t2 = self._make_real_herdr(
            scr_t2, sent_t2,
            on_rpc=lambda args, box: box.__setitem__(0, trust_yes_a) if args[-1] == "down" else None,
        )
        real_t2.send_keys(self.gm.bindings["w1/alpha"], ["down", "enter"], human=True,
                          require_blocked=True, expected_menu=spec_t)
        self.assertEqual([cmd[-1] for cmd in sent_t2], ["down", "enter"])

        # 6. Server relay schema validation + RemoteAdapter/CompositeAdapter forwarding + remote_agent.send().
        good_hello = {
            "op": "hello", "mode": "send", "action": "keys", "sid": "sid-1", "pid": 123,
            "pane": "%1", "req": "r1", "label": "n1", "keys": ["down", "enter"],
            "require_blocked": True, "expected_menu": spec_t,
        }
        ok_h, _, _, _, why_h = relay._validate_agent_hello(
            good_hello, body_len=0, has_eof=True, has_valid_epoch=True, expected_route_labels={"n1"},
        )
        self.assertTrue(ok_h, why_h)
        bad_hello = dict(good_hello, expected_menu={"mode": "choose", "semantic_sha": "not-hex"})
        ok_b, _, _, _, why_b = relay._validate_agent_hello(
            bad_hello, body_len=0, has_eof=True, has_valid_epoch=True, expected_route_labels={"n1"},
        )
        self.assertFalse(ok_b)
        self.assertEqual(why_b, "bad_expected_menu")
        good_type_hello = {
            "op": "hello", "mode": "send", "action": "type", "sid": "sid-1", "pid": 123,
            "pane": "%1", "req": "r2", "label": "n1", "text": "custom reply",
            "expected_menu": spec5,
        }
        ok_th, _, _, _, why_th = relay._validate_agent_hello(
            good_type_hello, body_len=0, has_eof=True, has_valid_epoch=True, expected_route_labels={"n1"},
        )
        self.assertTrue(ok_th, why_th)
        bad_type_hello = dict(good_type_hello, expected_menu={"mode": "type", "semantic_sha": "xyz"})
        ok_tb, _, _, _, why_tb = relay._validate_agent_hello(
            bad_type_hello, body_len=0, has_eof=True, has_valid_epoch=True, expected_route_labels={"n1"},
        )
        self.assertFalse(ok_tb)
        self.assertEqual(why_tb, "bad_expected_menu")

        written_reqs = []

        class FakeRemoteBackend:
            lock = threading.RLock()
            hosts = {"n1": "n1"}

            def link_state(self, lb):
                return {"status": "connected"}

            def remembered(self, lb, sid):
                return None

            def display_name(self, lb, r, sessions):
                return r.get("name") or "a"

            @property
            def snapshots(self):
                return {"n1": {"sessions": [{"sid": "sid-1", "pid": 123, "pane": "%1", "name": "a", "cwd": "/tmp"}]}}

            @property
            def states(self):
                return {"sid-1": {"status": "blocked"}}

            def write(self, label, req, timeout=45):
                written_reqs.append(dict(req))
                return {"stage": "submitted"}

        rad = remote_backend.RemoteAdapter(FakeRemoteBackend())
        comp = remote_backend.CompositeAdapter(self.adapter, rad)
        rb = rad.bind("n1:%1")
        comp.send_keys(rb, ["down", "enter"], human=True, require_blocked=True, expected_menu=spec_t)
        self.assertEqual(written_reqs[-1].get("expected_menu"), spec_t)
        self.assertTrue(written_reqs[-1].get("require_blocked"))

        # Direct remote_agent.send() menu-swap vs positive verification on tmux pane.
        class _FakeProc:
            def __init__(self, stdout=b"", rc=0):
                self.stdout = stdout
                self.stderr = b""
                self.returncode = rc

        for swap_after_down in (True, False):
            pane_scr = [" Proceed?\n ❯ Yes\n   No\n Enter to confirm · Esc to cancel\n"]
            tmux_keys_sent = []
            spec_rem = remote_agent.build_expected_menu("choose", pane_scr[0], digit="2", keys=["down", "enter"])

            def fake_run(cmd, **kw):
                if cmd[:2] == ["tmux", "list-panes"]:
                    return _FakeProc(b"%1\t100\t/dev/pts/1\t0\n")
                if cmd[:2] == ["tmux", "capture-pane"]:
                    return _FakeProc(pane_scr[0].encode("utf-8"))
                if cmd[:2] == ["tmux", "send-keys"]:
                    tmux_keys_sent.append(cmd[-1])
                    if cmd[-1] == "Down":
                        pane_scr[0] = (
                            " Delete all files?\n ❯ Yes, delete everything\n   No\n Enter to confirm · Esc to cancel\n"
                            if swap_after_down else
                            " Proceed?\n   Yes\n ❯ No\n Enter to confirm · Esc to cancel\n"
                        )
                    return _FakeProc(b"")
                return _FakeProc(b"")

            fake_agent = remote_agent.Agent(out=io.StringIO(), home=self.tmp.name, run=fake_run)
            fake_agent.rdev = None
            req = {"op": "hello", "mode": "send", "action": "keys", "sid": "sid-1", "pid": 100,
                   "pane": "%1", "keys": ["down", "enter"], "require_blocked": True, "expected_menu": spec_rem}
            fake_rec = {"sid": "sid-1", "pid": 100, "pane": "%1", "agent": "claude",
                        "cwd": self.tmp.name, "starttime": 1, "procStart": 1}
            with patch.object(remote_agent, "discover", return_value=([fake_rec], [])), \
                 patch.object(remote_agent, "all_panes", return_value={"%1": {"pane_pid": 100, "tty": "/dev/pts/1"}}), \
                 patch.object(remote_agent, "tmux_panes", return_value={"%1": {"pane_pid": 100, "tty": "/dev/pts/1"}}), \
                 patch.object(remote_agent, "is_ancestor", return_value=True), \
                 patch.object(remote_agent, "proc_stat", return_value={"starttime": 1, "tty_nr": 0, "tpgid": 100, "pgrp": 100}):
                res = remote_agent.send(fake_agent, req, sleep=lambda _: None)
            if swap_after_down:
                self.assertEqual(res.get("stage"), "unknown", res)
                self.assertEqual(res.get("reason"), "menu_changed", res)
                self.assertEqual(tmux_keys_sent, ["Down"])
            else:
                self.assertEqual(res.get("stage"), "submitted", res)
                self.assertEqual(tmux_keys_sent, ["Down", "Enter"])

        # Direct remote_agent.send() action="type" menu-swap after paste refuses Enter on tmux pane.
        type_scr = ["──────────\nAllow?\n  1. Yes\n❯ \nEnter to confirm · Esc to cancel\n"]
        type_sent = []
        spec_type_rem = remote_agent.build_expected_menu("type", type_scr[0])

        def fake_type_run(cmd, **kw):
            if cmd[:2] == ["tmux", "list-panes"]:
                return _FakeProc(b"%1\t100\t/dev/pts/1\t0\n")
            if cmd[:2] == ["tmux", "capture-pane"]:
                return _FakeProc(type_scr[0].encode("utf-8"))
            if cmd[:2] == ["tmux", "paste-buffer"]:
                type_scr[0] = "──────────\nDelete everything?\n❯ 1. Yes\n  2. custom note\nEnter to confirm · Esc to cancel\n"
                return _FakeProc(b"")
            if cmd[:2] == ["tmux", "send-keys"]:
                type_sent.append(cmd[-1])
                return _FakeProc(b"")
            return _FakeProc(b"")

        fake_agent_t = remote_agent.Agent(out=io.StringIO(), home=self.tmp.name, run=fake_type_run)
        fake_agent_t.rdev = None
        req_t = {"op": "hello", "mode": "send", "action": "type", "sid": "sid-1", "pid": 100,
                 "pane": "%1", "text": "custom note", "expected_menu": spec_type_rem}
        fake_rec_t = {"sid": "sid-1", "pid": 100, "pane": "%1", "agent": "claude",
                      "cwd": self.tmp.name, "starttime": 1, "procStart": 1}
        with patch.object(remote_agent, "discover", return_value=([fake_rec_t], [])), \
             patch.object(remote_agent, "all_panes", return_value={"%1": {"pane_pid": 100, "tty": "/dev/pts/1"}}), \
             patch.object(remote_agent, "tmux_panes", return_value={"%1": {"pane_pid": 100, "tty": "/dev/pts/1"}}), \
             patch.object(remote_agent, "is_ancestor", return_value=True), \
             patch.object(remote_agent, "proc_stat", return_value={"starttime": 1, "tty_nr": 0, "tpgid": 100, "pgrp": 100}):
            res_t = remote_agent.send(fake_agent_t, req_t, sleep=lambda _: None)
        self.assertEqual(res_t.get("stage"), "unknown", res_t)
        self.assertEqual(res_t.get("reason"), "menu_changed", res_t)
        self.assertEqual(type_sent, [])

    def test_versioned_sync_rejects_stale_pass_and_concurrent_lifecycle_mutations(self):
        # 1. Older sync paused in Stage 2 off-lock argv_of must not overwrite newer sync's PID/sid binding.
        self.ready()
        started, release = threading.Event(), threading.Event()
        failures = []

        def argv_of(pid):
            if pid == 4242:
                started.set()
                if not release.wait(3):
                    raise RuntimeError("barrier timed out")
            return ["claude"]

        self.adapter.argv_of = argv_of
        old_bind = self.adapter.bind
        self.adapter.bind = lambda pane: dataclasses.replace(
            old_bind(pane), native_session_value=self.sessions[self.adapter.pid]["sessionId"]
        )

        def old_sync():
            try:
                self.gm.sync(force=True)
            except Exception as exc:
                failures.append(exc)

        worker = threading.Thread(target=old_sync, daemon=True)
        worker.start()
        self.assertTrue(started.wait(2))
        try:
            self.adapter.pid = 5555
            self.sessions[5555] = {"sessionId": "sid-new", "cwd": self.cwd, "name": "alpha"}
            self.gm.sync(force=True)
            self.assertEqual(self.gm.bindings["w1/alpha"].pid, 5555)
        finally:
            release.set()
            worker.join(4)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(self.gm.bindings["w1/alpha"].pid, 5555)
        self.assertEqual(self.gm.groups["w1/alpha"]["session_id"], "sid-new")

        # 2. Concurrent close during Stage 2 off-lock pause: stale sync must not rebind closed group.
        started2, release2 = threading.Event(), threading.Event()
        self.adapter.argv_of = lambda pid: (
            (started2.set(), release2.wait(3)) if pid == 5555 else None, ["claude"]
        )[1]
        self.gm.groups["w1/alpha"]["argv_pid"] = 9999  # force Stage 1 argv prefetch
        t2 = threading.Thread(target=lambda: self.gm.sync(force=True), daemon=True)
        t2.start()
        self.assertTrue(started2.wait(2))
        try:
            self.assertTrue(self.gm.finalize("w1/alpha", "concurrent close"))
            self.assertEqual(self.gm.groups["w1/alpha"]["status"], "closed")
        finally:
            release2.set()
            t2.join(4)
        self.assertEqual(self.gm.groups["w1/alpha"]["status"], "closed")
        self.assertNotIn("w1/alpha", self.gm.bindings)

    def test_lifecycle_bound_finalize_blocks_rebound_exit_and_reappeared_missing_session_while_allowing_retries(self):
        # 1. Rebound session during exit() poll must NOT be dissolved.
        self.ready()
        g = self.gm.groups["w1/alpha"]
        b = self.gm.bindings["w1/alpha"]

        def old_pid_gone(_):
            self.adapter.pid = 5555
            self.sessions[5555] = {"sessionId": "sid-new", "cwd": self.cwd, "name": "alpha"}
            self.adapter.bind = lambda pane: dataclasses.replace(b, pid=5555, native_session_value="sid-new")
            self.gm.sync(force=True)
            self.assertEqual(g["session_id"], "sid-new")
            return False

        with patch.object(groups, "pid_alive", side_effect=old_pid_gone):
            res = self.gm.exit("w1/alpha", g, b)
        self.assertFalse(res)
        self.assertEqual(g["status"], "active")
        self.assertEqual(g["session_id"], "sid-new")

        # 2. Delayed missing-session dissolution token must NOT dissolve a session that reappeared.
        with self.gm.lock:
            g["missing_since"] = int(self.now[0]) - groups.MISSING_GRACE - 10
            self.gm._clear_binding_locked("w1/alpha")
            stale_missing_tok = self.gm._dissolve_token_locked("w1/alpha", g, missing_since=g["missing_since"])
        self.gm.sync(force=True)  # session is live -> clears missing_since and rebinds
        self.assertFalse(self.gm.finalize("w1/alpha", "delayed missing", auth_token=stale_missing_tok))
        self.assertEqual(g["status"], "active")

        # 3. Genuine /exit still dissolves even if tail() cleared the dead binding before exit() woke up.
        cur_b = self.gm.bindings["w1/alpha"]

        def clear_dead_binding_and_die(_):
            with self.gm.lock:
                self.gm._clear_binding_locked("w1/alpha", expected=cur_b)
            return False

        with patch.object(groups, "pid_alive", side_effect=clear_dead_binding_and_die):
            res_ok = self.gm.exit("w1/alpha", g, cur_b)
        self.assertTrue(res_ok)
        self.assertEqual(g["status"], "closed")

        # 4. Failed DELETE stays closing with retry token; next sync retries and finishes closed cleanly.
        self.adapter.pid = 6666
        self.sessions[6666] = {"sessionId": "sid-retry", "cwd": self.cwd, "name": "alpha"}
        self.adapter.bind = lambda pane: dataclasses.replace(cur_b, pid=6666, native_session_value="sid-retry")
        self.now[0] += 60
        self.gm.sync(force=True)
        g2 = self.gm.groups["w1/alpha"]
        self.assertEqual(g2["status"], "active")
        orig_api = self.gm.api
        delete_calls = [0]

        def flaky_delete(method, path, **kw):
            if method == "DELETE":
                delete_calls[0] += 1
                if delete_calls[0] == 1:
                    return False, None, "transient_500"
            return orig_api(method, path, **kw)

        self.gm.api = flaky_delete
        self.assertFalse(self.gm.finalize("w1/alpha", "transient test"))
        self.assertEqual(g2["status"], "closing")
        self.assertTrue(g2.get("closing_attempt"))
        # Wrong closing_attempt is rejected; matching sync retry completes dissolution.
        self.assertFalse(self.gm.finalize("w1/alpha", "bad retry", closing_attempt="wrong-token"))
        self.gm.sync(force=True)
        self.assertEqual(g2["status"], "closed")
        self.assertEqual(delete_calls[0], 2)

    def test_tail_durable_pending_batch_retries_without_loss_or_partial_duplicates_across_restart(self):
        # 1. Single-turn failure on poll 1 must retry and deliver on poll 2 before committing EOF.
        self.ready()
        g = self.gm.groups["w1/alpha"]
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "message": {"content": "task 1"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "unique result 1"}]}},
            {"type": "system", "subtype": "turn_duration"},
        )
        orig_off = g["offset"]
        with patch.object(self.gm.poster, "post", side_effect=OSError("injected post failure")):
            with self.assertRaises(OSError):
                self.gm.tail()
        self.assertEqual(g["offset"], orig_off)
        self.assertIsInstance(g.get("pending_batch"), dict)
        self.gm.tail()
        saved = json.loads(self.gm.store.read_text())["groups"]["w1/alpha"]
        self.assertGreater(saved["offset"], orig_off)
        self.assertNotIn("pending_batch", saved)
        self.assertEqual(sum(1 for s in self.sent if "unique result 1" in s["text"]), 1)

        # 2. Partial-batch failure (2 turns in one read) + crash/reload: turn A delivered once, turn B retried once.
        off2 = g["offset"]
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "message": {"content": "task A"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "reply alpha A"}]}},
            {"type": "system", "subtype": "turn_duration"},
            {"type": "user", "message": {"content": "task B"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "reply beta B"}]}},
            {"type": "system", "subtype": "turn_duration"},
        )
        real_post = self.gm.poster.post
        post_calls = [0]

        def fail_second(*a, **kw):
            post_calls[0] += 1
            if post_calls[0] == 2:
                raise OSError("fail on second turn")
            return real_post(*a, **kw)

        with patch.object(self.gm.poster, "post", side_effect=fail_second):
            with self.assertRaises(OSError):
                self.gm.tail()
        self.assertEqual(g["offset"], off2)
        self.assertEqual(sum(1 for s in self.sent if "reply alpha A" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply beta B" in s["text"]), 0)

        # Reload a brand-new GroupManager from disk to simulate crash recovery.
        reloaded = groups.GroupManager(
            self.adapter, owner=L2.OWNER, bot_name="bot", send=self.gm.send, api=self.gm.api,
            lark=self.gm.lark, clock=lambda: self.now[0], sleep=lambda _: None,
            store=self.gm.store, asks_dir=self.gm.asks_dir, registry_path=self.reg,
            session_file=self.gm.session_file, projects_root=self.projects, log=lambda _: None,
        )
        reloaded.boot_time = lambda: None
        reloaded._spawn_bg = lambda fn: None
        reloaded.sync(force=True)
        reloaded.tail()
        # Turn A must NOT duplicate; Turn B must be delivered exactly once; second tail produces 0 more posts.
        self.assertEqual(sum(1 for s in self.sent if "reply alpha A" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply beta B" in s["text"]), 1)
        reloaded.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply alpha A" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply beta B" in s["text"]), 1)

    def test_off_lock_remote_notice_note_model_resume_all_and_ask_deliver(self):
        # 1. _remote_notice in tail() must release GroupManager.lock before network send.
        self.ready()
        g = self.gm.groups["w1/alpha"]
        g["remote"] = True
        self.adapter.status_value = "refused:approval_required"
        self.adapter.notice = lambda *a: "approval required"
        acquired = []

        def probe_lock_from_thread():
            def reader():
                ok = self.gm.lock.acquire(timeout=0.5)
                acquired.append(ok)
                if ok:
                    self.gm.lock.release()
            t = threading.Thread(target=reader, daemon=True)
            t.start()
            t.join(1.5)

        orig_send = self.gm.poster.send
        self.gm.poster.send = lambda *a, **kw: (probe_lock_from_thread(), orig_send(*a, **kw))[1]
        self.gm.tail()
        self.assertEqual(acquired, [True], "_remote_notice held GroupManager.lock during send")

        # 2. _note_model verification post in tail() must release GroupManager.lock before send.
        acquired.clear()
        g["remote"] = False
        self.adapter.status_value = "idle"
        g["switch_expect"] = {"at": 0, "model": "claude-opus-5-5", "effort": "high"}
        L2.GroupManagerTests.write(
            self,
            {"type": "assistant", "effort": "high", "message": {"model": "claude-opus-5-5", "content": []}},
        )
        self.gm.tail()
        self.assertEqual(acquired, [True], "_note_model verification post held GroupManager.lock")

        # 3. _resume_all must run os.path.isdir, _held, and adapter.resume_session off GroupManager.lock.
        acquired.clear()
        real_cwd = Path(self.tmp.name) / "resume_proj"
        real_cwd.mkdir(exist_ok=True)
        g["cwd"] = str(real_cwd)
        g["start_argv"] = ["claude"]
        g["permission_provenance"] = {
            "version": 1, "source": "observed_argv", "kind": "claude",
            "policy": "default", "perm_args": [], "complete": True,
            "pid": g["pid"], "session_id": g["session_id"],
        }
        orig_isdir = os.path.isdir

        def probed_isdir(p):
            if str(p) == str(real_cwd):
                probe_lock_from_thread()
            return orig_isdir(p)

        self.adapter.resume_session = lambda *a, **kw: (probe_lock_from_thread(), {"pane": "w1:p9"})[1]
        item = ("w1/alpha", g, g["session_id"], "claude", str(real_cwd), None, None, "idle")
        with patch.object(groups.os.path, "isdir", side_effect=probed_isdir), \
             patch.object(self.gm, "_held", side_effect=lambda *a, **kw: (probe_lock_from_thread(), False)[1]):
            self.gm._resume_all([item], self.now[0] - 5)
        self.assertEqual(acquired, [True, True, True, True], "_resume_all held GroupManager.lock during I/O or post")


class MenuCursorHandoffCheckpointAndResumeTests(unittest.TestCase):
    def setUp(self):
        L2.GroupManagerTests.setUp(self)
        self._patches = [
            patch.object(groups, "HERE", Path(self.tmp.name)),
            patch.object(groups, "SPAWNED", Path(self.tmp.name) / "spawned.json"),
        ]
        for p in self._patches:
            p.start()
        self.gm.boot_time = lambda: None
        self.gm.background = lambda fn: None

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        L2.GroupManagerTests.tearDown(self)

    def ready(self):
        L2.GroupManagerTests.ready(self)

    def _reload_manager(self):
        gm = groups.GroupManager(
            self.adapter, owner=L2.OWNER, bot_name="bot", send=self.gm.send,
            api=self.gm.api, lark=self.gm.lark, clock=lambda: self.now[0],
            sleep=lambda _: None, store=self.gm.store, asks_dir=self.gm.asks_dir,
            registry_path=self.reg, session_file=self.gm.session_file,
            projects_root=self.projects, log=lambda _: None,
        )
        gm.boot_time = lambda: None
        gm.background = lambda fn: None
        return gm

    @staticmethod
    def _make_real_herdr(screen_box, sent_calls, status_box=None):
        adapter = object.__new__(herdr_adapter.HerdrAdapter)
        adapter._check = lambda *a, **kw: {"agent_status": (status_box[0] if status_box else "blocked")}
        adapter.read = lambda *a, **kw: screen_box[0]
        adapter._call = lambda args, **kw: sent_calls.append(list(args)) or {}
        return adapter

    def test_single_enter_cursor_verification_local_remote_and_missing_cursor(self):
        self.ready()
        binding = self.gm.bindings["w1/alpha"]
        before = " Proceed?\n   Yes\n ❯ No\n Enter to confirm · Esc to cancel\n"
        moved = " Proceed?\n ❯ Yes\n   No\n Enter to confirm · Esc to cancel\n"
        missing = " Proceed?\n   Yes\n   No\n Enter to confirm · Esc to cancel\n"
        self.assertEqual(groups.choice_keys(before, "2"), ["enter"])
        spec = remote_agent.build_expected_menu("choose", before, digit="2", keys=["enter"])
        self.assertEqual(spec["cursor_target"], 1)
        self.assertTrue(remote_agent.validate_expected_menu_spec(spec))
        bad_spec = dict(spec, question_sha="not-hex!")
        self.assertFalse(remote_agent.validate_expected_menu_spec(bad_spec))

        # Local HerdrAdapter: unchanged target succeeds; moved cursor and missing cursor fail closed.
        sent_ok = []
        self._make_real_herdr([before], sent_ok).send_keys(
            binding, ["enter"], human=True, require_blocked=True, expected_menu=spec,
        )
        self.assertEqual(len(sent_ok), 1)
        self.assertEqual(sent_ok[0][-1], "enter")

        for label, screen in (("moved", moved), ("missing", missing)):
            sent = []
            with self.assertRaises(herdr_adapter.AdapterError) as cm:
                self._make_real_herdr([screen], sent).send_keys(
                    binding, ["enter"], human=True, require_blocked=True, expected_menu=spec,
                )
            self.assertEqual(sent, [], f"local Enter sent on {label}: {cm.exception.code}")
            self.assertIn("menu_", cm.exception.code)

        # Remote remote_agent.send() (both tmux and herdr paths): unchanged succeeds, moved/missing refuse.
        class _Proc:
            def __init__(self, stdout=b""):
                self.stdout, self.stderr, self.returncode = stdout, b"", 0

        for backend_kind in ("tmux", "herdr"):
            for case_name, screen, expect_ok in (
                ("unchanged", before, True),
                ("moved", moved, False),
                ("missing", missing, False),
            ):
                sent = []

                def _run(cmd, _screen=screen, _sent=sent, **kw):
                    if cmd[:2] == ["tmux", "capture-pane"] or "read" in cmd:
                        return _Proc(_screen.encode())
                    if cmd[:2] == ["tmux", "send-keys"]:
                        _sent.append(cmd[-1])
                        return _Proc()
                    if "agent" in cmd and "send-keys" in cmd:
                        _sent.append(cmd[-1])
                        return _Proc(json.dumps({"result": {"ok": True}}))
                    if "agent" in cmd and "list" in cmd:
                        payload = {"result": {"agents": [{
                            "pane_id": "w1:p1", "agent": "claude", "agent_status": "blocked",
                            "pid": 100, "terminal_id": "term-1", "workspace_id": "w1",
                        }]}}
                        return _Proc(json.dumps(payload))
                    if "pane" in cmd and "process-info" in cmd:
                        payload = {"result": {"process_info": {"pane_id": "w1:p1", "foreground_processes": [{"pid": 100}]}}}
                        return _Proc(json.dumps(payload))
                    return _Proc()

                agent = remote_agent.Agent(out=io.StringIO(), home=self.tmp.name, run=_run)
                agent.rdev = None
                pane_id = "%1" if backend_kind == "tmux" else "h:w1:p1"
                rec = {"sid": "sid-1", "pid": 100, "pane": pane_id, "agent": "claude",
                       "cwd": self.tmp.name, "starttime": 1, "procStart": 1}
                panes = {pane_id: {
                    "pane_pid": 100, "tty": "/dev/pts/1", "agent": "claude", "agent_pid": 100,
                    "terminal_id": "term-1", "workspace": "w1", "status": "blocked",
                }}
                req = {"action": "keys", "sid": "sid-1", "pid": 100, "pane": pane_id,
                       "keys": ["enter"], "require_blocked": True, "expected_menu": spec}
                with patch.object(remote_agent, "HERDR_SESSION_NAME", "test-node"), \
                     patch.object(remote_agent, "discover", return_value=([rec], [])), \
                     patch.object(remote_agent, "all_panes", return_value=panes), \
                     patch.object(remote_agent, "tmux_panes", return_value=panes), \
                     patch.object(remote_agent, "herdr_bin", return_value="/usr/bin/herdr"), \
                     patch.object(remote_agent, "herdr_panes", return_value={
                         "h:w1:p1": {"pane_pid": 100, "tty": "/dev/pts/1", "agent_status": "blocked", "pid": 100}
                     }), \
                     patch.object(remote_agent, "is_ancestor", return_value=True), \
                     patch.object(remote_agent, "proc_stat", side_effect=lambda p, *a: {
                         "starttime": 1, "tty_nr": 0, "tpgid": 100, "pgrp": 100,
                         "ppid": 1, "comm": ("claude" if p == 100 else "zsh"), "uid": os.getuid(),
                     }):
                    res = remote_agent.send(agent, req, sleep=lambda _: None)
                if expect_ok:
                    self.assertEqual(res.get("stage"), "submitted", (backend_kind, case_name, res))
                    self.assertEqual(len(sent), 1, (backend_kind, case_name, sent))
                else:
                    self.assertEqual(res.get("stage"), "not_sent", (backend_kind, case_name, res))
                    self.assertEqual(sent, [], (backend_kind, case_name, sent))

    def test_type_menu_transition_preserves_original_question_and_rejects_replacement(self):
        orig_menu = (
            "──────────\n"
            "Choose a report title?\n"
            "❯ 1. Default\n"
            "  2. Type something\n"
            "Enter to confirm · Esc to cancel\n"
        )
        valid_inline = (
            "──────────\n"
            "Choose a report title?\n"
            "  1. Default\n"
            "❯ 2. \n"
            "Enter to confirm · Esc to cancel\n"
        )
        valid_free = "Choose a report title?\n❯ \n"
        valid_free_after = "Choose a report title?\n❯ alice\n"
        unrelated_free = "Name the account to delete?\n❯ \n"
        bare_free = "❯ \n"
        reordered = (
            "──────────\n"
            "Choose a report title?\n"
            "❯ 1. Delete everything\n"
            "  2. Type something\n"
            "Enter to confirm · Esc to cancel\n"
        )

        # Positive cases: valid inline and same-question free-text prompt both succeed.
        for label, after_select, after_type in (
            ("inline", valid_inline, valid_inline.replace("❯ 2. ", "❯ 2. alice")),
            ("same_question_free", valid_free, valid_free_after),
        ):
            self.ready()
            self.adapter.status_value = "blocked"
            screen = [orig_menu]
            sent = []
            real_h = self._make_real_herdr(screen, sent)
            orig_call = real_h._call

            def _call(args, _orig=orig_call, _scr=screen, _after_type=after_type, **kw):
                res = _orig(args, **kw)
                if args[:2] == ["pane", "send-text"]:
                    _scr[0] = _after_type
                return res

            real_h._call = _call
            self.adapter.read = lambda *a, _scr=screen, **kw: _scr[0]
            self.adapter.send_keys = real_h.send_keys
            self.adapter.type_text = real_h.type_text
            self.gm.sleep = lambda _, _scr=screen, _nxt=after_select: _scr.__setitem__(0, _nxt)
            self.gm.handle(L2.gev("/type alice", mid=f"om_type_ok_{label}"))
            self.assertTrue(any(c[:2] == ["pane", "send-text"] for c in sent), (label, sent))
            self.assertTrue(any(c[:2] == ["agent", "send-keys"] and c[-1] == "enter" for c in sent), (label, sent))

        # Negative cases: unrelated free-text, bare context-free prompt, and reordered options refuse send-text.
        for label, bad_screen in (
            ("unrelated_free", unrelated_free),
            ("bare_free", bare_free),
            ("reordered", reordered),
        ):
            self.ready()
            self.adapter.status_value = "blocked"
            screen = [orig_menu]
            sent = []
            real_h = self._make_real_herdr(screen, sent)
            self.adapter.read = lambda *a, _scr=screen, **kw: _scr[0]
            self.adapter.send_keys = real_h.send_keys
            self.adapter.type_text = real_h.type_text
            self.gm.sleep = lambda _, _scr=screen, _bad=bad_screen: _scr.__setitem__(0, _bad)
            self.gm.handle(L2.gev("/type alice", mid=f"om_type_bad_{label}"))
            self.assertFalse(any(c[:2] == ["pane", "send-text"] for c in sent), (label, sent))
            self.assertFalse(any(c[:2] == ["agent", "send-keys"] and c[-1] == "enter" for c in sent), (label, sent))

        # Direct remote_agent.verify_expected_menu checks for type mode.
        spec = remote_agent.build_expected_menu("type", orig_menu, type_digit="2")
        self.assertTrue(remote_agent.verify_expected_menu(valid_free, spec, phase="before")[0])
        self.assertTrue(remote_agent.verify_expected_menu(valid_free_after, spec, phase="before_enter", typed_text="alice")[0])
        self.assertFalse(remote_agent.verify_expected_menu(unrelated_free, spec, phase="before")[0])
        self.assertFalse(remote_agent.verify_expected_menu(bare_free, spec, phase="before")[0])

    def test_pending_batch_background_notify_handoff_and_post_send_done_save_idempotency(self):
        # 1. Background notify.py check pending across crash/reload must NOT commit offset prematurely.
        self.ready()
        g = self.gm.groups["w1/alpha"]
        queued = []
        self.gm.background = queued.append
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "timestamp": "2026-11-30T00:00:00Z", "message": {"content": "bg task"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "bg final answer"}]}},
            {"type": "system", "subtype": "turn_duration"},
        )
        with patch.object(groups.levels, "notes_since", return_value=["earlier progress"]):
            self.gm.tail()
        self.assertEqual(len(queued), 1)
        self.assertIsInstance(g.get("pending_batch"), dict)
        self.assertEqual(g["offset"], 0)
        self.assertEqual(sum("bg final answer" in s["text"] for s in self.sent), 0)

        # Reload simulates crash before background thread ran; recovery delivers once and commits offset.
        reloaded = self._reload_manager()
        reloaded.sync(force=True)
        reloaded.tail()
        self.assertEqual(sum("bg final answer" in s["text"] for s in self.sent), 1)
        rg = reloaded.groups["w1/alpha"]
        self.assertNotIn("pending_batch", rg)
        self.assertGreater(rg["offset"], 0)

        # 2. In-process background check suppressing a duplicate notify.py post commits offset without posting.
        off_before = rg["offset"]
        queued2 = []
        reloaded.background = queued2.append
        reloaded.repeats = lambda notes, reply: True
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "timestamp": "2026-11-30T00:01:00Z", "message": {"content": "dup task"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "already notified reply"}]}},
            {"type": "system", "subtype": "turn_duration"},
        )
        with patch.object(groups.levels, "notes_since", return_value=["already notified reply"]):
            reloaded.tail()
        self.assertEqual(len(queued2), 1)
        self.assertEqual(rg["offset"], off_before)
        queued2[0]()
        self.assertNotIn("pending_batch", rg)
        self.assertGreater(rg["offset"], off_before)
        self.assertEqual(sum("already notified reply" in s["text"] for s in self.sent), 0)

        # 3. Closed background executor (_bg_closed) must keep item pending and never commit offset.
        off_closed = rg["offset"]
        reloaded.background = reloaded._spawn_bg
        reloaded.stop_and_join()
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "timestamp": "2026-11-30T00:02:00Z", "message": {"content": "shutdown task"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "reply during shutdown"}]}},
            {"type": "system", "subtype": "turn_duration"},
        )
        with patch.object(groups.levels, "notes_since", return_value=["progress"]):
            reloaded.tail()
        self.assertEqual(rg["offset"], off_closed)
        self.assertIsInstance(rg.get("pending_batch"), dict)
        reloaded2 = self._reload_manager()
        reloaded2.sync(force=True)
        reloaded2.tail()
        self.assertEqual(sum("reply during shutdown" in s["text"] for s in self.sent), 1)

        # 4. Crash after send succeeds and before done record persists must NOT duplicate on reload.
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "message": {"content": "idemp task"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "unique once only"}]}},
            {"type": "system", "subtype": "turn_duration"},
        )
        real_save = reloaded2.save
        calls = [0]

        def fail_second_save():
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("crash after send before done persists")
            return real_save()

        with patch.object(reloaded2, "save", side_effect=fail_second_save):
            with self.assertRaises(OSError):
                reloaded2.tail()
        self.assertEqual(sum("unique once only" in s["text"] for s in self.sent), 1)
        reloaded3 = self._reload_manager()
        reloaded3.sync(force=True)
        reloaded3.tail()
        self.assertEqual(sum("unique once only" in s["text"] for s in self.sent), 1)

        # 5. Poster.post propagates stable seed to send/send_card callables declaring `seed`.
        seen_seeds = []

        def send_with_seed(text, *, chat_id=None, mention=None, seed=None):
            seen_seeds.append(seed)
            return ["om_1"]

        poster = groups.levels.Poster(send_with_seed, root=Path(self.tmp.name) / "glog", clock=lambda: self.now[0])
        poster.post("oc_seed", groups.levels.RESULT, "hello", seed="batch1:0")
        poster.post("oc_seed", groups.levels.RESULT, "hello", seed="batch1:0")
        self.assertEqual(seen_seeds, ["batch1:0"])

        # 6. Retry/reload after partial batch failure must NOT rerun net_retry bookkeeping into second_fail.
        rg3 = reloaded3.groups["w1/alpha"]
        rg3.pop("net_retry_used", None)
        rg3.pop("net_retry_pending", None)
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "message": {"content": "net err turn"}},
            {"type": "assistant", "isApiErrorMessage": True,
             "message": {"content": [{"type": "text", "text": "Connection error: ECONNRESET"}]}},
        )
        with patch.object(reloaded3.poster, "post", side_effect=OSError("transient post fail")):
            with self.assertRaises(OSError):
                reloaded3.tail()
        self.assertTrue(rg3.get("net_retry_used"))
        reloaded4 = self._reload_manager()
        reloaded4.sync(force=True)
        sent_idx = len(self.sent)
        reloaded4.tail()
        new_texts = [s["text"] for s in self.sent[sent_idx:]]
        self.assertTrue(any("连接错误，这一轮中断了" in t for t in new_texts), new_texts)
        self.assertFalse(any("续上以后又因连接错误中断" in t for t in new_texts), new_texts)

    def test_active_tracker_checkpoint_across_all_three_engines_and_invalidation(self):
        # 1. Claude TurnTracker: unfinished turn + secret redaction + pre-redaction pending digest preservation.
        self.ready()
        g = self.gm.groups["w1/alpha"]
        self.adapter.status_value = "working"
        synth_tok = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        full_prompt = f"check token {synth_tok} please"
        full_h, probe_h = remote_agent.prompt_digests(full_prompt)
        g["pending"] = [{"origin": "group", "mention": "ou_colleague",
                         "prompt_full_sha256": full_h, "probe_sha256": probe_h, "turn_gen": 1}]
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "message": {"content": full_prompt}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": f"partial reply with {synth_tok}"}]}},
        )
        self.gm.tail()
        self.gm.save()
        raw_store = self.gm.store.read_text()
        self.assertNotIn(synth_tok, raw_store)
        saved_g = json.loads(raw_store)["groups"]["w1/alpha"]
        self.assertIsInstance(saved_g.get("tracker_state"), dict)

        reloaded = self._reload_manager()
        reloaded.sync(force=True)
        L2.GroupManagerTests.write(self, {"type": "system", "subtype": "turn_duration"})
        self.adapter.status_value = "idle"
        reloaded.tail()
        matches = [s for s in self.sent if "partial reply with" in s["text"]]
        self.assertEqual(len(matches), 1)
        self.assertNotIn(synth_tok, matches[0]["text"])
        self.assertEqual(matches[0].get("mention"), "ou_colleague")

        # 2. Mixed batch: [Turn 1 complete, Turn 2 unfinished] with pre-send failure + crash/reload.
        L2.GroupManagerTests.write(
            self,
            {"type": "user", "message": {"content": "turn 1"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "done turn 1"}]}},
            {"type": "system", "subtype": "turn_duration"},
            {"type": "user", "message": {"content": "turn 2"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": "unfinished turn 2"}]}},
        )
        with patch.object(reloaded.poster, "post", side_effect=OSError("fail before turn 1")):
            with self.assertRaises(OSError):
                reloaded.tail()
        reloaded2 = self._reload_manager()
        reloaded2.sync(force=True)
        reloaded2.tail()
        self.assertEqual(sum("done turn 1" in s["text"] for s in self.sent), 1)
        self.assertEqual(sum("unfinished turn 2" in s["text"] for s in self.sent), 0)
        L2.GroupManagerTests.write(self, {"type": "system", "subtype": "turn_duration"})
        reloaded2.tail()
        self.assertEqual(sum("unfinished turn 2" in s["text"] for s in self.sent), 1)

        # 3. CodexTracker and AgyTracker snapshot/restore round-trips.
        ct = groups.transcript.CodexTracker()
        self.assertIsNone(ct.feed({"type": "event_msg", "payload": {"type": "user_message", "message": f"codex {synth_tok}"}}))
        self.assertIsNone(ct.feed({
            "type": "event_msg",
            "payload": {"type": "item_completed", "item": {
                "type": "AgentMessage", "phase": "final_answer", "content": [{"text": "codex draft"}],
            }},
        }))
        csnap = ct.snapshot(redact_fn=common.redact)
        self.assertIsNotNone(csnap)
        self.assertNotIn(synth_tok, json.dumps(csnap))
        ct2 = groups.transcript.CodexTracker()
        self.assertTrue(ct2.restore(csnap))
        cturn = ct2.feed({"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": ""}})
        self.assertIsNotNone(cturn)
        self.assertEqual(cturn.reply, "codex draft")

        at = groups.transcript.AgyTracker()
        self.assertIsNone(at.feed({"type": "USER_INPUT", "content": f"agy {synth_tok}"}))
        self.assertIsNone(at.feed({"type": "PLANNER_RESPONSE", "content": "step 1", "tool_calls": [{"id": "1"}]}))
        asnap = at.snapshot(redact_fn=common.redact)
        self.assertIsNotNone(asnap)
        self.assertNotIn(synth_tok, json.dumps(asnap))
        at2 = groups.transcript.AgyTracker()
        self.assertTrue(at2.restore(asnap))
        aturn = at2.feed({"type": "PLANNER_RESPONSE", "content": "agy final"})
        self.assertIsNotNone(aturn)
        self.assertEqual(aturn.reply, "agy final")

        # 4. Stale tracker_state is invalidated on session_id change or local file truncation.
        rg2 = reloaded2.groups["w1/alpha"]
        rg2["tracker_state"] = {
            "version": 1, "transcript": rg2["transcript"], "session_id": rg2["session_id"],
            "fgen": None, "offset": rg2["offset"] + 999, "state": csnap,
        }
        fresh_t = groups.transcript.TurnTracker()
        self.assertFalse(groups.GroupManager._restore_tracker_state_locked(rg2, fresh_t, rg2["offset"], None))
        self.assertNotIn("tracker_state", rg2)

    def test_remote_tail_pending_batch_replay_coalescing_and_fgen_reset(self):
        self.ready()
        key = "w1/alpha"
        g = self.gm.groups[key]
        g["remote"] = True
        g["transcript"] = "remote:n1:/tmp/synthetic-transcript.jsonl"
        g["offset"], g["fgen"] = 0, "generation-1"
        tail = remote_backend.RemoteTail(
            None, "n1", g["session_id"], "/tmp/synthetic-transcript.jsonl", fgen="generation-1", offset=0,
        )
        self.gm.tails[key] = tail
        turn_entries = lambda tag: [
            {"type": "user", "message": {"content": f"task {tag}"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": f"remote reply {tag}"}]}},
            {"type": "system", "subtype": "turn_duration"},
        ]
        entries_ab = turn_entries("A") + turn_entries("B")
        ev_ab = {"ev": "entries", "fgen": "generation-1", "start": 0, "end": 600, "items": entries_ab}
        tail.on_event(ev_ab)

        actual_post = self.gm.poster.post
        calls = [0]

        def fail_second(*a, **kw):
            calls[0] += 1
            if calls[0] == 2:
                raise OSError("synthetic pre-send failure")
            return actual_post(*a, **kw)

        with patch.object(self.gm.poster, "post", side_effect=fail_second):
            with self.assertRaises(OSError):
                self.gm.tail()

        # Reload with coalesced replay (A + B + new C in one event from start=0, end=900).
        reloaded = self._reload_manager()
        binding = self.gm.bindings[key]
        rec = dict(g)
        rec.update(remote=True, transcript=g["transcript"])
        reloaded.discover = lambda: [(key, rec, binding)]
        self.adapter.open_tail = lambda grp, offset=None, fgen=None: remote_backend.RemoteTail(
            None, "n1", grp["session_id"], "/tmp/synthetic-transcript.jsonl", fgen=fgen, offset=offset,
        )
        reloaded.sync(force=True)
        resumed_tail = reloaded.tails[key]
        self.assertEqual(resumed_tail.request()["offset"], 0)
        resumed_tail.on_event({
            "ev": "entries", "fgen": "generation-1", "start": 0, "end": 900,
            "items": entries_ab + turn_entries("C"),
        })
        reloaded.tail()
        counts = [sum(f"remote reply {t}" in s["text"] for s in self.sent) for t in ("A", "B", "C")]
        self.assertEqual(counts, [1, 1, 1])

        # Subsequent later batch (start=900, end=1200) must NOT be trimmed.
        resumed_tail.on_event({
            "ev": "entries", "fgen": "generation-1", "start": 900, "end": 1200,
            "items": turn_entries("D") + turn_entries("E"),
        })
        reloaded.tail()
        self.assertEqual(sum("remote reply D" in s["text"] for s in self.sent), 1)
        self.assertEqual(sum("remote reply E" in s["text"] for s in self.sent), 1)

        # Different fgen reset must clear old tracker state and deliver new generation turns.
        resumed_tail.on_event({"ev": "reset", "fgen": "generation-2", "at": 0})
        resumed_tail.on_event({
            "ev": "entries", "fgen": "generation-2", "start": 0, "end": 200,
            "items": turn_entries("F"),
        })
        reloaded.tail()
        self.assertEqual(sum("remote reply F" in s["text"] for s in self.sent), 1)

    def test_resume_all_guarded_launch_and_stale_completion_rejection(self):
        self.ready()
        g = self.gm.groups["w1/alpha"]
        cwd = Path(self.tmp.name) / "resume-guard"
        cwd.mkdir()
        g["cwd"] = str(cwd)
        g["start_argv"] = ["claude"]
        g["permission_provenance"] = {
            "version": 1, "source": "observed_argv", "kind": "claude",
            "policy": "default", "perm_args": [], "complete": True,
            "pid": g["pid"], "session_id": g["session_id"],
        }
        item = ("w1/alpha", g, g["session_id"], "claude", str(cwd), None, None, "idle")

        # 1. Leadership lost during off-lock _held(): must raise before resume_session.
        leading = [True]
        resumed = []

        class _Lost(Exception):
            pass

        self.gm.set_leader_check(lambda: leading[0], _Lost)
        self.gm._held = lambda *a: (leading.__setitem__(0, False), False)[1]
        self.adapter.resume_session = lambda *a, **kw: resumed.append(a) or {"pane": "w1:p9"}
        with self.assertRaises(_Lost):
            self.gm._resume_all([item], self.now[0] - 5)
        self.assertEqual(resumed, [])

        # 2. Owner change during off-lock _held(): Stage 3 skips launch without calling resume_session.
        leading[0] = True
        self.gm._held = lambda *a: (self.gm.set_owner("ou_new_owner"), False)[1]
        self.gm._resume_all([item], self.now[0] - 5)
        self.assertEqual(resumed, [])
        self.gm.set_owner(L2.OWNER)

        # 3. Group paused/mutated during resume_session(): Stage 5 rejects stale completion token.
        orig_pane = g["pane_id"]
        self.gm._held = lambda *a: False

        def mutate_during_resume(*a, **kw):
            resumed.append(a)
            with self.gm.lock:
                g["status"] = "paused"
                self.gm._bump_group_rev_locked("w1/alpha")
            return {"pane": "w1:stale_pane"}

        self.adapter.resume_session = mutate_during_resume
        sent_before = len(self.sent)
        self.gm._resume_all([item], self.now[0] - 5)
        self.assertEqual(len(resumed), 1)
        self.assertEqual(g["pane_id"], orig_pane)
        self.assertNotIn("resume_op_token", g)
        self.assertFalse(any("接回来了" in s["text"] for s in self.sent[sent_before:]))

    def test_off_lock_menu_preparation_and_write_guard_control_revalidation(self):
        # 1. _choose: read() runs off GroupManager.lock; concurrent /input off aborts keystroke at write_guard.
        self.ready()
        g = self.gm.groups["w1/alpha"]
        g["remote"] = True
        g["remote_input"] = True
        self.adapter.status_value = "blocked"
        menu_screen = " Proceed?\n ❯ Yes\n   No\n Enter to confirm · Esc to cancel\n"
        sent_keys = []
        real_h = self._make_real_herdr([menu_screen], sent_keys)
        self.adapter.send_keys = real_h.send_keys
        acquired = []

        def read_with_concurrent_disable(*a, **kw):
            def control():
                ok = self.gm.lock.acquire(timeout=0.2)
                acquired.append(ok)
                if ok:
                    try:
                        g["remote_input"] = False
                    finally:
                        self.gm.lock.release()
            t = threading.Thread(target=control, daemon=True)
            t.start()
            t.join(1.0)
            return menu_screen

        self.adapter.read = read_with_concurrent_disable
        self.gm.handle(L2.gev("no", mid="om_choose_race"))
        self.assertEqual(acquired, [True])
        self.assertEqual(sent_keys, [])

        # 2. _type_in_menu: read() runs off GroupManager.lock; concurrent /input off aborts write_guard.
        g["remote_input"] = True
        type_screen = "──────────\nChoose title?\n❯ 1. Default\n  2. Type something\nEnter to confirm · Esc to cancel\n"
        sent_type = []
        real_h2 = self._make_real_herdr([type_screen], sent_type)
        self.adapter.send_keys = real_h2.send_keys
        self.adapter.type_text = real_h2.type_text
        acquired.clear()

        def read_type_with_concurrent_disable(*a, **kw):
            def control():
                ok = self.gm.lock.acquire(timeout=0.2)
                acquired.append(ok)
                if ok:
                    try:
                        g["remote_input"] = False
                    finally:
                        self.gm.lock.release()
            t = threading.Thread(target=control, daemon=True)
            t.start()
            t.join(1.0)
            return type_screen

        self.adapter.read = read_type_with_concurrent_disable
        self.gm.handle(L2.gev("/type hello", mid="om_type_race"))
        self.assertEqual(acquired, [True])
        self.assertEqual(sent_type, [])

        # 3. _auto_trust: read_for_trust() runs off GroupManager.lock; concurrent leadership loss aborts write_guard.
        g3 = self.gm.groups["w1/alpha"]
        g3["remote"] = False
        g3.pop("auto_trust_done", None)
        trust_dir = Path(self.tmp.name) / "trusted-proj"
        trust_dir.mkdir(exist_ok=True)
        g3["cwd"] = str(trust_dir)
        common.write_json(Path(self.tmp.name) / "spawned.json", {
            "alpha": {"cwd": str(trust_dir), "at": int(self.now[0])},
        })
        trust_screen = (
            f"Accessing workspace:\n\n"
            f" {trust_dir}\n\n"
            f"Quick safety check: Is this a project you created or one you trust?\n\n"
            f" ❯ 1. Yes, I trust this folder\n"
            f"   2. No, exit\n\n"
            f" Enter to confirm · Esc to cancel\n"
        )
        sent_trust = []
        real_h3 = self._make_real_herdr([trust_screen], sent_trust)
        self.adapter.send_keys = real_h3.send_keys
        leading = [True]
        self.gm.set_leader_check(lambda: leading[0], herdr_adapter.AdapterError)
        acquired.clear()

        def read_trust_off_lock(*a, **kw):
            def control():
                ok = self.gm.lock.acquire(timeout=0.2)
                acquired.append(ok)
                if ok:
                    leading[0] = False
                    self.gm.lock.release()
            t = threading.Thread(target=control, daemon=True)
            t.start()
            t.join(1.0)
            return trust_screen

        self.adapter.read_for_trust = read_trust_off_lock
        with self.assertRaises(herdr_adapter.AdapterError) as cm:
            self.gm._auto_trust("w1/alpha", g3, self.gm.bindings["w1/alpha"])
        self.assertEqual(cm.exception.code, "leadership_lost")
        self.assertTrue(acquired and all(acquired))
        self.assertEqual(sent_trust, [])


class TransportGuardStreamResetAndReceiptTests(unittest.TestCase):
    """Regressions for transport-level write guards, off-lock prompt/resume preparation,
    input-row-only menu normalization, local/remote stream resets, segmented replay, and delivery receipts."""

    def setUp(self):
        L2.GroupManagerTests.setUp(self)
        self._patches = [
            patch.object(groups, "HERE", Path(self.tmp.name)),
            patch.object(groups, "SPAWNED", Path(self.tmp.name) / "spawned.json"),
        ]
        for p in self._patches:
            p.start()
        self.gm.boot_time = lambda: None
        self.gm.background = lambda fn: fn()

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        L2.GroupManagerTests.tearDown(self)

    def _ready(self):
        L2.GroupManagerTests.ready(self)

    def _new_manager(self, adapter):
        gm = groups.GroupManager(
            adapter, owner=L2.OWNER, bot_name="bot", send=self.gm.send,
            api=self.gm.api, lark=self.gm.lark, clock=lambda: self.now[0],
            sleep=lambda _: None, store=self.gm.store, asks_dir=self.gm.asks_dir,
            registry_path=self.reg, session_file=self.gm.session_file,
            projects_root=self.projects, log=lambda _: None,
        )
        gm.boot_time = lambda: None
        gm.background = lambda fn: fn()
        return gm

    @staticmethod
    def _turn(label: str):
        return [
            {"type": "user", "message": {"content": f"task {label}"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": f"reply {label}"}]}},
            {"type": "system", "subtype": "turn_duration"},
        ]

    @staticmethod
    def _write_entries(path: Path, entries):
        with path.open("a", encoding="utf-8") as f:
            for e in entries:
                f.write(json.dumps(e) + "\n")

    def _make_remote_adapter(self, run_fn):
        backend = remote_backend.RemoteBackend(
            {"h1": "user@host1"},
            link_factory=lambda lb, target, on_ev, log: SimpleNamespace(
                _send=lambda req: None, start=lambda: None, stop=lambda: None, stats={"state": "connected"},
            ),
            state_path=Path(self.tmp.name) / f"rb-state-{id(run_fn)}.json",
            stats_path=Path(self.tmp.name) / f"rb-stats-{id(run_fn)}.json",
            run=run_fn,
            log=lambda m: None,
        )
        backend.host_state["h1"] = {"status": "connected"}
        backend.snapshots["h1"] = {
            "sessions": [{
                "sid": "sid-1", "pid": 4242, "pane": "%0", "cwd": "/proj/a", "name": "alpha",
                "agent": "claude", "bare": False, "status": "blocked",
            }]
        }
        return backend, remote_backend.RemoteAdapter(backend)

    def test_remote_transport_write_guard_rechecks_after_payload_and_command_preparation(self):
        self._ready()
        g = self.gm.groups["w1/alpha"]
        g["remote"] = True
        g["remote_input"] = True
        g["workspace_id"] = "h1"
        binding = Binding(session="h1", workspace_id="h1", terminal_id="term-1", pane_id="h1:%0", pid=4242,
                          native_session_kind="id", native_session_value="sid-1")
        self.gm.bindings["w1/alpha"] = binding

        ssh_calls = []

        def fake_run(cmd, **kw):
            ssh_calls.append((cmd, kw.get("input")))
            out = json.dumps({"ev": "result", "stage": "submitted"}).encode("utf-8") + b"\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr=b"")

        backend, radapter = self._make_remote_adapter(fake_run)
        self.gm.adapter = radapter
        screen = "──────────\nConfirm action?\n❯ 1. Yes\n  2. No\nEnter to confirm · Esc to cancel\n"
        radapter.read = lambda b, lines=45: screen
        radapter.status = lambda b: "blocked"

        # 1. /input off during remote.payload() aborts send_keys before ssh run.
        def revoke_input_during_payload():
            self.assertTrue(self.gm.lock.acquire(timeout=0.2))
            try:
                g["remote_input"] = False
            finally:
                self.gm.lock.release()
            return b"#!/usr/bin/env python3\n"

        with patch.object(remote, "payload", side_effect=revoke_input_during_payload), \
                patch.object(remote, "command", return_value=["ssh", "host1"]):
            self.gm.handle(L2.gev("1", mid="om_rem_keys_revoke"))
        self.assertEqual(ssh_calls, [])

        # 2. Owner change during remote.command() aborts type_text before ssh run.
        g["remote_input"] = True
        type_screen = "──────────\nChoose title?\n❯ 1. Default\n  2. Type something\nEnter to confirm · Esc to cancel\n"
        radapter.read = lambda b, lines=45: type_screen
        stage = [0]

        def revoke_owner_on_second_command(target):
            stage[0] += 1
            if stage[0] == 2:
                self.gm.set_owner("ou_other_owner")
            return ["ssh", target]

        with patch.object(remote, "payload", return_value=b"#!/usr/bin/env python3\n"), \
                patch.object(remote, "command", side_effect=revoke_owner_on_second_command):
            self.gm.handle(L2.gev("/type custom", mid="om_rem_type_revoke"))
        # First call selected digit 2; second call (type_text) was revoked after remote.command() before run.
        self.assertEqual(len(ssh_calls), 1)
        self.gm.set_owner(L2.OWNER)
        ssh_calls.clear()

        # 3. Rebind during remote.payload() aborts prompt before ssh run.
        backend.snapshots["h1"]["sessions"][0]["status"] = "idle"
        radapter.status = lambda b: "idle"

        def rebind_during_payload():
            with self.gm.lock:
                self.gm._set_binding_locked(
                    "w1/alpha",
                    Binding(session="h1", workspace_id="h1", terminal_id="term-9", pane_id="h1:%9", pid=9999,
                            native_session_kind="id", native_session_value="sid-new"),
                )
            return b"#!/usr/bin/env python3\n"

        with patch.object(remote, "payload", side_effect=rebind_during_payload), \
                patch.object(remote, "command", return_value=["ssh", "host1"]):
            self.gm.handle(L2.gev("@Bot run this", mid="om_rem_prompt_rebind"))
        self.assertEqual(ssh_calls, [])

        # 4. Leadership loss during remote.payload() raises leadership_lost and aborts before ssh run.
        self.gm.bindings["w1/alpha"] = binding
        leading = [True]
        self.gm.set_leader_check(lambda: leading[0], AdapterError)

        def lose_leader_during_payload():
            leading[0] = False
            return b"#!/usr/bin/env python3\n"

        with patch.object(remote, "payload", side_effect=lose_leader_during_payload), \
                patch.object(remote, "command", return_value=["ssh", "host1"]):
            with self.assertRaises(AdapterError) as cm:
                self.gm._deliver("w1/alpha", g, binding, "hello", origin="group", require_owner=True)
        self.assertEqual(cm.exception.code, "leadership_lost")
        self.assertEqual(ssh_calls, [])

        # 5. Positive guarded remote prompt succeeds when valid.
        leading[0] = True
        with patch.object(remote, "payload", return_value=b"#!/usr/bin/env python3\n"), \
                patch.object(remote, "command", return_value=["ssh", "host1"]):
            self.gm._deliver("w1/alpha", g, binding, "hello ok", origin="group", require_owner=True)
        self.assertEqual(len(ssh_calls), 1)
        self.assertIn(b'"action": "prompt"', ssh_calls[0][1])

    def test_resume_session_guards_tab_create_and_agent_start_after_reusable_probe(self):
        self._ready()
        g = self.gm.groups["w1/alpha"]
        cwd_dir = Path(self.tmp.name) / "proj-a"
        cwd_dir.mkdir(exist_ok=True)
        g["cwd"] = str(cwd_dir)
        g["pane_id"] = "w1:p1"
        g["start_argv"] = ["claude", "--model", "sonnet"]
        g["permission_provenance"] = {
            "version": 1, "source": "observed_argv", "kind": "claude",
            "policy": "default", "perm_args": [], "complete": True,
            "pid": g["pid"], "process_start": g.get("process_start"), "session_id": g["session_id"],
        }
        self.gm.bindings.pop("w1/alpha", None)

        def make_herdr(reusable_fn, call_fn, run_fn):
            h = object.__new__(herdr_adapter.HerdrAdapter)
            h.executable = "herdr"
            h.session = "default"
            h.allowed = {"w1"}
            h.kinds = ("claude", "codex", "agy")
            h._env = lambda: {}
            h._target = lambda x: x
            h._agent_name = lambda name, kind: name
            h._reusable = reusable_fn
            h._call = call_fn
            h.run = run_fn
            return h

        sid = g["session_id"]
        item = ("w1/alpha", g, sid, "claude", str(cwd_dir), None, None, "idle")

        # 1. Leadership loss during _reusable() (reused-pane path) blocks agent start.
        leading = [True]
        self.gm.set_leader_check(lambda: leading[0], AdapterError)
        runs, calls = [], []
        h1 = make_herdr(
            reusable_fn=lambda *a, **kw: (leading.__setitem__(0, False), True)[1],
            call_fn=lambda args, **kw: calls.append(args) or {},
            run_fn=lambda cmd, **kw: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
        )
        self.gm.adapter = h1
        self.gm._held = lambda *a, **kw: False
        with self.assertRaises(AdapterError) as cm:
            self.gm._resume_all([item], self.now[0], "reboot")
        self.assertEqual(cm.exception.code, "leadership_lost")
        self.assertEqual(calls, [])
        self.assertEqual(runs, [])

        # 2. Owner change during _reusable() (new-tab path) blocks tab create AND agent start.
        leading[0] = True
        self.gm.set_owner(L2.OWNER)
        runs.clear()
        calls.clear()
        h2 = make_herdr(
            reusable_fn=lambda *a, **kw: (self.gm.set_owner("ou_new_owner"), False)[1],
            call_fn=lambda args, **kw: calls.append(args) or {"tab_id": "t9", "pane_id": "w1:p9"},
            run_fn=lambda cmd, **kw: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
        )
        self.gm.adapter = h2
        self.gm._resume_all([item], self.now[0], "reboot")
        self.assertEqual(calls, [])
        self.assertEqual(runs, [])
        self.gm.set_owner(L2.OWNER)

        # 3. Local group pause between tab create and agent start closes created tab and blocks agent start.
        runs.clear()
        calls.clear()

        def call_create_then_pause(args, **kw):
            calls.append(args)
            if args[:2] == ["tab", "create"]:
                # Mutate status right after tab create succeeds (before agent start guard runs).
                g["status"] = "paused"
                return {"tab_id": "t_cleanup", "pane_id": "w1:p8"}
            return {}

        h3 = make_herdr(
            reusable_fn=lambda *a, **kw: False,
            call_fn=call_create_then_pause,
            run_fn=lambda cmd, **kw: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
        )
        self.gm.adapter = h3
        self.gm._resume_all([item], self.now[0], "reboot")
        self.assertEqual([c[:2] for c in calls], [["tab", "create"], ["tab", "close"]])
        self.assertEqual(calls[1], ["tab", "close", "t_cleanup"])
        self.assertEqual(runs, [])
        g["status"] = "active"

        # 4. Leadership loss between tab create and agent start does NOT call tab close and raises leadership_lost.
        runs.clear()
        calls.clear()

        def call_create_then_lose_leader(args, **kw):
            calls.append(args)
            if args[:2] == ["tab", "create"]:
                leading[0] = False
                return {"tab_id": "t_no_close", "pane_id": "w1:p7"}
            return {}

        h4 = make_herdr(
            reusable_fn=lambda *a, **kw: False,
            call_fn=call_create_then_lose_leader,
            run_fn=lambda cmd, **kw: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
        )
        self.gm.adapter = h4
        with self.assertRaises(AdapterError) as cm4:
            self.gm._resume_all([item], self.now[0], "reboot")
        self.assertEqual(cm4.exception.code, "leadership_lost")
        self.assertEqual([c[:2] for c in calls], [["tab", "create"]])
        self.assertEqual(runs, [])

        # 5. Positive resume succeeds and records new pane.
        leading[0] = True
        runs.clear()
        calls.clear()
        h5 = make_herdr(
            reusable_fn=lambda *a, **kw: False,
            call_fn=lambda args, **kw: calls.append(args) or {"tab_id": "t_ok", "pane_id": "w1:p12"},
            run_fn=lambda cmd, **kw: runs.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
        )
        self.gm.adapter = h5
        self.gm._resume_all([item], self.now[0], "reboot")
        self.assertEqual([c[:2] for c in calls], [["tab", "create"]])
        self.assertEqual(len(runs), 1)
        self.assertEqual(g["pane_id"], "w1:p12")

    def test_type_menu_input_row_normalization_preserves_question_and_context_lines(self):
        self._ready()
        before = "──────────\nChoose a report title?\n  1. Keep default\n❯ 2. Type something\nEnter to confirm · Esc to cancel\n"
        spec = remote_agent.build_expected_menu("type", before, type_digit="2")

        def run_local(before_scr, after_scr, typed_text, use_spec=spec):
            box = [before_scr]
            sent = []
            h = object.__new__(herdr_adapter.HerdrAdapter)
            h._check = lambda *a, **kw: {"agent_status": "blocked"}
            h.read = lambda *a, **kw: box[0]

            def call(args, **kw):
                sent.append(args)
                if args[:2] == ["pane", "send-text"]:
                    box[0] = after_scr
                return {}

            h._call = call
            err = None
            try:
                h.type_text(self.gm.bindings["w1/alpha"], typed_text, human=True, expected_menu=use_spec)
            except AdapterError as exc:
                err = exc.code
            return err, sent

        # 1. Added dangerous question containing typed_text -> MUST reject before Enter (local & remote).
        err1, sent1 = run_local(
            "Choose a report title?\n❯ \n",
            "Choose a report title?\nDelete account alice?\n❯ alice\n",
            "alice",
        )
        self.assertEqual(err1, "delivery_unknown:menu_changed")
        self.assertFalse(any(c[:2] == ["agent", "send-keys"] for c in sent1))

        # 2. Added context containing paste-like token -> MUST reject before Enter.
        err2, sent2 = run_local(
            "Choose a report title?\n❯ \n",
            "Choose a report title?\n[Pasted text #1] wipe disk?\n❯ [Pasted text #1]\n",
            "long input",
        )
        self.assertEqual(err2, "delivery_unknown:menu_changed")
        self.assertFalse(any(c[:2] == ["agent", "send-keys"] for c in sent2))

        # 3. Replaced with unnumbered menu containing another option below cursor -> MUST reject before Enter.
        err3, sent3 = run_local(
            "Choose a report title?\n❯ \n",
            "Choose a report title?\n❯ alice\n  Delete all\n",
            "alice",
        )
        self.assertEqual(err3, "delivery_unknown:menu_changed")
        self.assertFalse(any(c[:2] == ["agent", "send-keys"] for c in sent3))

        # 4. Legitimate original question that already mentions the typed answer -> MUST allow Enter.
        q_with_ans = "──────────\nConfirm target alice?\n  1. Keep default\n❯ 2. Type something\nEnter to confirm · Esc to cancel\n"
        spec_same = remote_agent.build_expected_menu("type", q_with_ans, type_digit="2")
        err4, sent4 = run_local(
            "Confirm target alice?\n❯ \n",
            "Confirm target alice?\n❯ alice\n",
            "alice",
            use_spec=spec_same,
        )
        self.assertIsNone(err4)
        self.assertEqual([c[:2] for c in sent4], [["pane", "send-text"], ["agent", "send-keys"]])

        # 5. Valid wrapped continuation lines AND pasted placeholder in input row -> MUST allow Enter.
        err5, sent5 = run_local(
            "Choose a report title?\n❯ \n",
            "Choose a report title?\n❯ hello\n  world\n",
            "hello world",
        )
        self.assertIsNone(err5)
        self.assertEqual(sent5[-1][-1], "enter")

        err6, sent6 = run_local(
            "Choose a report title?\n❯ \n",
            "Choose a report title?\n❯ [Pasted text #1 +2 lines]\n",
            "long pasted custom reply",
        )
        self.assertIsNone(err6)
        self.assertEqual(sent6[-1][-1], "enter")

        # 6. Remote remote_agent.send(action='type') enforces the exact same input-row-only rule.
        remote_scr = ["Choose a report title?\n❯ \nEnter to confirm · Esc to cancel\n"]
        remote_calls = []

        def fake_remote_run(cmd, **kw):
            remote_calls.append(list(cmd))
            if cmd[:2] == ["tmux", "capture-pane"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=remote_scr[0].encode("utf-8"), stderr=b"")
            if cmd[:2] == ["tmux", "paste-buffer"] or (cmd[:2] == ["tmux", "send-keys"] and "-l" in cmd):
                remote_scr[0] = "Choose a report title?\nDelete account alice?\n❯ alice\nEnter to confirm · Esc to cancel\n"
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        agent = remote_agent.Agent(run=fake_remote_run)
        rec = {
            "sid": "sid-1", "pid": 100, "pane": "%0", "cwd": "/proj/a", "agent": "claude",
            "status": "blocked", "bare": False, "transcript": str(self.tpath),
            "starttime": 1, "procStart": 1, "tty": "/dev/pts/1",
        }
        panes = {"%0": {"pane_pid": 100, "tty": "/dev/pts/1", "agent": "claude", "agent_pid": 100,
                        "status": "blocked"}}
        req = {"action": "type", "sid": "sid-1", "pid": 100, "pane": "%0",
               "text": "alice", "expected_menu": spec}
        with patch.object(remote_agent, "discover", return_value=([rec], [])), \
                patch.object(remote_agent, "all_panes", return_value=panes), \
                patch.object(remote_agent, "tmux_panes", return_value=panes), \
                patch.object(remote_agent, "is_ancestor", return_value=True), \
                patch.object(remote_agent, "proc_stat", side_effect=lambda p, *a: {
                    "starttime": 1, "tty_nr": 0, "tpgid": 100, "pgrp": 100,
                    "ppid": 1, "comm": ("claude" if p == 100 else "zsh"), "uid": os.getuid(),
                }):
            res = remote_agent.send(agent, req, sleep=lambda _: None)
        self.assertEqual(res.get("stage"), "unknown")
        self.assertEqual(res.get("reason"), "menu_changed")
        self.assertFalse(any(c[-1] == "Enter" for c in remote_calls))

    def test_prompt_preflight_releases_manager_lock_and_blocks_obsolete_dispatch(self):
        self._ready()
        g = self.gm.groups["w1/alpha"]
        g["remote"] = True
        g["remote_input"] = True
        binding = self.gm.bindings["w1/alpha"]

        # 1. Local HerdrAdapter.prompt: _check(fresh=True) runs off GroupManager.lock;
        # concurrent /input off during preflight blocks agent prompt.
        calls = []
        lock_free = []
        h = object.__new__(herdr_adapter.HerdrAdapter)

        def check_off_lock(b, fresh=False):
            def control():
                ok = self.gm.lock.acquire(timeout=0.2)
                lock_free.append(ok)
                if ok:
                    try:
                        g["remote_input"] = False
                    finally:
                        self.gm.lock.release()
            t = threading.Thread(target=control, daemon=True)
            t.start()
            t.join(1.0)
            return {"agent_status": "idle"}

        h._check = check_off_lock
        h._call = lambda args, **kw: calls.append(args) or {}
        self.adapter.prompt = h.prompt
        self.gm.handle(L2.gev("@Bot run check", mid="om_prompt_preflight_off"))
        self.assertEqual(lock_free, [True])
        self.assertEqual(calls, [])

        # 2. Concurrent rebind during HerdrAdapter.prompt preflight aborts before agent prompt.
        g["remote_input"] = True
        lock_free.clear()

        def check_then_rebind(b, fresh=False):
            def control():
                ok = self.gm.lock.acquire(timeout=0.2)
                lock_free.append(ok)
                if ok:
                    try:
                        self.gm._set_binding_locked(
                            "w1/alpha",
                            Binding(session="w1", workspace_id="w1", terminal_id="term-99", pane_id="w1:p99", pid=9999,
                                    native_session_kind="id", native_session_value="sid-new"),
                        )
                    finally:
                        self.gm.lock.release()
            t = threading.Thread(target=control, daemon=True)
            t.start()
            t.join(1.0)
            return {"agent_status": "idle"}

        h._check = check_then_rebind
        with self.assertRaises(AdapterError) as cm:
            self.gm._deliver("w1/alpha", g, binding, "stale prompt", origin="group")
        self.assertEqual(cm.exception.code, "agent_identity_changed")
        self.assertEqual(lock_free, [True])
        self.assertEqual(calls, [])

        # 3. Positive local prompt dispatch succeeds off-lock and records pending attribution.
        self.gm.bindings["w1/alpha"] = binding
        g["remote"] = False
        h._check = lambda b, fresh=False: {"agent_status": "idle"}
        self.gm._deliver("w1/alpha", g, binding, "good prompt", origin="group")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:3], ["agent", "prompt", binding.pane_id])

        # 4. GroupManager.exit(): prompt preflight releases lock; leadership loss raises without posting error;
        # real adapter prompt error posts '/exit 没发进去' and returns False.
        calls.clear()
        leading = [True]
        self.gm.set_leader_check(lambda: leading[0], AdapterError)
        h._check = lambda b, fresh=False: (leading.__setitem__(0, False), {"agent_status": "idle"})[1]
        with self.assertRaises(AdapterError) as cm_ex:
            self.gm.exit("w1/alpha", g, binding)
        self.assertEqual(cm_ex.exception.code, "leadership_lost")
        self.assertEqual(calls, [])

        leading[0] = True
        self.sent.clear()
        h._check = lambda b, fresh=False: {"agent_status": "blocked"}
        ok_exit = self.gm.exit("w1/alpha", g, binding)
        self.assertFalse(ok_exit)
        self.assertTrue(any("/exit 没发进去" in s["text"] for s in self.sent))

    def test_local_tail_generation_invalidates_checkpoint_on_replacement_and_truncation(self):
        # 1. Atomic inode replacement with equal/larger size invalidates active checkpoint on reload.
        self._ready()
        self.adapter.status_value = "working"
        self._write_entries(self.tpath, self._turn("old")[:2])
        self.gm.tail()
        old_offset = self.gm.groups["w1/alpha"]["offset"]
        self.assertTrue(self.gm.groups["w1/alpha"].get("fgen"))
        self.assertIsInstance(self.gm.groups["w1/alpha"].get("tracker_state"), dict)

        repl = self.tpath.with_suffix(".repl")
        prefix = b"".join((json.dumps(e) + "\n").encode("utf-8") for e in self._turn("new")[:2])
        self.assertEqual(len(prefix), old_offset)
        repl.write_bytes(prefix + (json.dumps(self._turn("new")[-1]) + "\n").encode("utf-8"))
        os.replace(repl, self.tpath)

        reloaded = self._new_manager(self.adapter)
        reloaded.sync(force=True)
        self.assertNotIn("tracker_state", reloaded.groups["w1/alpha"])
        reloaded.tail()
        self.assertFalse(any("reply old" in s["text"] for s in self.sent))

        # 2. Direct Tail: in-place header overwrite and suffix truncation both trigger reset.
        p = Path(self.tmp.name) / "direct.jsonl"
        line1 = json.dumps({"type": "user", "message": {"content": "hello " + "x" * 260}}) + "\n"
        line2 = json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "ans"}]}}) + "\n"
        p.write_text(line1 + line2, encoding="utf-8")
        t = transcript.Tail(p, offset=len(line1.encode("utf-8")))
        self.assertEqual(len(t.read()), 1)
        self.assertFalse(t.consume_reset())
        # Overwrite first bytes in place (same inode, same size).
        with p.open("r+b") as fh:
            fh.seek(0)
            fh.write(b'{"type":"user","message":{"content":"ALT')
        self.assertEqual(t.read(), [])
        self.assertTrue(t.consume_reset())
        self.assertGreaterEqual(t.reset_epoch, 1)
        # In-place suffix truncation (same inode, smaller size).
        with p.open("r+b") as fh:
            fh.truncate(10)
        self.assertEqual(t.read(), [])
        self.assertTrue(t.consume_reset())
        self.assertGreaterEqual(t.reset_epoch, 2)

        # 3. Benign append-only growth from empty file preserves checkpoint across reload for Claude/Codex/agy.
        empty_p = Path(self.tmp.name) / "grow.jsonl"
        empty_p.write_bytes(b"")
        t_empty = transcript.Tail(empty_p, offset=0)
        fgen0 = t_empty.fgen
        self.assertIsNotNone(fgen0)
        self._write_entries(empty_p, self._turn("grow")[:2])
        t_reopen = transcript.Tail(empty_p, offset=0, fgen=fgen0)
        self.assertFalse(t_reopen.consume_reset())
        got = t_reopen.read()
        self.assertEqual(len(got), 2)
        self.assertNotEqual(t_reopen.fgen, fgen0)  # upgraded from head_len=0 to populated header
        # Subsequent append keeps exact same fgen and no reset.
        fgen1 = t_reopen.fgen
        self._write_entries(empty_p, [self._turn("grow")[-1]])
        t_reopen2 = transcript.Tail(empty_p, offset=t_reopen.offset, fgen=fgen1)
        self.assertFalse(t_reopen2.consume_reset())
        self.assertEqual(t_reopen2.fgen, fgen1)
        self.assertEqual(len(t_reopen2.read()), 1)

    def test_remote_same_fgen_truncation_clears_watermark_and_blocks_stale_batch_commit(self):
        # 1. Real FileTail preserves first 256 bytes and truncates suffix -> same fgen, new entries below old EOF delivered.
        rpath = Path(self.tmp.name) / "remote-trunc.jsonl"
        header = (json.dumps({"type": "metadata", "padding": "x" * 300}) + "\n").encode("utf-8")
        old_bytes = b"".join((json.dumps(e) + "\n").encode("utf-8") for e in self._turn("old"))
        rpath.write_bytes(header + old_bytes)
        fgen, end = remote_agent.FileTail.generation(rpath)
        producer = remote_agent.FileTail(str(rpath), fgen=fgen, offset=end)
        consumer = remote_backend.RemoteTail(None, "n1", "sid-1", str(rpath), fgen=fgen, offset=end)
        consumer.advance_checkpoint(end, fgen=fgen, notify=False)
        with rpath.open("r+b") as fh:
            fh.truncate(len(header))
        resets = producer.read()
        self.assertEqual(resets[0]["ev"], "reset")
        self.assertEqual(resets[0]["reason"], "truncated")
        self.assertEqual(resets[0]["fgen"], fgen)
        consumer.on_event(resets[0])
        self.assertEqual(consumer.reset_epoch, 1)
        with rpath.open("ab") as fh:
            fh.write(b"".join((json.dumps(e) + "\n").encode("utf-8") for e in self._turn("new")))
        for ev in producer.read():
            consumer.on_event(ev)
        self.assertTrue(consumer.consume_reset())
        tracker = transcript.TurnTracker()
        replies = [t.reply for t in (tracker.feed(e) for e in consumer.read()) if t]
        self.assertEqual(replies, ["reply new"])

        # 2. Completing a pre-reset pending_batch after same-fgen truncation must NOT reinstall stale watermark/offset.
        self._ready()
        g = self.gm.groups["w1/alpha"]
        rpath2 = Path(self.tmp.name) / "remote-batch-trunc.jsonl"
        rpath2.write_bytes(header + old_bytes)
        fgen2, end2 = remote_agent.FileTail.generation(rpath2)
        prod2 = remote_agent.FileTail(str(rpath2), fgen=fgen2, offset=len(header))
        rtail = remote_backend.RemoteTail(None, "n1", "sid-1", str(rpath2), fgen=fgen2, offset=len(header))
        self.gm.tails["w1/alpha"] = rtail
        self.gm.trackers["w1/alpha"] = transcript.TurnTracker()
        g["transcript"] = f"remote:n1:{rpath2}"
        g["offset"] = len(header)
        g["fgen"] = fgen2
        for ev in prod2.read():
            rtail.on_event(ev)
        # Hold batch delivery by returning a rejected receipt first.
        orig_send = self.gm.poster.send
        self.gm.poster.send = lambda *a, **kw: common.SendReceipt([], status="rejected", failed_chunks=1, reason="temp_deny")
        self.gm.tail()
        self.assertIsInstance(g.get("pending_batch"), dict)
        # While pending_batch is waiting, truncate suffix (same fgen!) and append a fresh turn below old EOF.
        with rpath2.open("r+b") as fh:
            fh.truncate(len(header))
        for ev in prod2.read():
            rtail.on_event(ev)
        self.assertEqual(rtail.reset_epoch, 1)
        with rpath2.open("ab") as fh:
            fh.write(b"".join((json.dumps(e) + "\n").encode("utf-8") for e in self._turn("fresh")))
        for ev in prod2.read():
            rtail.on_event(ev)
        # Restore sender: old pending_batch finishes WITHOUT reinstalling old watermark, then fresh turn delivers!
        self.gm.poster.send = orig_send
        self.sent.clear()
        self.gm.tail()
        self.assertTrue(any("reply old" in s["text"] for s in self.sent))
        self.assertTrue(any("reply fresh" in s["text"] for s in self.sent))

    def test_remote_segmented_replay_reconciliation_and_discontinuous_fail_closed(self):
        encode = lambda items: b"".join((json.dumps(e) + "\n").encode("utf-8") for e in items)

        def build_fixture(name: str):
            p = Path(self.tmp.name) / name
            p.write_bytes(encode(self._turn("A")))
            prod = remote_agent.FileTail(str(p), offset=0)
            first = prod.read(limit=280)
            with p.open("ab") as fh:
                fh.write(encode(self._turn("B")))
            second = prod.read(limit=280)
            orig = first[0]["items"] + second[0]["items"]
            self.assertEqual(len(orig), 6)
            with p.open("ab") as fh:
                fh.write(encode(self._turn("C")))
            rep = remote_agent.FileTail(str(p), fgen=prod.fgen, offset=0)
            chunks = []
            while rep.offset < p.stat().st_size:
                chunks.extend(rep.read(limit=280))
            self.assertGreaterEqual(len(chunks), 2)
            return p, prod.fgen, prod.offset, len(orig), chunks

        # 1. Incoming after advance_checkpoint, pre-queued before advance_checkpoint, and split across both.
        for mode in ("after", "before", "split"):
            p, fgen, target_end, count, chunks = build_fixture(f"seg-{mode}.jsonl")
            tail = remote_backend.RemoteTail(None, "n1", "sid-1", str(p), fgen=fgen, offset=0)
            if mode == "before":
                for ev in chunks:
                    tail.on_event(ev)
                tail.advance_checkpoint(target_end, fgen=fgen, start_offset=0, entry_count=count, notify=False)
            elif mode == "after":
                tail.advance_checkpoint(target_end, fgen=fgen, start_offset=0, entry_count=count, notify=False)
                for ev in chunks:
                    tail.on_event(ev)
            else:
                tail.on_event(chunks[0])
                tail.advance_checkpoint(target_end, fgen=fgen, start_offset=0, entry_count=count, notify=False)
                for ev in chunks[1:]:
                    tail.on_event(ev)
            tracker = transcript.TurnTracker()
            replies = [t.reply for t in (tracker.feed(e) for e in tail.read()) if t]
            self.assertEqual(replies, ["reply C"], f"mode={mode}")

        # 2. Skipped oversized record inside committed prefix keeps contiguous offset tracking intact.
        t_skip = remote_backend.RemoteTail(None, "n1", "sid-1", "/tmp/skip.jsonl", fgen="1:10:abc", offset=0)
        t_skip.advance_checkpoint(300, fgen="1:10:abc", start_offset=0, entry_count=3, notify=False)
        t_skip.on_event({"ev": "skipped", "fgen": "1:10:abc", "start": 0, "end": 120, "bytes": 120})
        self.assertEqual(t_skip.notes, [])  # already committed, no duplicate skip notice
        t_skip.on_event({"ev": "entries", "fgen": "1:10:abc", "start": 120, "end": 420,
                         "items": self._turn("B") + self._turn("C")})
        tr_skip = transcript.TurnTracker()
        self.assertEqual([t.reply for t in (tr_skip.feed(e) for e in t_skip.read()) if t], ["reply C"])

        # 3. Discontinuous overlapping chunk across watermark fails closed (drops overlap & refreshes remote cursor),
        # while a later clean chunk starting at >= watermark passes through.
        sent_reqs = []
        fake_backend = SimpleNamespace(links={"n1": SimpleNamespace(_send=lambda req: sent_reqs.append(req))})
        t_bad = remote_backend.RemoteTail(fake_backend, "n1", "sid-1", "/tmp/bad.jsonl", fgen="1:10:abc", offset=0)
        t_bad.advance_checkpoint(300, fgen="1:10:abc", start_offset=0, entry_count=3, notify=False)
        # Deliver discontinuous chunk starting at 50 (skipped 0..50) crossing watermark 300 -> must fail closed!
        t_bad.on_event({"ev": "entries", "fgen": "1:10:abc", "start": 50, "end": 420,
                        "items": self._turn("B") + self._turn("C")})
        self.assertEqual(t_bad.read(), [])
        self.assertTrue(sent_reqs and sent_reqs[-1]["offset"] == 300)
        # Clean chunk starting at >= 300 passes through.
        t_bad.on_event({"ev": "entries", "fgen": "1:10:abc", "start": 300, "end": 420, "items": self._turn("D")})
        tr_bad = transcript.TurnTracker()
        self.assertEqual([t.reply for t in (tr_bad.feed(e) for e in t_bad.read()) if t], ["reply D"])

    def test_structured_send_receipt_delivery_accounting_and_pending_batch_recovery(self):
        outbox_path = Path(self.tmp.name) / "outbox.json"

        # 1. Non-retryable rejection: NOT stamped delivered, pending_batch stays rejected, recovers when restored.
        self._ready()
        self._write_entries(self.tpath, self._turn("refused"))
        allow_send = [False]
        attempts = []

        def sender_switch(item):
            attempts.append(item)
            if not allow_send[0]:
                return False, None, "permission_denied"
            return True, f"om_ok_{len(attempts)}", ""

        self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed, sender=sender_switch, sleep=lambda _: None,
        )
        with patch.object(common, "OUTBOX", outbox_path):
            self.gm.tail()
            self.assertEqual(common.outbox_size(), 0)
            ledger = common.read_json(self.gm.poster.root / "oc_1.json", {})
            self.assertFalse(ledger.get("delivered"))
            g = self.gm.groups["w1/alpha"]
            pb = g.get("pending_batch")
            self.assertIsInstance(pb, dict)
            self.assertEqual(pb["outputs"][0]["state"], "rejected")
            self.assertFalse(pb["outputs"][0]["done"])
            self.assertEqual(g["offset"], 0)
            self.assertTrue(g.get("delivery_issues"))
            # Restore permission: next tail() retries and commits cleanly.
            allow_send[0] = True
            self.gm.tail()
            self.assertNotIn("pending_batch", g)
            self.assertGreater(g["offset"], 0)
            ledger2 = common.read_json(self.gm.poster.root / "oc_1.json", {})
            self.assertTrue(ledger2.get("delivered"))

        # 2. Multi-chunk partial failure -> durably quarantined (uncertain), NOT stamped delivered,
        # NOT blindly resent on next tail(), and releases stream so later healthy turns still deliver!
        g = self.gm.groups["w1/alpha"]
        off_before = g["offset"]
        big_reply = "A" * 5000  # splits into multiple chunks
        self._write_entries(self.tpath, [
            {"type": "user", "message": {"content": "big task"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": big_reply}]}},
            {"type": "system", "subtype": "turn_duration"},
        ])
        chunk_calls = []

        def partial_sender(item):
            chunk_calls.append(item)
            if len(chunk_calls) == 1:
                return True, "om_chunk_1", ""
            return False, None, "permission_denied"

        self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed, sender=partial_sender, sleep=lambda _: None,
        )
        with patch.object(common, "OUTBOX", outbox_path):
            self.gm.tail()
            self.assertNotIn("pending_batch", g)
            unc = g.get("uncertain_outputs") or []
            self.assertEqual(len(unc), 1)
            self.assertEqual(unc[0]["status"], "uncertain")
            self.assertEqual(unc[0]["landed_mids"], ["om_chunk_1"])
            self.assertGreater(g["offset"], off_before)
            ledger_u = common.read_json(self.gm.poster.root / "oc_1.json", {})
            self.assertIn(unc[0]["id"], ledger_u.get("uncertain") or {})
            self.assertNotIn(unc[0]["id"], ledger_u.get("delivered") or {})
            first_count = len(chunk_calls)
            # Subsequent tail() must NOT blindly resend uncertain partial output, and later turns deliver cleanly.
            self.gm.poster.send = self.gm.send
            self.sent.clear()
            self._write_entries(self.tpath, self._turn("after_uncertain"))
            self.gm.tail()
            self.assertEqual(len(chunk_calls), first_count)
            self.assertTrue(any("reply after_uncertain" in s["text"] for s in self.sent))

        # 3. Split card + rejected continuation: card_seed recorded, top-level seed NOT delivered, returns uncertain.
        card_calls = []
        poster_split = levels.Poster(
            send=lambda text, *, chat_id=None, mention=None, seed=None: common.send(
                text, chat_id=chat_id, mention=mention, seed=seed,
                sender=lambda item: (False, None, "permission_denied"), sleep=lambda _: None,
            ),
            send_card=lambda c, *, chat_id=None, seed=None: (card_calls.append(seed) or ("om_card_1", "")),
            owner=L2.OWNER, root=Path(self.tmp.name) / "grouplog_split", clock=lambda: self.now[0],
        )
        with patch.object(common, "OUTBOX", outbox_path):
            rcpt = poster_split.post("oc_split", levels.RESULT, "X" * (levels.CARD_TEXT_LIMIT + 50), seed="split:0")
        self.assertEqual(rcpt.status, "uncertain")
        self.assertFalse(rcpt.durable)
        self.assertEqual(list(rcpt), ["om_card_1"])
        self.assertTrue(poster_split.was_delivered("oc_split", "split:0:card"))
        self.assertFalse(poster_split.was_delivered("oc_split", "split:0"))

        # 4. Retryable transient error -> durably accepted into OUTBOX -> status="queued" (durable), commits batch!
        g.pop("pending_batch", None)
        self.gm.save()
        off_before_q = g["offset"]
        self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed,
            sender=lambda item: (False, None, "timeout"), sleep=lambda _: None,
        )
        self._write_entries(self.tpath, self._turn("queued_ok"))
        with patch.object(common, "OUTBOX", outbox_path):
            self.gm.tail()
            self.assertGreater(common.outbox_size(), 0)
            self.assertNotIn("pending_batch", g)
            self.assertGreater(g["offset"], off_before_q)


class PhaseAwareTypeEpochQuarantineOutboxAndRelayTests(unittest.TestCase):
    """Regressions for phase-aware custom-input selection, atomic remote read epochs,
    durable uncertain-output quarantine/liveness, non-evicting OUTBOX ownership,
    server relay off-lock preparation with admission/publication guards, and generation-bound completions."""

    def setUp(self):
        L2.GroupManagerTests.setUp(self)
        self._patches = [
            patch.object(groups, "HERE", Path(self.tmp.name)),
            patch.object(groups, "SPAWNED", Path(self.tmp.name) / "spawned.json"),
            patch.object(common, "OUTBOX", Path(self.tmp.name) / "outbox.json"),
            patch.object(common, "log", lambda _: None),
        ]
        for p in self._patches:
            p.start()
        self.gm.boot_time = lambda: None
        self.gm.background = lambda fn: fn()
        self.gm._spawn_bg = lambda fn: None
        L2.GroupManagerTests.ready(self)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        L2.GroupManagerTests.tearDown(self)

    def _reload_manager(self):
        gm = groups.GroupManager(
            self.adapter, owner=L2.OWNER, bot_name="bot", send=self.gm.send,
            api=self.gm.api, lark=self.gm.lark, clock=lambda: self.now[0],
            sleep=lambda _: None, store=self.gm.store, asks_dir=self.gm.asks_dir,
            registry_path=self.reg, session_file=self.gm.session_file,
            projects_root=self.projects, log=lambda _: None,
        )
        gm.boot_time = lambda: None
        gm.background = lambda fn: fn()
        gm._spawn_bg = lambda fn: None
        return gm

    @staticmethod
    def _turn(tag: str):
        return [
            {"type": "user", "message": {"content": f"task {tag}"}},
            {"type": "assistant", "message": {"content": [{"type": "text", "text": f"reply {tag}"}]}},
            {"type": "system", "subtype": "turn_duration"},
        ]

    @staticmethod
    def _encode(items):
        return b"".join((json.dumps(e) + "\n").encode("utf-8") for e in items)

    def test_type_selection_rejects_replaced_moved_and_duplicate_options_local_and_remote(self):
        before = "Choose a report title?\n❯ 1. Default\n  2. Type something\nEnter to confirm · Esc to cancel\n"
        spec = remote_agent.build_expected_menu("type", before, type_digit="2")
        bad_screens = {
            "replaced_option": before.replace("Type something", "Delete all reports"),
            "moved_digit": "Choose a report title?\n❯ 1. Type something\n  2. Default\nEnter to confirm · Esc to cancel\n",
            "duplicate_digit": "Choose a report title?\n❯ 1. Default\n  2. Type something\n  2. Delete all reports\nEnter to confirm · Esc to cancel\n",
            "already_blank": "Choose a report title?\n❯ 1. Default\n  2. \nEnter to confirm · Esc to cancel\n",
        }
        binding = self.gm.bindings["w1/alpha"]

        # 1. Local HerdrAdapter.send_keys refuses every mutated/replaced/moved/duplicate option screen.
        for name, scr in bad_screens.items():
            sent = []
            h = object.__new__(herdr_adapter.HerdrAdapter)
            h._check = lambda *a, **kw: {"agent_status": "blocked"}
            h.read = lambda *a, **kw: scr
            h._call = lambda args, **kw: sent.append(args) or {}
            with self.assertRaises(AdapterError, msg=name):
                h.send_keys(binding, ["2"], human=True, require_blocked=True, expected_menu=spec)
            self.assertEqual(sent, [], f"local selection fired on {name}")

        # 2. Remote remote_agent.send refuses replaced option before sending key '2'.
        for name in ("replaced_option", "moved_digit", "duplicate_digit"):
            scr = bad_screens[name]
            remote_calls = []

            def fake_run(cmd, _scr=scr, **kw):
                remote_calls.append(list(cmd))
                if cmd[:2] == ["tmux", "capture-pane"]:
                    return subprocess.CompletedProcess(cmd, 0, stdout=_scr.encode("utf-8"), stderr=b"")
                return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

            agent = remote_agent.Agent(run=fake_run)
            rec = {"sid": "sid-1", "pid": 100, "pane": "%0", "cwd": self.cwd, "agent": "claude",
                   "status": "blocked", "bare": False, "transcript": str(self.tpath),
                   "starttime": 1, "procStart": 1, "tty": "/dev/pts/1"}
            panes = {"%0": {"pane_pid": 100, "tty": "/dev/pts/1", "agent": "claude", "agent_pid": 100, "status": "blocked"}}
            req = {"action": "keys", "sid": "sid-1", "pid": 100, "pane": "%0",
                   "keys": ["2"], "require_blocked": True, "expected_menu": spec}
            with patch.object(remote_agent, "discover", return_value=([rec], [])), \
                    patch.object(remote_agent, "all_panes", return_value=panes), \
                    patch.object(remote_agent, "tmux_panes", return_value=panes), \
                    patch.object(remote_agent, "is_ancestor", return_value=True), \
                    patch.object(remote_agent, "proc_stat", side_effect=lambda p, *a: {
                        "starttime": 1, "tty_nr": 0, "tpgid": 100, "pgrp": 100,
                        "ppid": 1, "comm": ("claude" if p == 100 else "zsh"), "uid": os.getuid(),
                    }):
                res = remote_agent.send(agent, req, sleep=lambda _: None)
            self.assertEqual(res.get("stage"), "not_sent", name)
            self.assertFalse(any(c[:2] == ["tmux", "send-keys"] for c in remote_calls), name)

        # 3. Positive unchanged selection followed by inline AND free-text typing through final Enter succeeds.
        sent_ok = []
        box = [before]
        h_ok = object.__new__(herdr_adapter.HerdrAdapter)
        h_ok._check = lambda *a, **kw: {"agent_status": "blocked"}
        h_ok.read = lambda *a, **kw: box[0]

        def call_ok(args, **kw):
            sent_ok.append(list(args))
            if args[:2] == ["pane", "send-text"]:
                if "1. Default" in box[0]:
                    box[0] = "Choose a report title?\n  1. Default\n❯ 2. alice\nEnter to confirm · Esc to cancel\n"
                else:
                    box[0] = "Choose a report title?\n❯ alice\n"
            return {}

        h_ok._call = call_ok
        h_ok.send_keys(binding, ["2"], human=True, require_blocked=True, expected_menu=spec)
        self.assertEqual(sent_ok, [["agent", "send-keys", binding.pane_id, "2"]])
        # Inline transition:
        box[0] = "Choose a report title?\n  1. Default\n❯ 2. \nEnter to confirm · Esc to cancel\n"
        sent_ok.clear()
        h_ok.type_text(binding, "alice", human=True, expected_menu=spec)
        self.assertEqual([c[:2] for c in sent_ok], [["pane", "send-text"], ["agent", "send-keys"]])
        # Free-text transition preserving same question:
        box[0] = "Choose a report title?\n❯ \n"
        sent_ok.clear()
        h_ok.type_text(binding, "alice", human=True, expected_menu=spec)
        self.assertEqual([c[:2] for c in sent_ok], [["pane", "send-text"], ["agent", "send-keys"]])

    def test_remote_read_envelope_and_reset_epoch_interleavings_prevent_stale_cursor_and_feed(self):
        # 1. Concurrent reset during RemoteTail.read() batch unpacking never gets overwritten by stale cursor.
        tail = remote_backend.RemoteTail(None, "n1", "sid-1", "/tmp/syn", fgen="old", offset=0)
        tail.on_event({"ev": "entries", "fgen": "old", "start": 0, "end": 500, "items": self._turn("old")})
        batch = tail.queue[0]
        reset_done = threading.Event()
        workers = []

        def do_reset():
            tail.on_event({"ev": "reset", "old_fgen": "old", "fgen": "new", "at": 10})
            reset_done.set()

        class ResetDuringUnpack(tuple):
            def __getitem__(self, item):
                w = threading.Thread(target=do_reset, daemon=True)
                workers.append(w)
                w.start()
                reset_done.wait(0.2)
                return super().__getitem__(item)

        tail.queue[0] = ResetDuringUnpack(batch)
        tail.read()
        for w in workers:
            w.join(1.0)
            self.assertFalse(w.is_alive())
        self.assertEqual((tail.fgen, tail.offset), ("new", 10))
        self.assertEqual(tail.reset_epoch, 1)

        # 2. Same-fgen suffix truncation between drain and GroupManager application discards unfinished turn.
        path = Path(self.tmp.name) / "race-trunc.jsonl"
        header = self._encode([{"type": "metadata", "padding": "x" * 300}])
        path.write_bytes(header + self._encode(self._turn("old")[:2]))
        fgen, _ = remote_agent.FileTail.generation(path)
        prod = remote_agent.FileTail(str(path), fgen=fgen, offset=len(header))
        cons = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), fgen=fgen, offset=len(header))
        for ev in prod.read():
            cons.on_event(ev)
        self.gm.tails["w1/alpha"] = cons
        self.gm.trackers["w1/alpha"] = transcript.TurnTracker()
        self.adapter.status_value = "working"
        g = self.gm.groups["w1/alpha"]
        g.update(offset=len(header), fgen=fgen, transcript=f"remote:n1:{path}")
        real_read = cons.read

        def read_then_truncate(*a, **kw):
            entries = real_read(*a, **kw)
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in prod.read():
                cons.on_event(ev)
            return entries

        with patch.object(cons, "read", side_effect=read_then_truncate):
            self.gm.tail()
        self.assertNotIn("tracker_state", g)
        self.assertEqual(g["offset"], len(header))
        with path.open("ab") as fh:
            fh.write(self._encode([self._turn("new")[-1]]))
        for ev in prod.read():
            cons.on_event(ev)
        self.gm.tail()
        self.assertFalse(any("reply old" in s["text"] for s in self.sent))

        # 3. Completed turn + unfinished trailing turn + changed-fgen replacement between drain and apply:
        # completed turn delivers safely, trailing unfinished turn is discarded, and new stream proceeds!
        path2 = Path(self.tmp.name) / "race-done-plus-unfinished.jsonl"
        path2.write_bytes(header + self._encode(self._turn("done1") + self._turn("stale2")[:2]))
        fgen2, _ = remote_agent.FileTail.generation(path2)
        prod2 = remote_agent.FileTail(str(path2), fgen=fgen2, offset=len(header))
        cons2 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path2), fgen=fgen2, offset=len(header))
        for ev in prod2.read():
            cons2.on_event(ev)
        self.gm.tails["w1/alpha"] = cons2
        self.gm.trackers["w1/alpha"] = transcript.TurnTracker()
        g.update(offset=len(header), fgen=fgen2, transcript=f"remote:n1:{path2}")
        self.sent.clear()
        real_read2 = cons2.read

        def read_then_replace(*a, **kw):
            entries = real_read2(*a, **kw)
            repl = path2.with_suffix(".new")
            repl.write_bytes(self._encode([{"type": "metadata", "padding": "y" * 300}]))
            os.replace(repl, path2)
            for ev in prod2.read():
                cons2.on_event(ev)
            return entries

        with patch.object(cons2, "read", side_effect=read_then_replace):
            self.gm.tail()
        self.assertTrue(any("reply done1" in s["text"] for s in self.sent))
        self.assertNotIn("tracker_state", g)
        self.assertNotEqual(g["fgen"], fgen2)
        # Append orphan terminator + fresh turn on replaced file: stale2 never completes, fresh3 delivers!
        with path2.open("ab") as fh:
            fh.write(self._encode([self._turn("orphan")[-1]] + self._turn("fresh3")))
        for ev in prod2.read():
            cons2.on_event(ev)
        self.sent.clear()
        self.gm.tail()
        self.assertFalse(any("reply stale2" in s["text"] for s in self.sent))
        self.assertTrue(any("reply fresh3" in s["text"] for s in self.sent))

    def test_uncertain_output_quarantine_preserves_liveness_across_restart_and_reconciliation(self):
        # 1. Partial multi-chunk send -> quarantined (not delivered, not resent), later healthy turns deliver!
        entries = self._turn("large")
        entries[1]["message"]["content"][0]["text"] = "A" * 5000
        L2.GroupManagerTests.write(self, *entries)
        calls = []

        def partial(item):
            calls.append(item)
            return (True, "om_first", "") if len(calls) == 1 else (False, None, "permission_denied")

        self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed, sender=partial, sleep=lambda _: None)
        self.gm.tail()
        g = self.gm.groups["w1/alpha"]
        self.assertNotIn("pending_batch", g)
        unc = g.get("uncertain_outputs") or []
        self.assertEqual(len(unc), 1)
        oid = unc[0]["id"]
        self.assertEqual(unc[0]["landed_mids"], ["om_first"])
        self.assertEqual(unc[0]["status"], "uncertain")
        ledger = common.read_json(self.gm.poster.root / "oc_1.json", {})
        self.assertIn(oid, ledger.get("uncertain") or {})
        self.assertNotIn(oid, ledger.get("delivered") or {})
        initial_calls = len(calls)

        self.gm.poster.send = self.gm.send
        L2.GroupManagerTests.write(self, *self._turn("later"))
        for _ in range(3):
            self.gm.tail()
        self.assertEqual(len(calls), initial_calls)
        self.assertTrue(any("reply later" in s["text"] for s in self.sent))

        # 2. Survives restart; /status surfaces warning; /uncertain lists & ack/clear reconciles (catch-up refuses ack).
        reloaded = self._reload_manager()
        reloaded.sync(force=True)
        self.assertEqual(len(reloaded.groups["w1/alpha"].get("uncertain_outputs") or ()), 1)
        self.sent.clear()
        reloaded.handle(L2.gev("/status", mid="om_st_unc"))
        self.assertTrue(any("未确认送达输出：1 条" in s["text"] for s in self.sent))
        self.sent.clear()
        reloaded.handle(L2.gev("/uncertain", mid="om_list_unc"), caught_up="restart")
        self.assertTrue(any(oid in s["text"] and "om_first" in s["text"] for s in self.sent))
        # Mutating ack is refused during catch-up and refused for non-owner:
        self.sent.clear()
        reloaded.handle(L2.gev(f"/uncertain ack {oid}", mid="om_ack_cu"), caught_up="restart")
        self.assertEqual(len(reloaded.groups["w1/alpha"].get("uncertain_outputs") or ()), 1)
        reloaded.handle(L2.gev(f"/uncertain ack {oid}", sender="ou_colleague", mid="om_ack_col"))
        self.assertEqual(len(reloaded.groups["w1/alpha"].get("uncertain_outputs") or ()), 1)
        # Live owner ack archives cleanly:
        reloaded.handle(L2.gev(f"/uncertain ack {oid}", mid="om_ack_ok"))
        self.assertNotIn("uncertain_outputs", reloaded.groups["w1/alpha"])
        ledger_after = common.read_json(reloaded.poster.root / "oc_1.json", {})
        self.assertNotIn("uncertain", ledger_after)

        # 3. Card + rejected continuation is quarantined and later turns continue.
        card_calls = []
        reloaded.poster.send_card = lambda c, *, chat_id=None, seed=None: (card_calls.append(seed) or ("om_card_q", ""))
        reloaded.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed,
            sender=lambda item: (False, None, "permission_denied"), sleep=lambda _: None)
        long_turn = self._turn("cardtail")
        long_turn[1]["message"]["content"][0]["text"] = "B" * (levels.CARD_TEXT_LIMIT + 100)
        L2.GroupManagerTests.write(self, *long_turn)
        reloaded.tail()
        self.assertEqual(len(reloaded.groups["w1/alpha"].get("uncertain_outputs") or ()), 1)
        self.assertEqual(reloaded.groups["w1/alpha"]["uncertain_outputs"][0]["landed_mids"], ["om_card_q"])
        reloaded.poster.send_card = None
        reloaded.poster.send = self.gm.send
        self.sent.clear()
        L2.GroupManagerTests.write(self, *self._turn("after_cardtail"))
        reloaded.tail()
        self.assertTrue(any("reply after_cardtail" in s["text"] for s in self.sent))

        # 4. Persistence failure while recording uncertainty leaves pending_batch intact;
        # recovery after grouplog recorded uncertainty completes quarantine with ZERO resend!
        reloaded.reconcile_uncertain("w1/alpha", None)
        L2.GroupManagerTests.write(self, *entries)
        calls2 = []

        def partial2(item):
            calls2.append(item)
            return (True, "om_p2", "") if len(calls2) == 1 else (False, None, "permission_denied")

        reloaded.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed, sender=partial2, sleep=lambda _: None)
        orig_save = reloaded.save
        fail_save = [True]

        def flaky_save():
            # Allow initial pending_batch save, fail only when trying to persist uncertain_outputs!
            if fail_save[0] and reloaded.groups["w1/alpha"].get("uncertain_outputs"):
                fail_save[0] = False
                raise OSError("disk_full_on_quarantine")
            return orig_save()

        reloaded.save = flaky_save
        with self.assertRaises(OSError):
            reloaded.tail()
        # pending_batch is STILL intact, uncertain_outputs rolled back, but grouplog['uncertain'] already captured it!
        self.assertIsInstance(reloaded.groups["w1/alpha"].get("pending_batch"), dict)
        self.assertNotIn("uncertain_outputs", reloaded.groups["w1/alpha"])
        calls_before_retry = len(calls2)
        reloaded.save = orig_save
        reloaded.tail()
        self.assertEqual(len(calls2), calls_before_retry, "Recovery must not resend already-uncertain output")
        self.assertNotIn("pending_batch", reloaded.groups["w1/alpha"])
        self.assertEqual(len(reloaded.groups["w1/alpha"].get("uncertain_outputs") or ()), 1)

    def test_outbox_non_evicting_capacity_concurrent_drain_and_permanent_reject_ledger(self):
        # 1. Previously acknowledged durable output is NEVER evicted by a 500-item overflow enqueue.
        rcpt = common.send("first durable output", chat_id="oc_1", seed="first",
                           sender=lambda _: (False, None, "HTTP 429"), sleep=lambda _: None)
        self.assertEqual(rcpt.status, "queued")
        self.assertTrue(rcpt.durable)
        first_key = common._key("first", 0)
        accepted = common._outbox_add([
            {"kind": "chat", "target": "oc_1", "mode": "markdown", "body": f"later {i}",
             "key": common._key("later", i)}
            for i in range(500)
        ])
        self.assertEqual(accepted, 0)
        box = common.read_json(common.OUTBOX, [])
        self.assertEqual(len(box), 1)
        self.assertEqual(box[0]["key"], first_key)

        # 2. Tight capacity boundary: pre-effect TAT 429 refusal leaves owner pending_batch retryable and recovers
        #    after drain, while an ambiguous timeout on full OUTBOX returns uncertain (never rejected).
        common.write_json(common.OUTBOX, [])
        with patch.object(common, "OUTBOX_MAX_ITEMS", 2):
            r_fit = common.send("A" * 5000, chat_id="oc_1", seed="fit2",
                                sender=lambda _: (False, None, "timeout"), sleep=lambda _: None)
            self.assertEqual(r_fit.status, "queued")
            self.assertEqual(r_fit.queued_chunks, 2)
            self.assertTrue(r_fit.durable)
            # Now OUTBOX is full (2/2): a pre-effect TAT 429 send is cleanly rejected with reason=outbox_full
            # and stays retryable; an ambiguous timeout is classified uncertain to prevent blind retries!
            r_ambig_full = common.send("ambig while full", chat_id="oc_1", seed="ambf",
                                       sender=lambda _: (False, None, "timeout"), sleep=lambda _: None)
            self.assertEqual(r_ambig_full.status, "uncertain")
            self.assertTrue(r_ambig_full.ambiguous)
            self.assertFalse(r_ambig_full.durable)
            self.assertIn("outbox_full", r_ambig_full.reason)
            self.assertIn("timeout", r_ambig_full.reason)

            L2.GroupManagerTests.write(self, *self._turn("when_full"))
            self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
                text, chat_id=chat_id, mention=mention, seed=seed,
                sender=lambda _: (False, None, "TAT response (HTTP 429)"), sleep=lambda _: None)
            self.gm.tail()
            g = self.gm.groups["w1/alpha"]
            self.assertEqual(g["pending_batch"]["outputs"][0]["state"], "rejected")
            self.assertEqual(g["pending_batch"]["outputs"][0]["error"], "outbox_full")
            self.assertEqual(common.outbox_size(), 2)
            # Drain outbox -> capacity restored -> next tail() queues and commits cleanly!
            self.assertEqual(common.flush_outbox(sender=lambda it: (True, "om_dr", "")), 2)
            self.assertEqual(common.outbox_size(), 0)
            self.gm.tail()
            self.assertNotIn("pending_batch", g)
            self.assertEqual(common.outbox_size(), 1)

        # 3. Storage-write failure reports non-durable receipt and never stamps delivered:
        #    pre-effect TAT 429 stays rejected, while ambiguous timeout preserves uncertainty.
        common.write_json(common.OUTBOX, [])
        with patch.object(common, "write_json", side_effect=OSError("no_space")):
            r_fail_tat = common.send("disk fail tat", chat_id="oc_1", seed="diskft",
                                     sender=lambda _: (False, None, "TAT response (HTTP 429)"), sleep=lambda _: None)
            r_fail_amb = common.send("disk fail timeout", chat_id="oc_1", seed="diskfa",
                                     sender=lambda _: (False, None, "timeout"), sleep=lambda _: None)
        self.assertEqual(r_fail_tat.status, "rejected")
        self.assertFalse(r_fail_tat.ambiguous)
        self.assertFalse(r_fail_tat.durable)
        self.assertIn("outbox_write_failed", r_fail_tat.reason)
        self.assertEqual(r_fail_amb.status, "uncertain")
        self.assertTrue(r_fail_amb.ambiguous)
        self.assertFalse(r_fail_amb.durable)
        self.assertIn("outbox_write_failed", r_fail_amb.reason)
        self.assertIn("timeout", r_fail_amb.reason)

        # 4. Concurrent flush + enqueue merges by stable ID without truncating or blocking producers.
        common.write_json(common.OUTBOX, [])
        common._outbox_add([{"kind": "chat", "target": "oc_1", "mode": "text", "body": "m0", "key": "k0"}])
        in_send = threading.Event()
        release = threading.Event()

        def slow_send(item):
            in_send.set()
            release.wait(3.0)
            return True, "om_0", ""

        t = threading.Thread(target=lambda: common.flush_outbox(sender=slow_send), daemon=True)
        t.start()
        self.assertTrue(in_send.wait(2.0))
        added = common._outbox_add([{"kind": "chat", "target": "oc_1", "mode": "text", "body": f"c{i}", "key": f"kc{i}"}
                                    for i in range(5)])
        self.assertEqual(added, 5)
        release.set()
        t.join(3.0)
        rem = common.read_json(common.OUTBOX, [])
        self.assertEqual(len(rem), 5)

        # 5. Permanent rejection from flush_outbox writes explicit diagnosable ledger before removing from OUTBOX.
        common.write_json(common.OUTBOX, [{"kind": "chat", "target": "oc_1", "mode": "text",
                                           "body": "bad target msg", "key": "k_perm_rej"}])
        for _ in range(3):
            common.flush_outbox(sender=lambda it: (False, None, "230002 bot not in chat"))
        self.assertEqual(common.outbox_size(), 0)
        rej_ledger = common.read_json(common.outbox_rejected_path(), [])
        self.assertEqual(len(rej_ledger), 1)
        self.assertEqual(rej_ledger[0]["key"], "k_perm_rej")
        self.assertEqual(rej_ledger[0]["disposition"], "permanently_rejected")
        self.assertIn("230002", rej_ledger[0]["error"])

    def test_server_relay_transport_off_lock_preparation_and_guarded_admission_publication(self):
        # 1. Same-node Transport.run: _check_gate, _authorize, and payload prep run off GroupManager.lock;
        # concurrent /input off during prep revokes right at local_popen admission (zero children spawned).
        g = self.gm.groups["w1/alpha"]
        g["remote"] = True
        g["remote_input"] = True
        binding = self.gm.bindings["w1/alpha"]
        root = Path(self.tmp.name) / "relay-root"
        root.mkdir(exist_ok=True)
        os.chmod(root, 0o700)
        tr = server_relay.Transport(root, "n1", ["n1", "n2"], gateways={}, epoch="ep-1")
        tr.local_run = subprocess.run
        spawned = []
        tr.local_popen = lambda *a, **kw: spawned.append(a) or SimpleNamespace(
            pid=99999, stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.BytesIO(),
            poll=lambda: 0, returncode=0,
        )

        # 1a. Gate probe observes free GroupManager.lock and revokes input before any child spawn.
        lock_free = []

        def gate_probe(_target):
            def ctrl():
                ok = self.gm.lock.acquire(timeout=0.2)
                lock_free.append(ok)
                if ok:
                    try:
                        g["remote_input"] = False
                    finally:
                        self.gm.lock.release()
            w = threading.Thread(target=ctrl, daemon=True)
            w.start()
            w.join(1.0)

        tr._check_gate = gate_probe
        tr._authorize = lambda spec, hello, blen, has_eof=True: (
            True, {"spec": spec, "hello": hello or {"op": "hello", "mode": "send"}, "has_epoch": True, "exec_ceiling": 30}, None
        )
        backend = object.__new__(remote_backend.RemoteBackend)
        backend.hosts = {"n1": "synthetic-host"}
        backend.run = tr.run
        guard = self.gm._make_write_guard("w1/alpha", g, binding, owner_ev=L2.gev("/keys esc"))
        with patch.object(remote_backend.remote, "payload", return_value=b""), \
                patch.object(remote_backend.remote, "command", return_value=["ssh", "synthetic-host"]), \
                patch.object(server_relay, "route", return_value=("agent", "n1", None)):
            with self.assertRaises(AdapterError) as cm:
                backend.write("n1", {"op": "hello", "mode": "send", "action": "keys"}, write_guard=guard)
        self.assertEqual(cm.exception.code, "remote_read_only")
        self.assertEqual(lock_free, [True])
        self.assertEqual(spawned, [])

        # 1b. Barrier inside _authorize (after framing) ALSO observes free GroupManager.lock and revokes before local_popen.
        g["remote_input"] = True
        lock_free.clear()
        tr._check_gate = lambda _t: None

        def auth_probe(spec, hello, blen, has_eof=True):
            def ctrl():
                ok = self.gm.lock.acquire(timeout=0.2)
                lock_free.append(ok)
                if ok:
                    try:
                        g["remote_input"] = False
                    finally:
                        self.gm.lock.release()
            w = threading.Thread(target=ctrl, daemon=True)
            w.start()
            w.join(1.0)
            return True, {"spec": spec, "hello": hello or {"op": "hello", "mode": "send"}, "has_epoch": True, "exec_ceiling": 30}, None

        tr._authorize = auth_probe
        with patch.object(remote_backend.remote, "payload", return_value=b""), \
                patch.object(remote_backend.remote, "command", return_value=["ssh", "synthetic-host"]), \
                patch.object(server_relay, "route", return_value=("agent", "n1", None)):
            with self.assertRaises(AdapterError) as cm2:
                backend.write("n1", {"op": "hello", "mode": "send", "action": "type"}, write_guard=guard)
        self.assertEqual(cm2.exception.code, "remote_read_only")
        self.assertEqual(lock_free, [True])
        self.assertEqual(spawned, [])

        # 2. Relayed node (node == 'n2' != self.me): prep runs off-lock, concurrent /input off revokes right at
        # FsProcess publish_guard (os.rename), leaving ZERO published or hidden conn directories on disk!
        g["remote_input"] = True
        lock_free.clear()

        def strip_probe(raw, known):
            def ctrl():
                ok = self.gm.lock.acquire(timeout=0.2)
                lock_free.append(ok)
                if ok:
                    try:
                        g["remote_input"] = False
                    finally:
                        self.gm.lock.release()
            w = threading.Thread(target=ctrl, daemon=True)
            w.start()
            w.join(1.0)
            return "agent", raw

        with patch.object(remote_backend.remote, "payload", return_value=b"boot\n"), \
                patch.object(remote_backend.remote, "command", return_value=["ssh", "node2"]), \
                patch.object(server_relay, "route", return_value=("agent", "n2", None)), \
                patch.object(server_relay, "strip_payload", side_effect=strip_probe):
            with self.assertRaises(AdapterError) as cm3:
                backend.write("n1", {"op": "hello", "mode": "send", "action": "prompt"}, write_guard=guard)
        self.assertEqual(cm3.exception.code, "remote_read_only")
        self.assertEqual(lock_free, [True])
        conns_dir = server_relay.node_dir(root, "n2") / "conn"
        self.assertEqual(list(conns_dir.iterdir()) if conns_dir.exists() else [], [])

        # 3. Positive valid same-node write: guard passes at local_popen admission and spawns child cleanly.
        g["remote_input"] = True
        tr._check_gate = lambda _t: None
        tr._authorize = lambda spec, hello, blen, has_eof=True: (
            True, {"spec": spec, "hello": hello or {"op": "hello", "mode": "send"}, "has_epoch": True, "exec_ceiling": 30}, None
        )
        ok_out = json.dumps({"ev": "result", "stage": "submitted"}).encode("utf-8") + b"\n"
        spawned.clear()
        tr.local_popen = lambda *a, **kw: spawned.append(a) or SimpleNamespace(
            pid=99999, stdin=io.BytesIO(), stdout=io.BytesIO(ok_out), stderr=io.BytesIO(),
            poll=lambda: 0, returncode=0,
        )
        with patch.object(remote_backend.remote, "payload", return_value=b""), \
                patch.object(remote_backend.remote, "command", return_value=["ssh", "synthetic-host"]), \
                patch.object(server_relay, "route", return_value=("agent", "n1", None)):
            res_ok = backend.write("n1", {"op": "hello", "mode": "send", "action": "prompt"}, write_guard=guard)
        self.assertEqual(res_ok.get("stage"), "submitted")
        self.assertEqual(len(spawned), 1)

    def test_generation_bound_completion_for_prompt_switch_and_move(self):
        key = "w1/alpha"
        g, binding = self.gm.groups[key], self.gm.bindings[key]

        # 1. Prompt completion after mid-classify rebind must NOT mutate replacement session or clear retry state.
        backend = object.__new__(remote_backend.RemoteBackend)
        backend.hosts = {"w1": "synthetic-host"}
        backend.link_state = lambda _: {"status": "connected"}
        backend.remembered = lambda *a: None
        backend.run = lambda *a, **kw: SimpleNamespace(
            returncode=0, stderr=b"", stdout=b'{"ev":"result","stage":"submitted","delivered":true}\n',
        )
        radapter = remote_backend.RemoteAdapter(backend)
        radapter._check = lambda _: (None, {"pane": "%1"}, None)
        self.adapter.prompt = radapter.prompt
        self.adapter.bind = lambda pane: dataclasses.replace(
            binding, pid=self.adapter.pid,
            native_session_value=self.sessions[self.adapter.pid]["sessionId"],
        )

        def rebind_during_classify(*args):
            self.adapter.pid = 5555
            self.sessions[5555] = {"sessionId": "sid-new", "cwd": self.cwd, "name": "alpha"}
            self.gm.sync(force=True)
            self.assertEqual(g["session_id"], "sid-new")
            g["net_retry_pending"] = True
            g["net_retry_turn_gen"] = 77
            return None, ""

        with patch.object(remote_backend.remote, "payload", return_value=b"syn\n"), \
                patch.object(remote_backend.remote, "command", return_value=["syn"]), \
                patch.object(remote_backend.remote, "classify", side_effect=rebind_during_classify):
            self.gm._deliver(key, g, binding, "old task", origin="group", owner_ev=L2.gev("old task"),
                             require_owner=True, expected_bgen=self.gm._binding_gen_locked(key))
        self.assertEqual(g.get("pending") or [], [])
        self.assertTrue(g.get("net_retry_pending"))
        self.assertEqual(g.get("net_retry_turn_gen"), 77)

        # 2. Valid unchanged completion preserves submission order for two prompts and strips internal op_id.
        cur_b = self.gm.bindings[key]
        self.adapter.prompt = lambda b, text, write_guard=None: (
            (write_guard() if callable(write_guard) else contextlib.nullcontext()).__enter__(),
            {"stage": "submitted", "delivered": True},
        )[1]
        # Use a clean real-context wrapper so lock releases cleanly:
        def clean_prompt(b, text, write_guard=None):
            if callable(write_guard):
                with write_guard():
                    return {"stage": "submitted", "delivered": True}
            return {"stage": "submitted", "delivered": True}

        self.adapter.prompt = clean_prompt
        self.gm._deliver(key, g, cur_b, "prompt one", origin="group", owner_ev=L2.gev("prompt one"),
                         require_owner=True, expected_bgen=self.gm._binding_gen_locked(key))
        self.gm._deliver(key, g, cur_b, "prompt two", origin="group", owner_ev=L2.gev("prompt two"),
                         require_owner=True, expected_bgen=self.gm._binding_gen_locked(key))
        self.assertEqual([p["preview"] for p in g["pending"]], ["prompt one", "prompt two"])
        self.assertTrue(all("_op_id" not in p for p in g["pending"]))

        # 3. Stale _do_switch completion after rebind must NOT clear replacement binding or write switch_expect.
        cur_b2 = self.gm.bindings[key]
        new_b = dataclasses.replace(cur_b2, pid=7777, native_session_value="sid-after-switch")

        def relaunch_then_rebind(b, *, name, sid, model=None, effort=None, human=True, write_guard=None):
            if callable(write_guard):
                with write_guard():
                    pass
            with self.gm.lock:
                self.gm._set_binding_locked(key, new_b)
                g["session_id"] = "sid-after-switch"
                self.gm._bump_group_rev_locked(key)
            return {"stage": "submitted"}

        self.adapter.relaunch = relaunch_then_rebind
        g["restarting"] = int(self.now[0])
        self.gm._do_switch(key, g, cur_b2, {"model": "sonnet", "owner": L2.OWNER,
                                            "binding_gen": self.gm._binding_gen_locked(key),
                                            "instance_id": self.gm._instance_id}, "alpha", "sid-new")
        self.assertEqual(self.gm.bindings.get(key), new_b)
        self.assertNotIn("switch_expect", g)

        # 4. Stale _do_move completion after rebind must NOT clear replacement binding or set moved.
        g["remote"] = True
        g["bare"] = True
        g["move_pending"] = {"at": int(self.now[0]), "owner": L2.OWNER, "session_id": "sid-after-switch",
                             "binding_gen": self.gm._binding_gen_locked(key), "instance_id": self.gm._instance_id}
        newer_b = dataclasses.replace(new_b, pid=8888, native_session_value="sid-after-move")

        def move_then_rebind(b, write_guard=None):
            if callable(write_guard):
                with write_guard():
                    pass
            with self.gm.lock:
                self.gm._set_binding_locked(key, newer_b)
                g["session_id"] = "sid-after-move"
                self.gm._bump_group_rev_locked(key)
            return {"stage": "submitted", "pane": "w1:p9", "resumed": True}

        self.adapter.move_to_herdr = move_then_rebind
        self.gm._do_move(key, g, new_b, dict(g["move_pending"]))
        self.assertEqual(self.gm.bindings.get(key), newer_b)
        self.assertNotIn("moved", g)


class FencedResetStickyUncertainAndRemoteAttachmentTests(unittest.TestCase):
    """End-to-end transaction regressions for fenced stream-reset checkpoints, pre-send attempt
    ownership / sticky uncertain-output recovery, and deferred remote-attachment prompt attribution."""

    setUp = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests.setUp
    tearDown = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests.tearDown
    _reload_manager = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._reload_manager
    _turn = staticmethod(PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._turn)
    _encode = staticmethod(PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._encode)

    def test_fenced_stream_reset_checkpoint_publication_survives_cursor_and_save_barriers(self):
        key = "w1/alpha"

        # 1. Same-fgen suffix truncation right after cursor_state() returns old epoch must NOT persist old
        #    tracker_state or rehabilitate old reply after regrowth + orphan terminator on restart.
        path = Path(self.tmp.name) / "remote-race-cursor.jsonl"
        header = self._encode([{"type": "metadata", "padding": "x" * 300}])
        old = self._encode(self._turn("old")[:2])
        path.write_bytes(header + old)
        fgen, _ = remote_agent.FileTail.generation(path)
        prod = remote_agent.FileTail(str(path), fgen=fgen, offset=len(header))
        cons = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), fgen=fgen, offset=len(header))
        for ev in prod.read():
            cons.on_event(ev)
        g = self.gm.groups[key]
        g.update(offset=len(header), fgen=fgen, transcript="remote:n1:" + str(path))
        self.gm.tails[key] = cons
        self.gm.trackers[key] = transcript.TurnTracker()
        self.adapter.status_value = "working"
        real_cursor = cons.cursor_state

        def snapshot_then_reset():
            state = real_cursor()
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            events = prod.read()
            self.assertEqual(events[0]["ev"], "reset")
            self.assertEqual(events[0]["fgen"], fgen)
            for ev in events:
                cons.on_event(ev)
            return state

        with patch.object(cons, "cursor_state", side_effect=snapshot_then_reset):
            self.gm.tail()
        self.gm.save()
        persisted = common.read_json(self.gm.store, {})
        saved = persisted["groups"][key]
        self.assertNotIn("tracker_state", saved)
        self.assertEqual(saved["offset"], len(header))
        with path.open("ab") as fh:
            fh.write(b" " * (len(old) - 1) + b"\n")
            fh.write(self._encode([self._turn("orphan")[-1]]))
        resumed = self._reload_manager()
        resumed.load_snapshot(persisted)
        resumed.bindings[key] = self.gm.bindings[key]
        new_cons = remote_backend.RemoteTail(None, "n1", "sid-1", str(path),
                                             fgen=saved["fgen"], offset=saved["offset"])
        new_tracker = transcript.TurnTracker()
        resumed.tails[key], resumed.trackers[key] = new_cons, new_tracker
        resumed._restore_tracker_state_locked(resumed.groups[key], new_tracker, new_cons.offset, new_cons.fgen)
        new_prod = remote_agent.FileTail(str(path), fgen=saved["fgen"], offset=saved["offset"])
        for ev in new_prod.read():
            new_cons.on_event(ev)
        self.sent.clear()
        resumed.tail()
        self.assertFalse(any("reply old" in s["text"] for s in self.sent))

        # 2. Concurrent multi-threaded reset firing DURING checkpoint save() must neither deadlock nor leave
        #    stale same-fgen tracker_state on disk.
        path2 = Path(self.tmp.name) / "remote-race-save.jsonl"
        old2 = self._encode(self._turn("old_save")[:2])
        path2.write_bytes(header + old2)
        fgen2, _ = remote_agent.FileTail.generation(path2)
        prod2 = remote_agent.FileTail(str(path2), fgen=fgen2, offset=len(header))
        cons2 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path2), fgen=fgen2, offset=len(header))
        for ev in prod2.read():
            cons2.on_event(ev)
        g.update(offset=len(header), fgen=fgen2, transcript="remote:n1:" + str(path2))
        g.pop("tracker_state", None)
        g.pop("pending_batch", None)
        self.gm.tails[key] = cons2
        self.gm.trackers[key] = transcript.TurnTracker()
        self.gm._tail_synced_epoch[key] = (id(cons2), 0)
        in_save = threading.Event()
        reset_done = threading.Event()
        orig_write_json = common.write_json
        armed = [True]

        def barrier_write(target, payload):
            res = orig_write_json(target, payload)
            if (armed[0] and target == self.gm.store
                    and isinstance((payload.get("groups") or {}).get(key, {}).get("tracker_state"), dict)):
                armed[0] = False
                in_save.set()
                self.assertTrue(reset_done.wait(2.0), "concurrent reset must not deadlock during save()")
            return res

        def reset_worker():
            if in_save.wait(2.0):
                with path2.open("r+b") as fh:
                    fh.truncate(len(header))
                for ev in prod2.read():
                    cons2.on_event(ev)
                reset_done.set()

        wt = threading.Thread(target=reset_worker, daemon=True)
        wt.start()
        with patch.object(common, "write_json", side_effect=barrier_write):
            self.gm.tail()
        wt.join(2.0)
        self.assertFalse(wt.is_alive())
        persisted2 = common.read_json(self.gm.store, {})
        saved2 = persisted2["groups"][key]
        self.assertNotIn("tracker_state", saved2)
        self.assertEqual(saved2["offset"], len(header))
        with path2.open("ab") as fh:
            fh.write(b" " * (len(old2) - 1) + b"\n")
            fh.write(self._encode([self._turn("orphan2")[-1]]))
        resumed2 = self._reload_manager()
        resumed2.load_snapshot(persisted2)
        resumed2.bindings[key] = self.gm.bindings[key]
        nc2 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path2),
                                        fgen=saved2["fgen"], offset=saved2["offset"])
        nt2 = transcript.TurnTracker()
        resumed2.tails[key], resumed2.trackers[key] = nc2, nt2
        resumed2._restore_tracker_state_locked(resumed2.groups[key], nt2, nc2.offset, nc2.fgen)
        for ev in remote_agent.FileTail(str(path2), fgen=saved2["fgen"], offset=saved2["offset"]).read():
            nc2.on_event(ev)
        self.sent.clear()
        resumed2.tail()
        self.assertFalse(any("reply old_save" in s["text"] for s in self.sent))

        # 3. Completed + unfinished batch with concurrent reset during _maybe_commit_pending_batch() save():
        #    completed Turn 1 MUST still deliver, while unfinished Turn 2 MUST be discarded and never restored.
        path3 = Path(self.tmp.name) / "remote-race-commit.jsonl"
        done_turn = self._encode(self._turn("done1"))
        unfin_turn = self._encode(self._turn("unfin2")[:2])
        path3.write_bytes(header + done_turn + unfin_turn)
        fgen3, _ = remote_agent.FileTail.generation(path3)
        prod3 = remote_agent.FileTail(str(path3), fgen=fgen3, offset=len(header))
        cons3 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path3), fgen=fgen3, offset=len(header))
        for ev in prod3.read():
            cons3.on_event(ev)
        g.update(offset=len(header), fgen=fgen3, transcript="remote:n1:" + str(path3))
        g.pop("tracker_state", None)
        g.pop("pending_batch", None)
        self.gm.tails[key] = cons3
        self.gm.trackers[key] = transcript.TurnTracker()
        self.gm._tail_synced_epoch[key] = (id(cons3), 0)
        self.sent.clear()
        armed_commit = [True]

        def reset_during_commit_save(target, payload):
            res = orig_write_json(target, payload)
            grp = (payload.get("groups") or {}).get(key, {})
            if armed_commit[0] and target == self.gm.store and "pending_batch" not in grp and grp.get("tracker_state"):
                armed_commit[0] = False
                with path3.open("r+b") as fh:
                    fh.truncate(len(header))
                for ev in prod3.read():
                    cons3.on_event(ev)
            return res

        with patch.object(common, "write_json", side_effect=reset_during_commit_save):
            self.gm.tail()
        self.assertTrue(any("reply done1" in s["text"] for s in self.sent))
        persisted3 = common.read_json(self.gm.store, {})
        saved3 = persisted3["groups"][key]
        self.assertNotIn("tracker_state", saved3)
        self.assertEqual(saved3["offset"], len(header))
        self.assertEqual(cons3._committed_watermarks, {})

        # 4. Changed-fgen replacement invalidates tracker_state; valid append-only preserves unfinished turn.
        path4 = Path(self.tmp.name) / "remote-append-and-replace.jsonl"
        unfin4 = self._encode(self._turn("valid_append")[:2])
        path4.write_bytes(header + unfin4)
        fgen4, _ = remote_agent.FileTail.generation(path4)
        prod4 = remote_agent.FileTail(str(path4), fgen=fgen4, offset=len(header))
        cons4 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path4), fgen=fgen4, offset=len(header))
        for ev in prod4.read():
            cons4.on_event(ev)
        g.update(offset=len(header), fgen=fgen4, transcript="remote:n1:" + str(path4))
        g.pop("tracker_state", None)
        g.pop("pending_batch", None)
        self.gm.tails[key] = cons4
        self.gm.trackers[key] = transcript.TurnTracker()
        self.gm._tail_synced_epoch[key] = (id(cons4), 0)
        self.gm.tail()
        persisted4 = common.read_json(self.gm.store, {})
        saved4 = persisted4["groups"][key]
        self.assertIsInstance(saved4.get("tracker_state"), dict)
        self.assertEqual(saved4["offset"], len(header) + len(unfin4))
        # Valid append-only reload completes the turn:
        with path4.open("ab") as fh:
            fh.write(self._encode([self._turn("valid_append")[-1]]))
        resumed4 = self._reload_manager()
        resumed4.load_snapshot(persisted4)
        resumed4.bindings[key] = self.gm.bindings[key]
        nc4 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path4),
                                        fgen=saved4["fgen"], offset=saved4["offset"])
        nt4 = transcript.TurnTracker()
        resumed4.tails[key], resumed4.trackers[key] = nc4, nt4
        self.assertTrue(resumed4._restore_tracker_state_locked(
            resumed4.groups[key], nt4, nc4.offset, nc4.fgen))
        for ev in remote_agent.FileTail(str(path4), fgen=saved4["fgen"], offset=saved4["offset"]).read():
            nc4.on_event(ev)
        self.sent.clear()
        resumed4.tail()
        self.assertTrue(any("reply valid_append" in s["text"] for s in self.sent))
        # Changed-fgen replacement clears tracker_state on reset:
        cons4.on_event({"ev": "reset", "old_fgen": fgen4, "fgen": "999:999:abcdef0123456789", "at": 0})
        self.gm.save()
        saved4_rep = common.read_json(self.gm.store, {})["groups"][key]
        self.assertEqual(saved4_rep["fgen"], "999:999:abcdef0123456789")
        self.assertEqual(saved4_rep["offset"], 0)
        self.assertNotIn("tracker_state", saved4_rep)

    def test_pre_send_attempt_ownership_and_first_uncertain_write_failure_recovery(self):
        key = "w1/alpha"

        # 1. First record_uncertain() write failure must NOT lose partial receipt or resend on retry.
        entries = self._turn("large_first_fail")
        entries[1]["message"]["content"][0]["text"] = "A" * 5000
        L2.GroupManagerTests.write(self, *entries)
        calls = []

        def partial(item):
            calls.append(item)
            return (True, "om_first", "") if len(calls) == 1 else (False, None, "permission_denied")

        self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed, sender=partial, sleep=lambda _: None)
        with patch.object(self.gm.poster, "record_uncertain", side_effect=OSError("synthetic_disk_full")):
            with self.assertRaises(OSError):
                self.gm.tail()
        before = len(calls)
        self.assertGreaterEqual(before, 2)
        g = self.gm.groups[key]
        self.assertIsInstance(g.get("pending_batch"), dict)
        self.assertEqual(g["pending_batch"]["outputs"][0]["state"], "uncertain")
        self.assertFalse(g["pending_batch"]["outputs"][0].get("quarantined"))
        self.gm.tail()
        self.assertEqual(len(calls), before, "First ledger write failure must not cause automatic resend")
        self.assertNotIn("pending_batch", g)
        self.assertEqual(len(g.get("uncertain_outputs") or ()), 1)
        self.assertEqual(g["uncertain_outputs"][0]["landed_mids"], ["om_first"])
        oid1 = g["uncertain_outputs"][0]["id"]
        self.assertFalse(self.gm.poster.was_delivered("oc_1", oid1))
        self.assertIsNotNone(self.gm.poster.get_uncertain("oc_1", oid1))
        # Independent later turn proceeds cleanly once quarantine persists:
        self.gm.poster.send = self.gm.send
        self.sent.clear()
        L2.GroupManagerTests.write(self, *self._turn("after_first_fail"))
        self.gm.tail()
        self.assertTrue(any("reply after_first_fail" in s["text"] for s in self.sent))
        self.assertEqual(self.gm.reconcile_uncertain(key, oid1, owner_ev=L2.gev("/uncertain ack")), 1)
        self.assertNotIn("uncertain_outputs", g)

        # 2. Process RESTART immediately after first record_uncertain() failure preserves exact receipt & zero resend.
        L2.GroupManagerTests.write(self, *entries)
        calls2 = []

        def partial2(item):
            calls2.append(item)
            return (True, "om_restart_1", "") if len(calls2) == 1 else (False, None, "permission_denied")

        self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed, sender=partial2, sleep=lambda _: None)
        with patch.object(self.gm.poster, "record_uncertain", side_effect=OSError("disk_full_before_crash")):
            with self.assertRaises(OSError):
                self.gm.tail()
        before2 = len(calls2)
        reloaded = self._reload_manager()
        reloaded.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed, sender=partial2, sleep=lambda _: None)
        reloaded.tail()
        self.assertEqual(len(calls2), before2, "Restart after first record_uncertain failure must not resend")
        rg = reloaded.groups[key]
        self.assertNotIn("pending_batch", rg)
        self.assertEqual(len(rg.get("uncertain_outputs") or ()), 1)
        self.assertEqual(rg["uncertain_outputs"][0]["landed_mids"], ["om_restart_1"])

        # 3. Mid-send crash after durable pre-send attempt record (neither delivered nor uncertain on disk):
        #    reloaded manager quarantines with ZERO resend and unblocks subsequent turns.
        reloaded.reconcile_uncertain(key, None)
        reloaded.sync(force=True)
        L2.GroupManagerTests.write(self, *self._turn("mid_send_crash"))
        crash_calls = []

        def crash_on_send(text, *, chat_id=None, mention=None, seed=None):
            crash_calls.append(text)
            raise RuntimeError("simulated_crash_mid_send")

        reloaded.poster.send = crash_on_send
        with self.assertRaises(RuntimeError):
            reloaded.tail()
        self.assertEqual(len(crash_calls), 1)
        disk_state = common.read_json(self.gm.store, {})["groups"][key]
        oid_crash = disk_state["pending_batch"]["outputs"][0]["id"]
        self.assertTrue(reloaded.poster.has_attempt("oc_1", oid_crash))
        reloaded2 = self._reload_manager()
        reloaded2.poster.send = crash_on_send
        reloaded2.tail()
        self.assertEqual(len(crash_calls), 1, "Restart after mid-send crash must not blindly resend")
        self.assertNotIn("pending_batch", reloaded2.groups[key])
        self.assertEqual(len(reloaded2.groups[key].get("uncertain_outputs") or ()), 1)
        self.assertEqual(reloaded2.groups[key]["uncertain_outputs"][0]["error"], "send_interrupted_unknown_outcome")
        self.assertFalse(reloaded2.poster.has_attempt("oc_1", oid_crash))

        # 4. Card + continuation partial failure with BOTH first-write failure + restart AND second-store failure.
        reloaded2.reconcile_uncertain(key, None)
        reloaded2.sync(force=True)
        card_calls = []
        rest_calls = []
        long_turn = self._turn("card_fail_restart")
        long_turn[1]["message"]["content"][0]["text"] = "B" * (levels.CARD_TEXT_LIMIT + 300)
        L2.GroupManagerTests.write(self, *long_turn)
        reloaded2.poster.send_card = lambda card_obj, chat_id=None, **kw: (
            card_calls.append(card_obj) or ("om_card_r6", "")
        )
        reloaded2.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: (
            rest_calls.append(text)
            or common.SendReceipt([], status="rejected", total_chunks=1, failed_chunks=1, reason="permission_denied")
        )
        with patch.object(reloaded2.poster, "record_uncertain", side_effect=OSError("card_ledger_fail")):
            with self.assertRaises(OSError):
                reloaded2.tail()
        self.assertEqual((len(card_calls), len(rest_calls)), (1, 1))
        reloaded3 = self._reload_manager()
        reloaded3.poster.send_card = reloaded2.poster.send_card
        reloaded3.poster.send = reloaded2.poster.send
        # Fail the second store (groups.json) once after record_uncertain succeeds, then recover:
        orig_save3 = reloaded3.save
        fail_second = [True]

        def fail_second_store():
            if fail_second[0] and reloaded3.groups[key].get("uncertain_outputs"):
                fail_second[0] = False
                raise OSError("groups_save_fail")
            return orig_save3()

        reloaded3.save = fail_second_store
        with self.assertRaises(OSError):
            reloaded3.tail()
        self.assertEqual((len(card_calls), len(rest_calls)), (1, 1))
        reloaded3.save = orig_save3
        reloaded3.tail()
        self.assertEqual((len(card_calls), len(rest_calls)), (1, 1))
        self.assertNotIn("pending_batch", reloaded3.groups[key])
        self.assertEqual(reloaded3.groups[key]["uncertain_outputs"][0]["landed_mids"], ["om_card_r6"])

        # 5. Proven zero-effect rejection transitions back to retryable 'rejected' and succeeds on next poll.
        reloaded3.reconcile_uncertain(key, None)
        reloaded3.sync(force=True)
        reloaded3.poster.send_card = None
        L2.GroupManagerTests.write(self, *self._turn("retryable_reject"))
        rej_calls = [0]

        def reject_once(text, *, chat_id=None, mention=None, seed=None):
            rej_calls[0] += 1
            if rej_calls[0] == 1:
                return common.SendReceipt([], status="rejected", total_chunks=1, failed_chunks=1, reason="outbox_full")
            self.gm.send(text, chat_id=chat_id, mention=mention)
            return common.SendReceipt(["om_retry_ok"], status="delivered", total_chunks=1)

        reloaded3.poster.send = reject_once
        self.sent.clear()
        reloaded3.tail()
        self.assertEqual(reloaded3.groups[key]["pending_batch"]["outputs"][0]["state"], "rejected")
        reloaded3.tail()
        self.assertEqual(rej_calls[0], 2)
        self.assertNotIn("pending_batch", reloaded3.groups[key])
        self.assertTrue(any("reply retryable_reject" in s["text"] for s in self.sent))

    def test_remote_attachment_deferred_attribution_races_concurrency_and_failure_modes(self):
        key = "w1/alpha"
        g, binding = self.gm.groups[key], self.gm.bindings[key]
        g["remote"] = True
        g["remote_input"] = True

        # 1. Real RemoteAdapter.prompt + RemoteBackend.write + remote_agent.send expansion racing tail():
        #    owner reply is attributed without '终端输入', non-owner gets exact @mention, frontdesk gets prefix,
        #    and pending entry is cleanly consumed in every case.
        def run_real_remote_attachment_race(text_in, *, origin, mention, expected_mention, expect_prefix):
            fixture = R.SendTests()
            fixture.setUp()
            self.addCleanup(fixture.tearDown)
            fixture.session(200, sessionId="sid-1")
            typed = R.EMPTY_BOX.replace("❯\xa0", "❯\xa0" + text_in + " ")
            agent = fixture.agent([R.EMPTY_BOX, typed])
            backend = object.__new__(remote_backend.RemoteBackend)
            backend.hosts = {"w1": "synthetic-host"}
            backend.fetch_here = set()
            backend.link_state = lambda _: {"status": "connected"}
            backend.remembered = lambda *a: None
            radapter = remote_backend.RemoteAdapter(backend)
            radapter._check = lambda _: (None, {"pane": "%0"}, None)
            expanded = []
            seen_deferred = []

            def fake_transport(cmd, input=None, **kw):
                req = json.loads(input)
                req["pid"] = 200
                with patch.object(remote_agent, "fetch_attachments", return_value=(
                        [{"path": "/tmp/synthetic-image.png", "kind": "image", "name": "image.png", "size": 8}], None)):
                    result = fixture.run_send(agent, req)
                self.assertEqual(result["stage"], "submitted")
                expanded.append(next(c[1].decode() for c in fixture.tmux.calls if c[0][1] == "load-buffer"))
                entries = self._turn(text_in)
                entries[0]["message"]["content"] = expanded[-1]
                L2.GroupManagerTests.write(self, *entries)
                return SimpleNamespace(returncode=0, stderr=b"",
                                       stdout=(json.dumps(dict(result, ev="result")) + "\n").encode())

            backend.run = fake_transport
            self.adapter.prompt = radapter.prompt
            self.sent.clear()

            def classify_while_tail_finishes(*a):
                self.gm.tail()
                pb = g.get("pending_batch") or {}
                outs = pb.get("outputs") or []
                seen_deferred.append([o.get("kind") for o in outs])
                # Must be deferred (not posted prematurely as terminal-originated) while digest is pending.
                self.assertFalse(any(f"reply {text_in}" in s["text"] for s in self.sent))
                return None, ""

            with patch.object(remote_backend.remote, "payload", return_value=b""), \
                    patch.object(remote_backend.remote, "command", return_value=["synthetic"]), \
                    patch.object(remote_backend.remote, "classify", side_effect=classify_while_tail_finishes):
                self.gm._deliver(
                    key, g, binding, text_in, origin=origin, mention=mention,
                    owner_ev=L2.gev(text_in), require_owner=True,
                    files=[{"message_id": "om_image", "file_key": "img_" + "v3_" + "synthetic", "index": 1}],
                )
            self.assertNotEqual(remote_agent.prompt_digests(text_in), remote_agent.prompt_digests(expanded[0]))
            self.assertEqual(seen_deferred, [["deferred_turn"]])
            replies = [s for s in self.sent if f"reply {text_in}" in s["text"]]
            self.assertEqual(len(replies), 1)
            self.assertNotIn("终端输入", replies[0]["text"])
            self.assertEqual(replies[0]["mention"], expected_mention)
            if expect_prefix:
                self.assertIn(expect_prefix, replies[0]["text"])
            self.assertEqual(g.get("pending") or [], [])
            self.assertNotIn("pending_batch", g)

        # Owner group prompt (levels.RESULT intentionally suppresses @owner; attributed without 终端输入):
        run_real_remote_attachment_race("review attached image", origin="group", mention=L2.OWNER,
                                        expected_mention=None, expect_prefix="")
        # Non-owner mention attribution preserved across expansion race:
        run_real_remote_attachment_race("colleague image task", origin="group", mention="ou_coworker",
                                        expected_mention="ou_coworker", expect_prefix="")
        # Frontdesk attachment prompt keeps '↪ Lark 前台派来：' attribution:
        run_real_remote_attachment_race("frontdesk image task", origin="frontdesk", mention=None,
                                        expected_mention=None, expect_prefix="↪ Lark 前台派来：")

        # 2. Concurrent submissions: plain prompt ahead of digest_pending resolves immediately; two concurrent
        #    remote attachment submissions where #2 finishes before #1 still resolve in strict FIFO order;
        #    conflicting full digests with matching 60-char prefix still refuse to steal attribution.
        exp1 = "shared prefix " + ("p" * 60) + " [remote file /tmp/a.png]"
        exp2 = "shared prefix " + ("p" * 60) + " [remote file /tmp/b.png]"
        h1, p1 = remote_agent.prompt_digests(exp1)
        h2, p2 = remote_agent.prompt_digests(exp2)
        op1_submitted = threading.Event()
        release_op1 = threading.Event()
        op2_done = threading.Event()
        results_by_text = {
            "att1": {"stage": "submitted", "delivered": True, "prompt_full_sha256": h1, "probe_sha256": p1},
            "att2": {"stage": "submitted", "delivered": True, "prompt_full_sha256": h2, "probe_sha256": p2},
            "plain0": {"stage": "submitted", "delivered": True},
        }

        def concurrent_prompt(b, txt, files=None, who="群主", write_guard=None):
            if callable(write_guard):
                with write_guard():
                    pass
            if txt == "att1":
                op1_submitted.set()
                release_op1.wait(3.0)
            return results_by_text[txt]

        self.adapter.prompt = concurrent_prompt
        self.gm._deliver(key, g, binding, "plain0", origin="group", mention="ou_p0",
                         owner_ev=L2.gev("plain0"), require_owner=True)
        t1 = threading.Thread(target=lambda: self.gm._deliver(
            key, g, binding, "att1", origin="group", mention="ou_u1",
            owner_ev=L2.gev("att1"), require_owner=True,
            files=[{"message_id": "om_1", "file_key": "k1", "index": 1}]), daemon=True)
        t1.start()
        self.assertTrue(op1_submitted.wait(2.0))
        # Plain prompt strictly ahead of att1 resolves immediately even while att1 is in flight:
        self.sent.clear()
        e_p0 = self._turn("plain0_done")
        e_p0[0]["message"]["content"] = "plain0"
        L2.GroupManagerTests.write(self, *e_p0)
        self.gm.tail()
        p0_replies = [s for s in self.sent if "reply plain0_done" in s["text"]]
        self.assertEqual(len(p0_replies), 1)
        self.assertEqual(p0_replies[0]["mention"], "ou_p0")
        # Submit att2 and let att2 finish Stage 3 BEFORE att1; turn for att1 arrives while att1 is still pending:
        self.gm._deliver(key, g, binding, "att2", origin="group", mention="ou_u2",
                         owner_ev=L2.gev("att2"), require_owner=True,
                         files=[{"message_id": "om_2", "file_key": "k2", "index": 1}])
        op2_done.set()
        self.sent.clear()
        e_a1 = self._turn("att1_done")
        e_a1[0]["message"]["content"] = exp1
        e_a2 = self._turn("att2_done")
        e_a2[0]["message"]["content"] = exp2
        L2.GroupManagerTests.write(self, *e_a1, *e_a2)
        self.gm.tail()
        # Both deferred until att1 resolves (op2 ahead-of-turn must not steal or reorder):
        self.assertEqual([s for s in self.sent if "reply att" in s["text"]], [])
        release_op1.set()
        t1.join(3.0)
        self.assertFalse(t1.is_alive())
        att_replies = [s for s in self.sent if "reply att" in s["text"]]
        self.assertEqual(len(att_replies), 2)
        self.assertEqual((att_replies[0]["mention"], att_replies[1]["mention"]), ("ou_u1", "ou_u2"))
        self.assertEqual(g.get("pending") or [], [])
        # Strict full-digest conflict rejection remains enforced on shared 60-char prefix:
        same_prefix_a = "shared prefix " + ("z" * 60) + " ALPHA"
        same_prefix_b = "shared prefix " + ("z" * 60) + " BETA"
        ha, pa = remote_agent.prompt_digests(same_prefix_a)
        g["pending"] = [{"prompt_full_sha256": ha, "probe_sha256": pa, "origin": "group",
                         "mention": "ou_conflict", "at": int(self.now[0]), "turn_gen": 1}]
        self.sent.clear()
        e_conf = self._turn("conflict_reply")
        e_conf[0]["message"]["content"] = same_prefix_b
        L2.GroupManagerTests.write(self, *e_conf)
        self.gm.tail()
        conf_replies = [s for s in self.sent if "reply conflict_reply" in s["text"]]
        self.assertEqual(len(conf_replies), 1)
        self.assertIsNone(conf_replies[0]["mention"])
        self.assertEqual(len(g["pending"]), 1)
        g["pending"].clear()

        # 3. Confirmed remote_not_sent, delivery_unknown, lifecycle rebind, and restart never strand deferred turns
        #    or leave stale digest_pending / unexpanded-hash matches behind.
        def test_failure_unblocks(code_to_raise, label_text):
            self.sent.clear()
            err_turn = self._turn(f"term_{label_text}")
            err_turn[0]["message"]["content"] = f"terminal prompt {label_text}"

            def failing_prompt(b, txt, files=None, who="群主", write_guard=None):
                if callable(write_guard):
                    with write_guard():
                        pass
                L2.GroupManagerTests.write(self, *err_turn)
                self.gm.tail()
                self.assertEqual([s for s in self.sent if f"reply term_{label_text}" in s["text"]], [])
                raise AdapterError(code_to_raise)

            self.adapter.prompt = failing_prompt
            with self.assertRaises(AdapterError):
                self.gm._deliver(key, g, binding, label_text, origin="group", mention="ou_fail",
                                 owner_ev=L2.gev(label_text), require_owner=True,
                                 files=[{"message_id": "om_f", "file_key": "kf", "index": 1}])
            self.assertEqual(g.get("pending") or [], [])
            self.assertNotIn("pending_batch", g)
            self.assertTrue(any(f"reply term_{label_text}" in s["text"] for s in self.sent))

        test_failure_unblocks("remote_not_sent:draft_in_input_box", "notsent_case")
        test_failure_unblocks("delivery_unknown:timeout", "unknown_case")

        # Same-session PID rebind during dispatch: Stage 3 cleans ONLY its own digest_pending and flushes deferred turn.
        self.sent.clear()
        rebind_turn = self._turn("during_rebind")
        rebind_turn[0]["message"]["content"] = "independent turn during rebind"
        new_b = dataclasses.replace(binding, pid=6666)

        def prompt_with_same_sid_rebind(b, txt, files=None, who="群主", write_guard=None):
            if callable(write_guard):
                with write_guard():
                    pass
            L2.GroupManagerTests.write(self, *rebind_turn)
            self.gm.tail()
            with self.gm.lock:
                self.gm._set_binding_locked(key, new_b)
                self.gm._bump_group_rev_locked(key)
            return {"stage": "submitted", "delivered": True, "prompt_full_sha256": h1, "probe_sha256": p1}

        self.adapter.prompt = prompt_with_same_sid_rebind
        self.gm._deliver(key, g, binding, "rebind_att", origin="group", mention="ou_reb",
                         owner_ev=L2.gev("rebind_att"), require_owner=True,
                         files=[{"message_id": "om_r", "file_key": "kr", "index": 1}])
        self.assertEqual(g.get("pending") or [], [])
        self.assertNotIn("pending_batch", g)
        self.assertTrue(any("reply during_rebind" in s["text"] for s in self.sent))

        # Crash/restart while digest_pending and deferred_turn are on disk: reloaded manager prunes orphan & delivers!
        g["pending"] = [{"_op_id": "dead_op_99", "digest_pending": True, "digest_pending_since": int(self.now[0]),
                         "origin": "group", "mention": "ou_dead", "at": int(self.now[0]), "turn_gen": 5}]
        turn_rec = self.gm._turn_to_record(transcript.Turn(
            prompt="after crash prompt", origin=None, reply="reply after_crash",
            prompts=["after crash prompt"], prompt_digests=[remote_agent.prompt_digests("after crash prompt")],
        ))
        g["pending_batch"] = {
            "id": "b_crash_dp",
            "start_offset": g.get("offset"),
            "offset": g.get("offset"),
            "fgen": g.get("fgen"),
            "entry_count": 1,
            "transcript": g.get("transcript") or "",
            "session_id": g.get("session_id") or "",
            "tracker_state_after": None,
            "outputs": [{"id": "b_crash_dp:0", "kind": "deferred_turn", "state": "deferred",
                         "done": False, "chat_id": "oc_1", "turn": turn_rec}],
        }
        self.gm.save()
        reloaded = self._reload_manager()
        self.sent.clear()
        reloaded.tail()
        rg = reloaded.groups[key]
        self.assertEqual(rg.get("pending") or [], [])
        self.assertNotIn("pending_batch", rg)
        self.assertTrue(any("reply after_crash" in s["text"] for s in self.sent))


class DurableResetLedgerBatchPublishAndAmbiguousSendTests(unittest.TestCase):
    """Regression coverage for unified reset-fenced save + durable stream-reset ledger, lossless
    reset-boundary vs provisional-read cursor separation, durable pending_batch ownership before any
    external send, and ambiguous-vs-definite send/card/patch/OUTBOX outcome classification."""

    setUp = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests.setUp
    tearDown = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests.tearDown
    _reload_manager = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._reload_manager
    _turn = staticmethod(PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._turn)
    _encode = staticmethod(PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._encode)

    def test_reset_during_final_and_maintenance_save_fencing_and_durable_reset_ledger_recovery(self):
        key = "w1/alpha"
        path = Path(self.tmp.name) / "reset-final-save.jsonl"
        header = self._encode([{"type": "metadata", "padding": "x" * 300}])
        old = self._encode(self._turn("old_final_save")[:2])
        path.write_bytes(header + old)
        fgen, _ = remote_agent.FileTail.generation(path)
        producer = remote_agent.FileTail(str(path), fgen=fgen, offset=len(header))
        reader = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), fgen=fgen, offset=len(header))
        for event in producer.read():
            reader.on_event(event)
        g = self.gm.groups[key]
        g.update(offset=len(header), fgen=fgen, transcript="remote:n1:" + str(path))
        self.gm.tails[key] = reader
        self.gm.trackers[key] = transcript.TurnTracker()
        self.adapter.status_value = "working"
        real_write = common.write_json
        group_writes = []

        def reset_during_final_write(target, payload):
            if target == self.gm.store:
                group_writes.append(1)
                if len(group_writes) == 2:
                    # First checkpoint save completed; reset fires while the poll's final maintenance
                    # save is mid-write (after its pre-fence, before its post-fence).
                    with path.open("r+b") as fh:
                        fh.truncate(len(header))
                    events = producer.read()
                    self.assertEqual(events[0]["ev"], "reset")
                    self.assertEqual(events[0]["fgen"], fgen)
                    for event in events:
                        reader.on_event(event)
            return real_write(target, payload)

        with patch.object(common, "write_json", side_effect=reset_during_final_write):
            self.gm.tail()
        # Post-write fence in save() detected the concurrent reset and issued corrective write #3.
        self.assertEqual(len(group_writes), 3)
        self.assertEqual(reader.reset_epoch, 1)
        persisted = common.read_json(self.gm.store, {})
        saved = persisted["groups"][key]
        self.assertEqual(saved["offset"], len(header))
        self.assertNotIn("tracker_state", saved)
        self.assertTrue(saved.get("checkpoint_reset_id"))
        # Regrow same-fgen file to and past old offset, then append orphan completion line: zero stale reply.
        with path.open("ab") as fh:
            fh.write(b" " * (len(old) - 1) + b"\n")
            fh.write(self._encode([self._turn("orphan")[-1]]))
        resumed = self._reload_manager()
        resumed.load_snapshot(persisted)
        resumed.bindings[key] = self.gm.bindings[key]
        new_reader = remote_backend.RemoteTail(None, "n1", "sid-1", str(path),
                                               fgen=saved["fgen"], offset=saved["offset"])
        new_tracker = transcript.TurnTracker()
        resumed.tails[key], resumed.trackers[key] = new_reader, new_tracker
        resumed._restore_tracker_state_locked(resumed.groups[key], new_tracker,
                                              new_reader.offset, new_reader.fgen)
        for event in remote_agent.FileTail(str(path), fgen=saved["fgen"], offset=saved["offset"]).read():
            new_reader.on_event(event)
        self.sent.clear()
        resumed.tail()
        self.assertFalse(any("reply old_final_save" in s["text"] for s in self.sent))

        # 2. Valid append-only partial turn AFTER a prior reset retains checkpoint_reset_id and restores cleanly.
        path2 = Path(self.tmp.name) / "reset-then-valid.jsonl"
        path2.write_bytes(header + old)
        fgen2, _ = remote_agent.FileTail.generation(path2)
        prod2 = remote_agent.FileTail(str(path2), fgen=fgen2, offset=len(header))
        rd2 = remote_backend.RemoteTail(None, "n1", "sid-2", str(path2), fgen=fgen2, offset=len(header))
        for ev in prod2.read():
            rd2.on_event(ev)
        g2 = self.gm.groups[key]
        g2.update(session_id="sid-2", offset=len(header), fgen=fgen2, transcript="remote:n1:" + str(path2))
        g2.pop("tracker_state", None)
        g2.pop("checkpoint_reset_id", None)
        self.gm.tails[key], self.gm.trackers[key] = rd2, transcript.TurnTracker()
        self.gm.tail()
        # Trigger reset #1 cleanly, then append a valid post-reset unfinished turn.
        with path2.open("r+b") as fh:
            fh.truncate(len(header))
        for ev in prod2.read():
            rd2.on_event(ev)
        self.gm.save()
        rid1 = self.gm.groups[key]["checkpoint_reset_id"]
        self.assertTrue(rid1)
        valid_part = self._encode(self._turn("post_reset_valid")[:2])
        with path2.open("ab") as fh:
            fh.write(valid_part)
        for ev in prod2.read():
            rd2.on_event(ev)
        self.gm.tail()
        snap_valid = common.read_json(self.gm.store, {})
        self.assertEqual(snap_valid["groups"][key]["tracker_state"]["reset_id"], rid1)
        resumed_v = self._reload_manager()
        resumed_v.load_snapshot(snap_valid)
        resumed_v.bindings[key] = self.gm.bindings[key]
        vg = resumed_v.groups[key]
        v_reader = remote_backend.RemoteTail(None, "n1", "sid-2", str(path2),
                                             fgen=vg["fgen"], offset=vg["offset"])
        v_tracker = transcript.TurnTracker()
        resumed_v.tails[key], resumed_v.trackers[key] = v_reader, v_tracker
        self.assertTrue(resumed_v._restore_tracker_state_locked(vg, v_tracker, v_reader.offset, v_reader.fgen))
        with path2.open("ab") as fh:
            fh.write(self._encode([self._turn("post_reset_valid")[-1]]))
        for ev in remote_agent.FileTail(str(path2), fgen=vg["fgen"], offset=vg["offset"]).read():
            v_reader.on_event(ev)
        self.sent.clear()
        resumed_v.tail()
        self.assertTrue(any("reply post_reset_valid" in s["text"] for s in self.sent))

        # 3. Interrupted / failed corrective write (reset #2 arrives during ordinary save, corrective write
        #    raises OSError leaving stale R1 tracker in groups.json): durable groups.resets.json still blocks
        #    rehabilitation on restart and restores the safe reset boundary.
        part_before_r2 = self._encode(self._turn("stale_before_r2")[:2])
        with path2.open("ab") as fh:
            fh.write(part_before_r2)
        for ev in prod2.read():
            rd2.on_event(ev)
        self.gm.tails[key] = rd2
        self.gm.trackers[key] = transcript.TurnTracker()
        self.gm.tail()
        self.assertIn("tracker_state", self.gm.groups[key])
        stale_offset = self.gm.groups[key]["offset"]
        writes_r2 = []

        def reset_then_fail_corrective_write(target, payload):
            if target == self.gm.store:
                writes_r2.append(1)
                if len(writes_r2) == 1:
                    with path2.open("r+b") as fh:
                        fh.truncate(len(header))
                    for ev in prod2.read():
                        rd2.on_event(ev)
                    return real_write(target, payload)  # stale R1 payload lands on disk
                raise OSError("corrective_write_failed")
            return real_write(target, payload)

        with patch.object(common, "write_json", side_effect=reset_then_fail_corrective_write):
            with self.assertRaises(OSError):
                self.gm.save()
        # groups.json still holds the stale R1 snapshot, while groups.resets.json durably logged R2!
        raw_stale = common.read_json(self.gm.store, {})
        self.assertIn("tracker_state", raw_stale["groups"][key])
        self.assertEqual(raw_stale["groups"][key]["offset"], stale_offset)
        # Restarting MUST invalidate the stale tracker and rewind offset to len(header) via the reset ledger.
        resumed_r2 = self._reload_manager()
        self.assertNotIn("tracker_state", resumed_r2.groups[key])
        self.assertEqual(resumed_r2.groups[key]["offset"], len(header))
        self.assertNotEqual(resumed_r2.groups[key].get("checkpoint_reset_id"), rid1)
        # Even calling _restore_tracker_state_locked directly on an unreconciled stale dict rejects it!
        unreconciled = dict(raw_stale["groups"][key])
        t_check = transcript.TurnTracker()
        self.assertFalse(resumed_r2._restore_tracker_state_locked(unreconciled, t_check, stale_offset, fgen2))
        self.assertFalse(t_check.active)
        # Demoted leader must never write to groups.resets.json.
        resumed_r2.still_leading = lambda: False
        self.assertFalse(resumed_r2._record_stream_reset_ledger(
            resumed_r2._stream_reset_key("remote:n1:" + str(path2), "sid-2"),
            "demoted_rid", 99, 0, fgen2,
        ))
        self.assertNotEqual(
            resumed_r2._read_stream_reset_ledger()[resumed_r2._stream_reset_key("remote:n1:" + str(path2), "sid-2")]["reset_id"],
            "demoted_rid",
        )

    def test_save_after_reset_read_preserves_reset_boundary_without_losing_unapplied_entries(self):
        key = "w1/alpha"
        path = Path(self.tmp.name) / "reset-unapplied.jsonl"
        header = self._encode([{"type": "metadata", "padding": "x" * 300}])
        padding = b" " * 1500 + b"\n"
        path.write_bytes(header + padding)
        fgen, _ = remote_agent.FileTail.generation(path)
        producer = remote_agent.FileTail(str(path), fgen=fgen, offset=path.stat().st_size)
        reader = remote_backend.RemoteTail(None, "n1", "sid-1", str(path),
                                           fgen=fgen, offset=path.stat().st_size)
        g = self.gm.groups[key]
        g.update(offset=reader.offset, fgen=fgen, transcript="remote:n1:" + str(path))
        self.gm.tails[key] = reader
        self.gm.trackers[key] = transcript.TurnTracker()
        self.adapter.status_value = "working"
        self.gm._tail_synced_epoch[key] = (id(reader), 0)
        self.gm.save()
        with path.open("r+b") as fh:
            fh.truncate(len(header))
        for event in producer.read():
            reader.on_event(event)
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("new_after_reset")))
        for event in producer.read():
            reader.on_event(event)
        read_envelope = reader.read_envelope

        def read_then_maintenance_save_then_crash():
            env = read_envelope()
            self.assertEqual(len(env["entries"]), 3)
            saver = threading.Thread(target=self.gm.save, daemon=True)
            saver.start()
            saver.join(2)
            self.assertFalse(saver.is_alive())
            raise RuntimeError("crash_before_applying_read_envelope")

        with patch.object(reader, "read_envelope", side_effect=read_then_maintenance_save_then_crash):
            with self.assertRaises(RuntimeError):
                self.gm.tail()
        persisted = common.read_json(self.gm.store, {})
        saved = persisted["groups"][key]
        self.assertEqual(saved["offset"], len(header))
        resumed = self._reload_manager()
        resumed.load_snapshot(persisted)
        resumed.bindings[key] = self.gm.bindings[key]
        new_reader = remote_backend.RemoteTail(None, "n1", "sid-1", str(path),
                                               fgen=saved["fgen"], offset=saved["offset"])
        resumed.tails[key], resumed.trackers[key] = new_reader, transcript.TurnTracker()
        for event in remote_agent.FileTail(str(path), fgen=saved["fgen"], offset=saved["offset"]).read():
            new_reader.on_event(event)
        self.sent.clear()
        resumed.tail()
        self.assertTrue(any("reply new_after_reset" in s["text"] for s in self.sent))

        # 2. Positive counterpart (no crash): concurrent maintenance save between reset read_envelope()
        #    and lock acquisition for an unfinished turn -> tail() applies and persists tracker_state,
        #    subsequent maintenance save does NOT rewind offset, and completion line finishes the turn.
        path2 = Path(self.tmp.name) / "reset-unapplied-nocrash.jsonl"
        path2.write_bytes(header + padding)
        fgen2, _ = remote_agent.FileTail.generation(path2)
        prod2 = remote_agent.FileTail(str(path2), fgen=fgen2, offset=path2.stat().st_size)
        rd2 = remote_backend.RemoteTail(None, "n1", "sid-nc", str(path2),
                                        fgen=fgen2, offset=path2.stat().st_size)
        g2 = self.gm.groups[key]
        g2.update(session_id="sid-nc", offset=rd2.offset, fgen=fgen2, transcript="remote:n1:" + str(path2))
        g2.pop("tracker_state", None)
        g2.pop("checkpoint_reset_id", None)
        self.gm.tails[key], self.gm.trackers[key] = rd2, transcript.TurnTracker()
        self.gm._tail_synced_epoch[key] = (id(rd2), 0)
        self.gm.save()
        with path2.open("r+b") as fh:
            fh.truncate(len(header))
        for ev in prod2.read():
            rd2.on_event(ev)
        unfinished = self._encode(self._turn("unfinished_nocrash")[:2])
        with path2.open("ab") as fh:
            fh.write(unfinished)
        for ev in prod2.read():
            rd2.on_event(ev)
        real_env2 = rd2.read_envelope
        gap_saved = [False]

        def read_then_save_no_crash():
            env = real_env2()
            if not gap_saved[0]:
                gap_saved[0] = True
                saver = threading.Thread(target=self.gm.save, daemon=True)
                saver.start()
                saver.join(2)
                self.assertFalse(saver.is_alive())
                self.assertEqual(common.read_json(self.gm.store, {})["groups"][key]["offset"], len(header))
            return env

        with patch.object(rd2, "read_envelope", side_effect=read_then_save_no_crash):
            self.gm.tail()
        expected_mid = len(header) + len(unfinished)
        self.assertEqual(self.gm.groups[key]["offset"], expected_mid)
        self.assertIn("tracker_state", self.gm.groups[key])
        # Another maintenance save must keep expected_mid (must NOT rewind to reset_offset).
        self.gm.save()
        self.assertEqual(common.read_json(self.gm.store, {})["groups"][key]["offset"], expected_mid)
        with path2.open("ab") as fh:
            fh.write(self._encode([self._turn("unfinished_nocrash")[-1]]))
        for ev in prod2.read():
            rd2.on_event(ev)
        self.sent.clear()
        self.gm.tail()
        self.assertTrue(any("reply unfinished_nocrash" in s["text"] for s in self.sent))

    def test_failed_batch_creation_and_upgrade_save_require_durable_publish_before_send(self):
        key = "w1/alpha"
        # 1. Initial pending_batch save fails -> next poll MUST persist pending_batch before sending;
        #    crash right after first external send -> restart quarantines without resending.
        L2.GroupManagerTests.write(self, *self._turn("unowned"))
        with patch.object(self.gm, "save", side_effect=OSError("batch_creation_save_failed")):
            with self.assertRaises(OSError):
                self.gm.tail()
        self.assertNotIn("pending_batch", common.read_json(self.gm.store, {})["groups"][key])
        self.assertIn("pending_batch", self.gm.groups[key])
        orig_bid = self.gm.groups[key]["pending_batch"]["id"]

        # If save STILL fails on the next poll, zero external sends and zero attempting entries occur!
        physical_effects = []

        def land_then_crash(text, *, chat_id=None, mention=None, seed=None):
            physical_effects.append((text, seed))
            raise RuntimeError("crashed_after_external_send")

        self.gm.poster.send = land_then_crash
        with patch.object(self.gm, "save", side_effect=OSError("still_failing")):
            with self.assertRaises(OSError):
                self.gm.tail()
        self.assertEqual(physical_effects, [])
        self.assertFalse(self.gm.poster.has_attempt("oc_1", f"{orig_bid}:0"))

        # Now disk recovers: next poll durably persists pending_batch BEFORE calling Poster.post().
        with self.assertRaises(RuntimeError):
            self.gm.tail()
        self.assertEqual(len(physical_effects), 1)
        original_seed = physical_effects[0][1]
        self.assertEqual(original_seed, f"{orig_bid}:0")
        self.assertTrue(self.gm.poster.has_attempt("oc_1", original_seed))
        disk_pb = common.read_json(self.gm.store, {})["groups"][key].get("pending_batch")
        self.assertIsInstance(disk_pb, dict)
        self.assertEqual(disk_pb["id"], orig_bid)

        resumed = self._reload_manager()
        resumed.sync(force=True)

        def healthy_send(text, *, chat_id=None, mention=None, seed=None):
            physical_effects.append((text, seed))
            return common.SendReceipt(["om_second"], status="delivered", total_chunks=1)

        resumed.poster.send = healthy_send
        resumed.tail()
        self.assertEqual(len(physical_effects), 1)
        self.assertEqual(len(resumed.groups[key].get("uncertain_outputs") or ()), 1)
        self.assertEqual(resumed.groups[key]["uncertain_outputs"][0]["id"], original_seed)

        # 2. Failed save during Codex idle flush() batch creation also publishes before external send.
        resumed.reconcile_uncertain(key, None)
        codex_tr = transcript.tracker_for("codex")
        codex_tr.feed({"type": "event_msg", "payload": {"type": "user_message", "message": "flush_q"}})
        codex_tr.feed({"type": "event_msg", "payload": {"type": "agent_message", "message": "flush_reply"}})
        resumed.groups[key]["kind"] = "codex"
        resumed.trackers[key] = codex_tr
        resumed.groups[key]["idle_since"] = int(self.now[0]) - groups.GroupManager.FLUSH_AFTER - 5
        self.adapter.status_value = "idle"
        with patch.object(resumed, "save", side_effect=OSError("flush_save_failed")):
            with self.assertRaises(OSError):
                resumed.tail()
        self.assertNotIn("pending_batch", common.read_json(resumed.store, {})["groups"][key])
        flush_effects = []

        def flush_land_crash(text, *, chat_id=None, mention=None, seed=None):
            flush_effects.append((text, seed))
            raise RuntimeError("crash_on_flush_send")

        resumed.poster.send = flush_land_crash
        with self.assertRaises(RuntimeError):
            resumed.tail()
        self.assertEqual(len(flush_effects), 1)
        resumed2 = self._reload_manager()
        resumed2.poster.send = lambda *a, **kw: flush_effects.append(("dup", None)) or common.SendReceipt(["om_x"])
        resumed2.tail()
        self.assertEqual(len(flush_effects), 1)
        self.assertEqual(len(resumed2.groups[key].get("uncertain_outputs") or ()), 1)

        # 3. Background notify.py dedup check() path also preserves durable batch ownership before send.
        resumed2.reconcile_uncertain(key, None)
        resumed2.groups[key]["kind"] = "claude"
        resumed2.sync(force=True)
        resumed2.background = lambda fn: fn()
        resumed2.repeats = lambda notes, reply: False
        levels.note_sent("oc_1", "earlier note", levels.RESULT, root=resumed2.poster.root, clock=lambda: self.now[0] + 1)
        t_bg = self._turn("bg_publish")
        t_bg[0]["timestamp"] = "2033-05-18T03:40:00.000Z"
        L2.GroupManagerTests.write(self, *t_bg)
        with patch.object(resumed2, "save", side_effect=OSError("bg_batch_save_failed")):
            with self.assertRaises(OSError):
                resumed2.tail()
        bg_effects = []
        resumed2.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: (
            bg_effects.append((text, seed)) or (_ for _ in ()).throw(RuntimeError("bg_crash"))
        )
        with self.assertRaises(RuntimeError):
            resumed2.tail()
        self.assertEqual(len(bg_effects), 1)
        resumed3 = self._reload_manager()
        resumed3.background = lambda fn: fn()
        resumed3.repeats = lambda notes, reply: False
        resumed3.poster.send = lambda *a, **kw: bg_effects.append(("dup_bg", None)) or common.SendReceipt(["om_bg"])
        resumed3.tail()
        self.assertEqual(len(bg_effects), 1)

    def test_ambiguous_card_patch_and_outbox_refusal_preserve_uncertainty_while_definite_refusals_fallback_or_retry(self):
        key = "w1/alpha"
        # 1. Ambiguous send_card timeout/EOF/empty/502 MUST quarantine without different-key text fallback.
        for bad_err in ("timeout", "EOF", "", "HTTP 502 Bad Gateway"):
            L2.GroupManagerTests.write(self, *self._turn(f"card_ambig_{bad_err or 'empty'}"))
            effects = []

            def card_sender(item, _err=bad_err):
                effects.append(("card", item["key"]))
                return False, None, _err

            def text_sender(item):
                effects.append(("text", item["key"]))
                return True, "om_text", ""

            self.gm.poster.send_card = lambda card_obj, *, chat_id=None, seed=None, _cs=card_sender: common.send_card(
                card_obj, chat_id=chat_id, seed=seed, sender=_cs, sleep=lambda _: None)
            self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None, _ts=text_sender: common.send(
                text, chat_id=chat_id, mention=mention, seed=seed, sender=_ts, sleep=lambda _: None)
            self.gm.tail()
            self.assertEqual([kind for kind, _ in effects], ["card"], f"bad_err={bad_err!r}")
            self.assertNotIn("pending_batch", self.gm.groups[key])
            self.assertTrue(self.gm.groups[key].get("uncertain_outputs"))
            self.gm.reconcile_uncertain(key, None)

        # 2. Poster._record(): ambiguous patch_card timeout stops without opening a new card or text fallback;
        #    ambiguous record send_card timeout stops without text fallback; definite card refusal falls back cleanly.
        rec_events = []

        def ok_card(card_obj, *, chat_id=None, seed=None):
            rec_events.append(("card", seed))
            return "om_rec_1", ""

        def timeout_patch(mid, card_obj):
            rec_events.append(("patch", mid))
            return False, None, "timeout"

        def text_rec(text, *, chat_id=None, mention=None, seed=None):
            rec_events.append(("text", seed))
            return common.SendReceipt(["om_rec_txt"], status="delivered", total_chunks=1)

        p_rec = levels.Poster(text_rec, ok_card, timeout_patch, owner=L2.OWNER,
                              root=Path(self.tmp.name) / "gl_rec", clock=lambda: self.now[0])
        r1 = p_rec.post("oc_rec", levels.RECORD, "line 1", seed="s_rec_1")
        self.assertEqual(r1.status, "delivered")
        r2 = p_rec.post("oc_rec", levels.RECORD, "line 2", seed="s_rec_2")
        self.assertEqual(r2.status, "uncertain")
        self.assertTrue(r2.ambiguous)
        self.assertTrue(p_rec.has_attempt("oc_rec", "s_rec_2"))
        self.assertEqual(rec_events, [("card", "s_rec_1:rec"), ("patch", "om_rec_1")])

        # Record send_card ambiguous timeout -> no text fallback.
        rec_events.clear()
        p_rec.send_card = lambda card_obj, *, chat_id=None, seed=None: (
            rec_events.append(("card_to", seed)) or (None, "timeout")
        )
        r3 = p_rec.post("oc_rec", levels.RECORD, "line 3", seed="s_rec_3")
        self.assertEqual(r3.status, "uncertain")
        self.assertTrue(r3.ambiguous)
        self.assertTrue(p_rec.has_attempt("oc_rec", "s_rec_3"))
        self.assertEqual(rec_events, [("card_to", "s_rec_3:rec")])

        # Positive counterpart: definite 230099 card error still falls back cleanly to plain text.
        rec_events.clear()
        p_rec.send_card = lambda card_obj, *, chat_id=None, seed=None: (
            rec_events.append(("card_refused", seed)) or (None, "230099 card error")
        )
        r4 = p_rec.post("oc_rec", levels.RESULT, "definite fallback ok", seed="s_def_4")
        self.assertEqual(r4.status, "delivered")
        self.assertEqual(rec_events, [("card_refused", "s_def_4:card"), ("text", "s_def_4")])

        # 3. Ambiguous timeout + full OUTBOX -> quarantined (uncertain), zero retry on subsequent polls,
        #    and later independent turns still proceed cleanly.
        self.gm.poster.send_card = None
        L2.GroupManagerTests.write(self, *self._turn("timeout_full"))
        calls = []

        def ambiguous_sender(item):
            calls.append(item)
            return False, None, "timeout"

        self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: common.send(
            text, chat_id=chat_id, mention=mention, seed=seed, sender=ambiguous_sender, sleep=lambda _: None)
        common.write_json(common.OUTBOX, [])
        admitted = common._outbox_add([
            {"kind": "chat", "target": "oc_waiting", "mode": "markdown", "body": "already accepted",
             "key": "synthetic_" + str(i), "created": int(self.now[0])}
            for i in range(common.OUTBOX_MAX_ITEMS)
        ])
        self.assertEqual(admitted, common.OUTBOX_MAX_ITEMS)
        self.gm.tail()
        before = len(calls)
        self.assertGreater(before, 0)
        self.assertNotIn("pending_batch", self.gm.groups[key])
        self.assertEqual(len(self.gm.groups[key].get("uncertain_outputs") or ()), 1)
        self.assertIn("outbox_full", self.gm.groups[key]["uncertain_outputs"][0]["error"])
        self.assertIn("timeout", self.gm.groups[key]["uncertain_outputs"][0]["error"])
        self.gm.tail()
        self.assertEqual(len(calls), before)

        # Non-retryable ambiguous errors (e.g. HTTP 502 / send_failed / empty) do NOT fall back markdown->text
        # and return uncertain.
        non_retry_calls = []
        r_502 = common.send(
            "bad gateway test", chat_id="oc_1", seed="s_502",
            sender=lambda it: non_retry_calls.append(it["mode"]) or (False, None, "HTTP 502 Bad Gateway"),
            sleep=lambda _: None,
        )
        self.assertEqual(r_502.status, "uncertain")
        self.assertTrue(r_502.ambiguous)
        self.assertEqual(non_retry_calls, ["markdown"])

        # Later turn succeeds once sender recovers.
        delivered_later = []
        self.gm.poster.send = lambda text, *, chat_id=None, mention=None, seed=None: (
            delivered_later.append(text) or common.SendReceipt(["om_later"], status="delivered", total_chunks=1)
        )
        L2.GroupManagerTests.write(self, *self._turn("after_timeout_quarantine"))
        self.gm.tail()
        self.assertTrue(any("reply after_timeout_quarantine" in t for t in delivered_later))


class FailClosedResetLedgerLockOrderAndProvenanceTests(unittest.TestCase):
    """Permanent regressions for fail-closed reset-ledger loading/updating with coherent cursor
    recovery, off-lock reset observation outside both RemoteTail.lock and RemoteBackend.lock, and
    positive no-effect error provenance across CLI, card, patch, and text send paths."""

    setUp = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests.setUp
    tearDown = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests.tearDown
    _reload_manager = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._reload_manager
    _turn = staticmethod(PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._turn)
    _encode = staticmethod(PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._encode)

    def test_reset_ledger_fail_closed_reads_coherent_cursor_recovery_and_non_destructive_updates(self):
        key = "w1/alpha"
        path = Path(self.tmp.name) / "ledger-read-error.jsonl"
        header = self._encode([{"type": "metadata", "padding": "x" * 300}])
        partial = self._turn("old_" + "x" * 1800)[:2]
        path.write_bytes(header + self._encode(partial))
        fg, _ = remote_agent.FileTail.generation(path)
        prod = remote_agent.FileTail(str(path), fgen=fg, offset=len(header))
        rd = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), fgen=fg, offset=len(header))
        for ev in prod.read():
            rd.on_event(ev)
        g = self.gm.groups[key]
        g.update(transcript="remote:n1:" + str(path), offset=len(header), fgen=fg)
        self.gm.tails[key], self.gm.trackers[key] = rd, transcript.TurnTracker()
        self.adapter.status_value = "working"
        self.gm.tail()
        old_offset = g["offset"]
        self.assertIn("tracker_state", g)

        # Truncate to header: observer logs reset to groups.resets.json; abandon before corrective groups save.
        with path.open("r+b") as fh:
            fh.truncate(len(header))
        for ev in prod.read():
            rd.on_event(ev)
        ledger_path = self.gm._reset_ledger_path()
        self.assertTrue(ledger_path.exists())

        # Write a complete new turn BELOW old_offset, then pad past old_offset.
        new_content = header + self._encode(self._turn("new_below_old_cursor"))
        self.assertLess(len(new_content), old_offset)
        path.write_bytes(new_content + b" " * (old_offset - len(new_content) + 10) + b"\n")

        real_read = Path.read_text
        fail_active = [True]
        failures = []

        def controlled_read_error(p, *args, **kw):
            if p == ledger_path and fail_active[0]:
                failures.append(1)
                raise OSError("transient_shared_storage_read_failure")
            return real_read(p, *args, **kw)

        with patch.object(Path, "read_text", new=controlled_read_error):
            resumed = self._reload_manager()
            self.assertEqual(len(failures), 1)
            self.assertTrue(resumed._reset_ledger_pending)
            rg = resumed.groups[key]
            new_rd = remote_backend.RemoteTail(None, "n1", "sid-1", str(path),
                                               offset=rg["offset"], fgen=rg["fgen"])
            new_tr = transcript.TurnTracker()
            resumed.tails[key], resumed.trackers[key] = new_rd, new_tr
            resumed.bindings[key] = self.gm.bindings[key]
            # While unreadable, restore refuses (keeping state intact), save() and tail() fail closed.
            self.assertFalse(resumed._restore_tracker_state_locked(rg, new_tr, new_rd.offset, new_rd.fgen))
            self.assertFalse(new_tr.active)
            with self.assertRaises(OSError):
                resumed.save()
            with self.assertRaises(OSError):
                resumed.tail()

        # Ledger recovers: _restore_tracker_state_locked() coherently resets tracker, group offset, AND live reader!
        fail_active[0] = False
        self.assertFalse(resumed._restore_tracker_state_locked(rg, new_tr, new_rd.offset, new_rd.fgen))
        self.assertFalse(resumed._reset_ledger_pending)
        self.assertEqual(rg["offset"], len(header))
        self.assertEqual(new_rd.offset, len(header))
        self.assertNotIn("tracker_state", rg)
        for ev in remote_agent.FileTail(str(path), offset=new_rd.offset, fgen=new_rd.fgen).read():
            new_rd.on_event(ev)
        self.sent.clear()
        resumed.tail()
        self.assertTrue(any("reply new_below_old_cursor" in s["text"] for s in self.sent))

        # 2. Corrupt JSON & symlink ledgers fail closed on load, save, and update without erasing existing streams.
        stream_a = resumed._stream_reset_key("remote:n1:" + str(path), "sid-1")
        stream_b = resumed._stream_reset_key("remote:n1:/other/stream.jsonl", "sid-other")
        orig_ledger_bytes = ledger_path.read_bytes()
        with patch.object(Path, "read_text", new=lambda p, *a, **kw: (_ for _ in ()).throw(OSError("eio"))
                          if p == ledger_path else real_read(p, *a, **kw)):
            # Update-side read error MUST refuse replacement and leave Stream A untouched on disk!
            self.assertFalse(resumed._record_stream_reset_ledger(stream_b, "rid_b_blocked", 1, 0, "fg_b"))
        self.assertEqual(ledger_path.read_bytes(), orig_ledger_bytes)
        # Once storage recovers, Stream B is added alongside Stream A (both preserved!).
        self.assertTrue(resumed._record_stream_reset_ledger(stream_b, "rid_b_ok", 1, 0, "fg_b", reset_seq=1))
        st_both, streams_both, _ = resumed._load_stream_reset_ledger()
        self.assertEqual(st_both, "ok")
        self.assertIn(stream_a, streams_both)
        self.assertIn(stream_b, streams_both)

        # Corrupt JSON on disk -> _load_stream_reset_ledger returns "error" and refuses update & startup restore.
        ledger_path.write_text("{corrupt_json", encoding="utf-8")
        self.assertEqual(resumed._load_stream_reset_ledger()[0], "error")
        self.assertFalse(resumed._record_stream_reset_ledger(stream_b, "rid_b_corrupt", 2, 0, "fg_b"))
        self.assertEqual(ledger_path.read_text(encoding="utf-8"), "{corrupt_json")
        resumed_corrupt = self._reload_manager()
        self.assertTrue(resumed_corrupt._reset_ledger_pending)
        with self.assertRaises(OSError):
            resumed_corrupt.save()

        # Symlink ledger -> fail closed.
        real_target = Path(self.tmp.name) / "outside-target.json"
        real_target.write_text(orig_ledger_bytes.decode("utf-8"), encoding="utf-8")
        ledger_path.unlink()
        ledger_path.symlink_to(real_target)
        self.assertEqual(resumed._load_stream_reset_ledger()[0], "error")
        self.assertFalse(resumed._record_stream_reset_ledger(stream_b, "rid_b_sym", 3, 0, "fg_b"))
        ledger_path.unlink()
        ledger_path.write_bytes(orig_ledger_bytes)

        # 3. Direct tail() recovery after startup read error preserves completed pre-reset pending_batch output
        #    while rewinding pre-reset cursor/tracker to the reset boundary.
        stale_doc = common.read_json(self.gm.store, {})
        g_pb = stale_doc["groups"][key]
        g_pb.pop("checkpoint_reset_id", None)
        g_pb["offset"] = old_offset
        g_pb["pending_batch"] = {
            "id": "pb_pre_reset",
            "start_offset": len(header),
            "offset": old_offset,
            "fgen": fg,
            "entry_count": 1,
            "transcript": "remote:n1:" + str(path),
            "session_id": "sid-1",
            "tracker_state_after": {"active": True},
            "outputs": [{"id": "pb_pre_reset:0", "kind": "prepared_post", "state": "pending",
                         "done": False, "chat_id": "oc_1", "text": "completed_before_reset",
                         "level": levels.RESULT}],
        }
        common.write_json(self.gm.store, stale_doc)
        one_fail = [True]

        def fail_once_pb(p, *a, **kw):
            if p == ledger_path and one_fail[0]:
                one_fail[0] = False
                raise OSError("transient_pb")
            return real_read(p, *a, **kw)

        with patch.object(Path, "read_text", new=fail_once_pb):
            resumed_pb = self._reload_manager()
        self.assertTrue(resumed_pb._reset_ledger_pending)
        rd_pb = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=old_offset, fgen=fg)
        resumed_pb.tails[key], resumed_pb.trackers[key] = rd_pb, transcript.TurnTracker()
        resumed_pb.bindings[key] = self.gm.bindings[key]
        self.sent.clear()
        resumed_pb.tail()
        self.assertTrue(any("completed_before_reset" in s["text"] for s in self.sent))
        self.assertEqual(resumed_pb.groups[key]["offset"], len(header))
        self.assertEqual(rd_pb.offset, len(header))

    def test_reset_observer_executes_outside_backend_lock_and_preserves_order_and_fence(self):
        root = Path(self.tmp.name)
        self.addCleanup(setattr, common, "USER_OPEN_ID", common.USER_OPEN_ID)
        self.addCleanup(setattr, sb.config, "USER_OPEN_ID", sb.config.USER_OPEN_ID)
        backend = remote_backend.RemoteBackend(
            {}, initial_state={}, state_path=root / "remote.json", log=lambda _: None,
        )
        rd = remote_backend.RemoteTail(backend, "n1", "sid-1", "/tmp/review-stream", fgen="fg", offset=100)
        backend.tails["sid-1"] = rd
        key = "w1/alpha"
        self.gm.groups[key].update(transcript="remote:n1:/tmp/review-stream", session_id="sid-1")
        self.gm.tails[key] = rd
        self.gm._bind_tail_observer_locked(key, self.gm.groups[key], rd)
        leader = sb.Leader(
            "n1", ["n1"], root / "shared", stop=threading.Event(), transport=None,
            log=lambda _: None, home=root / "home", state_path=root / "state.json",
            groups_store=self.gm.store, remote_state_path=backend.state_path,
            style_state_path=root / "style.json",
        )
        leader.claim()
        leader.gm = self.gm
        self.gm.adapter = SimpleNamespace(remote=SimpleNamespace(backend=backend))
        self.gm._commit_writer = leader._fenced_json_writer
        self.gm.set_leader_check(leader.still_leading, sb.LeadershipLost)

        # 1. Real attached-manager Leader.claim() vs RemoteBackend.on_event('reset') must never invert locks.
        write_entered = threading.Event()
        event_done = threading.Event()
        timed_out = []
        raw_lock = backend.lock

        class BoundedLock:
            def __enter__(self):
                if not raw_lock.acquire(timeout=0.5):
                    timed_out.append("claim waits for backend.lock while reset waits for fence")
                    raise RuntimeError("backend_lock_cycle")
                return self

            def __exit__(self, *args):
                raw_lock.release()

        backend.lock = BoundedLock()
        original_commit = leader._commit_fenced
        original_snapshot = sb._read_authoritative_snapshot
        launched = []
        worker = []

        def commit_probe(path, payload, **kw):
            if path == self.gm._reset_ledger_path():
                write_entered.set()
            return original_commit(path, payload, **kw)

        def receive_reset():
            try:
                backend.on_event("n1", {"ev": "reset", "sid": "sid-1", "fgen": "fg", "at": 0})
            finally:
                event_done.set()

        def snapshot_probe(path):
            if not launched:
                launched.append(True)
                t = threading.Thread(target=receive_reset, daemon=True)
                worker.append(t)
                t.start()
                self.assertTrue(write_entered.wait(2))
            return original_snapshot(path)

        errors = []
        with patch.object(leader, "_commit_fenced", side_effect=commit_probe), \
                patch.object(sb, "_read_authoritative_snapshot", side_effect=snapshot_probe):
            try:
                leader.claim()
            except RuntimeError as exc:
                errors.append(str(exc))
            self.assertTrue(event_done.wait(2))
            for t in worker:
                t.join(2)
        self.assertEqual(timed_out, [], repr(errors))
        self.assertEqual(errors, [])

        # Ordinary reset delivery recorded the stream reset durably in groups.resets.json.
        skey = self.gm._stream_reset_key("remote:n1:/tmp/review-stream", "sid-1")
        st_l, streams_l, _ = self.gm._load_stream_reset_ledger()
        self.assertEqual(st_l, "ok")
        self.assertIn(skey, streams_l)
        self.assertEqual(streams_l[skey]["reset_offset"], 0)

        # 2. Deferred out-of-order reset notifications must never overwrite a newer reset record.
        self.assertTrue(self.gm._record_stream_reset_ledger(skey, "rid_newer", 5, 120, "fg_new", reset_seq=50))
        self.assertTrue(self.gm._record_stream_reset_ledger(skey, "rid_older", 4, 999, "fg_old", reset_seq=49))
        st_ord, streams_ord, _ = self.gm._load_stream_reset_ledger()
        self.assertEqual(st_ord, "ok")
        self.assertEqual(streams_ord[skey]["reset_id"], "rid_newer")
        self.assertEqual(streams_ord[skey]["reset_offset"], 120)

        # 3. Demoted leader must reject reset ledger persistence without poisoning local caches.
        self.gm.set_leader_check(lambda: False, sb.LeadershipLost)
        self.assertFalse(self.gm._record_stream_reset_ledger(skey, "rid_demoted", 6, 10, "fg_dem", reset_seq=60))
        st_dem, streams_dem, _ = self.gm._load_stream_reset_ledger()
        self.assertEqual(st_dem, "ok")
        self.assertEqual(streams_dem[skey]["reset_id"], "rid_newer")
        # Re-gaining leadership allows persisting that exact reset_id (was not falsely cached).
        self.gm.set_leader_check(leader.still_leading, sb.LeadershipLost)
        self.assertTrue(self.gm._record_stream_reset_ledger(skey, "rid_demoted", 6, 10, "fg_dem", reset_seq=60))
        self.assertEqual(self.gm._read_stream_reset_ledger()[skey]["reset_id"], "rid_demoted")

    def test_positive_no_effect_provenance_for_raw_cli_decode_and_process_failures_across_all_send_paths(self):
        import cards

        key = "w1/alpha"
        # 1. Card path through real lark()/_send_one()/send_card()/Poster/tail: raw CLI response-decode
        #    stderr ('unexpected end of JSON input') must quarantine with zero different-key fallback,
        #    zero retransmission across restart, and uninterrupted later turns.
        effects = []

        def cli_decode_fail_card(cmd, **kw):
            req = json.loads(kw["input"])
            effects.append((req["msg_type"], req["uuid"]))
            if len(effects) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "unexpected end of JSON input")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "code": 0, "data": {"message_id": "om_fallback_bad"},
            }), "")

        self.gm.poster.send_card = lambda card_obj, **kw: common.send_card(card_obj, sleep=lambda _: None, **kw)
        self.gm.poster.send = lambda text, **kw: common.send(text, sleep=lambda _: None, **kw)
        L2.GroupManagerTests.write(self, *self._turn("decode_failure_card"))
        with patch.object(common.subprocess, "run", side_effect=cli_decode_fail_card):
            self.gm.tail()
        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0][0], "interactive")
        self.assertNotIn("pending_batch", self.gm.groups[key])
        self.assertEqual(len(self.gm.groups[key].get("uncertain_outputs") or ()), 1)
        # Restart must NOT retransmit the quarantined output, and a later turn delivers cleanly.
        reloaded = self._reload_manager()
        reloaded.sync(force=True)
        reloaded.poster.send_card = lambda card_obj, **kw: common.send_card(card_obj, sleep=lambda _: None, **kw)
        reloaded.poster.send = lambda text, **kw: common.send(text, sleep=lambda _: None, **kw)
        with patch.object(common.subprocess, "run", side_effect=cli_decode_fail_card):
            reloaded.tail()
        self.assertEqual(len(effects), 1)
        L2.GroupManagerTests.write(self, *self._turn("healthy_after_decode_fail"))
        with patch.object(common.subprocess, "run", side_effect=cli_decode_fail_card):
            reloaded.tail()
        self.assertEqual(len(effects), 2)
        self.assertEqual(effects[1][0], "interactive")

        # 2. Even raw non-JSON CLI stderr containing 6 digits or 'permission_denied', or a non-refusal
        #    SDK/5xx JSON error envelope, is positively tagged AmbiguousError and never triggers fallback.
        for raw_out, raw_err in (
            ("", "230099 crashed after writing"),
            ("", "permission_denied"),
            (json.dumps({"ok": False, "error": {"type": "sdk", "message": "failed to parse response"}}), ""),
            (json.dumps({"code": 502, "msg": "bad gateway"}), ""),
        ):
            sub_calls = []

            def ambig_cli(cmd, _o=raw_out, _e=raw_err, **kw):
                sub_calls.append(json.loads(kw["input"])["msg_type"])
                return subprocess.CompletedProcess(cmd, 1, _o, _e)

            with patch.object(common.subprocess, "run", side_effect=ambig_cli):
                p_amb = levels.Poster(
                    lambda t, **kw: common.send(t, sleep=lambda _: None, **kw),
                    lambda c, **kw: common.send_card(c, sleep=lambda _: None, **kw),
                    cards.patch, owner=L2.OWNER, root=Path(self.tmp.name) / "gl_amb",
                    clock=lambda: self.now[0],
                )
                rcpt = p_amb.post("oc_amb", levels.RESULT, "no dup", seed=f"s_{len(raw_out)}_{len(raw_err)}")
            self.assertEqual(rcpt.status, "uncertain")
            self.assertTrue(rcpt.ambiguous)
            self.assertEqual(sub_calls, ["interactive"])

        # 3. Record patch_card() path through real cards.patch -> common.api -> common.lark():
        #    raw CLI decode failure must NOT open a new card or fall back to text.
        patch_calls = []

        def patch_cli(cmd, **kw):
            patch_calls.append(cmd)
            if len(patch_calls) == 1:
                return subprocess.CompletedProcess(cmd, 0, json.dumps({
                    "code": 0, "data": {"message_id": "om_rec_patch_1"},
                }), "")
            return subprocess.CompletedProcess(cmd, 1, "", "unexpected end of JSON input")

        with patch.object(common.subprocess, "run", side_effect=patch_cli):
            p_patch = levels.Poster(
                lambda t, **kw: common.send(t, sleep=lambda _: None, **kw),
                lambda c, **kw: common.send_card(c, sleep=lambda _: None, **kw),
                cards.patch, owner=L2.OWNER, root=Path(self.tmp.name) / "gl_patch",
                clock=lambda: self.now[0],
            )
            r_ok = p_patch.post("oc_p", levels.RECORD, "line A", seed="sp_1")
            self.assertEqual(r_ok.status, "delivered")
            r_unc = p_patch.post("oc_p", levels.RECORD, "line B", seed="sp_2")
            self.assertEqual(r_unc.status, "uncertain")
            self.assertTrue(r_unc.ambiguous)
            self.assertTrue(p_patch.has_attempt("oc_p", "sp_2"))
        self.assertEqual(len(patch_calls), 2)

        # 4. Plain-text common.send() with raw CLI decode failure (even with full OUTBOX) must NOT
        #    fall back markdown->text and must return uncertain.
        text_calls = []

        def text_decode_cli(cmd, **kw):
            text_calls.append(json.loads(kw["input"])["msg_type"])
            return subprocess.CompletedProcess(cmd, 1, "", "unexpected end of JSON input")

        common.write_json(common.OUTBOX, [])
        common._outbox_add([
            {"kind": "chat", "target": "oc_full", "mode": "text", "body": "x", "key": f"fk_{i}", "created": 1}
            for i in range(common.OUTBOX_MAX_ITEMS)
        ])
        with patch.object(common.subprocess, "run", side_effect=text_decode_cli):
            rcpt_txt = common.send("plain decode fail", chat_id="oc_1", seed="s_txt_dec", sleep=lambda _: None)
        self.assertEqual(rcpt_txt.status, "uncertain")
        self.assertTrue(rcpt_txt.ambiguous)
        self.assertEqual(text_calls, ["post"])

        # 5. Positive counterparts through real lark(): validated structured Lark JSON API refusal
        #    (code 230099) -> NoEffectError -> safe card->text fallback; local validation (card_too_large)
        #    -> NoEffectError -> safe fallback; TAT 429 pre-effect -> NoEffectError -> retryable rejected
        #    when OUTBOX full; timeout with available OUTBOX capacity -> durable same-key queued handoff.
        pos_calls = []

        def api_refusal_cli(cmd, **kw):
            req = json.loads(kw["input"])
            pos_calls.append((req["msg_type"], req["uuid"]))
            if len(pos_calls) == 1:
                return subprocess.CompletedProcess(
                    cmd, 1, json.dumps({"code": 230099, "msg": "card table number over limit"}), "",
                )
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "code": 0, "data": {"message_id": "om_pos_text_ok"},
            }), "")

        with patch.object(common.subprocess, "run", side_effect=api_refusal_cli):
            p_pos = levels.Poster(
                lambda t, **kw: common.send(t, sleep=lambda _: None, **kw),
                lambda c, **kw: common.send_card(c, sleep=lambda _: None, **kw),
                cards.patch, owner=L2.OWNER, root=Path(self.tmp.name) / "gl_pos",
                clock=lambda: self.now[0],
            )
            r_pos = p_pos.post("oc_pos", levels.RESULT, "valid api refusal fallback", seed="s_pos_1")
        self.assertEqual(r_pos.status, "delivered")
        self.assertEqual([m for m, _ in pos_calls], ["interactive", "post"])

        # Pre-effect TAT 429 via real lark() when OUTBOX is full -> rejected (NOT uncertain, retryable).
        with patch.object(common.subprocess, "run", return_value=subprocess.CompletedProcess(
            ["lark-cli"], 1, "", "failed to parse TAT response (HTTP 429)",
        )):
            r_tat = common.send("tat full", chat_id="oc_1", seed="s_tat_full", sleep=lambda _: None)
        self.assertEqual(r_tat.status, "rejected")
        self.assertFalse(r_tat.ambiguous)
        self.assertEqual(r_tat.reason, "outbox_full")

        # Timeout via real lark() when OUTBOX has space -> durable same-key queued handoff.
        common.write_json(common.OUTBOX, [])
        with patch.object(common.subprocess, "run", side_effect=subprocess.TimeoutExpired(["lark-cli"], 90)):
            r_q = common.send("timeout queue ok", chat_id="oc_1", seed="s_q_ok", sleep=lambda _: None)
        self.assertEqual(r_q.status, "queued")
        self.assertTrue(r_q.durable)
        self.assertEqual(common.outbox_size(), 1)
        self.assertEqual(common.read_json(common.OUTBOX, [])[0]["key"], common._key("s_q_ok", 0))


class PendingResetPublishRecoveryFenceAndContradictoryResponseTests(unittest.TestCase):
    """Regression suite for pending reset-ledger publication blocking dependent checkpoints,
    compare-and-apply recovery fencing against newer live resets, and contradictory response
    envelope ambiguity across card, patch, and text delivery paths."""

    setUp = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests.setUp
    tearDown = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests.tearDown
    _reload_manager = PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._reload_manager
    _turn = staticmethod(PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._turn)
    _encode = staticmethod(PhaseAwareTypeEpochQuarantineOutboxAndRelayTests._encode)

    def _setup_two_reset_stream(self, *, publish_first: bool = True):
        key = "w1/alpha"
        path = Path(self.tmp.name) / "two-resets-perm.jsonl"
        header = self._encode([{"type": "metadata", "padding": "x" * 300}])
        high = header + self._encode([{"type": "metadata", "padding": "y" * 2500}])
        path.write_bytes(high + self._encode(self._turn("old")))
        fg, size = remote_agent.FileTail.generation(path)
        producer = remote_agent.FileTail(str(path), fgen=fg, offset=size)
        reader = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), fgen=fg, offset=size)
        group = self.gm.groups[key]
        group.update(transcript="remote:n1:" + str(path), session_id="sid-1", offset=size, fgen=fg)
        self.gm.tails[key], self.gm.trackers[key] = reader, transcript.TurnTracker()
        self.adapter.status_value = "working"
        self.gm.save()
        with path.open("r+b") as fh:
            fh.truncate(len(high))
        for ev in producer.read():
            reader.on_event(ev)
        if publish_first:
            self.gm.save()
            self.assertEqual(group["offset"], len(high))
        self.assertEqual(reader.offset, len(high))
        return key, path, header, high, fg, producer, reader, group

    def test_reset_ledger_update_and_writer_failure_blocks_checkpoint_until_healthy_retry(self):
        key, path, header, high, fg, producer, reader, group = self._setup_two_reset_stream(publish_first=True)
        ledger = self.gm._reset_ledger_path()
        # Seed a second stream record in the ledger so we prove neither failure nor retry erases it.
        cur_doc = common.read_json(ledger, {})
        cur_doc["streams"]["other/stream\x00sid-other"] = {
            "reset_id": "keep-other-stream", "reset_epoch": 1,
            "reset_offset": 42, "reset_fgen": "fg-other", "at": 100.0,
        }
        common.write_json(ledger, cur_doc)
        old_ledger_bytes = ledger.read_bytes()
        old_groups_bytes = self.gm.store.read_bytes()

        # 1. Update-side ledger read error during Reset B must block save() and tail() from
        #    publishing dependent checkpoints, preserve existing ledger entries, and keep B pending.
        real_read = Path.read_text

        def fail_ledger_read(p, *a, **kw):
            if p == ledger:
                raise OSError("temporary_reset_ledger_read_error")
            return real_read(p, *a, **kw)

        with patch.object(Path, "read_text", new=fail_ledger_read):
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in producer.read():
                reader.on_event(ev)
            rid_b = reader.fence_state()[4]
            self.assertEqual(ledger.read_bytes(), old_ledger_bytes)
            self.assertTrue(self.gm._has_pending_reset_publishes())
            with self.assertRaises(OSError):
                self.gm.save()
            with self.assertRaises(OSError):
                self.gm.tail()
            self.assertEqual(ledger.read_bytes(), old_ledger_bytes)
            self.assertEqual(self.gm.store.read_bytes(), old_groups_bytes)
            self.assertNotEqual(self.gm._tail_synced_epoch.get(key), (id(reader), reader.reset_epoch))

        # 2. Healthy retry (even with _reset_ledger_pending=True): persists pending Reset B BEFORE
        #    reconciling from older Reset A, preserves other streams, publishes B to groups.json,
        #    and a restart after writing a post-B turn below A's high cursor publishes it cleanly.
        self.gm._reset_ledger_pending = True
        self.gm.save()
        self.assertFalse(self.gm._has_pending_reset_publishes())
        self.assertFalse(self.gm._reset_ledger_pending)
        skey = self.gm._stream_reset_key(group["transcript"], group["session_id"])
        ledger_after = common.read_json(ledger, {})["streams"]
        self.assertEqual(ledger_after[skey]["reset_id"], rid_b)
        self.assertEqual(ledger_after[skey]["reset_offset"], len(header))
        self.assertIn("other/stream\x00sid-other", ledger_after)
        persisted = common.read_json(self.gm.store, {})["groups"][key]
        self.assertEqual(persisted["offset"], len(header))
        self.assertEqual(persisted["checkpoint_reset_id"], rid_b)

        newer = header + self._encode(self._turn("new_after_second_reset"))
        self.assertLess(len(newer), len(high))
        path.write_bytes(newer + b" " * (len(high) - len(newer) + 10) + b"\n")
        resumed = self._reload_manager()
        rg = resumed.groups[key]
        self.assertEqual(rg["offset"], len(header))
        rd = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=rg["offset"], fgen=rg["fgen"])
        resumed.tails[key], resumed.trackers[key] = rd, transcript.TurnTracker()
        resumed.bindings[key] = self.gm.bindings[key]
        for ev in remote_agent.FileTail(str(path), offset=rd.offset, fgen=rd.fgen).read():
            rd.on_event(ev)
        self.sent.clear()
        resumed.tail()
        self.assertTrue(any("reply new_after_second_reset" in s["text"] for s in self.sent))

        # 3. Writer-side OSError during ledger commit also blocks save() and recovers on healthy retry.
        fail_ledger_write = [True]

        def flaky_writer(target, payload):
            if target == ledger and fail_ledger_write[0]:
                raise OSError("disk_full_ledger")
            common.write_json(target, payload)

        self.gm._commit_writer = flaky_writer
        with path.open("r+b") as fh:
            fh.truncate(0)
        for ev in producer.read():
            reader.on_event(ev)
        rid_c = reader.fence_state()[4]
        self.assertTrue(self.gm._has_pending_reset_publishes())
        with self.assertRaises(OSError):
            self.gm.save()
        self.assertEqual(common.read_json(self.gm.store, {})["groups"][key]["checkpoint_reset_id"], rid_b)
        fail_ledger_write[0] = False
        self.gm.save()
        self.assertFalse(self.gm._has_pending_reset_publishes())
        self.assertEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_c)
        self.assertEqual(common.read_json(self.gm.store, {})["groups"][key]["checkpoint_reset_id"], rid_c)

        # 4. Leadership loss during reset update refuses overwrite and blocks dependent save().
        lost_calls = []

        class _LostExc(Exception):
            pass

        self.gm.set_leader_check(lambda: not lost_calls, lost_exc=_LostExc)
        lost_calls.append(True)
        pre_lost_ledger = ledger.read_bytes()
        self.assertFalse(self.gm._record_stream_reset_ledger(
            skey, "rid-lost", reader.reset_epoch + 1, 0, fg, reset_seq=9999,
        ))
        self.assertEqual(ledger.read_bytes(), pre_lost_ledger)
        with self.assertRaises(_LostExc):
            self.gm.save()
        lost_calls.clear()

    def test_recovery_compare_and_apply_fences_newer_live_reset_and_invalidates_stale_envelope(self):
        # 1. Reset B fires between ledger read (returning snapshot A) and recovery application:
        #    compare-and-apply rejects stale A, retries against fresh ledger B, preserves live B,
        #    and publishes a post-B turn appended below A's high cursor.
        key, path, header, high, fg, producer, reader, group = self._setup_two_reset_stream(publish_first=False)
        ledger = self.gm._reset_ledger_path()
        real_read = Path.read_text

        def fail_once(p, *a, **kw):
            if p == ledger:
                raise OSError("temporary_startup_read_error")
            return real_read(p, *a, **kw)

        with patch.object(Path, "read_text", new=fail_once):
            self.gm.load_snapshot(common.read_json(self.gm.store, {}))
        resumed = self.gm
        self.assertTrue(resumed._reset_ledger_pending)
        rg = resumed.groups[key]
        rd = resumed.tails[key]
        real_load = resumed._load_stream_reset_ledger
        injected = []
        latest_ids = []

        def load_then_reset_b():
            snap = real_load()
            if not injected:
                injected.append(True)
                with path.open("r+b") as fh:
                    fh.truncate(len(header))
                for ev in producer.read():
                    rd.on_event(ev)
                latest_ids.append(rd.fence_state()[4])
            return snap

        with patch.object(resumed, "_load_stream_reset_ledger", side_effect=load_then_reset_b):
            resumed.tail()
        skey = resumed._stream_reset_key(rg["transcript"], rg["session_id"])
        self.assertEqual(resumed._read_stream_reset_ledger()[skey]["reset_id"], latest_ids[0])
        self.assertEqual(rd.offset, len(header))
        self.assertEqual(rg["offset"], len(header))
        self.assertEqual(rg["checkpoint_reset_id"], latest_ids[0])

        newer = header + self._encode(self._turn("new_during_recovery"))
        path.write_bytes(newer + b" " * (len(high) - len(newer) + 10) + b"\n")
        for ev in remote_agent.FileTail(str(path), offset=rd.offset, fgen=rd.fgen).read():
            rd.on_event(ev)
        self.sent.clear()
        resumed.tail()
        self.assertTrue(any("reply new_during_recovery" in s["text"] for s in self.sent))

        # 2. Reset barrier BETWEEN reconcile_reset() release and _tail_synced_epoch recording:
        #    _tail_synced_epoch records ONLY the applied epoch returned by reconcile_reset() (never
        #    resampling the newer live epoch!), stale resend request for the superseded epoch is
        #    skipped, and the next save()/tail() self-corrects to the newer live reset.
        path2 = Path(self.tmp.name) / "between-apply-and-sync.jsonl"
        path2.write_bytes(high + self._encode(self._turn("old2")))
        fg2, sz2 = remote_agent.FileTail.generation(path2)
        prod2 = remote_agent.FileTail(str(path2), fgen=fg2, offset=sz2)
        sent_reqs = []
        fake_link = SimpleNamespace(_send=lambda req: sent_reqs.append(dict(req)))
        fake_backend = SimpleNamespace(links={"n1": fake_link})
        rd2 = remote_backend.RemoteTail(fake_backend, "n1", "sid-2", str(path2), fgen=fg2, offset=sz2)
        rg.update(transcript="remote:n1:" + str(path2), session_id="sid-2", offset=sz2, fgen=fg2)
        rg.pop("checkpoint_reset_id", None)
        rg.pop("pending_batch", None)
        resumed.tails[key], resumed.trackers[key] = rd2, transcript.TurnTracker()
        resumed.save()
        with path2.open("r+b") as fh:
            fh.truncate(len(high))
        for ev in prod2.read():
            rd2.on_event(ev)
        # Attach a completed pre-reset pending_batch output to verify preservation across recovery.
        pre_snap = common.read_json(resumed.store, {})
        pre_snap["groups"][key]["pending_batch"] = {
            "id": "pb-pre-reset", "offset": sz2, "fgen": fg2,
            "transcript": rg["transcript"], "session_id": "sid-2",
            "tracker_state_after": {"version": 1, "kind": "claude", "active": True},
            "outputs": [{"id": "pb-pre-reset:0", "kind": "prepared_post", "state": "pending", "done": False,
                         "chat_id": rg["chat_id"], "text": "completed pre-reset output", "level": levels.RESULT}],
        }
        with patch.object(Path, "read_text", new=fail_once):
            resumed.load_snapshot(pre_snap)
        rg2 = resumed.groups[key]
        real_reconcile = rd2.reconcile_reset
        barrier_fired = []
        applied_epochs = []

        def reconcile_then_newer_reset(*a, **kw):
            res = real_reconcile(*a, **kw)
            if res[0] and not barrier_fired:
                barrier_fired.append(True)
                applied_epochs.append(res[2][0])
                with path2.open("r+b") as fh:
                    fh.truncate(len(header))
                for ev in prod2.read():
                    rd2.on_event(ev)
            return res

        with patch.object(rd2, "reconcile_reset", side_effect=reconcile_then_newer_reset):
            with resumed.lock:
                ok_r, resends_r = resumed._reconcile_persisted_resets_locked(can_flush_pending=True)
            self.assertTrue(ok_r)
            # Recorded synced epoch must equal the exact applied epoch, strictly behind live reset B!
            self.assertEqual(resumed._tail_synced_epoch[key], (id(rd2), applied_epochs[0]))
            self.assertGreater(rd2.reset_epoch, applied_epochs[0])
            # Superseded resend request for epoch A must be dropped when flushing off-lock!
            sent_reqs.clear()
            resumed._flush_pending_tail_resends(resends_r)
            self.assertEqual(sent_reqs, [])
            # Completed pre-reset output preserved with stream_reset=True and tracker_state_after cleared.
            self.assertTrue(rg2["pending_batch"]["stream_reset"])
            self.assertIsNone(rg2["pending_batch"]["tracker_state_after"])
        # Next save() detects live_epoch > synced and converges checkpoint to Reset B (len(header)).
        resumed.save()
        self.assertEqual(rg2["offset"], len(header))
        self.assertEqual(rd2.offset, len(header))
        self.assertEqual(resumed._tail_synced_epoch[key], (id(rd2), rd2.reset_epoch))
        # Valid append-only turn after Reset B + completed pre-reset output both deliver cleanly.
        self.sent.clear()
        resumed.tail()
        self.assertTrue(any("completed pre-reset output" in s["text"] for s in self.sent))
        with path2.open("ab") as fh:
            fh.write(self._encode(self._turn("append_after_b")))
        for ev in prod2.read():
            rd2.on_event(ev)
        self.sent.clear()
        resumed.tail()
        self.assertTrue(any("reply append_after_b" in s["text"] for s in self.sent))

        # 3. Stale read_envelope() invalidation on BOTH RemoteTail and local transcript.Tail:
        env_before = rd2.read_envelope()
        ep_before = env_before["reset_epoch"]
        applied_inv, _, fs_inv = rd2.reconcile_reset(
            len(header), fg2, reset_id="rid-inv",
            expected_epoch=ep_before, expected_reset_id=rd2.fence_state()[4],
            expected_reset_seq=rd2.fence_state()[6],
        )
        self.assertTrue(applied_inv)
        self.assertGreater(fs_inv[0], ep_before)
        self.assertIsNone(rd2._last_read_envelope)
        # Local transcript.Tail compare-and-apply rejects mismatched expected_epoch and bumps on apply.
        loc_path = Path(self.tmp.name) / "local-cas.jsonl"
        loc_path.write_bytes(header + self._encode(self._turn("loc1")))
        lt = transcript.Tail(loc_path, offset=len(header))
        loc_env = lt.read_envelope()
        ok_bad, _, _ = lt.reconcile_reset(len(header), lt.fgen, reset_id="loc-r1", expected_epoch=loc_env["reset_epoch"] + 9)
        self.assertFalse(ok_bad)
        ok_good, _, loc_fs = lt.reconcile_reset(
            len(header), lt.fgen, reset_id="loc-r1",
            expected_epoch=loc_env["reset_epoch"], expected_reset_id=None, expected_reset_seq=0,
        )
        self.assertTrue(ok_good)
        self.assertGreater(loc_fs[0], loc_env["reset_epoch"])
        self.assertEqual(lt.offset, len(header))

    def test_contradictory_success_error_and_delivery_envelopes_default_ambiguous_across_paths(self):
        import cards
        # 1. Contradictory code=0 + data.message_id + nested error.code=230099 via real lark(),
        #    send_card(), send(), Poster, and GroupManager.tail() -> 1 submission, zero fallback,
        #    attempt retained/quarantined, restart zero retransmission, subsequent turn live.
        effects = []

        def contradictory_card_cli(cmd, **kw):
            req = json.loads(kw["input"])
            effects.append((req["msg_type"], req["uuid"]))
            if len(effects) == 1:
                env = {
                    "code": 0,
                    "data": {"message_id": "om_first_effect"},
                    "error": {"type": "api", "code": 230099, "message": "card rejected"},
                }
                return subprocess.CompletedProcess(cmd, 0, json.dumps(env), "")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "code": 0, "data": {"message_id": f"om_ok_{len(effects)}"},
            }), "")

        self.gm.poster.send_card = lambda card, **kw: common.send_card(card, sleep=lambda _: None, **kw)
        self.gm.poster.send = lambda text, **kw: common.send(text, sleep=lambda _: None, **kw)
        L2.GroupManagerTests.write(self, *self._turn("contradictory_envelope"))
        with patch.object(common.subprocess, "run", side_effect=contradictory_card_cli):
            self.gm.tail()
        self.assertEqual(len(effects), 1)
        self.assertEqual(effects[0][0], "interactive")
        g = self.gm.groups["w1/alpha"]
        self.assertEqual(len(g.get("uncertain_outputs") or []), 1)
        self.assertNotIn("pending_batch", g)

        # Restart and replay: zero retransmission of contradictory output; subsequent turn delivers!
        restarted = self._reload_manager()
        restarted.poster.send_card = lambda card, **kw: common.send_card(card, sleep=lambda _: None, **kw)
        restarted.poster.send = lambda text, **kw: common.send(text, sleep=lambda _: None, **kw)
        restarted.tails["w1/alpha"] = transcript.Tail(
            Path(restarted.groups["w1/alpha"]["transcript"]),
            offset=restarted.groups["w1/alpha"]["offset"],
            fgen=restarted.groups["w1/alpha"].get("fgen"),
        )
        restarted.trackers["w1/alpha"] = transcript.TurnTracker()
        restarted.bindings["w1/alpha"] = self.gm.bindings["w1/alpha"]
        with patch.object(common.subprocess, "run", side_effect=contradictory_card_cli):
            restarted.tail()
            self.assertEqual(len(effects), 1)
            L2.GroupManagerTests.write(self, *self._turn("turn_after_contradictory"))
            restarted.tail()
        self.assertEqual(len(effects), 2)
        self.assertEqual(effects[1][0], "interactive")

        # 2. Contradictory envelope on cards.patch() (Poster._record) -> zero fallback new card;
        #    and on common.send() (markdown post) -> zero fallback to plain text, status="uncertain".
        patch_calls = []

        def contradictory_patch_cli(cmd, **kw):
            patch_calls.append(cmd)
            if "PATCH" in cmd:
                env = {
                    "code": 0, "data": {"message_id": "om_patch_eff"},
                    "error": {"type": "api", "code": 230099, "message": "card rejected"},
                }
                return subprocess.CompletedProcess(cmd, 0, json.dumps(env), "")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "code": 0, "data": {"message_id": "om_rec_card_1"},
            }), "")

        with patch.object(common.subprocess, "run", side_effect=contradictory_patch_cli):
            p_patch = levels.Poster(
                lambda t, **kw: common.send(t, sleep=lambda _: None, **kw),
                lambda c, **kw: common.send_card(c, sleep=lambda _: None, **kw),
                cards.patch, owner=L2.OWNER, root=Path(self.tmp.name) / "gl_contradict_patch",
                clock=lambda: self.now[0],
            )
            r1 = p_patch.post("oc_cp", levels.RECORD, "line one", session="alpha", seed="cp1")
            self.assertEqual(r1.status, "delivered")
            r2 = p_patch.post("oc_cp", levels.RECORD, "line two", session="alpha", seed="cp2")
        self.assertEqual(r2.status, "uncertain")
        self.assertEqual(len(patch_calls), 2)  # initial send_card + single PATCH, no replacement card!

        txt_calls = []

        def contradictory_text_cli(cmd, **kw):
            req = json.loads(kw["input"])
            txt_calls.append((req["msg_type"], req["uuid"]))
            env = {
                "code": 230099,
                "data": {"message_id": "om_txt_eff"},
                "msg": "invalid markdown",
            }
            return subprocess.CompletedProcess(cmd, 0, json.dumps(env), "")

        # With OUTBOX space: never downgrades post->text; preserves one uuid and queues durably.
        common.write_json(common.OUTBOX, [])
        with patch.object(common.subprocess, "run", side_effect=contradictory_text_cli):
            rcpt_q = common.send("markdown body", chat_id="oc_1", seed="s_ctx_txt_q", sleep=lambda _: None)
        self.assertEqual(rcpt_q.status, "queued")
        self.assertTrue(rcpt_q.durable)
        self.assertEqual({m for m, _ in txt_calls}, {"post"})
        self.assertEqual(len({u for _, u in txt_calls}), 1)
        # With OUTBOX full: never downgrades post->text and returns uncertain (never rejected!).
        txt_calls.clear()
        common.write_json(common.OUTBOX, [])
        common._outbox_add([
            {"kind": "chat", "target": "oc_full", "mode": "text", "body": "x", "key": f"cfk_{i}", "created": 1}
            for i in range(common.OUTBOX_MAX_ITEMS)
        ])
        with patch.object(common.subprocess, "run", side_effect=contradictory_text_cli):
            rcpt_txt = common.send("markdown body", chat_id="oc_1", seed="s_ctx_txt", sleep=lambda _: None)
        self.assertEqual(rcpt_txt.status, "uncertain")
        self.assertTrue(rcpt_txt.ambiguous)
        self.assertEqual({m for m, _ in txt_calls}, {"post"})
        self.assertEqual(len({u for _, u in txt_calls}), 1)
        common.write_json(common.OUTBOX, [])

        # 3. Cross-stream stdout/stderr contradictions, code mismatches, and contradictory TAT:
        cases = [
            # stdout success + stderr refusal
            subprocess.CompletedProcess(
                ["lark-cli"], 1,
                json.dumps({"code": 0, "data": {"message_id": "om_out_ok"}}),
                json.dumps({"ok": False, "error": {"type": "api", "code": 230099, "message": "card rejected"}}),
            ),
            # truncated stdout JSON + stderr refusal
            subprocess.CompletedProcess(
                ["lark-cli"], 1,
                '{"code":0,"data":{"message_id":"om_trunc',
                json.dumps({"ok": False, "error": {"type": "api", "code": 230099, "message": "card rejected"}}),
            ),
            # top-level 500 vs nested 230099
            subprocess.CompletedProcess(
                ["lark-cli"], 0,
                json.dumps({"code": 500, "error": {"type": "api", "code": 230099, "message": "card rejected"}}),
                "",
            ),
            # ok:true + error
            subprocess.CompletedProcess(
                ["lark-cli"], 0,
                json.dumps({"ok": True, "error": {"type": "api", "code": 230099, "message": "card rejected"}}),
                "",
            ),
            # code:0 + TAT 429 contradiction (must NOT be classified as tat_transient or NoEffectError!)
            subprocess.CompletedProcess(
                ["lark-cli"], 0,
                json.dumps({"code": 0, "data": {"message_id": "om_tat_eff"},
                            "error": {"type": "api", "message": "failed to parse TAT response (HTTP 429)"}}),
                "",
            ),
        ]
        for proc in cases:
            with patch.object(common.subprocess, "run", return_value=proc):
                ok_l, _, err_l = common.lark(["api", "POST", "/open-apis/im/v1/messages"])
            self.assertFalse(ok_l)
            self.assertIsInstance(err_l, common.AmbiguousError)
            self.assertFalse(common.is_definite_no_effect_error(err_l))
            self.assertFalse(common.tat_transient(err_l))

        # Verify send_card does NOT retry on contradictory code:0 + TAT 429 envelope.
        tat_contradict_calls = []
        with patch.object(common.subprocess, "run", side_effect=lambda *a, **kw: tat_contradict_calls.append(1) or cases[-1]):
            mid_tc, err_tc = common.send_card({"elements": []}, chat_id="oc_1", seed="s_tc", sleep=lambda _: None)
        self.assertIsNone(mid_tc)
        self.assertIsInstance(err_tc, common.AmbiguousError)
        self.assertEqual(len(tat_contradict_calls), 1)

        # 4. Positive counterparts preserved: genuine Lark Open API refusal with log_id, clean CLI
        #    refusal, local validation, and clean pre-effect TAT 429 retry with same key.
        valid_api_calls = []

        def valid_refusal_cli(cmd, **kw):
            req = json.loads(kw["input"])
            valid_api_calls.append((req["msg_type"], req["uuid"]))
            if len(valid_api_calls) == 1:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    json.dumps({"code": 230099, "msg": "card rejected", "error": {"log_id": "lg_123"}}),
                    "",
                )
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "code": 0, "data": {"message_id": "om_valid_fallback"},
            }), "")

        with patch.object(common.subprocess, "run", side_effect=valid_refusal_cli):
            p_ok = levels.Poster(
                lambda t, **kw: common.send(t, sleep=lambda _: None, **kw),
                lambda c, **kw: common.send_card(c, sleep=lambda _: None, **kw),
                cards.patch, owner=L2.OWNER, root=Path(self.tmp.name) / "gl_valid_refusal",
                clock=lambda: self.now[0],
            )
            r_ok = p_ok.post("oc_vr", levels.RESULT, "valid refusal body", seed="vr1")
        self.assertEqual(r_ok.status, "delivered")
        self.assertEqual([m for m, _ in valid_api_calls], ["interactive", "post"])

        tat_ok_keys = []

        def clean_tat_cli(cmd, **kw):
            req = json.loads(kw["input"])
            tat_ok_keys.append(req["uuid"])
            if len(tat_ok_keys) == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "failed to parse TAT response (HTTP 429)")
            return subprocess.CompletedProcess(cmd, 0, json.dumps({
                "code": 0, "data": {"message_id": "om_tat_recovered"},
            }), "")

        with patch.object(common.subprocess, "run", side_effect=clean_tat_cli):
            mid_ok, err_ok = common.send_card({"elements": []}, chat_id="oc_1", seed="s_tat_ok", sleep=lambda _: None)
        self.assertEqual(mid_ok, "om_tat_recovered")
        self.assertEqual(err_ok, "")
        self.assertEqual(len(tat_ok_keys), 2)
        self.assertEqual(len(set(tat_ok_keys)), 1)

    def test_in_poll_reset_ledger_failure_retains_drained_completed_superseded_and_unfinished_turns(self):
        # 1. Ordinary completed turn drained after an in-poll Reset B whose ledger write fails:
        #    tail() raises without sending, retains unpublished pending_batch, blocks saves while
        #    unavailable, delivers exactly once on healthy retry, and never duplicates on restart.
        key, path, header, high, fg, producer, reader, group = self._setup_two_reset_stream(publish_first=True)
        ledger = self.gm._reset_ledger_path()
        real_write = common.write_json
        real_read = reader.read_envelope
        pre_fail_groups = self.gm.store.read_bytes()

        def unavailable_ledger(target, payload):
            if target == ledger:
                raise OSError("synthetic_ledger_write_unavailable")
            return real_write(target, payload)

        def reset_and_complete_before_drain(*args, **kwargs):
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in producer.read():
                reader.on_event(ev)
            with path.open("ab") as fh:
                fh.write(self._encode(self._turn("arrived_during_poll")))
            for ev in producer.read():
                reader.on_event(ev)
            return real_read(*args, **kwargs)

        self.sent.clear()
        with patch.object(common, "write_json", side_effect=unavailable_ledger), \
                patch.object(reader, "read_envelope", side_effect=reset_and_complete_before_drain):
            with self.assertRaises(OSError):
                self.gm.tail()
            self.assertEqual(self.sent, [])
            self.assertTrue(self.gm._has_pending_reset_publishes())
            self.assertIsInstance(group.get("pending_batch"), dict)
            self.assertIn(group["pending_batch"]["id"], self.gm._unpublished_batch_ids)
            self.assertEqual(self.gm.store.read_bytes(), pre_fail_groups)
            with self.assertRaises(OSError):
                self.gm.save()
        rid_b = reader.fence_state()[4]
        self.gm.tail()
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply arrived_during_poll" in s["text"]), 1)
        persisted = common.read_json(self.gm.store, {})["groups"][key]
        self.assertEqual(persisted["checkpoint_reset_id"], rid_b)
        self.assertEqual(persisted["offset"], reader.offset)
        self.assertNotIn("pending_batch", persisted)
        # Restart must not duplicate arrived_during_poll and must deliver subsequent turns.
        restarted = self._reload_manager()
        rg = restarted.groups[key]
        rr = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=rg["offset"], fgen=rg["fgen"])
        restarted.tails[key], restarted.trackers[key] = rr, transcript.TurnTracker()
        restarted.bindings[key] = self.gm.bindings[key]
        rp = remote_agent.FileTail(str(path), offset=rr.offset, fgen=rr.fgen)
        for ev in rp.read():
            rr.on_event(ev)
        restarted.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply arrived_during_poll" in s["text"]), 1)
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("healthy_later_turn")))
        for ev in rp.read():
            rr.on_event(ev)
        restarted.tail()
        self.assertTrue(any("reply healthy_later_turn" in s["text"] for s in self.sent))

        # 2. Superseded-read branch: completed turn + trailing unfinished turn drained BEFORE a
        #    concurrent Reset C fires with a failing ledger write -> completed output retained and
        #    delivered once on healthy retry, stale unfinished turn discarded, post-C turn delivers.
        with restarted.lock:
            restarted._bind_tail_observer_locked(key, rg, rr)
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("pre_reset_done") + self._turn("pre_reset_stale")[:2]))
        for ev in rp.read():
            rr.on_event(ev)
        real_read2 = rr.read_envelope

        def drain_then_failing_reset(*args, **kwargs):
            env = real_read2(*args, **kwargs)
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in rp.read():
                rr.on_event(ev)
            return env

        self.sent.clear()
        with patch.object(common, "write_json", side_effect=unavailable_ledger), \
                patch.object(rr, "read_envelope", side_effect=drain_then_failing_reset):
            with self.assertRaises(OSError):
                restarted.tail()
        self.assertEqual(self.sent, [])
        self.assertTrue(restarted._has_pending_reset_publishes())
        self.assertIsInstance(rg.get("pending_batch"), dict)
        self.assertTrue(rg["pending_batch"].get("stream_reset"))
        self.assertIn(rg["pending_batch"]["id"], restarted._unpublished_batch_ids)
        rid_c = rr.fence_state()[4]
        restarted.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply pre_reset_done" in s["text"]), 1)
        self.assertEqual(rg["offset"], len(header))
        self.assertEqual(rg["checkpoint_reset_id"], rid_c)
        with path.open("ab") as fh:
            fh.write(self._encode([self._turn("orphan")[-1]] + self._turn("post_superseded_turn")))
        for ev in rp.read():
            rr.on_event(ev)
        self.sent.clear()
        restarted.tail()
        self.assertFalse(any("reply pre_reset_stale" in s["text"] for s in self.sent))
        self.assertTrue(any("reply post_superseded_turn" in s["text"] for s in self.sent))

        # 3. Unfinished turn drained after Reset D whose ledger write fails -> preserved through
        #    healthy save() and restart so the finishing terminator still publishes the reply!
        real_read3 = rr.read_envelope
        partial_entries = self._turn("unfinished_during_poll")[:2]

        def reset_and_partial_before_drain(*args, **kwargs):
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in rp.read():
                rr.on_event(ev)
            with path.open("ab") as fh:
                fh.write(self._encode(partial_entries))
            for ev in rp.read():
                rr.on_event(ev)
            return real_read3(*args, **kwargs)

        self.sent.clear()
        with patch.object(common, "write_json", side_effect=unavailable_ledger), \
                patch.object(rr, "read_envelope", side_effect=reset_and_partial_before_drain):
            with self.assertRaises(OSError):
                restarted.tail()
        self.assertEqual(self.sent, [])
        self.assertTrue(restarted._has_pending_reset_publishes())
        self.assertIn(key, restarted._unpersisted_tracker_progress)
        rid_d = rr.fence_state()[4]
        partial_end = rr.offset
        # Storage recovers -> standalone save() persists Reset D AND the active tracker_state!
        restarted.save()
        self.assertFalse(restarted._has_pending_reset_publishes())
        self.assertNotIn(key, restarted._unpersisted_tracker_progress)
        persisted_d = common.read_json(restarted.store, {})["groups"][key]
        self.assertEqual(persisted_d["checkpoint_reset_id"], rid_d)
        self.assertEqual(persisted_d["offset"], partial_end)
        self.assertIsInstance(persisted_d.get("tracker_state"), dict)
        # Crash & restart, then append terminator: unfinished_during_poll completes and delivers!
        restarted2 = self._reload_manager()
        rg2 = restarted2.groups[key]
        rr2 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=rg2["offset"], fgen=rg2["fgen"])
        tr2 = transcript.TurnTracker()
        self.assertTrue(restarted2._restore_tracker_state_locked(rg2, tr2, rr2.offset, rr2.fgen))
        restarted2.tails[key], restarted2.trackers[key] = rr2, tr2
        restarted2.bindings[key] = self.gm.bindings[key]
        rp2 = remote_agent.FileTail(str(path), offset=rr2.offset, fgen=rr2.fgen)
        with path.open("ab") as fh:
            fh.write(self._encode([self._turn("unfinished_during_poll")[-1]]))
        for ev in rp2.read():
            rr2.on_event(ev)
        self.sent.clear()
        restarted2.tail()
        self.assertTrue(any("reply unfinished_during_poll" in s["text"] for s in self.sent))

    def test_snapshot_reload_preserves_unpublished_reset_across_previous_writer_and_allows_ordinary_failover(self):
        # 1. Manager 1 durably publishes Reset A (high) and stops before its corrective groups save.
        #    Manager 2 loads that state, attaches a reader, observes a lower Reset B while ledger
        #    writes fail, then runs fenced load_snapshot() without reacquiring _reset_ledger_lock
        #    or file_lock. Reset B must survive load_snapshot() and recover cleanly once healthy!
        key, path, header, high, fg, producer, _, _ = self._setup_two_reset_stream(publish_first=False)
        saved_snapshot = common.read_json(self.gm.store, {})
        resumed = self._reload_manager()
        group = resumed.groups[key]
        reader = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=group["offset"], fgen=group["fgen"])
        resumed.tails[key], resumed.trackers[key] = reader, transcript.TurnTracker()
        resumed.bindings[key] = self.gm.bindings[key]
        with resumed.lock:
            resumed._bind_tail_observer_locked(key, group, reader)
        ledger = resumed._reset_ledger_path()
        real_write = common.write_json

        def unavailable_ledger(target, payload):
            if target == ledger:
                raise OSError("synthetic_ledger_write_unavailable")
            return real_write(target, payload)

        with patch.object(common, "write_json", side_effect=unavailable_ledger):
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in producer.read():
                reader.on_event(ev)
            rid_b = reader.fence_state()[4]
            self.assertTrue(resumed._has_pending_reset_publishes())
            with self.assertRaises(OSError):
                resumed.save()
            # Ensure load_snapshot() never acquires file_lock (safe under Leader.claim() fence_lock).
            with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
                resumed.load_snapshot(saved_snapshot)
            self.assertTrue(resumed._has_pending_reset_publishes())
            self.assertTrue(resumed._reset_ledger_pending)
            self.assertEqual(reader.fence_state()[4], rid_b)
            self.assertEqual(reader.offset, len(header))
            # Also verify reload when snapshot ALREADY holds Reset A's checkpoint_reset_id!
            skey = resumed._stream_reset_key(group["transcript"], group["session_id"])
            rid_a = common.read_json(ledger, {})["streams"][skey]["reset_id"]
            snap_with_a = json.loads(json.dumps(saved_snapshot))
            snap_with_a["groups"][key]["offset"] = len(high)
            snap_with_a["groups"][key]["checkpoint_reset_id"] = rid_a
            with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
                resumed.load_snapshot(snap_with_a)
            self.assertTrue(resumed._has_pending_reset_publishes())
            self.assertEqual(reader.fence_state()[4], rid_b)
            # Still fail-closed while storage remains unavailable.
            with self.assertRaises(OSError):
                resumed.save()

        # Storage recovers -> save() persists Reset B first, reconciles checkpoint + reader to B.
        resumed.save()
        self.assertFalse(resumed._has_pending_reset_publishes())
        self.assertFalse(resumed._reset_ledger_pending)
        self.assertEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_b)
        self.assertEqual(resumed.groups[key]["offset"], len(header))
        self.assertEqual(resumed.groups[key]["checkpoint_reset_id"], rid_b)
        self.assertEqual(reader.offset, len(header))
        newer = header + self._encode(self._turn("after_unpublished_reset"))
        self.assertLess(len(newer), len(high))
        path.write_bytes(newer + b" " * (len(high) - len(newer) + 10) + b"\n")
        for ev in remote_agent.FileTail(str(path), offset=reader.offset, fgen=reader.fgen).read():
            reader.on_event(ev)
        self.sent.clear()
        resumed.tail()
        self.assertTrue(any("reply after_unpublished_reset" in s["text"] for s in self.sent))

        # 2. Ordinary previous-writer failover (NO pending unpublished local reset):
        #    another manager writes Reset X to groups.resets.json, and load_snapshot() cleanly
        #    reconciles this attached reader to Reset X without blocking.
        other_rid = "other-leader-reset-x"
        doc_x = common.read_json(ledger, {})
        doc_x["streams"][skey] = {
            "reset_id": other_rid, "reset_epoch": 5,
            "reset_offset": len(header), "reset_fgen": fg,
            "reset_seq": 1, "writer_instance": "other-node-instance", "at": 999.0,
        }
        common.write_json(ledger, doc_x)
        self.assertFalse(resumed._has_pending_reset_publishes())
        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            resumed.load_snapshot(common.read_json(resumed.store, {}))
        self.assertFalse(resumed._reset_ledger_pending)
        self.assertEqual(resumed.groups[key]["checkpoint_reset_id"], other_rid)
        self.assertEqual(reader.fence_state()[4], other_rid)

    def test_snapshot_reload_preserves_unpublished_batches_queues_distinct_and_drops_session_changes(self):
        # 1. Superseded-read truncation fails ledger publication -> unpublished completed pre-reset
        #    output survives fenced load_snapshot() without acquiring file_lock, never sends before
        #    durable persistence, delivers once on healthy retry with its original output seed,
        #    and leaves subsequent post-reset turns live with zero restart duplication.
        key = "w1/alpha"
        path = Path(self.tmp.name) / "hydrated-unpub-batch.jsonl"
        header = self._encode([{"type": "metadata", "padding": "h" * 300}])
        first_turn = self._encode(self._turn("pre_reset_completed"))
        path.write_bytes(header + first_turn)
        fg, _ = remote_agent.FileTail.generation(path)
        group = self.gm.groups[key]
        group.update(offset=len(header), fgen=fg, transcript="remote:n1:" + str(path))
        self.gm.save()
        saved_snapshot = common.read_json(self.gm.store, {})

        reader = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=len(header), fgen=fg)
        self.gm.tails[key], self.gm.trackers[key] = reader, transcript.TurnTracker()
        producer = remote_agent.FileTail(str(path), offset=len(header), fgen=fg)
        with self.gm.lock:
            self.gm._bind_tail_observer_locked(key, group, reader)
        for ev in producer.read():
            reader.on_event(ev)

        ledger = self.gm._reset_ledger_path()
        real_write = common.write_json
        real_read = reader.read_envelope

        def unavailable_ledger(target, payload):
            if target == ledger:
                raise OSError("synthetic_ledger_write_unavailable")
            return real_write(target, payload)

        def drain_then_truncate(*args, **kwargs):
            env = real_read(*args, **kwargs)
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in producer.read():
                reader.on_event(ev)
            return env

        self.sent.clear()
        with patch.object(common, "write_json", side_effect=unavailable_ledger), \
                patch.object(reader, "read_envelope", side_effect=drain_then_truncate):
            with self.assertRaises(OSError):
                self.gm.tail()

        self.assertEqual(self.sent, [])
        orig_pb = group.get("pending_batch")
        self.assertIsInstance(orig_pb, dict)
        orig_bid = orig_pb["id"]
        orig_oid = orig_pb["outputs"][0]["id"]
        self.assertTrue(orig_pb.get("stream_reset"))
        self.assertIn(orig_bid, self.gm._unpublished_batch_ids)
        rid_after_trunc = reader.fence_state()[4]

        with patch.object(common, "write_json", side_effect=unavailable_ledger):
            with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
                self.gm.load_snapshot(saved_snapshot)
            reattached = self.gm.groups[key].get("pending_batch")
            self.assertIsInstance(reattached, dict)
            self.assertEqual(reattached["id"], orig_bid)
            self.assertEqual(reattached["outputs"][0]["id"], orig_oid)
            self.assertIn(orig_bid, self.gm._unpublished_batch_ids)
            with self.assertRaises(OSError):
                self.gm.save()
            with self.assertRaises(OSError):
                self.gm.tail()
            self.assertEqual(self.sent, [])

        # Storage recovers -> durable save() + tail() delivers completed turn once, zero restart dup.
        self.gm.save()
        persisted_with_pb = common.read_json(self.gm.store, {})["groups"][key]
        self.assertEqual(persisted_with_pb["pending_batch"]["id"], orig_bid)
        self.assertEqual(persisted_with_pb["checkpoint_reset_id"], rid_after_trunc)
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply pre_reset_completed" in s["text"]), 1)
        self.assertEqual(self.gm.groups[key]["offset"], len(header))
        self.assertEqual(self.gm.groups[key]["checkpoint_reset_id"], rid_after_trunc)
        self.assertNotIn("pending_batch", self.gm.groups[key])

        restarted = self._reload_manager()
        rg = restarted.groups[key]
        rr = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=rg["offset"], fgen=rg["fgen"])
        restarted.tails[key], restarted.trackers[key] = rr, transcript.TurnTracker()
        restarted.bindings[key] = self.gm.bindings[key]
        rp = remote_agent.FileTail(str(path), offset=rr.offset, fgen=rr.fgen)
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("post_hydration_turn")))
        for ev in rp.read():
            rr.on_event(ev)
        self.sent.clear()
        restarted.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply pre_reset_completed" in s["text"]), 0)
        self.assertEqual(sum(1 for s in self.sent if "reply post_hydration_turn" in s["text"]), 1)

        # 2. Snapshot already carrying a post-reset pending_batch (B_snap) while local manager holds
        #    a genuinely distinct superseded pre-reset unpublished batch (B_local, stream_reset=True
        #    from an earlier truncated reset_id) -> both preserved in ordered queue, both persisted to
        #    groups.json BEFORE any external Poster send, both delivered in order, and committing
        #    B_local never rewinds checkpoint offset behind B_snap.
        snap_base = common.read_json(restarted.store, {})
        g_cur = restarted.groups[key]
        b_snap = {
            "id": "bsnap000001",
            "start_offset": g_cur["offset"],
            "offset": g_cur["offset"] + 120,
            "fgen": g_cur["fgen"],
            "reset_id": g_cur.get("checkpoint_reset_id"),
            "entry_count": 3,
            "transcript": g_cur["transcript"],
            "session_id": g_cur["session_id"],
            "tracker_state_after": None,
            "outputs": [{
                "id": "bsnap000001:0",
                "kind": "prepared_post",
                "state": "pending",
                "done": False,
                "chat_id": g_cur["chat_id"],
                "text": "reply from_snapshot_batch",
                "level": levels.RESULT,
                "source_end": g_cur["offset"] + 120,
            }],
        }
        b_local = {
            "id": "blocal00002",
            "start_offset": len(header),
            "offset": len(header) + 40,
            "fgen": g_cur["fgen"],
            "reset_id": "pre-truncation-rid",
            "stream_reset": True,
            "entry_count": 3,
            "transcript": g_cur["transcript"],
            "session_id": g_cur["session_id"],
            "tracker_state_after": None,
            "outputs": [{
                "id": "blocal00002:0",
                "kind": "prepared_post",
                "state": "pending",
                "done": False,
                "chat_id": g_cur["chat_id"],
                "text": "reply from_local_unpublished",
                "level": levels.RESULT,
                "source_end": len(header) + 40,
            }],
        }
        g_cur["pending_batch"] = json.loads(json.dumps(b_local))
        restarted._unpublished_batch_ids.add("blocal00002")
        snap_with_both = json.loads(json.dumps(snap_base))
        snap_with_both["groups"][key]["pending_batch"] = json.loads(json.dumps(b_snap))

        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            restarted.load_snapshot(snap_with_both)
        hq = restarted.groups[key]
        self.assertEqual(hq["pending_batch"]["id"], "bsnap000001")
        self.assertEqual([b["id"] for b in hq.get("pending_batches_extra") or ()], ["blocal00002"])
        self.assertIn("blocal00002", restarted._unpublished_batch_ids)

        disk_seen_at_first_send = []
        orig_poster_send = restarted.poster.send

        def inspect_before_send(text, **kw):
            if not disk_seen_at_first_send:
                disk_g = common.read_json(restarted.store, {})["groups"][key]
                disk_seen_at_first_send.append((
                    (disk_g.get("pending_batch") or {}).get("id"),
                    [b.get("id") for b in (disk_g.get("pending_batches_extra") or ())],
                ))
            return orig_poster_send(text, **kw)

        self.sent.clear()
        with patch.object(restarted.poster, "send", side_effect=inspect_before_send):
            restarted.tail()
        self.assertEqual(disk_seen_at_first_send, [("bsnap000001", ["blocal00002"])])
        delivered_texts = [s["text"] for s in self.sent]
        self.assertEqual(len(delivered_texts), 2)
        self.assertIn("reply from_snapshot_batch", delivered_texts[0])
        self.assertIn("reply from_local_unpublished", delivered_texts[1])
        self.assertNotIn("pending_batch", restarted.groups[key])
        self.assertNotIn("pending_batches_extra", restarted.groups[key])
        self.assertGreaterEqual(restarted.groups[key]["offset"], b_snap["offset"])

        # 3. Identical batch ID deduplicates cleanly preserving snapshot state, while verified
        #    session change drops old-stream unpublished batch & pending reset.
        g3 = restarted.groups[key]
        dup_batch = json.loads(json.dumps(b_local))
        dup_batch["id"] = "bdup0000003"
        g3["pending_batch"] = json.loads(json.dumps(dup_batch))
        restarted._unpublished_batch_ids.add("bdup0000003")
        snap_dup = common.read_json(restarted.store, {})
        snap_dup_batch = json.loads(json.dumps(dup_batch))
        snap_dup_batch["outputs"][0]["done"] = True
        snap_dup_batch["outputs"][0]["state"] = "done"
        snap_dup["groups"][key]["pending_batch"] = snap_dup_batch
        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            restarted.load_snapshot(snap_dup)
        self.assertEqual(restarted.groups[key]["pending_batch"]["id"], "bdup0000003")
        self.assertTrue(restarted.groups[key]["pending_batch"]["outputs"][0]["done"])
        self.assertNotIn("pending_batches_extra", restarted.groups[key])
        self.assertNotIn("bdup0000003", restarted._unpublished_batch_ids)

        restarted.groups[key]["pending_batch"] = json.loads(json.dumps(b_local))
        restarted._unpublished_batch_ids.add("blocal00002")
        old_skey = restarted._stream_reset_key(g3["transcript"], g3["session_id"])
        restarted._note_pending_reset_publish(old_skey, "stale-old-session-rid", 1, len(header), fg, reset_seq=9)
        snap_new_sid = common.read_json(restarted.store, {})
        snap_new_sid["groups"][key].pop("pending_batch", None)
        snap_new_sid["groups"][key]["session_id"] = "sid-replaced"
        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            restarted.load_snapshot(snap_new_sid)
        self.assertNotIn("pending_batch", restarted.groups[key])
        self.assertNotIn("pending_batches_extra", restarted.groups[key])
        self.assertFalse(restarted._has_pending_reset_publishes())

    def test_causal_predecessor_ledger_cas_discards_stale_pending_reset_and_preserves_completed_outputs(self):
        # 1. Manager 1 observes Reset B (mid) while ledger writes fail, loses leadership, Manager 2
        #    durably publishes newer lower Reset C (header) to ledger + snapshot, and Manager 1
        #    re-promotes via fenced load_snapshot(snapshot_c) + save(). Stale Reset B must be
        #    discarded instead of overwriting Reset C, reader must reconcile to C (header), and a
        #    subsequent post-C turn ending below mid must deliver cleanly.
        key = "w1/alpha"
        path = Path(self.tmp.name) / "causal-reset-cas.jsonl"
        header = self._encode([{"type": "metadata", "padding": "h" * 300}])
        mid = header + self._encode([{"type": "metadata", "padding": "m" * 1200}])
        high = mid + self._encode([{"type": "metadata", "padding": "z" * 1200}])
        path.write_bytes(high)
        fg, _ = remote_agent.FileTail.generation(path)

        group = self.gm.groups[key]
        group.update(offset=len(high), fgen=fg, transcript="remote:n1:" + str(path))
        self.gm.save()
        skey = self.gm._stream_reset_key(group["transcript"], group["session_id"])
        ledger = self.gm._reset_ledger_path()

        reader1 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=len(high), fgen=fg)
        self.gm.tails[key], self.gm.trackers[key] = reader1, transcript.TurnTracker()
        prod1 = remote_agent.FileTail(str(path), offset=len(high), fgen=fg)
        with self.gm.lock:
            self.gm._bind_tail_observer_locked(key, group, reader1)

        real_write = common.write_json

        def fail_ledger_only(target, payload):
            if target == ledger:
                raise OSError("synthetic_ledger_write_unavailable")
            return real_write(target, payload)

        with patch.object(common, "write_json", side_effect=fail_ledger_only):
            with path.open("r+b") as fh:
                fh.truncate(len(mid))
            for ev in prod1.read():
                reader1.on_event(ev)
            self.assertTrue(self.gm._has_pending_reset_publishes())
        rid_b = reader1.fence_state()[4]
        self.assertEqual(reader1.offset, len(mid))

        # Manager 2 takes over, observes lower Reset C (header), and commits both ledger + groups.json.
        mgr2 = self._reload_manager()
        g2 = mgr2.groups[key]
        reader2 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=len(mid), fgen=fg)
        mgr2.tails[key], mgr2.trackers[key] = reader2, transcript.TurnTracker()
        mgr2.bindings[key] = self.gm.bindings[key]
        prod2 = remote_agent.FileTail(str(path), offset=len(mid), fgen=fg)
        with mgr2.lock:
            mgr2._bind_tail_observer_locked(key, g2, reader2)
        with path.open("r+b") as fh:
            fh.truncate(len(header))
        for ev in prod2.read():
            reader2.on_event(ev)
        rid_c = reader2.fence_state()[4]
        mgr2.save()
        snapshot_c = common.read_json(mgr2.store, {})
        self.assertEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_c)
        self.assertEqual(snapshot_c["groups"][key]["offset"], len(header))

        # Manager 1 regains leadership and reloads snapshot_c without acquiring file_lock.
        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snapshot_c)
        self.gm.save()
        self.assertFalse(self.gm._has_pending_reset_publishes())
        self.assertEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_c)
        self.assertNotEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_b)
        self.assertEqual(self.gm.groups[key]["offset"], len(header))
        self.assertEqual(self.gm.groups[key]["checkpoint_reset_id"], rid_c)
        self.assertEqual(reader1.offset, len(header))
        self.assertEqual(reader1.fence_state()[4], rid_c)

        post_c = header + self._encode(self._turn("after_authoritative_c"))
        self.assertLess(len(post_c), len(mid))
        path.write_bytes(post_c)
        for ev in remote_agent.FileTail(str(path), offset=reader1.offset, fgen=reader1.fgen).read():
            reader1.on_event(ev)
        self.sent.clear()
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply after_authoritative_c" in s["text"]), 1)

        # 2. Composed scenario: Manager 1 holds BOTH stale unpublished Reset D (mid) AND an
        #    unpublished completed pre-reset output; Manager 2 writes newer Reset E (header);
        #    ledger is ALSO unreadable during load_snapshot(), then recovers before save().
        #    Stale Reset D must be discarded while completed output survives and delivers once!
        path.write_bytes(high)
        self.gm.groups[key]["offset"] = len(high)
        self.gm.save()
        prod_d = remote_agent.FileTail(str(path), offset=len(high), fgen=fg)
        reader1.offset = len(high)
        with patch.object(common, "write_json", side_effect=fail_ledger_only):
            with path.open("r+b") as fh:
                fh.truncate(len(mid))
            for ev in prod_d.read():
                reader1.on_event(ev)
        rid_d = reader1.fence_state()[4]
        self.assertTrue(self.gm._has_pending_reset_publishes())
        pre_done_batch = {
            "id": "bcomp000004",
            "start_offset": len(mid),
            "offset": len(high),
            "fgen": fg,
            "reset_id": rid_c,
            "entry_count": 3,
            "transcript": self.gm.groups[key]["transcript"],
            "session_id": self.gm.groups[key]["session_id"],
            "tracker_state_after": None,
            "stream_reset": True,
            "outputs": [{
                "id": "bcomp000004:0",
                "kind": "prepared_post",
                "state": "pending",
                "done": False,
                "chat_id": self.gm.groups[key]["chat_id"],
                "text": "reply completed_before_superseded_reset",
                "level": levels.RESULT,
            }],
        }
        self.gm.groups[key]["pending_batch"] = pre_done_batch
        self.gm._unpublished_batch_ids.add("bcomp000004")

        # Manager 2 publishes Reset E (header).
        mgr3 = self._reload_manager()
        g3 = mgr3.groups[key]
        reader3 = remote_backend.RemoteTail(None, "n1", "sid-1", str(path), offset=len(mid), fgen=fg)
        mgr3.tails[key], mgr3.trackers[key] = reader3, transcript.TurnTracker()
        mgr3.bindings[key] = self.gm.bindings[key]
        prod3 = remote_agent.FileTail(str(path), offset=len(mid), fgen=fg)
        with mgr3.lock:
            mgr3._bind_tail_observer_locked(key, g3, reader3)
        with path.open("r+b") as fh:
            fh.truncate(len(header))
        for ev in prod3.read():
            reader3.on_event(ev)
        rid_e = reader3.fence_state()[4]
        mgr3.save()
        snapshot_e = common.read_json(mgr3.store, {})
        self.assertEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_e)

        # Ledger temporarily unreadable during fenced load_snapshot(), then recovers before save().
        orig_read_text = Path.read_text

        def unreadable_ledger_text(p, *args, **kwargs):
            if p == ledger:
                raise OSError("synthetic_ledger_read_unavailable")
            return orig_read_text(p, *args, **kwargs)

        with patch.object(Path, "read_text", unreadable_ledger_text), \
                patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snapshot_e)
        self.assertTrue(self.gm._reset_ledger_pending)
        self.assertTrue(self.gm._has_pending_reset_publishes())
        self.assertEqual(self.gm.groups[key]["pending_batch"]["id"], "bcomp000004")

        # Ledger recovers -> save() discards stale Reset D, reconciles reader to E, persists bcomp000004!
        self.gm.save()
        self.assertFalse(self.gm._has_pending_reset_publishes())
        self.assertFalse(self.gm._reset_ledger_pending)
        self.assertEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_e)
        self.assertNotEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_d)
        self.assertEqual(reader1.offset, len(header))
        self.assertEqual(reader1.fence_state()[4], rid_e)
        self.assertEqual(common.read_json(self.gm.store, {})["groups"][key]["pending_batch"]["id"], "bcomp000004")

        post_e = header + self._encode(self._turn("after_composed_e"))
        self.assertLess(len(post_e), len(mid))
        path.write_bytes(post_e)
        for ev in remote_agent.FileTail(str(path), offset=reader1.offset, fgen=reader1.fgen).read():
            reader1.on_event(ev)
        self.sent.clear()
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply completed_before_superseded_reset" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply after_composed_e" in s["text"]), 1)
        self.assertEqual(self.gm.groups[key]["checkpoint_reset_id"], rid_e)
        self.assertNotIn("pending_batch", self.gm.groups[key])

        # 3. Unknown predecessor fail-closed: manager boots while ledger is unreadable, observes
        #    local reset with unknown predecessor, then ledger recovers with another writer's record
        #    -> refuses to overwrite other writer and blocks dependent save().
        with patch.object(Path, "read_text", unreadable_ledger_text):
            unknown_gm = self._reload_manager()
        self.assertTrue(unknown_gm._reset_ledger_pending)
        unknown_gm._note_pending_reset_publish(skey, "local-unknown-pred-rid", 1, len(mid), fg, reset_seq=1)
        pend_u = unknown_gm._get_pending_reset_publish(skey)
        self.assertFalse(pend_u["predecessor_known"])
        with self.assertRaises(OSError) as cm_u:
            unknown_gm.save()
        self.assertIn("reset_predecessor_unknown", str(cm_u.exception))
        self.assertEqual(common.read_json(ledger, {})["streams"][skey]["reset_id"], rid_e)

    def _attach_real_remote_reader(self, manager, key, path):
        group = manager.groups[key]
        reader = remote_backend.RemoteTail(
            None, "n1", "sid-1", str(path), offset=group["offset"], fgen=group["fgen"],
        )
        manager.tails[key], manager.trackers[key] = reader, transcript.TurnTracker()
        manager.bindings[key] = self.gm.bindings[key]
        producer = remote_agent.FileTail(str(path), fgen=reader.fgen, offset=reader.offset)
        return reader, producer

    def test_hydrated_batch_source_reconciliation_prevents_duplicate_sends_across_leaders_and_overlap(self):
        # 1. Exact re-promotion equality boundary (snapshot committed offset == old unpublished batch end)
        #    and ahead boundary (snapshot committed past old batch): successor delivers shared_turn once;
        #    re-promoted old leader retires covered local batch BEFORE any send, delivers later turn once,
        #    and produces zero duplicates across restart.
        key, path, header, high, fg, producer, reader, group = self._setup_two_reset_stream()
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("shared_turn")))
        for ev in producer.read():
            reader.on_event(ev)
        real_write = common.write_json

        def fail_group_write(target, payload):
            if target == self.gm.store:
                raise OSError("synthetic_groups_write_unavailable")
            return real_write(target, payload)

        self.sent.clear()
        with patch.object(common, "write_json", side_effect=fail_group_write):
            with self.assertRaises(OSError):
                self.gm.tail()
        old_batch = group["pending_batch"]
        old_id = old_batch["id"]
        self.assertIn(old_id, self.gm._unpublished_batch_ids)
        self.assertEqual(self.sent, [])
        self.gm.set_leader_check(lambda: False)

        other = self._reload_manager()
        other_reader, other_producer = self._attach_real_remote_reader(other, key, path)
        for ev in other_producer.read():
            other_reader.on_event(ev)
        other.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply shared_turn" in s["text"]), 1)
        snap_eq = common.read_json(other.store, {})
        self.assertNotIn("pending_batch", snap_eq["groups"][key])
        self.assertEqual(snap_eq["groups"][key]["offset"], old_batch["offset"])
        other.set_leader_check(lambda: False)

        self.gm.set_leader_check(lambda: True)
        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snap_eq)
        self.assertNotIn("pending_batch", self.gm.groups[key])
        self.assertNotIn(old_id, self.gm._unpublished_batch_ids)
        self.gm.tail()
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("later_liveness")))
        for ev in producer.read():
            reader.on_event(ev)
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply shared_turn" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply later_liveness" in s["text"]), 1)

        restarted = self._reload_manager()
        rr, rp = self._attach_real_remote_reader(restarted, key, path)
        for ev in rp.read():
            rr.on_event(ev)
        restarted.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply shared_turn" in s["text"]), 1)

        # 2. Snapshot strictly ahead (committed two turns while old leader held unpublished batch for
        #    only turn 1): old leader retires local batch AND aligns its attached reader past turn 2.
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("ahead_one")))
        for ev in producer.read():
            reader.on_event(ev)
        self.sent.clear()
        with patch.object(common, "write_json", side_effect=fail_group_write):
            with self.assertRaises(OSError):
                self.gm.tail()
        self.assertEqual(self.sent, [])
        self.gm.set_leader_check(lambda: False)

        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("ahead_two")))
        # Also enqueue ahead_two into old reader to prove hydration trims stale queued events.
        for ev in producer.read():
            reader.on_event(ev)
        other2 = self._reload_manager()
        o2_reader, o2_prod = self._attach_real_remote_reader(other2, key, path)
        for ev in o2_prod.read():
            o2_reader.on_event(ev)
        other2.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply ahead_one" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply ahead_two" in s["text"]), 1)
        snap_ahead = common.read_json(other2.store, {})
        other2.set_leader_check(lambda: False)

        self.gm.set_leader_check(lambda: True)
        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snap_ahead)
        self.assertNotIn("pending_batch", self.gm.groups[key])
        self.assertEqual(reader.offset, snap_ahead["groups"][key]["offset"])
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply ahead_one" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply ahead_two" in s["text"]), 1)

        # 3. Changed poll segmentation with overlapping pending batches AND identical reply text at
        #    two distinct source positions:
        #    - Manager A drains [T1("same_reply") @ E1, T2("same_reply") @ E2] (groups write fails).
        #    - Manager B drains ONLY [T1("same_reply") @ E1] and persists its pending_batch (send fails).
        #    - Manager A hydrates Manager B's snapshot: B_snap stays at head, trimmed B_local retains
        #      ONLY T2 @ E2 (same text NOT falsely deduplicated!), both persist before first Poster send,
        #      and total deliveries of "reply same_reply" equal exactly 2 (once per source position).
        base_off = self.gm.groups[key]["offset"]
        t1_bytes = self._encode(self._turn("same_reply"))
        t2_bytes = self._encode(self._turn("same_reply"))
        with path.open("ab") as fh:
            fh.write(t1_bytes)
        e1 = path.stat().st_size
        # Manager B reads ONLY [base_off, e1] and persists pending_batch before send failure.
        mgr_b = self._reload_manager()
        b_reader, b_prod = self._attach_real_remote_reader(mgr_b, key, path)
        for ev in b_prod.read():
            b_reader.on_event(ev)
        mgr_b.poster.send = lambda *a, **kw: common.SendReceipt([], status="rejected", reason="TAT response (HTTP 429)")
        mgr_b.tail()
        snap_b_pending = common.read_json(mgr_b.store, {})
        b_snap_pb = snap_b_pending["groups"][key]["pending_batch"]
        self.assertEqual(b_snap_pb["offset"], e1)
        self.assertEqual(len(b_snap_pb["outputs"]), 1)
        self.assertEqual(b_snap_pb["outputs"][0]["source_end"], e1)

        # Now T2 (identical reply text at distinct source position e2) is appended before Manager A reads.
        with path.open("ab") as fh:
            fh.write(t2_bytes)
        e2 = path.stat().st_size
        for ev in producer.read():
            reader.on_event(ev)
        self.sent.clear()
        with patch.object(common, "write_json", side_effect=fail_group_write):
            with self.assertRaises(OSError):
                self.gm.tail()
        self.assertEqual(self.sent, [])
        a_local_pb = self.gm.groups[key]["pending_batch"]
        self.assertEqual(len(a_local_pb["outputs"]), 2)
        self.assertEqual(a_local_pb["outputs"][0]["source_end"], e1)
        self.assertEqual(a_local_pb["outputs"][1]["source_end"], e2)
        self.assertNotEqual(a_local_pb["id"], b_snap_pb["id"])

        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snap_b_pending)
        g_m = self.gm.groups[key]
        self.assertEqual(g_m["pending_batch"]["id"], b_snap_pb["id"])
        extra = g_m.get("pending_batches_extra") or []
        self.assertEqual(len(extra), 1)
        self.assertEqual(extra[0]["id"], a_local_pb["id"])
        self.assertEqual(len(extra[0]["outputs"]), 1)
        self.assertEqual(extra[0]["outputs"][0]["source_end"], e2)
        self.assertEqual(extra[0]["start_offset"], e1)

        disk_at_first_send = []
        orig_send = self.gm.poster.send

        def capture_disk_on_send(text, **kw):
            if not disk_at_first_send:
                dg = common.read_json(self.gm.store, {})["groups"][key]
                disk_at_first_send.append((
                    (dg.get("pending_batch") or {}).get("id"),
                    [(b.get("id"), [it.get("source_end") for it in (b.get("outputs") or ())])
                     for b in (dg.get("pending_batches_extra") or ())],
                ))
            return orig_send(text, **kw)

        with patch.object(self.gm.poster, "send", side_effect=capture_disk_on_send):
            self.gm.tail()
        self.assertEqual(disk_at_first_send, [(b_snap_pb["id"], [(a_local_pb["id"], [e2])])])
        self.assertEqual(sum(1 for s in self.sent if "reply same_reply" in s["text"]), 2)
        self.assertEqual(self.gm.groups[key]["offset"], e2)
        self.assertNotIn("pending_batch", self.gm.groups[key])
        self.assertNotIn("pending_batches_extra", self.gm.groups[key])

        # 4. Reverse overlap: snapshot pending_batch already owns [T3 @ E3 (done=True), T4 @ E4 (pending)],
        #    while local unpublished batch owns [T3 @ E3] -> local batch retired completely, snapshot
        #    done disposition preserved, T3 NOT resent, T4 delivered once.
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("rev_t3")))
        e3 = path.stat().st_size
        for ev in producer.read():
            reader.on_event(ev)
        self.sent.clear()
        with patch.object(common, "write_json", side_effect=fail_group_write):
            with self.assertRaises(OSError):
                self.gm.tail()
        self.assertEqual(self.sent, [])
        rev_local_id = self.gm.groups[key]["pending_batch"]["id"]

        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("rev_t4")))
        e4 = path.stat().st_size
        mgr_r = self._reload_manager()
        r_reader, r_prod = self._attach_real_remote_reader(mgr_r, key, path)
        for ev in r_prod.read():
            r_reader.on_event(ev)
        mgr_r.poster.send = lambda *a, **kw: common.SendReceipt([], status="rejected", reason="TAT response (HTTP 429)")
        mgr_r.tail()
        snap_rev = common.read_json(mgr_r.store, {})
        snap_rev_pb = snap_rev["groups"][key]["pending_batch"]
        self.assertEqual(len(snap_rev_pb["outputs"]), 2)
        snap_rev_pb["outputs"][0]["done"] = True
        snap_rev_pb["outputs"][0]["state"] = "done"

        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snap_rev)
        self.assertEqual(self.gm.groups[key]["pending_batch"]["id"], snap_rev_pb["id"])
        self.assertNotIn("pending_batches_extra", self.gm.groups[key])
        self.assertNotIn(rev_local_id, self.gm._unpublished_batch_ids)
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply rev_t3" in s["text"]), 0)
        self.assertEqual(sum(1 for s in self.sent if "reply rev_t4" in s["text"]), 1)
        self.assertEqual(self.gm.groups[key]["offset"], e4)

    def test_same_reset_hydrated_batch_revalidates_epoch_restores_tracker_and_trims_replay(self):
        # 1. Exact same-reset recovery + split replay + trailing unfinished turn + restart:
        #    in-poll Reset B (ledger write fails) drains completed done_in_b + unfinished_in_b[:2]
        #    into post-B batch; fenced load_snapshot(snapshot_A) + healthy save() bumps reader epoch
        #    while keeping reset_id B -> batch epoch revalidates, tracker_batch_applied clears so
        #    tracker_state_after restores on commit, commit_advance_checkpoint trims replay queue,
        #    and done_in_b / unfinished_in_b / later_after_b each deliver exactly once.
        key, path, header, high, fg, producer, reader, group = self._setup_two_reset_stream()
        snapshot = common.read_json(self.gm.store, {})
        ledger = self.gm._reset_ledger_path()
        real_write, real_read = common.write_json, reader.read_envelope

        def fail_ledger(target, payload):
            if target == ledger:
                raise OSError("synthetic_ledger_write_unavailable")
            return real_write(target, payload)

        def reset_and_read(*args, **kwargs):
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in producer.read():
                reader.on_event(ev)
            with path.open("ab") as fh:
                fh.write(self._encode(self._turn("done_in_b") + self._turn("unfinished_in_b")[:2]))
            for ev in producer.read():
                reader.on_event(ev)
            return real_read(*args, **kwargs)

        self.sent.clear()
        with patch.object(common, "write_json", side_effect=fail_ledger), \
                patch.object(reader, "read_envelope", side_effect=reset_and_read):
            with self.assertRaises(OSError):
                self.gm.tail()
        batch = group["pending_batch"]
        self.assertTrue(batch["tracker_state_after"]["active"])
        self.assertFalse(batch.get("stream_reset", False))
        self.assertEqual(self.sent, [])

        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snapshot)
        orig_ep = reader.reset_epoch
        orig_rid = reader.fence_state()[4]
        self.gm.save()
        rec_ep = reader.reset_epoch
        self.assertEqual(reader.fence_state()[4], orig_rid)
        self.assertGreater(rec_ep, orig_ep)
        self.assertEqual(self.gm._batch_tail_epoch.get(key), (batch["id"], id(reader), rec_ep))
        self.assertIsNone(self.gm._tracker_batch_applied.get(key))

        # Service real FileTail replay from the reconciled reader cursor.
        replay = remote_agent.FileTail(str(path), fgen=reader.fgen, offset=reader.offset)
        for ev in replay.read():
            reader.on_event(ev)
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply done_in_b" in s["text"]), 1)
        self.assertEqual(self.gm.groups[key]["offset"], batch["offset"])
        self.assertTrue(self.gm.trackers[key].active)

        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("unfinished_in_b")[-1:] + self._turn("later_after_b")))
        for ev in replay.read():
            reader.on_event(ev)
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply done_in_b" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply unfinished_in_b" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply later_after_b" in s["text"]), 1)

        restarted = self._reload_manager()
        rr, rp = self._attach_real_remote_reader(restarted, key, path)
        for ev in rp.read():
            rr.on_event(ev)
        restarted.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply done_in_b" in s["text"]), 1)

        # 2. Coalesced replay variant: replay event crosses the batch boundary with old + new entries
        #    in a single chunk -> commit_advance_checkpoint trims exact prefix and delivers new turns once.
        snap_before_coal = common.read_json(self.gm.store, {})
        real_read_c = reader.read_envelope

        def reset_and_read_coal(*args, **kwargs):
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in producer.read():
                reader.on_event(ev)
            with path.open("ab") as fh:
                fh.write(self._encode(self._turn("done_coal") + self._turn("unfin_coal")[:2]))
            for ev in producer.read():
                reader.on_event(ev)
            return real_read_c(*args, **kwargs)

        self.sent.clear()
        with patch.object(common, "write_json", side_effect=fail_ledger), \
                patch.object(reader, "read_envelope", side_effect=reset_and_read_coal):
            with self.assertRaises(OSError):
                self.gm.tail()
        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snap_before_coal)
        self.gm.save()
        # Append terminator + new turn BEFORE replay reads from reader.offset so replay is coalesced!
        with path.open("ab") as fh:
            fh.write(self._encode(self._turn("unfin_coal")[-1:] + self._turn("after_coal")))
        coal_replay = remote_agent.FileTail(str(path), fgen=reader.fgen, offset=reader.offset)
        for ev in coal_replay.read():
            reader.on_event(ev)
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply done_coal" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply unfin_coal" in s["text"]), 1)
        self.assertEqual(sum(1 for s in self.sent if "reply after_coal" in s["text"]), 1)

        # 3. Genuinely newer Reset C arriving AFTER same-reset revalidation but BEFORE commit must
        #    still mark the retained post-B batch stream_reset=True, deliver its completed output
        #    without advancing checkpoint over Reset C or restoring stale unfinished tracker state,
        #    and deliver subsequent post-C turns cleanly.
        snap_before_c = common.read_json(self.gm.store, {})
        real_read_d = reader.read_envelope

        def reset_and_read_d(*args, **kwargs):
            with path.open("r+b") as fh:
                fh.truncate(len(header))
            for ev in producer.read():
                reader.on_event(ev)
            with path.open("ab") as fh:
                fh.write(self._encode(self._turn("done_before_c") + self._turn("stale_before_c")[:2]))
            for ev in producer.read():
                reader.on_event(ev)
            return real_read_d(*args, **kwargs)

        self.sent.clear()
        with patch.object(common, "write_json", side_effect=fail_ledger), \
                patch.object(reader, "read_envelope", side_effect=reset_and_read_d):
            with self.assertRaises(OSError):
                self.gm.tail()
        with patch.object(common, "file_lock", side_effect=AssertionError("file_lock forbidden in load_snapshot")):
            self.gm.load_snapshot(snap_before_c)
        self.gm.save()
        # Fire genuinely newer Reset C before batch commits!
        prod_c = remote_agent.FileTail(str(path), fgen=reader.fgen, offset=path.stat().st_size)
        with path.open("r+b") as fh:
            fh.truncate(len(header))
        for ev in prod_c.read():
            reader.on_event(ev)
        rid_c = reader.fence_state()[4]
        self.gm.tail()
        self.assertEqual(sum(1 for s in self.sent if "reply done_before_c" in s["text"]), 1)
        self.assertEqual(self.gm.groups[key]["offset"], len(header))
        self.assertEqual(self.gm.groups[key]["checkpoint_reset_id"], rid_c)
        self.assertNotIn("tracker_state", self.gm.groups[key])
        with path.open("ab") as fh:
            fh.write(self._encode([self._turn("orphan")[-1]] + self._turn("fresh_post_c")))
        for ev in prod_c.read():
            reader.on_event(ev)
        self.sent.clear()
        self.gm.tail()
        self.assertFalse(any("reply stale_before_c" in s["text"] for s in self.sent))
        self.assertEqual(sum(1 for s in self.sent if "reply fresh_post_c" in s["text"]), 1)


if __name__ == "__main__":
    unittest.main()
