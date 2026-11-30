"""Switchable front desk engine (frontdesk_engine.py, bridge.Runner, identity): claude by default, agy on request."""
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "router"))
import frontdesk_engine as fde  # noqa: E402
import identity  # noqa: E402

# recorded from agy 1.5.17 (scratch folder, test prompt), trimmed
AGY_OK = [
    {"event": "init", "conversation_id": "c-1", "init": {"model": "gemini-4-neon", "cwd": "/x",
                                                        "permission_mode": "always-proceed"}},
    {"event": "step_update", "step_update": {"conversation_id": "c-1", "step_index": 0, "state": "DONE",
                                             "step_type": "user_input"}},
    {"event": "step_update", "step_update": {"conversation_id": "c-1", "step_index": 2, "state": "ACTIVE",
                                             "step_type": "tool", "tool_name": "read_file",
                                             "tool_info": {"name": "read_file", "parameters": {"Path": "/tmp/p.png"}}}},
    {"event": "step_update", "step_update": {"conversation_id": "c-1", "step_index": 3, "state": "ACTIVE",
                                             "step_type": "agent_response", "text_delta": "PINEAPPLE "}},
    {"event": "step_update", "step_update": {"conversation_id": "c-1", "step_index": 3, "state": "DONE",
                                             "step_type": "agent_response", "text_delta": "5.\n"}},
    {"event": "result", "result": {"conversation_id": "c-1", "status": "SUCCESS", "response": "PINEAPPLE 5.\n",
                                   "duration_seconds": 3.3, "num_turns": 1}},
]
AGY_TIMEOUT = {"event": "result", "result": {"conversation_id": "c-2", "status": "ERROR", "response": "",
                                             "error": "print timeout after 4s with the turn still in progress",
                                             "finished_reason": "print_timeout", "num_turns": 1}}


def agy_engine(tmp, timeout=0, memory=None):
    return fde.AgyEngine(binary="agy", model="gemini-4-neon", effort="xhigh", system="SYS",
                         workdir=tmp, router_dir=tmp / "router", memory_dir=memory, timeout_s=timeout)


class Kinds(unittest.TestCase):
    def test_default_and_bad_values(self):
        self.assertEqual(fde.current_kind({}), "claude")
        self.assertEqual(fde.current_kind({}, "agy"), "agy")
        self.assertEqual(fde.current_kind({"frontdesk_kind": "agy"}), "agy")
        self.assertEqual(fde.current_kind({"frontdesk_kind": "rm -rf"}), "claude")

    def test_switch_text(self):
        st = {"session_id": "e3dc", "frontdesk_kind": "claude"}
        reply, new = fde.switch_text(st, "", busy=False)
        self.assertIsNone(new)
        self.assertIn("Claude", reply)
        self.assertIn("e3dc", reply)
        reply, new = fde.switch_text(st, "agy", busy=True)
        self.assertEqual(new, "agy")
        self.assertIn("当前这一轮做完后生效", reply)
        self.assertIn("新会话", reply)
        self.assertEqual(fde.switch_text(st, "Gemini", busy=False)[1], "agy")
        self.assertIsNone(fde.switch_text(st, "claude", busy=False)[1])  # already
        self.assertIsNone(fde.switch_text(st, "gpt", busy=False)[1])
        back, new = fde.switch_text({"session_id": "e3dc", "frontdesk_kind": "agy"}, "claude", busy=False)
        self.assertEqual(new, "claude")
        self.assertIn("接着它原来的会话 e3dc", back)


class ClaudeEngineTests(unittest.TestCase):
    def test_command_like_before(self):
        eng = fde.ClaudeEngine("claude", ["--dangerously-skip-permissions"], ["--model", "m", "--effort", "xhigh"],
                               "SYS", parent_session="par")
        cmd = eng.command("hi", {"session_id": "s1"})
        self.assertEqual(cmd[:5], ["claude", "-p", "--output-format", "stream-json", "--verbose"])
        self.assertNotIn("hi", cmd)
        self.assertNotIn("SYS", cmd)
        self.assertNotIn("--append-system-prompt", cmd)
        self.assertEqual(cmd[-2:], ["--resume", "s1"])
        self.assertEqual(eng.command("hi", {})[-3:], ["--resume", "par", "--fork-session"])
        self.assertNotIn("--resume", eng.command("hi", {"fresh_next": True}))

    def test_outcome(self):
        eng = fde.ClaudeEngine("claude", [], [], "SYS")
        t = fde.Turn()
        eng.on_event({"type": "result", "result": "好", "is_error": True, "session_id": "s"}, t)
        self.assertEqual(eng.outcome(t, 0)[0], "（出错）好")
        self.assertIn("没有拿到回复", eng.outcome(fde.Turn(), 1, "tail")[0])


class AgyEngineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def test_command(self):
        eng = agy_engine(self.tmp, timeout=7200)
        cmd = eng.command("hi", {"session_id": "claude-sid"})
        self.assertEqual(cmd[:9], ["agy", "--input-format", "stream-json", "--output-format", "stream-json",
                                   "--model", "gemini-4-neon", "--effort", "xhigh"])
        self.assertNotIn("-p", cmd)
        self.assertNotIn("hi", cmd)
        self.assertIn("--dangerously-skip-permissions", cmd)
        self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "7200s")
        self.assertNotIn("--resume", cmd)  # the Claude session id is never handed to agy
        self.assertEqual(eng.command("hi", {"agy_conversation_id": "c-1"})[-2:], ["--resume", "c-1"])
        self.assertNotIn("--print-timeout", agy_engine(self.tmp).command("hi", {}))

    def test_stream_parsing_and_success(self):
        eng, t = agy_engine(self.tmp), fde.Turn()
        for ev in AGY_OK[:3]:
            eng.on_event(ev, t)
        self.assertEqual(t.session_id, "c-1")
        self.assertEqual(t.last_tool, "read_file: /tmp/p.png")
        eng.on_event(AGY_OK[3], t)
        self.assertEqual(t.last_text, "PINEAPPLE")  # partial text shows in /status
        for ev in AGY_OK[4:]:
            eng.on_event(ev, t)
        self.assertEqual(t.last_text, "PINEAPPLE 5.")
        self.assertEqual(eng.outcome(t, 0)[0], "PINEAPPLE 5.")

    def test_timeout_error_crash_and_lost_conversation(self):
        eng = agy_engine(self.tmp, timeout=600)
        t = fde.Turn()
        eng.on_event(AGY_TIMEOUT, t)
        self.assertTrue(eng.outcome(t, 3)[0].startswith("（超时）agy 这一轮超过 10 分钟"))
        t = fde.Turn()
        eng.on_event({"event": "result", "result": {"status": "ERROR", "error": "RESOURCE_EXHAUSTED quota"}}, t)
        self.assertEqual(eng.outcome(t, 1)[0], "（出错）agy：RESOURCE_EXHAUSTED quota")
        self.assertIn("agy 进程异常退出（exit 1）", eng.outcome(fde.Turn(), 1, "boom")[0])
        t = fde.Turn(resume="old-id")  # agy silently starts a new conversation for an unknown id
        for ev in AGY_OK:
            eng.on_event(ev, t)
        self.assertTrue(eng.outcome(t, 0)[0].startswith("（通道说明：agy 前台原来的对话找不到了"))

    def test_rules_file_and_first_turn_handoff(self):
        mem = self.tmp / "memory"
        mem.mkdir()
        (mem / "MEMORY.md").write_text("- index\n")
        (mem / "a.md").write_text("---\nname: a\ndescription: 学术项目不提许可\nmetadata:\n  type: feedback\n---\n\n正文 A\n")
        (self.tmp / fde.LOCAL_RULES).write_text("# 本机补充\n\n- 网关规矩\n")
        (self.tmp / fde.AGY_NOTES).write_text("- 用户喜欢短回复\n")
        eng = agy_engine(self.tmp, memory=mem)
        self.assertEqual(eng.prepare({}, "派个活"), "派个活")  # no handoff file: nothing to point at
        self.assertNotIn("## 交接", (self.tmp / fde.RULES_FILE).read_text())
        (self.tmp / fde.HANDOFF).write_text("交接摘要\n")
        first = eng.prepare({}, "派个活")
        self.assertTrue(first.startswith("（通道说明：你是第一次接手 Lark 前台。先读 "))
        self.assertIn(fde.HANDOFF, first)
        self.assertTrue(first.endswith("派个活"))
        self.assertEqual(eng.prepare({"agy_conversation_id": "c-1"}, "再来"), "再来")
        rules = (self.tmp / fde.RULES_FILE).read_text()
        for piece in ("## 通道规则\nSYS", "没有 ListAgents", "### 学术项目不提许可\n正文 A", "## 本机补充\n- 网关规矩",
                      "## 你自己记下的\n- 用户喜欢短回复", fde.HANDOFF):
            self.assertIn(piece, rules)
        self.assertNotIn("name: a", rules)  # frontmatter dropped
        self.assertNotIn("# 本机补充\n\n- 网关", rules)

    def test_rules_stay_under_agys_cap(self):
        mem = self.tmp / "memory"
        mem.mkdir()
        (mem / "big.md").write_text("---\ndescription: 大\n---\n" + "很长的一行记忆内容。\n" * 4000)
        text = fde.render_rules("SYS", self.tmp, self.tmp, mem)
        self.assertLess(len(text.encode("utf-8")), 24_000)
        self.assertIn("全文见", text)
        (self.tmp / fde.LOCAL_RULES).write_text("规矩\n" * 10000)
        self.assertLess(len(fde.render_rules("SYS", self.tmp, self.tmp, mem).encode("utf-8")), 24_000)


FAKE_AGY = r'''#!/usr/bin/env python3
import json, os, sys, time
argv = sys.argv[1:]
cid = argv[argv.index("--resume") + 1] if "--resume" in argv else "conv-new"
log = os.environ.get("FAKE_LOG")
rec_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frontdesk.process.json")
rec = None
for _ in range(40):
    try:
        cand = json.load(open(rec_path))
        if cand.get("pid") == os.getpid():
            rec = cand
            break
    except Exception:
        pass
    time.sleep(0.01)
raw_in = sys.stdin.read().strip()
msg = json.loads(raw_in.splitlines()[0])
assert msg.get("event") == "user", msg
prompt = msg["message"]["content"]
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "calls.jsonl"), "a") as f:
    f.write(json.dumps({"argv": argv, "prompt": prompt, "cwd": os.getcwd(), "pid": os.getpid(), "record": rec}) + "\n")
if "FLAKY" in prompt and not os.path.exists(os.path.join(os.path.dirname(os.path.abspath(__file__)), "flaked")):
    open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "flaked"), "w").close()
    print(json.dumps({"event": "result", "result": {"status": "ERROR", "num_turns": 0,
                      "error": "failed to start conversation: backend returned an empty conversation id"}}))
    sys.exit(1)
if "SLOW" in prompt:
    print(json.dumps({"event": "init", "conversation_id": cid, "init": {}}), flush=True)
    time.sleep(30)
rules = open("GEMINI.md").read()
print(json.dumps({"event": "init", "conversation_id": cid, "init": {"model": "gemini-4-neon"}}), flush=True)
print(json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS",
                  "response": "ok:" + prompt[-12:] + ":rules=" + str("没有 ListAgents" in rules), "num_turns": 1}}))
'''


class RunnerWithFakeAgy(unittest.TestCase):
    """bridge.Runner switching between a fake claude and a fake agy; no real model is called."""

    def setUp(self):
        import shutil
        import bridge
        import server_frontdesk_exec as sfx
        self.bridge = bridge
        self.d = Path(tempfile.mkdtemp())
        self.agy = self.d / "agy"
        self.agy.write_text(FAKE_AGY)
        self.agy.chmod(self.agy.stat().st_mode | stat.S_IEXEC)
        self.claude = self.d / "claude"
        self.claude.write_text("#!/usr/bin/env python3\nimport json,sys\na=sys.argv[1:]\n"
                               "prompt=sys.stdin.read()\n"
                               "sid=a[a.index('--resume')+1] if '--resume' in a else 'claude-new'\n"
                               "print(json.dumps({'type':'system','session_id':sid}))\n"
                               "print(json.dumps({'type':'result','result':'claude:'+prompt[-8:],"
                               "'session_id':sid,'num_turns':1}))\n")
        self.claude.chmod(self.claude.stat().st_mode | stat.S_IEXEC)
        shutil.copy2(Path(__file__).resolve().parents[1] / "router" / "server_frontdesk_exec.py",
                     self.d / "server_frontdesk_exec.py")
        manifest = {
            "version": 1,
            "claude_bin": str(self.claude),
            "agy_bin": str(self.agy),
            "workdir": str(self.d),
            "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
        }
        sfx.secure_write_atomic(self.d / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest), mode=0o600)
        (self.d / fde.HANDOFF).write_text("交接摘要\n")
        self.patches = [patch.object(bridge, k, v) for k, v in {
            "CLAUDE": str(self.claude), "AGY": str(self.agy), "WORKDIR": self.d, "HERE": self.d,
            "STATE": self.d / "state.json", "FRONTDESK_RECORD": self.d / "frontdesk.process.json",
            "PERM_ARGS": ["--dangerously-skip-permissions"], "AGY_TIMEOUT": 0}.items()]
        self.patches.append(patch.object(bridge.common, "setting", lambda k, d=None: {
            "FRONTDESK_MODEL": "claude-opus-5-5", "FRONTDESK_EFFORT": "xhigh",
            "FRONTDESK_MEMORY_DIR": str(self.d / "nomem")}.get(k, d)))
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def calls(self):
        return [json.loads(x) for x in (self.d / "calls.jsonl").read_text().splitlines()]

    def test_switch_back_and_forth_keeps_both_sessions(self):
        state = {"session_id": "e3dc5101", "seen": [], "fresh_next": False}
        r = self.bridge.Runner(state)
        self.assertEqual(r.run("问进度"), "claude:问进度")  # default claude, resumes its session
        state["frontdesk_kind"] = "agy"                    # /frontdesk agy
        out = r.run("派个活给 humanize")
        self.assertTrue(out.startswith("ok:") and out.endswith("rules=True"), out)
        self.assertEqual(state["agy_conversation_id"], "conv-new")
        self.assertEqual(state["session_id"], "e3dc5101")  # the Claude session is never written by agy
        first = self.calls()[0]
        self.assertIn("第一次接手", first["prompt"])
        self.assertNotIn("第一次接手", " ".join(first["argv"]))
        self.assertNotIn("-p", first["argv"])
        self.assertIn("--input-format", first["argv"])
        self.assertNotIn("--resume", first["argv"])
        self.assertEqual(first["record"]["pid"], first["pid"])  # identity record names the running agy
        self.assertEqual(first["record"]["cwd"], os.path.realpath(str(self.d)))
        self.assertEqual(first["record"]["kind"], "agy")
        self.assertTrue(first["record"]["process_start"])
        self.assertFalse((self.d / "frontdesk.process.json").exists())  # removed after the turn
        r.run("带图片：/tmp/a.png 看看")
        second = self.calls()[1]
        self.assertEqual(second["argv"][-2:], ["--resume", "conv-new"])
        self.assertNotIn("第一次接手", second["prompt"])
        state["frontdesk_kind"] = "claude"                 # /frontdesk claude
        self.assertEqual(r.run("回来了"), "claude:回来了")
        self.assertEqual(state["session_id"], "e3dc5101")
        self.assertIn("前台：Claude", r.status(0))

    def test_a_conversation_that_did_not_start_is_retried_once(self):
        state = {"session_id": "e3dc5101", "frontdesk_kind": "agy", "seen": []}
        r = self.bridge.Runner(state)
        out = r.run("FLAKY 第一条")
        self.assertTrue(out.startswith("ok:"), out)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(state["agy_conversation_id"], "conv-new")

    def test_cancel_a_running_agy_turn(self):
        import threading
        state = {"session_id": "e3dc5101", "frontdesk_kind": "agy", "agy_conversation_id": "c-9", "seen": []}
        r = self.bridge.Runner(state)
        out = {}
        th = threading.Thread(target=lambda: out.setdefault("reply", r.run("SLOW 长任务")))
        th.start()
        for _ in range(100):
            if r.proc and r.turn and r.turn.session_id:
                break
            __import__("time").sleep(0.05)
        self.assertIn("agy（Gemini）", r.status(0))
        state["frontdesk_kind"] = "claude"  # a switch while busy applies after this turn
        self.assertIn("这一轮做完后换成 Claude", r.status(0))
        self.assertTrue(r.cancel())
        th.join(10)
        self.assertEqual(out["reply"], "已取消当前任务。")
        self.assertEqual(state["agy_conversation_id"], "c-9")
        self.assertFalse((self.d / "frontdesk.process.json").exists())


class IdentityForAgyFrontDesk(unittest.TestCase):
    def test_record_names_the_front_desk_only_for_that_live_process(self):
        import socket
        d = Path(tempfile.mkdtemp())
        rec = d / "frontdesk.process.json"
        host = socket.gethostname()
        rec.write_text(json.dumps({"version": 1, "host": host, "pid": 500, "process_start": "test:500",
                                   "kind": "agy", "cwd": "/fd", "comm": "agy", "session": "c-1"}))
        parents = {700: 600, 600: 500, 500: 1}
        names = {700: "bash", 600: "zsh", 500: "agy"}
        snaps = {500: {"pid": 500, "uid": os.getuid(), "comm": "agy", "process_start": "test:500"}}
        info = identity.calling_session(700, parent=parents.get, sessions_root=d / "none", groups_path=d / "g.json",
                                        comm=names.get, env={}, frontdesk_record=rec, workers_path=d / "w.json",
                                        snapshot=snaps.get, host=host)
        self.assertEqual(info["role"], "frontdesk")
        self.assertEqual((info["pid"], info["kind"], info["cwd"], info["sessionId"]), (500, "agy", "/fd", "c-1"))
        self.assertEqual(info["record_token"], (host, 500, "test:500", "agy"))
        # PID reused by a different process or start generation fails closed
        names[500] = "python3"
        self.assertIsNone(identity.calling_session(700, parent=parents.get, sessions_root=d / "none",
                                                   groups_path=d / "g.json", comm=names.get, env={},
                                                   frontdesk_record=rec, workers_path=d / "w.json",
                                                   snapshot=snaps.get, host=host))
        names[500] = "agy"
        snaps[500] = {"pid": 500, "uid": os.getuid(), "comm": "agy", "process_start": "test:999"}
        # Unbound agy ancestor (stale start token) is flagged unverified, never frontdesk
        stale = identity.calling_session(700, parent=parents.get, sessions_root=d / "none",
                                         groups_path=d / "g.json", comm=names.get, env={},
                                         frontdesk_record=rec, workers_path=d / "w.json",
                                         snapshot=snaps.get, host=host)
        self.assertEqual(stale["role"], "unverified")

    def test_ask_accepts_verified_frontdesk_and_rejects_handcrafted_cwd_dict(self):
        import ask
        import socket
        d = Path(tempfile.mkdtemp())
        rec = d / "frontdesk.process.json"
        host = socket.gethostname()
        rec.write_text(json.dumps({"version": 1, "host": host, "pid": 500, "process_start": "test:500",
                                   "kind": "agy", "cwd": "/fd", "comm": "agy", "session": "c-1"}))
        snap = lambda pid: {"pid": pid, "uid": os.getuid(), "comm": "agy", "process_start": "test:500"}
        verified = identity._frontdesk_at(500, rec, lambda pid: "agy", snapshot=snap, host=host)
        self.assertTrue(ask.is_frontdesk(verified, record_path=rec, comm=lambda pid: "agy", snapshot=snap, host=host))
        # Handcrafted cwd-only dict without verified frontdesk role/token is rejected
        self.assertFalse(ask.is_frontdesk({"name": "frontdesk", "cwd": "/fd", "pid": 500},
                                          record_path=rec, comm=lambda pid: "agy", snapshot=snap, host=host))


class LookAndMenu(unittest.TestCase):
    """Engine-colored reply cards and the DM quick menu (labels sent as text)."""

    def test_model_labels_come_from_the_model_id(self):
        self.assertEqual(fde.model_label("claude", "claude-opus-5-5"), "Opus 5.5")
        self.assertEqual(fde.model_label("claude", "claude-fable-5-2"), "Fable 5.2")
        self.assertEqual(fde.model_label("agy", "gemini-4-neon"), "4 Neon")
        self.assertEqual(fde.model_label("claude", ""), "默认模型")
        self.assertEqual(fde.model_label("claude", "opus"), "Opus")
        self.assertEqual(fde.title("agy", "gemini-4-neon"), "Gemini · 4 Neon")
        self.assertEqual(fde.title("claude", "claude-opus-5-5"), "Claude · Opus 5.5")

    def test_card_color_title_body_and_model_line(self):
        c = fde.reply_card("claude", "claude-opus-5-5", "xhigh", "**结论**：好了", note="当前前台")
        self.assertEqual(c["header"]["template"], "orange")
        self.assertEqual(c["header"]["title"]["content"], "Claude · Opus 5.5")
        self.assertEqual(c["schema"], "2.0")
        self.assertEqual(c["body"]["elements"][0], {"tag": "markdown", "content": "**结论**：好了"})
        self.assertEqual(c["body"]["elements"][1]["text"]["content"], "当前前台 · claude-opus-5-5 · xhigh")
        g = fde.reply_card("agy", "gemini-4-neon", "xhigh", "")
        self.assertEqual((g["header"]["template"], g["body"]["elements"][0]["content"]), ("blue", "（空回复）"))

    def test_menu_labels_map_to_commands_and_nothing_else_does(self):
        self.assertEqual(fde.menu_arg("当前模型"), ("/frontdesk", ""))
        self.assertEqual(fde.menu_arg(" 切到 Claude "), ("/frontdesk", "claude"))
        self.assertEqual(fde.menu_arg("切到  GEMINI"), ("/frontdesk", "agy"))
        self.assertEqual(fde.menu_arg("额度"), ("/quota", ""))
        self.assertEqual(fde.menu_arg("查询额度"), ("/quota", ""))
        self.assertIsNone(fde.menu_arg("切到 Gemini 然后帮我查一下进度"))
        self.assertIsNone(fde.menu_arg("/frontdesk agy"))


class SendFrontDesk(unittest.TestCase):
    """bridge.send_fd: card in the engine's color; long text continues as plain text; a refused card -> text."""

    def setUp(self):
        import bridge
        self.bridge, self.cards, self.texts = bridge, [], []
        self.patches = [
            patch.object(bridge.common, "send", lambda text, **kw: self.texts.append((text, kw.get("progress")))),
            patch.object(bridge.common, "setting", lambda k, d=None: {
                "FRONTDESK_MODEL": "claude-opus-5-5", "FRONTDESK_EFFORT": "xhigh"}.get(k, d)),
            patch.object(bridge, "AGY_MODEL", "gemini-4-neon"), patch.object(bridge, "AGY_EFFORT", "xhigh")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def card_ok(self, card, **kw):
        self.cards.append((card, kw))
        return "om_1", ""

    def test_turn_reply_is_a_card_for_the_engine_that_ran(self):
        with patch.object(self.bridge.common, "send_card", self.card_ok):
            self.bridge.send_fd("好了", "agy")
        card, kw = self.cards[0]
        self.assertEqual(card["header"]["template"], "blue")
        self.assertEqual(card["header"]["title"]["content"], "Gemini · 4 Neon")
        self.assertEqual(kw["user_id"], self.bridge.USER_OPEN_ID)
        self.assertEqual(self.texts, [])

    def test_long_reply_card_first_then_the_rest_as_text(self):
        with patch.object(self.bridge.common, "send_card", self.card_ok):
            self.bridge.send_fd("a" * 8000 + "b" * 10, "claude")
        self.assertTrue(self.cards[0][0]["body"]["elements"][0]["content"].endswith("……（续下条）"))
        self.assertEqual(self.texts, [("b" * 10, False)])

    def test_refused_card_goes_out_as_text_with_the_title(self):
        with patch.object(self.bridge.common, "send_card", lambda card, **kw: (None, "api 230099 bad card")):
            self.bridge.send_fd("还在处理中。", "claude", progress=True)
        self.assertEqual(self.texts, [("【Claude · Opus 5.5】\n还在处理中。", True)])


class ServerRulesTests(unittest.TestCase):
    def test_server_rules_name_its_own_files_and_sessions_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = fde.render_rules("通道规则", Path(tmp) / "fd", Path(tmp) / "router", router_md="SERVER_ROUTER.md",
                                    sessions_line=fde.SERVER_SESSIONS_LINE)
            self.assertIn("SERVER_ROUTER.md", text)
            self.assertIn("SERVER_ROUTER.local.md", text)
            self.assertIn("server_bridge.py sessions", text)
            self.assertNotIn("clusters.py sessions", text)
            self.assertNotIn("`ROUTER.md`", text)
            self.assertNotIn("## 交接", text)  # no handoff file on that side

    def test_mac_rules_unchanged_by_the_parameters(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = fde.render_rules("通道规则", Path(tmp), Path(tmp) / "router")
            self.assertIn("同目录的 `ROUTER.local.md`", text)
            self.assertIn("herdr agent list", text)
            self.assertIn("clusters.py sessions", text)

    def test_card_parts_split_and_fallback(self):
        card, rest, fallback = fde.card_parts("agy", "gemini-4-neon", "xhigh", "a" * 8005, note="n")
        self.assertEqual(rest, "a" * 5)
        self.assertEqual(card["header"]["template"], "blue")
        self.assertIn("续下条", card["body"]["elements"][0]["content"])
        self.assertTrue(fallback.startswith("【Gemini · 4 Neon】\n"))
        card, rest, _ = fde.card_parts("claude", "claude-opus-5-5", "xhigh", "短")
        self.assertEqual((rest, card["header"]["template"]), ("", "orange"))


if __name__ == "__main__":
    unittest.main()
