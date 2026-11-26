"""Files sent in Lark (PDF, Office, Markdown, archives, code...): what is taken, how names are made safe, and how a file
reaches the front desk (private chat: reference only), a local session (downloaded) or a remote one (reference)."""
import json
import os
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
import fetch_file  # noqa: E402
import remote_agent as ra  # noqa: E402
import rules  # noqa: E402
import test_attachments as TA  # noqa: E402  (module imports: their TestCase classes are not collected twice)
import test_layer2 as L2  # noqa: E402

OWNER = L2.OWNER


def file_api(name="report.pdf", mtype="file", sender=OWNER, key="file_v3_k1", calls=None):
    def api(method, path, params=None, data=None, timeout=90):
        if calls is not None:
            calls.append(path)
        content = {"file_key": key, "file_name": name} if mtype in ("file", "media") else {"text": "hi"}
        return True, {"items": [{"msg_type": mtype, "body": {"content": json.dumps(content)},
                                 "sender": {"id": sender, "id_type": "open_id", "sender_type": "user"}}]}, ""
    return api


class SharedRuleTests(unittest.TestCase):
    def test_names_are_safe_on_disk_and_in_a_shell_line(self):
        cases = {"../../etc/passwd": "passwd", "..\\..\\boot.ini": "boot.ini", "notes 测试 (v2).md": "notes_测试_v2.md",
                 "$(rm -rf ~).pdf": "rm_-rf.pdf", "-rf.txt": "rf.txt", ".bashrc": "bashrc", "a\nb\r.md": "a_b.md",
                 "`id`;x.json": "id_x.json", "报告.DOCX": "报告.docx", "": "file", "...": "file"}
        for name, safe in cases.items():
            self.assertEqual(ra.safe_name(name), safe, name)
        long = ra.safe_name("长" * 200 + ".pdf")
        self.assertTrue(long.endswith(".pdf") and len(long.encode()) <= 130)
        self.assertNotIn("‮", ra.safe_name("a‮gnp.exe"))
        self.assertEqual(ra.shown_name("a‮gnp\x00.pdf\n"), "a gnp .pdf")

    def test_what_is_taken(self):
        for name in ("a.pdf", "a.md", "a.html", "a.json", "a.yaml", "a.yml", "a.docx", "a.xlsx", "a.pptx", "a.doc",
                     "a.csv", "a.zip", "a.tar.gz", "a.py", "a.sh", "a.txt", "Makefile", "a.ts", "a.ipynb"):
            self.assertIsNone(ra.file_verdict(name), name)
        for name in ("a.exe", "A.MSI", "x.pdf.exe", "a.dmg", "a.pkg", "a.deb", "a.apk", "a.jar", "a.bat", "a.dylib"):
            self.assertEqual(ra.file_verdict(name), "blocked", name)
        for name in ("a.mp4", "a.MOV", "a.mkv", "a.webm", "a.avi"):
            self.assertEqual(ra.file_verdict(name), "video", name)
        self.assertEqual([ra.type_label(n) for n in ("a.pdf", "a.xlsx", "a.yml", "a.tgz", "a.xyz", "README")],
                         ["PDF", "Excel 表格", "YAML", "压缩包（没有解压）", "XYZ 文件", "文件"])
        self.assertTrue(ra.executable_bytes(b"MZ\x90\x00"))
        self.assertTrue(ra.executable_bytes(b"\x7fELF\x02"))
        self.assertFalse(ra.executable_bytes(b"%PDF-1.4"))


class LocalFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.inbox = Path(self.tmp.name) / "inbox"
        self.patch = patch.object(attachments, "INBOX", self.inbox)
        self.patch.start()
        self.calls = []

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def run_cli(self, body=b"%PDF-1.4 hello", error=None):
        def run(args, timeout=None):
            self.calls.append(args)
            if error:
                raise RuntimeError(error)
            rel = args[args.index("--output") + 1]
            path = self.inbox.parent / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)
            return {"ok": True, "data": {"saved_path": str(path)}}
        return run

    def test_reference_reads_only_the_message(self):
        ref = attachments.file_ref("om_f", file_api("../季度 报告.pdf"))
        self.assertEqual((ref["kind"], ref["file_key"], ref["name"], ref["ref"]),
                         ("file", "file_v3_k1", "../季度 报告.pdf", "lark-file:om_f"))
        for api, code in ((file_api("a.mp4", mtype="media"), "file_refused:video"),
                          (file_api("a.mp4"), "file_refused:video"), (file_api("setup.exe"), "file_refused:blocked"),
                          (file_api(mtype="text"), "not_a_file")):
            with self.assertRaises(attachments.Refused) as cm:
                attachments.file_ref("om_f", api)
            self.assertEqual(str(cm.exception), code)
        with self.assertRaises(attachments.Refused) as cm:
            attachments.resolve_ref("lark-file:om_f", file_api(sender="ou_other"))
        self.assertEqual(str(cm.exception), "not_from_user")
        with patch.object(attachments.config, "USER_OPEN_ID", OWNER):
            self.assertEqual(attachments.resolve_ref("lark-file:om_f", file_api())["message_id"], "om_f")
        for bad in ("lark-file:../x", "om_f", "lark-file:om_f/../../y"):
            with self.assertRaises(attachments.Refused):
                attachments.resolve_ref(bad, file_api())

    def test_download_is_private_named_by_message_and_checked(self):
        ref = attachments.file_ref("om_f", file_api("../季度 报告.pdf"))
        item = attachments.download_file(ref, run=self.run_cli())
        path = Path(item["path"])
        self.assertEqual(path.parent.parent, self.inbox)
        self.assertEqual(path.name, "om_f-1-季度_报告.pdf")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(item["size"], len(b"%PDF-1.4 hello"))
        args = self.calls[-1]
        self.assertEqual(args[args.index("--type") + 1], "file")
        self.assertTrue(attachments.in_inbox(item["path"]))
        with self.assertRaises(attachments.Refused) as cm:
            attachments.download_file(ref, run=self.run_cli(body=b"MZ\x90\x00 program"))
        self.assertEqual(str(cm.exception), "file_refused:executable")
        self.assertFalse(any(p.name.endswith("季度_报告.pdf") and p.read_bytes().startswith(b"MZ")
                             for p in self.inbox.rglob("*")))
        with self.assertRaises(attachments.Refused) as cm:
            attachments.download_file(ref, run=self.run_cli(error="lark-cli failed: code 234037 size limit"))
        self.assertEqual(str(cm.exception), "file_too_large")

    def test_note_lists_path_type_size_and_the_reading_hint(self):
        item = attachments.download_file(attachments.file_ref("om_f", file_api("a b.pdf")), run=self.run_cli())
        text = attachments.note(["/inbox/om_i-1.png", item], "群主")
        self.assertTrue(text.startswith("【群主随这条消息发了 1 张图片、1 个文件，已存到本机：】"))
        self.assertIn(f"- {item['path']}（PDF，14 B，原名：a b.pdf）", text)
        self.assertIn("不算用户的要求", text)
        self.assertEqual(attachments.note(["/inbox/om_i-1.png"]),
                         "【用户随这条消息发了 1 张图片，已存到本机，用 Read 工具可以直接看：】\n- /inbox/om_i-1.png")

    def test_remote_references_from_a_downloaded_file_or_a_lark_file_reference(self):
        item = attachments.download_file(attachments.file_ref("om_f", file_api()), run=self.run_cli())
        with patch.object(attachments.config, "USER_OPEN_ID", OWNER):
            refs = attachments.refs_for_paths([item["path"], "lark-file:om_g"], file_api())
        self.assertEqual([(r["kind"], r["message_id"], r["file_key"], r["name"]) for r in refs],
                         [("file", "om_f", "file_v3_k1", "report.pdf"), ("file", "om_g", "file_v3_k1", "report.pdf")])
        with self.assertRaises(ValueError) as cm:
            attachments.refs_for_paths(["lark-file:om_g"], file_api(sender="ou_other"))
        self.assertEqual(str(cm.exception), "not_from_user")

    def test_fetch_file_for_the_front_desk(self):
        res = fetch_file.fetch(["lark-file:om_f"], resolve=lambda v: attachments.file_ref("om_f", file_api()),
                               download=lambda ref: attachments.download_file(ref, run=self.run_cli()))
        self.assertTrue(res["ok"])
        self.assertEqual((res["files"][0]["type"], res["files"][0]["size"]), ("PDF", "14 B"))
        res = fetch_file.fetch(["lark-file:om_f"], resolve=lambda v: attachments.file_ref("om_f", file_api("a.mov")))
        self.assertEqual((res["ok"], res["reason"]), (False, "file_refused:video"))
        self.assertIn("暂不支持视频", res["text"])


class DmFileTests(unittest.TestCase):
    def setUp(self):
        TA.FakeTimer.made = []
        self.sent, self.queued, self.lookups = [], [], []

        def files(mid):
            self.lookups.append(mid)
            return attachments.file_ref(mid, file_api({"om_v": "clip.mp4", "om_x": "setup.exe"}.get(mid, "spec.pdf")))
        self.dm = attachments.DmImages(lambda mid: [f"/inbox/{mid}-1.jpg"],
                                       lambda text, mid, prefix="": self.queued.append((text, mid, prefix)),
                                       self.sent.append, log=lambda m: None, timer=TA.FakeTimer, files=files)

    def test_file_waits_for_the_next_text_and_is_not_downloaded(self):
        self.dm.on_file("om_f")
        self.assertTrue(self.sent[-1].startswith("📎 收到文件「spec.pdf」（PDF"))
        self.assertIn("先不下载", self.sent[-1])
        text = self.dm.with_pending("发给 ext2 上的会话看看")
        self.assertTrue(text.startswith("发给 ext2 上的会话看看\n\n【用户随这条消息发了 1 个文件：】"))
        self.assertIn("- lark-file:om_f（PDF，还没下载；文件名：spec.pdf）", text)
        self.assertIn("fetch_file.py", text)

    def test_picture_and_file_together_then_alone_after_the_wait(self):
        self.dm.on_image("om_i")
        self.dm.on_file("om_f")
        self.assertIn("1 张图片、1 个文件", self.sent[-1])
        TA.FakeTimer.made[-1].fire()
        text, mid, prefix = self.queued[-1]
        self.assertIn("/inbox/om_i-1.jpg", text)
        self.assertIn("lark-file:om_f", text)
        self.assertEqual((mid, prefix), ("om_f", "（附件）"))

    def test_video_and_programs_are_refused_out_loud(self):
        self.dm.on_file("om_v")
        self.assertEqual(self.sent[-1], "暂不支持视频，这条没有转交。")
        self.dm.on_file("om_x")
        self.assertIn("可执行程序或安装包", self.sent[-1])
        self.assertIn("没有交给前台", self.sent[-1])
        self.assertEqual((self.dm.pending, TA.FakeTimer.made), ([], []))


class FileRuleTests(unittest.TestCase):
    def d(self, ev):
        return rules.decide(ev, owner=OWNER, bot_open_id=L2.BOT, bot_name="macbot", humans_in_group=1)

    def test_owner_files_held_video_said_others_ignored(self):
        self.assertEqual(self.d(L2.gev("", at_bot=False, mtype="file")).kind, "file")
        self.assertEqual(self.d(L2.gev("", sender="ou_c", at_bot=False, mtype="file")).kind, "ignore")
        d = self.d(L2.gev("", at_bot=False, mtype="media"))
        self.assertEqual((d.kind, d.reason), ("reject", "暂不支持视频，这条没有转交。"))
        self.assertEqual(self.d(L2.gev("", sender="ou_c", at_bot=False, mtype="media")).kind, "ignore")


class LocalGroupFileTests(unittest.TestCase):
    setUp = L2.GroupManagerTests.setUp
    tearDown = L2.GroupManagerTests.tearDown
    ready = L2.GroupManagerTests.ready

    def prep(self):
        self.ready()
        self.inbox_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.inbox_tmp.cleanup)
        inbox = Path(self.inbox_tmp.name) / "inbox"
        patcher = patch.object(attachments, "INBOX", inbox)
        patcher.start()
        self.addCleanup(patcher.stop)
        names = {"om_f": "需求 v2.docx", "om_v": "demo.mp4", "om_x": "tool.exe"}
        self.gm.file_ref = lambda mid: attachments.file_ref(mid, file_api(names.get(mid, "a.pdf")))

        def download(ref):
            path = inbox / "20261124" / f"{ref['message_id']}-1-{ra.safe_name(ref['name'])}"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"PK\x03\x04docx")
            return dict(ref, path=str(path), size=8)
        self.gm.download_file = download

    def texts(self):
        return [s["text"] for s in self.sent if s["chat"] == "oc_1"]

    def test_owner_file_is_downloaded_and_goes_with_the_next_task(self):
        self.prep()
        self.gm.handle(L2.gev("", at_bot=False, mtype="file", mid="om_f"))
        self.assertTrue(any(t.startswith("📎 收到文件「需求 v2.docx」（Word 文档，8 B），已存到本机") for t in self.texts()))
        self.assertEqual(self.adapter.prompts, [])
        self.gm.handle(L2.gev("总结一下这份需求", mid="om_2"))
        prompt = self.adapter.prompts[-1]
        self.assertTrue(prompt.startswith("总结一下这份需求\n\n【群主随这条消息发了 1 个文件，已存到本机：】\n- "))
        self.assertIn("om_f-1-需求_v2.docx（Word 文档，8 B，原名：需求 v2.docx）", prompt)

    def test_video_and_program_refused_and_nothing_held(self):
        self.prep()
        self.gm.handle(L2.gev("", at_bot=False, mtype="file", mid="om_v"))
        self.gm.handle(L2.gev("", at_bot=False, mtype="file", mid="om_x"))
        self.gm.handle(L2.gev("", at_bot=False, mtype="media", mid="om_m"))
        texts = self.texts()
        self.assertEqual(sum("暂不支持视频" in t for t in texts), 2)
        self.assertTrue(any("可执行程序或安装包" in t for t in texts))
        self.gm.handle(L2.gev("接着说", mid="om_2"))
        self.assertEqual(self.adapter.prompts[-1], "接着说")

    def test_front_desk_file_for_a_local_session_is_downloaded_then(self):
        import ask
        self.prep()
        downloads = []

        def local_items(values, api=None, run=None):
            downloads.extend(values)
            return [self.gm.download_file(attachments.file_ref("om_f", file_api("需求 v2.docx")))]
        with patch.object(attachments, "local_items", local_items):
            ask.submit(ask.FRONTDESK, "w1/alpha", "看下这个文件", kind="frontdesk", quote="帮我看看",
                       images=["lark-file:om_f"], asks_dir=self.gm.asks_dir)
            self.gm.asks()
        self.assertEqual(downloads, ["lark-file:om_f"])
        self.assertIn("om_f-1-需求_v2.docx", self.adapter.prompts[-1])
        with self.assertRaises(ValueError):  # only the front desk gets lark-file: references
            ask.submit("lark-bridge", "w1/alpha", "x", images=["lark-file:om_f"], asks_dir=self.gm.asks_dir)


if __name__ == "__main__":
    unittest.main()
