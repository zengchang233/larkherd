"""Security tests for test-injection startup gating, unified 4-tuple frontdesk process records,
session/worker identity boundaries, notify --file descriptor safety, and CLI caller checks."""
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: E402,F401
sys.path.insert(0, str(HERE.parent / "router"))

import ask  # noqa: E402
import bridge  # noqa: E402
import common  # noqa: E402
import fetch_file  # noqa: E402
import identity  # noqa: E402
import inject  # noqa: E402
import notify  # noqa: E402
import server_frontdesk_exec as fdexec  # noqa: E402
import spawn_session  # noqa: E402
import spawn_worker  # noqa: E402
import workdoc  # noqa: E402


class TestInjectionSwitchTests(unittest.TestCase):
    def test_production_default_never_polls_inject_and_enabled_dedups_via_accept(self):
        with tempfile.TemporaryDirectory() as d, patch.object(inject, "INJECT_DIR", Path(d)), \
                patch.object(inject, "ENABLED", Path(d) / "enabled.json"):
            ev1 = {"chat_id": "oc_1", "chat_type": "group", "message_id": "om_inj_1", "message_type": "text"}
            (Path(d) / "enabled.json").write_text(json.dumps({"until": 1000 + 3600}))
            (Path(d) / "1.event.json").write_text(json.dumps(ev1))

            seen, queued = set(), []
            def accept(mid):
                if not mid or mid in seen:
                    return False
                seen.add(mid)
                return True

            # Default config is False; non-booleans (None, 1, "true") must also stay disabled
            self.assertIs(common.setting("ENABLE_TEST_INJECTION", False), False)
            for flag in (False, None, 1, "true"):
                n = bridge.poll_injected(flag, accept, queued.append, log_fn=lambda m: None,
                                         pending_fn=lambda: inject.pending(now=1000))
                self.assertEqual(n, 0, repr(flag))
            # Event file was NEVER touched or moved to done/
            self.assertTrue((Path(d) / "1.event.json").exists())
            self.assertEqual(queued, [])

            # When explicitly True: enqueues once and shares accept(mid) deduplication
            (Path(d) / "2.event.json").write_text(json.dumps(ev1))  # duplicate message_id
            ev2 = dict(ev1, message_id="om_inj_2")
            (Path(d) / "3.event.json").write_text(json.dumps(ev2))
            seen.add("om_inj_2")  # already seen from real Lark event stream
            n = bridge.poll_injected(True, accept, queued.append, log_fn=lambda m: None,
                                     pending_fn=lambda: inject.pending(now=1000))
            self.assertEqual(n, 1)
            self.assertEqual([e["message_id"] for e in queued], ["om_inj_1"])

    def test_inject_enabled_rejects_malformed_and_symlink(self):
        with tempfile.TemporaryDirectory() as d, patch.object(inject, "INJECT_DIR", Path(d)), \
                patch.object(inject, "ENABLED", Path(d) / "enabled.json"):
            for bad in (json.dumps({"until": True}), json.dumps({"until": "9999999999"}), "not json", "[]"):
                (Path(d) / "enabled.json").write_text(bad)
                self.assertFalse(inject.enabled(now=1000), bad)
            real = Path(d) / "real.json"
            real.write_text(json.dumps({"until": 2000}))
            (Path(d) / "enabled.json").unlink()
            (Path(d) / "enabled.json").symlink_to(real)
            self.assertFalse(inject.enabled(now=1000))


class FrontdeskRecordAndProcessTreeTests(unittest.TestCase):
    def test_portable_snapshot_live_and_synthetic_linux_proc(self):
        snap = fdexec.process_snapshot(os.getpid())
        self.assertIsNotNone(snap)
        self.assertEqual(snap["pid"], os.getpid())
        self.assertEqual(snap["uid"], os.getuid())
        self.assertTrue(snap["process_start"].startswith(("darwin:", "linux:")))
        self.assertIsNone(fdexec.process_snapshot(1))
        self.assertIsNone(fdexec.process_snapshot(True))
        self.assertIsNone(fdexec.process_snapshot(999_999_999))

        with tempfile.TemporaryDirectory() as proc:
            p = Path(proc)
            (p / "sys" / "kernel" / "random").mkdir(parents=True)
            (p / "sys" / "kernel" / "random" / "boot_id").write_text("boot-uuid-123\n")
            (p / "4242").mkdir()
            fields = ["S"] + ["0"] * 18 + ["987654", "0"]
            (p / "4242" / "stat").write_text(f"4242 (claude code) {' '.join(fields)}\n")
            lsnap = fdexec.process_snapshot(4242, proc=proc, platform="linux")
            self.assertEqual(lsnap["process_start"], "linux:boot-uuid-123:987654")
            self.assertEqual(lsnap["comm"], "claude code")
            # Zombie process returns None
            fields[0] = "Z"
            (p / "4242" / "stat").write_text(f"4242 (claude) {' '.join(fields)}\n")
            self.assertIsNone(fdexec.process_snapshot(4242, proc=proc, platform="linux"))

    def test_claude_frontdesk_beats_session_file_and_worker_never_inherits_frontdesk(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            host = socket.gethostname()
            fd_rec = root / "frontdesk.process.json"
            wk_rec = root / "workers.json"
            sess_dir = root / "sessions"
            sess_dir.mkdir()

            # Claude frontdesk pid=500 ALSO has a native ~/.claude/sessions/500.json
            (sess_dir / "500.json").write_text(json.dumps({"pid": 500, "sessionId": "fd-sid", "cwd": "/fd", "kind": "interactive"}))
            fdexec.write_record(500, "/fd", kind="claude", path=fd_rec, host=host,
                                snapshot_fn=lambda pid: {"pid": pid, "uid": os.getuid(), "comm": "claude",
                                                         "process_start": "t:500"})

            # Worker wrapper pid=600 spawned under frontdesk pid=500, with claude child pid=650 sharing /fd
            (sess_dir / "650.json").write_text(json.dumps({"pid": 650, "sessionId": "wk-sid", "cwd": "/fd", "kind": "interactive"}))
            wk_rec.write_text(json.dumps({
                "w-bg": {"status": "running", "host": host, "pid": 600, "process_start": "t:600", "comm": "python3",
                         "kind": "worker", "cwd": "/fd", "run_id": "run-1", "child_pid": 650,
                         "child_process_start": "t:650", "child_comm": "claude"}
            }))

            parents = {700: 500, 660: 650, 650: 600, 600: 500, 500: 1}
            comms = {700: "sh", 660: "sh", 650: "claude", 600: "python3", 500: "claude"}
            snaps = {p: {"pid": p, "uid": os.getuid(), "comm": c, "process_start": f"t:{p}"} for p, c in comms.items()}

            # Direct child of Claude frontdesk (700 -> 500) resolves as frontdesk
            fd_info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=root / "g.json",
                                               comm=comms.get, env={}, frontdesk_record=fd_rec, workers_path=wk_rec,
                                               snapshot=snaps.get, host=host)
            self.assertEqual(fd_info["role"], "frontdesk")
            self.assertEqual(fd_info["kind"], "claude")
            self.assertTrue(ask.is_frontdesk(fd_info, record_path=fd_rec, comm=comms.get, snapshot=snaps.get, host=host))

            # Child of background worker (660 -> 650 -> 600 -> 500) stops at worker boundary, NEVER inherits frontdesk!
            wk_info = identity.calling_session(660, parent=parents.get, sessions_root=sess_dir, groups_path=root / "g.json",
                                               comm=comms.get, env={}, frontdesk_record=fd_rec, workers_path=wk_rec,
                                               snapshot=snaps.get, host=host)
            self.assertEqual(wk_info["role"], "worker")
            self.assertEqual(wk_info["worker_name"], "w-bg")
            self.assertFalse(ask.is_frontdesk(wk_info, record_path=fd_rec, comm=comms.get, snapshot=snaps.get, host=host))

            # Unbound agent ancestor returns unverified even when outer frontdesk exists (nearest-agent boundary)
            for inner_kind in ("codex", "agy", "claude"):
                p_map = {700: 600, 600: 500, 500: 1}
                c_map = {700: "sh", 600: inner_kind, 500: "claude"}
                s_map = {p: {"pid": p, "uid": os.getuid(), "comm": c, "process_start": f"t:{p}"}
                         for p, c in c_map.items()}
                nested = identity.calling_session(700, parent=p_map.get, sessions_root=sess_dir,
                                                  groups_path=root / "g.json", comm=c_map.get, env={},
                                                  frontdesk_record=fd_rec, workers_path=wk_rec,
                                                  snapshot=s_map.get, host=host)
                self.assertEqual(nested["role"], "unverified", inner_kind)
                self.assertEqual(nested["kind"], inner_kind)
                self.assertFalse(ask.is_frontdesk(nested, record_path=fd_rec, comm=c_map.get,
                                                  snapshot=s_map.get, host=host))
                # Real CLI entry points refuse nested unbound agents even with TTY=True
                with patch.object(ask.identity, "calling_session", return_value=nested), \
                        patch.object(spawn_session.identity, "calling_session", return_value=nested), \
                        patch.object(sys.stdin, "isatty", return_value=True), \
                        patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(ask.main(["--frontdesk", "--to", "a", "--wait", "0", "hi"]), 2, inner_kind)
                    self.assertEqual(ask.main(["--frontdesk", "--exit", "--to", "a"]), 2, inner_kind)
                    self.assertEqual(ask.main(["--from", "a", "--to", "b", "--wait", "0", "hi"]), 2, inner_kind)
                    self.assertEqual(spawn_session.main(["--title", "t", "--task", "hi"]), 2, inner_kind)
                with self.assertRaises(PermissionError, msg=inner_kind):
                    spawn_worker.authorize_spawn("w-nested", caller=lambda n=nested: n)
                with self.assertRaises(PermissionError, msg=inner_kind):
                    notify.authorize_caller("a", nested, tty=True)
                with self.assertRaises(workdoc.WorkdocError, msg=inner_kind):
                    workdoc.check_caller("a", caller=lambda n=nested: n, tty=True)
                with self.assertRaises(PermissionError, msg=inner_kind):
                    fetch_file.authorize_caller(caller=lambda n=nested: n, tty=True)

            # Stale codex binding inside an outer frontdesk also stops as unverified
            gp_stale = root / "g_stale.json"
            gp_stale.write_text(json.dumps({"groups": {
                "w1/cx": {"name": "cx", "kind": "codex", "status": "active", "session_id": "t-1",
                          "pid": 600, "host": host, "process_start": "t:old", "comm": "codex"}
            }}))
            p_map = {700: 600, 600: 500, 500: 1}
            c_map = {700: "sh", 600: "codex", 500: "claude"}
            s_map = {p: {"pid": p, "uid": os.getuid(), "comm": c, "process_start": f"t:{p}"} for p, c in c_map.items()}
            stale_nested = identity.calling_session(700, parent=p_map.get, sessions_root=sess_dir,
                                                    groups_path=gp_stale, comm=c_map.get, env={},
                                                    frontdesk_record=fd_rec, workers_path=wk_rec,
                                                    snapshot=s_map.get, host=host)
            self.assertEqual(stale_nested["role"], "unverified")

    def test_native_claude_session_fails_closed_without_live_snapshot_uid_comm_or_lifecycle_proof(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            host = socket.gethostname()
            sess_dir = root / "sessions"
            sess_dir.mkdir()
            empty_gp = root / "empty_g.json"
            empty_gp.write_text(json.dumps({"groups": {}}))
            parents = {700: 600, 600: 1}

            def assert_all_clis_refuse(info, label):
                self.assertEqual(info["role"], "unverified", label)
                self.assertEqual(identity.names_for(info, {}), set(), label)
                with patch.object(ask.identity, "calling_session", return_value=info), \
                        patch.object(spawn_session.identity, "calling_session", return_value=info), \
                        patch.object(sys.stdin, "isatty", return_value=True), \
                        patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(ask.main(["--from", "old-name", "--to", "b", "--wait", "0", "hi"]), 2, label)
                    self.assertEqual(ask.main(["--frontdesk", "--to", "b", "--wait", "0", "hi"]), 2, label)
                    self.assertEqual(spawn_session.main(["--title", "t", "--task", "hi"]), 2, label)
                with self.assertRaises(PermissionError, msg=label):
                    spawn_worker.authorize_spawn("w-bad", caller=lambda i=info: i)
                with self.assertRaises(PermissionError, msg=label):
                    notify.authorize_caller("old-name", info, tty=True)
                with self.assertRaises(workdoc.WorkdocError, msg=label):
                    workdoc.check_caller("old-name", caller=lambda i=info: i, tty=True)
                with self.assertRaises(PermissionError, msg=label):
                    fetch_file.authorize_caller(caller=lambda i=info: i, tty=True)

            # 1. Missing live snapshot (snapshot -> None) with stale name/procStart/host
            (sess_dir / "600.json").write_text(json.dumps({
                "pid": 600, "sessionId": "sid-old", "cwd": "/p", "name": "old-name",
                "procStart": "old-start", "host": "other-host",
            }))
            info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=empty_gp,
                                            comm=lambda p: "claude" if p == 600 else "sh", env={},
                                            frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                            snapshot=lambda p: None, host=host)
            assert_all_clis_refuse(info, "missing_snapshot")

            # 2. Wrong UID or missing UID in snapshot
            (sess_dir / "600.json").write_text(json.dumps({
                "pid": 600, "sessionId": "sid-1", "cwd": "/p", "name": "old-name",
                "procStart": "5555", "host": host,
            }))
            for bad_snap, lbl in (
                ({"pid": 600, "uid": os.getuid() + 1, "comm": "claude", "process_start": "linux:b:5555"}, "wrong_uid"),
                ({"pid": 600, "comm": "claude", "process_start": "linux:b:5555"}, "missing_uid"),
            ):
                info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=empty_gp,
                                                comm=lambda p: "claude" if p == 600 else "sh", env={},
                                                frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                snapshot=lambda p, s=bad_snap: s if p == 600 else None, host=host)
                assert_all_clis_refuse(info, lbl)

            # 3. Empty comm or mismatched comm
            good_snap = {"pid": 600, "uid": os.getuid(), "comm": "claude", "process_start": "linux:b:5555"}
            for bad_comm, lbl in (("", "empty_comm"), ("python3", "wrong_comm")):
                info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=empty_gp,
                                                comm=lambda p, bc=bad_comm: bc if p == 600 else "sh", env={},
                                                frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                snapshot=lambda p: good_snap if p == 600 else None, host=host)
                assert_all_clis_refuse(info, lbl)

            # 4. Explicit host conflict or procStart conflict (PID reuse)
            for payload, lbl in (
                ({"pid": 600, "sessionId": "sid-1", "cwd": "/p", "name": "old-name",
                  "procStart": "5555", "host": "other-host"}, "host_conflict"),
                ({"pid": 600, "sessionId": "sid-1", "cwd": "/p", "name": "old-name",
                  "procStart": "9999", "host": host}, "procstart_conflict"),
                ({"pid": 600, "sessionId": "sid-1", "cwd": "/p", "name": "old-name"}, "no_lifecycle_proof"),
            ):
                (sess_dir / "600.json").write_text(json.dumps(payload))
                info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=empty_gp,
                                                comm=lambda p: "claude" if p == 600 else "sh", env={},
                                                frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                snapshot=lambda p: good_snap if p == 600 else None, host=host)
                assert_all_clis_refuse(info, lbl)

            # 5. Incomplete or unverified-provenance group bindings MUST NOT authorize a no-procStart native file
            (sess_dir / "600.json").write_text(json.dumps({
                "pid": 600, "sessionId": "sid-1", "cwd": "/p", "name": "old-name",
            }))
            bad_group_cases = [
                ("missing_comm", {"name": "old-name", "kind": "claude", "status": "active", "session_id": "sid-1",
                                  "pid": 600, "host": host, "process_start": "linux:b:5555",
                                  "identity_provenance": "herdr_hook"}),
                ("missing_sid", {"name": "old-name", "kind": "claude", "status": "active",
                                 "pid": 600, "host": host, "process_start": "linux:b:5555", "comm": "claude",
                                 "identity_provenance": "herdr_hook"}),
                ("missing_provenance", {"name": "old-name", "kind": "claude", "status": "active",
                                        "session_id": "sid-1", "pid": 600, "host": host,
                                        "process_start": "linux:b:5555", "comm": "claude"}),
                ("wrong_sid", {"name": "old-name", "kind": "claude", "status": "active", "session_id": "sid-other",
                               "pid": 600, "host": host, "process_start": "linux:b:5555", "comm": "claude",
                               "identity_provenance": "herdr_hook"}),
                ("wrong_comm", {"name": "old-name", "kind": "claude", "status": "active", "session_id": "sid-1",
                                "pid": 600, "host": host, "process_start": "linux:b:5555", "comm": "python3",
                                "identity_provenance": "herdr_hook"}),
                ("bogus_provenance", {"name": "old-name", "kind": "claude", "status": "active", "session_id": "sid-1",
                                      "pid": 600, "host": host, "process_start": "linux:b:5555", "comm": "claude",
                                      "identity_provenance": "session_file"}),
            ]
            for lbl, g_entry in bad_group_cases:
                bad_gp = root / f"g_{lbl}.json"
                bad_gp.write_text(json.dumps({"groups": {"w1/old-name": g_entry}}))
                info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=bad_gp,
                                                comm=lambda p: "claude" if p == 600 else "sh", env={},
                                                frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                snapshot=lambda p: good_snap if p == 600 else None, host=host)
                assert_all_clis_refuse(info, lbl)

            # 6. Positive controls: (a) direct procStart proof succeeds; (b) file without procStart succeeds ONLY
            #    with complete matching fields AND independently established provenance
            (sess_dir / "600.json").write_text(json.dumps({
                "pid": 600, "sessionId": "sid-1", "cwd": "/p", "name": "alpha", "procStart": 5555, "host": host,
            }))
            ok_direct = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=empty_gp,
                                                 comm=lambda p: "claude" if p == 600 else "sh", env={},
                                                 frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                 snapshot=lambda p: good_snap if p == 600 else None, host=host)
            self.assertEqual((ok_direct["role"], ok_direct["kind"], ok_direct["name"]), ("session", "claude", "alpha"))

            (sess_dir / "600.json").write_text(json.dumps({
                "pid": 600, "sessionId": "sid-1", "cwd": "/p", "name": "alpha",
            }))
            bound_gp = root / "bound_g.json"
            bound_gp.write_text(json.dumps({"groups": {
                "w1/alpha": {"name": "alpha", "kind": "claude", "status": "active", "session_id": "sid-1",
                             "pid": 600, "host": host, "process_start": "linux:b:5555", "comm": "claude",
                             "identity_provenance": "herdr_hook"}
            }}))
            ok_bound = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=bound_gp,
                                                comm=lambda p: "claude" if p == 600 else "sh", env={},
                                                frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                snapshot=lambda p: good_snap if p == 600 else None, host=host)
            self.assertEqual((ok_bound["role"], ok_bound["kind"]), ("session", "claude"))
            self.assertIn("alpha", identity.names_for(ok_bound, json.loads(bound_gp.read_text())["groups"]))

    def test_discover_sync_never_launders_unverified_native_file_into_cli_authority_on_pid_reuse(self):
        import groups as groups_mod
        import herdr_adapter as ha
        import test_layer2 as L2
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            host = socket.gethostname()
            sess_dir = root / "sessions"
            sess_dir.mkdir()
            store = root / "groups.json"
            reg = root / "sessions_registry.txt"
            reg.write_text(f"alpha | {root} | test | 2026-11-28\n")

            # Stale native file WITHOUT procStart / process_start (simulating PID 600 reused by a new process)
            stale_native = {"pid": 600, "sessionId": "sid-stale", "cwd": str(root), "name": "alpha"}
            (sess_dir / "600.json").write_text(json.dumps(stale_native))

            class _SyncAdapter(L2.FakeAdapter):
                def __init__(self, agent_session=None):
                    super().__init__(root)
                    self.pid = 600
                    self.agent_session = agent_session

                def list_agents(self):
                    a = {"pane_id": "w1:p1", "workspace_id": "w1", "agent": "claude", "agent_status": "idle",
                         "terminal_id": "t1"}
                    if self.agent_session is not None:
                        a["agent_session"] = self.agent_session
                    return [a]

                def bind(self, pane_id):
                    return ha.Binding("lark", "w1", pane_id, "t1", "id", "sid-stale", self.pid, "claude")

            live_snap = {"pid": 600, "uid": os.getuid(), "comm": "claude", "process_start": "linux:boot:new-9999"}
            parents = {700: 600, 600: 1}

            # Case 1: No independent herdr hook (agent_session absent) + unverified native file ->
            # GroupManager.sync() persists groups.json WITHOUT identity_provenance, and CLI auth MUST refuse!
            adapter_no_hook = _SyncAdapter(agent_session=None)
            gm = groups_mod.GroupManager(
                adapter_no_hook, owner="ou_owner", store=store, asks_dir=root / "asks",
                registry_path=reg, projects_root=root / "projects",
                session_file=lambda pid: stale_native if pid == 600 else None,
                api=lambda *a, **kw: (True, {"chat_id": "oc_1"}, None),
                lark=lambda *a, **kw: (True, {}, None), send=lambda *a, **kw: None, log=lambda m: None,
                clock=lambda: 1000.0,
            )
            with patch.object(groups_mod.fdexec, "process_snapshot", lambda pid: live_snap if pid == 600 else None):
                gm.sync(force=True)
            persisted = json.loads(store.read_text())["groups"]["w1/alpha"]
            self.assertNotIn("identity_provenance", persisted)
            info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                            comm=lambda p: "claude" if p == 600 else "sh", env={},
                                            frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                            snapshot=lambda p: live_snap if p == 600 else None, host=host)
            self.assertEqual(info["role"], "unverified")
            with self.assertRaises(PermissionError):
                notify.authorize_caller("alpha", info, groups=json.loads(store.read_text())["groups"], tty=True)
            with self.assertRaises(workdoc.WorkdocError):
                workdoc.check_caller("alpha", caller=lambda: info, tty=True)

            # Case 2: Authentic independent herdr claude-hook -> sync() mints identity_provenance="herdr_hook",
            # and calling_session() + notify.authorize_caller succeed for that live process!
            adapter_hook = _SyncAdapter(agent_session={"agent": "claude", "kind": "id", "value": "sid-stale",
                                                       "source": "claude-hook"})
            gm.adapter = adapter_hook
            with patch.object(groups_mod.fdexec, "process_snapshot", lambda pid: live_snap if pid == 600 else None):
                gm.sync(force=True)
            persisted_ok = json.loads(store.read_text())["groups"]["w1/alpha"]
            self.assertEqual(persisted_ok.get("identity_provenance"), "herdr_hook")
            ok_info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                               comm=lambda p: "claude" if p == 600 else "sh", env={},
                                               frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                               snapshot=lambda p: live_snap if p == 600 else None, host=host)
            self.assertEqual(ok_info["role"], "session")
            notify.authorize_caller("alpha", ok_info, groups=json.loads(store.read_text())["groups"], tty=False)

            # Case 3: PID/process_start changes on PID reuse without hook -> sync() invalidates prior proof!
            reused_snap = {"pid": 600, "uid": os.getuid(), "comm": "claude", "process_start": "linux:boot:reused-1111"}
            gm.adapter = adapter_no_hook
            with patch.object(groups_mod.fdexec, "process_snapshot", lambda pid: reused_snap if pid == 600 else None):
                gm.sync(force=True)
            persisted_inv = json.loads(store.read_text())["groups"]["w1/alpha"]
            self.assertNotIn("identity_provenance", persisted_inv)
            reused_info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                                   comm=lambda p: "claude" if p == 600 else "sh", env={},
                                                   frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                   snapshot=lambda p: reused_snap if p == 600 else None, host=host)
            self.assertEqual(reused_info["role"], "unverified")
            with self.assertRaises(PermissionError):
                notify.authorize_caller("alpha", reused_info, groups=json.loads(store.read_text())["groups"], tty=True)

    def test_real_herdr_adapter_source_allowlist_and_sid_conflict_block_all_six_clis(self):
        import groups as groups_mod
        import herdr_adapter as ha
        import test_herdr_adapter as THA
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            host = socket.gethostname()
            sess_dir = root / "sessions"
            sess_dir.mkdir()
            store = root / "groups.json"
            reg = root / "sessions_registry.txt"
            reg.write_text(f"alpha | {root} | test | 2026-11-28\n")
            pid = 1234
            parents = {700: pid, pid: 1}
            live_snap = {"pid": pid, "uid": os.getuid(), "comm": "claude", "process_start": "linux:boot:5555"}

            def assert_all_six_clis_refuse(info, grp_dict, label):
                self.assertEqual(info["role"], "unverified", label)
                with patch.object(ask.identity, "calling_session", return_value=info), \
                        patch.object(spawn_session.identity, "calling_session", return_value=info), \
                        patch.object(sys.stdin, "isatty", return_value=True), \
                        patch("sys.stdout", new_callable=io.StringIO):
                    self.assertEqual(ask.main(["--from", "alpha", "--to", "b", "--wait", "0", "hi"]), 2, label)
                    self.assertEqual(ask.main(["--frontdesk", "--to", "b", "--wait", "0", "hi"]), 2, label)
                    self.assertEqual(spawn_session.main(["--title", "t", "--task", "hi"]), 2, label)
                with self.assertRaises(PermissionError, msg=label):
                    spawn_worker.authorize_spawn("w-bad", caller=lambda i=info: i)
                with self.assertRaises(PermissionError, msg=label):
                    notify.authorize_caller("alpha", info, groups=grp_dict, tty=True)
                with self.assertRaises(workdoc.WorkdocError, msg=label):
                    workdoc.check_caller("alpha", caller=lambda i=info: i, tty=True)
                with self.assertRaises(PermissionError, msg=label):
                    fetch_file.authorize_caller(caller=lambda i=info: i, tty=True)

            def sync_with_real_adapter(agent_session, native_payload):
                if store.exists():
                    store.unlink()
                (sess_dir / f"{pid}.json").write_text(json.dumps(native_payload))
                fake = THA.FakeHerdr()
                fake.pid = pid
                fake.agent["name"] = "alpha"
                fake.agent["agent_session"] = agent_session
                adapter = ha.HerdrAdapter(executable="/test/herdr", session="test-server",
                                          allowed_workspace_ids=["w7"], run=fake,
                                          native_resolver=lambda p: ("id", native_payload["sessionId"]))
                gm = groups_mod.GroupManager(
                    adapter, owner="ou_owner", store=store, asks_dir=root / "asks",
                    registry_path=reg, projects_root=root / "projects",
                    session_file=lambda p: native_payload if p == pid else None,
                    api=lambda *a, **kw: (True, {"chat_id": "oc_1"}, None),
                    lark=lambda *a, **kw: (True, {}, None), send=lambda *a, **kw: None, log=lambda m: None,
                    clock=lambda: 1000.0,
                )
                with patch.object(groups_mod.fdexec, "process_snapshot", lambda p: live_snap if p == pid else None):
                    gm.sync(force=True)
                persisted = json.loads(store.read_text())["groups"]
                info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                                comm=lambda p: "claude" if p == pid else "sh", env={},
                                                frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                snapshot=lambda p: live_snap if p == pid else None, host=host)
                return persisted, info, gm

            # 1. Missing source and unknown source on agent_session MUST NOT mint herdr_hook
            no_life = {"pid": pid, "sessionId": "native-1", "cwd": str(root), "name": "alpha"}
            for bad_src, lbl in ((None, "missing_source"), ("", "empty_source"),
                                 ("unverified-observation", "unknown_source")):
                asess = {"agent": "claude", "kind": "id", "value": "native-1"}
                if bad_src is not None:
                    asess["source"] = bad_src
                grp_dict, info, _ = sync_with_real_adapter(asess, no_life)
                self.assertNotIn("identity_provenance", grp_dict["w7/alpha"], lbl)
                assert_all_six_clis_refuse(info, grp_dict, lbl)

            # 2. Explicit SID conflict: native file has matching procStart ("5555") but stale-native SID while
            #    real HerdrAdapter binding/hook reports "native-1" -> persists identity_conflict and blocks direct
            #    native path too across ALL 6 CLIs!
            conflict_native = {"pid": pid, "sessionId": "stale-native", "cwd": str(root), "name": "alpha",
                               "procStart": 5555, "host": host}
            good_hook = {"agent": "claude", "kind": "id", "value": "native-1", "source": "claude-hook"}
            grp_dict, info, gm = sync_with_real_adapter(good_hook, conflict_native)
            self.assertNotIn("identity_provenance", grp_dict["w7/alpha"])
            self.assertEqual(grp_dict["w7/alpha"]["identity_conflict"]["reason"], "session_id_conflict")
            assert_all_six_clis_refuse(info, grp_dict, "sid_conflict_with_matching_procstart")

            # 2b. Unverifiable subsequent sync observations (snapshot None, wrong UID, wrong comm, empty start,
            #     transiently unreadable native file, OR transiently omitted hook/agent_session while stale native
            #     remains) MUST RETAIN identity_conflict so CLIs still refuse direct-native authorization after reload!
            for bad_snap, tmp_sf, drop_hook, lbl in (
                (None, lambda p: conflict_native if p == pid else None, False, "snapshot_none"),
                ({"pid": pid, "uid": os.getuid() + 1, "comm": "claude", "process_start": "linux:boot:5555"},
                 lambda p: conflict_native if p == pid else None, False, "snapshot_wrong_uid"),
                ({"pid": pid, "uid": os.getuid(), "comm": "python3", "process_start": "linux:boot:5555"},
                 lambda p: conflict_native if p == pid else None, False, "snapshot_wrong_comm"),
                ({"pid": pid, "uid": os.getuid(), "comm": "claude", "process_start": ""},
                 lambda p: conflict_native if p == pid else None, False, "snapshot_empty_start"),
                (live_snap, lambda p: None, False, "transient_missing_native_file"),
                (live_snap, lambda p: conflict_native if p == pid else None, True, "transient_missing_hook_evidence"),
            ):
                gm.session_file = tmp_sf
                prev_asess = gm.adapter.run.agent.get("agent_session")
                if drop_hook:
                    gm.adapter.run.agent["agent_session"] = None
                try:
                    with patch.object(groups_mod.fdexec, "process_snapshot", lambda p, s=bad_snap: s if p == pid else None):
                        gm.sync(force=True)
                finally:
                    gm.adapter.run.agent["agent_session"] = prev_asess
                reloaded = json.loads(store.read_text())["groups"]
                self.assertNotIn("identity_provenance", reloaded["w7/alpha"], lbl)
                self.assertEqual(reloaded["w7/alpha"]["identity_conflict"]["process_start"], "linux:boot:5555", lbl)
                # CLI reads live snapshot normally, yet MUST still be refused because conflict was preserved!
                re_info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                                   comm=lambda p: "claude" if p == pid else "sh", env={},
                                                   frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                   snapshot=lambda p: live_snap if p == pid else None, host=host)
                assert_all_six_clis_refuse(re_info, reloaded, lbl)

            # 2c. Conflict first observed while process_snapshot is None still persists and blocks CLIs even if a
            #     following sync has a live snapshot but lacks hook evidence.
            fake_nosnap = THA.FakeHerdr()
            fake_nosnap.pid = pid
            fake_nosnap.agent["name"] = "alpha"
            fake_nosnap.agent["agent_session"] = dict(good_hook)
            store_nosnap = root / "groups_nosnap.json"
            (sess_dir / f"{pid}.json").write_text(json.dumps(conflict_native))
            gm_ns = groups_mod.GroupManager(
                ha.HerdrAdapter(executable="/test/herdr", session="test-server",
                                allowed_workspace_ids=["w7"], run=fake_nosnap),
                owner="ou_owner", store=store_nosnap, asks_dir=root / "asks",
                registry_path=reg, projects_root=root / "projects",
                session_file=lambda p: conflict_native if p == pid else None,
                api=lambda *a, **kw: (True, {"chat_id": "oc_1"}, None),
                lark=lambda *a, **kw: (True, {}, None), send=lambda *a, **kw: None, log=lambda m: None,
                clock=lambda: 1000.0,
            )
            with patch.object(groups_mod.fdexec, "process_snapshot", lambda p: None):
                gm_ns.sync(force=True)
            ns_groups = json.loads(store_nosnap.read_text())["groups"]
            self.assertIsNone(ns_groups["w7/alpha"]["identity_conflict"]["process_start"])
            ns_info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir,
                                               groups_path=store_nosnap,
                                               comm=lambda p: "claude" if p == pid else "sh", env={},
                                               frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                               snapshot=lambda p: live_snap if p == pid else None, host=host)
            assert_all_six_clis_refuse(ns_info, ns_groups, "conflict_without_initial_snapshot")
            # Missing hook on next sync with live snapshot MUST still retain the conflict
            fake_nosnap.agent["agent_session"] = None
            with patch.object(groups_mod.fdexec, "process_snapshot", lambda p: live_snap if p == pid else None):
                gm_ns.sync(force=True)
            ns_groups2 = json.loads(store_nosnap.read_text())["groups"]
            self.assertIn("identity_conflict", ns_groups2["w7/alpha"])
            ns_info2 = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir,
                                                groups_path=store_nosnap,
                                                comm=lambda p: "claude" if p == pid else "sh", env={},
                                                frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                snapshot=lambda p: live_snap if p == pid else None, host=host)
            assert_all_six_clis_refuse(ns_info2, ns_groups2, "conflict_without_initial_snapshot_missing_hook")

            # 2d. Trusted-hook source downgrade: replacing a previously trusted claude-hook with a missing, empty, or
            #     non-allowlisted source observation whose value matches the stale native SID MUST NOT clear the same-
            #     lifecycle conflict or allow direct-native CLI authorization!
            for bad_src, lbl in (
                (None, "downgrade_source_missing"),
                ("", "downgrade_source_empty"),
                ("native_resolver", "downgrade_source_native_resolver"),
                ("session_file", "downgrade_source_session_file"),
                ("unverified-observation", "downgrade_source_unknown"),
            ):
                degraded = {"agent": "claude", "kind": "id", "value": "stale-native"}
                if bad_src is not None:
                    degraded["source"] = bad_src
                prev_asess = gm.adapter.run.agent.get("agent_session")
                gm.session_file = lambda p: conflict_native if p == pid else None
                gm.adapter.run.agent["agent_session"] = degraded
                try:
                    with patch.object(groups_mod.fdexec, "process_snapshot", lambda p: live_snap if p == pid else None):
                        gm.sync(force=True)
                finally:
                    gm.adapter.run.agent["agent_session"] = prev_asess
                reloaded = json.loads(store.read_text())["groups"]
                self.assertIn("identity_conflict", reloaded["w7/alpha"], lbl)
                self.assertNotIn("identity_provenance", reloaded["w7/alpha"], lbl)
                re_info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                                   comm=lambda p: "claude" if p == pid else "sh", env={},
                                                   frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                   snapshot=lambda p: live_snap if p == pid else None, host=host)
                assert_all_six_clis_refuse(re_info, reloaded, lbl)

            # 2e. Legacy persisted conflict on disk (containing only ["binding", "hook", "native"] without
            #     "trusted_hook", or missing "sources" altogether) MUST also resist source downgrade conservatively.
            for legacy_conflict, lbl in (
                ({"host": host, "pid": pid, "process_start": "linux:boot:5555",
                  "reason": "session_id_conflict", "sources": ["binding", "hook", "native"]}, "legacy_hook_only"),
                ({"host": host, "pid": pid, "process_start": "linux:boot:5555",
                  "reason": "session_id_conflict"}, "legacy_no_sources_key"),
            ):
                gm.groups["w7/alpha"]["identity_conflict"] = dict(legacy_conflict)
                gm.save()
                prev_asess = gm.adapter.run.agent.get("agent_session")
                gm.session_file = lambda p: conflict_native if p == pid else None
                gm.adapter.run.agent["agent_session"] = {
                    "agent": "claude", "kind": "id", "value": "stale-native", "source": "native_resolver",
                }
                try:
                    with patch.object(groups_mod.fdexec, "process_snapshot", lambda p: live_snap if p == pid else None):
                        gm.sync(force=True)
                finally:
                    gm.adapter.run.agent["agent_session"] = prev_asess
                reloaded = json.loads(store.read_text())["groups"]
                self.assertIn("identity_conflict", reloaded["w7/alpha"], lbl)
                self.assertNotIn("identity_provenance", reloaded["w7/alpha"], lbl)
                re_info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                                   comm=lambda p: "claude" if p == pid else "sh", env={},
                                                   frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                                   snapshot=lambda p: live_snap if p == pid else None, host=host)
                assert_all_six_clis_refuse(re_info, reloaded, lbl)

            # 3. Once the conflict genuinely resolves on the same lifecycle (consistent readable native SID == hook
            #    SID == "native-1" with allowlisted source="claude-hook"), sync clears conflict and restores CLI auth!
            fixed_native = {"pid": pid, "sessionId": "native-1", "cwd": str(root), "name": "alpha",
                            "procStart": 5555, "host": host}
            (sess_dir / f"{pid}.json").write_text(json.dumps(fixed_native))
            gm.session_file = lambda p: fixed_native if p == pid else None
            with patch.object(groups_mod.fdexec, "process_snapshot", lambda p: live_snap if p == pid else None):
                gm.sync(force=True)
            resolved_groups = json.loads(store.read_text())["groups"]
            self.assertNotIn("identity_conflict", resolved_groups["w7/alpha"])
            self.assertEqual(resolved_groups["w7/alpha"]["identity_provenance"], "herdr_hook")
            ok_info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                               comm=lambda p: "claude" if p == pid else "sh", env={},
                                               frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                               snapshot=lambda p: live_snap if p == pid else None, host=host)
            self.assertEqual((ok_info["role"], ok_info["sessionId"]), ("session", "native-1"))
            notify.authorize_caller("alpha", ok_info, groups=resolved_groups, tty=False)

            # 4. Confirmed lifecycle transition (new process_start token) also replaces a prior lifecycle's conflict
            grp_c2, _, gm2 = sync_with_real_adapter(good_hook, conflict_native)
            self.assertEqual(grp_c2["w7/alpha"]["identity_conflict"]["process_start"], "linux:boot:5555")
            new_snap = {"pid": pid, "uid": os.getuid(), "comm": "claude", "process_start": "linux:boot:9999"}
            new_native = {"pid": pid, "sessionId": "native-1", "cwd": str(root), "name": "alpha",
                          "procStart": 9999, "host": host}
            (sess_dir / f"{pid}.json").write_text(json.dumps(new_native))
            gm2.session_file = lambda p: new_native if p == pid else None
            with patch.object(groups_mod.fdexec, "process_snapshot", lambda p: new_snap if p == pid else None):
                gm2.sync(force=True)
            migrated = json.loads(store.read_text())["groups"]
            self.assertNotIn("identity_conflict", migrated["w7/alpha"])
            self.assertEqual(migrated["w7/alpha"]["identity_provenance"], "herdr_hook")
            self.assertEqual(migrated["w7/alpha"]["process_start"], "linux:boot:9999")
            ok_new = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                              comm=lambda p: "claude" if p == pid else "sh", env={},
                                              frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                              snapshot=lambda p: new_snap if p == pid else None, host=host)
            self.assertEqual((ok_new["role"], ok_new["sessionId"]), ("session", "native-1"))
            notify.authorize_caller("alpha", ok_new, groups=migrated, tty=False)

    def test_darwin_snapshot_three_part_token_and_started_at_validation(self):
        import ctypes
        import groups as groups_mod
        import herdr_adapter as ha
        import test_herdr_adapter as THA

        # Produce a real Darwin snapshot token through server_frontdesk_exec._darwin_snapshot()
        class _FakeLibproc:
            def proc_pidinfo(self, pid, flavor, arg, buf_ptr, size):
                info = ctypes.cast(buf_ptr, ctypes.POINTER(fdexec._DarwinProcBsdInfo)).contents
                info.pbi_pid = pid
                info.pbi_status = 2
                info.pbi_uid = os.getuid()
                info.pbi_comm = b"claude"
                info.pbi_name = b"claude"
                info.pbi_start_tvsec = 1800000000
                info.pbi_start_tvusec = 123456
                return size

        with patch.object(fdexec, "_darwin_libproc", return_value=_FakeLibproc()):
            darwin_snap = fdexec.process_snapshot(1234, platform="darwin")
        self.assertEqual(darwin_snap["process_start"], "darwin:1800000000:123456")

        host = socket.gethostname()
        # Valid ms and s startedAt match without conflict
        for sa in (1800000000123, 1800000000, 1800000000.123456):
            self.assertFalse(identity.native_session_metadata_conflicts(
                {"pid": 1234, "sessionId": "native-1", "cwd": "/p", "startedAt": sa}, 1234, darwin_snap, host), sa)
        # Drifted, bool, NaN, inf, negative, string startedAt or malformed darwin token all conflict
        for bad_sa in (1800000500000, True, float("nan"), float("inf"), -1, "1800000000"):
            self.assertTrue(identity.native_session_metadata_conflicts(
                {"pid": 1234, "sessionId": "native-1", "cwd": "/p", "startedAt": bad_sa}, 1234, darwin_snap, host), bad_sa)
        for bad_tok in ("darwin:1800000000", "darwin:1800000000:1000000", "darwin:abc:0", "darwin:0:1"):
            bad_snap = dict(darwin_snap, process_start=bad_tok)
            self.assertTrue(identity.native_session_metadata_conflicts(
                {"pid": 1234, "sessionId": "native-1", "cwd": "/p", "startedAt": 1800000000123}, 1234, bad_snap, host),
                bad_tok)

        # Numeric procStart tail compatibility is Linux-only: NEVER treat Darwin microseconds as Linux ticks!
        self.assertFalse(identity._match_proc_start(123456, "darwin:1800000000:123456"))
        self.assertTrue(identity._match_proc_start("darwin:1800000000:123456", "darwin:1800000000:123456"))
        self.assertTrue(identity._match_proc_start(5555, "linux:boot-uuid:5555"))
        self.assertFalse(identity._match_proc_start(5555, "linux:boot-uuid:9999"))

        # End-to-end: real Darwin snapshot + real HerdrAdapter (source="claude-hook") + startedAt -> sync -> CLI OK
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            sess_dir = root / "sessions"
            sess_dir.mkdir()
            store = root / "groups.json"
            reg = root / "sessions_registry.txt"
            reg.write_text(f"alpha | {root} | test | 2026-11-28\n")
            native = {"pid": 1234, "sessionId": "native-1", "cwd": str(root), "name": "alpha",
                      "startedAt": 1800000000123}
            (sess_dir / "1234.json").write_text(json.dumps(native))
            fake = THA.FakeHerdr()
            fake.pid = 1234
            fake.agent["name"] = "alpha"
            adapter = ha.HerdrAdapter(executable="/test/herdr", session="test-server",
                                      allowed_workspace_ids=["w7"], run=fake)
            gm = groups_mod.GroupManager(
                adapter, owner="ou_owner", store=store, asks_dir=root / "asks",
                registry_path=reg, projects_root=root / "projects",
                session_file=lambda p: native if p == 1234 else None,
                api=lambda *a, **kw: (True, {"chat_id": "oc_1"}, None),
                lark=lambda *a, **kw: (True, {}, None), send=lambda *a, **kw: None, log=lambda m: None,
                clock=lambda: 1000.0,
            )
            with patch.object(groups_mod.fdexec, "process_snapshot", lambda p: darwin_snap if p == 1234 else None):
                gm.sync(force=True)
            grp_dict = json.loads(store.read_text())["groups"]
            self.assertEqual(grp_dict["w7/alpha"]["identity_provenance"], "herdr_hook")
            parents = {700: 1234, 1234: 1}
            info = identity.calling_session(700, parent=parents.get, sessions_root=sess_dir, groups_path=store,
                                            comm=lambda p: "claude" if p == 1234 else "sh", env={},
                                            frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                            snapshot=lambda p: darwin_snap if p == 1234 else None, host=host)
            self.assertEqual((info["role"], info["sessionId"]), ("session", "native-1"))
            notify.authorize_caller("alpha", info, groups=grp_dict, tty=False)

    def test_conditional_cleanup_and_session_update_respect_full_4_tuple(self):
        with tempfile.TemporaryDirectory() as d:
            rec_path = Path(d) / "frontdesk.process.json"
            r1 = fdexec.write_record(1000, d, kind="claude", path=rec_path, host="h1",
                                     snapshot_fn=lambda pid: {"pid": pid, "uid": os.getuid(), "comm": "claude",
                                                              "process_start": "s1"})
            t1 = fdexec.record_token(r1)
            self.assertTrue(fdexec.update_record_session(t1, "sid-1", path=rec_path))
            self.assertEqual(fdexec.read_record(rec_path)["session"], "sid-1")

            # Newer turn replaces record (even with same PID, new process_start)
            r2 = fdexec.write_record(1000, d, kind="claude", path=rec_path, host="h1",
                                     snapshot_fn=lambda pid: {"pid": pid, "uid": os.getuid(), "comm": "claude",
                                                              "process_start": "s2"})
            t2 = fdexec.record_token(r2)
            # Old turn's cleanup and session update must NOT affect new turn's record
            self.assertFalse(fdexec.update_record_session(t1, "stale-sid", path=rec_path))
            self.assertFalse(fdexec.drop_record(t1, path=rec_path))
            self.assertEqual(fdexec.read_record(rec_path)["process_start"], "s2")
            self.assertIsNone(fdexec.read_record(rec_path)["session"])
            # New turn cleans up its own record
            self.assertTrue(fdexec.drop_record(t2, path=rec_path))
            self.assertFalse(rec_path.exists())

    def test_standalone_server_frontdesk_exec_has_zero_local_imports(self):
        with tempfile.TemporaryDirectory() as d:
            shutil.copy(HERE.parent / "router" / "server_frontdesk_exec.py", Path(d) / "server_frontdesk_exec.py")
            res = subprocess.run(
                [sys.executable, "-I", "-c",
                 "import os, sys; sys.path.insert(0, sys.argv[1]); import server_frontdesk_exec as e; "
                 "s = e.process_snapshot(os.getpid()); assert s and s['pid'] == os.getpid()", d],
                cwd=d, capture_output=True, text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)


class SessionMatchingAndEnvSpoofTests(unittest.TestCase):
    def test_none_session_ids_never_match_and_pid_requires_host_and_start(self):
        groups = {
            "w1/a": {"name": "a", "session_id": None, "pid": 500, "chat_id": "oc_a", "status": "active"},
            "w1/b": {"name": "b", "session_id": "", "pid": 600, "chat_id": "oc_b", "status": "active",
                     "host": "h1", "process_start": "t:600"},
            "ext/r": {"name": "r", "session_id": "sid-1", "pid": 700, "chat_id": "oc_r", "status": "active",
                      "remote": True},
        }
        # None == None and "" == "" never match; PID-only without host/process_start never matches
        info_none = {"role": "session", "sessionId": None, "pid": 500, "host": "h1", "process_start": "t:500", "kind": "claude"}
        self.assertEqual(identity.names_for(info_none, groups), set())
        self.assertEqual(identity.matching_groups(info_none, groups), [])

        info_empty = {"role": "session", "sessionId": "", "pid": 600, "host": "h1", "process_start": "t:999", "kind": "claude"}
        self.assertEqual(identity.names_for(info_empty, groups), set())

        # Remote group never matches local caller even with matching session_id
        info_remote = {"role": "session", "sessionId": "sid-1", "pid": 700, "host": "h1", "process_start": "t:700", "kind": "claude"}
        self.assertEqual(identity.matching_groups(info_remote, groups), [])

        # Complete host + process_start PID match succeeds
        info_ok = {"role": "session", "sessionId": None, "pid": 600, "host": "h1", "process_start": "t:600", "kind": "claude"}
        self.assertEqual(identity.names_for(info_ok, groups), {"b"})

        # notify.target_group with None sessionId returns None (never grabs arbitrary None-sid group)
        with tempfile.TemporaryDirectory() as d:
            gp = Path(d) / "groups.json"
            gp.write_text(json.dumps({"groups": groups}))
            self.assertIsNone(notify.target_group("a", info=info_none, groups_path=gp))
            self.assertEqual(notify.target_group("b", info=info_ok, groups_path=gp), "oc_b")

    def test_spoofed_agent_env_returns_unverified_and_blocks_tty_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            gp = root / "groups.json"
            gp.write_text(json.dumps({"groups": {
                "w1/cx": {"name": "cx", "kind": "codex", "status": "active", "session_id": "thread-1",
                          "pid": 900, "host": "h1", "process_start": "t:900", "comm": "codex"}
            }}))
            parents = {200: 150, 150: 1}
            comms = {200: "sh", 150: "codex"}
            snaps = {150: {"pid": 150, "uid": os.getuid(), "comm": "codex", "process_start": "t:150"}}
            # Spoofed CODEX_THREAD_ID from an unbound codex process -> unverified, NOT session "cx"
            info = identity.calling_session(200, parent=parents.get, sessions_root=root / "none", groups_path=gp,
                                            comm=comms.get, env={"CODEX_THREAD_ID": "thread-1"},
                                            frontdesk_record=root / "fd.json", workers_path=root / "w.json",
                                            snapshot=snaps.get, host="h1")
            self.assertEqual(info["role"], "unverified")
            self.assertEqual(identity.names_for(info, json.loads(gp.read_text())["groups"]), set())
            # Must NOT fall back to TTY in workdoc / notify / fetch_file
            with self.assertRaises(workdoc.WorkdocError):
                workdoc.check_caller("cx", caller=lambda: info, tty=True)
            with self.assertRaises(PermissionError):
                notify.authorize_caller("cx", info, tty=True)
            with self.assertRaises(PermissionError):
                fetch_file.authorize_caller(caller=lambda: info, tty=True)


class NotifyFileAndCallerTests(unittest.TestCase):
    def test_notify_file_allows_regular_utf8_and_rejects_escape_symlink_fifo_hardlink_oversize(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "notify-files"
            root.mkdir(mode=0o700)
            outside = Path(d) / "secret.txt"
            outside.write_text("TOP SECRET")

            # Valid file
            good = root / "sub" / "report.md"
            good.parent.mkdir(mode=0o700)
            good.write_text("结论：全部通过")
            self.assertEqual(notify.read_notify_file("sub/report.md", root=root), "结论：全部通过")
            self.assertEqual(notify.read_notify_file(str(good), root=root), "结论：全部通过")

            # Traversal & outside absolute path
            for bad in ("../secret.txt", str(outside), ".hidden", "sub/.secret"):
                with self.assertRaises(ValueError, msg=bad):
                    notify.read_notify_file(bad, root=root)

            # Symlink leaf and symlink directory
            sym = root / "link.md"
            sym.symlink_to(outside)
            with self.assertRaises(ValueError):
                notify.read_notify_file("link.md", root=root)
            symdir = root / "symdir"
            symdir.symlink_to(Path(d))
            with self.assertRaises(ValueError):
                notify.read_notify_file("symdir/secret.txt", root=root)

            # FIFO (must not hang and must be rejected as non-regular)
            fifo = root / "pipe.md"
            os.mkfifo(fifo)
            with self.assertRaises(ValueError):
                notify.read_notify_file("pipe.md", root=root)

            # Hardlink (st_nlink > 1) rejected
            hl = root / "hard.md"
            os.link(outside, hl)
            with self.assertRaises(ValueError):
                notify.read_notify_file("hard.md", root=root)

            # Oversized file rejected
            big = root / "big.md"
            big.write_bytes(b"x" * 200)
            with self.assertRaises(ValueError):
                notify.read_notify_file("big.md", root=root, max_bytes=100)

            # Configured REDACT_FILES path inside notify-files rejected
            cred = root / "key.env"
            cred.write_text("API_KEY=12345678")
            with patch.object(common.config, "REDACT_FILES", [str(cred)], create=True):
                with self.assertRaises(ValueError):
                    notify.read_notify_file("key.env", root=root)

    def test_notify_rejects_spoofed_from_before_reading_file(self):
        caller = {"role": "session", "name": "alpha", "sessionId": "s1", "pid": 100, "kind": "claude"}
        called_read = []
        with patch.object(notify.identity, "calling_session", return_value=caller), \
                patch.object(notify, "read_notify_file", lambda p: called_read.append(p) or "x"), \
                patch("sys.stderr", new_callable=io.StringIO), \
                self.assertRaises(SystemExit) as cm:
            notify.main(["--from", "beta", "--file", "report.md"])
        self.assertEqual(cm.exception.code, 2)
        self.assertEqual(called_read, [])


class SpawnWorkerAndCallerPolicyTests(unittest.TestCase):
    def test_worker_name_validation_and_forged_run_rejected(self):
        for bad in ("../evil", "BadName", "a b", "frontdesk", "-dash", "x" * 33):
            with self.assertRaises(ValueError, msg=bad):
                spawn_worker.validate_name(bad)
        self.assertEqual(spawn_worker.validate_name("w-ok_1"), "w-ok_1")

        with tempfile.TemporaryDirectory() as d:
            reg = Path(d) / "workers.json"
            reg.write_text(json.dumps({}))
            with patch.object(spawn_worker, "REG", reg), patch.object(spawn_worker, "HERE", Path(d)), \
                    patch("sys.stderr", new_callable=io.StringIO):
                rc = spawn_worker.main(["--name", "w-evil", "--task", "hi", "--run", "--run-id", "forged"])
            self.assertEqual(rc, 2)

    def test_worker_completes_and_reports_via_stdin_without_reply_in_argv(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            reg = root / "workers.json"
            notify_log = root / "captured_notify.json"
            fake_claude = root / "claude"
            long_reply = "WORKER_SECRET_CONCLUSION_" + ("详情" * 300)
            fake_claude.write_text(
                f"#!/usr/bin/env python3\nimport json\n"
                f"print(json.dumps({{'result': {long_reply!r}, 'session_id': 'w-sid-1', 'is_error': False}}))\n"
            )
            fake_claude.chmod(0o700)

            fake_notify = root / "notify_stub.py"
            fake_notify.write_text(
                f"#!/usr/bin/env python3\nimport json, os, sys\n"
                f"sys.path.insert(0, {str(HERE)!r})\n"
                f"import _bootstrap\n"
                f"sys.path.insert(0, {str(HERE.parent / 'router')!r})\n"
                f"import identity, notify\n"
                f"info = identity.calling_session(workers_path={str(reg)!r}, frontdesk_record={str(root / 'fd.json')!r})\n"
                f"notify.authorize_caller('w-demo', info)\n"
                f"spoof_blocked = False\n"
                f"try:\n"
                f"    notify.authorize_caller('other-session', info)\n"
                f"except PermissionError:\n"
                f"    spoof_blocked = True\n"
                f"body = sys.stdin.read()\n"
                f"open({str(notify_log)!r}, 'w').write(json.dumps({{"
                f"'argv': sys.argv[1:], 'stdin': body, 'role': info['role'], 'worker': info['worker_name'], "
                f"'spoof_blocked': spoof_blocked}}))\n"
            )
            fake_notify.chmod(0o700)

            # Register current process as the authorized wrapper and execute _run_worker directly
            snap = fdexec.process_snapshot(os.getpid())
            reg.write_text(json.dumps({
                "w-demo": {
                    "status": "running", "host": socket.gethostname(), "pid": os.getpid(),
                    "process_start": snap["process_start"], "comm": snap["comm"], "kind": "worker",
                    "cwd": str(root), "run_id": "run-xyz", "owner": "frontdesk",
                }
            }))
            ns = type("Args", (), {"name": "w-demo", "task": "do work", "model": None, "effort": None,
                                   "run_id": "run-xyz", "ready_fd": None})()
            with patch.object(spawn_worker, "WORKDIR", str(root)), \
                    patch.object(spawn_worker, "PERM_ARGS", []):
                rc = spawn_worker._run_worker(ns, reg_path=reg, claude_bin=str(fake_claude),
                                              notify_script=str(fake_notify))
            self.assertEqual(rc, 0)
            captured = json.loads(notify_log.read_text())
            self.assertEqual(captured["role"], "worker")
            self.assertEqual(captured["worker"], "w-demo")
            self.assertTrue(captured["spoof_blocked"])
            self.assertEqual(captured["stdin"], long_reply)
            # Reply body MUST NOT appear in notify.py's argv
            self.assertNotIn("WORKER_SECRET_CONCLUSION", " ".join(captured["argv"]))
            final_reg = json.loads(reg.read_text())
            self.assertEqual((final_reg["w-demo"]["status"], final_reg["w-demo"]["session_id"]), ("done", "w-sid-1"))

    def test_spawn_session_and_ask_frontdesk_reject_no_session_even_with_tty(self):
        with patch.object(spawn_session.identity, "calling_session", return_value=None), \
                patch.object(sys.stdin, "isatty", return_value=True), \
                patch("sys.stdout", new_callable=io.StringIO):
            rc = spawn_session.main(["--title", "t", "--task", "do it"])
        self.assertEqual(rc, 2)

        worker_info = {"role": "worker", "worker_name": "w-1", "kind": "worker", "pid": 123}
        with patch.object(spawn_session.identity, "calling_session", return_value=worker_info), \
                patch("sys.stdout", new_callable=io.StringIO):
            rc = spawn_session.main(["--title", "t", "--task", "do it"])
        self.assertEqual(rc, 2)

        # ask --frontdesk and --exit reject None caller even when stdin is a TTY
        for argv in (["--frontdesk", "--to", "a", "hello"], ["--frontdesk", "--exit", "--to", "a"]):
            with patch.object(ask.identity, "calling_session", return_value=None), \
                    patch.object(sys.stdin, "isatty", return_value=True), \
                    patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(ask.main(argv), 2, argv)

    def test_spawn_worker_rejects_symlink_corrupt_registry_and_active_group_collision(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            gp = root / "groups.json"
            gp.write_text(json.dumps({"groups": {"w1/dup": {"name": "dup", "status": "active"}}}))
            with self.assertRaises(ValueError):
                spawn_worker.validate_name("dup", groups_path=gp)

            # Symlinked workers.json fails closed
            target = root / "other.json"
            target.write_text("{}")
            reg = root / "workers.json"
            reg.symlink_to(target)
            with self.assertRaises(RuntimeError):
                spawn_worker._read_registry_unlocked(reg)
            reg.unlink()

            # Corrupted JSON fails closed
            reg.write_text("{bad json")
            with self.assertRaises(RuntimeError):
                spawn_worker._read_registry_unlocked(reg)

    def test_spawn_worker_legacy_entry_without_host_is_not_permanently_busy(self):
        uid = os.getuid()
        # Dead legacy local record (no host / process_start) must not block worker name reuse
        legacy = {"status": "running", "pid": 424242}
        self.assertFalse(spawn_worker._worker_alive(legacy, host="host-a", snapshot_fn=lambda pid: None))
        # Reused PID by non-python process is not treated as live legacy worker
        self.assertFalse(spawn_worker._worker_alive(
            legacy, host="host-a", snapshot_fn=lambda pid: {"uid": uid, "comm": "zsh", "process_start": "t1"},
        ))
        # Live same-UID python process on legacy record stays protected until it finishes
        self.assertTrue(spawn_worker._worker_alive(
            legacy, host="host-a", snapshot_fn=lambda pid: {"uid": uid, "comm": "python3", "process_start": "t1"},
        ))
        # Explicit foreign host stays conservatively busy
        self.assertTrue(spawn_worker._worker_alive(
            {"status": "running", "host": "host-b", "pid": 424242, "process_start": "t1"},
            host="host-a", snapshot_fn=lambda pid: None,
        ))

    def test_fetch_file_and_workdoc_interactive_tty_policy(self):
        # fetch_file: rejects non-TTY when no session; allows TTY troubleshooting when no session
        with patch.object(fetch_file.identity, "calling_session", return_value=None), \
                patch.object(sys.stdin, "isatty", return_value=False), \
                patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(fetch_file.main(["lark-file:om_1"]), 2)
        fetch_file.authorize_caller(caller=lambda: None, tty=True)

        # workdoc: mismatch with TTY still raises
        with tempfile.TemporaryDirectory() as d, patch.object(workdoc, "GROUPS", Path(d) / "groups.json"):
            with self.assertRaises(workdoc.WorkdocError):
                workdoc.check_caller("beta", caller=lambda: {"role": "session", "name": "alpha", "sessionId": "s"},
                                     tty=True)


if __name__ == "__main__":
    unittest.main()
