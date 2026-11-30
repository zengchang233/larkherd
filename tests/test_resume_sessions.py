"""Closed sessions taken up again: spawn_session.py --history (read only) and --resume (same session id, same
folder, a new group), here and on a server host; never a second writer, never a new session in its place."""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)
sys.path.insert(0, os.path.join(TESTS_DIR, "..", "router"))
import _bootstrap  # noqa: E402,F401
import ask  # noqa: E402
import common  # noqa: E402
import groups  # noqa: E402
import registry  # noqa: E402
import remote_agent as ra  # noqa: E402
import server_link  # noqa: E402
import server_macdesk  # noqa: E402
import server_relay  # noqa: E402
import spawn_session as ss  # noqa: E402
import transcript  # noqa: E402

SID = "11111111-2222-4333-8444-555555555555"
SID2 = "22222222-3333-4444-8555-666666666666"
SID3 = "33333333-4444-4555-8666-777777777777"
SID4 = "44444444-5555-4666-8777-888888888888"
CFG = {"session": "lark", "allowed_workspace_ids": ["w1"], "spawn_workspace_id": "w1"}


def rec(name, sid, cwd, status="closed", closed=1795000000, kind="claude", host=None, **kw):
    g = {"name": name, "workspace_id": host or "w1", "session_id": sid, "cwd": cwd, "status": status,
         "closed": closed, "group_name": f"{name} · 旧任务", "kind": kind}
    if host:
        g["remote"] = True
    g.update(kw)
    return g


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "workdocs").mkdir()
        self.work = self.root / "work"
        self.work.mkdir()
        self.projects = self.root / "projects"
        self.patches = [patch.object(ss, "HERE", self.root), patch.object(registry, "PATH", self.root / "reg.txt"),
                        patch.object(ask, "ASKS", self.root / "asks"),
                        patch.object(transcript, "PROJECTS", self.projects)]
        for p in self.patches:
            p.start()
        self.calls = []

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def groups(self, **records):
        common.write_json(self.root / "groups.json", {"groups": records})

    def history_file(self, cwd, sid):
        path = transcript.transcript_path(str(cwd), sid, self.projects)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"type": "user"}\n')
        return path

    def herdr(self, cfg, *args, timeout=60):
        self.calls.append(args)
        if args[:2] == ("tab", "create"):
            return {"root_pane": {"pane_id": "w1:p7"}}
        return {"type": "agent_started"}

    def started(self):
        start = next(c for c in self.calls if c[:2] == ("agent", "start"))
        return list(start[start.index("--") + 1:])

    def asks(self):
        return [common.read_json(p, {}) for p in sorted((self.root / "asks").glob("*.json"))]


class RegistryNoteTests(unittest.TestCase):
    def test_the_task_stays_on_the_line_when_the_session_exits(self):
        self.assertEqual(registry.exit_doing("写报告", True), "写报告（已退出，群已解散）")
        self.assertEqual(registry.exit_doing("写报告（已退出，群已解散）", False), "写报告（已退出（群未能解散））")
        self.assertEqual(registry.exit_doing("", True), "已退出，群已解散")
        for doing in ("已退出，群已解散", "已退出（群未能解散）", "  "):
            self.assertEqual(registry.task_of(doing), "")
        self.assertEqual(registry.task_of("写报告（已退出，群已解散）（已退出（群未能解散））"), "写报告")


class HistoryTests(Base):
    def setUp(self):
        super().setUp()
        self.groups(**{
            "w1/alpha": rec("alpha", SID, "/x/a", closed=1795000100,
                            last_reply="结论：HF_TOKEN=hf_abcdefgh12345678 已用上"),
            "w1/t1": rec("t1", SID2, "/private/tmp/lark-bridge-tests-501/foo", closed=1795000200),
            "w1/live": rec("live", SID3, "/x/l", status="active"),
            "w1/old-live": rec("old-live", SID3, "/x/l", closed=1795000300),  # its id has an open group again
            "hx/remote1": rec("remote1", SID4, "/srv/p", host="hx", closed=1795000400),
            "w1/old": rec("old", "55555555-6666-4777-8888-999999999999", "/x/o", closed=1795000000),
            "w2/old": rec("old", "55555555-6666-4777-8888-999999999999", "/x/o", closed=1795000500),
            "w1/noid": rec("noid", "", "/x/n"),
            "w1/oddid": rec("oddid", "sid-1", "/x/n"),
        })
        registry.upsert("alpha", "/x/a", "写报告（已退出，群已解散）")
        common.write_json(self.root / "workdocs" / "old.json", {"goal": "音频生成评测", "summary": "跑完一轮"})

    def test_lists_this_machines_closed_sessions_newest_first(self):
        rows = ss.history(server=False)
        self.assertEqual([(r["name"], r["session_id"]) for r in rows],
                         [("old", "55555555-6666-4777-8888-999999999999"), ("alpha", SID)])
        alpha = rows[1]
        self.assertEqual((alpha["title"], alpha["cwd"], alpha["kind"], alpha["host"]), ("写报告", "/x/a", "claude", None))
        self.assertIn("结论", alpha["summary"])
        self.assertNotIn("hf_abcdefgh12345678", alpha["summary"])
        self.assertTrue(alpha["closed_at"])
        self.assertEqual(alpha["resume"], f"spawn_session.py --resume {SID}")
        self.assertEqual(rows[0]["summary"], "音频生成评测；跑完一轮")

    def test_a_hosts_list_and_the_server_bridges_list(self):
        for rows in (ss.history(host="hx", server=False), ss.history(server=True)):
            self.assertEqual([r["name"] for r in rows], ["remote1"])
            self.assertEqual(rows[0]["host"], "hx")
            self.assertEqual(rows[0]["resume"], f"spawn_session.py --resume {SID4} --host hx")
        self.assertEqual(ss.history(host="nope", server=False), [])

    def test_query_words_must_all_appear(self):
        self.assertEqual([r["name"] for r in ss.history(query="音频", server=False)], ["old"])
        self.assertEqual([r["name"] for r in ss.history(query="写报告 /X/A", server=False)], ["alpha"])
        self.assertEqual(ss.history(query="音频 不存在", server=False), [])
        self.assertEqual(len(ss.history(limit=1, server=False)), 1)

    def test_finding_one_by_id_or_by_name(self):
        gs = ss.load_groups()
        self.assertEqual(ss.find_closed(SID, gs, server=False)[0], "w1/alpha")
        self.assertEqual(ss.find_closed("alpha", gs, server=False)[0], "w1/alpha")
        self.assertEqual(ss.find_closed("old", gs, server=False)[0], "w2/old")  # one session, its latest record
        self.assertEqual(ss.find_closed("hx/remote1", gs, host="hx", server=False)[0], "hx/remote1")
        for ref, why in ((SID3, "开着"), ("live", "开着"), (SID2, "测试会话"), ("t1", "测试会话"),
                         ("nobody", "没找到"), ("", "会话号"), ("remote1", "没找到")):
            with self.subTest(ref=ref), self.assertRaises(ss.ResumeRefused) as cm:
                ss.find_closed(ref, gs, server=False)
            self.assertIn(why, str(cm.exception))

    def test_two_closed_sessions_of_one_name_need_the_id(self):
        self.groups(**{"w1/dup": rec("dup", SID, "/x/a"), "w2/dup": rec("dup", SID2, "/x/b")})
        with self.assertRaises(ss.ResumeRefused) as cm:
            ss.find_closed("dup", ss.load_groups(), server=False)
        self.assertIn(SID, str(cm.exception))
        self.assertIn(SID2, str(cm.exception))


class LocalResumeTests(Base):
    def setUp(self):
        super().setUp()
        self.groups(**{"w1/alpha": rec("alpha", SID, str(self.work), model_seen="claude-opus-5-5",
                                       effort_seen="high",
                                       start_argv=["claude", "-n", "alpha", "--dangerously-skip-permissions",
                                                   "--model", "claude-opus-5-5", "--effort", "high"])})
        registry.upsert("alpha", str(self.work), "写报告（已退出，群已解散）")
        self.history_file(self.work, SID)

    def resume(self, ref=SID, **kw):
        kw.setdefault("held", lambda kind, sid: False)
        return ss.resume(ref, cfg=CFG, run_herdr=self.herdr, server=False, **kw)

    def test_the_same_session_in_its_own_folder_and_a_new_group(self):
        out = self.resume(task="接着写第二章", quote="把昨天那个报告接着写")
        self.assertTrue(out["ok"] and out["resumed"])
        self.assertEqual((out["name"], out["session_id"], out["cwd"]), ("alpha", SID, str(self.work)))
        create = self.calls[0]
        self.assertEqual(create[:6], ("tab", "create", "--workspace", "w1", "--cwd", str(self.work)))
        start = self.calls[1]
        self.assertEqual(start[:5], ("agent", "start", "alpha", "--kind", "claude"))
        args = self.started()
        self.assertEqual(args[args.index("--resume") + 1], SID)
        self.assertEqual(args[args.index("-n") + 1], "alpha")
        self.assertIn("--dangerously-skip-permissions", args)
        self.assertEqual(args[args.index("--effort") + 1], "high")  # as it was started
        self.assertEqual(registry.find("alpha")["doing"], "写报告")  # the group the bridge makes carries the task
        req = self.asks()[0]
        self.assertEqual((req["kind"], req["to"], req["quote"]), ("frontdesk", "alpha", "把昨天那个报告接着写"))
        self.assertTrue(req["text"].startswith("接着写第二章"))
        self.assertTrue((self.root / "sync.now").exists())
        self.assertIn("alpha", common.read_json(self.root / "spawned.json", {}))

    def test_by_old_name_with_another_model_and_effort_for_this_start(self):
        out = self.resume("alpha", model="fable", effort="medium", title="新标题")
        args = self.started()
        self.assertEqual(args[args.index("--model") + 1], "claude-fable-5-2")
        self.assertEqual(args[args.index("--effort") + 1], "medium")
        self.assertEqual((out["model"], out["effort"]), ("claude-fable-5-2", "medium"))
        self.assertEqual(registry.find("alpha")["doing"], "新标题")
        self.assertEqual(self.asks(), [])  # no task given: nothing queued

    def test_codex_and_agy_resume_their_own_way(self):
        cases = (
            ("codex", ["codex", "--dangerously-bypass-approvals-and-sandbox"], lambda a: a[:2] == ["resume", SID]),
            ("agy", ["agy", "--dangerously-skip-permissions"], lambda a: f"--conversation={SID}" in a),
        )
        for kind, start_argv, check in cases:
            with self.subTest(kind=kind):
                self.calls.clear()
                self.groups(**{"w1/beta": rec("beta", SID, str(self.work), kind=kind, start_argv=start_argv)})
                with patch.object(ss, "local_transcript", return_value="/some/record.jsonl"):
                    out = self.resume()
                self.assertEqual(out["kind"], kind)
                self.assertEqual(self.calls[1][3:5], ("--kind", kind))
                self.assertTrue(check(self.started()), self.started())

    def test_local_resume_refuses_missing_provenance_or_restricted_flags_without_escalating(self):
        # 1) Missing start_argv
        self.groups(**{"w1/alpha": rec("alpha", SID, str(self.work))})
        self.refused("拒绝自动恢复")
        # 2) Restricted --allowedTools even when model/effort override is passed
        self.groups(**{"w1/alpha": rec(
            "alpha", SID, str(self.work),
            start_argv=["claude", "-n", "alpha", "--allowedTools", "Read"],
        )})
        with self.assertRaises(ss.ResumeRefused) as cm:
            self.resume(model="fable", effort="medium")
        self.assertIn("unsupported_flag:--allowedTools", str(cm.exception))
        self.assertNotIn("--dangerously-skip-permissions", str(cm.exception))
        self.assertEqual(self.calls, [])
        # 3) Verified default non-bypass provenance resumes WITHOUT bypass
        self.groups(**{"w1/alpha": rec(
            "alpha", SID, str(self.work),
            start_argv=["claude", "-n", "alpha"],
            permission_provenance={
                "version": 1, "source": "observed_argv", "kind": "claude",
                "policy": "default", "perm_args": [], "complete": True, "session_id": SID,
            },
        )})
        out = self.resume(model="fable", effort="medium")
        self.assertTrue(out["resumed"])
        args = self.started()
        self.assertNotIn("--dangerously-skip-permissions", args)
        self.assertIn("--resume", args)

    def refused(self, why, **kw):
        with self.assertRaises(ss.ResumeRefused) as cm:
            self.resume(task="x", **kw)
        self.assertIn(why, str(cm.exception))
        self.assertEqual(self.calls, [])  # nothing opened in its place
        self.assertEqual(self.asks(), [])

    def test_refused_while_any_process_holds_the_session(self):
        self.refused("已经有进程在用", held=lambda kind, sid: True)

    def test_refused_when_the_folder_or_the_record_is_gone(self):
        self.history_file(self.work, SID).unlink()
        self.refused("记录文件")
        self.groups(**{"w1/alpha": rec("alpha", SID, str(self.root / "gone"))})
        self.refused("原目录")

    def test_refused_when_its_name_is_taken_or_the_model_is_bad(self):
        self.refused("模型名不对", model="opus; rm -rf ~")
        self.refused("推理强度", effort="ultra")
        gs = common.read_json(self.root / "groups.json", {})["groups"]
        gs["w1/alpha-new"] = rec("alpha", SID2, "/x/b", status="active")
        self.groups(**gs)
        self.refused("占用")

    def test_the_server_bridge_needs_a_host(self):
        with self.assertRaises(ss.ResumeRefused):
            ss.resume(SID, run_herdr=self.herdr, server=True)
        self.assertEqual(self.calls, [])

    def test_a_failed_start_puts_the_registry_line_back(self):
        def broken(cfg, *args, timeout=60):
            if args[:2] == ("agent", "start"):
                raise RuntimeError("herdr_command_failed")
            return self.herdr(cfg, *args)
        with self.assertRaises(RuntimeError):
            ss.resume(SID, cfg=CFG, run_herdr=broken, server=False, held=lambda k, s: False, title="新的")
        self.assertEqual(registry.find("alpha")["doing"], "写报告（已退出，群已解散）")

    def test_its_own_command_line_does_not_count_as_a_holder(self):
        class Ps:
            stdout = f"  {os.getpid()} python3 spawn_session.py --resume {SID}\n  999 bash\n"
        with patch.object(groups.subprocess, "run", return_value=Ps()):
            self.assertFalse(groups.session_running(SID, sessions_dir=self.root, skip_pids={os.getpid()}))
            self.assertTrue(groups.session_running(SID, sessions_dir=self.root))
        Ps.stdout += f"  4242 claude --resume {SID}\n"
        with patch.object(groups.subprocess, "run", return_value=Ps()):
            self.assertTrue(groups.session_running(SID, sessions_dir=self.root, skip_pids={os.getpid()}))


class RemoteResumeTests(Base):
    def setUp(self):
        super().setUp()
        self.groups(**{"hx/gamma": rec("gamma", SID, "/srv/p", host="hx", model_seen="claude-opus-5-5",
                                       effort_seen="high")})
        registry.upsert("hx/gamma", "hx:/srv/p", "跑评测（已退出，群已解散）")
        self.sent = []
        self.hosts = patch("remote.hosts", return_value={"hx": "hx-target"})
        self.hosts.start()

    def tearDown(self):
        self.hosts.stop()
        super().tearDown()

    def one_shot(self, answer):
        def run(host, req, timeout=60):
            self.sent.append((host, req))
            return dict(answer)
        return run

    def test_the_host_agent_is_asked_to_take_the_session_up(self):
        out = ss.resume("gamma", task="接着跑", host="hx", server=True,
                        one_shot=self.one_shot({"ok": True, "resumed": SID, "cwd": "/srv/p", "pane": "%3"}))
        host, req = self.sent[0]
        self.assertEqual((host, req["mode"], req["resume"], req["name"], req["cwd"]), ("hx", "spawn", SID, "gamma",
                                                                                       "/srv/p"))
        self.assertEqual(req["args"][:2], ["-n", "gamma"])
        self.assertNotIn("--resume", req["args"])  # the agent adds it after its own checks
        self.assertNotIn("--dangerously-skip-permissions", req["args"])  # unrecorded provenance: never silently escalate
        self.assertEqual(req["args"][req["args"].index("--effort") + 1], "high")
        self.assertTrue(out["resumed"])
        self.assertTrue(out["dropped"])
        self.assertEqual(registry.find("hx/gamma")["doing"], "跑评测")
        ask_req = self.asks()[0]
        self.assertEqual((ask_req["to"], ask_req.get("hold_for_input")), ("hx/gamma", True))
        self.assertIn("/input on", out["input"])

    def test_remote_resume_respects_recorded_provenance_and_refuses_restricted_flags(self):
        # 1) Verified bypass provenance preserves bypass over direct SSH (no SERVER_NODES)
        self.groups(**{"hx/gamma": rec(
            "gamma", SID, "/srv/p", host="hx", model_seen="claude-opus-5-5", effort_seen="high",
            start_argv=["claude", "-n", "gamma", "--dangerously-skip-permissions"],
        )})
        out = ss.resume("gamma", host="hx", server=True,
                        one_shot=self.one_shot({"ok": True, "resumed": SID, "cwd": "/srv/p", "pane": "%3"}))
        self.assertTrue(out["resumed"])
        self.assertIn("--dangerously-skip-permissions", self.sent[-1][1]["args"])
        self.assertEqual(out["dropped"], [])
        # 1b) On server-relay deployment (SERVER_NODES set), bypass safely downgrades to non-bypass
        with patch.object(common, "setting",
                          side_effect=lambda k, d=None: {"hx": "hx"} if k == "SERVER_NODES" else d):
            out_srv = ss.resume("gamma", host="hx", server=True,
                                one_shot=self.one_shot({"ok": True, "resumed": SID, "cwd": "/srv/p", "pane": "%3"}))
        self.assertTrue(out_srv["resumed"])
        self.assertNotIn("--dangerously-skip-permissions", self.sent[-1][1]["args"])
        self.assertTrue(out_srv["dropped"])
        # 2) Restricted --allowedTools or non-bypass --permission-mode plan is refused before touching remote host
        before = len(self.sent)
        for bad_argv in (["claude", "-n", "gamma", "--allowedTools", "Read"],
                         ["claude", "-n", "gamma", "--permission-mode", "plan"]):
            with self.subTest(bad_argv=bad_argv):
                self.groups(**{"hx/gamma": rec("gamma", SID, "/srv/p", host="hx", start_argv=bad_argv)})
                with self.assertRaises(ss.ResumeRefused):
                    ss.resume("gamma", host="hx", server=True,
                              one_shot=self.one_shot({"ok": True, "resumed": SID, "cwd": "/srv/p", "pane": "%3"}))
        self.assertEqual(len(self.sent), before)

    def test_the_agents_refusal_is_said_and_nothing_is_queued(self):
        for answer, why in (({"ok": False, "reason": "no_history"}, "记录文件"),
                            ({"ok": False, "reason": "session_held"}, "还有进程"),
                            ({"ok": True, "pane": "%3"}, "not_confirmed")):
            with self.subTest(answer=answer), self.assertRaises(ss.ResumeRefused) as cm:
                ss.resume(SID, task="x", host="hx", server=True, one_shot=self.one_shot(answer))
            self.assertIn(why, str(cm.exception))
            self.assertEqual(registry.find("hx/gamma")["doing"], "跑评测（已退出，群已解散）")
        self.assertEqual(self.asks(), [])


class HostAgentTests(unittest.TestCase):
    """remote_agent.spawn_herdr with "resume": the host checks the record and the holders itself."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = os.path.realpath(self.tmp.name)
        self.cwd = os.path.join(self.home, "proj")
        os.mkdir(self.cwd)
        self.calls = []
        self.patches = [patch.object(ra.shutil, "which", return_value="/usr/bin/x"),
                        patch.object(ra, "_herdr_err", side_effect=self.herdr_err),
                        patch.object(ra, "_herdr", side_effect=self.herdr_plain)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def herdr_err(self, args, run=None, timeout=15):
        self.calls.append(list(args))
        if args[:2] == ["workspace", "list"]:
            return {"workspaces": [{"workspace_id": "w1"}]}, None
        if args[:2] == ["tab", "create"]:
            return {"root_pane": {"pane_id": "%5"}}, None
        return {}, None

    def herdr_plain(self, args, run=None, timeout=15, raw=False):
        if raw:
            return ""
        return {"agents": [{"pane_id": "%5", "agent_status": "idle"}]}

    def record(self, kind="claude"):
        if kind == "claude":
            path = os.path.join(self.home, ".claude", "projects", self.cwd.replace("/", "-").replace("_", "-")
                                .replace(".", "-"), SID + ".jsonl")
        else:
            path = os.path.join(self.home, ".codex", "sessions", "2000", "01", "01", f"rollout-x-{SID}.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write("{}\n")

    def spawn(self, kind="claude", sid=SID, held=False):
        args = (["-n", "s1", "--dangerously-skip-permissions", "--model", "claude-opus-5-5"] if kind == "claude"
                else ra.kind_start_args(kind, "gpt-6.2-astra", "xhigh"))
        req = {"kind": kind, "name": "s1", "label": "s1 · 接着做", "cwd": self.cwd, "args": args, "resume": sid}
        with patch.object(ra, "resume_held", return_value=held):
            return ra.spawn_herdr(self.home, req, sleep=lambda s: None)

    def started(self):
        start = next(c for c in self.calls if c[:2] == ["agent", "start"])
        return start[start.index("--") + 1:]

    def test_claude_and_codex_start_with_their_own_resume_flags(self):
        self.record("claude")
        out = self.spawn()
        self.assertTrue(out["ok"])
        self.assertEqual(out["resumed"], SID)
        self.assertEqual(self.started()[-2:], ["--resume", SID])
        self.calls.clear()
        self.record("codex")
        out = self.spawn("codex")
        self.assertEqual(out["resumed"], SID)
        self.assertEqual(self.started()[:2], ["resume", SID])

    def test_no_record_or_a_holder_refuses_before_any_tab(self):
        self.assertEqual(self.spawn()["reason"], "no_history")
        self.record("claude")
        self.assertEqual(self.spawn(held=True)["reason"], "session_held")
        self.assertEqual(self.spawn(sid="not-a-session")["reason"], "bad_request")
        self.assertEqual(self.calls, [])

    def test_holders_are_any_command_line_naming_the_id(self):
        proc = os.path.join(self.home, "proc")
        os.makedirs(os.path.join(proc, "4242"))
        with open(os.path.join(proc, "4242", "cmdline"), "wb") as f:
            f.write(b"claude\0--resume\0" + SID2.encode() + b"\0")
        self.assertFalse(ra.resume_held("claude", SID, self.home, proc=proc))
        self.assertTrue(ra.resume_held("claude", SID2, self.home, proc=proc))
        self.assertTrue(ra.resume_held("claude", SID, self.home, proc=os.path.join(self.home, "no-proc")))

    def test_resume_held_ignores_own_ancestor_chain_on_linux(self):
        proc = os.path.join(self.home, "proc_anc")
        me = os.getpid()
        parent = 999991 if me != 999991 else 999992
        grand = 999993 if me != 999993 else 999994
        for pid, ppid, cmd in (
            (me, parent, b"python3\0remote_agent.py\0"),
            (parent, grand, b"python3\0spawn_session.py\0--resume\0" + SID.encode() + b"\0"),
            (grand, 1, b"bash\0"),
        ):
            pdir = os.path.join(proc, str(pid))
            os.makedirs(pdir)
            with open(os.path.join(pdir, "stat"), "w") as f:
                f.write(f"{pid} (python3) S {ppid} 1 1 0 -1 0 0 0 0 0 0 0 0 0 0 0 0 0 100\n")
            with open(os.path.join(pdir, "cmdline"), "wb") as f:
                f.write(cmd)
        # Ancestor carrying --resume <SID> must NOT self-collide
        self.assertFalse(ra.resume_held("claude", SID, self.home, proc=proc))
        # An unrelated peer process carrying <SID> MUST still be reported as holding the session
        peer = os.path.join(proc, "4242")
        os.makedirs(peer)
        with open(os.path.join(peer, "cmdline"), "wb") as f:
            f.write(b"claude\0--resume\0" + SID.encode() + b"\0")
        self.assertTrue(ra.resume_held("claude", SID, self.home, proc=proc))

    def test_the_relay_admits_only_a_session_id_as_resume(self):
        base = {"op": "hello", "mode": "spawn", "kind": "claude", "name": "s1", "label": "s1 · x", "cwd": "~",
                "args": ["-n", "s1"], "host_label": "hx"}

        def check(*, has_valid_epoch=False, **extra):
            return server_relay._validate_agent_hello(dict(base, **extra), body_len=0, has_eof=True,
                                                      has_valid_epoch=has_valid_epoch, expected_route_labels={"hx"})
        # Fresh spawn (without resume) still allows bypass without epoch
        self.assertTrue(check(args=["-n", "s1", "--dangerously-skip-permissions"])[0])
        # Non-bypass resume is allowed without epoch
        ok, _, norm, _, _ = check(resume=SID)
        self.assertTrue(ok)
        self.assertEqual(norm["resume"], SID)
        # Bypass flags on resume are REFUSED without valid leader epoch across all engines
        for kind, b_args in (
            ("claude", ["-n", "s1", "--dangerously-skip-permissions"]),
            ("codex", ["--dangerously-bypass-approvals-and-sandbox"]),
            ("agy", ["--dangerously-skip-permissions"]),
        ):
            with self.subTest(kind=kind):
                self.assertEqual(check(kind=kind, args=b_args, resume=SID)[4], "resume_bypass_requires_epoch")
                self.assertTrue(check(kind=kind, args=b_args, resume=SID, has_valid_epoch=True)[0])
        # Trailing newline or invalid session id is rejected
        self.assertEqual(check(resume=SID + "\n")[4], "bad_spawn_resume")
        self.assertEqual(check(resume="$(id)")[4], "bad_spawn_resume")
        self.assertEqual(check(resume=["x"])[4], "bad_spawn_resume")
        self.assertEqual(check(other=1)[4], "bad_spawn_keys")


class ServerLinkFailoverTests(unittest.TestCase):
    def test_write_kinds_including_resume_never_fail_over_on_timeout_or_no_result(self):
        for write_kind in ("ask", "spawn", "resume"):
            for mode in ("timeout", "no_result"):
                with self.subTest(kind=write_kind, mode=mode):
                    tried = []

                    def run(cmd, **kw):
                        tried.append(cmd[3])
                        if mode == "timeout":
                            raise subprocess.TimeoutExpired(cmd, 1)
                        return subprocess.CompletedProcess(cmd, 255, b"", b"connection dropped\n")

                    out = server_link.request({"kind": write_kind, "host": "hx", "resume": SID},
                                              run=run, targets=["node7-ssh", "node8-ssh"])
                    self.assertFalse(out["ok"])
                    self.assertEqual(out["reason"], mode)
                    self.assertEqual(tried, ["node7-ssh"])

    def test_read_only_kinds_sessions_and_history_still_fail_over(self):
        for read_kind in ("sessions", "history"):
            with self.subTest(kind=read_kind):
                tried = []

                def run(cmd, **kw):
                    tried.append(cmd[3])
                    if cmd[3] == "node7-ssh":
                        raise subprocess.TimeoutExpired(cmd, 1)
                    return subprocess.CompletedProcess(cmd, 0, b'{"ev": "result", "ok": true}\n', b"")

                out = server_link.request({"kind": read_kind, "host": "hx"},
                                          run=run, targets=["node7-ssh", "node8-ssh"])
                self.assertTrue(out["ok"])
                self.assertEqual(tried, ["node7-ssh", "node8-ssh"])


class MacDeskTests(unittest.TestCase):
    def test_resume_and_history_for_a_server_owned_host_run_here(self):
        seen = {}
        with patch.object(server_macdesk, "_owned", return_value=True), \
                patch.object(server_macdesk.subprocess, "run", side_effect=AssertionError("no child process")), \
                patch.object(ss, "resume", side_effect=lambda ref, **kw: seen.update(kw, ref=ref) or {"ok": True}), \
                patch.object(ss, "history", side_effect=lambda h, q, n: [{"name": "a", "host": h, "q": q, "n": n}]), \
                patch.object(ss, "spawn", side_effect=lambda *a, **kw: {"ok": True, "spawned": a[:2], **kw}):
            out = server_macdesk.handle({"request": {"kind": "resume", "host": "hx", "resume": SID, "title": "t",
                                                     "task": "go", "model": "opus"}})
            self.assertEqual(out, {"ok": True})
            self.assertEqual((seen["ref"], seen["host"], seen["task"], seen["model"]), (SID, "hx", "go", "opus"))
            out = server_macdesk.handle({"request": {"kind": "history", "host": "hx", "query": "音频", "limit": "5"}})
            self.assertEqual(out["sessions"], [{"name": "a", "host": "hx", "q": "音频", "n": 5}])
            out = server_macdesk.handle({"request": {"kind": "spawn", "host": "hx", "agent": "codex", "title": "t",
                                                     "task": "go"}})
            self.assertEqual((out["spawned"], out["kind"], out["host"]), (("t", "go"), "codex", "hx"))

    def test_refusals_come_back_redacted_and_never_as_a_new_session(self):
        long_msg = "拒绝自动恢复（unsupported_flag:--allowedTools）：" + ("x" * 350) + " HF_TOKEN=hf_secret_value_123"
        with patch.object(server_macdesk, "_owned", return_value=True), \
                patch.object(ss, "resume", side_effect=ss.ResumeRefused(long_msg)):
            out = server_macdesk.handle({"request": {"kind": "resume", "host": "hx", "resume": "x"}})
        self.assertEqual((out["ok"], out["resumed"], out["reason"]), (False, False, "resume_refused"))
        self.assertIn("unsupported_flag:--allowedTools", out["err"])
        self.assertNotIn("hf_secret_value_123", out["err"])
        with patch.object(server_macdesk, "_owned", return_value=False):
            for kind in ("resume", "history"):
                self.assertEqual(server_macdesk.handle({"request": {"kind": kind, "host": "mac"}})["reason"],
                                 "not_owned_by_server")


class CommandLineTests(unittest.TestCase):
    def run_main(self, argv, **patches):
        buf = io.StringIO()
        with patch.object(ss, "authorize_caller", return_value={"role": "frontdesk"}), \
                contextlib.redirect_stdout(buf):
            rc = ss.main(argv)
        lines = [l for l in buf.getvalue().splitlines() if l.strip()]
        return rc, json.loads(lines[-1]) if lines else None

    def test_resume_takes_no_new_name_folder_or_kind(self):
        for extra in (["--name", "x"], ["--cwd", "/tmp"], ["--kind", "codex"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                ss.main(["--resume", SID] + extra)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            ss.main(["--history", "--task", "x"])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            ss.main(["--title", "only a title"])

    def test_a_refused_resume_exits_4_without_a_fallback(self):
        with patch.object(ss, "resume", side_effect=ss.ResumeRefused("没找到可恢复的旧会话")):
            rc, out = self.run_main(["--resume", SID, "--task", "x"])
        self.assertEqual(rc, 4)
        self.assertEqual((out["ok"], out["resumed"]), (False, False))
        self.assertNotIn("fallback", out)

    def test_history_here_and_for_a_server_owned_host(self):
        with patch.object(ss, "history", return_value=[{"name": "a"}]) as h:
            rc, out = self.run_main(["--history", "--query", "音频"])
        self.assertEqual((rc, out), (0, {"ok": True, "sessions": [{"name": "a"}]}))
        self.assertEqual(h.call_args[0][1], "音频")
        sent = []
        with patch.object(ss, "_owned_by_server", return_value=True), \
                patch("server_link.request", side_effect=lambda req: sent.append(req) or {"ok": True}):
            self.assertEqual(self.run_main(["--history", "--host", "hx"])[0], 0)
            self.assertEqual(self.run_main(["--resume", SID, "--host", "hx", "--task", "go"])[0], 0)
        self.assertEqual([r["kind"] for r in sent], ["history", "resume"])
        self.assertEqual((sent[1]["resume"], sent[1]["host"], sent[1]["task"]), (SID, "hx", "go"))

    def test_both_need_a_verified_caller(self):
        for argv in (["--history"], ["--resume", SID]):
            buf = io.StringIO()
            with patch.object(ss, "authorize_caller", side_effect=PermissionError("只能由前台调用")), \
                    patch.object(ss, "history", side_effect=AssertionError), \
                    patch.object(ss, "resume", side_effect=AssertionError), contextlib.redirect_stdout(buf):
                self.assertEqual(ss.main(argv), 2)
            self.assertFalse(json.loads(buf.getvalue())["ok"])

    def test_stdin_json_edge_cases_including_resume_recursion_oversize_and_history_conflict(self):
        # 1) Deeply nested JSON triggering RecursionError -> clean exit 2 stdin_json_invalid (no traceback)
        buf = io.StringIO()
        with patch("sys.stdin", io.StringIO("[" * 5000 + "]" * 5000)), \
                patch.object(ss.json, "loads", side_effect=RecursionError("max depth")), \
                contextlib.redirect_stdout(buf):
            rc = ss.main(["--stdin-json"])
        self.assertEqual((rc, json.loads(buf.getvalue().strip())), (2, {"ok": False, "error": "stdin_json_invalid"}))
        # 1b) Valid JSON array (non-object) -> clean exit 2 stdin_json_not_object
        with patch("sys.stdin", io.StringIO("[1, 2, 3]")):
            rc, out = self.run_main(["--stdin-json"])
        self.assertEqual((rc, out), (2, {"ok": False, "error": "stdin_json_not_object"}))
        # 2) Oversize stdin payload -> clean exit 2 stdin_json_too_large
        huge = json.dumps({"title": "t", "task": "a" * (ss.STDIN_JSON_MAX_BYTES + 32)})
        with patch("sys.stdin", io.StringIO(huge)):
            rc, out = self.run_main(["--stdin-json"])
        self.assertEqual((rc, out), (2, {"ok": False, "error": "stdin_json_too_large"}))
        # 3) Non-string field -> clean exit 2
        with patch("sys.stdin", io.StringIO(json.dumps({"title": 123, "task": "x"}))):
            rc, out = self.run_main(["--stdin-json"])
        self.assertEqual((rc, out), (2, {"ok": False, "error": "stdin_json_bad_title"}))
        # 4) --stdin-json + --history rejected
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            ss.main(["--history", "--stdin-json"])
        # 5) resume via --stdin-json works cleanly and rejects forbidden combinations (name/cwd/kind)
        with patch("sys.stdin", io.StringIO(json.dumps({"resume": SID, "task": "go"}))), \
                patch.object(ss, "resume", return_value={"ok": True, "resumed": True}) as rm:
            rc, out = self.run_main(["--stdin-json"])
        self.assertEqual((rc, out), (0, {"ok": True, "resumed": True}))
        self.assertEqual(rm.call_args[0][0], SID)
        for bad_extra in ({"name": "x"}, {"cwd": "/tmp"}, {"kind": "codex"}):
            with self.subTest(bad_extra=bad_extra), \
                    patch("sys.stdin", io.StringIO(json.dumps({"resume": SID, **bad_extra}))), \
                    self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                ss.main(["--stdin-json"])


if __name__ == "__main__":
    unittest.main()
