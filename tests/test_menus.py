"""Menus in session groups: answers in words, a clear reply when unclear, a confirmation when chosen, and folder trust
answered by the bridge itself for the sessions it opened (otherwise the user has to pick it by hand)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(HERE.parent / "router"))
sys.path.insert(0, str(HERE))

import common  # noqa: E402
import groups  # noqa: E402
import spawn_session  # noqa: E402
import test_layer2 as L2  # noqa: E402  (module import: its TestCase classes are not collected twice)

TRUST = """ Accessing workspace:

 /Volumes/t/proj

 Quick safety check: Is this a project you created or one you trust? (Like your own code, a well-known open source
 project, or work from your team). If not, take a moment to review what's in this folder first.

 Claude Code'll be able to read, edit, and execute files here.

 Security guide

 ❯ No, exit
   Yes, I trust this folder

 Enter to confirm · Esc to cancel
"""
PERMISSION = """earlier output
1. first point of the reply
2. second point
3. third point
──────────────────────────────
 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and don't ask again for this command
   3. No, and tell Claude what to do differently (esc)
"""
FRUIT = """──────────────────────────────
 ☐ 水果

你喜欢哪种水果？

❯ 1. 苹果
  2. 橙子
  3. 香蕉
"""

REAL_ASK = """────────────────────────────────────────────────────────────────────────
 ☐ 水果

喜欢哪种水果？

❯ 1. 苹果
     苹果
  2. 橙子
     橙子
  3. 香蕉
     香蕉
  4. Type something.
────────────────────────────────────────────────────────────────────────
  5. Chat about this

Enter to select · ↑/↓ to navigate · Esc to cancel
"""


class MenuWordsTests(unittest.TestCase):
    def test_real_ask_user_question_screen(self):  # screen captured from a real AskUserQuestion menu
        labels = groups.menu_labels(REAL_ASK)
        self.assertEqual(labels, ["苹果", "橙子", "香蕉", "Type something.", "Chat about this"])
        self.assertEqual([groups.menu_answer(t, labels) for t in ("选香蕉", "第二个", "2", "yes")], ["3", "2", "2", None])

    def test_labels(self):
        self.assertEqual(groups.menu_labels(TRUST), ["No, exit", "Yes, I trust this folder"])
        self.assertEqual(groups.menu_labels(PERMISSION), ["Yes", "Yes, and don't ask again for this command",
                                                          "No, and tell Claude what to do differently (esc)"])
        self.assertEqual(groups.menu_labels(FRUIT), ["苹果", "橙子", "香蕉"])
        self.assertEqual(groups.menu_labels("just a prompt\n❯ \n"), [])

    def test_answers_in_words(self):
        trust, perm, fruit = (groups.menu_labels(x) for x in (TRUST, PERMISSION, FRUIT))
        cases = [(trust, "选第二项yes", "2"), (trust, "第二个", "2"), (trust, "2 yes", "2"), (trust, "yes", "2"),
                 (trust, "Yes!", "2"), (trust, "信任", "2"), (trust, "好的", "2"), (trust, "no", "1"),
                 (trust, "选第一项yes", None), (trust, "第三个", None), (trust, "帮我看看这个文件", None),
                 (trust, "第2个问题我想再问问", None), (perm, "yes", "1"), (perm, "选择2", "2"), (perm, "no", "3"),
                 (fruit, "橙子", "2"), (fruit, "选香蕉", "3"), (fruit, "yes", None), (fruit, "1和2", None)]
        for labels, text, want in cases:
            self.assertEqual(groups.menu_answer(text, labels), want, text)

    def test_trust_dialog_is_recognised_for_its_own_folder_only(self):
        self.assertTrue(groups.trust_dialog_folder(TRUST, "/Volumes/t/proj"))
        self.assertFalse(groups.trust_dialog_folder(TRUST, "/Volumes/t"))
        self.assertFalse(groups.trust_dialog_folder(TRUST, "/Volumes/t/proj2"))
        self.assertFalse(groups.trust_dialog_folder(PERMISSION, "/Volumes/t/proj"))
        wrapped = TRUST.replace("/Volumes/t/proj", "/Volumes/t/a-very-long-\n folder/proj")
        self.assertTrue(groups.trust_dialog_folder(wrapped, "/Volumes/t/a-very-long-folder/proj"))


class _Group(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def texts(self):
        return [s["text"] for s in self.sent if s["chat"] == "oc_1"]

    def blocked(self, screen=TRUST):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = screen


class GroupMenuTests(_Group):
    def test_words_pick_the_option_and_say_so(self):
        self.blocked()
        self.gm.handle(L2.gev("选第二项yes"))
        self.assertEqual(self.adapter.keys, [["down", "enter"]])
        self.assertEqual(self.texts()[-1], "已选第 2 项「Yes, I trust this folder」。")
        self.assertEqual(self.adapter.prompts, [])

    def test_unclear_answer_is_said_not_a_silent_repost(self):
        self.blocked()
        self.gm.handle(L2.gev("选第一项yes"))
        self.assertEqual(self.adapter.keys, [])
        self.assertEqual(self.texts()[-1], "它停在选项上，没看懂要选哪一项，这条没有打进去。请回「@机器人 数字」："
                                           "1. No, exit  2. Yes, I trust this folder")
        self.assertFalse(any("⏸ 它在等你选" in t for t in self.texts()))

    def test_a_number_without_a_menu_is_an_ordinary_message(self):
        self.ready()
        self.gm.handle(L2.gev("2"))
        self.assertEqual(self.adapter.keys, [])
        self.assertEqual(self.adapter.prompts, ["2"])

    def test_not_bound_looks_again_before_saying_so(self):
        self.ready()
        self.gm.bindings.clear()  # e.g. the session just left the trust dialog and got its real id
        self.gm.handle(L2.gev("接着干"))
        self.assertEqual(self.adapter.prompts, ["接着干"])
        self.assertFalse(any("没有绑定" in t for t in self.texts()))


class AutoTrustTests(_Group):
    def setUp(self):
        _Group.setUp(self)
        self.spawned = Path(self.tmp.name) / "spawned.json"
        p = patch.object(groups, "SPAWNED", self.spawned)
        p.start()
        self.addCleanup(p.stop)

    def spawn(self, name="alpha", cwd="/Volumes/t/proj", age=10):
        spawn_session.remember_spawn(name, cwd, path=self.spawned, clock=lambda: self.now[0] - age)

    def test_bridge_opened_session_gets_its_folder_trusted_once(self):
        self.spawn()
        self.blocked()
        self.gm.tail()
        self.assertEqual(self.adapter.keys, [["down", "enter"]])
        self.assertTrue(self.texts()[-1].startswith("⚪ ✅ 这是按你的指令新开的会话，已替你选了「信任这个文件夹」"))
        self.assertFalse(any("⏸ 它在等你选" in t for t in self.texts()))
        self.gm.tail()
        self.assertEqual(len(self.adapter.keys), 1)

    def test_everything_else_is_left_to_the_user(self):
        cases = [dict(spawn=False), dict(cwd="/Volumes/t/other"), dict(age=groups.AUTO_TRUST_WINDOW + 1),
                 dict(screen=PERMISSION), dict(remote=True), dict(name="beta")]
        for case in cases:
            with self.subTest(**case):
                self.tearDown()
                self.setUp()
                if case.get("spawn", True):
                    self.spawn(name=case.get("name", "alpha"), cwd=case.get("cwd", "/Volumes/t/proj"),
                               age=case.get("age", 10))
                self.blocked(case.get("screen", TRUST))
                if case.get("remote"):
                    self.gm.groups["w1/alpha"]["remote"] = True
                self.gm.tail()
                self.assertEqual(self.adapter.keys, [])
                self.assertTrue(any("⏸ 它在等你选" in t for t in self.texts()))

    def test_spawn_records_the_folder(self):
        self.spawn(cwd="/Volumes/t/proj/../proj", age=0)
        rec = common.read_json(self.spawned, {})["alpha"]
        self.assertEqual(rec, {"cwd": "/Volumes/t/proj", "at": int(self.now[0])})


if __name__ == "__main__":
    unittest.main()
