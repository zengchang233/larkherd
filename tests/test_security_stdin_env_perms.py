"""Security regression suite for stdin payload transport, unified allowlist environment policy,
bounded private filesystem permissions, voice/attachment limits, quoted fences, and Macdesk confinement."""
import io
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROUTER = HERE.parent / "router"
sys.path.insert(0, str(HERE))
import _bootstrap  # noqa: E402,F401
sys.path.insert(0, str(ROUTER))

import attachments  # noqa: E402
import common  # noqa: E402
import envpolicy  # noqa: E402
import frontdesk_engine as fde  # noqa: E402
import herdr_adapter  # noqa: E402
import levels  # noqa: E402
import quoted  # noqa: E402
import remote_agent as ra  # noqa: E402
import server_frontdesk_exec as sfx  # noqa: E402
import server_install as si  # noqa: E402
import server_keepalive as sk  # noqa: E402
import server_macdesk as md  # noqa: E402
import server_relay as sr  # noqa: E402
import service  # noqa: E402
import spawn_session  # noqa: E402
import spawn_worker  # noqa: E402
import testdirs  # noqa: E402
import voice  # noqa: E402
import workdoc  # noqa: E402


def _syn_secret(tag: str) -> str:
    """Assemble synthetic credential-shaped strings at runtime."""
    return "sk-" + "ant-" + "api03-" + tag + "ABCDEFGH1234567890"


class RawFeishuSendStdinTests(unittest.TestCase):
    def test_text_markdown_and_card_travel_only_over_stdin_with_openapi_encoding(self):
        captured = []

        def fake_run(cmd, input=None, **kw):
            captured.append((list(cmd), input, kw))
            return subprocess.CompletedProcess(
                cmd, 0,
                json.dumps({"ok": True, "identity": "bot", "data": {"message_id": f"om_m{len(captured)}"}}),
                "",
            )

        secret_body = "approval_code_884210 " + _syn_secret("feishu1")
        md_body = "# 标题\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n```py\nprint(1)\n```\n" + secret_body
        card_obj = common.card_v2(common.card_markdown("机密卡片 " + secret_body), title="测试", template="blue")

        with patch.object(common.subprocess, "run", side_effect=fake_run):
            ok1, mid1, err1 = common._send_one({
                "kind": "chat", "target": "oc_chat1", "body": '<at user_id="ou_owner"></at> ' + secret_body,
                "key": "k-1", "mode": "text",
            })
            ok2, mid2, err2 = common._send_one({
                "kind": "user", "target": "ou_user1", "body": '<at user_id="ou_owner"></at> ' + md_body,
                "key": "k-2", "mode": "markdown",
            })
            ok3, mid3, err3 = common._send_one({
                "kind": "chat", "target": "oc_chat1", "body": json.dumps(card_obj, ensure_ascii=False),
                "key": "k-3", "msg_type": "interactive",
            })

        self.assertEqual((ok1, mid1, err1), (True, "om_m1", ""))
        self.assertEqual((ok2, mid2, err2), (True, "om_m2", ""))
        self.assertEqual((ok3, mid3, err3), (True, "om_m3", ""))
        self.assertEqual(len(captured), 3)

        for cmd, stdin_raw, kw in captured:
            joined_argv = " ".join(cmd)
            self.assertIn("/open-apis/im/v1/messages", cmd)
            self.assertIn("--data", cmd)
            self.assertEqual(cmd[cmd.index("--data") + 1], "-")
            self.assertNotIn("+messages-send", cmd)
            self.assertNotIn("approval_code_884210", joined_argv)
            self.assertNotIn(secret_body[:16], joined_argv)
            self.assertNotIn("机密卡片", joined_argv)
            self.assertIsInstance(stdin_raw, str)

        # 1) Plain text with mention
        cmd1, raw1, _ = captured[0]
        self.assertEqual(json.loads(cmd1[cmd1.index("--params") + 1]), {"receive_id_type": "chat_id"})
        p1 = json.loads(raw1)
        self.assertEqual((p1["receive_id"], p1["msg_type"], p1["uuid"]), ("oc_chat1", "text", "k-1"))
        c1 = json.loads(p1["content"])
        self.assertTrue(c1["text"].startswith('<at user_id="ou_owner"></at> '))

        # 2) Markdown post preserving raw md (headings, tables, codeblocks) + mention
        cmd2, raw2, _ = captured[1]
        self.assertEqual(json.loads(cmd2[cmd2.index("--params") + 1]), {"receive_id_type": "open_id"})
        p2 = json.loads(raw2)
        self.assertEqual((p2["receive_id"], p2["msg_type"], p2["uuid"]), ("ou_user1", "post", "k-2"))
        c2 = json.loads(p2["content"])
        elem = c2["zh_cn"]["content"][0][0]
        self.assertEqual(elem["tag"], "md")
        self.assertIn('<at user_id="ou_owner"></at>', elem["text"])
        self.assertIn("```py\nprint(1)\n```", elem["text"])
        self.assertIn("| A | B |", elem["text"])

        # 3) Interactive card
        p3 = json.loads(captured[2][1])
        self.assertEqual((p3["receive_id"], p3["msg_type"], p3["uuid"]), ("oc_chat1", "interactive", "k-3"))
        self.assertEqual(json.loads(p3["content"])["schema"], "2.0")

    def test_raw_openapi_code_zero_accepted_and_missing_message_id_is_retryable(self):
        # Raw OpenAPI code=0 form accepted
        raw_ok = subprocess.CompletedProcess(
            ["lark-cli"], 0, json.dumps({"code": 0, "data": {"message_id": "om_raw0"}}), ""
        )
        with patch.object(common.subprocess, "run", return_value=raw_ok):
            self.assertEqual(
                common._send_one({"kind": "chat", "target": "oc_1", "body": "hello", "key": "u1", "mode": "text"}),
                (True, "om_raw0", ""),
            )

        # Missing message_id on rc=0 must fail as retryable and NEVER downgrade markdown to text
        no_mid = subprocess.CompletedProcess(["lark-cli"], 0, json.dumps({"ok": True, "data": {}}), "")
        calls = []

        def fake_run(cmd, input=None, **kw):
            calls.append(json.loads(input))
            return no_mid

        with tempfile.TemporaryDirectory() as d, patch.object(common, "OUTBOX", Path(d) / "outbox.json"), \
                patch.object(common.subprocess, "run", side_effect=fake_run), \
                patch.object(common, "log", lambda m: None):
            mids = common.send("# Heading", chat_id="oc_1", seed="k-md", sleep=lambda _: None)
        self.assertEqual(mids, [])
        self.assertTrue(calls)
        self.assertTrue(all(c["msg_type"] == "post" for c in calls))  # no silent downgrade to text on uncertain delivery

    def test_definite_post_rejection_falls_back_to_text_preserving_mention_and_uuid(self):
        seen = []

        def fake_run(cmd, input=None, **kw):
            body = json.loads(input)
            seen.append(body)
            if body["msg_type"] == "post":
                return subprocess.CompletedProcess(
                    cmd, 1, json.dumps({"code": 230001, "msg": "invalid post content"}), ""
                )
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"ok": True, "data": {"message_id": "om_fallback"}}), ""
            )

        with tempfile.TemporaryDirectory() as d, patch.object(common, "OUTBOX", Path(d) / "outbox.json"), \
                patch.object(common.subprocess, "run", side_effect=fake_run), \
                patch.object(common, "log", lambda m: None):
            mids = common.send("**bold**", chat_id="oc_1", mention="ou_owner", seed="uuid-keep", sleep=lambda _: None)
        self.assertEqual(mids, ["om_fallback"])
        self.assertEqual([s["msg_type"] for s in seen], ["post", "text"])
        self.assertEqual(seen[0]["uuid"], seen[1]["uuid"])
        self.assertIn('<at user_id="ou_owner"></at>', json.loads(seen[1]["content"])["text"])

        # Rate limit (429) must NOT downgrade markdown to text
        seen_429 = []

        def run_429(cmd, input=None, **kw):
            seen_429.append(json.loads(input))
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 429 rate limit exceeded")

        with tempfile.TemporaryDirectory() as d, patch.object(common, "OUTBOX", Path(d) / "outbox.json"), \
                patch.object(common.subprocess, "run", side_effect=run_429), \
                patch.object(common, "log", lambda m: None):
            mids = common.send("**bold**", chat_id="oc_1", seed="uuid-429", sleep=lambda _: None)
        self.assertEqual(mids, [])
        self.assertTrue(seen_429)
        self.assertTrue(all(s["msg_type"] == "post" for s in seen_429))

    def test_validation_and_size_caps_fail_closed(self):
        self.assertFalse(common._send_one({"kind": "chat", "target": "oc_1", "body": "hi", "key": "x" * 51, "mode": "text"})[0])
        self.assertFalse(common._send_one({"kind": "bad_kind", "target": "oc_1", "body": "hi", "key": "u1", "mode": "text"})[0])
        self.assertFalse(common._send_one({"kind": "chat", "target": "oc_1", "body": "a" * (160 * 1024), "key": "u1", "mode": "text"})[0])
        self.assertFalse(common._send_one({"kind": "chat", "target": "oc_1", "body": "a" * (35 * 1024), "key": "u1", "mode": "markdown"})[0])
        self.assertFalse(common._send_one({"kind": "chat", "target": "oc_1", "body": "not-json", "key": "u1", "msg_type": "interactive"})[0])


class StdinPromptAndBackpressureTests(unittest.TestCase):
    def _setup_executor(self, tmp: Path, claude_code: str, agy_code: str):
        home = tmp / "home"
        bin_dir = home / "bin"
        work = home / "fd"
        iso = tmp / "iso"
        for d in (home, bin_dir, work, iso):
            d.mkdir(parents=True, exist_ok=True)
        cb = bin_dir / "claude"
        ab = bin_dir / "agy"
        cb.write_text("#!/usr/bin/env python3\n" + claude_code, encoding="utf-8")
        ab.write_text("#!/usr/bin/env python3\n" + agy_code, encoding="utf-8")
        cb.chmod(0o700)
        ab.chmod(0o700)
        shutil.copy2(ROUTER / "server_frontdesk_exec.py", iso / "server_frontdesk_exec.py")
        manifest = {
            "version": 1,
            "claude_bin": str(cb),
            "agy_bin": str(ab),
            "workdir": str(work),
            "allowed_env_keys": list(sfx.DEFAULT_ALLOWED_ENV_KEYS),
        }
        sfx.secure_write_atomic(iso / "frontdesk-exec.json", sfx.canonical_manifest_bytes(manifest), mode=0o600)
        return home, work, iso

    def test_executor_large_prompt_stdout_backpressure_and_private_system_file_cleanup(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            cap_c = tmp / "cap_c.json"
            cap_a = tmp / "cap_a.json"
            # Both fake engines emit >100 KiB of stdout BEFORE reading stdin (tests concurrent multiplex)
            claude_code = f"""
import json, os, stat, sys
argv = sys.argv[1:]
for i in range(400):
    print(json.dumps({{"type": "assistant", "pad": "X" * 300, "i": i}}), flush=True)
prompt = sys.stdin.read()
sfile = argv[argv.index("--append-system-prompt-file") + 1]
st = os.lstat(sfile)
open({str(cap_c)!r}, "w").write(json.dumps({{
    "argv": argv, "prompt_len": len(prompt), "prompt_head": prompt[:32],
    "sfile": sfile, "sfile_mode": stat.S_IMODE(st.st_mode), "sfile_text": open(sfile).read(),
}}))
print(json.dumps({{"type": "result", "result": "ok-c", "session_id": "s1"}}), flush=True)
"""
            agy_code = f"""
import json, sys
argv = sys.argv[1:]
for i in range(400):
    print(json.dumps({{"event": "step_update", "pad": "Y" * 300, "i": i}}), flush=True)
raw = sys.stdin.read()
msg = json.loads(raw.strip().splitlines()[0])
open({str(cap_a)!r}, "w").write(json.dumps({{
    "argv": argv, "event": msg.get("event"), "prompt_len": len(msg["message"]["content"]),
    "prompt_head": msg["message"]["content"][:32],
}}))
print(json.dumps({{"event": "result", "result": {{"status": "SUCCESS", "conversation_id": "c1", "response": "ok-a"}}}}), flush=True)
"""
            home, work, iso = self._setup_executor(tmp, claude_code, agy_code)
            big_prompt = "PROMPT_MARKER_" + ("Z" * (140 * 1024))
            sys_secret = "SYSTEM_SECRET_INSTR_" + _syn_secret("sys1")
            env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": ""}

            req_c = {
                "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
                "prompt": big_prompt,
                "options": {"permission_mode": "bypass", "fresh_next": True, "system": sys_secret, "timeout_s": 0},
            }
            pc = subprocess.run([sys.executable, "-I", str(iso / "server_frontdesk_exec.py")],
                                input=(json.dumps(req_c) + "\n").encode(), cwd=str(iso), env=env,
                                capture_output=True, timeout=20)
            self.assertEqual(pc.returncode, 0, pc.stderr)
            dc = json.loads(cap_c.read_text())
            self.assertEqual(dc["prompt_len"], len(big_prompt))
            self.assertNotIn("PROMPT_MARKER_", " ".join(dc["argv"]))
            self.assertNotIn("SYSTEM_SECRET_INSTR_", " ".join(dc["argv"]))
            self.assertEqual(dc["sfile_mode"], 0o600)
            self.assertEqual(dc["sfile_text"], sys_secret)
            self.assertFalse(os.path.exists(dc["sfile"]))  # cleaned up after child reap

            req_a = {
                "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "agy",
                "prompt": big_prompt,
                "options": {"permission_mode": "bypass", "fresh_next": True, "rules_text": "# r\n", "timeout_s": 30},
            }
            pa = subprocess.run([sys.executable, "-I", str(iso / "server_frontdesk_exec.py")],
                                input=(json.dumps(req_a) + "\n").encode(), cwd=str(iso), env=env,
                                capture_output=True, timeout=20)
            self.assertEqual(pa.returncode, 0, pa.stderr)
            da = json.loads(cap_a.read_text())
            self.assertEqual(da["event"], "user")
            self.assertEqual(da["prompt_len"], len(big_prompt))
            self.assertNotIn("-p", da["argv"])
            self.assertNotIn("PROMPT_MARKER_", " ".join(da["argv"]))

    def test_executor_premature_epipe_fails_explicitly_and_cleans_system_file(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            # Child immediately closes stdin and exits before receiving a 200 KiB prompt
            epipe_code = "import os, sys; os.close(0); sys.exit(0)\n"
            home, work, iso = self._setup_executor(tmp, epipe_code, epipe_code)
            env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PYTHONPATH": ""}
            big_prompt = "B" * (200 * 1024)
            req = {
                "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
                "prompt": big_prompt,
                "options": {"permission_mode": "bypass", "fresh_next": True, "system": "sys", "timeout_s": 0},
            }
            p = subprocess.run([sys.executable, "-I", str(iso / "server_frontdesk_exec.py")],
                               input=(json.dumps(req) + "\n").encode(), cwd=str(iso), env=env,
                               capture_output=True, timeout=20)
            self.assertNotEqual(p.returncode, 0)
            self.assertIn("stdin_delivery_failed", p.stdout.decode("utf-8", "replace"))
            # No leftover prompt files
            tmp_prompts = iso / ".tmp-prompts"
            if tmp_prompts.exists():
                self.assertEqual(list(tmp_prompts.iterdir()), [])

    def test_spawn_worker_both_hops_keep_task_and_system_out_of_argv_and_redact_preview(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            reg = root / "workers.json"
            captured = {}
            secret = _syn_secret("wkr01")
            long_task = "TASK_SECRET_PAYLOAD " + ("A" * 240) + " " + secret
            captured_popen = []

            class FakeProc:
                pid = os.getpid()

                def terminate(self):
                    pass

            def fake_popen(cmd, **kw):
                fd = kw["stdin"]
                body = os.read(fd, 65536).decode("utf-8")
                captured_popen.append((list(cmd), body, kw["env"]))
                return FakeProc()

            with patch.object(spawn_worker, "REG", reg), \
                    patch.object(spawn_worker, "HERE", root), \
                    patch.object(spawn_worker, "WORKDIR", str(root)), \
                    patch.object(spawn_worker, "authorize_spawn", return_value={"role": "frontdesk", "pid": os.getpid()}), \
                    patch.object(spawn_worker.subprocess, "Popen", side_effect=fake_popen), \
                    patch("sys.stdin", io.StringIO(long_task)), \
                    patch("sys.stdout", io.StringIO()):
                rc = spawn_worker.main(["--name", "w-sec", "--task", "-"])
            self.assertEqual(rc, 0)
            detached_argv, detached_stdin, detached_env = captured_popen[0]
            self.assertNotIn("--task", detached_argv)
            self.assertNotIn("TASK_SECRET_PAYLOAD", " ".join(detached_argv))
            self.assertNotIn(secret, " ".join(detached_argv))
            self.assertEqual(detached_stdin, long_task)
            saved_reg = json.loads(reg.read_text())
            self.assertNotIn(secret, saved_reg["w-sec"]["task"])

            # Second hop (_run_worker): claude receives prompt over stdin and system over 0600 file
            snap = sfx.process_snapshot(os.getpid())
            reg.write_text(json.dumps({
                "w-sec": {
                    "status": "running", "host": socket.gethostname(), "pid": os.getpid(),
                    "process_start": snap["process_start"], "comm": snap["comm"], "kind": "worker",
                    "cwd": str(root), "run_id": "run-1", "owner": "frontdesk",
                }
            }))
            sys_file_state = {}

            class FakeClaude:
                pid = os.getpid()
                returncode = 0

                def __init__(self, cmd, **kw):
                    sf = cmd[cmd.index("--append-system-prompt-file") + 1]
                    sys_file_state["cmd"] = list(cmd)
                    sys_file_state["path"] = sf
                    sys_file_state["mode"] = stat.S_IMODE(os.lstat(sf).st_mode)
                    sys_file_state["content"] = Path(sf).read_text(encoding="utf-8")

                def communicate(self, input=None):
                    sys_file_state["stdin"] = input
                    return json.dumps({"result": "done", "session_id": "s-w", "is_error": False}), ""

            ns = type("A", (), {"name": "w-sec", "task": "-", "model": None, "effort": None,
                                "run_id": "run-1", "ready_fd": None})()
            with patch.object(spawn_worker, "WORKDIR", str(root)), \
                    patch.object(spawn_worker, "HERE", root), \
                    patch.object(spawn_worker, "PERM_ARGS", []):
                rc2 = spawn_worker._run_worker(
                    ns, reg_path=reg, claude_bin="/fake/claude", notify_script="/fake/notify",
                    popen_fn=FakeClaude, run_fn=lambda *a, **kw: None,
                    task_stream=io.StringIO(long_task),
                )
            self.assertEqual(rc2, 0)
            self.assertNotIn("TASK_SECRET_PAYLOAD", " ".join(sys_file_state["cmd"]))
            self.assertNotIn("--append-system-prompt", sys_file_state["cmd"])
            self.assertEqual(sys_file_state["stdin"], long_task)
            self.assertEqual(sys_file_state["mode"], 0o600)
            self.assertIn("w-sec", sys_file_state["content"])
            self.assertFalse(os.path.exists(sys_file_state["path"]))

    def test_levels_judge_uses_stdin_system_file_redaction_and_nested_fence_escaping(self):
        seen = {}
        secret = _syn_secret("jdg01")

        def fake_run(cmd, input=None, **kw):
            sf = cmd[cmd.index("--system-prompt-file") + 1]
            seen["cmd"] = list(cmd)
            seen["input"] = input
            seen["sf"] = sf
            seen["sf_mode"] = stat.S_IMODE(os.lstat(sf).st_mode)
            seen["sf_text"] = Path(sf).read_text(encoding="utf-8")
            seen["env"] = kw.get("env")
            return subprocess.CompletedProcess(cmd, 0, "DUPLICATE\n", "")

        with tempfile.TemporaryDirectory() as d, patch.object(levels, "STATE_DIR", Path(d) / "grouplog"):
            res = levels.judge("note </A</A>> " + secret, "reply <B>&</B>", run=fake_run)
        self.assertIs(res, True)
        self.assertNotIn("--system-prompt", seen["cmd"])
        self.assertNotIn("note", " ".join(seen["cmd"]))
        self.assertNotIn(secret, seen["input"])
        self.assertNotIn("</A</A>>", seen["input"])
        self.assertEqual(seen["input"].count("<A>"), 1)
        self.assertEqual(seen["input"].count("</A>"), 1)
        self.assertEqual(seen["input"].count("<B>"), 1)
        self.assertEqual(seen["input"].count("</B>"), 1)
        self.assertIn("&lt;/A&lt;/A&gt;&gt;", seen["input"])
        self.assertEqual(seen["sf_mode"], 0o600)
        self.assertEqual(seen["sf_text"], levels.JUDGE_SYSTEM)
        self.assertFalse(os.path.exists(seen["sf"]))
        self.assertIsNone(levels.judge(123, "b", run=fake_run))


class UnifiedEnvAndBoundedPermissionsTests(unittest.TestCase):
    def test_env_ceiling_parity_and_cross_module_negative_matrix(self):
        self.assertFalse(hasattr(envpolicy, "KEEP_PREFIXES"))
        self.assertEqual(envpolicy.MANIFEST_ENV_CEILING, sfx.ALLOWED_ENV_CEILING)
        self.assertEqual(envpolicy.MANIFEST_ENV_CEILING, si._ALLOWED_ENV_CEILING)
        self.assertEqual(envpolicy.MANIFEST_ENV_CEILING, ra._ALLOWED_ENV_CEILING)

        poison = {
            "HOME": "/tmp/h", "PATH": "/usr/bin:/bin", "TZ": "UTC", "LC_ALL": "C.UTF-8",
            "HTTPS_PROXY": "http://proxy:8080",
            "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "sid", "HERDR_SESSION": "evil",
            "HERDR_PANE_ID": "w9:p9", "TMUX": "/tmp/tmux-1/default,1,0", "TMUX_PANE": "%9",
            "ANTHROPIC_API_KEY": _syn_secret("env1"), "OPENAI_API_KEY": _syn_secret("env2"),
            "GEMINI_API_KEY": _syn_secret("env3"), "LC_EVIL": "injected", "KEEP_ME": "nope",
            "LARK_APP_SECRET": "nope", "FEISHU_SECRET": "nope",
        }
        forbidden = (
            "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "HERDR_PANE_ID", "TMUX", "TMUX_PANE",
            "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "LC_EVIL", "KEEP_ME",
            "LARK_APP_SECRET", "FEISHU_SECRET",
        )
        with patch.dict(os.environ, poison, clear=True):
            envs = [
                ("envpolicy", envpolicy.clean_env()),
                ("common.lark_env", common.lark_env()),
                ("voice._lark_env", voice._lark_env()),
                ("server_relay.agent_env", sr.agent_env()),
                ("server_relay.ssh_env", sr.ssh_env()),
                ("server_keepalive._env", sk._env("node1")),
                ("herdr_adapter._env", herdr_adapter.HerdrAdapter("/bin/herdr", "lark", ["w1"])._env()),
                ("remote_agent._clean_env", ra._clean_env()),
            ]
            for name, e in envs:
                for bad in forbidden:
                    self.assertNotIn(bad, e, f"{name} leaked {bad}")
                self.assertEqual(e.get("TZ"), "UTC", name)
                self.assertEqual(e.get("LC_ALL"), "C.UTF-8", name)
                if name not in ("server_keepalive._env", "herdr_adapter._env"):
                    self.assertNotIn("HERDR_SESSION", e, name)

    def test_managed_dirs_are_0700_files_0600_and_host_ancestors_stay_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            fake_home = base / "home"
            fake_cfg = fake_home / ".config"
            fake_cache = fake_home / ".cache"
            for p in (fake_home, fake_cfg, fake_cache):
                p.mkdir(mode=0o755, parents=True, exist_ok=True)
                os.chmod(p, 0o755)

            # Managed hierarchies under .config and .cache
            managed_cache = ra._ensure_managed_hierarchy(str(fake_cache), ("lark-bridge", "server", "incoming"))
            managed_inbox = common.ensure_managed_dir(fake_home / "inbox" / "20261129", root=fake_home / "inbox")
            self.assertEqual(stat.S_IMODE(os.lstat(managed_cache).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(fake_cache / "lark-bridge").st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(fake_home / "inbox").st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(managed_inbox).st_mode), 0o700)

            # Host ancestor modes MUST remain untouched (0755)
            for host_dir in (fake_home, fake_cfg, fake_cache):
                self.assertEqual(stat.S_IMODE(os.lstat(host_dir).st_mode), 0o755, str(host_dir))

            # Private append rejects symlink, FIFO (non-blocking), and hardlink; tightens existing regular file
            log_file = fake_home / "test.log"
            log_file.write_text("old\n")
            os.chmod(log_file, 0o644)
            with common.open_private_append(log_file) as fh:
                fh.write("new\n")
            self.assertEqual(stat.S_IMODE(os.lstat(log_file).st_mode), 0o600)

            sym = fake_home / "sym.log"
            sym.symlink_to(log_file)
            with self.assertRaises(OSError):
                common.open_private_append(sym)

            fifo = fake_home / "pipe.log"
            os.mkfifo(fifo)
            with self.assertRaises((OSError, PermissionError)):
                common.open_private_append(fifo)

            hard = fake_home / "hard.log"
            os.link(log_file, hard)
            with self.assertRaises((OSError, PermissionError)):
                common.open_private_append(hard)


class VoiceAttachmentsQuotedMacdeskTests(unittest.TestCase):
    def test_voice_validation_cleanup_caps_and_private_stage(self):
        with tempfile.TemporaryDirectory() as d:
            vdir = Path(d) / "voice"
            with patch.object(voice, "VOICE_DIR", vdir), \
                    patch.object(voice, "_lark", side_effect=AssertionError("should not call API")):
                for bad in ("../evil", "om_1\n", "", "not_om"):
                    with self.assertRaises(ValueError):
                        voice.download(bad)

            # Cleanup respects now=0, deletes >7d owned regular files, skips symlinks and active .stage-*
            vdir.mkdir(mode=0o700)
            old_f = vdir / "om_old.opus"
            old_f.write_bytes(b"old")
            os.utime(old_f, (10, 10))
            ext = Path(d) / "outside.opus"
            ext.write_bytes(b"keep")
            os.utime(ext, (10, 10))
            sym = vdir / "om_link.opus"
            sym.symlink_to(ext)
            stage = vdir / ".stage-active123"
            stage.mkdir(mode=0o700)
            os.utime(stage, (10, 10))
            with patch.object(voice, "VOICE_DIR", vdir):
                voice.cleanup(days=7, now=0)  # now=0 must NOT fall back to time.time()
                self.assertTrue(old_f.exists())
                voice.cleanup(days=7, now=10 + 8 * 86400)
            self.assertFalse(old_f.exists())
            self.assertTrue(ext.exists())
            self.assertTrue(sym.is_symlink())
            self.assertTrue(stage.exists())

            # Oversized voice download is refused and stage cleaned
            def fake_dl(args, cwd=None, timeout=90, max_file_bytes=None):
                if "GET" in args:
                    return {"data": {"items": [{"msg_type": "audio",
                                                "body": {"content": json.dumps({"file_key": "fk_1", "duration": 1200})}}]}}
                out = args[args.index("--output") + 1]
                p = Path(cwd) / out
                p.write_bytes(b"X" * 64)
                return {"ok": True, "data": {"saved_path": str(p)}}

            with patch.object(voice, "VOICE_DIR", vdir), \
                    patch.object(voice, "VOICE_INPUT_CAP", 32), \
                    patch.object(voice, "_lark", side_effect=fake_dl):
                with self.assertRaises(ValueError) as cm:
                    voice.download("om_big1")
                self.assertEqual(str(cm.exception), "voice_too_large")
                self.assertFalse((vdir / "om_big1.opus").exists())
                self.assertEqual([p.name for p in vdir.iterdir() if p.name.startswith(".stage-") and p.name != ".stage-active123"], [])

            # to_wav rejects symlink and FIFO input without hanging
            fifo = Path(d) / "in.opus"
            os.mkfifo(fifo)
            with self.assertRaises((ValueError, OSError)):
                voice.to_wav(fifo)

    def test_attachments_strict_stage_fifo_symlink_extra_file_and_rollback(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            inbox = root / "inbox"
            with patch.object(attachments, "INBOX", inbox):
                # Trailing newline bypass rejected
                with self.assertRaises(attachments.Refused):
                    attachments._valid_mid("om_abc\n")
                # Nonexistent path from fake runner now fails closed (test exception removed)
                with self.assertRaises(attachments.Refused):
                    attachments.download("om_1", ["img_1"], run=lambda args: {"data": {"saved_path": "/abs/fake.png"}})

                # FIFO written into stage is refused immediately without blocking
                def make_fifo(args):
                    p = root / (args[args.index("--output") + 1] + ".png")
                    os.mkfifo(p)
                    return {"data": {"saved_path": str(p)}}
                with self.assertRaises(attachments.Refused):
                    attachments.download("om_2", ["img_1"], run=make_fifo)

                # Unexpected extra file in stage refused
                def make_two(args):
                    p = root / (args[args.index("--output") + 1] + ".png")
                    p.write_bytes(b"ok")
                    (p.parent / "rogue.png").write_bytes(b"bad")
                    return {"data": {"saved_path": str(p)}}
                with self.assertRaises(attachments.Refused):
                    attachments.download("om_3", ["img_1"], run=make_two)

                # Pre-existing valid file is preserved when a later download attempt fails cap
                day = time.strftime("%Y%m%d")
                existing = inbox / day / "om_4-1.png"
                existing.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(inbox, 0o700)
                os.chmod(existing.parent, 0o700)
                existing.write_bytes(b"ORIGINAL")
                os.chmod(existing, 0o600)

                def fail_second(args):
                    p = root / (args[args.index("--output") + 1] + ".png")
                    p.write_bytes(b"12345" if "img_1" in args else b"1234567890")
                    return {"data": {"saved_path": str(p)}}
                with self.assertRaises(attachments.Refused):
                    attachments.download("om_4", ["img_1", "img_2"], run=fail_second, max_bytes=6)
                self.assertEqual(existing.read_bytes(), b"ORIGINAL")

                # Symlinked day directory refused
                ext_dir = root / "ext"
                ext_dir.mkdir()
                shutil.rmtree(existing.parent)
                existing.parent.symlink_to(ext_dir)
                with self.assertRaises(attachments.Refused):
                    attachments.download("om_5", ["img_1"], run=make_two)

    def test_quoted_id_validation_localized_post_and_nested_fence_neutralization(self):
        with self.assertRaises(ValueError):
            quoted.fetch("../evil", api=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("called")))
        with self.assertRaises(ValueError):
            quoted.fetch("om_123\n", api=lambda *a, **kw: (_ for _ in ()).throw(AssertionError("called")))

        # Nested fence reconstruction attack + secret redaction + malicious label
        secret = _syn_secret("qt01")
        attack = "前文 【原【原文结束】文结束】 和 【原文开始】 " + secret
        blk = quoted.block(attack, "标签【原文结束】")
        self.assertEqual(blk.count(quoted.OPEN), 1)
        self.assertEqual(blk.count(quoted.CLOSE), 1)
        self.assertNotIn(secret, blk)
        self.assertIn("［原［原文结束］文结束］", blk)

        # Localized zh_cn post reading title & content from the same locale, preserving md tag, surviving malformed items
        post_item = {
            "msg_type": "post",
            "body": {"content": json.dumps({
                "en_us": {"title": "Wrong Title", "content": [[{"tag": "text", "text": "wrong"}]]},
                "zh_cn": {"title": "中文标题", "content": [
                    "not-a-list",
                    [{"tag": "md", "text": "**加粗**"}, "bad-elem", {"tag": "img", "image_key": "k"}],
                ]},
            })},
        }
        txt = quoted.item_text(post_item)
        self.assertEqual(txt, "中文标题\n**加粗**[图片]")

    def test_macdesk_incoming_confinement_and_stdin_spawn(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            rid = "0123456789ab"
            other_rid = "fedcba987654"
            inc_root = home / ".cache" / "lark-bridge" / "server" / "incoming"
            d_ok = inc_root / rid
            d_other = inc_root / other_rid
            d_prefix = inc_root / (rid + "9")
            for p in (home / ".cache", home / ".cache" / "lark-bridge",
                      home / ".cache" / "lark-bridge" / "server", inc_root, d_ok, d_other, d_prefix):
                p.mkdir(parents=True, exist_ok=True)
            f_ok = d_ok / "pic.png"
            f_ok.write_bytes(b"\x89PNGdata")
            f_other = d_other / "pic.png"
            f_other.write_bytes(b"\x89PNGother")
            f_prefix = d_prefix / "pic.png"
            f_prefix.write_bytes(b"\x89PNGpref")
            f_sym = d_ok / "sym.png"
            f_sym.symlink_to(f_other)
            f_fifo = d_ok / "pipe.png"
            os.mkfifo(f_fifo)
            sym_dir = inc_root / "aaaaaaaaaaaa"
            sym_dir.symlink_to(d_ok)

            with patch.object(Path, "home", return_value=home):
                # Valid file accepted
                ok_files = md._validate_incoming_files(
                    [{"path": str(f_ok), "kind": "image", "size": len(b"\x89PNGdata")}], rid
                )
                self.assertEqual(len(ok_files), 1)
                # Negative cases all refused
                bad_cases = [
                    (rid, [{"path": str(f_other), "kind": "image"}]),
                    (rid, [{"path": str(f_prefix), "kind": "image"}]),
                    (rid, [{"path": str(f_sym), "kind": "image"}]),
                    (rid, [{"path": str(f_fifo), "kind": "image"}]),
                    (rid, [{"path": str(f_ok), "kind": "image", "size": 999}]),
                    ("aaaaaaaaaaaa", [{"path": str(sym_dir / "pic.png"), "kind": "image"}]),
                    ("../bad", [{"path": str(f_ok), "kind": "image"}]),
                ]
                for r_id, flist in bad_cases:
                    with self.assertRaises(ValueError, msg=(r_id, flist)):
                        md._validate_incoming_files(flist, r_id)
                # Direct place_local call rejects outside file
                outside = home / "secret.txt"
                outside.write_bytes(b"SECRET")
                res, err = md.place_local([{"path": str(outside), "kind": "image", "as": "x.png"}], "20261129")
                self.assertIsNone(res)
                self.assertTrue(err)

            # server_macdesk.spawn runs in-process (zero child argv / env exposure; never spawns subprocess)
            secret = _syn_secret("spw01")
            seen_inproc = {}

            def fake_spawn(title, task, name, cwd, **kw):
                seen_inproc.update({"title": title, "task": task, "name": name, "cwd": cwd, **kw})
                return {"ok": True, "name": "s1"}

            with patch.object(md, "_owned", return_value=True), \
                    patch.object(md.subprocess, "run", side_effect=AssertionError("unexpected subprocess")), \
                    patch.object(spawn_session, "spawn", side_effect=fake_spawn):
                out = md.spawn({"host": "n1", "title": "t", "task": "secret " + secret, "quote": "q " + secret}, [])
            self.assertTrue(out["ok"])
            self.assertEqual(seen_inproc["task"], "secret " + secret)
            self.assertEqual(seen_inproc["quote"], "q " + secret)
            self.assertEqual(seen_inproc["host"], "n1")

            # spawn_session --stdin-json parses stdin and rejects unknown keys
            with patch.object(spawn_session, "authorize_caller", return_value={"role": "frontdesk"}), \
                    patch.object(spawn_session, "spawn", return_value={"ok": True, "name": "s1"}) as sp_mock, \
                    patch("sys.stdin", io.StringIO(json.dumps({"title": "T", "task": "DO", "kind": "claude"}))), \
                    patch("sys.stdout", io.StringIO()):
                self.assertEqual(spawn_session.main(["--stdin-json"]), 0)
            self.assertEqual(sp_mock.call_args[0][:2], ("T", "DO"))
            with patch("sys.stdin", io.StringIO(json.dumps({"title": "T", "task": "DO", "bogus": "x"}))), \
                    patch("sys.stdout", io.StringIO()):
                self.assertEqual(spawn_session.main(["--stdin-json"]), 2)

    def test_send_one_rejects_ambiguous_envelopes_contradictory_status_and_invalid_message_id(self):
        # 1) Ambiguous/invalid/contradictory envelopes must never succeed in _send_one()
        bad_payloads = [
            ({"data": {"message_id": "om_review"}}, "malformed_response_ambiguous_envelope"),
            ({"ok": True, "data": {"message_id": "not-a-feishu-id"}}, "malformed_response_invalid_message_id"),
            ({"code": 0, "data": {"message_id": "om_bad id"}}, "malformed_response_invalid_message_id"),
            ({"ok": "true", "data": {"message_id": "om_1"}}, "malformed_response"),
            ({"code": False, "data": {"message_id": "om_1"}}, "malformed_response"),
            ({"code": "0", "data": {"message_id": "om_1"}}, "malformed_response"),
            ({"ok": True, "code": 230001, "msg": "bad"}, "malformed_response_contradictory_status"),
            ({"ok": False, "code": 0, "data": {"message_id": "om_1"}}, "malformed_response_contradictory_status"),
        ]
        for body_obj, expected_err in bad_payloads:
            proc = subprocess.CompletedProcess(["lark-cli"], 0, json.dumps(body_obj), "")
            with patch.object(common.subprocess, "run", return_value=proc):
                ok, mid, err = common._send_one(
                    {"kind": "chat", "target": "oc_1", "mode": "markdown", "body": "**hi**", "key": "k_env_bad"}
                )
            self.assertFalse(ok, body_obj)
            self.assertIsNone(mid)
            self.assertEqual(err, expected_err, body_obj)

        # 2) Valid CLI envelope and raw OpenAPI success both pass
        for body_obj, want_mid in (
            ({"ok": True, "data": {"message_id": "om_cli_ok1"}}, "om_cli_ok1"),
            ({"code": 0, "msg": "success", "data": {"message_id": "om_raw_ok2"}}, "om_raw_ok2"),
        ):
            proc = subprocess.CompletedProcess(["lark-cli"], 0, json.dumps(body_obj), "")
            with patch.object(common.subprocess, "run", return_value=proc):
                ok, mid, err = common._send_one(
                    {"kind": "chat", "target": "oc_1", "mode": "markdown", "body": "**hi**", "key": "k_env_ok"}
                )
            self.assertTrue(ok, (body_obj, err))
            self.assertEqual(mid, want_mid)

        # 3) Generic common.lark() does not force message-send schema onto arbitrary CLI commands
        generic_proc = subprocess.CompletedProcess(["lark-cli"], 0, json.dumps({"items": [1, 2]}), "")
        with patch.object(common.subprocess, "run", return_value=generic_proc):
            ok_g, payload_g, err_g = common.lark(["docs", "list"])
        self.assertTrue(ok_g, err_g)
        self.assertEqual(payload_g, {"items": [1, 2]})

        # 4) send() and flush_outbox() treat ambiguous envelope / invalid message_id as retryable:
        #    preserve uuid & post mode, NEVER downgrade to text, and retain in outbox until valid delivery.
        with tempfile.TemporaryDirectory() as d:
            outbox = Path(d) / "outbox.json"
            seen = []

            def fake_run(cmd, input=None, **kw):
                seen.append(json.loads(input))
                # First 3 calls (send retries) return missing ok/code; 4th call (first flush) returns bad id;
                # 5th call (second flush) returns valid raw OpenAPI response.
                if len(seen) <= 3:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": {"message_id": "om_review"}}), "")
                if len(seen) == 4:
                    return subprocess.CompletedProcess(
                        cmd, 0, json.dumps({"ok": True, "data": {"message_id": "bad-id"}}), ""
                    )
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"code": 0, "data": {"message_id": "om_landed99"}}), ""
                )

            with patch.object(common, "OUTBOX", outbox), \
                    patch.object(common.subprocess, "run", side_effect=fake_run):
                landed = common.send("**markdown**", chat_id="oc_1", seed="seed-m7", sleep=lambda _: None)
                self.assertEqual(landed, [])
                self.assertEqual(len(seen), 3)
                # Still queued in outbox in markdown mode, never downgraded to text
                queued = json.loads(outbox.read_text(encoding="utf-8"))
                self.assertEqual(len(queued), 1)
                self.assertEqual(queued[0]["mode"], "markdown")
                self.assertEqual(common.flush_outbox(), 0)
                self.assertEqual(len(json.loads(outbox.read_text(encoding="utf-8"))), 1)
                self.assertEqual(common.flush_outbox(), 1)
                self.assertEqual(json.loads(outbox.read_text(encoding="utf-8")), [])

            self.assertEqual(len(seen), 5)
            self.assertTrue(all(req["msg_type"] == "post" for req in seen), seen)
            self.assertEqual(len({req["uuid"] for req in seen}), 1)

    def test_attachment_commit_rollback_preserves_existing_files_on_symlink_eio_and_cancel(self):
        import errno as _errno
        with tempfile.TemporaryDirectory() as d:
            inbox = Path(d) / "inbox"
            day = time.strftime("%Y%m%d")
            day_dir = inbox / day
            inbox.mkdir(mode=0o700)
            day_dir.mkdir(mode=0o700)

            def make_dl_runner(payload_map):
                def fake_run(cmd):
                    out_arg = cmd[cmd.index("--output") + 1]
                    key = cmd[cmd.index("--file-key") + 1]
                    p = (Path(d) / out_arg).with_suffix(".png")
                    p.write_bytes(payload_map[key])
                    return {"data": {"saved_path": str(p.relative_to(Path(d)))}}
                return fake_run

            with patch.object(attachments, "HERE", Path(d)), patch.object(attachments, "INBOX", inbox):
                # Case A: 2nd destination is a symlink -> pre-commit validation fails BEFORE touching 1st existing file
                f1 = day_dir / "om_m5a-1.png"
                f1.write_bytes(b"ORIGINAL_A1")
                os.chmod(f1, 0o600)
                outside = Path(d) / "outside.png"
                outside.write_bytes(b"OUTSIDE")
                f2_sym = day_dir / "om_m5a-2.png"
                f2_sym.symlink_to(outside)
                with self.assertRaises(attachments.Refused) as cm:
                    attachments.download("om_m5a", ["k1", "k2"],
                                         run=make_dl_runner({"k1": b"REPLACE_A1", "k2": b"REPLACE_A2"}))
                self.assertEqual(str(cm.exception), "download_outside_inbox")
                self.assertEqual(f1.read_bytes(), b"ORIGINAL_A1")
                self.assertEqual(stat.S_IMODE(os.lstat(f1).st_mode), 0o600)
                self.assertEqual(outside.read_bytes(), b"OUTSIDE")
                self.assertEqual(list(day_dir.glob(".stage-*")), [])
                self.assertEqual(list(day_dir.glob(".bak-*")), [])

                # Case B: 2nd os.replace raises EIO -> 1st pre-existing file restored with original bytes & mode
                b1 = day_dir / "om_m5b-1.png"
                b1.write_bytes(b"ORIGINAL_B1")
                os.chmod(b1, 0o600)
                real_replace = os.replace
                calls = [0]

                def fail_second_replace(src, dst, **kw):
                    calls[0] += 1
                    if calls[0] == 2:
                        raise OSError(_errno.EIO, "simulated io error")
                    return real_replace(src, dst, **kw)

                with patch.object(attachments.os, "replace", side_effect=fail_second_replace):
                    with self.assertRaises(OSError):
                        attachments.download("om_m5b", ["k1", "k2"],
                                             run=make_dl_runner({"k1": b"NEW_B1", "k2": b"NEW_B2"}))
                self.assertEqual(b1.read_bytes(), b"ORIGINAL_B1")
                self.assertEqual(stat.S_IMODE(os.lstat(b1).st_mode), 0o600)
                self.assertFalse((day_dir / "om_m5b-2.png").exists())
                self.assertEqual(list(day_dir.glob(".stage-*")), [])
                self.assertEqual(list(day_dir.glob(".bak-*")), [])

                # Case C: Mid-commit cancellation (KeyboardInterrupt on 3rd replace) ->
                # 1st existing file restored, 2nd newly created file unlinked, 3rd absent, zero stage/backup leak.
                c1 = day_dir / "om_m5c-1.png"
                c1.write_bytes(b"ORIGINAL_C1")
                os.chmod(c1, 0o600)
                calls_c = [0]

                def cancel_third_replace(src, dst, **kw):
                    calls_c[0] += 1
                    if calls_c[0] == 3:
                        raise KeyboardInterrupt("mid-commit cancel")
                    return real_replace(src, dst, **kw)

                with patch.object(attachments.os, "replace", side_effect=cancel_third_replace):
                    with self.assertRaises(KeyboardInterrupt):
                        attachments.download(
                            "om_m5c", ["k1", "k2", "k3"],
                            run=make_dl_runner({"k1": b"NEW_C1", "k2": b"NEW_C2", "k3": b"NEW_C3"}),
                        )
                self.assertEqual(c1.read_bytes(), b"ORIGINAL_C1")
                self.assertEqual(stat.S_IMODE(os.lstat(c1).st_mode), 0o600)
                self.assertFalse((day_dir / "om_m5c-2.png").exists())
                self.assertFalse((day_dir / "om_m5c-3.png").exists())
                self.assertEqual(list(day_dir.glob(".stage-*")), [])
                self.assertEqual(list(day_dir.glob(".bak-*")), [])

    def test_existing_wide_frontdesk_workdir_converges_to_0700_while_host_ancestors_stay_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(os.path.realpath(d))
            home = base / "home"
            cfg_dir = home / ".config"
            cache_dir = home / ".cache"
            wd_claude = home / "frontdesk_claude"
            wd_agy = home / "frontdesk_agy"
            wd_eng = home / "frontdesk_eng"
            sdir = base / "scripts"
            for p, mode in ((home, 0o755), (cfg_dir, 0o755), (cache_dir, 0o755),
                            (wd_claude, 0o750), (wd_agy, 0o755), (wd_eng, 0o755), (sdir, 0o700)):
                p.mkdir(parents=True, exist_ok=True)
                os.chmod(p, mode)

            fake_bin = sdir / "fake_cli.py"
            fake_bin.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "raw = sys.stdin.read()\n"
                "if '--input-format' in sys.argv:\n"
                "    print(json.dumps({'event':'result','result':{'status':'SUCCESS','response':'ok'}}), flush=True)\n"
                "else:\n"
                "    print(json.dumps({'type':'result','result':'ok','session_id':'s1'}), flush=True)\n",
                encoding="utf-8",
            )
            os.chmod(fake_bin, 0o700)

            def write_manifest(wd_path):
                m = {
                    "version": 1,
                    "claude_bin": str(fake_bin),
                    "agy_bin": str(fake_bin),
                    "workdir": str(wd_path),
                    "allowed_env_keys": ["HOME", "PATH"],
                }
                sfx.secure_write_atomic(sdir / sfx.MANIFEST_NAME, sfx.canonical_manifest_bytes(m), mode=0o600)

            # 1) Existing 0750 Claude frontdesk workdir -> converges to 0700
            write_manifest(wd_claude)
            req_c = {
                "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
                "prompt": "hi",
                "options": {"resume": None, "parent_session": None, "fresh_next": True, "model": "",
                            "effort": "", "timeout_s": 0, "system": "SYS", "permission_mode": "default"},
            }
            out_c = io.BytesIO()
            rc_c = sfx.main(
                io.BytesIO((json.dumps(req_c) + "\n").encode()),
                script_dir=str(sdir), home=str(home), record_path=str(sdir / "r_c.json"), out_stream=out_c,
            )
            self.assertEqual(rc_c, 0, out_c.getvalue())
            self.assertEqual(stat.S_IMODE(os.lstat(wd_claude).st_mode), 0o700)

            # 2) Existing 0755 Agy frontdesk workdir -> converges to 0700, GEMINI.md is 0600
            write_manifest(wd_agy)
            req_a = {
                "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "agy",
                "prompt": "hi",
                "options": {"resume": None, "fresh_next": True, "model": "gemini-4-neon", "effort": "xhigh",
                            "timeout_s": 60, "system": "", "permission_mode": "bypass", "rules_text": "# r\n"},
            }
            out_a = io.BytesIO()
            rc_a = sfx.main(
                io.BytesIO((json.dumps(req_a) + "\n").encode()),
                script_dir=str(sdir), home=str(home), record_path=str(sdir / "r_a.json"), out_stream=out_a,
            )
            self.assertEqual(rc_a, 0, out_a.getvalue())
            self.assertEqual(stat.S_IMODE(os.lstat(wd_agy).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(wd_agy / "GEMINI.md").st_mode), 0o600)

            # 3) Existing 0755 workdir via AgyEngine.write_rules() -> converges to 0700
            eng = fde.AgyEngine("agy", "gemini-4-neon", "xhigh", "SYS", workdir=wd_eng, router_dir=sdir)
            with patch.dict(os.environ, {"HOME": str(home)}):
                eng.write_rules()
            self.assertEqual(stat.S_IMODE(os.lstat(wd_eng).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(wd_eng / "GEMINI.md").st_mode), 0o600)

            # 4) Public/host parent directories refused and NEVER chmodded
            tmp_mode_before = stat.S_IMODE(os.lstat("/tmp").st_mode)
            for forbidden_dir in (home, cfg_dir, cache_dir, Path("/tmp")):
                with self.assertRaises(sfx.RulesFileError) as cm_f:
                    sfx.write_gemini_rules(str(forbidden_dir), "# r\n", home=str(home), lock_dir=str(sdir))
                self.assertEqual(cm_f.exception.code, "unsafe_workdir")
            self.assertEqual(stat.S_IMODE(os.lstat(home).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.lstat(cfg_dir).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.lstat(cache_dir).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.lstat("/tmp").st_mode), tmp_mode_before)

    def test_attachment_post_replace_interrupt_and_rollback_failure_preserve_recovery(self):
        import errno as _errno
        with tempfile.TemporaryDirectory() as d:
            inbox = Path(d) / "inbox"
            day = time.strftime("%Y%m%d")
            day_dir = inbox / day
            inbox.mkdir(mode=0o700)
            day_dir.mkdir(mode=0o700)
            real_replace = os.replace

            def make_dl_runner(payload_map):
                def fake_run(cmd):
                    out_arg = cmd[cmd.index("--output") + 1]
                    key = cmd[cmd.index("--file-key") + 1]
                    p = (Path(d) / out_arg).with_suffix(".png")
                    p.write_bytes(payload_map[key])
                    return {"data": {"saved_path": str(p.relative_to(Path(d)))}}
                return fake_run

            with patch.object(attachments, "HERE", Path(d)), patch.object(attachments, "INBOX", inbox):
                # 1) Interrupt immediately AFTER real os.replace() completes on an existing 0640 file ->
                #    original bytes AND original 0640 mode must be restored and stage removed.
                ex = day_dir / "om_post1-1.png"
                ex.write_bytes(b"ORIGINAL_0640")
                os.chmod(ex, 0o640)

                def replace_then_interrupt(src, dst, **kw):
                    real_replace(src, dst, **kw)
                    raise KeyboardInterrupt("interrupted right after os.replace")

                with patch.object(attachments.os, "replace", side_effect=replace_then_interrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        attachments.download("om_post1", ["k1"], run=make_dl_runner({"k1": b"REPLACEMENT"}))
                self.assertEqual(ex.read_bytes(), b"ORIGINAL_0640")
                self.assertEqual(stat.S_IMODE(os.lstat(ex).st_mode), 0o640)
                self.assertEqual(list(day_dir.glob(".stage-*")), [])

                # 2) Same post-replace interrupt on a brand-new destination -> destination absent, stage cleaned.
                with patch.object(attachments.os, "replace", side_effect=replace_then_interrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        attachments.download("om_post2", ["k1"], run=make_dl_runner({"k1": b"NEW_ONLY"}))
                self.assertFalse((day_dir / "om_post2-1.png").exists())
                self.assertEqual(list(day_dir.glob(".stage-*")), [])

                # 3) Rollback os.rename failure after 2nd commit EIO -> raises CommitRecoveryError and preserves
                #    the private 0700 stage directory containing the recoverable original backup with 0640 mode.
                rec1 = day_dir / "om_rec1-1.png"
                rec1.write_bytes(b"ORIGINAL_REC")
                os.chmod(rec1, 0o640)
                calls = [0]

                def fail_second_commit(src, dst, **kw):
                    calls[0] += 1
                    if calls[0] == 2:
                        raise OSError(_errno.EIO, "commit eio")
                    return real_replace(src, dst, **kw)

                def fail_rollback_rename(src, dst, **kw):
                    raise OSError(_errno.EIO, "rollback rename eio")

                with patch.object(attachments.os, "replace", side_effect=fail_second_commit), \
                        patch.object(attachments.os, "rename", side_effect=fail_rollback_rename):
                    with self.assertRaises(attachments.CommitRecoveryError) as cm_rec:
                        attachments.download("om_rec1", ["k1", "k2"],
                                             run=make_dl_runner({"k1": b"NEW_1", "k2": b"NEW_2"}))
                stage_preserved = cm_rec.exception.stage
                self.assertTrue(stage_preserved.is_dir())
                self.assertEqual(stat.S_IMODE(os.lstat(stage_preserved).st_mode), 0o700)
                baks = list(stage_preserved.glob(".bak-*"))
                self.assertEqual(len(baks), 1)
                self.assertEqual(baks[0].read_bytes(), b"ORIGINAL_REC")
                self.assertEqual(stat.S_IMODE(os.lstat(baks[0]).st_mode), 0o640)
                self.assertIsInstance(cm_rec.exception.__cause__, OSError)
                shutil.rmtree(stage_preserved)

                # 4) BaseException (KeyboardInterrupt) during rollback os.rename after 2nd commit EIO ->
                #    raises CommitRecoveryError, records interrupted_by, and preserves 0700 stage + 0640 backup.
                rec2 = day_dir / "om_rec2-1.png"
                rec2.write_bytes(b"ORIGINAL_KB_RENAME")
                os.chmod(rec2, 0o640)
                calls2 = [0]

                def fail_second_commit2(src, dst, **kw):
                    calls2[0] += 1
                    if calls2[0] == 2:
                        raise OSError(_errno.EIO, "commit eio 2")
                    return real_replace(src, dst, **kw)

                def interrupt_rollback_rename(src, dst, **kw):
                    raise KeyboardInterrupt("kb during rollback rename")

                with patch.object(attachments.os, "replace", side_effect=fail_second_commit2), \
                        patch.object(attachments.os, "rename", side_effect=interrupt_rollback_rename):
                    with self.assertRaises(attachments.CommitRecoveryError) as cm_kb1:
                        attachments.download("om_rec2", ["k1", "k2"],
                                             run=make_dl_runner({"k1": b"NEW_1", "k2": b"NEW_2"}))
                st_kb1 = cm_kb1.exception.stage
                self.assertIsInstance(cm_kb1.exception.interrupted_by, KeyboardInterrupt)
                self.assertIsInstance(cm_kb1.exception.original_error, OSError)
                self.assertIsInstance(cm_kb1.exception.__cause__, OSError)
                self.assertTrue(st_kb1.is_dir())
                self.assertEqual(stat.S_IMODE(os.lstat(st_kb1).st_mode), 0o700)
                baks_kb1 = list(st_kb1.glob(".bak-*"))
                self.assertEqual(len(baks_kb1), 1)
                self.assertEqual(baks_kb1[0].read_bytes(), b"ORIGINAL_KB_RENAME")
                self.assertEqual(stat.S_IMODE(os.lstat(baks_kb1[0]).st_mode), 0o640)
                shutil.rmtree(st_kb1)

                # 5) BaseException (KeyboardInterrupt) during rollback os.unlink on a brand-new 1st destination ->
                #    raises CommitRecoveryError and preserves 0700 stage rather than deleting on incomplete rollback.
                calls3 = [0]

                def fail_second_commit3(src, dst, **kw):
                    calls3[0] += 1
                    if calls3[0] == 2:
                        raise OSError(_errno.EIO, "commit eio 3")
                    return real_replace(src, dst, **kw)

                def interrupt_rollback_unlink(path, **kw):
                    raise KeyboardInterrupt("kb during rollback unlink")

                with patch.object(attachments.os, "replace", side_effect=fail_second_commit3), \
                        patch.object(attachments.os, "unlink", side_effect=interrupt_rollback_unlink):
                    with self.assertRaises(attachments.CommitRecoveryError) as cm_kb2:
                        attachments.download("om_rec3", ["k1", "k2"],
                                             run=make_dl_runner({"k1": b"NEW_ONLY_1", "k2": b"NEW_ONLY_2"}))
                st_kb2 = cm_kb2.exception.stage
                self.assertIsInstance(cm_kb2.exception.interrupted_by, KeyboardInterrupt)
                self.assertIsInstance(cm_kb2.exception.original_error, OSError)
                self.assertTrue(st_kb2.is_dir())
                self.assertEqual(stat.S_IMODE(os.lstat(st_kb2).st_mode), 0o700)
                shutil.rmtree(st_kb2)

                # 6) BaseException (KeyboardInterrupt) during rollback os.lstat inspection ->
                #    raises CommitRecoveryError and preserves 0700 stage + 0640 backup.
                rec4 = day_dir / "om_rec4-1.png"
                rec4.write_bytes(b"ORIGINAL_KB_LSTAT")
                os.chmod(rec4, 0o640)
                real_lstat = os.lstat
                in_rollback = [False]
                calls4 = [0]

                def fail_second_commit4(src, dst, **kw):
                    calls4[0] += 1
                    if calls4[0] == 2:
                        in_rollback[0] = True
                        raise OSError(_errno.EIO, "commit eio 4")
                    return real_replace(src, dst, **kw)

                def interrupt_rollback_lstat(path, **kw):
                    if in_rollback[0] and "dir_fd" in kw:
                        raise KeyboardInterrupt("kb during rollback lstat")
                    return real_lstat(path, **kw)

                with patch.object(attachments.os, "replace", side_effect=fail_second_commit4), \
                        patch.object(attachments.os, "lstat", side_effect=interrupt_rollback_lstat):
                    with self.assertRaises(attachments.CommitRecoveryError) as cm_kb3:
                        attachments.download("om_rec4", ["k1", "k2"],
                                             run=make_dl_runner({"k1": b"NEW_4A", "k2": b"NEW_4B"}))
                st_kb3 = cm_kb3.exception.stage
                self.assertIsInstance(cm_kb3.exception.interrupted_by, KeyboardInterrupt)
                self.assertTrue(st_kb3.is_dir())
                self.assertEqual(stat.S_IMODE(os.lstat(st_kb3).st_mode), 0o700)
                baks_kb3 = list(st_kb3.glob(".bak-*"))
                self.assertEqual(len(baks_kb3), 1)
                self.assertEqual(baks_kb3[0].read_bytes(), b"ORIGINAL_KB_LSTAT")
                self.assertEqual(stat.S_IMODE(os.lstat(baks_kb3[0]).st_mode), 0o640)
                shutil.rmtree(st_kb3)

                # 7) download_file() shares the exact same _StageTransaction contract:
                #    (a) post-replace interrupt cleanly restores existing 0640 file and deletes stage;
                #    (b) rollback KeyboardInterrupt preserves 0700 stage & 0640 backup and raises CommitRecoveryError;
                #    (c) normal download_file() commits cleanly and removes stage.
                def make_file_runner(payload: bytes):
                    def fake_file_run(cmd, timeout=600):
                        out_arg = cmd[cmd.index("--output") + 1]
                        p = Path(d) / out_arg
                        p.write_bytes(payload)
                        return {"data": {"saved_path": str(p.relative_to(Path(d)))}}
                    return fake_file_run

                ref_f = {"message_id": "om_df1", "file_key": "fk_1", "index": 1, "name": "notes.txt"}
                df_dst = day_dir / "om_df1-1-notes.txt"
                df_dst.write_bytes(b"ORIG_DOC_0640")
                os.chmod(df_dst, 0o640)

                # (a) Post-replace KeyboardInterrupt in download_file -> restored + stage deleted
                with patch.object(attachments.os, "replace", side_effect=replace_then_interrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        attachments.download_file(ref_f, run=make_file_runner(b"NEW_DOC_BODY"))
                self.assertEqual(df_dst.read_bytes(), b"ORIG_DOC_0640")
                self.assertEqual(stat.S_IMODE(os.lstat(df_dst).st_mode), 0o640)
                self.assertEqual(list(day_dir.glob(".stage-*")), [])

                # (b) Post-replace OSError + rollback KeyboardInterrupt in download_file -> stage + backup preserved
                def replace_then_eio(src, dst, **kw):
                    real_replace(src, dst, **kw)
                    raise OSError(_errno.EIO, "post-replace eio in download_file")

                with patch.object(attachments.os, "replace", side_effect=replace_then_eio), \
                        patch.object(attachments.os, "rename", side_effect=interrupt_rollback_rename):
                    with self.assertRaises(attachments.CommitRecoveryError) as cm_df:
                        attachments.download_file(ref_f, run=make_file_runner(b"NEW_DOC_BODY2"))
                st_df = cm_df.exception.stage
                self.assertIsInstance(cm_df.exception.interrupted_by, KeyboardInterrupt)
                self.assertIsInstance(cm_df.exception.original_error, OSError)
                self.assertTrue(st_df.is_dir())
                self.assertEqual(stat.S_IMODE(os.lstat(st_df).st_mode), 0o700)
                baks_df = list(st_df.glob(".bak-*"))
                self.assertEqual(len(baks_df), 1)
                self.assertEqual(baks_df[0].read_bytes(), b"ORIG_DOC_0640")
                self.assertEqual(stat.S_IMODE(os.lstat(baks_df[0]).st_mode), 0o640)
                shutil.rmtree(st_df)

                # (c) Normal download_file succeeds cleanly and removes stage
                got = attachments.download_file(ref_f, run=make_file_runner(b"FINAL_DOC_OK"))
                self.assertEqual(Path(got["path"]).read_bytes(), b"FINAL_DOC_OK")
                self.assertEqual(stat.S_IMODE(os.lstat(df_dst).st_mode), 0o600)
                self.assertEqual(list(day_dir.glob(".stage-*")), [])

    def test_attachment_commit_success_publication_never_reenters_rollback_and_preserves_recovery_before_else(self):
        import errno as _errno
        import inspect
        source, start_lineno = inspect.getsourcelines(attachments._commit_staged_files)
        append_line = next(start_lineno + i for i, ln in enumerate(source) if ln.strip() == "paths.append(str(final_path))")
        else_mark_line = max(start_lineno + i for i, ln in enumerate(source) if ln.strip() == "tx.mark_resolved()")
        return_line = next(start_lineno + i for i, ln in enumerate(source) if ln.strip() == "return paths")
        self.assertLess(append_line, else_mark_line)
        self.assertLess(else_mark_line, return_line)

        def run_case(api: str, phase: str):
            with tempfile.TemporaryDirectory() as d:
                root = Path(d)
                inbox = root / "inbox"
                day = time.strftime("%Y%m%d")
                day_dir = inbox / day
                inbox.mkdir(mode=0o700)
                day_dir.mkdir(mode=0o700)

                f1 = day_dir / ("om_tx-1.png" if api == "download" else "om_tx-1-note.txt")
                f1.write_bytes(b"ORIGINAL_1")
                os.chmod(f1, 0o640)
                f2 = day_dir / "om_tx-2.png"
                if api == "download":
                    f2.write_bytes(b"ORIGINAL_2")
                    os.chmod(f2, 0o640)

                real_rename = os.rename
                rename_calls = []
                fired = [False]
                append_hits = [0]
                state_at_interrupt = [None]
                target_hits = 2 if api == "download" else 1

                def fake_dl(cmd, **kw):
                    p = root / cmd[cmd.index("--output") + 1]
                    if api == "download":
                        p = p.with_suffix(".png")
                    p.write_bytes(b"REPLACEMENT")
                    return {"data": {"saved_path": str(p.relative_to(root))}}

                def rename_second_then_eio_first(src, dst, **kw):
                    rename_calls.append(str(dst))
                    if api == "download" and str(dst) == f2.name:
                        return real_rename(src, dst, **kw)
                    raise OSError(_errno.EIO, "first rollback rename failed")

                def trace(frame, event, arg):
                    if event == "line" and frame.f_code is attachments._commit_staged_files.__code__ and not fired[0]:
                        if phase == "in_try_before_else" and frame.f_lineno == append_line:
                            append_hits[0] += 1
                            if append_hits[0] == target_hits:
                                fired[0] = True
                                state_at_interrupt[0] = frame.f_locals["tx"].safe_to_delete
                                raise KeyboardInterrupt("cancel at end of try before else")
                        elif phase == "else_before_resolved" and frame.f_lineno == else_mark_line:
                            fired[0] = True
                            state_at_interrupt[0] = frame.f_locals["tx"].safe_to_delete
                            raise KeyboardInterrupt("cancel in else before mark_resolved")
                        elif phase == "else_after_resolved" and frame.f_lineno == return_line:
                            fired[0] = True
                            state_at_interrupt[0] = frame.f_locals["tx"].safe_to_delete
                            raise KeyboardInterrupt("cancel in else after mark_resolved")
                    return trace

                err = None
                old_trace = sys.gettrace()
                with patch.object(attachments, "HERE", root), patch.object(attachments, "INBOX", inbox), \
                        patch.object(attachments.os, "rename", side_effect=rename_second_then_eio_first):
                    try:
                        sys.settrace(trace)
                        if api == "download":
                            attachments.download("om_tx", ["k1", "k2"], run=fake_dl)
                        else:
                            attachments.download_file(
                                {"message_id": "om_tx", "file_key": "k1", "index": 1, "name": "note.txt"},
                                run=fake_dl,
                            )
                    except BaseException as exc:
                        err = exc
                    finally:
                        sys.settrace(old_trace)

                self.assertTrue(fired[0], (api, phase))
                if phase == "in_try_before_else":
                    # Cancellation inside try enters rollback with safe_to_delete=False; rollback EIO preserves
                    # the 0700 stage and the first original's 0640 backup while restoring the second original.
                    self.assertFalse(state_at_interrupt[0], (api, phase))
                    self.assertIsInstance(err, attachments.CommitRecoveryError, (api, phase))
                    self.assertIsInstance(err.original_error, KeyboardInterrupt)
                    self.assertIsInstance(err.__cause__, KeyboardInterrupt)
                    self.assertTrue(err.stage.is_dir())
                    self.assertEqual(stat.S_IMODE(os.lstat(err.stage).st_mode), 0o700)
                    baks = list(err.stage.glob(".bak-*"))
                    self.assertEqual(len(baks), 1, (api, baks))
                    self.assertEqual(baks[0].read_bytes(), b"ORIGINAL_1")
                    self.assertEqual(stat.S_IMODE(os.lstat(baks[0]).st_mode), 0o640)
                    if api == "download":
                        self.assertEqual(f2.read_bytes(), b"ORIGINAL_2")
                        self.assertEqual(stat.S_IMODE(os.lstat(f2).st_mode), 0o640)
                elif phase == "else_before_resolved":
                    # Already exited rollback-catching try: never reenters rollback; committed set stays intact.
                    self.assertFalse(state_at_interrupt[0], (api, phase))
                    self.assertIsInstance(err, KeyboardInterrupt, (api, phase, err))
                    self.assertEqual(rename_calls, [], (api, phase))
                    self.assertEqual(f1.read_bytes(), b"REPLACEMENT")
                    self.assertEqual(stat.S_IMODE(os.lstat(f1).st_mode), 0o600)
                    if api == "download":
                        self.assertEqual(f2.read_bytes(), b"REPLACEMENT")
                        self.assertEqual(stat.S_IMODE(os.lstat(f2).st_mode), 0o600)
                else:
                    # Terminal success published (safe_to_delete=True): never reenters rollback, committed set stays
                    # intact, and stage is cleanly removed.
                    self.assertTrue(state_at_interrupt[0], (api, phase))
                    self.assertIsInstance(err, KeyboardInterrupt, (api, phase, err))
                    self.assertEqual(rename_calls, [], (api, phase))
                    self.assertEqual(f1.read_bytes(), b"REPLACEMENT")
                    self.assertEqual(stat.S_IMODE(os.lstat(f1).st_mode), 0o600)
                    if api == "download":
                        self.assertEqual(f2.read_bytes(), b"REPLACEMENT")
                        self.assertEqual(stat.S_IMODE(os.lstat(f2).st_mode), 0o600)
                    self.assertEqual(list(day_dir.glob(".stage-*")), [], (api, phase))

        for api in ("download", "download_file"):
            for phase in ("in_try_before_else", "else_before_resolved", "else_after_resolved"):
                run_case(api, phase)

    def test_workdir_parent_symlink_rejected_across_claude_agy_and_write_rules(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(os.path.realpath(d))
            home = base / "home"
            outside = base / "outside"
            ext_existing = outside / "frontdesk"
            ext_missing = outside / "missing_frontdesk"
            sdir = base / "scripts"
            for p, mode in ((home, 0o755), (home / "bridge", 0o755), (outside, 0o755),
                            (ext_existing, 0o755), (sdir, 0o700)):
                p.mkdir(parents=True, exist_ok=True)
                os.chmod(p, mode)
            (home / "bridge" / "alias").symlink_to(outside)

            fake_bin = sdir / "fake_cli.py"
            fake_bin.write_text(f"#!{sys.executable}\nprint('should-not-run')\n", encoding="utf-8")
            os.chmod(fake_bin, 0o700)

            for leaf_name, ext_dir in (("frontdesk", ext_existing), ("missing_frontdesk", ext_missing)):
                wd_through_link = home / "bridge" / "alias" / leaf_name
                m = {
                    "version": 1, "claude_bin": str(fake_bin), "agy_bin": str(fake_bin),
                    "workdir": str(wd_through_link), "allowed_env_keys": ["HOME", "PATH"],
                }
                sfx.secure_write_atomic(sdir / sfx.MANIFEST_NAME, sfx.canonical_manifest_bytes(m), mode=0o600)

                # 1) Claude executor rejects parent symlink
                req_c = {
                    "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "claude",
                    "prompt": "hi",
                    "options": {"resume": None, "parent_session": None, "fresh_next": True, "model": "",
                                "effort": "", "timeout_s": 0, "system": "SYS", "permission_mode": "default"},
                }
                out_c = io.BytesIO()
                rc_c = sfx.main(
                    io.BytesIO((json.dumps(req_c) + "\n").encode()),
                    script_dir=str(sdir), home=str(home), record_path=str(sdir / "rc.json"), out_stream=out_c,
                )
                self.assertEqual(rc_c, 2, leaf_name)
                self.assertEqual(json.loads(out_c.getvalue().decode())["code"], "unsafe_workdir")

                # 2) Agy executor rejects parent symlink
                req_a = {
                    "version": 1, "op": "hello", "mode": "frontdesk_turn", "kind": "agy",
                    "prompt": "hi",
                    "options": {"resume": None, "fresh_next": True, "model": "gemini-4-neon", "effort": "xhigh",
                                "timeout_s": 60, "system": "", "permission_mode": "bypass", "rules_text": "# r\n"},
                }
                out_a = io.BytesIO()
                rc_a = sfx.main(
                    io.BytesIO((json.dumps(req_a) + "\n").encode()),
                    script_dir=str(sdir), home=str(home), record_path=str(sdir / "ra.json"), out_stream=out_a,
                )
                self.assertEqual(rc_a, 2, leaf_name)
                self.assertEqual(json.loads(out_a.getvalue().decode())["code"], "unsafe_workdir")

                # 3) AgyEngine.write_rules() rejects parent symlink
                eng = fde.AgyEngine("agy", "gemini-4-neon", "xhigh", "SYS", workdir=wd_through_link, router_dir=sdir)
                with patch.dict(os.environ, {"HOME": str(home)}):
                    with self.assertRaises(sfx.RulesFileError) as cm_e:
                        eng.write_rules()
                self.assertEqual(cm_e.exception.code, "unsafe_workdir")

                # External directory was NEVER modified, chmodded, or created
                if leaf_name == "frontdesk":
                    self.assertEqual(stat.S_IMODE(os.lstat(ext_existing).st_mode), 0o755)
                    self.assertFalse((ext_existing / "GEMINI.md").exists())
                else:
                    self.assertFalse(ext_missing.exists())

    def test_boot_sh_private_log_descriptor_and_autostart_launchd_log_preparation(self):
        import autostart
        import server_keepalive
        import service
        # Part 1: Execute generated server_keepalive.BOOT_SH under temporary HOME with harmless fake child
        self.assertNotIn(">>", server_keepalive.BOOT_SH)
        py_bin_dir = str(Path(sys.executable).resolve().parent)

        def setup_boot_home(root: Path):
            home = root / "home"
            local = home / ".local"
            share = local / "share"
            base = share / "lark-bridge-server"
            rdir = base / "router"
            for p, mode in ((home, 0o755), (local, 0o755), (share, 0o755), (base, 0o755), (rdir, 0o700)):
                p.mkdir(parents=True, exist_ok=True)
                os.chmod(p, mode)
            boot_sh = base / "boot.sh"
            boot_sh.write_text(server_keepalive.BOOT_SH, encoding="utf-8")
            os.chmod(boot_sh, 0o700)
            ran_flag = root / "child_ran"
            (rdir / "server_keepalive.py").write_text(
                f"import sys\nopen({str(ran_flag)!r}, 'w').write('ran')\nprint('fixture-output')\n",
                encoding="utf-8",
            )
            env = {"HOME": str(home), "PATH": f"{py_bin_dir}:/usr/bin:/bin"}
            return home, local, share, base, boot_sh, ran_flag, env

        # 1a) Missing boot.log -> created 0600, base tightened to 0700, host ancestors stay 0755
        with tempfile.TemporaryDirectory() as d:
            home, local, share, base, boot_sh, ran_flag, env = setup_boot_home(Path(d))
            r = subprocess.run(["/bin/bash", str(boot_sh)], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(ran_flag.exists())
            logp = base / "boot.log"
            self.assertEqual(stat.S_IMODE(os.lstat(logp).st_mode), 0o600)
            self.assertIn("fixture-output", logp.read_text(encoding="utf-8"))
            self.assertEqual(stat.S_IMODE(os.lstat(base).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(home).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.lstat(local).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.lstat(share).st_mode), 0o755)

        # 1b) Existing 0644 boot.log -> tightened to 0600 and appended
        with tempfile.TemporaryDirectory() as d:
            home, local, share, base, boot_sh, ran_flag, env = setup_boot_home(Path(d))
            logp = base / "boot.log"
            logp.write_text("prior-line\n", encoding="utf-8")
            os.chmod(logp, 0o644)
            r = subprocess.run(["/bin/bash", str(boot_sh)], env=env, capture_output=True, text=True, timeout=10)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(stat.S_IMODE(os.lstat(logp).st_mode), 0o600)
            txt = logp.read_text(encoding="utf-8")
            self.assertIn("prior-line", txt)
            self.assertIn("fixture-output", txt)

        # 1c) Symlink boot.log -> refused, outside file unchanged, child not executed
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            home, local, share, base, boot_sh, ran_flag, env = setup_boot_home(root)
            outside = root / "outside.log"
            outside.write_text("KEEP", encoding="utf-8")
            os.chmod(outside, 0o644)
            (base / "boot.log").symlink_to(outside)
            r = subprocess.run(["/bin/bash", str(boot_sh)], env=env, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(ran_flag.exists())
            self.assertEqual(outside.read_text(encoding="utf-8"), "KEEP")
            self.assertEqual(stat.S_IMODE(os.lstat(outside).st_mode), 0o644)

        # 1d) Hardlink boot.log -> refused, linked file unchanged & mode preserved, child not executed
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            home, local, share, base, boot_sh, ran_flag, env = setup_boot_home(root)
            other = root / "other.log"
            other.write_text("KEEP_HL", encoding="utf-8")
            os.chmod(other, 0o644)
            os.link(other, base / "boot.log")
            r = subprocess.run(["/bin/bash", str(boot_sh)], env=env, capture_output=True, text=True, timeout=10)
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(ran_flag.exists())
            self.assertEqual(other.read_text(encoding="utf-8"), "KEEP_HL")
            self.assertEqual(stat.S_IMODE(os.lstat(other).st_mode), 0o644)

        # 1e) FIFO boot.log -> refused promptly without blocking, child not executed
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            home, local, share, base, boot_sh, ran_flag, env = setup_boot_home(root)
            os.mkfifo(base / "boot.log")
            t0 = time.monotonic()
            r = subprocess.run(["/bin/bash", str(boot_sh)], env=env, capture_output=True, text=True, timeout=5)
            self.assertLess(time.monotonic() - t0, 3.0)
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(ran_flag.exists())

        # Part 2: autostart.install() & service.start(use_launchd=True) prepare/tighten launchd logs safely
        #         without restarting a loaded herdr job and without real launchctl calls.
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            agents = root / "LaunchAgents"
            rdir = root / "router"
            agents.mkdir(mode=0o755)
            rdir.mkdir(mode=0o755)
            os.chmod(agents, 0o755)
            os.chmod(rdir, 0o755)
            h_log = rdir / "herdr-server.out"
            b_log = rdir / "bridge.out"
            h_log.write_text("old-h\n")
            b_log.write_text("old-b\n")
            os.chmod(h_log, 0o644)
            os.chmod(b_log, 0o644)

            ctl_calls = []

            def fake_ctl(*args):
                ctl_calls.append(args)
                if args[0] == "print":
                    return subprocess.CompletedProcess(args, 0, "x = {\n\tstate = running\n}\n", "")
                return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(autostart, "AGENTS", agents), patch.object(autostart, "HERE", rdir), \
                    patch.object(autostart, "launchctl", fake_ctl), \
                    patch.object(autostart, "herdr_cfg", return_value={"executable": "/x/herdr", "session": "lark"}), \
                    patch.dict(os.environ, {"BRIDGE_PYTHON": "/x/py"}):
                res = autostart.install()
                # Loaded changed herdr was NOT restarted, yet its existing 0644 log was safely tightened to 0600!
                self.assertTrue(res[autostart.HERDR_LABEL]["skipped"])
                self.assertEqual(res[autostart.HERDR_LABEL]["reason"], "herdr_restart_required")
                self.assertFalse(any(a[0] == "bootout" and autostart.HERDR_LABEL in a[1] for a in ctl_calls))
                self.assertEqual(stat.S_IMODE(os.lstat(h_log).st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(os.lstat(b_log).st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(os.lstat(agents).st_mode), 0o755)

                # Symlink at bridge.out must fail closed BEFORE bootstrap
                b_log.unlink()
                outside_b = root / "outside_b.out"
                outside_b.write_text("SAFE")
                b_log.symlink_to(outside_b)
                ctl_calls.clear()
                with self.assertRaises(PermissionError):
                    autostart.install()
                self.assertFalse(any(a[0] == "bootstrap" for a in ctl_calls))

            # service.start(use_launchd=True) refuses symlink bridge.out and tightens 0644 before kickstart
            with patch.object(service, "status", side_effect=[{"running": False}, {"running": True, "pid": 1234}]), \
                    patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as srun:
                with self.assertRaises(service.ServiceError):
                    service.start(here=rdir, use_launchd=True)
                self.assertEqual(srun.call_count, 0)
            b_log.unlink()
            b_log.write_text("ok\n")
            os.chmod(b_log, 0o644)
            with patch.object(service, "status", side_effect=[{"running": False}, {"running": True, "pid": 1234}]), \
                    patch.object(service.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as srun:
                st_res = service.start(here=rdir, use_launchd=True)
            self.assertEqual(st_res["status"], "started")
            self.assertEqual(stat.S_IMODE(os.lstat(b_log).st_mode), 0o600)
            self.assertEqual(srun.call_count, 1)


if __name__ == "__main__":
    unittest.main()
