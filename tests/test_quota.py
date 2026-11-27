"""quota.py: weekly quota of claude / codex / agy from their own non-model commands (shapes recorded from real output)."""
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py
import quota  # noqa: E402

CLAUDE_OUT = {"type": "result", "subtype": "success", "num_turns": 0, "total_cost_usd": 0, "result": (
    "You are currently using your subscription to power your Claude Code usage\n\n"
    "Current session: 4% used · resets Nov 26 at 7:29pm (Region/City)\n"
    "Current week (all models): 18% used · resets Dec 2 at 5:59am (Region/City)\n"
    "Current week (Model-x): 0% used · resets Dec 2 at 6am (Region/City)\n\nWhat's contributing to your usage?\n"
    "  90%  Start fresh when you switch tasks\n")}
AGY_OUT = ("Gemini Models\tWeekly Limit Remaining\t99%\t2026-12-01T07:14:49Z\n"
           "Gemini Models\tFive Hour Limit Remaining\t98%\t2026-11-26T08:00:37Z\n"
           "Claude and GPT models\tWeekly Limit Remaining\t100%\t1970-01-01T00:00:00Z\n")
CODEX_RPC = {"ordinaryUsageAllowed": False, "rateLimits": {
    "primary": {"usedPercent": 100, "windowDurationMins": 10080, "resetsAt": 1795740310}, "secondary": None,
    "credits": {"hasCredits": True, "unlimited": False, "balance": "44025.99"}, "planType": "pro"},
    "rateLimitResetCredits": {"availableCount": 3}}


def ran(stdout, rc=0):
    return lambda cmd, **kw: subprocess.CompletedProcess(cmd, rc, stdout, "")


class Claude(unittest.TestCase):
    def test_lines_parsed_and_the_command_is_local(self):
        calls = []

        def run(cmd, **kw):
            calls.append((cmd, kw))
            return subprocess.CompletedProcess(cmd, 0, json.dumps(CLAUDE_OUT), "")
        r = quota.claude(run=run, binary="claude")
        self.assertTrue(r["ok"])
        self.assertEqual([x["label"] for x in r["rows"]], ["当前 5 小时", "本周（全部模型）", "本周（Model-x）"])
        self.assertEqual((r["rows"][1]["used"], r["rows"][1]["reset"]), (18.0, "Dec 2 at 5:59am"))
        cmd = calls[0][0]
        self.assertEqual(cmd[:3], ["claude", "-p", "/usage"])
        self.assertIn("--no-session-persistence", cmd)

    def test_refused_if_it_ever_costs_a_model_turn(self):
        out = dict(CLAUDE_OUT, num_turns=1, total_cost_usd=0.01)
        r = quota.claude(run=ran(json.dumps(out)), binary="claude")
        self.assertFalse(r["ok"])
        self.assertIn("调用了模型", r["why"])


class Agy(unittest.TestCase):
    def test_tab_records_and_unstarted_windows(self):
        rows = quota.parse_agy(AGY_OUT)
        self.assertEqual([(r["group"], r["label"], r["left"], r["started"]) for r in rows],
                         [("Gemini 模型", "本周", 99.0, True), ("Gemini 模型", "5 小时", 98.0, True),
                          ("Claude 和 GPT 模型（agy 里的）", "本周", 100.0, False)])
        self.assertEqual(quota.agy(run=ran("junk\n"), binary="agy")["ok"], False)


class Codex(unittest.TestCase):
    def test_from_the_app_server(self):
        orig = quota.codex_from_rpc
        quota.codex_from_rpc = lambda popen=None: CODEX_RPC
        try:
            r = quota.codex()
        finally:
            quota.codex_from_rpc = orig
        self.assertEqual(r["rows"][0]["label"], "本周")
        self.assertEqual((r["rows"][0]["used"], r["credits"], r["resets"], r["limited"]), (100.0, "44025.99", 3, True))

    def test_falls_back_to_its_last_session_log(self):
        root = Path(tempfile.mkdtemp())
        f = root / "2026" / "11" / "25" / "rollout-x.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text("\n".join(json.dumps(x) for x in [
            {"timestamp": "2026-11-25T16:00:00Z", "payload": {"type": "message"}},
            {"timestamp": "2026-11-25T16:25:14Z", "payload": {"type": "token_count", "rate_limits": {
                "primary": {"used_percent": 42.0, "window_minutes": 300, "resets_at": 1795700000},
                "secondary": {"used_percent": 7.0, "window_minutes": 10080, "resets_at": 1795740310},
                "credits": None, "plan_type": "pro"}}}]) + "\n")
        orig = quota.codex_from_rpc
        quota.codex_from_rpc = lambda popen=None: None
        try:
            r = quota.codex(log_root=root)
        finally:
            quota.codex_from_rpc = orig
        self.assertEqual([(x["label"], x["used"]) for x in r["rows"]], [("5 小时", 42.0), ("本周", 7.0)])
        self.assertEqual(r["stale"], "2026-11-25 16:25 UTC")


class Text(unittest.TestCase):
    def test_one_failure_never_hides_the_others(self):
        res = quota.collect({"claude": lambda: {"ok": True, "rows": quota.parse_claude(CLAUDE_OUT["result"])},
                             "codex": lambda: (_ for _ in ()).throw(subprocess.TimeoutExpired("codex", 1)),
                             "agy": lambda: {"ok": True, "rows": quota.parse_agy(AGY_OUT)}})
        t = quota.text(res)
        self.assertIn("本周（全部模型）：已用 18%，剩 82% · 重置 Dec 2 at 5:59am", t)
        self.assertIn("**Codex**\n- 查不到：超时", t)
        self.assertIn("Gemini 模型 本周：剩 99%", t)
        self.assertIn("（还没开始计时）", t)
        self.assertIn("不消耗模型额度", t)
        self.assertEqual(quota.card(t)["header"]["template"], "purple")


def lazy_lines(md: str) -> list:
    """Lines Markdown would fold into the list item above them (a non-blank, non-list line right after a "- " item,
    outside code fences): what ran the three quota blocks together on card JSON 2.0."""
    out, fence, prev_item = [], False, False
    for line in md.split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            fence = not fence
            prev_item = False
            continue
        if fence:
            continue
        item = bool(re.match(r"^\s*(?:[-*+]|\d+[.)])\s", line))
        if prev_item and line.strip() and not item and not line.startswith((" ", "\t")):
            out.append(line)
        prev_item = item
    return out


class Layout(unittest.TestCase):
    def res(self):
        return {"claude": {"ok": True, "rows": quota.parse_claude(CLAUDE_OUT["result"])},
                "codex": {"ok": True, "plan": "Pro", "rows": [{"label": "5 小时", "used": 42.0, "reset": "14:00"}],
                          "credits": 3, "resets": 1},
                "agy": {"ok": True, "rows": quota.parse_agy(AGY_OUT)}}

    def test_three_blocks_no_line_folded_into_a_list_item(self):
        t = quota.text(self.res(), now=0)
        self.assertEqual(lazy_lines(t), [])
        self.assertIn("\n\n**Codex**（Pro）\n- 5 小时", t)
        self.assertIn("\n\n**Gemini（agy）**\n- ", t)
        self.assertEqual(lazy_lines("- a\n**B**\n- c"), ["**B**"])  # the old layout, caught

    def test_the_small_print_goes_grey_and_the_prefix_stands_alone(self):
        t = quota.text(self.res(), now=0, prefix="补收：你 10:23 发的这条。")
        self.assertTrue(t.startswith("补收：你 10:23 发的这条。\n\n**Claude**\n- "))
        c = quota.card(t)
        els = c["body"]["elements"]
        self.assertEqual([e["tag"] for e in els], ["markdown", "div"])
        self.assertTrue(els[-1]["text"]["content"].startswith("查询时间 "))
        self.assertEqual(els[-1]["text"]["text_color"], "grey")
        self.assertNotIn("查询时间", els[0]["content"])
        self.assertEqual(quota.card("别的内容")["body"]["elements"], [{"tag": "markdown", "content": "别的内容"}])

if __name__ == "__main__":
    unittest.main()
