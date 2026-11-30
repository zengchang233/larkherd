"""Security regression suite for terminal relaunch/tmux, strict folder trust, remote switch input recheck,
conservative automatic resume without silent permission escalation, realpath cleanup & signal deferral,
day-parent stored_attachments checks, GEMINI.md ownership guards, and non-destructive autostart upgrades."""
import ast
import hashlib
import io
import json
import os
import plistlib
import re
import shutil
import signal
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

import autostart  # noqa: E402
import frontdesk_engine as fde  # noqa: E402
import groups  # noqa: E402
import remote_agent as ra  # noqa: E402
import server_frontdesk_exec as sfx  # noqa: E402
import test_layer2 as L2  # noqa: E402

SID = "550e8400-e29b-41d4-a716-446655440000"


def _syn_secret(tag: str) -> str:
    return "sk-" + "ant-" + "api03-" + tag + "XYZ9876543210000"


def _idle_box(draft: str = "") -> str:
    sep = "─" * 40
    return f"{sep}\n❯ {draft}\n{sep}\n"


class RelaunchAndTmuxHardeningTests(unittest.TestCase):
    def test_no_direct_tmux_subprocess_calls_bypass_unified_helper(self):
        tree = ast.parse((ROUTER / "remote_agent.py").read_text(encoding="utf-8"))
        direct_tmux = []
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_tmux":
                continue
            if isinstance(node, ast.Call):
                for arg in node.args:
                    if isinstance(arg, ast.List) and arg.elts:
                        first = arg.elts[0]
                        if isinstance(first, ast.Constant) and first.value == "tmux":
                            direct_tmux.append(node.lineno)
        self.assertEqual(direct_tmux, [], f"Direct tmux subprocess calls bypassing _tmux(): {direct_tmux}")

    def test_relaunch_rejects_control_chars_and_non_posix_shells_before_exit(self):
        for bad_tok in ("foo\rbar", "foo\nbar", "foo\tbar", "foo\x1b[31mbar", "foo\x00bar"):
            with self.assertRaises(ValueError):
                ra.relaunch_args(["claude", "-n", "a", bad_tok], SID, model="claude-opus-5-5")
            with self.assertRaises(ValueError):
                ra.relaunch_args([f"/bin/{bad_tok}", "--dangerously-skip-permissions"], SID, model="claude-opus-5-5")
            with self.assertRaises(ValueError):
                ra.kind_relaunch_args("codex", ["codex", bad_tok], SID, model="gpt-6.2-astra")
            with self.assertRaises(ValueError):
                ra.kind_relaunch_args("agy", ["agy", bad_tok], SID, model="gemini-4-neon")

        # Non-POSIX shells ("fish", "csh", "tcsh") are refused on tmux BEFORE sending /exit
        for bad_shell in ("fish", "csh", "tcsh", "-" + "fish"):
            typed = []
            agent = type("Ag", (), {"run": lambda *a, **kw: None, "proc": "/proc",
                                    "sessions_dir": lambda self: "/s", "domain": "d", "uid": os.getuid()})()
            stats = {500: {"ppid": 400, "comm": "claude"}, 400: {"ppid": 1, "comm": bad_shell}}
            with patch.object(ra, "proc_stat", lambda pid, proc="/proc": stats.get(pid)), \
                    patch.object(ra, "_cmdline", lambda pid, proc="/proc": ["claude", "--dangerously-skip-permissions"]), \
                    patch.object(ra, "_tmux", lambda args, run, **kw: typed.append(args) or True):
                res = ra.relaunch(agent, {"pane": "%1", "pid": 500, "sid": SID}, {"model": "claude-opus-5-5"},
                                  _idle_box(), "idle", lambda: True, {"%1": {"pane_pid": 400}},
                                  sleep=lambda _: None, clock=lambda: 0.0)
            self.assertEqual((res["stage"], res["reason"]), ("not_sent", "non_posix_shell"), bad_shell)
            self.assertEqual(typed, [], f"{bad_shell} must not receive /exit")

        # Post-exit non-POSIX shell via display-message also refuses without typing the relaunch command
        seen_envs = []
        typed = []

        def fake_run(cmd, **kw):
            seen_envs.append(dict(kw.get("env") or {}))
            if "display-message" in cmd:
                return subprocess.CompletedProcess(cmd, 0, "fish" + "\n", "")
            typed.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")

        agent = type("Ag", (), {"run": staticmethod(fake_run), "proc": "/proc",
                                "sessions_dir": lambda self: "/s", "domain": "d", "uid": os.getuid()})()
        stats = {500: {"ppid": 400, "comm": "claude"}, 400: {"ppid": 1, "comm": "bash"}}
        alive = iter([True, False])
        with patch.dict(os.environ, {"TMUX": "/tmp/tmux/1", "TMUX_PANE": "%9", "CLAUDECODE": "1",
                                     "LC_EVIL": "bad", "TZ": "UTC"}, clear=True), \
                patch.object(ra, "proc_stat", lambda pid, proc="/proc": stats.get(pid)), \
                patch.object(ra, "_cmdline", lambda pid, proc="/proc": ["claude", "--dangerously-skip-permissions"]):
            res = ra.relaunch(agent, {"pane": "%1", "pid": 500, "sid": SID}, {"model": "claude-opus-5-5"},
                              _idle_box(), "idle", lambda: next(alive, False), {"%1": {"pane_pid": 400}},
                              sleep=lambda _: None, clock=lambda: 0.0)
        self.assertEqual((res["stage"], res["reason"]), ("unknown", "non_posix_shell"))
        # Only /exit and Enter were typed — never the relaunch command line
        self.assertEqual(len(typed), 2)
        for env in seen_envs:
            for gone in ("TMUX", "TMUX_PANE", "CLAUDECODE", "LC_EVIL"):
                self.assertNotIn(gone, env)


class StrictTrustAnswerTests(unittest.TestCase):
    CLAUDE_DIALOG = (
        " Accessing workspace:\n\n /work/a b\n\n"
        " Quick safety check: Is this a project you created or one you trust?\n\n"
        " ❯ No, exit\n"
        "   Yes, I trust this folder\n"
    )
    CODEX_DIALOG = (
        " You are in /work/proj\n\n"
        " Do you trust the contents of this directory?\n\n"
        " › 1. Yes, continue\n"
        "   2. No, quit\n"
    )

    def test_accepts_exact_dialogs_and_rejects_tilde_spaces_prefixes_and_generic_yes(self):
        self.assertEqual(ra.trust_answer(self.CLAUDE_DIALOG, "/work/a b"), ["down", "enter"])
        # Internal spaces must remain distinct
        self.assertIsNone(ra.trust_answer(self.CLAUDE_DIALOG, "/work/ab"))
        # Bare ~, /, empty, relative, prefix are all refused
        for bad in ("~", "~/", "/", "", "work/a b", "/work/a", "/work/a b2"):
            self.assertIsNone(ra.trust_answer(self.CLAUDE_DIALOG, bad), bad)
        # ~/subpath works ONLY with explicit home and non-trivial subpath (never bare ~)
        home_dialog = self.CLAUDE_DIALOG.replace("/work/a b", "~/proj")
        self.assertEqual(ra.trust_answer(home_dialog, "/srv/u/proj", home="/srv/u"), ["down", "enter"])
        bare_home_dialog = self.CLAUDE_DIALOG.replace("/work/a b", "~")
        self.assertIsNone(ra.trust_answer(bare_home_dialog, "/srv/u", home="/srv/u"))

        # Codex directory-trust template accepts "Yes, continue"; non-trust menu with "Yes, continue" rejected
        self.assertEqual(ra.trust_answer(self.CODEX_DIALOG, "/work/proj"), ["enter"])
        generic_yes = "Working on /work/proj (trust me)\n❯ Yes, continue\n  No\n"
        self.assertIsNone(ra.trust_answer(generic_yes, "/work/proj"))
        hook_yes = self.CLAUDE_DIALOG.replace("Yes, I trust this folder", "Yes, and run the hooks")
        self.assertIsNone(ra.trust_answer(hook_yes, "/work/a b"))
        # Ambiguous multiple cursors rejected
        multi_cursor = self.CLAUDE_DIALOG.replace("   Yes, I trust this folder", " ❯ Yes, I trust this folder")
        self.assertIsNone(ra.trust_answer(multi_cursor, "/work/a b"))

        # Trailing dots in directory names must never be stripped or conflated (sibling dirs ., .., ...)
        for suffix in (".", "..", "..."):
            dot_screen = self.CODEX_DIALOG.replace("/work/proj", "/work/proj" + suffix)
            self.assertIsNone(ra.trust_answer(dot_screen, "/work/proj"), suffix)
            self.assertEqual(ra.trust_answer(dot_screen, "/work/proj" + suffix), ["enter"], suffix)
            self.assertIsNone(ra.trust_answer(self.CODEX_DIALOG, "/work/proj" + suffix), suffix)
        self.assertIsNone(ra.trust_answer(
            self.CODEX_DIALOG.replace("/work/proj", "/work/proj.."), "/work/proj."
        ))

        # Conflicting multiple directory fields on screen must be refused
        conflict_codex = (
            " You are in /work/proj\n"
            " You are in /work/other\n\n"
            " Do you trust the contents of this directory?\n\n"
            " ❯ 1. Yes, continue\n"
            "   2. No, quit\n"
        )
        self.assertIsNone(ra.trust_answer(conflict_codex, "/work/proj"))
        conflict_codex_lines = (
            " /work/proj\n"
            " /work/other\n\n"
            " Do you trust the contents of this directory?\n\n"
            " ❯ 1. Yes, continue\n"
            "   2. No, quit\n"
        )
        self.assertIsNone(ra.trust_answer(conflict_codex_lines, "/work/proj"))
        conflict_claude = (
            " Accessing workspace:\n\n /work/a b\n /work/other\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n"
            " ❯ No, exit\n"
            "   Yes, I trust this folder\n"
        )
        self.assertIsNone(ra.trust_answer(conflict_claude, "/work/a b"))

        # Trailing space in path field is a valid filename character: must not be stripped to match /work/proj
        trailing_space_codex = self.CODEX_DIALOG.replace("/work/proj", "/work/proj ")
        self.assertIsNone(ra.trust_answer(trailing_space_codex, "/work/proj"))
        self.assertEqual(ra.trust_answer(trailing_space_codex, "/work/proj "), ["enter"])

        # Wrapped Claude path with trailing/extra whitespace must not be collapsed into /work/ab
        wrapped_space_claude = (
            " Accessing workspace:\n\n"
            " /work/a \n"
            " b\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n"
            " ❯ Yes, I trust this folder\n"
        )
        self.assertIsNone(ra.trust_answer(wrapped_space_claude, "/work/ab"))
        self.assertIsNone(ra.trust_answer(wrapped_space_claude, "/work/a b"))

        # Conflicting "You are in /work/other" 5+ lines before question OR after question must be refused
        far_before_conflict = (
            " You are in /work/other\n"
            " line 1\n line 2\n line 3\n line 4\n line 5\n"
            " You are in /work/proj\n"
            " Do you trust the contents of this directory?\n"
            " ❯ 1. Yes, continue\n"
            "   2. No, quit\n"
        )
        self.assertIsNone(ra.trust_answer(far_before_conflict, "/work/proj"))
        after_q_conflict = (
            " You are in /work/proj\n"
            " Do you trust the contents of this directory?\n"
            " You are in /work/other\n"
            " ❯ 1. Yes, continue\n"
            "   2. No, quit\n"
        )
        self.assertIsNone(ra.trust_answer(after_q_conflict, "/work/proj"))

        # Selected option above the dialog prompt is not bound to the dialog -> refused
        cursor_above = (
            " ❯ Yes, I trust this folder\n"
            " Accessing workspace:\n\n /work/a b\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n"
        )
        self.assertIsNone(ra.trust_answer(cursor_above, "/work/a b"))

    def test_complete_trust_block_grammar_rejects_codex_wraps_embedded_questions_mixed_prompts_and_ws_splits(self):
        # 1) Codex wrapped path continuation right after "You are in /work/proj"
        codex_wrapped_cont = (
            " You are in /work/proj\n"
            " ect-other\n"
            " Do you trust the contents of this directory?\n"
            " › 1. Yes, continue\n"
            "   2. No, quit\n"
        )
        self.assertIsNone(ra.trust_answer(codex_wrapped_cont, "/work/proj"))

        # 2) Plausible long Codex path wrapping right after allowed-directory prefix
        codex_long_prefix_wrap = (
            " You are in /work/very-long-allowed-prefix\n"
            " -suffix/sub\n\n"
            " Do you trust the contents of this directory?\n\n"
            " › 1. Yes, continue\n"
            "   2. No, quit\n"
        )
        self.assertIsNone(ra.trust_answer(codex_long_prefix_wrap, "/work/very-long-allowed-prefix"))

        # 3) Non-exact / embedded Codex and Claude question text
        embedded_codex_q = (
            " You are in /work/proj\n"
            " This is NOT asking: Do you trust the contents of this directory?\n"
            " › 1. Yes, continue\n"
            "   2. No, quit\n"
        )
        self.assertIsNone(ra.trust_answer(embedded_codex_q, "/work/proj"))
        embedded_claude_q = (
            " Accessing workspace:\n\n /work/proj\n\n"
            " This is NOT asking: Quick safety check: Is this a project you created or one you trust?\n"
            " ❯ Yes, I trust this folder\n"
            "   No, exit\n"
        )
        self.assertIsNone(ra.trust_answer(embedded_claude_q, "/work/proj"))

        # 4) Intervening unrelated prompt after trust header/question (unindented and 2-space indented, Codex & Claude)
        for indent in (" ", "  "):
            mixed_codex = (
                " You are in /work/proj\n"
                " Do you trust the contents of this directory?\n"
                f"{indent}Trust accepted\n"
                f"{indent}Run this project hook?\n"
                " › 1. Yes, continue\n"
                "   2. No, quit\n"
            )
            self.assertIsNone(ra.trust_answer(mixed_codex, "/work/proj"), repr(indent))
            mixed_claude = (
                " Accessing workspace:\n\n /work/proj\n\n"
                " Quick safety check: Is this a project you created or one you trust?\n"
                f"{indent}Trust accepted\n"
                f"{indent}Run this project hook?\n"
                " ❯ Yes, I trust this folder\n"
                "   No, exit\n"
            )
            self.assertIsNone(ra.trust_answer(mixed_claude, "/work/proj"), repr(indent))

        # Trailing unrelated prompt after option block is also refused
        trailing_mixed = (
            " You are in /work/proj\n"
            " Do you trust the contents of this directory?\n"
            " › 1. Yes, continue\n"
            "   2. No, quit\n"
            " Run this project hook?\n"
        )
        self.assertIsNone(ra.trust_answer(trailing_mixed, "/work/proj"))

        # Spoofed extra prose inside Claude quick_para is refused
        spoofed_para = (
            " Accessing workspace:\n\n /work/proj\n\n"
            " Quick safety check: Is this a project you created or one you trust? (custom)\n"
            " Run this hook automatically\n\n"
            " ❯ Yes, I trust this folder\n"
            "   No, exit\n"
        )
        self.assertIsNone(ra.trust_answer(spoofed_para, "/work/proj"))

        # 5) Whitespace-only line splitting a Claude wrapped path must NOT collapse into /work/ab or /work/a b
        ws_split_claude = (
            " Accessing workspace:\n\n"
            " /work/a\n"
            " \n"
            " b\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n"
            " ❯ Yes, I trust this folder\n"
            "   No, exit\n"
        )
        self.assertIsNone(ra.trust_answer(ws_split_claude, "/work/ab"))
        self.assertIsNone(ra.trust_answer(ws_split_claude, "/work/a b"))

        # 6) Valid Codex with subtitle + valid wrapped Claude + valid agy remain accepted
        codex_with_sub = (
            " You are in /work/proj\n\n"
            " Do you trust the contents of this directory?\n"
            " Working with untrusted contents comes with higher risk of prompt injection.\n\n"
            " › 1. Yes, continue\n"
            "   2. No, quit\n\n"
            " Press enter to continue\n"
        )
        self.assertEqual(ra.trust_answer(codex_with_sub, "/work/proj"), ["enter"])
        agy_ok = (
            "Accessing workspace:\n\n/work/proj\n\n"
            "Do you trust the contents of this project?\n\n"
            "> Yes, I trust this folder\n"
            "  No, exit\n\n"
            "  ↑/↓ Navigate · enter Confirm\n"
        )
        self.assertEqual(ra.trust_answer(agy_ok, "/work/proj"), ["enter"])

        # 7) End-to-end fake-caller test (spawn_herdr): rejected mixed dialogs emit ZERO agent send-keys calls
        with tempfile.TemporaryDirectory() as d:
            home = os.path.realpath(d)
            proj = os.path.join(home, "proj")
            os.makedirs(proj, exist_ok=True)
            rejected_screens = [
                codex_wrapped_cont.replace("/work/proj", proj),
                embedded_codex_q.replace("/work/proj", proj),
                (
                    f" You are in {proj}\n"
                    " Do you trust the contents of this directory?\n"
                    " Trust accepted\n"
                    " Run this project hook?\n"
                    " › 1. Yes, continue\n"
                    "   2. No, quit\n"
                ),
                ws_split_claude.replace("/work/a\n \n b", proj[:-1] + "\n \n " + proj[-1:]),
            ]
            for screen_bad in rejected_screens:
                send_keys_calls = []

                def fake_run(cmd, **kw):
                    if cmd[1:3] == ["workspace", "list"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"workspaces": [{"workspace_id": "w1"}]}}), "")
                    if cmd[1:3] == ["tab", "create"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"pane_id": "w1:p1"}}), "")
                    if cmd[1:3] == ["agent", "start"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"ok": True}}), "")
                    if cmd[1:3] == ["agent", "read"]:
                        return subprocess.CompletedProcess(cmd, 0, screen_bad, "")
                    if cmd[1:3] == ["agent", "list"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"agents": [{"pane_id": "w1:p1", "agent_status": "idle"}]}}), "")
                    if cmd[1:3] == ["agent", "send-keys"]:
                        send_keys_calls.append(list(cmd))
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {}}), "")
                    raise AssertionError(f"unexpected cmd: {cmd}")

                with patch.object(ra.shutil, "which", return_value="/usr/local/bin/codex"), \
                        patch.object(ra, "herdr_bin", return_value="/usr/local/bin/herdr"), \
                        patch.object(ra, "HERDR_SESSION_NAME", "lark"):
                    res = ra.spawn_herdr(
                        home,
                        {"kind": "codex", "name": "demo", "label": "demo", "cwd": proj, "args": []},
                        run=fake_run,
                        sleep=lambda _: None,
                    )
                self.assertTrue(res["ok"], res)
                self.assertFalse(res["trusted"])
                self.assertEqual(send_keys_calls, [], f"must not send keys for rejected screen:\n{screen_bad}")

            # Positive control in spawn_herdr: valid Codex dialog DOES emit exactly one send-keys ["enter"]
            pos_keys = []
            valid_screen = codex_with_sub.replace("/work/proj", proj)

            def fake_run_ok(cmd, **kw):
                if cmd[1:3] == ["workspace", "list"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"workspaces": [{"workspace_id": "w1"}]}}), "")
                if cmd[1:3] == ["tab", "create"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"pane_id": "w1:p1"}}), "")
                if cmd[1:3] == ["agent", "start"]:
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"ok": True}}), "")
                if cmd[1:3] == ["agent", "read"]:
                    return subprocess.CompletedProcess(cmd, 0, valid_screen, "")
                if cmd[1:3] == ["agent", "send-keys"]:
                    pos_keys.append(list(cmd))
                    return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {}}), "")
                raise AssertionError(f"unexpected cmd: {cmd}")

            with patch.object(ra.shutil, "which", return_value="/usr/local/bin/codex"), \
                    patch.object(ra, "herdr_bin", return_value="/usr/local/bin/herdr"), \
                    patch.object(ra, "HERDR_SESSION_NAME", "lark"):
                res_ok = ra.spawn_herdr(
                    home,
                    {"kind": "codex", "name": "demo", "label": "demo", "cwd": proj, "args": []},
                    run=fake_run_ok,
                    sleep=lambda _: None,
                )
            self.assertTrue(res_ok["ok"], res_ok)
            self.assertTrue(res_ok["trusted"])
            self.assertEqual(len(pos_keys), 1)
            self.assertEqual(pos_keys[0][-1:], ["enter"])

    def test_closed_trust_footer_grammar_rejects_unrecognized_suffixes_and_emits_zero_caller_keys(self):
        codex_base = (
            " You are in /work/proj\n"
            " Do you trust the contents of this directory?\n"
            " › 1. Yes, continue\n"
            "   2. No, quit\n\n"
        )
        claude_base = (
            " Accessing workspace:\n\n /work/proj\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n"
            " ❯ No, exit\n"
            "   Yes, I trust this folder\n\n"
        )
        # 1) Unrecognized footer suffixes, separator-injected prompts, trailing separators, duplicates, whitespace-only
        bad_footers = (
            " Press enter to continue with running ./project-hook.sh?",
            " Enter to confirm deletion of all project files?",
            " Enter to confirm · Run this project hook?",
            " Enter to confirm · ",
            " Enter to confirm · Enter to confirm",
            " ↑/↓ Navigate · enter Confirm · extra",
            "   ",
        )
        for template, base in (("codex", codex_base), ("claude", claude_base)):
            for bad_footer in bad_footers:
                self.assertIsNone(
                    ra.trust_answer(base + bad_footer + "\n", "/work/proj"),
                    (template, bad_footer),
                )

        # 2) Positive controls: complete closed static footers, borders, negative-to-affirmative, colon-CSI ANSI
        self.assertEqual(ra.trust_answer(codex_base + " Press enter to continue\n", "/work/proj"), ["enter"])
        self.assertEqual(
            ra.trust_answer(claude_base + " Enter to confirm · Esc to cancel\n", "/work/proj"),
            ["down", "enter"],
        )
        self.assertEqual(
            ra.trust_answer(claude_base + " ╰──────────────────────╯\n Enter to confirm · Esc to cancel\n", "/work/proj"),
            ["down", "enter"],
        )
        agy_footer = (
            "Accessing workspace:\n\n/work/proj\n\n"
            "Do you trust the contents of this project?\n\n"
            "> Yes, I trust this folder\n"
            "  No, exit\n\n"
            "  ↑/↓ Navigate · enter Confirm\n"
        )
        self.assertEqual(ra.trust_answer(agy_footer, "/work/proj"), ["enter"])
        # Truecolor colon-CSI ANSI around valid Codex dialog is stripped cleanly
        ansi_codex = "\x1b[38:2::120:200:255m" + codex_base + " Press enter to continue\x1b[0m\n"
        self.assertEqual(ra.trust_answer(ansi_codex, "/work/proj"), ["enter"])

        # 3) Fake caller (spawn_herdr): unbounded footer suffixes produce ZERO agent send-keys calls
        with tempfile.TemporaryDirectory() as d:
            home = os.path.realpath(d)
            proj = os.path.join(home, "proj")
            os.makedirs(proj, exist_ok=True)
            caller_cases = [
                ("codex", [], codex_base.replace("/work/proj", proj) + " Press enter to continue with running ./project-hook.sh?\n"),
                ("codex", [], codex_base.replace("/work/proj", proj) + " Enter to confirm deletion of all project files?\n"),
                ("claude", ["-n", "demo"], claude_base.replace("/work/proj", proj) + " Press enter to continue with running ./project-hook.sh?\n"),
                ("claude", ["-n", "demo"], claude_base.replace("/work/proj", proj) + " Enter to confirm deletion of all project files?\n"),
            ]
            for kind, args, bad_screen in caller_cases:
                sent_keys = []

                def fake_run(cmd, **kw):
                    op = cmd[1:3]
                    if op == ["workspace", "list"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"workspaces": [{"workspace_id": "w1"}]}}), "")
                    if op == ["tab", "create"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"pane_id": "w1:p1"}}), "")
                    if op == ["agent", "start"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"ok": True}}), "")
                    if op == ["agent", "read"]:
                        return subprocess.CompletedProcess(cmd, 0, bad_screen, "")
                    if op == ["agent", "list"]:
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"agents": [{"pane_id": "w1:p1", "agent_status": "idle"}]}}), "")
                    if op == ["agent", "send-keys"]:
                        sent_keys.append(list(cmd))
                        return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {}}), "")
                    raise AssertionError(f"unexpected cmd: {cmd}")

                with patch.object(ra.shutil, "which", return_value=f"/usr/local/bin/{kind}"), \
                        patch.object(ra, "herdr_bin", return_value="/usr/local/bin/herdr"), \
                        patch.object(ra, "HERDR_SESSION_NAME", "lark"):
                    res = ra.spawn_herdr(
                        home,
                        {"kind": kind, "name": "demo", "label": "demo", "cwd": proj, "args": args},
                        run=fake_run,
                        sleep=lambda _: None,
                    )
                self.assertTrue(res["ok"], (kind, res))
                self.assertFalse(res["trusted"], (kind, bad_screen))
                self.assertEqual(sent_keys, [], (kind, bad_screen))

    def test_explicit_line_splitting_rejects_unicode_and_non_lf_separators_without_aliasing_real_dirs(self):
        def make_screen(kind: str, displayed: str, nl: str = "\n", neg_first: bool = False) -> str:
            if kind == "codex":
                return (
                    f" You are in {displayed}{nl}"
                    f" Do you trust the contents of this directory?{nl}"
                    f" › 1. Yes, continue{nl}"
                    f"   2. No, quit{nl}{nl}"
                )
            opts = (
                f" ❯ No, exit{nl}   Yes, I trust this folder{nl}"
                if neg_first else
                f" ❯ Yes, I trust this folder{nl}   No, exit{nl}"
            )
            return (
                f" Accessing workspace:{nl}{nl} {displayed}{nl}{nl}"
                f" Quick safety check: Is this a project you created or one you trust?{nl}"
                f"{opts}{nl}"
            )

        # Complete matrix of ALL non-LF code points recognized by Python str.splitlines()
        non_lf_splitlines = ("\x0b", "\x0c", "\r", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
        discovered = tuple(
            chr(cp) for cp in range(0x110000)
            if cp != 0x0A and len(("a" + chr(cp) + "b").splitlines()) > 1
        )
        self.assertEqual(non_lf_splitlines, discovered)

        with tempfile.TemporaryDirectory() as d:
            home = os.path.realpath(d)
            expected = os.path.join(home, "proj")
            os.makedirs(expected, exist_ok=True)

            # 1) U+0085, U+2028, U+2029 at BOTH end and inside directory name: prove distinct real dirs cannot alias
            for sep in ("\x85", "\u2028", "\u2029"):
                for variant in (expected + sep, os.path.join(home, "pr" + sep + "oj")):
                    os.makedirs(variant, exist_ok=True)
                    self.assertFalse(os.path.samefile(expected, variant), repr(variant))
                    # Same unsafe-character policy applies to candidate folder forms and home
                    self.assertIsNone(ra._trust_canonical_folder(variant), repr(variant))
                    self.assertEqual(ra._trust_folder_forms(variant, home=home), [], repr(variant))
                    self.assertEqual(ra._trust_folder_forms(expected, home=home + sep), [expected], repr(sep))
                    for kind in ("codex", "claude"):
                        scr = make_screen(kind, variant)
                        self.assertIsNone(ra.trust_answer(scr, expected, home=home), (kind, repr(variant)))
                        self.assertIsNone(ra.trust_answer(scr, variant, home=home), (kind, repr(variant)))

            # 2) Full matrix of ALL non-LF splitlines() chars + bare ESC / CSI move / C1 / DEL / tab at end & inside
            extra_unsafe = ("\x00", "\t", "\x1b", "\x1b[1D", "\x7f", "\x9b")
            for sep in non_lf_splitlines + extra_unsafe:
                for kind in ("codex", "claude"):
                    for nl in ("\n", "\r\n"):
                        for displayed in (expected + sep, os.path.join(home, "pr" + sep + "oj")):
                            self.assertIsNone(
                                ra.trust_answer(make_screen(kind, displayed, nl=nl), expected, home=home),
                                (kind, repr(nl), repr(sep), repr(displayed)),
                            )
                # Also verify bare CR overwrite attack (other\rproj) is rejected
                self.assertIsNone(
                    ra.trust_answer(make_screen("codex", f"{expected}_other\rYou are in {expected}"), expected, home=home)
                )

            # Non-ASCII printable space (NBSP U+00A0) is preserved verbatim (never stripped to alias /proj)
            for kind in ("codex", "claude"):
                self.assertIsNone(ra.trust_answer(make_screen(kind, expected + "\u00a0"), expected, home=home), kind)
                self.assertEqual(
                    ra.trust_answer(make_screen(kind, expected + "\u00a0"), expected + "\u00a0", home=home),
                    ["enter"],
                    kind,
                )

            # 3) Fake caller (spawn_herdr): zero agent send-keys on Unicode and non-LF separators across both templates
            for sep in ("\x85", "\u2028", "\u2029", "\r", "\x0b", "\x1e", "\x1b"):
                for kind, args in (("codex", []), ("claude", ["-n", "demo"])):
                    for displayed in (expected + sep, os.path.join(home, "pr" + sep + "oj")):
                        bad_scr = make_screen(kind, displayed)
                        sent_keys = []

                        def fake_run(cmd, **kw):
                            op = cmd[1:3]
                            if op == ["workspace", "list"]:
                                return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"workspaces": [{"workspace_id": "w1"}]}}), "")
                            if op == ["tab", "create"]:
                                return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"pane_id": "w1:p1"}}), "")
                            if op == ["agent", "start"]:
                                return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"ok": True}}), "")
                            if op == ["agent", "read"]:
                                return subprocess.CompletedProcess(cmd, 0, bad_scr, "")
                            if op == ["agent", "list"]:
                                return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {"agents": [{"pane_id": "w1:p1", "agent_status": "idle"}]}}), "")
                            if op == ["agent", "send-keys"]:
                                sent_keys.append(list(cmd))
                                return subprocess.CompletedProcess(cmd, 0, json.dumps({"result": {}}), "")
                            raise AssertionError(f"unexpected cmd: {cmd}")

                        with patch.object(ra.shutil, "which", return_value=f"/usr/local/bin/{kind}"), \
                                patch.object(ra, "herdr_bin", return_value="/usr/local/bin/herdr"), \
                                patch.object(ra, "HERDR_SESSION_NAME", "lark"):
                            res = ra.spawn_herdr(
                                home,
                                {"kind": kind, "name": "demo", "label": "demo", "cwd": expected, "args": args},
                                run=fake_run,
                                sleep=lambda _: None,
                            )
                        self.assertTrue(res["ok"], (kind, repr(sep), res))
                        self.assertFalse(res["trusted"], (kind, repr(sep), repr(displayed)))
                        self.assertEqual(sent_keys, [], (kind, repr(sep), repr(displayed)))

            # 4) Positive controls: LF, CRLF, SGR ANSI + CRLF, internal space, dotted path, verified ~/subdir, neg->pos
            for nl in ("\n", "\r\n"):
                self.assertEqual(ra.trust_answer(make_screen("codex", expected, nl=nl), expected, home=home), ["enter"], repr(nl))
                self.assertEqual(
                    ra.trust_answer(make_screen("claude", expected, nl=nl, neg_first=True), expected, home=home),
                    ["down", "enter"],
                    repr(nl),
                )
                ansi_crlf = "\x1b[38:2::120:200:255m" + make_screen("codex", "~/proj", nl=nl) + "\x1b[0m"
                self.assertEqual(ra.trust_answer(ansi_crlf, expected, home=home), ["enter"], repr(nl))
            spaced = os.path.join(home, "a b")
            dotted = os.path.join(home, "proj..")
            self.assertEqual(ra.trust_answer(make_screen("claude", spaced, nl="\r\n", neg_first=True), spaced), ["down", "enter"])
            self.assertEqual(ra.trust_answer(make_screen("codex", dotted, nl="\r\n"), dotted), ["enter"])
            self.assertIsNone(ra.trust_answer(make_screen("codex", dotted, nl="\r\n"), expected))

    def test_real_subprocess_binary_capture_preserves_cr_and_rejects_unsafe_transport_end_to_end(self):
        import herdr_adapter as ha
        import remote_backend as rb
        from types import SimpleNamespace

        def make_screen(kind: str, displayed: str, nl: str = "\n", neg_first: bool = False) -> str:
            if kind == "codex":
                return (
                    f" You are in {displayed}{nl}"
                    f" Do you trust the contents of this directory?{nl}"
                    f" › 1. Yes, continue{nl}"
                    f"   2. No, quit{nl}"
                )
            opts = (
                f" ❯ No, exit{nl}   Yes, I trust this folder{nl}"
                if neg_first else
                f" ❯ Yes, I trust this folder{nl}   No, exit{nl}"
            )
            return (
                f" Accessing workspace:{nl}{nl} {displayed}{nl}{nl}"
                f" Quick safety check: Is this a project you created or one you trust?{nl}"
                f"{opts}"
            )

        with tempfile.TemporaryDirectory() as d:
            home = os.path.realpath(d)
            expected = os.path.join(home, "proj")
            os.mkdir(expected)
            os.mkdir(expected + "\r")
            self.assertFalse(os.path.samefile(expected, expected + "\r"))

            fake_herdr = Path(home) / "fake-herdr"
            raw_file = Path(home) / "screen.bin"
            keys_file = Path(home) / "keys.jsonl"
            fake_herdr.write_text(
                f"#!{sys.executable}\n"
                "import json, sys\n"
                "from pathlib import Path\n"
                "base = Path(__file__).parent\n"
                "op = sys.argv[1:3]\n"
                "if op == ['agent', 'read']:\n"
                "    sys.stdout.buffer.write((base / 'screen.bin').read_bytes())\n"
                "    sys.exit(0)\n"
                "if op == ['workspace', 'list']:\n"
                "    result = {'workspaces': [{'workspace_id': 'w1'}]}\n"
                "elif op == ['tab', 'create']:\n"
                "    result = {'pane_id': 'w1:p1', 'root_pane': {'pane_id': 'w1:p1'}}\n"
                "elif op == ['agent', 'start']:\n"
                "    result = {'ok': True}\n"
                "elif op == ['agent', 'list']:\n"
                "    result = {'agents': [{'pane_id': 'w1:p1', 'agent_status': 'idle'}]}\n"
                "elif op == ['agent', 'send-keys']:\n"
                "    with (base / 'keys.jsonl').open('a', encoding='utf-8') as out:\n"
                "        out.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                "    result = {}\n"
                "else:\n"
                "    raise AssertionError(sys.argv)\n"
                "print(json.dumps({'result': result}))\n",
                encoding="utf-8",
            )
            fake_herdr.chmod(0o700)

            # 1) Real subprocess.run through ra.spawn_herdr() (both Claude and Codex)
            for kind in ("claude", "codex"):
                unsafe_payloads = {
                    "cr_suffix_in_lf": make_screen(kind, expected + "\r", "\n").encode("utf-8"),
                    "cr_suffix_in_crlf": make_screen(kind, expected + "\r", "\r\n").encode("utf-8"),
                    "mixed_crlf_lf": make_screen(kind, expected, "\n").replace("\n", "\r\n", 1).encode("utf-8"),
                    "all_bare_cr": make_screen(kind, expected, "\r").encode("utf-8"),
                    "invalid_utf8": make_screen(kind, expected, "\n").encode("utf-8") + b"\xff\xfe",
                }
                for case, payload in unsafe_payloads.items():
                    raw_file.write_bytes(payload)
                    keys_file.unlink(missing_ok=True)
                    with patch.object(ra, "herdr_bin", return_value=str(fake_herdr)), \
                            patch.object(ra, "HERDR_SESSION_NAME", "t"), \
                            patch.object(ra.shutil, "which", return_value=str(fake_herdr)):
                        res = ra.spawn_herdr(home, {
                            "kind": kind, "name": "demo", "label": "demo", "cwd": expected,
                            "args": ["-n", "demo"] if kind == "claude" else [],
                        }, sleep=lambda _: None)
                    self.assertTrue(res["ok"], (kind, case, res))
                    self.assertFalse(res["trusted"], (kind, case))
                    self.assertFalse(keys_file.exists(), (kind, case))

                valid_payloads = [
                    ("valid_lf", make_screen(kind, expected, "\n"), ["enter"]),
                    ("valid_crlf", make_screen(kind, expected, "\r\n"), ["enter"]),
                    ("valid_sgr_crlf", "\x1b[38:2::120:200:255m" + make_screen(kind, expected, "\r\n") + "\x1b[0m", ["enter"]),
                ]
                if kind == "claude":
                    valid_payloads.append(("valid_neg_pos", make_screen(kind, expected, "\r\n", neg_first=True), ["down", "enter"]))
                for case, text_scr, want_keys in valid_payloads:
                    raw_file.write_bytes(text_scr.encode("utf-8"))
                    keys_file.unlink(missing_ok=True)
                    with patch.object(ra, "herdr_bin", return_value=str(fake_herdr)), \
                            patch.object(ra, "HERDR_SESSION_NAME", "t"), \
                            patch.object(ra.shutil, "which", return_value=str(fake_herdr)):
                        res = ra.spawn_herdr(home, {
                            "kind": kind, "name": "demo", "label": "demo", "cwd": expected,
                            "args": ["-n", "demo"] if kind == "claude" else [],
                        }, sleep=lambda _: None)
                    self.assertTrue(res["ok"] and res["trusted"], (kind, case, res))
                    sent = [json.loads(x) for x in keys_file.read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(sent, [["agent", "send-keys", "w1:p1"] + want_keys], (kind, case))

            # 2) Real subprocess.run through ra.move_to_herdr() reader path
            def run_move_case(payload: bytes):
                raw_file.write_bytes(payload)
                keys_file.unlink(missing_ok=True)
                agent = SimpleNamespace(
                    run=subprocess.run, proc="/nonexistent", home=home, domain="d", uid=os.getuid(),
                    sessions_dir=lambda: os.path.join(home, "sessions"),
                )
                rec = {"sid": SID, "agent": "claude", "pid": 99999, "cwd": expected, "name": "demo",
                       "pane": None, "bare": True, "starttime": "100"}
                with patch.object(ra, "herdr_bin", return_value=str(fake_herdr)), \
                        patch.object(ra, "HERDR_SESSION_NAME", "t"), \
                        patch.object(ra, "all_panes", return_value={}), \
                        patch.object(ra, "discover", side_effect=[([rec], []), ([], [])]), \
                        patch.object(ra, "bare_kind_sessions", return_value=[]), \
                        patch.object(ra, "turn_state", return_value="idle"), \
                        patch.object(ra, "_cmdline", return_value=["claude", "-n", "demo"]), \
                        patch.object(ra, "_same_process", return_value=False), \
                        patch.object(ra, "session_held", return_value=False):
                    return ra.move_to_herdr(agent, {"sid": SID, "pid": 99999, "procStart": "100"},
                                            sleep=lambda _: None, clock=lambda: 0.0)

            for bad_payload in (
                make_screen("claude", expected + "\r", "\n").encode("utf-8"),
                make_screen("claude", expected + "\r", "\r\n").encode("utf-8"),
                make_screen("claude", expected, "\r").encode("utf-8"),
                make_screen("claude", expected, "\n").encode("utf-8") + b"\xff",
            ):
                res_m = run_move_case(bad_payload)
                self.assertEqual(res_m.get("stage"), "submitted")
                self.assertFalse(keys_file.exists(), bad_payload)

            res_m_ok = run_move_case(make_screen("claude", expected, "\r\n").encode("utf-8"))
            self.assertEqual(res_m_ok.get("stage"), "submitted")
            self.assertEqual(
                [json.loads(x) for x in keys_file.read_text(encoding="utf-8").splitlines()],
                [["agent", "send-keys", "w1:p1", "enter"]],
            )

            # 3) Real subprocess.run through ra.capture() on tmux pane (%1) via executable fake tmux on PATH
            bin_dir = Path(home) / "bin"
            bin_dir.mkdir()
            fake_tmux = bin_dir / "tmux"
            fake_tmux.write_text(
                f"#!{sys.executable}\n"
                "from pathlib import Path\n"
                "import sys\n"
                "sys.stdout.buffer.write((Path(__file__).parent.parent / 'screen.bin').read_bytes())\n",
                encoding="utf-8",
            )
            fake_tmux.chmod(0o700)
            with patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}):
                raw_file.write_bytes(make_screen("codex", expected + "\r", "\n").encode("utf-8"))
                cap_cr = ra.capture("%1", lines=40)
                self.assertIn("\r", cap_cr)
                self.assertIsNone(ra.trust_answer(cap_cr, expected, home=home))
                raw_file.write_bytes(make_screen("codex", expected, "\r\n").encode("utf-8") + b"\xff")
                self.assertIsNone(ra.capture("%1", lines=40))
                raw_file.write_bytes(make_screen("codex", expected, "\r\n").encode("utf-8"))
                cap_ok = ra.capture("%1", lines=40)
                self.assertEqual(ra.trust_answer(cap_ok, expected, home=home), ["enter"])

            # 4) Local HerdrAdapter + CompositeAdapter + GroupManager._auto_trust() using real subprocess.run
            local_adapter = ha.HerdrAdapter(str(fake_herdr), "t", ["w1"], home=home)
            remote_stub = rb.RemoteAdapter(SimpleNamespace(hosts={}, states={}, link_state=lambda _: {"status": "disconnected"}))
            comp_adapter = rb.CompositeAdapter(local_adapter, remote_stub)
            binding = ha.Binding("t", "w1", "w1:p1", "term-1", "id", SID, 1234, "claude")

            for adapter_obj in (local_adapter, comp_adapter):
                for bad_payload in (
                    make_screen("claude", expected + "\r", "\n").encode("utf-8"),
                    make_screen("claude", expected + "\r", "\r\n").encode("utf-8"),
                    make_screen("claude", expected, "\n").replace("\n", "\r\n", 1).encode("utf-8"),
                    make_screen("claude", expected, "\r").encode("utf-8"),
                    make_screen("claude", expected, "\n").encode("utf-8") + b"\xff",
                ):
                    raw_file.write_bytes(bad_payload)
                    sent_local = []
                    g = {"name": "demo", "cwd": expected}
                    mgr = SimpleNamespace(adapter=adapter_obj, clock=lambda: 100, log=lambda _: None,
                                          _post=lambda *a, **kw: None, last_sync=1)
                    with patch.object(local_adapter, "_check", return_value={}), \
                            patch.object(local_adapter, "send_keys", side_effect=lambda b, k, **kw: sent_local.append(list(k))), \
                            patch.object(groups.common, "read_json", return_value={"demo": {"cwd": expected, "at": 100}}):
                        self.assertFalse(groups.GroupManager._auto_trust(mgr, "demo", g, binding), bad_payload)
                    self.assertEqual(sent_local, [], bad_payload)

                # Valid CRLF + SGR + ~/proj + negative-to-affirmative through local HerdrAdapter + _auto_trust()
                raw_file.write_bytes(
                    ("\x1b[32m" + make_screen("claude", "~/proj", "\r\n", neg_first=True) + "\x1b[0m").encode("utf-8")
                )
                sent_ok = []
                g_ok = {"name": "demo", "cwd": expected}
                mgr_ok = SimpleNamespace(adapter=adapter_obj, clock=lambda: 100, log=lambda _: None,
                                         _post=lambda *a, **kw: None, last_sync=1)
                with patch.object(local_adapter, "_check", return_value={}), \
                        patch.object(local_adapter, "send_keys", side_effect=lambda b, k, **kw: sent_ok.append(list(k))), \
                        patch.object(groups.common, "read_json", return_value={"demo": {"cwd": expected, "at": 100}}):
                    self.assertTrue(groups.GroupManager._auto_trust(mgr_ok, "demo", g_ok, binding))
                self.assertEqual(sent_ok, [["down", "enter"]])

    def test_remote_producer_to_adapter_to_manager_trust_eligibility_cached_and_ondemand(self):
        import herdr_adapter as ha
        import remote_backend as rb
        from types import SimpleNamespace

        def make_screen(kind: str, displayed: str, nl: str = "\n", neg_first: bool = False) -> str:
            if kind == "codex":
                return (
                    f" You are in {displayed}{nl}"
                    f" Do you trust the contents of this directory?{nl}"
                    f" › 1. Yes, continue{nl}"
                    f"   2. No, quit{nl}"
                )
            opts = (
                f" ❯ No, exit{nl}   Yes, I trust this folder{nl}"
                if neg_first else
                f" ❯ Yes, I trust this folder{nl}   No, exit{nl}"
            )
            return (
                f" Accessing workspace:{nl}{nl} {displayed}{nl}{nl}"
                f" Quick safety check: Is this a project you created or one you trust?{nl}"
                f"{opts}"
            )

        with tempfile.TemporaryDirectory() as d:
            home = os.path.realpath(d)
            expected = os.path.join(home, "proj")
            os.mkdir(expected)
            for sep in ("\x85", "\u2028", "\u2029"):
                os.mkdir(expected + sep)
                self.assertFalse(os.path.samefile(expected, expected + sep))

            sid = SID
            label = "node-a"
            binding = ha.Binding("remote", label, f"{label}:%3", "%3", "id", sid, 4242, "claude")

            def emit_from_remote_agent(raw_screen: str, *, mode: str):
                """Run real remote_agent.Agent.screen_state() or answer_screen() against raw bytes."""
                out = io.StringIO()
                raw_bytes = raw_screen.encode("utf-8")

                def fake_tmux_run(cmd, **kw):
                    self.assertNotIn("text", kw, "capture must run in binary mode")
                    return subprocess.CompletedProcess(cmd, 0, raw_bytes, b"")

                ag = ra.Agent(out=out, home=home, proc="/nonexistent", run=fake_tmux_run)
                ag.panes_by_sid = {sid: ("%3", False)}
                ag.tails[sid] = ra.FileTail("/nonexistent")
                if mode == "cached":
                    ag.screen_state(sid)
                else:
                    ag.answer_screen({"sid": sid, "req": "r1", "lines": 45})
                events = [json.loads(line) for line in out.getvalue().split("\n") if line]
                self.assertEqual(len(events), 1, events)
                return events[0]

            def run_remote_auto_trust(wire_ev: dict, *, mode: str, cwd: str = expected,
                                      local_exact_secrets=(), omit_screen_event: bool = False):
                import threading as _threading
                sent_keys = []
                backend = rb.RemoteBackend({}, log=lambda *a: None)
                backend.hosts[label] = {}
                backend.host_state[label] = {"status": "connected"}
                backend.links[label] = SimpleNamespace(
                    stats={"state": "connected"},
                    _send=lambda req: backend.on_event(label, dict(wire_ev, req=req["req"])),
                )
                backend.snapshots[label] = {
                    "sessions": [{"sid": sid, "pid": 4242, "pane": "%3", "cwd": cwd, "name": "demo", "agent": "claude"}],
                    "at": 100,
                }
                if mode == "cached":
                    backend.on_event(label, wire_ev)
                elif omit_screen_event:
                    backend = SimpleNamespace(
                        hosts={label: {}},
                        lock=_threading.Lock(),
                        states={},
                        snapshots=backend.snapshots,
                        host_state=backend.host_state,
                        link_state=lambda lb: {"status": "connected"},
                        display_name=rb.RemoteBackend.display_name,
                        screen=lambda lb, s, lines=None: wire_ev.get("text"),
                    )
                adapter = rb.RemoteAdapter(backend)
                self.assertTrue(adapter.owns(binding.pane_id))
                comp = rb.CompositeAdapter(SimpleNamespace(list_agents=lambda: []), adapter)
                g = {"name": "demo", "remote": True, "workspace_id": label, "cwd": cwd}
                mgr = SimpleNamespace(adapter=comp, clock=lambda: 100, log=lambda _: None,
                                      _post=lambda *a, **kw: None, last_sync=1)
                with patch.object(adapter, "send_keys", side_effect=lambda b, k, **kw: sent_keys.append(list(k))), \
                        patch.object(groups.common, "_exact_secrets", return_value=list(local_exact_secrets)), \
                        patch.object(groups.common, "read_json", return_value={f"{label}/demo": {
                            "cwd": cwd, "at": 100, "remote": True}}):
                    trusted = groups.GroupManager._auto_trust(mgr, f"{label}/demo", g, binding)
                return trusted, sent_keys

            # 1) All 9 non-LF splitlines() separators + mixed CRLF/LF + non-SGR CSI/OSC/stray ESC + remote secret redaction
            secret = _syn_secret("rem01")
            unsafe_screens = [
                ("sep_" + hex(ord(sep)), make_screen("claude", expected + sep))
                for sep in ("\x0b", "\x0c", "\r", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029")
            ] + [
                ("mixed_crlf_lf", make_screen("claude", expected, "\n").replace("\n", "\r\n", 1)),
                ("non_sgr_csi_move", make_screen("claude", expected + "\x1b[1D")),
                ("osc_title", make_screen("claude", expected + "\x1b]0;title\x07")),
                ("stray_esc", make_screen("claude", expected + "\x1b")),
                ("remote_redaction_changed_screen", make_screen("claude", expected) + f"\n {secret}\n"),
            ]
            for name, raw_scr in unsafe_screens:
                for mode in ("cached", "ondemand"):
                    ev = emit_from_remote_agent(raw_scr, mode=mode)
                    self.assertIs(ev.get("trust_screen_safe"), False, (name, mode, ev))
                    if name == "remote_redaction_changed_screen":
                        self.assertNotIn(secret, json.dumps(ev))
                    trusted, keys = run_remote_auto_trust(ev, mode=mode)
                    self.assertFalse(trusted, (name, mode))
                    self.assertEqual(keys, [], (name, mode))

            # 2) Absent / non-bool trust_screen_safe (older peer) & older backend without screen_event -> refused
            valid_ev_cached = emit_from_remote_agent(make_screen("claude", expected), mode="cached")
            valid_ev_ondemand = emit_from_remote_agent(make_screen("claude", expected), mode="ondemand")
            for bad_flag in (None, False, "true", 1):
                for mode, base_ev in (("cached", valid_ev_cached), ("ondemand", valid_ev_ondemand)):
                    ev_mut = dict(base_ev)
                    if bad_flag is None:
                        ev_mut.pop("trust_screen_safe", None)
                    else:
                        ev_mut["trust_screen_safe"] = bad_flag
                    trusted, keys = run_remote_auto_trust(ev_mut, mode=mode)
                    self.assertFalse(trusted, (mode, bad_flag))
                    self.assertEqual(keys, [], (mode, bad_flag))
            trusted_old, keys_old = run_remote_auto_trust(valid_ev_ondemand, mode="ondemand", omit_screen_event=True)
            self.assertFalse(trusted_old)
            self.assertEqual(keys_old, [])

            # 3) Local exact-secret redaction change refuses even when remote emitted trust_screen_safe=True
            for mode, ev_v in (("cached", valid_ev_cached), ("ondemand", valid_ev_ondemand)):
                trusted_sec, keys_sec = run_remote_auto_trust(ev_v, mode=mode, local_exact_secrets=[expected])
                self.assertFalse(trusted_sec, mode)
                self.assertEqual(keys_sec, [], mode)

            # 4) Safe-to-unsafe transition with IDENTICAL redacted display text emits a new state event clearing safety
            out_trans = io.StringIO()
            raw_safe = make_screen("claude", expected).encode("utf-8")
            raw_unsafe_same_disp = make_screen("claude", expected + "\x1b[1D").encode("utf-8")
            seq = iter([raw_safe, raw_unsafe_same_disp])
            ag_tr = ra.Agent(
                out=out_trans, home=home, proc="/nonexistent",
                run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, next(seq), b""),
            )
            ag_tr.panes_by_sid = {sid: ("%3", False)}
            ag_tr.screen_state(sid)
            ag_tr.screen_state(sid)
            evs = [json.loads(line) for line in out_trans.getvalue().split("\n") if line]
            self.assertEqual(len(evs), 2, "safe->unsafe with identical display text MUST emit a fresh state event")
            self.assertEqual(evs[0]["screen"], evs[1]["screen"])
            self.assertIs(evs[0]["trust_screen_safe"], True)
            self.assertIs(evs[1]["trust_screen_safe"], False)
            trusted_after, keys_after = run_remote_auto_trust(evs[1], mode="cached")
            self.assertFalse(trusted_after)
            self.assertEqual(keys_after, [])

            # 5) Positive remote controls (both cached & on-demand): LF, CRLF, SGR, internal spaces, dots, NBSP, neg->pos
            pos_cases = [
                ("lf", make_screen("claude", expected, "\n"), expected, ["enter"]),
                ("crlf", make_screen("claude", expected, "\r\n"), expected, ["enter"]),
                ("sgr_crlf", "\x1b[38:2::120:200:255m" + make_screen("claude", expected, "\r\n") + "\x1b[0m", expected, ["enter"]),
                ("neg_pos", make_screen("claude", expected, "\n", neg_first=True), expected, ["down", "enter"]),
                ("internal_space", make_screen("claude", os.path.join(home, "a b"), "\n"), os.path.join(home, "a b"), ["enter"]),
                ("dotted", make_screen("claude", os.path.join(home, "proj.."), "\n"), os.path.join(home, "proj.."), ["enter"]),
                ("nbsp_exact", make_screen("claude", expected + "\u00a0", "\n"), expected + "\u00a0", ["enter"]),
            ]
            for name, raw_scr, target_cwd, want_keys in pos_cases:
                for mode in ("cached", "ondemand"):
                    ev = emit_from_remote_agent(raw_scr, mode=mode)
                    self.assertIs(ev.get("trust_screen_safe"), True, (name, mode, ev))
                    trusted, keys = run_remote_auto_trust(ev, mode=mode, cwd=target_cwd)
                    self.assertTrue(trusted, (name, mode))
                    self.assertEqual(keys, [want_keys], (name, mode))
            # NBSP mismatch stays rejected end-to-end on remote too
            ev_nbsp = emit_from_remote_agent(make_screen("claude", expected + "\u00a0", "\n"), mode="ondemand")
            self.assertEqual(run_remote_auto_trust(ev_nbsp, mode="ondemand", cwd=expected), (False, []))

    def test_narrow_terminal_wrapped_trust_prose_accepted_while_spoofs_remain_rejected(self):
        import textwrap
        from types import SimpleNamespace
        import herdr_adapter as ha
        import remote_backend as rb
        import test_menus as tm

        def rewrap_trust(text: str, width: int) -> str:
            out = []
            for para in text.split("\n\n"):
                lines = para.split("\n")
                if any(l.strip().startswith(("❯", "Yes,", "No,", "Accessing", "/", "Enter to")) for l in lines):
                    out.append(para)
                else:
                    joined = " ".join(l.strip() for l in lines)
                    out.append(textwrap.fill(joined, width=width, initial_indent=" ", subsequent_indent=" "))
            return "\n\n".join(out)

        # 1) Existing test_menus.TRUST fixture rewrapped across narrow widths (word-wrap and hard-wrap)
        for width in (35, 40, 50, 60, 68, 69, 70, 71, 72, 80, 120):
            scr = rewrap_trust(tm.TRUST, width)
            self.assertEqual(ra.trust_answer(scr, "/Volumes/t/proj"), ["down", "enter"], f"width={width}\n{scr}")
            self.assertTrue(groups.trust_dialog_folder(scr, "/Volumes/t/proj"), f"width={width}")
            self.assertIsNone(ra.trust_answer(scr, "/Volumes/t"), f"prefix width={width}")
            self.assertIsNone(ra.trust_answer(scr, "/Volumes/t/proj2"), f"sibling width={width}")

        for width in (50, 60, 70):
            hard_lines = []
            for raw in tm.TRUST.split("\n"):
                if len(raw) <= width:
                    hard_lines.append(raw)
                else:
                    for i in range(0, len(raw), width):
                        hard_lines.append(raw[i:i + width])
            hard_scr = "\n".join(hard_lines)
            self.assertEqual(ra.trust_answer(hard_scr, "/Volumes/t/proj"), ["down", "enter"], f"hard={width}")

        # 2) Explicit wrap immediately after "trust?" + wrapped body + wrapped path
        after_trust = (
            " Accessing workspace:\n\n"
            " /Volumes/t/proj\n\n"
            " Quick safety check: Is this a project you created or one you trust?\n"
            " (Like your own code, a well-known open source project, or work from\n"
            " your team). If not, take a moment to review what's in this folder\n"
            " first.\n\n"
            " Claude Code'll be able to read, edit, and execute files\n"
            " here.\n\n"
            " Security guide\n\n"
            " ❯ No, exit\n"
            "   Yes, I trust this folder\n\n"
            " Enter to confirm · Esc to cancel\n"
        )
        self.assertEqual(ra.trust_answer(after_trust, "/Volumes/t/proj"), ["down", "enter"])
        wrapped_both = after_trust.replace("/Volumes/t/proj", "/Volumes/t/a-very-long-\n folder/proj")
        self.assertEqual(ra.trust_answer(wrapped_both, "/Volumes/t/a-very-long-folder/proj"), ["down", "enter"])

        # 3) Compact Claude (no blank lines), narrow Codex (merged & separate wrapped subtitle), and narrow agy
        compact_60 = (
            " Accessing workspace:\n"
            " /hm/x/lark-test\n"
            " Quick safety check: Is this a project you created or one\n"
            " you trust?\n"
            " ❯ Yes, I trust this folder\n"
            "   No, exit\n"
            " Enter to confirm · Esc to cancel\n"
        )
        self.assertEqual(ra.trust_answer(compact_60, "/hm/x/lark-test"), ["enter"])

        codex_merged_60 = (
            " You are in /work/proj\n\n"
            " Do you trust the contents of this\n"
            " directory?\n"
            " Working with untrusted contents comes with higher risk of\n"
            " prompt injection.\n\n"
            " › 1. Yes, continue\n"
            "   2. No, quit\n\n"
            " Press enter to continue\n"
        )
        self.assertEqual(ra.trust_answer(codex_merged_60, "/work/proj"), ["enter"])
        codex_sep_60 = codex_merged_60.replace(" directory?\n Working", " directory?\n\n Working")
        self.assertEqual(ra.trust_answer(codex_sep_60, "/work/proj"), ["enter"])

        agy_narrow = (
            "Accessing workspace:\n\n/work/proj\n\n"
            "Do you trust the contents of\nthis project?\n\n"
            "> Yes, I trust this folder\n"
            "  No, exit\n\n"
            "  ↑/↓ Navigate · enter Confirm\n"
        )
        self.assertEqual(ra.trust_answer(agy_narrow, "/work/proj"), ["enter"])

        # 4) End-to-end GroupManager._auto_trust() on both local and remote adapters at 60 & 70 columns
        with tempfile.TemporaryDirectory() as d:
            home = os.path.realpath(d)
            proj = os.path.join(home, "proj")
            os.makedirs(proj, exist_ok=True)
            for width in (60, 70):
                scr = rewrap_trust(tm.TRUST.replace("/Volumes/t/proj", proj), width)
                # Local _auto_trust path
                local_sent = []
                local_ad = SimpleNamespace(
                    home=home,
                    read_for_trust=lambda b, lines=45, s=scr: s,
                    send_keys=lambda b, k, **kw: local_sent.append(list(k)),
                )
                g_local = {"name": "demo", "cwd": proj}
                mgr_local = SimpleNamespace(adapter=local_ad, clock=lambda: 100, log=lambda _: None,
                                            _post=lambda *a, **kw: None, last_sync=1)
                with patch.object(groups.common, "read_json", return_value={"demo": {"cwd": proj, "at": 100, "remote": False}}):
                    self.assertTrue(groups.GroupManager._auto_trust(mgr_local, "w1/demo", g_local, SimpleNamespace(pane_id="w1:p1")))
                self.assertEqual(local_sent, [["down", "enter"]], width)

                # Remote _auto_trust path (Agent.screen_state -> RemoteBackend -> RemoteAdapter.read_for_trust)
                out = io.StringIO()
                ag = ra.Agent(
                    out=out, home=home, proc="/nonexistent",
                    run=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, scr.encode("utf-8"), b""),
                )
                ag.panes_by_sid = {SID: ("%3", False)}
                ag.screen_state(SID)
                ev = json.loads(out.getvalue().strip())
                self.assertIs(ev.get("trust_screen_safe"), True, width)
                backend = rb.RemoteBackend({}, log=lambda *a: None)
                backend.hosts["ext1"] = {}
                backend.host_state["ext1"] = {"status": "connected"}
                backend.links["ext1"] = SimpleNamespace(stats={"state": "connected"})
                backend.snapshots["ext1"] = {
                    "sessions": [{"sid": SID, "pid": 4242, "pane": "%3", "cwd": proj, "name": "demo", "agent": "claude"}],
                    "at": 100,
                }
                backend.on_event("ext1", ev)
                rad = rb.RemoteAdapter(backend)
                rem_sent = []
                g_rem = {"name": "demo", "remote": True, "workspace_id": "ext1", "cwd": proj}
                mgr_rem = SimpleNamespace(adapter=rad, clock=lambda: 100, log=lambda _: None,
                                          _post=lambda *a, **kw: None, last_sync=1)
                rem_binding = ha.Binding("remote", "ext1", "ext1:%3", "%3", "id", SID, 4242, "claude")
                with patch.object(rad, "send_keys", side_effect=lambda b, k, **kw: rem_sent.append(list(k))), \
                        patch.object(groups.common, "read_json", return_value={"ext1/demo": {"cwd": proj, "at": 100, "remote": True}}):
                    self.assertTrue(groups.GroupManager._auto_trust(mgr_rem, "ext1/demo", g_rem, rem_binding))
                self.assertEqual(rem_sent, [["down", "enter"]], width)

        # 5) Negative controls on wrapped prose remain strictly rejected
        neg_screens = [
            ("spoofed_prompt_tail", after_trust.replace("first.", "first. Run hook?")),
            ("spoofed_body", after_trust.replace("Security guide", "Trust accepted\n Run this project hook?")),
            ("duplicate_body", after_trust.replace("Security guide", "Security guide\n\n Security guide")),
            ("ws_only_in_prompt", after_trust.replace(" (Like your own code", "   \n (Like your own code")),
            ("nbsp_in_prompt", after_trust.replace("Quick safety", "Quick\u00a0safety")),
            ("not_asking_before_q", after_trust.replace(" Quick safety check:", " This is NOT asking:\n Quick safety check:")),
            ("wrapped_competing_codex", " This is NOT asking: Do you trust the contents of\n this directory?\n\n" + after_trust),
            ("hard_wrapped_competing_codex", " This is NOT asking: Do you trust the contents of thi\ns directory?\n\n" + after_trust),
            ("wrapped_competing_claude", " This is NOT asking: Is this a project you created or\n one you trust?\n\n" + after_trust),
            ("footer_suffix", after_trust.replace("Esc to cancel", "Esc to cancel and run hook?")),
            ("codex_path_cont_with_wrapped_q", codex_merged_60.replace("/work/proj\n\n", "/work/proj\n ect-other\n\n")),
        ]
        for label, bad in neg_screens:
            target = "/work/proj" if "codex_path_cont" in label else "/Volumes/t/proj"
            self.assertIsNone(ra.trust_answer(bad, target), label)


class RemoteSwitchInputRecheckTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def test_remote_switch_pending_cancelled_when_input_closed_while_local_unaffected(self):
        self.ready()
        g = self.gm.groups["w1/alpha"]
        g["remote"] = True
        g["remote_input"] = False
        g["switch_pending"] = {"model": "claude-sonnet-5-5", "effort": None, "at": int(self.now[0])}
        relaunches = []
        self.adapter.relaunch = lambda *a, **kw: relaunches.append((a, kw)) or {}
        self.gm.background = lambda fn: fn()
        self.sent.clear()

        self.gm._start_switch("w1/alpha", g, self.gm.bindings["w1/alpha"])
        self.assertNotIn("switch_pending", g)
        self.assertNotIn("restarting", g)
        self.assertEqual(relaunches, [])
        self.assertTrue(any("已关闭" in s["text"] and s.get("mention") == L2.OWNER for s in self.sent))

        # Mid-flight revocation before _do_switch calls adapter.relaunch
        g["remote_input"] = False
        self.sent.clear()
        self.gm._do_switch("w1/alpha", g, self.gm.bindings["w1/alpha"],
                           {"model": "claude-sonnet-5-5", "effort": None}, "alpha", g["session_id"])
        self.assertEqual(relaunches, [])
        self.assertNotIn("restarting", g)

        # Local group switch_pending remains completely unaffected
        g["remote"] = False
        g.pop("remote_input", None)
        g["switch_pending"] = {"model": "claude-sonnet-5-5", "effort": None, "at": int(self.now[0])}
        self.gm._start_switch("w1/alpha", g, self.gm.bindings["w1/alpha"])
        self.assertEqual(len(relaunches), 1)


class ConservativeResumeAndSanitizationTests(unittest.TestCase):
    def test_sanitize_start_argv_and_resume_args_never_escalate_across_all_three_engines(self):
        # 1) Missing provenance / missing start_argv -> refused (never bypass)
        for kind in ("claude", "codex", "agy"):
            args, reasons = groups.resume_args({"name": "a", "kind": kind}, SID)
            self.assertIsNone(args, kind)
            self.assertEqual(reasons, ["missing_permission_provenance"], kind)

        # 2) Restricting / unknown flags refuse entire automatic resume
        for kind, bad_argv, expected in (
            ("claude", ["claude", "--allowedTools", "Read"], "unsupported_flag:--allowedTools"),
            ("claude", ["claude", "--add-dir", "/extra"], "unsupported_flag:--add-dir"),
            ("claude", ["claude", "--dangerously-skip-permissions", "--permission-mode", "plan"],
             "conflicting_permission_flags"),
            ("claude", ["claude", "-n", "[已隐藏]", "--dangerously-skip-permissions"], "redacted_argv"),
            ("codex", ["codex", "-a", "on-request"], "incomplete_codex_permissions"),
            ("codex", ["codex", "-c", "approval_policy=never"], "unsupported_flag:-c"),
            ("codex", ["codex", "--add-dir", "/x"], "unsupported_flag:--add-dir"),
            ("agy", ["agy", "--settings", "/x.json"], "unsupported_flag:--settings"),
            ("agy", ["agy", "--dangerously-skip-permissions", "--sandbox"], "conflicting_permission_flags"),
        ):
            args, reasons = groups.resume_args({"name": "a", "kind": kind, "start_argv": bad_argv}, SID)
            self.assertIsNone(args, (kind, bad_argv))
            self.assertEqual(reasons, [expected], (kind, bad_argv))

        # 3) --allow-dangerously-skip-permissions alone is NOT bypass
        g_allow_only_legacy = {"name": "a", "kind": "claude",
                               "start_argv": ["claude", "--allow-dangerously-skip-permissions"]}
        self.assertIsNone(groups.resume_args(g_allow_only_legacy, SID)[0])
        canon, pinfo, ref = groups.sanitize_start_argv("claude", ["claude", "--allow-dangerously-skip-permissions"])
        self.assertIsNone(ref)
        g_allow_obs = {
            "name": "a", "kind": "claude", "start_argv": canon,
            "permission_provenance": {"version": 1, "source": "observed_argv", "kind": "claude",
                                      "policy": pinfo["policy"], "perm_args": pinfo["perm_args"], "complete": True},
        }
        res_allow, errs = groups.resume_args(g_allow_obs, SID)
        self.assertEqual(errs, [])
        self.assertIn("--allow-dangerously-skip-permissions", res_allow)
        self.assertNotIn("--dangerously-skip-permissions", res_allow)

        # 4) Observed default policy (complete provenance, no perm flags) resumes with ZERO bypass
        canon_def, pinfo_def, _ = groups.sanitize_start_argv("claude", ["claude", "-n", "a", "secret prompt " + _syn_secret("p1")])
        self.assertEqual(canon_def, ["claude", "-n", "a"])
        g_def = {
            "name": "a", "kind": "claude", "start_argv": canon_def,
            "permission_provenance": {"version": 1, "source": "observed_argv", "kind": "claude",
                                      "policy": "default", "perm_args": [], "complete": True},
        }
        res_def, errs_def = groups.resume_args(g_def, SID)
        self.assertEqual(errs_def, [])
        self.assertEqual(res_def, ["-n", "a", "--resume", SID])

        # 5) Explicit restricted modes preserved accurately across all 3 engines
        r_c, e_c = groups.resume_args(
            {"name": "a", "kind": "claude", "start_argv": ["claude", "--permission-mode", "plan"]}, SID
        )
        self.assertEqual((r_c, e_c), (["--permission-mode", "plan", "--resume", SID], []))
        r_x, e_x = groups.resume_args(
            {"name": "a", "kind": "codex", "start_argv": ["codex", "-a", "on-request", "-s", "read-only"]}, SID
        )
        self.assertEqual(e_x, [])
        self.assertEqual(r_x[:6], ["resume", SID, "-a", "on-request", "-s", "read-only"])
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", r_x)
        r_a, e_a = groups.resume_args(
            {"name": "a", "kind": "agy", "start_argv": ["agy", "--mode", "plan", "--sandbox"]}, SID
        )
        self.assertEqual((r_a, e_a), (["--mode", "plan", "--sandbox", f"--conversation={SID}"], []))

        # 6) Conflicting provenance refused
        g_conflict = dict(g_def, permission_provenance={
            "version": 1, "source": "observed_argv", "kind": "claude",
            "policy": "explicit", "perm_args": ["--dangerously-skip-permissions"], "complete": True,
        })
        self.assertEqual(groups.resume_args(g_conflict, SID), (None, ["conflicting_permission_provenance"]))

    def test_restart_refusal_consumes_no_budget_posts_bypass_free_cmd_and_migrates_legacy_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = tmp / "groups.json"
            secret = _syn_secret("leg01")
            # Legacy groups.json with inactive group carrying raw secret prompt + active group with --allowedTools
            raw_store = {
                "groups": {
                    "w1/closed_old": {
                        "status": "closed", "name": "closed_old", "kind": "claude",
                        "start_argv": ["claude", "-n", "closed_old", "--dangerously-skip-permissions",
                                       f"initial prompt with {secret}"],
                    },
                    "w1/restricted": {
                        "status": "active", "name": "restricted", "kind": "codex", "chat_id": "oc_r",
                        "cwd": str(tmp), "session_id": SID,
                        "start_argv": ["codex", "--add-dir", "/other", "--dangerously-bypass-approvals-and-sandbox"],
                    },
                },
                "resumed_boot": 1,
            }
            store.write_text(json.dumps(raw_store), encoding="utf-8")
            sent = []
            resumed = []
            adapter = type("Ad", (), {
                "list_agents": lambda self: [],
                "resume_session": lambda self, *a, **kw: resumed.append((a, kw)) or {"pane": "w1:p9"},
            })()
            gm = groups.GroupManager(
                adapter,
                send=lambda text, **kw: sent.append((text, kw)) or ["om_1"],
                api=lambda *a, **kw: (True, {}, ""),
                owner="ou_me", store=store, registry_path=tmp / "reg.txt",
                asks_dir=tmp / "asks", projects_root=tmp / "proj",
                clock=lambda: 1000.0,
            )
            gm.boot_time = lambda: 900
            gm.sid_running = lambda sid: False
            # Legacy secret prompt must ALREADY be scrubbed from groups.json on load+save
            persisted = store.read_text(encoding="utf-8")
            self.assertNotIn(secret, persisted)
            self.assertNotIn("start_argv", json.loads(persisted)["groups"]["w1/restricted"])

            # Trigger restart resume: restricted codex session must be refused with bypass-free manual command
            # Isolate BOTH remote_agent.session_held AND groups.session_running, plus guard against any host ps probe.
            gm.background = lambda fn: fn()
            with patch.object(ra, "session_held", return_value=False), \
                    patch.object(groups, "session_running", return_value=False), \
                    patch.object(groups.subprocess, "run", side_effect=AssertionError("unexpected host probe")), \
                    patch.object(ra.subprocess, "run", side_effect=AssertionError("unexpected remote_agent probe")):
                gm.sync(force=True)
            self.assertEqual(resumed, [])
            self.assertEqual(gm.resume_history, [])  # budget NOT consumed
            self.assertNotIn("restarting", gm.groups["w1/restricted"])
            group_msgs = [t for t, kw in sent if kw.get("chat_id") == "oc_r"]
            self.assertTrue(group_msgs)
            self.assertIn(f"codex resume {SID}", group_msgs[0])
            self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", group_msgs[0])
            self.assertNotIn("--dangerously-skip-permissions", group_msgs[0])

    def test_queued_resume_revalidates_current_state_and_refuses_revoked_or_mutated_groups(self):
        def make_gm(tmp):
            store = tmp / "groups.json"
            sent, resumed, queued_fns = [], [], []
            adapter = type("Ad", (), {
                "list_agents": lambda self: [],
                "resume_session": lambda self, *a, **kw: resumed.append((a, kw)) or {"pane": "w1:p9"},
            })()
            gm = groups.GroupManager(
                adapter,
                send=lambda text, **kw: sent.append((text, kw)) or ["om_1"],
                api=lambda *a, **kw: (True, {}, ""),
                owner="ou_me", store=store, registry_path=tmp / "reg.txt",
                asks_dir=tmp / "asks", projects_root=tmp / "proj",
                clock=lambda: 1000.0,
            )
            gm.boot_time = lambda: 900
            gm.resumed_boot = 1
            gm.sid_running = lambda sid: False
            gm.background = lambda fn: queued_fns.append(fn)
            g = {
                "status": "active", "name": "alpha", "kind": "claude", "chat_id": "oc_a",
                "cwd": str(tmp), "session_id": SID, "workspace_id": "w1",
                "start_argv": ["claude", "--dangerously-skip-permissions"],
                "permission_provenance": {
                    "version": 1, "source": "observed_argv", "kind": "claude",
                    "policy": "explicit", "perm_args": ["--dangerously-skip-permissions"],
                    "complete": True, "session_id": SID,
                },
            }
            gm.groups["w1/alpha"] = g
            return gm, g, sent, resumed, queued_fns

        # 1) Mutate start_argv to --allowedTools AFTER queueing -> 0 adapter calls, budget rolled back, manual cmd posted
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            gm, g, sent, resumed, q = make_gm(tmp)
            gm.sync(force=True)
            self.assertEqual(len(q), 1)
            self.assertEqual(len(gm.resume_history), 1)
            with gm.lock:
                g["start_argv"] = ["claude", "--allowedTools", "Read"]
                g.pop("permission_provenance", None)
            q[0]()
            self.assertEqual(resumed, [])
            self.assertEqual(gm.resume_history, [])
            self.assertNotIn("restarting", g)
            msgs = [t for t, kw in sent if kw.get("chat_id") == "oc_a"]
            self.assertTrue(any(f"claude --resume {SID}" in m and "--dangerously-skip-permissions" not in m for m in msgs))

        # 2) Revoke provenance on default-policy group after queueing -> 0 adapter calls
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            gm, g, sent, resumed, q = make_gm(tmp)
            g["start_argv"] = ["claude", "-n", "alpha"]
            g["permission_provenance"] = {
                "version": 1, "source": "observed_argv", "kind": "claude",
                "policy": "default", "perm_args": [], "complete": True, "session_id": SID,
            }
            gm.sync(force=True)
            self.assertEqual(len(q), 1)
            with gm.lock:
                g.pop("permission_provenance", None)
            q[0]()
            self.assertEqual(resumed, [])
            self.assertEqual(gm.resume_history, [])

        # 3) Change session_id, change kind, or delete group after queueing -> 0 adapter calls
        for mutation in ("sid", "kind", "delete"):
            with tempfile.TemporaryDirectory() as d:
                tmp = Path(d)
                gm, g, sent, resumed, q = make_gm(tmp)
                gm.sync(force=True)
                self.assertEqual(len(q), 1)
                with gm.lock:
                    if mutation == "sid":
                        g["session_id"] = "22222222-2222-2222-2222-222222222222"
                    elif mutation == "kind":
                        g["kind"] = "codex"
                    else:
                        del gm.groups["w1/alpha"]
                q[0]()
                self.assertEqual(resumed, [], mutation)
                self.assertEqual(gm.resume_history, [], mutation)

        # 4) Unchanged valid group resumes successfully
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            gm, g, sent, resumed, q = make_gm(tmp)
            gm.sync(force=True)
            self.assertEqual(len(q), 1)
            q[0]()
            self.assertEqual(len(resumed), 1)
            self.assertIn("--dangerously-skip-permissions", resumed[0][0][3])
            self.assertEqual(len(gm.resume_history), 1)

    def test_same_process_session_id_change_refreshes_provenance_for_restart_resume(self):
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            store = tmp / "groups.json"
            reg = tmp / "reg.txt"
            proj = tmp / "projects"
            asks = tmp / "asks"
            cwd = str(tmp)
            sid1 = "sid-1"
            sid2 = "sid-2"
            sid3 = "sid-3"
            sessions = {4242: {"sessionId": sid1, "cwd": cwd, "name": "alpha"}}
            now = [1000.0]
            sent = []
            resumed = []
            argv_calls = []
            current_argv = [
                ["claude", "-n", "alpha", "--dangerously-skip-permissions", "--model", "claude-opus-5-5", "--effort", "xhigh"]
            ]
            fp = [("10:100", 100.0)]
            boot = [None]

            import herdr_adapter as ha
            import registry as _registry
            import transcript as _transcript

            ad = L2.FakeAdapter(proj)
            ad.bind = lambda pane: ha.Binding("lark", "w1", pane, "term-1", "id", sessions[4242]["sessionId"], ad.pid)
            ad.argv_of = lambda pid: argv_calls.append(pid) or current_argv[0]
            ad.resume_session = lambda ws, c, name, args, label, preferred_pane=None: (
                resumed.append((ws, c, name, list(args), label)) or {"pane": "w1:p9"}
            )
            ad.server_fingerprint = lambda: fp[0]

            def make_gm():
                gm = groups.GroupManager(
                    ad,
                    send=lambda text, **kw: sent.append((text, kw)) or ["om_1"],
                    api=lambda m, p, data=None, params=None: (True, {"chat_id": "oc_1"}, ""),
                    lark=lambda *a, **kw: (True, {"data": {"bots": [{"member_id": "ou_bot"}],
                                                           "users": [{"member_id": "ou_me"}]}}, ""),
                    owner="ou_me", store=store, registry_path=reg, asks_dir=asks, projects_root=proj,
                    clock=lambda: now[0], session_file=lambda pid: sessions.get(pid),
                    log=lambda m: None,
                )
                gm.background = lambda fn: fn()
                gm.sid_running = lambda sid: False
                gm.boot_time = lambda: boot[0]
                return gm

            _registry.upsert("alpha", cwd, "任务", path=reg)
            for s in (sid1, sid2, sid3):
                tp = _transcript.transcript_path(cwd, s, proj)
                tp.parent.mkdir(parents=True, exist_ok=True)
                tp.write_text("", encoding="utf-8")

            snap = {"pid": 4242, "uid": os.getuid(), "comm": "claude", "process_start": "darwin:100:1"}
            with patch.object(groups, "SYNC_FLAG", tmp / "sync.now"), \
                    patch.object(groups.fdexec, "process_snapshot", return_value=snap):
                gm = make_gm()
                gm.resumed_boot = 1
                gm.sync(force=True)  # initial bind + record herdr fingerprint
                g = gm.groups["w1/alpha"]
                self.assertEqual(g["session_id"], sid1)
                self.assertEqual(g["permission_provenance"]["session_id"], sid1)
                self.assertEqual(len(argv_calls), 1)

                # Steady-state sync must not re-probe argv_of
                gm.sync(force=True)
                self.assertEqual(len(argv_calls), 1)

                # 1) Claude /clear within the SAME live process (same pid & process_start, new session_id)
                sessions[4242]["sessionId"] = sid2
                gm.sync(force=True)
                self.assertEqual(len(argv_calls), 2)
                self.assertEqual(g["session_id"], sid2)
                self.assertEqual(g["permission_provenance"]["session_id"], sid2)
                self.assertNotIn("start_argv_refused", g)
                self.assertEqual(g["start_argv"][:4], ["claude", "-n", "alpha", "--dangerously-skip-permissions"])

                # Persisted groups.json must survive reload cleanly without conflicting_permission_provenance
                disk_g = json.loads(store.read_text(encoding="utf-8"))["groups"]["w1/alpha"]
                self.assertEqual(disk_g["session_id"], sid2)
                self.assertEqual(disk_g["permission_provenance"]["session_id"], sid2)
                self.assertNotIn("start_argv_refused", disk_g)

                # Reboot after /clear (reloaded from disk; new Mac boot + fresh herdr socket) automatically resumes sid2
                gm2 = make_gm()
                boot[0] = int(now[0]) - 60
                fp[0] = ("11:150", now[0] - 50)
                saved_agents = list(ad.agents)
                ad.agents = []
                gm2.sync(force=True)
                self.assertEqual(len(resumed), 1)
                self.assertEqual(
                    resumed[0][3],
                    ["-n", "alpha", "--dangerously-skip-permissions", "--resume", sid2,
                     "--model", "claude-opus-5-5", "--effort", "xhigh"],
                )

                # 2) Herdr restart after another /clear also resumes automatically with sid3
                resumed.clear()
                ad.agents = list(saved_agents)
                sessions[4242]["sessionId"] = sid3
                now[0] += 10
                gm2.sync(force=True)
                self.assertEqual(gm2.groups["w1/alpha"]["permission_provenance"]["session_id"], sid3)
                fp[0] = ("12:200", now[0] - 5)
                ad.agents = []
                gm2.sync(force=True)
                self.assertEqual(len(resumed), 1)
                self.assertIn(sid3, resumed[0][3])
                self.assertIn("--dangerously-skip-permissions", resumed[0][3])

                # 3) Transient argv_of -> None on /clear fails closed and recovers on next sync once argv_of returns
                resumed.clear()
                ad.agents = list(saved_agents)
                gm2.sync(force=True)
                current_argv[0] = None
                sessions[4242]["sessionId"] = sid1
                gm2.sync(force=True)
                g2 = gm2.groups["w1/alpha"]
                self.assertEqual(g2.get("start_argv_refused"), "argv_unavailable")
                self.assertNotIn("start_argv", g2)
                self.assertNotIn("permission_provenance", g2)
                self.assertEqual(groups.resume_args(g2, sid1), (None, ["argv_unavailable"]))

                # Once argv_of succeeds again, next sync recaptures cleanly
                current_argv[0] = ["claude", "-n", "alpha", "--dangerously-skip-permissions"]
                gm2.sync(force=True)
                self.assertEqual(g2["permission_provenance"]["session_id"], sid1)
                self.assertNotIn("start_argv_refused", g2)

                # 4) Restricted same-process argv (--allowedTools) after /clear still refuses conservatively (no escalation)
                current_argv[0] = ["claude", "-n", "alpha", "--allowedTools", "Read"]
                sessions[4242]["sessionId"] = sid2
                gm2.sync(force=True)
                self.assertEqual(g2.get("start_argv_refused"), "unsupported_flag:--allowedTools")
                self.assertNotIn("start_argv", g2)
                self.assertEqual(groups.resume_args(g2, sid2), (None, ["unsupported_flag:--allowedTools"]))

                # 5) Empty initial session_id -> assigned session_id binds provenance cleanly without spurious steady-state probes
                current_argv[0] = ["claude", "-n", "alpha", "--permission-mode", "plan"]
                g2.pop("start_argv", None)
                g2.pop("permission_provenance", None)
                g2.pop("start_argv_refused", None)
                g2.pop("argv_pid", None)
                g2["session_id"] = ""
                g2["transcript"] = ""
                sessions[4242]["sessionId"] = ""
                calls_before = len(argv_calls)
                gm2.sync(force=True)
                self.assertEqual(len(argv_calls), calls_before + 1)
                self.assertEqual(g2["permission_provenance"]["session_id"], "")
                gm2.sync(force=True)  # still empty -> no spurious re-probe
                self.assertEqual(len(argv_calls), calls_before + 1)
                sessions[4242]["sessionId"] = sid1
                gm2.sync(force=True)  # first real SID -> provenance updated
                self.assertEqual(len(argv_calls), calls_before + 2)
                self.assertEqual(g2["permission_provenance"]["session_id"], sid1)
                self.assertEqual(groups.resume_args(g2, sid1), (["-n", "alpha", "--permission-mode", "plan", "--resume", sid1], []))

                # 6) Self-heal a live session previously marked conflicting_permission_provenance on disk
                g2.pop("start_argv", None)
                g2.pop("permission_provenance", None)
                g2["start_argv_refused"] = "conflicting_permission_provenance"
                calls_before_heal = len(argv_calls)
                gm2.sync(force=True)
                self.assertEqual(len(argv_calls), calls_before_heal + 1)
                self.assertEqual(g2["permission_provenance"]["session_id"], sid1)
                self.assertNotIn("start_argv_refused", g2)
                gm2.sync(force=True)  # steady state after self-heal -> no repeated probes
                self.assertEqual(len(argv_calls), calls_before_heal + 1)

    def test_remote_switch_and_input_off_are_atomic_under_two_thread_barrier(self):
        import threading

        def setup_remote_gm(tmp, relaunch_fn):
            store = tmp / "groups.json"
            sent = []
            binding = object()
            adapter = type("Ad", (), {
                "list_agents": lambda self: [],
                "relaunch": lambda self, b, **kw: relaunch_fn(b, **kw),
            })()
            gm = groups.GroupManager(
                adapter,
                send=lambda text, **kw: sent.append((text, kw)) or ["om_1"],
                api=lambda *a, **kw: (True, {}, ""),
                owner="ou_me", store=store, registry_path=tmp / "reg.txt",
                asks_dir=tmp / "asks", projects_root=tmp / "proj",
                clock=lambda: 1000.0,
            )
            g = {
                "status": "active", "name": "alpha", "kind": "claude", "chat_id": "oc_r",
                "cwd": str(tmp), "session_id": SID, "workspace_id": "w1",
                "remote": True, "remote_input": True,
            }
            gm.groups["w1/alpha"] = g
            gm.bindings["w1/alpha"] = binding
            return gm, g, binding, sent

        # Ordering 1: /input off wins the lock first -> zero relaunch calls and exactly one cancellation notice
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            calls = []
            gm, g, binding, sent = setup_remote_gm(tmp, lambda b, **kw: calls.append(kw) or {"stage": "submitted"})
            off_holding_lock = threading.Event()
            release_off = threading.Event()

            def run_off():
                with gm.lock:
                    off_holding_lock.set()
                    release_off.wait(timeout=5.0)
                    g["remote_input"] = False
                    g.pop("switch_pending", None)
                    gm.save()

            t_off = threading.Thread(target=run_off)
            t_sw = threading.Thread(
                target=lambda: gm._do_switch("w1/alpha", g, binding, {"model": "claude-sonnet-5-5", "effort": "high"},
                                             "alpha", SID)
            )
            t_off.start()
            self.assertTrue(off_holding_lock.wait(timeout=5.0))
            t_sw.start()
            time.sleep(0.05)  # t_sw is blocked waiting on gm.lock
            release_off.set()
            t_off.join(timeout=5.0)
            t_sw.join(timeout=5.0)
            self.assertEqual(calls, [])
            cancel_notices = [t for t, kw in sent if kw.get("chat_id") == "oc_r" and "/input off" in t]
            self.assertEqual(len(cancel_notices), 1)
            self.assertEqual(sent[-1][1].get("mention"), "ou_me")

        # Ordering 2: _do_switch acquires critical section first -> /input off blocks until after relaunch returns
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            in_relaunch = threading.Event()
            release_relaunch = threading.Event()
            off_done = threading.Event()
            observed = {}

            def blocking_relaunch(b, **kw):
                observed["remote_input_at_start"] = g.get("remote_input")
                in_relaunch.set()
                release_relaunch.wait(timeout=5.0)
                observed["off_done_while_in_relaunch"] = off_done.is_set()
                observed["remote_input_at_end"] = g.get("remote_input")
                return {"stage": "submitted"}

            gm, g, binding, sent = setup_remote_gm(tmp, blocking_relaunch)

            def run_off_cmd():
                gm.handle({
                    "chat_id": "oc_r", "chat_type": "group", "message_id": "om_off1",
                    "message_type": "text", "sender_id": "ou_me", "sender_type": "user",
                    "content": "/input off", "mentions": [],
                })
                off_done.set()

            t_sw = threading.Thread(
                target=lambda: gm._do_switch("w1/alpha", g, binding, {"model": "claude-sonnet-5-5", "effort": "high"},
                                             "alpha", SID)
            )
            t_off = threading.Thread(target=run_off_cmd)
            t_sw.start()
            self.assertTrue(in_relaunch.wait(timeout=5.0))
            t_off.start()
            time.sleep(0.1)
            self.assertFalse(off_done.is_set(), "/input off must not commit while remote relaunch holds critical section")
            release_relaunch.set()
            t_sw.join(timeout=5.0)
            t_off.join(timeout=5.0)
            self.assertTrue(observed["remote_input_at_start"])
            self.assertTrue(observed["remote_input_at_end"])
            self.assertFalse(observed["off_done_while_in_relaunch"])
            self.assertFalse(g["remote_input"])

        # Replaced/missing binding refused with zero adapter calls
        with tempfile.TemporaryDirectory() as d:
            tmp = Path(d)
            calls = []
            gm, g, binding, sent = setup_remote_gm(tmp, lambda b, **kw: calls.append(kw) or {"stage": "submitted"})
            gm.bindings.pop("w1/alpha")
            gm._do_switch("w1/alpha", g, binding, {"model": "claude-sonnet-5-5", "effort": "high"}, "alpha", SID)
            self.assertEqual(calls, [])


class CleanupSignalDeferralAndStoredAttachmentsTests(unittest.TestCase):
    def test_cleanup_uses_realpath_only_and_never_deletes_separate_lexical_transcript_alias(self):
        with tempfile.TemporaryDirectory() as d:
            base = os.path.realpath(d)
            home = os.path.join(base, "home")
            root = os.path.join(base, "real_tmp", f"lark-bridge-tests-{os.getuid()}")
            os.makedirs(os.path.join(home, ".claude", "projects"))
            os.makedirs(root, mode=0o700)
            target = os.path.join(root, "demo")
            os.makedirs(target, mode=0o700)
            real_enc = re.sub(r"[^A-Za-z0-9]", "-", target)
            lex_fake = os.path.join(home, ".claude", "projects", "-tmp-lark-bridge-tests-alias-demo")
            real_logs = os.path.join(home, ".claude", "projects", real_enc)
            os.makedirs(real_logs)
            os.makedirs(lex_fake)
            with patch.object(ra, "test_root", lambda: root):
                res = ra.cleanup_test_dir(home, target)
            self.assertFalse(os.path.exists(target))
            self.assertFalse(os.path.exists(real_logs))
            self.assertTrue(os.path.exists(lex_fake))  # untouched

    def test_real_subprocess_sigterm_deferred_in_forget_projects_releases_lock_and_preserves_json(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(os.path.realpath(d))
            home = base / "home"
            home.mkdir()
            troot = base / f"lark-bridge-tests-{os.getuid()}"
            troot.mkdir(mode=0o700)
            gone = str(troot / "t-sig")
            kept = str(home / "real-proj")
            cfg = home / ".claude.json"
            cfg.write_text(json.dumps({"projects": {gone: {"ok": True}, kept: {"ok": True}}}, indent=2))
            os.chmod(cfg, 0o600)
            marker = base / "in_critical"

            script = f"""
import os, signal, sys, time
sys.path.insert(0, {str(ROUTER)!r})
import remote_agent as ra
ra.test_root = lambda: {str(troot)!r}
signal.signal(signal.SIGTERM, ra._handle_termination_signal)
orig_replace = os.replace
def slow_replace(src, dst):
    open({str(marker)!r}, "w").write("locked")
    time.sleep(0.5)
    return orig_replace(src, dst)
os.replace = slow_replace
ra.forget_projects({str(home)!r}, [{gone!r}, {kept!r}])
"""
            proc = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and not marker.exists():
                    time.sleep(0.02)
                self.assertTrue(marker.exists(), "child did not reach forget_projects critical section")
                os.kill(proc.pid, signal.SIGTERM)
                rc = proc.wait(timeout=5.0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()
            self.assertEqual(rc, 0)
            self.assertFalse((home / ".claude.json.lock").exists(), "lock must be released before exit")
            self.assertEqual([p.name for p in home.glob(".claude.json.lark-*")], [])
            parsed = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(list(parsed["projects"]), [kept])

    def test_real_subprocess_sigterm_in_server_request_reaps_child_and_cleans_incoming_dir(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(os.path.realpath(d)) / "home"
            home.mkdir()
            code = home / ra.SERVER_CODE
            code.mkdir(parents=True)
            child_pid_file = home / "child.pid"
            (code / "server_bridge.py").write_text(
                f"import os, sys, time\n"
                f"open({str(child_pid_file)!r}, 'w').write(str(os.getpid()))\n"
                f"time.sleep(60)\n",
                encoding="utf-8",
            )
            rid = "abcdef012345"
            payload_bytes = b"\x89PNGtestbytes"
            hello = {
                "op": "hello", "mode": "server_request", "rid": rid,
                "request": {"kind": "ask", "to": "n1/a"},
                "files": [{"name": "a.png", "size": len(payload_bytes),
                           "sha256": hashlib.sha256(payload_bytes).hexdigest(), "kind": "image"}],
            }
            stdin_blob = (json.dumps(hello) + "\n").encode("utf-8") + payload_bytes
            proc = subprocess.Popen(
                [sys.executable, str(ROUTER / "remote_agent.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            )
            try:
                proc.stdin.write(stdin_blob)
                proc.stdin.close()
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and not child_pid_file.exists():
                    time.sleep(0.02)
                self.assertTrue(child_pid_file.exists(), "server_bridge.py child did not start")
                child_pid = int(child_pid_file.read_text().strip())
                inc_dir = home / ".cache" / "lark-bridge" / "server" / "incoming" / rid
                self.assertTrue(inc_dir.is_dir())
                os.kill(proc.pid, signal.SIGTERM)
                t0 = time.monotonic()
                rc = proc.wait(timeout=5.0)
                self.assertLess(time.monotonic() - t0, 5.0)
                self.assertEqual(rc, 0)
                # Both incoming/<rid> AND child process must be gone
                self.assertFalse(inc_dir.exists(), "incoming/<rid> leaked after SIGTERM")
                with self.assertRaises(ProcessLookupError):
                    os.kill(child_pid, 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

        # Pre-existing incoming/<rid> directory must NOT be deleted on failure
        with tempfile.TemporaryDirectory() as d:
            home = Path(os.path.realpath(d)) / "home"
            code = home / ra.SERVER_CODE
            code.mkdir(parents=True)
            (code / "server_bridge.py").write_text("# stub\n")
            rid = "112233445566"
            existing = home / ".cache" / "lark-bridge" / "server" / "incoming" / rid
            existing.mkdir(parents=True)
            marker = existing / "keep.txt"
            marker.write_text("keep")
            res = ra.server_request(str(home), {"rid": rid, "request": {"kind": "ask"}, "files": [{"name": "a.png"}]},
                                    io.BytesIO(b""))
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "request_dir_exists")
            self.assertTrue(marker.exists())

    def test_real_subprocess_sigterm_and_sighup_during_stalled_attachment_stdin(self):
        # Verify stalled attachment stdin cancels cleanly on SIGTERM/SIGHUP at 0 bytes, partial body,
        # and between two attachments without launching server_bridge.py, while preserving prefetched bytes on success.
        cases = [
            ("zero_bytes", signal.SIGTERM, b"", 1),
            ("partial_body", signal.SIGHUP, b"PART5", 1),
            ("between_files", signal.SIGTERM, b"\x89PNGfile1!", 2),
        ]
        for label, sig, body_prefix, file_count in cases:
            with tempfile.TemporaryDirectory() as d:
                home = Path(os.path.realpath(d)) / "home"
                code = home / ra.SERVER_CODE
                code.mkdir(parents=True)
                ran_marker = home / "server_ran"
                (code / "server_bridge.py").write_text(
                    f"open({str(ran_marker)!r}, 'w').write('ran')\n", encoding="utf-8"
                )
                rid = "1234567890ab"
                other_rid = "fedcba098765"
                other_dir = home / ".cache" / "lark-bridge" / "server" / "incoming" / other_rid
                other_dir.mkdir(parents=True, mode=0o700)
                other_keep = other_dir / "keep.txt"
                other_keep.write_text("other")

                if file_count == 1:
                    full1 = b"\x89PNG" + b"A" * 96
                    files_spec = [{"name": "a.png", "size": len(full1),
                                   "sha256": hashlib.sha256(full1).hexdigest(), "kind": "image"}]
                else:
                    full1 = body_prefix
                    full2 = b"\x89PNG" + b"B" * 96
                    files_spec = [
                        {"name": "a.png", "size": len(full1), "sha256": hashlib.sha256(full1).hexdigest(), "kind": "image"},
                        {"name": "b.png", "size": len(full2), "sha256": hashlib.sha256(full2).hexdigest(), "kind": "image"},
                    ]
                hello = {"op": "hello", "mode": "server_request", "rid": rid,
                         "request": {"kind": "ask", "to": "n1/a"}, "files": files_spec}
                inc_dir = home / ".cache" / "lark-bridge" / "server" / "incoming" / rid
                proc = subprocess.Popen(
                    [sys.executable, str(ROUTER / "remote_agent.py")],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
                )
                try:
                    # Keep stdin OPEN after sending hello + prefix to simulate stalled peer
                    proc.stdin.write((json.dumps(hello) + "\n").encode("utf-8") + body_prefix)
                    proc.stdin.flush()
                    dl = time.monotonic() + 5.0
                    while time.monotonic() < dl and not inc_dir.exists():
                        time.sleep(0.02)
                    self.assertTrue(inc_dir.is_dir(), f"{label}: incoming/<rid> never created")
                    if file_count == 2:
                        dl2 = time.monotonic() + 5.0
                        while time.monotonic() < dl2 and not (inc_dir / "a.png").exists():
                            time.sleep(0.02)
                        self.assertTrue((inc_dir / "a.png").exists(), f"{label}: file 1 not written")
                    os.kill(proc.pid, sig)
                    t0 = time.monotonic()
                    rc = proc.wait(timeout=5.0)
                    self.assertLess(time.monotonic() - t0, 5.0, label)
                    self.assertEqual(rc, 0, label)
                    self.assertFalse(inc_dir.exists(), f"{label}: incoming/<rid> leaked")
                    self.assertTrue(other_keep.exists(), f"{label}: touched sibling request dir")
                    self.assertFalse(ran_marker.exists(), f"{label}: server_bridge.py must not launch")
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait(timeout=5.0)
                    for s in (proc.stdin, proc.stdout, proc.stderr):
                        if s:
                            try:
                                s.close()
                            except OSError:
                                pass

        # Deadline expiration on stalled os.pipe() returns stdin_timeout without hanging
        with tempfile.TemporaryDirectory() as d:
            home = Path(os.path.realpath(d))
            r_fd, w_fd = os.pipe()
            try:
                buf = os.fdopen(r_fd, "rb", buffering=8192)
                try:
                    full = b"\x89PNG" + b"Z" * 50
                    spec = {"name": "a.png", "size": len(full), "sha256": hashlib.sha256(full).hexdigest(), "kind": "image"}
                    t0 = time.monotonic()
                    res = ra.store_files(str(home), {"day": "20261129", "files": [spec]}, buf, timeout=0.2)
                    elapsed = time.monotonic() - t0
                finally:
                    buf.close()
            finally:
                os.close(w_fd)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "stdin_timeout")
            self.assertLess(elapsed, 2.0)

        # Positive multi-file burst written right behind hello line (prefetched into BufferedReader!) succeeds cleanly
        with tempfile.TemporaryDirectory() as d:
            home = Path(os.path.realpath(d)) / "home"
            code = home / ra.SERVER_CODE
            code.mkdir(parents=True)
            (code / "server_bridge.py").write_text(
                "import json, pathlib, sys\n"
                "p = json.loads(sys.stdin.read())\n"
                "sizes = [len(pathlib.Path(e['path']).read_bytes()) for e in p['files']]\n"
                "print(json.dumps({'ok': True, 'sizes': sizes}), flush=True)\n",
                encoding="utf-8",
            )
            rid = "aabbccddeeff"
            b1 = b"\x89PNGfirstfile"
            b2 = b"\x89PNGsecondfilepayload"
            hello = {
                "op": "hello", "mode": "server_request", "rid": rid,
                "request": {"kind": "ask", "to": "n1/a"},
                "files": [
                    {"name": "f1.png", "size": len(b1), "sha256": hashlib.sha256(b1).hexdigest(), "kind": "image"},
                    {"name": "f2.png", "size": len(b2), "sha256": hashlib.sha256(b2).hexdigest(), "kind": "image"},
                ],
            }
            proc = subprocess.Popen(
                [sys.executable, str(ROUTER / "remote_agent.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            )
            try:
                out_bytes, _ = proc.communicate(
                    (json.dumps(hello) + "\n").encode("utf-8") + b1 + b2, timeout=10.0
                )
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
            lines = [json.loads(l) for l in out_bytes.decode("utf-8").splitlines() if l.strip()]
            res_ev = next(x for x in lines if x.get("ev") == "result")
            self.assertTrue(res_ev["ok"], res_ev)
            self.assertEqual(res_ev["sizes"], [len(b1), len(b2)])
            self.assertFalse((home / ".cache" / "lark-bridge" / "server" / "incoming" / rid).exists())

    def test_real_subprocess_server_request_reaps_term_ignoring_grandchild_on_sigterm_and_normal_exit(self):
        # Case 1: SIGTERM when direct child exits immediately on TERM while same-PGID grandchild ignores TERM
        # and holds inherited pipes open -> grandchild MUST be killed via SIGKILL before incoming/<rid> is deleted.
        with tempfile.TemporaryDirectory() as d:
            home = Path(os.path.realpath(d)) / "home"
            code = home / ra.SERVER_CODE
            code.mkdir(parents=True)
            gc_pid_file = home / "gc.pid"
            (code / "server_bridge.py").write_text(
                f"import os, signal, subprocess, sys, time\n"
                f"gc = subprocess.Popen([sys.executable, '-c', "
                f"\"import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(gc_pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)\"])\n"
                f"signal.signal(signal.SIGTERM, lambda *a: os._exit(0))\n"
                f"time.sleep(60)\n",
                encoding="utf-8",
            )
            rid = "001122334455"
            payload = b"\x89PNGb1test"
            hello = {
                "op": "hello", "mode": "server_request", "rid": rid,
                "request": {"kind": "ask", "to": "n1/a"},
                "files": [{"name": "a.png", "size": len(payload),
                           "sha256": hashlib.sha256(payload).hexdigest(), "kind": "image"}],
            }
            inc_dir = home / ".cache" / "lark-bridge" / "server" / "incoming" / rid
            proc = subprocess.Popen(
                [sys.executable, str(ROUTER / "remote_agent.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            )
            gc_pid = None
            try:
                proc.stdin.write((json.dumps(hello) + "\n").encode("utf-8") + payload)
                proc.stdin.close()
                dl = time.monotonic() + 5.0
                while time.monotonic() < dl and not gc_pid_file.exists():
                    time.sleep(0.02)
                self.assertTrue(gc_pid_file.exists(), "grandchild did not start")
                gc_pid = int(gc_pid_file.read_text().strip())
                self.assertTrue(inc_dir.is_dir())
                os.kill(proc.pid, signal.SIGTERM)
                rc = proc.wait(timeout=8.0)
                self.assertEqual(rc, 0)
                self.assertFalse(inc_dir.exists())
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)
            finally:
                if gc_pid is not None:
                    try:
                        os.kill(gc_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)
                for s in (proc.stdout, proc.stderr):
                    if s:
                        s.close()

        # Case 2: Direct child prints result and exits 0 normally while same-PGID grandchild ignores TERM
        # and holds stdout pipe open -> result returned, grandchild reaped, incoming/<rid> cleaned up.
        with tempfile.TemporaryDirectory() as d:
            home = Path(os.path.realpath(d)) / "home"
            code = home / ra.SERVER_CODE
            code.mkdir(parents=True)
            gc_pid_file = home / "gc2.pid"
            (code / "server_bridge.py").write_text(
                f"import json, os, subprocess, sys, time\n"
                f"gc = subprocess.Popen([sys.executable, '-c', "
                f"\"import os, signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                f"open({str(gc_pid_file)!r}, 'w').write(str(os.getpid())); time.sleep(60)\"])\n"
                f"dl = time.monotonic() + 5.0\n"
                f"while time.monotonic() < dl and not os.path.exists({str(gc_pid_file)!r}): time.sleep(0.02)\n"
                f"print(json.dumps({{'ok': True, 'normal': 1}}), flush=True)\n",
                encoding="utf-8",
            )
            rid = "66778899aabb"
            payload = b"\x89PNGb1norm"
            hello = {
                "op": "hello", "mode": "server_request", "rid": rid,
                "request": {"kind": "ask", "to": "n1/a"},
                "files": [{"name": "a.png", "size": len(payload),
                           "sha256": hashlib.sha256(payload).hexdigest(), "kind": "image"}],
            }
            inc_dir = home / ".cache" / "lark-bridge" / "server" / "incoming" / rid
            proc = subprocess.Popen(
                [sys.executable, str(ROUTER / "remote_agent.py")],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env={"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin")},
            )
            gc_pid = None
            try:
                out_bytes, _ = proc.communicate((json.dumps(hello) + "\n").encode("utf-8") + payload, timeout=10.0)
                if gc_pid_file.exists():
                    gc_pid = int(gc_pid_file.read_text().strip())
                lines = [json.loads(l) for l in out_bytes.decode("utf-8").splitlines() if l.strip()]
                res_ev = next(x for x in lines if x.get("ev") == "result")
                self.assertTrue(res_ev["ok"], res_ev)
                self.assertEqual(res_ev["normal"], 1)
                self.assertFalse(inc_dir.exists())
                self.assertIsNotNone(gc_pid)
                with self.assertRaises(ProcessLookupError):
                    os.kill(gc_pid, 0)
            finally:
                if gc_pid is not None:
                    try:
                        os.kill(gc_pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

        # Case 3: Unconfirmed child PGID cleanup returns cleanup_failed and preserves incoming/<rid>
        with tempfile.TemporaryDirectory() as d:
            home = Path(os.path.realpath(d)) / "home"
            code = home / ra.SERVER_CODE
            code.mkdir(parents=True)
            (code / "server_bridge.py").write_text("# stub\n")
            rid = "ccddee001122"
            payload = b"\x89PNGkeep"
            hello = {
                "rid": rid, "request": {"kind": "ask", "to": "n1/a"},
                "files": [{"name": "a.png", "size": len(payload),
                           "sha256": hashlib.sha256(payload).hexdigest(), "kind": "image"}],
            }
            with patch.object(ra, "_run_cancellable_server_child", return_value=(None, "cleanup_failed", False)):
                res = ra.server_request(str(home), hello, io.BytesIO(payload))
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "cleanup_failed")
            self.assertTrue((home / ".cache" / "lark-bridge" / "server" / "incoming" / rid).is_dir())

    def test_server_request_cleans_exclusive_incoming_dir_on_popen_emfile_and_eagain(self):
        import errno as _errno
        for err_no, err_name in ((_errno.EMFILE, "EMFILE"), (_errno.EAGAIN, "EAGAIN")):
            with tempfile.TemporaryDirectory() as d:
                home = Path(os.path.realpath(d)) / "home"
                code = home / ra.SERVER_CODE
                code.mkdir(parents=True)
                (code / "server_bridge.py").write_text(
                    "import json; print(json.dumps({'ok': True, 'retried': 1}), flush=True)\n",
                    encoding="utf-8",
                )
                rid = "010203040506"
                sibling_rid = "998877665544"
                sibling_dir = home / ".cache" / "lark-bridge" / "server" / "incoming" / sibling_rid
                sibling_dir.mkdir(parents=True, mode=0o700)
                sibling_keep = sibling_dir / "keep.txt"
                sibling_keep.write_text("sibling")

                payload = b"\x89PNGprespawn"
                hello = {
                    "rid": rid, "request": {"kind": "ask", "to": "n1/a"},
                    "files": [{"name": "a.png", "size": len(payload),
                               "sha256": hashlib.sha256(payload).hexdigest(), "kind": "image"}],
                }
                inc_dir = home / ".cache" / "lark-bridge" / "server" / "incoming" / rid
                with patch.object(ra.subprocess, "Popen", side_effect=OSError(err_no, "spawn failed")):
                    res = ra.server_request(str(home), hello, io.BytesIO(payload))
                self.assertFalse(res["ok"], err_name)
                self.assertEqual(res["reason"], f"server_start_failed:{err_name}")
                # No child was created -> exclusively created incoming/<rid> MUST be cleaned up, sibling untouched!
                self.assertFalse(inc_dir.exists(), f"{err_name}: incoming/<rid> leaked after Popen failure")
                self.assertTrue(sibling_keep.exists(), f"{err_name}: sibling dir touched")

                # A retry with the same rid now succeeds cleanly instead of hitting request_dir_exists
                res_retry = ra.server_request(str(home), hello, io.BytesIO(payload))
                self.assertTrue(res_retry["ok"], res_retry)
                self.assertEqual(res_retry["retried"], 1)
                self.assertFalse(inc_dir.exists())

    def test_stored_attachments_rejects_day_parent_symlinks_outside_and_inside_inbox(self):
        with tempfile.TemporaryDirectory() as d:
            home = Path(os.path.realpath(d))
            png = b"\x89PNGabc"
            spec = {"name": "om_1-1.png", "size": len(png), "sha256": hashlib.sha256(png).hexdigest(), "kind": "image"}
            res = ra.store_files(str(home), {"day": "20261126", "files": [spec]}, io.BytesIO(png))
            self.assertTrue(res["ok"], res)
            entry = res["entries"][0]
            self.assertIsNone(ra.stored_attachments(str(home), [entry])[1])

            inbox = home / ra.INBOX_DIR
            # 1) Day symlink pointing to ANOTHER valid day inside inbox
            link_in = inbox / "20261127"
            link_in.symlink_to(inbox / "20261126")
            bad_in = dict(entry, path=str(link_in / "om_1-1.png"))
            self.assertEqual(ra.stored_attachments(str(home), [bad_in])[1], "bad_stored_file")

            # 2) Day symlink pointing OUTSIDE inbox
            ext = home / "ext_day"
            ext.mkdir(mode=0o700)
            ext_f = ext / "om_1-1.png"
            ext_f.write_bytes(png)
            os.chmod(ext_f, 0o600)
            link_out = inbox / "20261128"
            link_out.symlink_to(ext)
            bad_out = dict(entry, path=str(link_out / "om_1-1.png"))
            self.assertEqual(ra.stored_attachments(str(home), [bad_out])[1], "bad_stored_file")

            # 3) Non-private mode (0644) rejected
            os.chmod(entry["path"], 0o644)
            self.assertEqual(ra.stored_attachments(str(home), [entry])[1], "bad_stored_file")


class GeminiOwnershipGuardAndAutostartTests(unittest.TestCase):
    def test_gemini_rules_guard_across_both_writers_rejects_home_symlink_and_user_owned(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(os.path.realpath(d))
            home = base / "home"
            work = home / "frontdesk"
            home.mkdir(mode=0o755)
            work.mkdir(mode=0o700)

            # 1) WORKDIR == HOME rejected
            with self.assertRaises(sfx.RulesFileError) as cm:
                sfx.write_gemini_rules(str(home), "# rules\n", home=str(home), lock_dir=str(base))
            self.assertEqual(cm.exception.code, "unsafe_workdir")

            # 2) Missing GEMINI.md -> created 0600 with bridge marker
            out_path = sfx.write_gemini_rules(str(work), "# fresh rules\n", home=str(home), lock_dir=str(base))
            self.assertEqual(stat.S_IMODE(os.lstat(out_path).st_mode), 0o600)
            self.assertTrue(Path(out_path).read_text().startswith(sfx.GEMINI_BRIDGE_MARKER + "\n"))

            # 3) Bridge-managed update succeeds via both executor AND frontdesk_engine.AgyEngine.write_rules
            eng = fde.AgyEngine("agy", "gemini-4-neon", "xhigh", "SYS", workdir=work, router_dir=work / "r")
            with patch.dict(os.environ, {"HOME": str(home)}):
                eng.write_rules()
            self.assertTrue((work / "GEMINI.md").read_text().startswith(sfx.GEMINI_BRIDGE_MARKER + "\n"))

            # 4) Legacy bridge-generated prefix also allowed to upgrade cleanly
            (work / "GEMINI.md").write_text(sfx.GEMINI_LEGACY_PREFIX + "\n## 通道规则\nold\n", encoding="utf-8")
            sfx.write_gemini_rules(str(work), "# upgraded\n", home=str(home), lock_dir=str(base))

            # 5) Empty 0-byte GEMINI.md allowed
            (work / "GEMINI.md").write_text("", encoding="utf-8")
            sfx.write_gemini_rules(str(work), "# from empty\n", home=str(home), lock_dir=str(base))

            # 6) User-owned non-empty GEMINI.md triggers rules_file_conflict and stays untouched
            user_content = "# My personal Gemini project instructions\nDo not overwrite me.\n"
            (work / "GEMINI.md").write_text(user_content, encoding="utf-8")
            with self.assertRaises(sfx.RulesFileError) as cm_u:
                sfx.write_gemini_rules(str(work), "# bridge\n", home=str(home), lock_dir=str(base))
            self.assertEqual(cm_u.exception.code, "rules_file_conflict")
            self.assertEqual((work / "GEMINI.md").read_text(encoding="utf-8"), user_content)
            with patch.dict(os.environ, {"HOME": str(home)}):
                with self.assertRaises(sfx.RulesFileError):
                    eng.write_rules()
            self.assertEqual((work / "GEMINI.md").read_text(encoding="utf-8"), user_content)
            self.assertIn("rules_file_conflict", fde.PRE_LAUNCH_ERROR_CODES)

            # 7) Symlinked GEMINI.md refused without modifying target
            victim = base / "victim.md"
            victim.write_text("VICTIM", encoding="utf-8")
            (work / "GEMINI.md").unlink()
            (work / "GEMINI.md").symlink_to(victim)
            with self.assertRaises(sfx.RulesFileError) as cm_s:
                sfx.write_gemini_rules(str(work), "# bridge\n", home=str(home), lock_dir=str(base))
            self.assertEqual(cm_s.exception.code, "rules_file_unsafe")
            self.assertEqual(victim.read_text(encoding="utf-8"), "VICTIM")

    def test_autostart_non_destructive_default_force_flag_and_bootout_failure(self):
        with tempfile.TemporaryDirectory() as d:
            agents = Path(d) / "LaunchAgents"
            rdir = Path(d) / "router"
            agents.mkdir(mode=0o755)
            rdir.mkdir(mode=0o755)
            os.chmod(agents, 0o755)

            class FakeCtl:
                def __init__(self, loaded=(), fail_bootout=False):
                    self.loaded = set(loaded)
                    self.fail_bootout = fail_bootout
                    self.calls = []

                def __call__(self, *args):
                    self.calls.append(args)
                    if args[0] == "print":
                        lbl = args[1].rsplit("/", 1)[1]
                        if lbl in self.loaded:
                            return subprocess.CompletedProcess(args, 0, "x = {\n\tstate = running\n}\n", "")
                        return subprocess.CompletedProcess(args, 113, "", "not found")
                    if args[0] == "bootout":
                        if self.fail_bootout:
                            return subprocess.CompletedProcess(args, 5, "", "bootout denied")
                        self.loaded.discard(args[1].rsplit("/", 1)[1])
                        return subprocess.CompletedProcess(args, 0, "", "")
                    if args[0] == "bootstrap":
                        self.loaded.add(Path(args[2]).name[:-len(".plist")])
                        return subprocess.CompletedProcess(args, 0, "", "")
                    return subprocess.CompletedProcess(args, 0, "", "")

            with patch.object(autostart, "AGENTS", agents), patch.object(autostart, "HERE", rdir), \
                    patch.object(autostart, "herdr_cfg", return_value={"executable": "/x/herdr", "session": "lark"}), \
                    patch.dict(os.environ, {"BRIDGE_PYTHON": "/x/py"}):
                # Initial install loads both
                c1 = FakeCtl()
                with patch.object(autostart, "launchctl", c1):
                    autostart.install()
                # Change BOTH herdr and bridge plists on disk while both are loaded
                hp = agents / f"{autostart.HERDR_LABEL}.plist"
                bp = agents / f"{autostart.BRIDGE_LABEL}.plist"
                h_old = plistlib.loads(hp.read_bytes())
                h_old["ThrottleInterval"] = 99
                h_old_bytes = plistlib.dumps(h_old)
                hp.write_bytes(h_old_bytes)
                b_old = plistlib.loads(bp.read_bytes())
                b_old["ThrottleInterval"] = 99
                bp.write_bytes(plistlib.dumps(b_old))

                # Default install: herdr skipped non-destructively, bridge updated independently!
                c2 = FakeCtl(loaded=(autostart.HERDR_LABEL, autostart.BRIDGE_LABEL))
                with patch.object(autostart, "launchctl", c2):
                    res2 = autostart.install()
                self.assertTrue(res2[autostart.HERDR_LABEL]["skipped"])
                self.assertTrue(res2[autostart.HERDR_LABEL]["restart_required"])
                self.assertFalse(res2[autostart.HERDR_LABEL]["written"])
                self.assertEqual(res2[autostart.HERDR_LABEL]["reason"], "herdr_restart_required")
                self.assertEqual(hp.read_bytes(), h_old_bytes)
                self.assertFalse(res2[autostart.BRIDGE_LABEL]["skipped"])
                self.assertTrue(res2[autostart.BRIDGE_LABEL]["written"])
                self.assertEqual(plistlib.loads(bp.read_bytes())["ThrottleInterval"], 30)

                # Force restart with failing bootout: MUST NOT overwrite plist or bootstrap
                c3 = FakeCtl(loaded=(autostart.HERDR_LABEL, autostart.BRIDGE_LABEL), fail_bootout=True)
                with patch.object(autostart, "launchctl", c3):
                    res3 = autostart.install(force_restart_herdr=True)
                self.assertEqual(res3[autostart.HERDR_LABEL]["reason"], "bootout_failed")
                self.assertFalse(res3[autostart.HERDR_LABEL]["written"])
                self.assertFalse(res3[autostart.HERDR_LABEL]["bootstrap"])
                self.assertEqual(hp.read_bytes(), h_old_bytes)
                self.assertFalse(any(a[0] == "bootstrap" for a in c3.calls))

                # CLI --force-restart-herdr succeeds
                c4 = FakeCtl(loaded=(autostart.HERDR_LABEL, autostart.BRIDGE_LABEL))
                buf = io.StringIO()
                with patch.object(autostart, "launchctl", c4), patch("sys.stdout", buf):
                    rc = autostart.main(["install", "--force-restart-herdr"])
                self.assertEqual(rc, 0)
                parsed = json.loads(buf.getvalue())
                self.assertTrue(parsed[autostart.HERDR_LABEL]["written"])
                self.assertTrue(parsed[autostart.HERDR_LABEL]["bootstrap"])
                self.assertEqual(plistlib.loads(hp.read_bytes())["ThrottleInterval"], 30)
                # LaunchAgents directory mode must stay untouched (0755)
                self.assertEqual(stat.S_IMODE(os.lstat(agents).st_mode), 0o755)


if __name__ == "__main__":
    unittest.main()
