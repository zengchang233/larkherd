import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  tests use router/config.example.py and tests/clusters.test.json
sys.path.insert(0, str(ROOT / "router"))
import group_style  # noqa: E402
import server_deploy  # noqa: E402


class FakeLark:
    """Records lark-cli calls; answers the tag and image endpoints like Lark does."""

    def __init__(self, tags=None, user_ok=True):
        self.calls, self.tags, self.user_ok, self.items, self.n = [], dict(tags or {}), user_ok, {}, 0

    def __call__(self, args, data=None, timeout=90, cwd=None):
        self.calls.append((list(args), data, cwd))
        if args[:3] == ["im", "images", "create"]:
            self.n += 1
            return True, {"ok": True, "data": {"image_key": f"img_{self.n}"}}, ""
        method, path = args[1], args[2]
        if not self.user_ok:
            return False, None, "api 99991679 need_user_authorization"
        if method == "GET" and path == "/open-apis/im/v1/groups":
            return True, {"data": {"groups": [{"group_id": g, "name": n, "type": "normal"} for n, g in self.tags.items()],
                                   "has_more": False}}, ""
        if method == "POST" and path == "/open-apis/im/v1/groups":
            name = data["feed_group_creator"]["name"]
            self.tags[name] = f"ofg_{name}"
            return True, {"data": {"group_id": self.tags[name]}}, ""
        if path.endswith(("/batch_add_item", "/batch_remove_item")):
            gid = path.split("/")[-2]
            if gid not in self.tags.values():
                return True, {"data": {"failed_items": [{"error_code": 240002, "error_message": "group not found"}]}}, ""
            chat = data["items"][0]["feed_id"]
            box = self.items.setdefault(gid, set())
            box.add(chat) if path.endswith("add_item") else box.discard(chat)
            return True, {"data": {}}, ""
        return False, None, f"unexpected {method} {path}"

    def user_calls(self):
        return [(a[1], a[2]) for a, _, _ in self.calls if "--as" in a and a[a.index("--as") + 1] == "user"]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.api_calls, self.logs = [], []

    def style(self, lark):
        return group_style.Style(lark=lark, api=lambda *a, **k: self.api_calls.append((a, k)) or (True, {}, ""),
                                 state_path=self.tmp / "style.json", log=self.logs.append)


class TagNames(Base):
    def test_kind_and_place(self):
        self.assertEqual(group_style.tags_for({"kind": "codex"}), ["Codex", "本机"])
        self.assertEqual(group_style.tags_for({"kind": "agy", "remote": True, "workspace_id": "ext1"}),
                         ["Gemini", "cluster-b"])
        self.assertEqual(group_style.tags_for({"remote": True, "workspace_id": "node8"}), ["Claude", "cluster-a"])

    def test_place_comes_from_the_cluster_config(self):
        import clusters
        orig = clusters.cluster_of
        clusters.cluster_of = lambda host, path=None: "tokyo" if host == "tk1" else None
        try:
            self.assertEqual(group_style.place_tag({"remote": True, "workspace_id": "tk1"}), "tokyo")
        finally:
            clusters.cluster_of = orig


class UserFolder(unittest.TestCase):
    def test_server_nodes_use_the_front_desk_nodes_folder_for_tags(self):
        import config
        saved = {k: getattr(config, k, None) for k in ("USER_LARK_CONFIG_DIR", "FRONTDESK_NODE", "LARK_CONFIG_DIR",
                                                       "SERVER_NODES")}
        try:
            config.USER_LARK_CONFIG_DIR = ""
            config.FRONTDESK_NODE, config.LARK_CONFIG_DIR = "node7", "/h/.config/lark-bridge/lark-cli/node9"
            config.SERVER_NODES = {"node7": "a", "node9": "c"}
            self.assertEqual(group_style.user_config_dir(), "/h/.config/lark-bridge/lark-cli/node7")
            config.SERVER_NODES = None  # the Mac: the bridge's own folder
            self.assertIsNone(group_style.user_config_dir())
            config.USER_LARK_CONFIG_DIR = "/x"
            self.assertEqual(group_style.user_config_dir(), "/x")
        finally:
            for k, v in saved.items():
                setattr(config, k, v)

    def test_runner_only_swaps_the_folder(self):
        seen = {}
        import subprocess
        orig = subprocess.run
        subprocess.run = lambda cmd, **kw: seen.update(kw) or "done"
        try:
            out = group_style._with_config_dir("/f7")(["lark-cli"], env={"A": "1", "LARKSUITE_CLI_CONFIG_DIR": "/f9"},
                                                       timeout=5)
        finally:
            subprocess.run = orig
        self.assertEqual(out, "done")
        self.assertEqual(seen["env"], {"A": "1", "LARKSUITE_CLI_CONFIG_DIR": "/f7"})
        self.assertEqual(seen["timeout"], 5)


class Avatars(Base):
    def test_uploaded_once_per_icon_then_reused(self):
        lark = FakeLark()
        st = self.style(lark)
        st.set_avatar({"chat_id": "oc_1", "kind": "claude"})
        st.set_avatar({"chat_id": "oc_2", "kind": "claude"})
        st.set_avatar({"chat_id": "oc_3", "kind": "agy"})
        uploads = [c for c in lark.calls if c[0][:3] == ["im", "images", "create"]]
        self.assertEqual(len(uploads), 2)
        self.assertIn("image=claude.png", uploads[0][0])
        self.assertTrue(Path(uploads[0][2], "claude.png").is_file())  # relative to cwd, as lark-cli wants
        self.assertIn('"image_type":"avatar"', uploads[0][0][uploads[0][0].index("--data") + 1])
        sets = [(a[1], k["data"]["avatar"]) for a, k in self.api_calls]
        self.assertEqual(sets, [("/open-apis/im/v1/chats/oc_1", "img_1"), ("/open-apis/im/v1/chats/oc_2", "img_1"),
                                ("/open-apis/im/v1/chats/oc_3", "img_2")])

    def test_token_rate_limit_on_upload_is_waited_out(self):
        lark = FakeLark()
        real, tries = lark.__call__, []

        def flaky(args, data=None, timeout=90, cwd=None):
            if args[:3] == ["im", "images", "create"] and len(tries) < 2:
                tries.append(1)
                return False, None, "internal SDK returned an invalid JSON response: failed to parse TAT response (HTTP 429)"
            return real(args, data, timeout, cwd)
        st = group_style.Style(lark=flaky, api=lambda *a, **k: (True, {}, ""), state_path=self.tmp / "s.json",
                               log=self.logs.append, sleep=lambda s: None)
        self.assertEqual(st.avatar_key("codex"), "img_1")
        self.assertEqual(len(tries), 2)

    def test_bundle_carries_the_icons_flat(self):
        import server_bridge
        _, manifest = server_bridge.render_config("cli_bb112233445566aa77", {"node7": "h7"}, with_manifest=True)
        names, _ = server_deploy.bundle(frontdesk_manifest=manifest)
        for n in ("avatar_claude.png", "avatar_codex.png", "avatar_gemini.png"):
            self.assertIn(n, names)


class Tags(Base):
    def test_existing_user_tag_is_reused_and_missing_ones_created(self):
        lark = FakeLark(tags={"Claude": "ofg_user_claude", "朋友们": "ofg_x"})
        st = self.style(lark)
        res = st.apply("w1/foo", {"chat_id": "oc_9", "kind": "claude"})
        self.assertEqual(res, {"group": "w1/foo", "tags": ["Claude", "本机"], "avatar": "ok"})
        self.assertEqual(lark.items["ofg_user_claude"], {"oc_9"})
        self.assertEqual(lark.items["ofg_本机"], {"oc_9"})
        creates = [c for c in lark.calls if c[0][1:3] == ["POST", "/open-apis/im/v1/groups"]]
        self.assertEqual([c[1]["feed_group_creator"] for c in creates], [{"name": "本机", "type": "normal"}])
        self.assertEqual(lark.items.get("ofg_x"), None)  # the user's other tag is never touched
        self.assertEqual(json.loads((self.tmp / "style.json").read_text())["created"], ["本机"])

    def test_cached_ids_skip_listing(self):
        lark = FakeLark()
        st = self.style(lark)
        st.apply("a", {"chat_id": "oc_1", "kind": "codex"})
        before = len(lark.user_calls())
        st.apply("b", {"chat_id": "oc_2", "kind": "codex"})
        self.assertEqual(lark.user_calls()[before:], [("POST", "/open-apis/im/v1/groups/ofg_Codex/batch_add_item"),
                                                      ("POST", "/open-apis/im/v1/groups/ofg_本机/batch_add_item")])

    def test_a_tag_the_user_deleted_is_made_again_once(self):
        lark = FakeLark()
        st = self.style(lark)
        st.apply("a", {"chat_id": "oc_1"})
        del lark.tags["Claude"]
        st.apply("b", {"chat_id": "oc_2"})
        self.assertIn("oc_2", lark.items[lark.tags["Claude"]])

    def test_closing_takes_the_group_out_of_both_tags(self):
        lark = FakeLark()
        st = self.style(lark)
        g = {"chat_id": "oc_1", "kind": "agy", "remote": True, "workspace_id": "ext2"}
        st.apply("ext2/x", g)
        self.assertEqual(lark.items, {"ofg_Gemini": {"oc_1"}, "ofg_cluster-b": {"oc_1"}})
        st.on_closing("ext2/x", g)
        self.assertEqual(lark.items, {"ofg_Gemini": set(), "ofg_cluster-b": set()})

    def test_without_user_authorization_avatars_still_go_on(self):
        lark = FakeLark(user_ok=False)
        st = self.style(lark)
        r1 = st.apply("a", {"chat_id": "oc_1"})
        r2 = st.apply("b", {"chat_id": "oc_2"})
        self.assertEqual((r1["avatar"], r1["tags"]), ("ok", "skipped: no user authorization"))
        self.assertEqual(r2["tags"], "skipped: no user authorization")
        self.assertEqual(len(lark.user_calls()), 1)  # asked once, then left alone
        self.assertEqual(len([m for m in self.logs if "tags skipped" in m]), 1)
        st.on_closing("a", {"chat_id": "oc_1"})
        self.assertEqual(len(lark.user_calls()), 1)

    def setUp(self):
        super().setUp()
        self._skip = group_style.SKIP_GROUPS
        group_style.SKIP_GROUPS = ("w1/project-a",)  # config.STYLE_SKIP_GROUPS
        self.addCleanup(setattr, group_style, "SKIP_GROUPS", self._skip)

    def test_skipped_groups_and_groups_without_chat_are_left_alone(self):
        lark = FakeLark()
        st = self.style(lark)
        st.on_created("w1/project-a", {"chat_id": "oc_1"})
        st.on_created("w1/x", {})
        st.on_closing("w1/project-a", {"chat_id": "oc_1"})
        self.assertEqual(lark.calls, [])

    def test_backfill_only_active_groups_with_a_chat(self):
        lark = FakeLark()
        path = self.tmp / "groups.json"
        path.write_text(json.dumps({"groups": {
            "w1/a": {"status": "active", "chat_id": "oc_a"},
            "w1/b": {"status": "closed", "chat_id": "oc_b"},
            "w1/c": {"status": "active"},
            "w1/project-a": {"status": "active", "chat_id": "oc_z"}}}))
        res = group_style.backfill(path, style=self.style(lark), dry=True)
        self.assertEqual(res, [{"group": "w1/a", "tags": ["Claude", "本机"], "avatar": "would set"}])
        self.assertEqual(lark.calls, [])


if __name__ == "__main__":
    unittest.main()
