"""Group message levels (levels.py): 🔴 action cards @ the owner, 🟢 result cards do not, ⚪ records are small and
merge; long forwarded text folds; a final reply that only repeats this turn's notify.py message is not posted."""
import io
import json
import re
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

import levels  # noqa: E402
import test_layer2 as L2  # noqa: E402  (module import: its TestCase classes are not collected twice)

OWNER = L2.OWNER


class FakeLark:
    def __init__(self, refuse=False):
        self.cards, self.patches, self.texts, self.refuse, self.n = [], [], [], refuse, 0

    def send(self, text, chat_id=None, mention=None, **kw):
        self.texts.append((text, mention))
        return ["om_t"]

    def send_card(self, card, chat_id=None):
        if self.refuse:
            return None, "230099 card error"
        self.n += 1
        self.cards.append(card)
        return f"om_c{self.n}", ""

    def patch_card(self, mid, card):
        self.patches.append((mid, card))
        return True, {}, ""


def body_text(card):
    """The card's own text (not the collapsed panel), grey font tags taken off."""
    return "\n".join(re.sub(r"</?font[^>]*>", "", el["content"]) for el in card["body"]["elements"]
                     if el["tag"] == "markdown")


class PosterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [1000.0]
        self.lark = FakeLark()
        self.p = levels.Poster(self.lark.send, self.lark.send_card, self.lark.patch_card, owner=OWNER,
                               root=self.tmp.name, clock=lambda: self.now[0])

    def test_action_is_red_and_mentions_the_owner_result_is_green_and_does_not(self):
        self.p.post("oc_1", levels.ACTION, "需要你：选一个方案", session="alpha")
        self.p.post("oc_1", levels.RESULT, "做完了", session="alpha", note="↪ 前台派来：整理清单", mention=OWNER)
        self.p.post("oc_1", levels.RESULT, "测试全过", session="alpha", mention="ou_c")
        red, green, green2 = self.lark.cards
        self.assertEqual((red["header"]["template"], red["header"]["title"]["content"]), ("red", "🔴 要你处理 · alpha"))
        self.assertIn(f"<at id={OWNER}></at>", body_text(red))
        self.assertEqual(green["header"]["template"], "green")
        self.assertNotIn("<at", body_text(green))  # the owner's own task: no @ for a result
        self.assertIn("↪ 前台派来：整理清单", body_text(green))
        self.assertIn("<at id=ou_c></at>", body_text(green2))  # a colleague asked: they are told
        self.assertTrue(all(c["config"]["update_multi"] for c in self.lark.cards))

    def test_records_merge_into_one_small_card(self):
        for t in ("🔄 切到 Opus", "✅ 已重开", "✅ 核实"):
            self.assertEqual(self.p.post("oc_1", levels.RECORD, t), ["om_c1"])
        self.assertEqual(len(self.lark.cards), 1)
        self.assertNotIn("header", self.lark.cards[0])
        self.assertEqual(body_text(self.lark.patches[-1][1]), "⚪ 🔄 切到 Opus\n⚪ ✅ 已重开\n⚪ ✅ 核实")
        self.p.reset("oc_1")  # someone said something in between
        self.assertEqual(self.p.post("oc_1", levels.RECORD, "下一条"), ["om_c2"])
        self.now[0] += levels.MERGE_WINDOW + 1
        self.assertEqual(self.p.post("oc_1", levels.RECORD, "过了五分钟"), ["om_c3"])
        self.p.post("oc_1", levels.RESULT, "结果")
        self.assertEqual(self.p.post("oc_1", levels.RECORD, "结果之后"), ["om_c5"])
        for i in range(levels.MERGE_MAX_LINES):
            self.p.post("oc_1", levels.RECORD, f"第 {i} 条")
        self.assertEqual(len(self.lark.cards), 6)  # the ninth line starts a new card

    def test_long_forwarded_text_folds(self):
        full = "用户原话：「整理音效」\n\n前台补充：" + "细节" * 500
        self.p.post("oc_1", levels.RECORD, "", summary="前台派活：「整理音效」", full=full)
        card = self.lark.cards[0]
        panel = [e for e in card["body"]["elements"] if e["tag"] == "collapsible_panel"][0]
        self.assertFalse(panel["expanded"])
        self.assertEqual(panel["elements"][0]["content"], full)
        self.assertEqual(body_text(card), "⚪ 前台派活：「整理音效」")
        self.p.post("oc_1", levels.RECORD, "下一条")  # never appended into a folded card
        self.assertEqual(len(self.lark.cards), 2)

    def test_refused_card_falls_back_to_text_with_the_same_prefix(self):
        lark = FakeLark(refuse=True)
        p = levels.Poster(lark.send, lark.send_card, lark.patch_card, owner=OWNER, root=self.tmp.name)
        p.post("oc_1", levels.ACTION, "需要你：看一下", session="alpha")
        p.post("oc_1", levels.RESULT, "好了", session="alpha")
        p.post("oc_1", levels.RECORD, "", summary="前台派活：x", full="全文")
        self.assertEqual(lark.texts, [("🔴【要你处理】\n需要你：看一下", OWNER), ("🟢【结果】\n好了", None),
                                      ("⚪ 前台派活：x\n\n全文", None)])

    def test_long_result_continues_as_text_and_plain_replies_stay_plain(self):
        self.p.post("oc_1", levels.RESULT, "长" * (levels.CARD_TEXT_LIMIT + 10))
        self.assertIn("（续下条）", body_text(self.lark.cards[0]))
        self.assertEqual(self.lark.texts, [("长" * 10, None)])
        self.p.post("oc_1", levels.REPLY, "状态：idle", mention=None)
        self.assertEqual(self.lark.texts[-1], ("状态：idle", None))

    def test_secrets_are_redacted_in_cards(self):
        self.p.post("oc_1", levels.RESULT, "key sk-abcdefghijklmnopqrstuv")
        self.assertNotIn("sk-abcdefghijklmnopqrstuv", json.dumps(self.lark.cards[0]))


class ConventionTests(unittest.TestCase):
    def test_needs_user(self):
        for t in ("需要你：选一个", "【sfx】\n需要你: 看一下", "**需要你：** 批准", "  需要你：x"):
            self.assertTrue(levels.needs_user(t), t)
        for t in ("我需要你看一下", "做完了。需要你：", "", "需要你帮我"):
            self.assertFalse(levels.needs_user(t), t)


class RepeatTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_notes_kept_by_time_and_level(self):
        levels.note_sent("oc_1", "进度一半", levels.RECORD, root=self.tmp.name, clock=lambda: 100)
        levels.note_sent("oc_1", "做完了", levels.RESULT, root=self.tmp.name, clock=lambda: 200)
        levels.note_sent("oc_1", "需要你：选", levels.ACTION, root=self.tmp.name, clock=lambda: 50)
        self.assertEqual(levels.notes_since("oc_1", 90, root=self.tmp.name), ["做完了"])  # progress never suppresses

    def test_repeats(self):
        a = "【project-d】\n执行指导已更新，链接 https://x/doc ，还剩两件待你定。"
        self.assertTrue(levels.repeats([a], "执行指导已更新，链接 https://x/doc ，还剩两件待你定。", judge_fn=lambda a, b: None))
        self.assertTrue(levels.repeats([a], "Guide updated: https://x/doc . Two questions left.", judge_fn=lambda a, b: True))
        self.assertFalse(levels.repeats([a], "Guide updated, plus a new number: 750 h.", judge_fn=lambda a, b: False))
        self.assertFalse(levels.repeats([a], "anything", judge_fn=lambda a, b: None))  # cannot tell: post it

        def boom(a, b):
            raise RuntimeError("judge down")
        self.assertFalse(levels.repeats([a], "anything", judge_fn=boom))
        self.assertFalse(levels.repeats([], "anything"))

    def test_judge_runs_a_small_model_without_tools(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd)

            class R:
                returncode, stdout = 0, out[0]
            return R()
        for answer, expect in (("DUPLICATE\n", True), ("NEW", False), ("maybe", None)):
            out = [answer]
            self.assertIs(levels.judge("A", "B", run=run), expect)
        cmd = calls[0]
        self.assertEqual(cmd[cmd.index("--model") + 1], "claude-haiku-5-5")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertIn("--no-session-persistence", cmd)
        self.assertIsNone(levels.judge("A" * levels.JUDGE_LIMIT, "B", run=run))


class GroupLevelTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready
    write = L2.GroupManagerTests.write

    def turn(self, prompt, reply, ts="2033-05-18T03:40:01.000Z"):
        self.write({"type": "user", "timestamp": ts, "message": {"content": prompt}, "turnOrigin": "human"},
                   {"type": "assistant", "timestamp": ts, "message": {"content": [{"type": "text", "text": reply}]}},
                   {"type": "system", "subtype": "turn_duration", "timestamp": ts})
        self.gm.tail()

    def group(self):
        return [s for s in self.sent if s["chat"] == "oc_1"]

    def test_reply_levels(self):
        self.ready()
        self.gm.handle(L2.gev("跑一下"))
        self.turn("跑一下", "跑完了，全过。")
        self.turn("下一步", "需要你：要不要删旧数据？回 1 删，2 不删。")
        res, act = self.group()[-2:]
        self.assertTrue(res["text"].startswith("🟢【结果】") and res["mention"] is None)  # no @ for a result
        self.assertTrue(act["text"].startswith("🔴【要你处理】") and act["mention"] == OWNER)

    def test_final_reply_that_repeats_this_turns_notify_is_not_posted(self):
        self.ready()
        self.gm.background = lambda fn: fn()
        verdict = [True]
        self.gm.repeats = lambda notes, reply: verdict[0] and notes == ["已下载 120 条，失败 3 条。"]
        t0 = 2_000_000_400.0  # 2033-05-18T03:40:00Z
        levels.note_sent("oc_1", "已下载 120 条，失败 3 条。", levels.RESULT, root=self.gm.poster.root,
                         clock=lambda: t0 + 1)
        self.turn("下载", "Downloaded 120, 3 failed.", ts="2033-05-18T03:40:00.000Z")
        self.assertFalse(any("Downloaded" in s["text"] for s in self.group()))
        verdict[0] = False
        levels.note_sent("oc_1", "已下载 120 条，失败 3 条。", levels.RESULT, root=self.gm.poster.root,
                         clock=lambda: t0 + 11)
        self.turn("再下", "Downloaded 120, 3 failed, and 40 more queued.", ts="2033-05-18T03:40:10.000Z")
        self.assertTrue(any("40 more" in s["text"] for s in self.group()))

    def test_progress_notes_and_older_notes_never_hide_a_reply(self):
        self.ready()
        self.gm.background = lambda fn: fn()
        self.gm.repeats = lambda notes, reply: True
        levels.note_sent("oc_1", "进度：一半", levels.RECORD, root=self.gm.poster.root, clock=lambda: 2_000_000_402)
        levels.note_sent("oc_1", "上一轮的结论", levels.RESULT, root=self.gm.poster.root, clock=lambda: 1_000)
        self.turn("下载", "全部下载完。", ts="2033-05-18T03:40:00.000Z")
        self.assertTrue(any("全部下载完" in s["text"] for s in self.group()))

    def test_menu_is_an_action(self):
        self.ready()
        self.adapter.status_value = "blocked"
        self.adapter.screen_text = "─────────\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
        self.gm.tail()
        menu = [s for s in self.group() if "⏸ 它在等你选" in s["text"]]
        self.assertEqual(len(menu), 1)
        self.assertTrue(menu[0]["text"].startswith("🔴【要你处理】") and menu[0]["mention"] == OWNER)

    def test_someone_speaking_starts_a_new_record_card(self):
        self.ready()
        lark = FakeLark()
        self.gm.poster = levels.Poster(lark.send, lark.send_card, lark.patch_card, owner=OWNER,
                                       root=self.gm.poster.root, clock=lambda: self.now[0])
        g = self.gm.groups["w1/alpha"]
        self.gm._post(g, "一", level=levels.RECORD)
        self.gm._post(g, "二", level=levels.RECORD)
        self.assertEqual((len(lark.cards), len(lark.patches)), (1, 1))
        self.gm.handle(L2.gev("/status", at_bot=False))
        self.gm._post(g, "三", level=levels.RECORD)
        self.assertEqual(len(lark.cards), 2)
        self.assertEqual(body_text(lark.cards[0]), "⚪ 一")


class NotifyTests(unittest.TestCase):
    def run_notify(self, *argv):
        import notify
        posted, noted = [], []

        class P:
            def __init__(self, *a, **k):
                pass

            def post(self, chat, level, text, session=""):
                posted.append((chat, level, text, session))
                return ["om_1"]
        caller = {"role": "session", "name": "alpha", "sessionId": "sid-alpha", "pid": 4242, "kind": "claude"}
        with patch.object(notify.identity, "calling_session", return_value=caller), \
                patch.object(notify, "target_group", lambda sender, info=None: "oc_9"), \
                patch.object(levels, "Poster", P), \
                patch.object(levels, "note_sent", lambda chat, text, level: noted.append((chat, level))), \
                patch.object(sys, "argv", ["notify.py", "--from", "alpha"] + list(argv)), \
                patch.object(notify, "_open_log", lambda p: io.StringIO()), \
                patch("sys.stdout", new_callable=io.StringIO), \
                self.assertRaises(SystemExit):
            notify.main()
        return posted, noted

    def test_notify_levels(self):
        self.assertEqual(self.run_notify("做完了")[0][0][1], levels.RESULT)
        self.assertEqual(self.run_notify("--progress", "一半了")[0][0][1], levels.RECORD)
        posted, noted = self.run_notify("需要你：批一下")
        self.assertEqual((posted[0][1], noted), (levels.ACTION, [("oc_9", levels.ACTION)]))



class SendCardRetryTests(unittest.TestCase):
    def test_token_rate_limit_is_waited_out_with_the_same_key(self):
        import common
        calls, waits = [], []

        def sender(item):
            calls.append(item["key"])
            if len(calls) < 3:
                return False, None, "failed to parse TAT response (HTTP 429): invalid character"
            return True, "om_ok", ""
        self.assertEqual(common.send_card({"elements": []}, chat_id="oc_1", sender=sender, sleep=waits.append),
                         ("om_ok", ""))
        self.assertEqual((len(set(calls)), len(calls), waits), (1, 3, [5, 10]))
        calls.clear()
        mid, err = common.send_card({"elements": []}, chat_id="oc_1", sleep=waits.append,
                                    sender=lambda item: (calls.append(1), (False, None, "card content invalid"))[1])
        self.assertEqual((mid, len(calls)), (None, 1))  # anything else is not retried


if __name__ == "__main__":
    unittest.main()
