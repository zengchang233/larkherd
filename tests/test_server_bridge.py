"""Server bridge, step 1: shared-folder pipes (server_relay.py), locks, election and the leader loop
(server_bridge.py). Everything runs on this machine with temporary folders standing in for the shared /home."""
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

import common  # noqa: E402
import config  # noqa: E402
import remote  # noqa: E402
import remote_agent as ra  # noqa: E402
import server_bridge as sb  # noqa: E402
import server_relay as relay  # noqa: E402

NODES = ["node7", "node8", "node9"]
NEW_APP = "cli_bb112233445566aa77"
MAC_APP = "cli_macbotapp00000001"  # the Mac bot (config.MAC_APP_ID on the server)
ECHO = ("import sys\nfor l in sys.stdin:\n    sys.stdout.write(l.upper()); sys.stdout.flush()\n"
        "sys.stderr.write('bye\\n')\n")
SLEEPER = "import time\ntime.sleep(60)\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "server"
        self.stops = []

    def tearDown(self):
        for s in self.stops:
            s.set()
        time.sleep(0.15)
        self.tmp.cleanup()

    def write_leader(self, node="node7", epoch=None):
        import server_frontdesk_exec as sfx
        ep = epoch or f"{node}:{os.getpid()}:e1"
        relay.private_dir(self.root)
        sfx.secure_write_atomic(
            self.root / "leader.json",
            (json.dumps({"version": 1, "node": node, "pid": os.getpid(), "epoch": ep,
                         "since": time.time(), "active": True}) + "\n").encode("utf-8"),
            mode=0o600, check_parent_private=True,
        )
        relay.write_heartbeat(self.root, node, leader=True, bus="running")
        return ep

    def serve(self, node="node8", script=ECHO, argv=None, beat=True):
        stop = threading.Event()
        self.stops.append(stop)
        if beat:
            relay.write_heartbeat(self.root, node, leader=False, bus="stopped")
        r = relay.Relay(self.root, node, argv=argv or (lambda: [sys.executable, "-u", "-c", script]),
                        nodes=NODES, owned_hosts={n: n for n in NODES}, poll_every=0.03)
        threading.Thread(target=r.serve, args=(stop,), daemon=True).start()
        return r

    def transport(self, me="node7", **kw):
        return relay.Transport(self.root, me, NODES, poll_every=0.03, **kw)


class RelayTests(Base):
    def test_one_shot_runs_on_the_other_node_and_leaves_nothing_behind(self):
        self.serve()
        probe = (json.dumps({"op": "hello", "mode": "probe", "label": "node8"}) + "\n").encode("utf-8")
        res = self.transport().run(remote.command("node8"), input=probe, timeout=10)
        self.assertEqual((res.returncode, res.stderr), (0, b"bye\n"))
        self.assertIn(b'"MODE":"PROBE"', res.stdout.upper())
        self.assertEqual(os.listdir(relay.node_dir(self.root, "node8") / "conn"), [])
        # Raw unauthenticated bytes without valid hello fail admission with rc 125
        bad = self.transport().run(remote.command("node8"), input=b"a\nb\n", timeout=10)
        self.assertEqual(bad.returncode, 125)

    def test_streaming_connection_reads_lines_as_they_come(self):
        self.serve()
        ep = self.write_leader("node7")
        p = self.transport(epoch=ep).popen(remote.command("node8"), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                           stderr=subprocess.PIPE)
        watch = (json.dumps({"op": "hello", "mode": "watch", "label": "node8"}) + "\n").encode("utf-8")
        ping = (json.dumps({"op": "ping"}) + "\n").encode("utf-8")
        p.stdin.write(watch)
        p.stdin.flush()
        self.assertIn(b"WATCH", p.stdout.readline().upper())
        p.stdin.write(ping)
        p.stdin.flush()
        self.assertIn(b"PING", p.stdout.readline().upper())
        p.stdin.close()
        self.assertEqual(p.stdout.readline(), b"")
        self.assertEqual(p.wait(5), 0)
        self.assertEqual(p.stderr.read(), b"bye\n")
        self.assertFalse(p.dir.exists())

    def test_kill_reaches_the_process_on_the_node(self):
        self.serve(script=SLEEPER)
        ep = self.write_leader("node7")
        p = self.transport(epoch=ep).popen(remote.command("node8"))
        p.stdin.write((json.dumps({"op": "hello", "mode": "watch", "label": "node8"}) + "\n").encode("utf-8"))
        p.stdin.flush()
        deadline = time.time() + 5
        while not (p.dir / "claimed").exists() and time.time() < deadline:
            time.sleep(0.02)
        p.kill()
        self.assertNotEqual(p.wait(10), 0)

    def test_node_that_does_not_serve_fails_the_connection(self):
        relay.write_heartbeat(self.root, "node9", leader=False, bus="stopped")
        p = relay.FsProcess(self.root, "node9", poll_every=0.02, claim_wait=0.2)
        self.assertEqual(p.wait(5), 255)
        self.assertEqual(p.stdout.readline(), b"")
        self.assertIn("没有接这个连接", p.stderr.read().decode())

    def test_node_whose_heartbeat_stops_fails_the_connection(self):
        import server_frontdesk_exec as sfx
        self.serve(script=SLEEPER)
        ep = self.write_leader("node7")
        p = self.transport(epoch=ep).popen(remote.command("node8"))
        p.stdin.write((json.dumps({"op": "hello", "mode": "watch", "label": "node8"}) + "\n").encode("utf-8"))
        p.stdin.flush()
        deadline = time.time() + 5
        while not (p.dir / "claimed").exists() and time.time() < deadline:
            time.sleep(0.02)
        hb = relay.node_dir(self.root, "node8") / "heartbeat.json"
        sfx.secure_write_atomic(hb, json.dumps({"node": "node8", "at": time.time() - 3600}).encode("utf-8"),
                                mode=0o600, check_parent_private=True)
        self.assertEqual(p.wait(5), 255)
        self.assertIn("没有心跳", p.stderr.read().decode())

    def test_timeout_kills_and_raises(self):
        self.serve(script=SLEEPER)
        probe = (json.dumps({"op": "hello", "mode": "probe", "label": "node8"}) + "\n").encode("utf-8")
        with self.assertRaises(subprocess.TimeoutExpired):
            self.transport().run(remote.command("node8"), input=probe, timeout=0.5)

    def test_real_agent_bootstrap_travels_through_the_relay(self):
        started = []

        def tracked_argv():
            started.append(1)
            return relay.agent_argv()
        self.serve(argv=tracked_argv)
        # Disallowed provisioning mode (lark_setup) fails transport admission with rc 125 and zero child starts
        hello_bad = json.dumps({"op": "hello", "mode": "lark_setup", "file": "../x", "app_id": NEW_APP,
                                "app_secret": "s3cr3t-value-123"}) + "\n"
        bad = self.transport().run(remote.command("node8"), input=remote.payload() + hello_bad.encode(), timeout=30)
        self.assertEqual(bad.returncode, 125)
        self.assertEqual(started, [])
        self.assertNotIn(b"s3cr3t", bad.stdout + bad.stderr)
        # Allowed probe still runs the real agent through bootstrap stripping
        hello_ok = json.dumps({"op": "hello", "mode": "probe", "label": "node8"}) + "\n"
        res = self.transport().run(remote.command("node8"), input=remote.payload() + hello_ok.encode(), timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        events = [json.loads(l) for l in res.stdout.decode().splitlines()]
        self.assertEqual(events[0]["ev"], "hello")
        self.assertEqual(len(started), 1)

    def test_hostlink_runs_unchanged_over_the_relay(self):
        self.serve(script="import sys\n"
                          "data = sys.stdin.read()\n"
                          "print('{\"ev\": \"hello\", \"version\": 1}', flush=True)\n"
                          "print('{\"ev\": \"sessions\", \"sessions\": []}', flush=True)\n")
        seen = []
        eof_seen = []
        orig_popen = self.transport().popen

        def wrap_popen(*a, **kw):
            proc = orig_popen(*a, **kw)
            orig_close = proc.stdin.close

            def track_close():
                eof_seen.append(True)
                return orig_close()
            proc.stdin.close = track_close
            return proc
        link = remote.HostLink("node8", "node8", lambda lb, ev: seen.append((lb, ev["ev"])), log=lambda m: None,
                               popen=wrap_popen)
        kind, _ = link.run_once(mode="probe")
        self.assertIsNone(kind)  # not a gatectl refusal: an ordinary end
        self.assertTrue(eof_seen)  # probe explicitly closed stdin so delayed-EOF never deadlocks
        self.assertEqual(seen, [("node8", "hello"), ("node8", "sessions")])
        self.assertEqual(link.stats["state"], "connected")


class TransportRuleTests(Base):
    def test_only_the_agent_bootstrap_to_a_known_node(self):
        t = self.transport()
        bad = [["ssh", "node8", "--", "rm -rf ~"], remote.command("ext1"), remote.command("node8")[:5] + ["sh"],
               ["python3", "-u", "-c", remote.BOOT], "ssh node8"]
        for cmd in bad:
            with self.assertRaises(ValueError, msg=cmd):
                t.run(cmd, input=b"")
        self.assertEqual(os.listdir(self.root) if self.root.exists() else [], [])  # nothing was queued

    def test_own_node_is_a_plain_local_child_with_the_server_credentials(self):
        calls = []

        def local_run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, 0, b"ok", b"")
        # Arbitrary non-hello input must fail before local_run
        refused = self.transport(me="node8", local_run=local_run).run(remote.command("node8"), input=b"x", timeout=5)
        self.assertEqual(refused.returncode, 125)
        self.assertEqual(calls, [])
        probe = (json.dumps({"op": "hello", "mode": "probe", "label": "node8"}) + "\n").encode("utf-8")
        with patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2", "TMUX": "/tmp/x", "CLAUDECODE": "1",
                                     "KEEP_ME": "1", "LC_EVIL": "1", "TZ": "UTC"}):
            res = self.transport(me="node8", local_run=local_run).run(remote.command("node8"), input=probe, timeout=5)
        self.assertEqual(res.stdout, b"ok")
        argv, kw = calls[0]
        self.assertEqual(argv, relay.entry_argv("agent"))  # a fixed entrypoint, never remote.BOOT
        self.assertEqual(json.loads(kw["input"].decode("utf-8")), {"op": "hello", "mode": "probe", "label": "node8"})
        env = kw["env"]
        self.assertEqual(env[ra.CRED_ENV], "server")
        self.assertEqual(env.get("TZ"), "UTC")
        for gone in ("HERDR_PANE_ID", "TMUX", "CLAUDECODE", "KEEP_ME", "LC_EVIL"):
            self.assertNotIn(gone, env)


class RelaySafetyTests(Base):
    def test_folders_that_are_not_ours_and_private_are_not_run(self):
        ran = []
        r = relay.Relay(self.root, "node8", argv=lambda: ran.append(1) or [sys.executable, "-c", "pass"],
                        poll_every=0.02)
        conns = r.conns()
        loose = conns / "20261126-open"
        loose.mkdir(mode=0o755)
        os.chmod(loose, 0o755)
        (conns / "20261126-link").symlink_to(Path(self.tmp.name))
        (conns / ".20261126-half").mkdir(mode=0o700)
        r.scan()
        time.sleep(0.2)
        self.assertEqual(ran, [])
        self.assertFalse((loose / "claimed").exists())

    def test_connection_left_by_a_previous_relay_is_closed(self):
        r = relay.Relay(self.root, "node8", poll_every=0.02)
        d = r.conns() / "20261126-old"
        d.mkdir(mode=0o700)
        (d / "claimed").write_text(json.dumps({"pid": 1}))
        r.scan()
        self.assertEqual(json.loads((d / "exit").read_text())["rc"], 255)


class LockTests(Base):
    def test_locks_are_exclusive_until_released(self):
        a, b = sb.node_lock(self.root, "node7"), sb.node_lock(self.root, "node7")
        self.assertTrue(a.try_acquire())
        self.assertFalse(b.try_acquire())
        self.assertTrue(sb.node_lock(self.root, "node8").try_acquire())
        a.release()
        self.assertTrue(b.try_acquire())
        x, y = sb.leader_lock(self.root), sb.leader_lock(self.root)
        self.assertTrue(x.try_acquire())
        self.assertFalse(y.try_acquire())
        self.assertEqual(os.stat(self.root).st_mode & 0o777, 0o700)


class BusTests(Base):
    def hb(self, node, age, bus):
        import server_frontdesk_exec as sfx
        relay.private_dir(self.root)
        relay.private_dir(self.root / "nodes")
        d = relay.private_dir(relay.node_dir(self.root, node))
        sfx.secure_write_atomic(
            d / "heartbeat.json",
            json.dumps({"node": node, "at": time.time() - age, "bus": bus}).encode("utf-8"),
            mode=0o600, check_parent_private=True,
        )

    def test_leader_waits_while_any_other_bus_may_run(self):
        self.assertEqual(sb.others_quiet(self.root, "node7", NODES), (True, []))  # never started: no heartbeat
        self.hb("node8", 5, "stopped")
        self.hb("node9", 5, "running")
        self.assertEqual(sb.others_quiet(self.root, "node7", NODES), (False, ["node9"]))
        self.hb("node9", 200, "running")  # went silent with its bus on: wait for it to come back
        self.assertEqual(sb.others_quiet(self.root, "node7", NODES), (False, ["node9"]))
        self.hb("node9", 700, "running")  # long gone: its bus went with the machine
        self.assertEqual(sb.others_quiet(self.root, "node7", NODES), (True, []))
        self.hb("node9", 200, "stopped")
        self.assertEqual(sb.others_quiet(self.root, "node7", NODES), (True, []))
        self.hb("node7", 1, "running")  # its own heartbeat does not count
        self.assertTrue(sb.others_quiet(self.root, "node7", NODES)[0])

    def test_bus_state_reads_the_pid_file_of_this_nodes_profile(self):
        cfg, proc = Path(self.tmp.name) / "cfg", Path(self.tmp.name) / "proc"
        (cfg / "events" / NEW_APP).mkdir(parents=True)
        self.assertEqual(sb.bus_state(cfg, NEW_APP, str(proc)), "stopped")
        (cfg / "events" / NEW_APP / "bus.pid").write_text("4242\n")
        self.assertEqual(sb.bus_state(cfg, NEW_APP, str(proc)), "stopped")
        (proc / "4242").mkdir(parents=True)
        (proc / "4242" / "cmdline").write_bytes(b"python3\0other\0")
        self.assertEqual(sb.bus_state(cfg, NEW_APP, str(proc)), "stopped")  # pid reused by something else
        (proc / "4242" / "cmdline").write_bytes(b"/hm/u/.local/bin/lark-cli\0event\0bus\0")
        self.assertEqual(sb.bus_state(cfg, NEW_APP, str(proc)), "running")
        # lark-cli 1.0.69 on the server writes the start time on a second line
        (cfg / "events" / NEW_APP / "bus.pid").write_text("4242\n2026-11-26T02:35:41Z\n")
        self.assertEqual(sb.bus_state(cfg, NEW_APP, str(proc)), "running")
        (cfg / "events" / NEW_APP / "bus.pid").write_text("")
        self.assertEqual(sb.bus_state(cfg, NEW_APP, str(proc)), "stopped")


class ProfileTests(Base):
    def setUp(self):
        super().setUp()
        self.home = Path(self.tmp.name) / "home"
        self.cfg = self.home / ".config" / "lark-bridge" / "lark-cli" / "node7"
        patcher = patch.multiple(config, APP_ID=NEW_APP, LARK_CONFIG_DIR=str(self.cfg), create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def store(self, app_id=NEW_APP):
        p = self.home / ".config" / "lark-bridge"
        p.mkdir(parents=True, exist_ok=True)
        os.chmod(p, 0o700)
        (p / "server-app.json").write_text(json.dumps({"app_id": app_id, "app_secret": "s3cr3t-value-123",
                                                       "brand": "lark"}))
        os.chmod(p / "server-app.json", 0o600)

    def test_profile_made_with_the_secret_on_stdin_only(self):
        self.store()
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, 0, "printed things", "")
        self.assertEqual(sb.ensure_profile(self.home, run=run, log=lambda m: None), "")
        argv, kw = calls[0]
        self.assertIn("--app-secret-stdin", argv)
        self.assertEqual(argv[argv.index("--app-id") + 1], NEW_APP)
        self.assertNotIn("s3cr3t", " ".join(argv))
        self.assertEqual(kw["input"], "s3cr3t-value-123\n")
        self.assertEqual(kw["env"]["LARKSUITE_CLI_CONFIG_DIR"], str(self.cfg))
        self.cfg.mkdir(parents=True, exist_ok=True)
        (self.cfg / "config.json").write_text(json.dumps({"apps": [{"name": common.PROFILE, "appId": NEW_APP}]}))
        self.assertEqual(sb.ensure_profile(self.home, run=run, log=lambda m: None), "")
        self.assertEqual(len(calls), 1)  # already there: lark-cli is not asked again

    def test_bus_stop_is_forced_and_skipped_where_never_configured(self):
        calls = []

        def run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, 0, "", "")
        self.assertTrue(sb.stop_bus(run=run, log=lambda m: None))
        self.assertEqual(calls, [])  # no profile on this node yet
        self.cfg.mkdir(parents=True, exist_ok=True)
        (self.cfg / "config.json").write_text("{}")
        self.assertTrue(sb.stop_bus(run=run, log=lambda m: None))
        argv, kw = calls[0]
        self.assertEqual(argv[3:], ["event", "stop", "--app-id", NEW_APP, "--force", "--json"])
        self.assertEqual(kw["env"]["LARKSUITE_CLI_CONFIG_DIR"], str(self.cfg))

    def test_missing_or_other_credentials_are_reported_not_guessed(self):
        self.assertEqual(sb.ensure_profile(self.home, run=None, log=lambda m: None), "no_lark_credentials")
        self.store(app_id="cli_cc998877665544bb77")
        self.assertEqual(sb.ensure_profile(self.home, run=None, log=lambda m: None), "server_app_mismatch")


class ConfigTests(Base):
    def test_hosts_owners_and_auto_groups_come_from_clusters_json(self):
        text = sb.render_config(NEW_APP, sb.CLUSTER_NODES)
        self.assertIn('REMOTE_HOSTS = _clusters.safe_owned_hosts("server")', text)
        self.assertIn('REMOTE_GROUPS = _clusters.safe_auto_group("server")', text)

    def test_rendered_config_picks_the_node_from_the_hostname(self):
        text = sb.render_config(NEW_APP, sb.CLUSTER_NODES, "server-bot")
        self.assertNotIn("secret", text.lower().replace("app secret", "").replace("no secret", "")
                         .replace("nothing secret", ""))
        home = Path(self.tmp.name) / "h"
        (home / ".config" / "lark-bridge").mkdir(parents=True)
        ns = {}
        with patch.dict(os.environ, {"HOME": str(home)}), patch("socket.gethostname", return_value="h-node8"):
            exec(compile(text, "config.py", "exec"), ns)
            self.assertEqual(ns["NODE"], "node8")
            self.assertTrue(ns["LARK_CONFIG_DIR"].endswith("/.config/lark-bridge/lark-cli/node8"))
            self.assertEqual({k: v for k, v in ns["REMOTE_HOSTS"].items() if k.startswith("node")},
                             {"node7": "node7", "node8": "node8", "node9": "node9"})
            self.assertEqual(ns["SERVER_NODES"]["node8"], "h-node8")
            self.assertEqual((ns["APP_ID"], ns["USER_OPEN_ID"], ns["BOT_NAME"]), (NEW_APP, "", "server-bot"))
            self.assertEqual(ns["NEW_CODEX_MODEL"], config.NEW_CODEX_MODEL)
            # Generated server config starts USER_OPEN_ID empty; promotion's secure owner read is authority
            lb = home / ".config" / "lark-bridge"
            os.chmod(lb, 0o700)
            owner_p = lb / "server-owner.json"
            owner_p.write_text(json.dumps({"version": 1, "open_id": "ou_new", "chat_id": "oc_dm", "paired_at": 1000}))
            os.chmod(owner_p, 0o600)
            ns = {}
            exec(compile(text, "config.py", "exec"), ns)
            self.assertEqual(ns["USER_OPEN_ID"], "")
            lead = sb.Leader("node8", NODES, self.root, stop=threading.Event(), transport=None,
                             log=lambda m: None, home=home)
            self.assertEqual(lead.owner, "ou_new")

    def test_macbot_and_bad_values_are_refused(self):
        for app, nodes in ((config.APP_ID, sb.CLUSTER_NODES), ("x", sb.CLUSTER_NODES), (NEW_APP, {}),
                           (NEW_APP, {"Node7; rm": "h"}), (NEW_APP, {"node7": "h'; import os"})):
            with self.assertRaises(ValueError):
                sb.render_config(app, nodes)

    def test_config_problems_keep_a_node_from_leading(self):
        with patch.multiple(config, APP_ID=MAC_APP, MAC_APP_ID=MAC_APP, SERVER_NODES={"node7": "h7"}, create=True):
            self.assertEqual(sb.config_problem(), "mac_app_id")
        with patch.multiple(config, APP_ID=NEW_APP, SERVER_NODES={}, create=True):
            self.assertEqual(sb.config_problem(), "no_nodes")
        with patch.multiple(config, APP_ID=NEW_APP, SERVER_NODES={"node7": "h7"}, create=True):
            self.assertEqual(sb.config_problem(), "")


class FakeConsumer:
    def __init__(self, lines, stop):
        self.stdout, self.stop, self.pid, self.rc = iter(lines), stop, None, None

    def wait(self):
        self.stop.set()
        return 0

    def poll(self):
        return 0


class FakeGM:
    def __init__(self):
        self.handled, self.saved, self.synced, self.caught = [], 0, 0, []

    def sync(self, force=False):
        self.synced += 1

    def tail(self):
        pass

    def asks(self):
        pass

    def handle(self, ev):
        self.handled.append(ev["message_id"])
        return True

    def save(self):
        self.saved += 1

    def catch_up(self, since_ms, seen):
        self.caught.append(since_ms)

    def list_text(self):
        return "群列表"

    def set_grouped(self, name, on):
        return f"{name}:{on}"


class FakeDesk:
    def __init__(self):
        self.ran, self.cancelled, self.running = [], False, ""

    def run(self, text):
        self.ran.append(text)
        return "前台回复：" + text

    def busy(self):
        return self.running

    def status(self, queued):
        return f"空闲。排队 {queued} 条。"

    def cancel(self):
        self.cancelled = True
        return bool(self.running)

    def new(self):
        self.ran.append("<new>")


class LeaderTests(Base):
    def setUp(self):
        super().setUp()
        patcher = patch.multiple(config, APP_ID=NEW_APP, USER_OPEN_ID="ou_owner", create=True,
                                 REMOTE_HOSTS={n: n for n in NODES}, SERVER_NODES={n: n for n in NODES})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name, value in (("STATE", Path(self.tmp.name) / "server_state.json"), ("HERE", Path(self.tmp.name))):
            p = patch.object(sb, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.sent = []
        send = patch.object(common, "send", side_effect=lambda text, **kw: self.sent.append((text, kw)))
        send.start()
        self.addCleanup(send.stop)

    def _write_owner(self, home: Path, open_id="ou_owner", chat_id="oc_dm"):
        import server_frontdesk_exec as sfx
        lb = home / ".config" / "lark-bridge"
        lb.mkdir(parents=True, exist_ok=True)
        os.chmod(lb, 0o700)
        sfx.secure_write_atomic(
            lb / "server-owner.json",
            (json.dumps({"version": 1, "open_id": open_id, "chat_id": chat_id, "paired_at": 1000}) + "\n").encode(),
            mode=0o600, check_parent_private=True,
        )

    def leader(self, events, *, paired=True, consumer_wait=None, **kw):
        stop = threading.Event()
        self.stops.append(stop)
        self.gm = FakeGM()
        self.popened = []

        def popen(argv, **k):
            self.popened.append(argv)
            if consumer_wait is not None:
                class WaitingConsumer(FakeConsumer):
                    def wait(self_c):
                        consumer_wait()
                        stop.set()
                        return 0
                return WaitingConsumer([json.dumps(e) + "\n" for e in events], stop)
            return FakeConsumer([json.dumps(e) + "\n" for e in events], stop)
        import server_pairing
        self.desk = FakeDesk()
        home = Path(self.tmp.name) / ("home" if paired else "unpaired_home")
        if paired:
            self._write_owner(home)
        kw.setdefault("pairing", server_pairing.Desk(home=home))
        kw.setdefault("frontdesk", lambda: self.desk)
        kw.setdefault("groups_store", Path(self.tmp.name) / "groups.json")
        kw.setdefault("remote_state_path", Path(self.tmp.name) / "remote_state.json")
        kw.setdefault("style_state_path", Path(self.tmp.name) / "group_style.json")
        lead = sb.Leader("node7", NODES, self.root, stop=stop, transport=None, log=lambda m: None, popen=popen,
                         build=lambda t, s, l, o=None: self.gm, quiet=lambda *a: (True, []), sleep=lambda s: None,
                         **kw)
        return lead, stop

    def test_events_are_routed_once_and_only_the_owner_is_obeyed(self):
        group = {"message_id": "om_g1", "chat_type": "group", "chat_id": "oc_1"}
        events = [group, group, {"message_id": "om_d1", "chat_type": "p2p", "sender_id": "ou_owner",
                                 "chat_id": "oc_dm", "message_type": "text", "content": "/ping"},
                  {"message_id": "om_x", "chat_type": "p2p", "sender_id": "ou_someone", "content": "/ping"}]

        def wait_handled():
            deadline = time.time() + 5
            while "om_g1" not in self.gm.handled and time.time() < deadline:
                time.sleep(0.02)
        lead, stop = self.leader(events, consumer_wait=wait_handled)
        with patch.object(sb, "ensure_profile", return_value=""), patch.object(sb, "stop_bus") as stop_bus:
            self.assertEqual(lead.run(), "stopped")
        # By the time run() returns, quiescence has completed — no post-shutdown worker delay needed
        self.assertEqual(self.gm.handled, ["om_g1"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("pong", self.sent[0][0])
        self.assertEqual(self.sent[0][1]["user_id"], "ou_owner")
        self.assertEqual(self.popened[0][:5], [common.CLI, "--profile", common.PROFILE, "event", "consume"])
        stop_bus.assert_called()
        state = json.loads(sb.STATE.read_text())
        self.assertEqual(state["p2p_chat_id"], "oc_dm")
        self.assertIn("om_g1", state["seen"])
        info = json.loads((self.root / "leader.json").read_text())
        self.assertEqual((info["node"], info["active"]), ("node7", False))

    def test_never_leads_as_macbot_and_waits_for_quiet_buses(self):
        lead, _ = self.leader([])
        with patch.multiple(config, APP_ID=MAC_APP, MAC_APP_ID=MAC_APP, create=True):
            self.assertEqual(lead.run(), "mac_app_id")
        self.assertEqual(self.popened, [])
        lead, stop = self.leader([])
        lead.quiet = lambda *a: (stop.set() or False, ["node9"])
        self.assertEqual(lead.run(), "stopped")
        self.assertEqual(self.popened, [])  # no Lark connection while another bus may be up

    def test_unpaired_leader_keeps_groups_off(self):
        lead, _ = self.leader([{"message_id": "om_d", "chat_type": "p2p", "sender_id": "ou_owner",
                                "content": "/ping"}], paired=False)
        with patch.object(sb, "ensure_profile", return_value=""), patch.object(sb, "stop_bus"):
            lead.run()
        self.assertEqual(self.gm.synced, 0)
        import server_pairing
        self.assertEqual(self.sent, [(server_pairing.NOT_PAIRED, {"user_id": "ou_owner"})])  # no groups, no desk

    def test_stepping_down_ends_a_consumer_that_waits_for_events(self):
        lead, stop = self.leader([])
        reading = threading.Event()
        ended = threading.Event()

        class Blocking:
            pid = None

            def __init__(self):
                def _next():
                    reading.set()
                    ended.wait()
                    return ""
                self.stdout = iter(_next, "")

            def poll(self):
                return 0 if ended.is_set() else None

            def terminate(self):
                ended.set()

            def wait(self):
                return 0
        lead.popen = lambda argv, **k: Blocking()
        out = {}
        with patch.object(sb, "ensure_profile", return_value=""), patch.object(sb, "stop_bus"):
            t = threading.Thread(target=lambda: out.setdefault("why", lead.run()), daemon=True)
            t.start()
            self.assertTrue(reading.wait(5))
            stop.set()  # what maintenance does when leader.json names someone else
            t.join(5)
        self.assertEqual(out.get("why"), "stopped")
        self.assertTrue(ended.is_set())

    def test_steps_down_when_another_leader_claimed(self):
        import server_frontdesk_exec as sfx
        lead, stop = self.leader([])
        lead.claim()
        self.assertTrue(lead.still_leading())
        sfx.secure_write_atomic(
            self.root / "leader.json",
            (json.dumps({"version": 1, "node": "node8", "pid": os.getpid(), "epoch": "node8:1:2",
                         "since": time.time(), "active": True}) + "\n").encode("utf-8"),
            mode=0o600, check_parent_private=True,
        )
        self.assertFalse(lead.still_leading())
        lead.quiesce()


class NodeTests(Base):
    def setUp(self):
        super().setUp()
        patcher = patch.multiple(config, APP_ID=NEW_APP, REMOTE_HOSTS={n: n for n in NODES},
                                 SERVER_NODES={n: n for n in NODES}, create=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def node(self, stop, leader_factory, **kw):
        out = {}

        def go():
            out["rc"] = sb.run_node("node7", self.root, stop=stop, log=lambda m: None, leader_factory=leader_factory,
                                    relay_factory=lambda root, me, log: relay.Relay(root, me, poll_every=0.05),
                                    bus=lambda: "stopped", stop_own_bus=lambda log=None: True,
                                    heartbeat_every=0.05, leader_poll=0.05, **kw)
        t = threading.Thread(target=go, daemon=True)
        t.start()
        return t, out

    def test_one_process_per_node_heartbeat_and_lead(self):
        stop = threading.Event()
        self.stops.append(stop)
        led = threading.Event()

        class FakeLeader:
            def __init__(self, me, nodes, root, stop, transport, log):
                self.stop = stop

            def run(self):
                led.set()
                self.stop.wait()
                return "stopped"
        t, out = self.node(stop, FakeLeader)
        self.assertTrue(led.wait(5))
        hb = relay.read_heartbeat(self.root, "node7")
        deadline = time.time() + 3
        while not (hb or {}).get("leader") and time.time() < deadline:
            time.sleep(0.05)
            hb = relay.read_heartbeat(self.root, "node7")
        self.assertEqual((hb["leader"], hb["bus"]), (True, "stopped"))
        second = {}
        sb_thread = threading.Thread(target=lambda: second.setdefault("rc", sb.run_node(
            "node7", self.root, stop=threading.Event(), log=lambda m: None)), daemon=True)
        sb_thread.start()
        sb_thread.join(5)
        self.assertEqual(second["rc"], 3)  # the node lock is taken
        stop.set()
        t.join(5)
        self.assertEqual(out["rc"], 0)

    def test_crash_or_step_down_ends_the_process_for_the_restart_loop(self):
        stop = threading.Event()
        self.stops.append(stop)
        worker_entered = threading.Event()
        release_worker = threading.Event()
        quiesce_called = threading.Event()

        class Crashing:
            def __init__(self, *a, **k):
                self.worker = None

            def run(self):
                def slow_worker():
                    worker_entered.set()
                    release_worker.wait(5)
                self.worker = threading.Thread(target=slow_worker, daemon=True)
                self.worker.start()
                worker_entered.wait(5)
                raise RuntimeError("boom")

            def quiesce(self):
                quiesce_called.set()
                if self.worker is not None:
                    self.worker.join(5)
                return self.worker is None or not self.worker.is_alive()

        t, out = self.node(stop, Crashing)
        self.assertTrue(quiesce_called.wait(5))
        # Lifetime leader lock must remain held while the blocked worker is still finishing quiescence
        probe_lock = sb.leader_lock(self.root)
        self.assertFalse(probe_lock.try_acquire())
        release_worker.set()
        t.join(5)
        self.assertEqual(out["rc"], 1)
        self.assertTrue(probe_lock.try_acquire())  # released only after worker quiescence completed
        probe_lock.release()

    def test_misconfigured_node_serves_but_never_leads(self):
        stop = threading.Event()
        self.stops.append(stop)
        calls = []
        with patch.multiple(config, APP_ID=MAC_APP, MAC_APP_ID=MAC_APP, create=True):
            t, out = self.node(stop, lambda *a, **k: calls.append(1))
            time.sleep(0.4)
            self.assertEqual(calls, [])
            self.assertIsNotNone(relay.read_heartbeat(self.root, "node7"))
            stop.set()
            t.join(5)
        self.assertEqual(out["rc"], 0)


class WiringTests(Base):
    def test_groups_use_the_relay_for_links_writes_and_test_cleanup(self):
        import groups
        import remote_backend
        made = {}

        class GM:
            def __init__(self, adapter, **kw):
                made["adapter"], made["kw"] = adapter, kw
        transport = self.transport()
        runs = []
        transport.run = lambda cmd, **kw: runs.append(cmd) or subprocess.CompletedProcess(
            cmd, 0, b'{"ev":"result","ok":true}\n', b"")
        with patch.object(groups, "GroupManager", GM), patch.object(remote_backend.RemoteBackend, "start"), \
                patch.object(config, "REMOTE_HOSTS", {n: n for n in NODES}, create=True):
            gm = sb.build_groups(transport, threading.Event(), log=lambda m: None)
            backend = made["adapter"].remote.backend
            self.assertEqual(sorted(backend.links), NODES)
            self.assertEqual(backend.links["node8"].popen, transport.popen)
            self.assertIs(backend.run, transport.run)
            self.assertEqual(made["adapter"].local.list_agents(), [])
            self.assertEqual(gm.cleanup_test("/tmp/lark-bridge-tests-10010/x", "node9"), {"ok": True})
        self.assertEqual(runs, [remote.command("node9")])


if __name__ == "__main__":
    unittest.main()
