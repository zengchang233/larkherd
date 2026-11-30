#!/usr/bin/env python3
"""How a session group looks in Lark: the agent's app icon as the group avatar, and the user's Lark
tags (标签, "feed groups") by agent kind and by cluster.

  group_style.py backfill [--dry-run]   avatars and tags for every active session group of this bridge
  group_style.py tags                   the user's tags (names only)

Avatars: the user owns each session group and the bot is its manager (set_bot_manager), so the bot sets them itself (bot identity). The icon is uploaded once per app
(image_type avatar) and its image key cached in group_style.json; PUT /im/v1/chats/:id sets it.
Claude -> claude.png, codex -> codex.png, agy -> gemini.png. The repo keeps them in assets/avatars/ (sources in
SOURCE.md); the server bundle carries them flat as avatar_<name>.png next to this file.

Tags: Lark allows them with user identity only (im:feed_group_v1:read and :write; one `lark-cli auth login` for this
bot on this machine; the token stays in lark-cli's store here). One tag per kind (Claude, Codex, Gemini) and one per
place: 本机 for this Mac's own sessions, else the cluster name from clusters.json (every cluster, including any
added later; no code change). A group goes into its kind tag and its place tag, and leaves both before it is
dissolved. Without the user authorization tags are skipped (logged once); avatars still go on.

Only this bridge's own session groups are touched. The user's tags are listed first: an existing tag with the same
name is reused (never a second one), and no tag of the user's is renamed, emptied or deleted. Everything here is
best-effort: a failure is logged and never blocks creating or closing a group.
"""
import argparse
import json
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common  # noqa: E402

KIND_TAG = {"claude": "Claude", "codex": "Codex", "agy": "Gemini"}
AVATAR = {"claude": "claude.png", "codex": "codex.png", "agy": "gemini.png"}
LOCAL_TAG = "本机"
STATE = HERE / "group_style.json"
SKIP_GROUPS = tuple(common.setting("STYLE_SKIP_GROUPS", ()) or ())  # session groups left exactly as they are
NO_USER_AUTH = ("99991679", "99991672", "99991668", "need_user_authorization", "user_access_token", "not logged in",
                "auth login", "no user", "missing_scope", "permission")


def avatar_path(kind: str) -> Path:
    """Server bundle: flat avatar_<name>.png beside this file; repo: assets/avatars/<name>."""
    name = AVATAR[kind]
    flat = HERE / f"avatar_{name}"
    return flat if flat.is_file() else HERE.parent / "assets" / "avatars" / name


def user_config_dir():
    """Where the user's tag authorization lives. The Mac: the bridge's own lark-cli folder (None). The server: one folder per
    node (each has its own event bus), and the user authorized once, in the front desk node's folder; every node makes
    its user calls through that folder (shared /home; checked from the other nodes)."""
    explicit = common.setting("USER_LARK_CONFIG_DIR", "")
    if explicit:
        return str(explicit)
    node, base = common.setting("FRONTDESK_NODE", ""), common.setting("LARK_CONFIG_DIR", "")
    if node and base and common.setting("SERVER_NODES", None):
        return str(Path(base).parent / node)
    return None


def _with_config_dir(path):
    def runner(cmd, **kw):
        import subprocess
        return subprocess.run(cmd, **{**kw, "env": {**kw.get("env", {}), "LARKSUITE_CLI_CONFIG_DIR": path}})
    return runner


def kind_of(g) -> str:
    kind = g.get("kind") or "claude"
    return kind if kind in KIND_TAG else "claude"


def place_tag(g) -> str:
    """本机 for this Mac's own sessions; for a remote host, its cluster's name from clusters.json."""
    if not g.get("remote"):
        return LOCAL_TAG
    host = g.get("workspace_id") or ""
    try:
        import clusters
        name = clusters.cluster_of(host)
    except Exception:
        name = None
    return name or host or "远端"


def tags_for(g) -> list:
    return [KIND_TAG[kind_of(g)], place_tag(g)]


def _merge_style_state(disk: dict, snap: dict) -> dict:
    """Merge cross-process updates to group_style.json without losing concurrent avatar_keys, tags, or created entries."""
    out = json.loads(json.dumps(disk)) if isinstance(disk, dict) else {}
    if not isinstance(snap, dict):
        return out
    for k, v in snap.items():
        if k == "avatar_keys" and isinstance(v, dict):
            dst_profiles = out.setdefault("avatar_keys", {})
            if not isinstance(dst_profiles, dict):
                dst_profiles = {}
                out["avatar_keys"] = dst_profiles
            for prof, kinds in v.items():
                if not isinstance(kinds, dict):
                    continue
                dst_kinds = dst_profiles.setdefault(prof, {})
                if not isinstance(dst_kinds, dict):
                    dst_kinds = {}
                    dst_profiles[prof] = dst_kinds
                dst_kinds.update(kinds)
        elif k == "tags" and isinstance(v, dict):
            dst_tags = out.setdefault("tags", {})
            if not isinstance(dst_tags, dict):
                dst_tags = {}
                out["tags"] = dst_tags
            dst_tags.update(v)
        elif k == "created" and isinstance(v, list):
            dst_created = list(out.get("created") or []) if isinstance(out.get("created"), list) else []
            for item in v:
                if item not in dst_created:
                    dst_created.append(item)
            out["created"] = dst_created
        else:
            out[k] = v
    return out


class Style:
    def __init__(self, lark=common.lark, api=common.api, state_path: Path = STATE, log=common.log, sleep=time.sleep,
                 commit_writer=None, initial_state=None):
        self.lark, self.api, self.state_path, self.log, self.sleep = lark, api, Path(state_path), log, sleep
        self._commit_writer = commit_writer
        self.lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._bg_lock = threading.Lock()
        self._closed = False
        self._threads = []
        self.state = dict(initial_state) if isinstance(initial_state, dict) else (common.read_json(self.state_path, {}) or {})
        self.no_user = False  # told once per process that tags need the user's authorization

    def reload_state(self, data: dict):
        with self.lock:
            self.state = dict(data) if isinstance(data, dict) else {}

    def save(self, snap: dict = None):
        """Persist state without holding self.lock across fence or cross-process file lock I/O."""
        if snap is None:
            with self.lock:
                snap = json.loads(json.dumps(self.state))
        if self._commit_writer is not None:
            self._commit_writer(self.state_path, snap)
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with common.file_lock(self.state_path):
            disk = common.read_json(self.state_path, {})
            merged = _merge_style_state(disk if isinstance(disk, dict) else {}, snap)
            common.write_json(self.state_path, merged)
        with self.lock:
            self.state = _merge_style_state(merged, self.state)

    # ------------------------------------------------------------------ avatars (bot identity)
    def avatar_key(self, kind: str) -> str:
        path = avatar_path(kind)
        st = path.stat()
        stamp = f"{st.st_size}:{int(st.st_mtime)}"
        prof = str(common.PROFILE)
        with self.lock:
            keys = (self.state.get("avatar_keys") or {}).get(prof) or {}
            if keys.get(kind, {}).get("stamp") == stamp:
                return keys[kind]["key"]
        with self._io_lock:
            with self.lock:
                keys = (self.state.get("avatar_keys") or {}).get(prof) or {}
                if keys.get(kind, {}).get("stamp") == stamp:
                    return keys[kind]["key"]
            for attempt in range(4):  # a tenant-token 429 never reached the endpoint: waiting it out is safe
                ok, payload, err = self.lark(["im", "images", "create", "--as", "bot", "--data",
                                              '{"image_type":"avatar"}', "--file", f"image={path.name}"],
                                             timeout=120, cwd=path.parent)
                if ok or "HTTP 429" not in str(err):
                    break
                self.sleep(5 * (attempt + 1))
            key = ((payload or {}).get("data") or {}).get("image_key") if ok else None
            if not key:
                raise RuntimeError(f"avatar upload failed: {str(err)[:160]}")
            with self.lock:
                self.state.setdefault("avatar_keys", {}).setdefault(prof, {})[kind] = {"key": key, "stamp": stamp}
                snap = json.loads(json.dumps(self.state))
            self.save(snap)
            return key

    def set_avatar(self, g):
        ok, _, err = self.api("PUT", f"/open-apis/im/v1/chats/{g['chat_id']}", data={"avatar": self.avatar_key(kind_of(g))})
        if not ok:
            raise RuntimeError(f"avatar set failed: {str(err)[:160]}")

    # ------------------------------------------------------------------ tags (user identity)
    def _user(self, method, path, params=None, data=None):
        args = ["api", method, path, "--as", "user"]
        if params:
            args += ["--params", json.dumps(params, ensure_ascii=False)]
        where = user_config_dir()
        extra = {"runner": _with_config_dir(where)} if where and self.lark is common.lark else {}
        ok, payload, err = self.lark(args, data=data, timeout=60, **extra)
        if not ok and any(t in str(err) for t in NO_USER_AUTH):
            if not self.no_user:
                self.no_user = True
                self.log(f"group tags skipped: the user has not authorized tags for this bot here ({str(err)[:80]})")
            raise PermissionError("no user authorization for tags")
        return ok, ((payload or {}).get("data") if ok else payload), err

    def user_tags(self) -> dict:
        """The user's live tags: name -> group id (first one wins if two share a name)."""
        out, token = {}, None
        for _ in range(40):
            params = {"page_size": 50, **({"page_token": token} if token else {})}
            ok, data, err = self._user("GET", "/open-apis/im/v1/groups", params=params)
            if not ok:
                raise RuntimeError(f"tag list failed: {str(err)[:160]}")
            for item in (data or {}).get("groups") or []:
                if item.get("name") and item.get("group_id"):
                    out.setdefault(item["name"], item["group_id"])
            token = (data or {}).get("page_token")
            if not (data or {}).get("has_more") or not token:
                break
        return out

    def tag_id(self, name: str, fresh: bool = False) -> str:
        if not fresh:
            with self.lock:
                cached = self.state.get("tags") or {}
                if cached.get(name):
                    return cached[name]
        with self._io_lock:
            if not fresh:
                with self.lock:
                    cached = self.state.get("tags") or {}
                    if cached.get(name):
                        return cached[name]
            known = self.user_tags()
            created_here = False
            if name in known:  # the user's tag, or ours from before: reuse it, never make a second one
                gid = known[name]
            else:
                ok, data, err = self._user("POST", "/open-apis/im/v1/groups",
                                           data={"feed_group_creator": {"name": name, "type": "normal"}})
                gid = (data or {}).get("group_id") if ok else None
                if not gid:
                    raise RuntimeError(f"tag create failed ({name}): {str(err)[:160]}")
                created_here = True
            with self.lock:
                self.state.setdefault("tags", {})[name] = gid
                if created_here:
                    self.state.setdefault("created", [])
                    if name not in self.state["created"]:
                        self.state["created"].append(name)
                snap = json.loads(json.dumps(self.state))
            self.save(snap)
            return gid

    def _items(self, gid, chat_id, add: bool):
        verb = "batch_add_item" if add else "batch_remove_item"
        ok, data, err = self._user("POST", f"/open-apis/im/v1/groups/{gid}/{verb}",
                                   data={"items": [{"feed_id": chat_id, "feed_type": "chat"}]})
        failed = (data or {}).get("failed_items") or [] if ok else []
        if not ok or failed:
            raise LookupError(f"tag {verb}: {str(err)[:120] or json.dumps(failed, ensure_ascii=False)[:120]}")

    def tag(self, g, add: bool = True) -> list:
        names = tags_for(g)
        for name in names:
            try:
                self._items(self.tag_id(name), g["chat_id"], add)
            except LookupError:
                if not add:
                    raise
                self._items(self.tag_id(name, fresh=True), g["chat_id"], add)  # the user may have deleted our tag
        return names

    # ------------------------------------------------------------------ hooks (groups.py)
    def on_created(self, key, g):
        """A new session group: avatar and tags in the background, so creating the group is never delayed."""
        if key in SKIP_GROUPS or not g.get("chat_id"):
            return
        with self._bg_lock:
            if self._closed:
                return
            self._threads = [t for t in self._threads if t.is_alive()]
            t = threading.Thread(target=self.apply, args=(key, dict(g)), daemon=True, name="group-style")
            self._threads.append(t)
            t.start()

    def stop_and_join(self, timeout: float = 10.0) -> bool:
        ok = True
        eff = 10.0 if timeout is None else max(0.0, float(timeout))
        deadline = time.monotonic() + eff
        with self._bg_lock:
            self._closed = True
            threads = list(self._threads)
        cur = threading.current_thread()
        for t in threads:
            if t is not cur and t.ident is not None:
                try:
                    t.join(timeout=max(0.0, deadline - time.monotonic()))
                    if t.is_alive():
                        ok = False
                except Exception:
                    ok = False
        return ok

    def on_closing(self, key, g):
        """Before the group is dissolved: take it out of its tags."""
        if key in SKIP_GROUPS or not g.get("chat_id") or self.no_user:
            return
        try:
            self.tag(g, add=False)
        except Exception as exc:
            self.log(f"group style: untag {key}: {exc}")

    def apply(self, key, g, dry: bool = False) -> dict:
        res = {"group": key, "tags": tags_for(g), "avatar": "would set" if dry else None}
        if dry:
            return res
        try:
            self.set_avatar(g)
            res["avatar"] = "ok"
        except Exception as exc:
            res["avatar"] = f"failed: {exc}"
            self.log(f"group style: avatar for {key}: {exc}")
        if self.no_user:
            res["tags"] = "skipped: no user authorization"
            return res
        try:
            self.tag(g)
        except PermissionError:
            res["tags"] = "skipped: no user authorization"
        except Exception as exc:
            res["tags"] = f"failed: {exc}"
            self.log(f"group style: tags for {key}: {exc}")
        return res


def backfill(groups_path: Path = None, style: Style = None, dry: bool = False) -> list:
    style = style or Style()
    groups = (common.read_json(groups_path or HERE / "groups.json", {}) or {}).get("groups", {})
    return [style.apply(k, g, dry=dry) for k, g in groups.items()
            if g.get("status") == "active" and g.get("chat_id") and k not in SKIP_GROUPS]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("backfill").add_argument("--dry-run", action="store_true")
    sub.add_parser("tags")
    a = ap.parse_args(argv)
    if a.cmd == "tags":
        for name in Style().user_tags():
            print(name)
        return 0
    for r in backfill(dry=a.dry_run):
        print(json.dumps(r, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
