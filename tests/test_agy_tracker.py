"""agy turns from transcript_full.jsonl. A failed tool step (GENERIC, status ERROR) once ended the turn: the group got a
red card saying only "file does not exist", then the real reply as a second card a few seconds later."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

import transcript  # noqa: E402


def step(i, type_, **kw):
    e = {"step_index": i, "source": "MODEL", "type": type_, "status": "DONE", "created_at": f"2026-01-01T00:00:{i:02d}Z"}
    e.update(kw)
    return e


def user(i, text):
    return dict(step(i, "USER_INPUT", content=f"<USER_REQUEST>\n{text}\n</USER_REQUEST>"), source="USER_EXPLICIT")


def run(entries):
    tr = transcript.tracker_for("agy")
    return tr, [t for t in (tr.feed(e) for e in entries) if t]


class AgyTrackerTests(unittest.TestCase):
    def test_a_failed_tool_step_does_not_end_the_turn(self):
        """The shape seen live: view_file on a missing path fails, the model reads the error and goes on."""
        tr, turns = run([
            user(1, "码本每层怎么约束的？"),
            step(2, "PLANNER_RESPONSE", content="", tool_calls=[{"name": "view_file"}, {"name": "view_file"}]),
            step(3, "GENERIC", content="Showing lines 1-100 of 338\n1: import torch"),
            step(4, "GENERIC", status="ERROR", error="file does not exist",
                 content="Encountered error in step execution: file does not exist"),
            step(5, "PLANNER_RESPONSE", content="", tool_calls=[{"name": "view_file"}]),
            step(6, "GENERIC", content="Showing lines 250-338 of 338"),
            step(7, "PLANNER_RESPONSE", content="当前 8 层码本采用串行残差 RVQ。"),
        ])
        self.assertEqual(len(turns), 1)
        self.assertFalse(turns[0].error)
        self.assertEqual(turns[0].reply, "当前 8 层码本采用串行残差 RVQ。")
        self.assertEqual(turns[0].prompt, "码本每层怎么约束的？")
        self.assertIsNone(tr.flush())

    def test_a_failed_model_response_still_ends_it_as_an_error(self):
        _, turns = run([user(1, "继续"), step(2, "PLANNER_RESPONSE", status="ERROR", error="RESOURCE_EXHAUSTED quota")])
        self.assertEqual(len(turns), 1)
        self.assertTrue(turns[0].error)
        self.assertIn("RESOURCE_EXHAUSTED", turns[0].reply)

    def test_stopping_after_a_tool_error_without_a_reply_says_so(self):
        tr, turns = run([user(1, "跑一下"), step(2, "PLANNER_RESPONSE", content="", tool_calls=[{"name": "run"}]),
                         step(3, "GENERIC", status="ERROR", error='permission check failed for command "touch x"')])
        self.assertEqual(turns, [])
        t = tr.flush()
        self.assertTrue(t.error)
        self.assertEqual(t.reply, '（这一轮没有文字回复，停下前最后一步出错：permission check failed for command "touch x"）')

    def test_text_before_the_tool_call_wins_over_the_tool_error(self):
        tr, _ = run([user(1, "看下"), step(2, "PLANNER_RESPONSE", content="先读配置。", tool_calls=[{"name": "view_file"}]),
                     step(3, "GENERIC", status="ERROR", error="file does not exist")])
        t = tr.flush()
        self.assertEqual((t.reply, t.error), ("先读配置。", False))

    def test_a_tool_error_the_model_went_on_from_is_not_reported_later(self):
        """Seen on a server: edit_file missed, the model fixed it and kept working; a later flush posted a red card
        with the old error although nothing was wrong."""
        tr, turns = run([user(1, "改一下"), step(2, "PLANNER_RESPONSE", content="", tool_calls=[{"name": "edit_file"}]),
                         step(3, "GENERIC", status="ERROR", error="edit_file: target content not found"),
                         step(4, "PLANNER_RESPONSE", content="", tool_calls=[{"name": "view_file"}]),
                         step(5, "GENERIC", content="Showing lines 1-40")])
        self.assertEqual(turns, [])
        t = tr.flush()
        self.assertEqual((t.reply, t.error), ("（这一轮没有文字回复）", False))

    def test_a_new_tool_error_after_that_is_still_reported(self):
        tr, _ = run([user(1, "改一下"), step(2, "PLANNER_RESPONSE", content="", tool_calls=[{"name": "edit_file"}]),
                     step(3, "GENERIC", status="ERROR", error="edit_file: target content not found"),
                     step(4, "PLANNER_RESPONSE", content="", tool_calls=[{"name": "run_command"}]),
                     step(5, "GENERIC", status="ERROR", error="cannot kill task: status DONE")])
        t = tr.flush()
        self.assertTrue(t.error)
        self.assertIn("cannot kill task", t.reply)
        self.assertNotIn("edit_file", t.reply)

    def test_a_successful_sibling_in_the_same_batch_does_not_hide_the_error(self):
        tr, _ = run([user(1, "看下"), step(2, "PLANNER_RESPONSE", content="", tool_calls=[{"name": "a"}, {"name": "b"}]),
                     step(3, "GENERIC", status="ERROR", error="file does not exist"),
                     step(4, "GENERIC", content="ok")])
        t = tr.flush()
        self.assertTrue(t.error)
        self.assertIn("file does not exist", t.reply)

    def test_the_tool_error_is_forgotten_with_the_turn(self):
        tr, turns = run([user(1, "一"), step(2, "GENERIC", status="ERROR", error="file does not exist"),
                         step(3, "PLANNER_RESPONSE", content="好了。"), user(4, "二")])
        self.assertEqual([t.reply for t in turns], ["好了。"])
        self.assertEqual(tr.flush().reply, "（这一轮没有文字回复）")


if __name__ == "__main__":
    unittest.main()
