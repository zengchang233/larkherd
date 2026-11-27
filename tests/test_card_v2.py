"""Every card the bridge sends is Lark card JSON 2.0 (headings, tables, code blocks and lists render; 1.0 showed
them as source). 2.0 refuses the 1.0-only parts (note, action, lark_md text, wide_screen_mode), so none may appear."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

import cards  # noqa: E402
import common  # noqa: E402
import frontdesk_engine as fde  # noqa: E402
import levels  # noqa: E402
import quota  # noqa: E402

V1_ONLY_TAGS = {"note", "action", "lark_md"}

MIXED = """# 一级标题
###### 六级标题
| 项目 | 状态 |
| --- | --- |
| 表格 | ✅ |

```python
print("| a | b |")
```

- 列表 `code`
    - 嵌套
1. 有序
> 引用"""


def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def every_card():
    yield "action", levels.card(levels.ACTION, "s", MIXED, note="小字", mention_ids=["ou_1"])
    yield "result", levels.card(levels.RESULT, "s", MIXED)
    yield "record", levels.card(levels.RECORD, "s", "⚪ 一\n⚪ 二", full=MIXED)
    yield "status", cards.build(session="s", title="t", goal="g", summary="**s**", status="完成", done=1, total=2,
                                doc_url="https://example.invalid/doc")
    yield "frontdesk", fde.reply_card("claude", "claude-opus-5-5", "xhigh", MIXED, note="当前前台")
    yield "quota", quota.card("**Claude**：已用 19%")


class ShapeTests(unittest.TestCase):
    def test_every_card_is_2_0_and_has_no_1_0_parts(self):
        for name, c in every_card():
            with self.subTest(name):
                self.assertEqual(c["schema"], "2.0")
                self.assertTrue(c["config"]["update_multi"])
                self.assertNotIn("elements", c)
                self.assertNotIn("wide_screen_mode", c["config"])
                self.assertTrue(c["body"]["elements"])
                tags = {n.get("tag") for n in walk(c)}
                self.assertFalse(tags & V1_ONLY_TAGS, tags & V1_ONLY_TAGS)
                json.dumps(c, ensure_ascii=False)

    def test_the_markdown_is_passed_through_untouched(self):
        for name, c in every_card():
            if name in ("status", "quota"):
                continue
            with self.subTest(name):
                self.assertIn(MIXED, common.card_text(c))

    def test_headers_keep_title_and_color(self):
        c = levels.card(levels.ACTION, "lark-x", "hi")
        self.assertEqual((c["header"]["title"]["content"], c["header"]["template"]), ("🔴 要你处理 · lark-x", "red"))
        self.assertNotIn("header", levels.card(levels.RECORD, "lark-x", "⚪ hi"))
        s = cards.build(session="a", title="b", goal="", summary="", status="等你拍板", done=0, total=0)
        self.assertEqual((s["header"]["title"]["content"], s["header"]["template"]), ("a · b", "orange"))


class PartsTests(unittest.TestCase):
    def test_mention_goes_in_front_of_the_body(self):
        c = levels.card(levels.ACTION, "s", "需要你：看一下", mention_ids=["ou_1", ""])
        md = [e for e in c["body"]["elements"] if e["tag"] == "markdown"]
        self.assertEqual(md[-1]["content"], "<at id=ou_1></at> 需要你：看一下")

    def test_note_is_a_small_grey_line(self):
        n = common.card_note("一\n\n**二**")
        self.assertEqual(n, {"tag": "markdown", "text_size": "notation",
                             "content": "<font color='grey'>一</font>\n\n<font color='grey'>**二**</font>"})
        p = common.card_note("a * b <x>", markdown=False)
        self.assertEqual(p["tag"], "div")
        self.assertEqual(p["text"], {"tag": "plain_text", "content": "a * b <x>", "text_size": "notation",
                                     "text_color": "grey"})

    def test_record_lines_and_folded_full_text(self):
        c = levels.card(levels.RECORD, "s", "⚪ 一\n⚪ 二", full="全文")
        first, panel = c["body"]["elements"]
        self.assertEqual(first["content"], "<font color='grey'>⚪ 一</font>\n<font color='grey'>⚪ 二</font>")
        self.assertEqual(panel["tag"], "collapsible_panel")
        self.assertFalse(panel["expanded"])
        self.assertEqual(panel["header"]["title"], {"tag": "plain_text", "content": "展开全文"})
        self.assertEqual(panel["elements"], [{"tag": "markdown", "content": "全文"}])

    def test_button_opens_the_url(self):
        s = cards.build(session="a", title="b", goal="", summary="", status="进行中", done=0, total=0,
                        doc_url="https://example.invalid/d")
        btn = [e for e in s["body"]["elements"] if e["tag"] == "button"][0]
        self.assertEqual(btn["behaviors"], [{"type": "open_url", "default_url": "https://example.invalid/d"}])
        self.assertEqual(btn["text"], {"tag": "plain_text", "content": "打开工作文档"})
        self.assertEqual(s["body"]["elements"][-1]["tag"], "div")  # the grey footer line
        self.assertFalse([e for e in cards.build(session="a", title="b", goal="", summary="", status="完成", done=0,
                                                 total=0)["body"]["elements"] if e["tag"] == "button"])

    def test_card_text_reads_both_versions(self):
        old = {"elements": [{"tag": "markdown", "content": "a"},
                            {"tag": "note", "elements": [{"tag": "lark_md", "content": "b"}]}]}
        self.assertEqual(common.card_text(old), "a\nb")
        new = levels.card(levels.RECORD, "s", "⚪ 一", full="全文")
        self.assertEqual(common.card_text(new), "<font color='grey'>⚪ 一</font>\n全文")


class TableSplitTests(unittest.TestCase):
    @staticmethod
    def table(i):
        return f"| t{i} | b |\n| --- | --- |\n| 1 | 2 |"

    def test_up_to_four_tables_stay_in_one_element(self):
        text = "\n\n".join(self.table(i) for i in range(4))
        self.assertEqual(common.card_markdown(text), [{"tag": "markdown", "content": text}])

    def test_a_fifth_table_starts_a_new_element(self):
        text = "前言\n\n" + "\n\n".join(self.table(i) for i in range(9))
        parts = common.card_markdown(text, prefix="@ ")
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[0]["content"].startswith("@ 前言"))
        self.assertTrue(parts[1]["content"].startswith("| t4 |"))
        self.assertTrue(parts[2]["content"].startswith("| t8 |"))
        self.assertEqual("\n\n".join(p["content"] for p in parts), "@ " + text)

    def test_tables_inside_code_fences_do_not_count(self):
        fenced = "```\n" + "\n\n".join(self.table(i) for i in range(6)) + "\n```"
        text = fenced + "\n\n" + "\n\n".join(self.table(i) for i in range(4))
        self.assertEqual(len(common.card_markdown(text)), 1)

    def test_long_cards_split_the_same_way(self):
        body = "\n\n".join(self.table(i) for i in range(5))
        c = levels.card(levels.RESULT, "s", body)
        self.assertEqual([e["tag"] for e in c["body"]["elements"]], ["markdown", "markdown"])
        f = fde.reply_card("agy", "m", "e", body)
        self.assertEqual([e["tag"] for e in f["body"]["elements"]], ["markdown", "markdown", "div"])

    def test_empty_text(self):
        self.assertEqual(common.card_markdown(""), [{"tag": "markdown", "content": ""}])

    def test_tables_without_outer_pipes_and_what_is_not_a_table(self):
        lines = "a | b\n--- | ---\n1 | 2\n\n标题\n---\n| 只有一行 |\n\n| s |\n|:---:|".split("\n")
        self.assertEqual(common.md_tables(lines), [(0, 2), (8, 9)])

    def test_past_five_tables_a_card_shows_them_as_code(self):
        """Lark refuses a card with a sixth table (230099 / 11310); the rest become code blocks, across panels too."""
        body = "\n\n".join(self.table(i) for i in range(7))
        c = levels.card(levels.RECORD, "s", "⚪ 派活", full=body)
        panel = c["body"]["elements"][-1]
        text = "\n\n".join(e["content"] for e in panel["elements"])
        self.assertEqual(len(common.md_tables(text.split("\n"))), 5)
        self.assertIn("```\n| t5 | b |\n| --- | --- |\n| 1 | 2 |\n```", text)
        self.assertIn("```\n| t6 | b |", text)
        self.assertEqual(text.replace("```\n", "").replace("\n```", ""), body)
        r = levels.card(levels.RESULT, "s", "\n\n".join(self.table(i) for i in range(3)))
        self.assertNotIn("```", common.card_text(r))


if __name__ == "__main__":
    unittest.main()
