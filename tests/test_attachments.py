"""Pictures sent in Lark: downloaded, then handed to the front desk (private chat) or a session (groups)."""
import json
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

import attachments  # noqa: E402
import rules  # noqa: E402
import test_layer2 as L2  # noqa: E402  (module import: its TestCase classes are not collected twice)

IMAGE = {"image_key": "img_v3_abc"}
POST = {"title": "看这里", "content": [[{"tag": "text", "text": "就是这个概览"}],
                                     [{"tag": "img", "image_key": "img_1"}, {"tag": "img", "image_key": "img_2"}]]}
POST_ZH = {"zh_cn": POST}


def fake_api(msg_type, content, ok=True):
    def api(method, path, params=None, data=None, timeout=90):
        return ok, {"items": [{"msg_type": msg_type, "body": {"content": json.dumps(content)}}]}, "" if ok else "boom"
    return api


class ParseTests(unittest.TestCase):
    def test_image_keys(self):
        self.assertEqual(attachments.image_keys("image", IMAGE), ["img_v3_abc"])
        self.assertEqual(attachments.image_keys("post", POST), ["img_1", "img_2"])
        self.assertEqual(attachments.image_keys("post", POST_ZH), ["img_1", "img_2"])
        self.assertEqual(attachments.image_keys("text", {"text": "hi"}), [])
        self.assertEqual(attachments.post_text(POST_ZH), "看这里\n就是这个概览")


class DownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.inbox = patch.object(attachments, "INBOX", Path(self.tmp.name) / "inbox")
        self.inbox.start()
        self.calls = []

    def tearDown(self):
        self.inbox.stop()
        self.tmp.cleanup()

    def run_cli(self, args):
        self.calls.append(args)
        out = args[args.index("--output") + 1]
        p = Path(self.tmp.name) / (out + ".png")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"\x89PNGfake")
        return {"ok": True, "data": {"saved_path": str(p)}}

    def test_each_picture_of_a_post_is_downloaded_as_an_image(self):
        paths = attachments.images_of("om_9", api=fake_api("post", POST), run=self.run_cli)
        self.assertEqual(len(paths), 2)
        inbox_real = attachments.INBOX.resolve()
        self.assertTrue(all(inbox_real in Path(p).resolve().parents and "om_9-" in p and Path(p).is_file() for p in paths))
        for args, key in zip(self.calls, ("img_1", "img_2")):
            self.assertEqual(args[args.index("--file-key") + 1], key)
            self.assertEqual(args[args.index("--type") + 1], "image")
            self.assertEqual(args[args.index("--message-id") + 1], "om_9")
            self.assertFalse(args[args.index("--output") + 1].startswith("/"))  # lark-cli wants a relative path

    def test_text_post_downloads_nothing_and_fetch_errors_raise(self):
        self.assertEqual(attachments.images_of("om_9", api=fake_api("post", {"content": [[{"tag": "text",
                                                                                           "text": "x"}]]}),
                                               run=self.run_cli), [])
        self.assertEqual(self.calls, [])
        with self.assertRaises(RuntimeError):
            attachments.images_of("om_9", api=fake_api("image", IMAGE, ok=False), run=self.run_cli)

    def test_old_days_are_cleaned_up(self):
        old = attachments.INBOX / "20200101"
        old.mkdir(parents=True)
        attachments.cleanup(now=old.stat().st_mtime + 8 * 86400)
        self.assertFalse(old.exists())


class FakeTimer:
    made = []

    def __init__(self, wait, fn):
        self.wait, self.fn, self.cancelled, self.daemon = wait, fn, False, False
        FakeTimer.made.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True

    def fire(self):
        if not self.cancelled:
            self.fn()


class DmImagesTests(unittest.TestCase):
    def setUp(self):
        FakeTimer.made = []
        self.sent, self.queued, self.fail = [], [], False

        def images(mid):
            if self.fail:
                raise RuntimeError("no network")
            return [f"/inbox/{mid}-1.jpg"]
        self.post_files = {}
        self.dm = attachments.DmImages(images, lambda text, mid, prefix="": self.queued.append((text, mid, prefix)),
                                       self.sent.append, log=lambda m: None, timer=FakeTimer,
                                       post_files=lambda mid: self.post_files.get(mid, ([], [])))

    def test_picture_rides_with_the_next_text(self):
        self.dm.on_image("om_img")
        self.assertTrue(self.sent[-1].startswith("📎 收到图片"))
        self.assertEqual(self.queued, [])
        text = self.dm.with_pending("就是这个概览这里，需要更新！")
        self.assertTrue(text.startswith("就是这个概览这里，需要更新！\n\n【用户随这条消息发了 1 张图片"))
        self.assertIn("/inbox/om_img-1.jpg", text)
        self.assertTrue(FakeTimer.made[0].cancelled)
        FakeTimer.made[0].fire()
        self.assertEqual(self.queued, [])
        self.assertEqual(self.dm.with_pending("下一条"), "下一条")

    def test_two_pictures_then_text_and_picture_alone_after_the_wait(self):
        self.dm.on_image("om_a")
        self.dm.on_image("om_b")
        self.assertIn("2 张", self.sent[-1])
        self.assertTrue(FakeTimer.made[0].cancelled)
        FakeTimer.made[1].fire()
        self.assertEqual(len(self.queued), 1)
        text, mid, _ = self.queued[0]
        self.assertIn("om_a-1.jpg", text)
        self.assertIn("om_b-1.jpg", text)
        self.assertEqual(mid, "om_b")
        self.assertEqual(self.dm.with_pending("后来的话"), "后来的话")

    def test_failed_download_is_said_out_loud_and_nothing_waits(self):
        self.fail = True
        self.dm.on_image("om_img", prefix="补收：")
        self.assertTrue(self.sent[-1].startswith("补收：图片没下载下来"))
        self.assertIn("没有交给前台", self.sent[-1])
        self.assertEqual(FakeTimer.made, [])

    def test_post_brings_its_own_pictures(self):
        text = self.dm.post("om_post", "看这张")
        self.assertIn("/inbox/om_post-1.jpg", text)
        self.fail = True
        self.assertEqual(self.dm.post("om_post2", "纯文字"), "纯文字")
        self.assertIn("只把文字交给了前台", self.sent[-1])

    def test_files_inside_a_post_go_with_its_text(self):
        # Newer Lark clients put a file sent with text into the post's "files" list
        ref = {"kind": "file", "message_id": "om_p", "file_key": "file_k", "index": 1, "name": "note.pdf",
               "ref": "lark-file:om_p:1"}
        self.post_files["om_p"] = ([ref], [{"index": 2, "name": "setup.exe", "code": "file_refused:blocked"}])
        text = self.dm.post("om_p", "这个文件里写了什么")
        self.assertIn("lark-file:om_p:1", text)
        self.assertIn("/inbox/om_p-1.jpg", text)
        self.assertTrue(any("📎 收到文件「note.pdf」" in m for m in self.sent))
        self.assertTrue(any("setup.exe" in m and "没有交给前台" in m for m in self.sent))


class PostFileRefTests(unittest.TestCase):
    def item(self, files, sender="ou_me", mtype="post"):
        body = {"title": "", "content": [[{"tag": "text", "text": "hi"}]], "files": files}
        return {"msg_type": mtype, "body": {"content": json.dumps(body)},
                "sender": {"id": sender, "sender_type": "user"}}

    def test_reads_the_files_list_and_refuses_folders_and_programs(self):
        it = self.item([{"file_key": "k1", "file_name": "a.pdf", "is_folder": False},
                        {"file_key": "k2", "file_name": "dir", "is_folder": True},
                        {"file_key": "k3", "file_name": "x.exe", "is_folder": False}])
        refs, refused = attachments.post_file_refs("om_1", item=it)
        self.assertEqual([(r["index"], r["name"], r["ref"]) for r in refs], [(1, "a.pdf", "lark-file:om_1:1")])
        self.assertEqual([r["code"] for r in refused], ["file_refused:folder", "file_refused:blocked"])
        self.assertEqual(attachments.post_file_refs("om_1", item=self.item([], mtype="text")), ([], []))
        self.assertEqual(attachments.post_file_refs("om_1", owner="ou_other", item=it)[1][0]["code"], "not_from_user")

    def test_indexed_refs_resolve_to_the_post_file(self):
        it = self.item([{"file_key": "k1", "file_name": "a.pdf", "is_folder": False}])
        api = lambda method, path: (True, {"items": [it]}, None)
        self.assertTrue(attachments.is_ref("lark-file:om_1:1"))
        self.assertEqual(attachments.resolve_ref("lark-file:om_1:1", api, owner="ou_me")["file_key"], "k1")
        with self.assertRaises(attachments.Refused):
            attachments.resolve_ref("lark-file:om_1:2", api, owner="ou_me")


class RuleTests(unittest.TestCase):
    def test_only_the_owners_pictures_count(self):
        d = lambda ev: rules.decide(ev, owner=L2.OWNER, bot_open_id=L2.BOT, bot_name="macbot", humans_in_group=2)
        self.assertEqual(d(L2.gev("", at_bot=False, mtype="image")).kind, "image")
        self.assertEqual(d(L2.gev("", sender="ou_c", at_bot=False, mtype="image")).kind, "ignore")
        self.assertEqual(d(L2.gev("", sender="ou_b2", stype="bot", mtype="image")).kind, "ignore")


class PlaceholderTests(unittest.TestCase):
    def d(self, text, **kw):
        ev = L2.gev(text, mtype="post", **kw)
        return rules.decide(ev, owner=L2.OWNER, bot_open_id=L2.BOT, bot_name="macbot", humans_in_group=1)

    def test_picture_placeholder_never_reaches_the_input_box(self):
        d = self.d("![Image](img_v3_0217o_67e445bb-612f-4475-a586-6276433f90hu)\n看一下这个说的是啥意思")
        self.assertEqual((d.kind, d.text), ("task", "看一下这个说的是啥意思"))
        self.assertEqual(self.d("![Image](img_v3_abc)").kind, "image")
        self.assertEqual(self.d("![Image](img_v3_abc)", sender="ou_c").kind, "ignore")
        self.assertEqual(rules.strip_image_placeholders("前面 ![Image](img_1) 中间 [Image](img_2) 后面"), "前面 中间 后面")
        self.assertEqual(rules.strip_image_placeholders("[链接](https://x) 不动"), "[链接](https://x) 不动")

    def test_code_indentation_and_spaces_survive(self):
        text = "@macbot 看下这段\n```python\ndef f(x):\n    return x * 2  # 缩进\n```\n第三行：  两个空格"
        d = rules.decide(L2.gev(text, at_bot=False) | {"mentions": [{"id": L2.BOT, "key": "@_user_1", "name": "macbot"}]},
                         owner=L2.OWNER, bot_open_id=L2.BOT, bot_name="macbot", humans_in_group=1)
        self.assertEqual(d.text, "看下这段\n```python\ndef f(x):\n    return x * 2  # 缩进\n```\n第三行：  两个空格")
        self.assertEqual(rules.strip_image_placeholders("![Image](img_a)\n    缩进的代码\n![Image](img_b)"), "缩进的代码")

    def test_leading_bang_is_made_harmless(self):
        self.assertEqual(rules.shell_safe("!rm -rf /tmp/x"), "！rm -rf /tmp/x")
        self.assertEqual(rules.shell_safe("  !ls"), "！ls")
        self.assertEqual(rules.shell_safe("说 !important"), "说 !important")


class GroupImageTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def images(self, mid):
        self.downloads.append(mid)
        if mid == "om_bad":
            raise RuntimeError("no network")
        return [f"/inbox/{mid}-1.png"] if mid.startswith(("om_img", "om_post")) else []

    def prep(self):
        self.ready()
        self.downloads = []
        self.gm.images = self.images

    def texts(self):
        return [s["text"] for s in self.sent if s["chat"] == "oc_1"]

    def test_owner_picture_goes_with_the_owners_next_task(self):
        self.prep()
        self.gm.handle(L2.gev("", at_bot=False, mtype="image", mid="om_img1"))
        self.assertTrue(any(t.startswith("📎 收到图片") for t in self.texts()))
        self.assertEqual(self.adapter.prompts, [])
        self.gm.handle(L2.gev("同事的活", sender="ou_c", mid="om_2"))
        self.assertEqual(self.adapter.prompts[-1], "【来自 Colleague】同事的活")
        self.gm.handle(L2.gev("把概览更新一下", mid="om_3"))
        self.assertTrue(self.adapter.prompts[-1].startswith("把概览更新一下\n\n【群主随这条消息发了 1 张图片"))
        self.assertIn("/inbox/om_img1-1.png", self.adapter.prompts[-1])
        self.gm.handle(L2.gev("再来一条", mid="om_4"))
        self.assertEqual(self.adapter.prompts[-1], "再来一条")

    def test_held_picture_expires_and_post_pictures_go_along(self):
        self.prep()
        self.gm.handle(L2.gev("", at_bot=False, mtype="image", mid="om_img1"))
        self.now[0] += attachments.GROUP_WAIT + 1
        self.gm.handle(L2.gev("很久以后", mid="om_2"))
        self.assertEqual(self.adapter.prompts[-1], "很久以后")
        self.gm.handle(L2.gev("图文一起", mtype="post", mid="om_post1"))
        self.assertIn("/inbox/om_post1-1.png", self.adapter.prompts[-1])
        self.gm.handle(L2.gev("纯文字的富文本", mtype="post", mid="om_plain"))
        self.assertEqual(self.adapter.prompts[-1], "纯文字的富文本")

    def test_failed_download_is_reported(self):
        self.prep()
        self.gm.handle(L2.gev("", at_bot=False, mtype="image", mid="om_bad"))
        self.assertTrue(any("图片没下载下来" in t for t in self.texts()))
        self.gm.handle(L2.gev("接着说", mid="om_2"))
        self.assertEqual(self.adapter.prompts[-1], "接着说")

    def test_task_starting_with_bang_is_not_a_shell_command(self):
        self.prep()
        self.gm.handle(L2.gev("!git push --force", mid="om_2"))
        self.assertEqual(self.adapter.prompts[-1], "！git push --force")

    def test_colleague_picture_is_ignored(self):
        self.prep()
        self.gm.handle(L2.gev("", sender="ou_c", at_bot=False, mtype="image", mid="om_img1"))
        self.assertEqual(self.downloads, [])
        self.assertEqual(self.texts(), [])


if __name__ == "__main__":
    unittest.main()


class InjectHookTests(unittest.TestCase):
    def test_off_unless_enabled_with_a_short_window(self):
        import inject
        with tempfile.TemporaryDirectory() as d, patch.object(inject, "INJECT_DIR", Path(d)), \
                patch.object(inject, "ENABLED", Path(d) / "enabled.json"):
            ev = {"chat_id": "oc_1", "chat_type": "group", "message_id": "om_inject_1", "message_type": "text"}
            (Path(d) / "1.event.json").write_text(json.dumps(ev))
            self.assertEqual(inject.pending(now=1000), [])
            (Path(d) / "enabled.json").write_text(json.dumps({"until": 1000 + 5 * 3600}))
            self.assertEqual(inject.pending(now=1000), [])  # longer than 4 hours: refused
            (Path(d) / "enabled.json").write_text(json.dumps({"until": 1000 + 3600}))
            got = inject.pending(now=1000)
            self.assertEqual([(e["message_id"], e["injected"]) for e in got], [("om_inject_1", True)])
            self.assertEqual(inject.pending(now=1000), [])
            self.assertEqual(inject.pending(now=1000 + 3601), [])
