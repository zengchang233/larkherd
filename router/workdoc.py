#!/usr/bin/env python3
"""Work doc + pinned card maintenance for one session. Run by the session itself.

  workdoc.py init  --session S --spec spec.json        create doc, send + pin card, rename group
  workdoc.py card  --session S [--goal ..] [--summary ..] [--status 进行中|等你拍板|暂停|完成] [--title ..] [--origin ..]
  workdoc.py task add --session S "子任务"            | task done|undo|rm --session S N
  workdoc.py quote --session S "原话" --source "谁，日期"
  workdoc.py link  --session S "标题" URL | ref --session S "说明或路径" | attach --session S FILE
  workdoc.py table --session S --name N --file F (csv/tsv/json/md) | chart --session S --name N --mermaid F
  workdoc.py image --session S --name N --file F | drop --session S --name N
  workdoc.py show  --session S

--session must be the caller's own session name (checked through the process tree; a human at a terminal is allowed).
Every change re-counts the subtasks from the document itself and refreshes the card in place.
Doc structure is fixed: a callout (出发点 / 当前目标 / 摘要), then ✅ 子任务, 📊 图表与数据, 💬 用户原话与引用, 📎 资料与附件.
Writes are checked: outer ok:true is not enough, data.result must be success.
"""
import argparse
import csv
import html
import io
import json
import re
import sys
import time
from html.parser import HTMLParser
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cards  # noqa: E402
import common  # noqa: E402
import identity  # noqa: E402

STATE_DIR = HERE / "workdocs"
GROUPS = HERE / "groups.json"
SECTIONS = ("✅ 子任务", "📊 图表与数据", "💬 用户原话与引用", "📎 资料与附件")


class WorkdocError(RuntimeError):
    pass


def esc(text) -> str:
    return html.escape(common.redact(str(text or "")), quote=True).replace("\n", "<br/>")


# ---------------------------------------------------------------- document model
class _Blocks(HTMLParser):
    """Top-level blocks of `docs +fetch --detail with-ids` XML: [(tag, id, attrs, text)]."""

    VOID = {"br", "img", "hr", "source", "col"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.blocks, self.depth, self.cur = [], 0, None

    def handle_starttag(self, tag, attrs):
        if tag in ("fragment", "title") and self.depth == 0:
            if tag == "title":
                self.cur = {"tag": "title", "id": dict(attrs).get("id"), "attrs": dict(attrs), "text": ""}
                self.depth += 1
            return
        if self.depth == 0:
            self.cur = {"tag": tag, "id": dict(attrs).get("id"), "attrs": dict(attrs), "text": ""}
        if tag not in self.VOID:
            self.depth += 1
        elif self.depth == 0:
            self.blocks.append(self.cur)
            self.cur = None

    def handle_startendtag(self, tag, attrs):
        if self.depth == 0:
            self.blocks.append({"tag": tag, "id": dict(attrs).get("id"), "attrs": dict(attrs), "text": ""})

    def handle_endtag(self, tag):
        if tag == "fragment" and self.depth == 0:
            return
        if tag in self.VOID:
            return
        self.depth = max(0, self.depth - 1)
        if self.depth == 0 and self.cur is not None:
            self.cur["text"] = " ".join(self.cur["text"].split())
            self.blocks.append(self.cur)
            self.cur = None

    def handle_data(self, data):
        if self.cur is not None:
            self.cur["text"] += data


def parse_blocks(xml: str):
    p = _Blocks()
    p.feed(xml or "")
    p.close()
    return p.blocks


def sections(blocks):
    """{section title: [blocks after its h2 until the next h2]} plus 'head' for blocks before the first h2."""
    out, current = {"head": []}, "head"
    headings = {}
    for b in blocks:
        if b["tag"] == "h2" and b["text"] in SECTIONS:
            current = b["text"]
            headings[current] = b
            out[current] = []
        else:
            out.setdefault(current, []).append(b)
    return out, headings


def tasks_of(blocks):
    sec, _ = sections(blocks)
    return [b for b in sec.get(SECTIONS[0], []) if b["tag"] == "checkbox"]


def is_done(block) -> bool:
    return str(block["attrs"].get("done", "false")).lower() == "true"


def skeleton(spec: dict) -> str:
    tasks = "".join(f'<checkbox done="false">{esc(t)}</checkbox>' for t in spec.get("tasks") or [])
    return (f"<title>{esc(spec['session'])} · {esc(spec['title'])}</title>"
            + callout(spec)
            + f"<h2>{SECTIONS[0]}</h2>" + (tasks or "<p>（暂无子任务）</p>")
            + f"<h2>{SECTIONS[1]}</h2><p>（暂无）</p>"
            + f"<h2>{SECTIONS[2]}</h2><p>（暂无）</p>"
            + f"<h2>{SECTIONS[3]}</h2><p>（暂无）</p>")


def callout(spec: dict) -> str:
    return ('<callout emoji="📌" background-color="light-blue" border-color="blue">'
            f"<p><b>出发点：</b>{esc(spec.get('origin') or '（未填写）')}</p>"
            f"<p><b>当前目标：</b>{esc(spec.get('goal') or '（未填写）')}</p>"
            f"<p><b>摘要：</b>{esc(spec.get('summary') or '（暂无）')}</p></callout>")


def table_xml(rows):
    if not rows:
        raise WorkdocError("表格为空")
    head, body = rows[0], rows[1:]
    th = "".join(f'<th background-color="light-gray">{esc(c)}</th>' for c in head)
    tb = "".join("<tr>" + "".join(f"<td>{esc(c)}</td>" for c in r) + "</tr>" for r in body)
    return f"<table><thead><tr>{th}</tr></thead><tbody>{tb}</tbody></table>"


def read_table(path: Path):
    text = path.read_text(encoding="utf-8")
    suffix = path.suffix.lower()
    if suffix == ".json":
        data = json.loads(text)
        if isinstance(data, list) and data and isinstance(data[0], dict):
            cols = list(data[0].keys())
            return [cols] + [[str(r.get(c, "")) for c in cols] for r in data]
        if isinstance(data, list):
            return [[str(c) for c in r] for r in data]
        raise WorkdocError("JSON 表格要是对象列表或二维数组")
    if suffix in (".md", ".markdown"):
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith("|"):
                if rows:
                    break
                continue
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
                continue
            rows.append(cells)
        return rows
    dialect = "excel-tab" if suffix == ".tsv" or ("\t" in text.splitlines()[0] if text else False) else "excel"
    return [r for r in csv.reader(io.StringIO(text), dialect=dialect) if r]


# ---------------------------------------------------------------- lark doc calls
def fetch(doc_id: str):
    ok, payload, err = common.lark(["docs", "+fetch", "--as", "bot", "--doc", doc_id, "--detail", "with-ids"])
    if not ok:
        raise WorkdocError(f"读取文档失败：{err}")
    return parse_blocks(((payload or {}).get("data") or {}).get("document", {}).get("content", ""))


def update(doc_id: str, command: str, *, content: str = None, block_id: str = None, pattern: str = None):
    args = ["docs", "+update", "--as", "bot", "--doc", doc_id, "--command", command]
    if block_id is not None:
        args += ["--block-id", block_id]
    if pattern is not None:
        args += ["--pattern", pattern]
    if content is not None:
        args += ["--content", content]
    ok, payload, err = common.lark(args)
    data = (payload or {}).get("data") or {}
    if not ok:
        raise WorkdocError(f"写文档失败（{command}）：{err}")
    if data.get("result") not in (None, "success"):
        raise WorkdocError(f"写文档未成功（{command}）：result={data.get('result')} warnings={data.get('warnings')}")
    return data


def share(doc_id: str, member_type: str, member_id: str, perm: str):
    # lark-cli gates collaborator changes behind --yes. This call only ever grants the bot's own new work doc to
    # the configured owner (full_access) and to that session's group (view).
    ok, _, err = common.lark(["drive", "permission.members", "create", "--as", "bot", "--yes",
                              "--params", json.dumps({"token": doc_id, "type": "docx", "need_notification": False}),
                              "--data", json.dumps({"member_type": member_type, "member_id": member_id,
                                                    "perm": perm, "type": "user" if member_type == "openid"
                                                    else "chat"})])
    return ok, err


def media_insert(doc_id: str, path: Path, kind: str, after_text: str = None):
    """Upload a local image/file into the doc, right after the top-level block whose text is after_text."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise WorkdocError(f"找不到文件：{path}")
    args = ["docs", "+media-insert", "--as", "bot", "--doc", doc_id, "--file", path.name, "--type", kind]
    if after_text:
        args += ["--selection-with-ellipsis", after_text]
    ok, payload, err = common.lark(args, cwd=path.parent, timeout=300)
    if not ok:
        raise WorkdocError(f"上传失败：{err}")
    return (payload or {}).get("data") or {}


# ---------------------------------------------------------------- state
def state_path(session: str) -> Path:
    return STATE_DIR / (re.sub(r"[^\w.-]", "_", session) + ".json")


def load_state(session: str) -> dict:
    return common.read_json(state_path(session), {})


def save_state(session: str, st: dict) -> None:
    common.ensure_managed_dir(STATE_DIR)
    common.write_json(state_path(session), st)


def group_for(session: str) -> dict:
    groups = common.read_json(GROUPS, {}).get("groups", {})
    hits = [g for k, g in groups.items() if (g.get("name") or k.split("/", 1)[-1]) == session
            and g.get("status") != "closed"]
    return hits[0] if len(hits) == 1 else {}


def check_caller(session: str, caller=None, tty=None) -> None:
    """Verify `--session` matches the calling session. The no-session TTY fallback guards only against
    non-interactive background misuse, not OS authentication against malicious same-UID code."""
    caller = caller or identity.calling_session  # looked up now, so a patched identity applies
    info = caller()
    if info is None:
        if (sys.stdin.isatty() if tty is None else tty):
            return  # interactive terminal troubleshooting only (no agent ancestry)
        raise WorkdocError("找不到调用它的会话；--session 只能写自己的会话名")
    if info.get("role") == "unverified":
        raise WorkdocError("无法核验调用会话身份；--session 只能写自己的会话名")
    names = identity.names_for(info, common.read_json(GROUPS, {}).get("groups", {}))
    if session not in names:
        raise WorkdocError(f"--session 只能写自己的会话名（你是：{'、'.join(sorted(names)) or '未命名会话'}）")


# ---------------------------------------------------------------- operations
def retry_shares(st: dict, now=None) -> list:
    """Grants that failed earlier (e.g. before docs:permission.member:create was enabled) are retried every 10 min."""
    now = now or time.time()
    if not st.get("doc_id") or now - st.get("share_tried", 0) < 600:
        return []
    owner = common.load_server_owner(sync=True)
    want = [("openid", owner, "full_access"), ("openchat", st.get("chat_id"), "view")]
    todo = [w for w in want if w[1] and (st.get("shares") or {}).get(w[0]) != "granted"]
    if not todo:
        return []
    st["share_tried"] = int(now)
    notes = []
    for member_type, member_id, perm in todo:
        ok, err = share(st["doc_id"], member_type, member_id, perm)
        st.setdefault("shares", {})[member_type] = "granted" if ok else f"failed: {err}"
        if not ok:
            notes.append(f"文档授权（{member_type} {perm}）仍失败：{err}")
    return notes


def refresh(session: str, st: dict, blocks=None) -> list:
    """Recount subtasks from the doc, publish the card in place (or resend + pin), rename the group."""
    notes = []
    if st.get("doc_id"):
        if blocks is None:
            blocks = fetch(st["doc_id"])
        tasks = tasks_of(blocks or [])
        done = sum(1 for t in tasks if is_done(t))
    else:  # no doc (e.g. docx:document not granted): the card counts the local task list
        tasks = st.get("tasks") or []
        done = sum(1 for t in tasks if t.get("done"))
    chat = st.get("chat_id") or group_for(session).get("chat_id")
    if not chat:
        notes.append("这个会话还没有群，卡片没有发")
        return notes
    st["chat_id"] = chat
    notes += retry_shares(st)
    card = cards.build(session=session, title=st.get("title") or session, goal=st.get("goal", ""),
                       summary=st.get("summary", ""), status=st.get("status", "进行中"), done=done,
                       total=len(tasks), doc_url=st.get("doc_url", ""), maintainer=session)
    mid, card_notes = cards.publish(chat, card, st.get("card_message_id"))
    notes += card_notes
    if mid:
        st["card_message_id"] = mid
    want = common.redact(f"{session} · {st.get('title') or session}")[:60]
    if st.get("group_name") != want:
        ok, _, err = common.api("PUT", f"/open-apis/im/v1/chats/{chat}", data={"name": want})
        if ok:
            st["group_name"] = want
        else:
            notes.append(f"群名没改成（{common.redact(str(err))}）")
    st["updated"] = int(time.time())
    save_state(session, st)
    return notes


def cmd_init(session: str, spec: dict) -> dict:
    st = load_state(session)
    if st.get("doc_id"):
        raise WorkdocError(f"已经有工作文档：{st.get('doc_url')}；改内容用 card/task 等命令")
    spec = dict(spec, session=session)
    if not spec.get("title"):
        raise WorkdocError("spec.json 需要 title")
    args = ["docs", "+create", "--as", "bot", "--content", skeleton(spec)]
    folder = common.setting("WORKDOC_FOLDER_TOKEN")
    if folder:
        args += ["--parent-token", folder]
    ok, payload, err = common.lark(args)
    doc = (((payload or {}).get("data") or {}).get("document") or {}) if ok else {}
    st.update(doc_id=doc.get("document_id"), doc_url=doc.get("url"), title=common.redact(str(spec["title"])),
              goal=common.redact(str(spec.get("goal", ""))), summary=common.redact(str(spec.get("summary", ""))),
              origin=common.redact(str(spec.get("origin", ""))), status=spec.get("status", "进行中"),
              created=int(time.time()))
    notes = []
    if not st["doc_id"]:
        # Card-only mode: keep subtasks locally so the pinned card still shows progress.
        st["doc_error"] = common.redact(str(err or "no document_id in response"))
        st["tasks"] = [{"text": common.redact(str(t)), "done": False} for t in spec.get("tasks") or []]
        notes.append(f"工作文档没建成，先只维护卡片（{st['doc_error']}；需要应用权限 docx:document 或 "
                     "docx:document:create）")
        save_state(session, st)
        notes += refresh(session, st)
        return {"doc_url": None, "card_message_id": st.get("card_message_id"), "notes": notes}
    save_state(session, st)
    group = group_for(session)
    owner = common.load_server_owner(sync=True)
    for member_type, member_id, perm in (("openid", owner, "full_access"),
                                         ("openchat", group.get("chat_id"), "view")):
        if not member_id:
            continue
        ok, err = share(st["doc_id"], member_type, member_id, perm)
        st.setdefault("shares", {})[member_type] = "granted" if ok else f"failed: {err}"
        if not ok:
            notes.append(f"文档授权（{member_type} {perm}）失败：{err}")
    st["share_tried"] = int(time.time())
    notes += refresh(session, st)
    return {"doc_url": st.get("doc_url"), "card_message_id": st.get("card_message_id"), "notes": notes}


def need_state(session: str) -> dict:
    st = load_state(session)
    if not st.get("doc_id") and not st.get("created"):
        raise WorkdocError("还没有卡片和工作文档，先 init")
    return st


def need_doc(session: str) -> dict:
    st = need_state(session)
    if not st.get("doc_id"):
        raise WorkdocError("这个会话只有卡片，没有工作文档（建文档需要应用权限 docx:document 或 docx:document:create）。"
                           f"原因：{st.get('doc_error') or '未知'}")
    return st


def cmd_card(session: str, **fields) -> list:
    st = need_state(session)
    if fields.get("status") is not None and fields["status"] not in cards.STATUSES:
        raise WorkdocError(f"--status 只能是：{'、'.join(cards.STATUSES)}")
    safe_fields = {k: (common.redact(str(v)) if k in ("goal", "summary", "origin", "title") else v)
                   for k, v in fields.items() if v is not None}
    if not st.get("doc_id"):
        st.update(safe_fields)
        save_state(session, st)
        return refresh(session, st)
    changed_callout = any(safe_fields.get(k) is not None for k in ("goal", "summary", "origin"))
    old_title = st.get("title")
    st.update(safe_fields)
    if safe_fields.get("status") is not None and safe_fields["status"] not in cards.STATUSES:
        raise WorkdocError(f"--status 只能是：{'、'.join(cards.STATUSES)}")
    blocks = fetch(st["doc_id"])
    if changed_callout:
        box = next((b for b in blocks if b["tag"] == "callout"), None)
        if box and box.get("id"):
            update(st["doc_id"], "block_replace", block_id=box["id"], content=callout(st))
        else:
            first = next((b for b in blocks if b["tag"] != "title" and b.get("id")), None)
            update(st["doc_id"], "block_insert_after", block_id="-1" if not first else first["id"],
                   content=callout(st))
    if safe_fields.get("title") and safe_fields["title"] != old_title:
        title = next((b for b in blocks if b["tag"] == "title"), None)
        if title and title.get("text"):
            update(st["doc_id"], "str_replace", pattern=title["text"], content=esc(f"{session} · {safe_fields['title']}"))
    save_state(session, st)
    return refresh(session, st)


def _section_anchor(blocks, title):
    sec, heads = sections(blocks)
    body = [b for b in sec.get(title, []) if b.get("id")]
    placeholder = [b for b in body if b["tag"] == "p" and b["text"] in ("（暂无）", "（暂无子任务）")]
    anchor = (body[-1] if body else heads.get(title))
    if not anchor or not anchor.get("id"):
        raise WorkdocError(f"文档里找不到「{title}」这一节")
    return anchor["id"], placeholder


def _insert(st, title, content):
    blocks = fetch(st["doc_id"])
    anchor, placeholder = _section_anchor(blocks, title)
    update(st["doc_id"], "block_insert_after", block_id=anchor, content=content)
    if placeholder:
        update(st["doc_id"], "block_delete", block_id=",".join(b["id"] for b in placeholder))


def cmd_task(session: str, action: str, value: str) -> list:
    st = need_state(session)
    if not st.get("doc_id"):
        tasks = st.setdefault("tasks", [])
        if action == "add":
            tasks.append({"text": common.redact(str(value)), "done": False})
        else:
            try:
                idx = int(value) - 1
                if idx < 0:
                    raise IndexError
                tasks[idx]
            except (ValueError, IndexError):
                raise WorkdocError(f"没有第 {value} 条子任务（共 {len(tasks)} 条）")
            if action == "rm":
                tasks.pop(idx)
            else:
                tasks[idx]["done"] = action == "done"
        save_state(session, st)
        return refresh(session, st)
    if action == "add":
        _insert(st, SECTIONS[0], f'<checkbox done="false">{esc(value)}</checkbox>')
    else:
        tasks = tasks_of(fetch(st["doc_id"]))
        try:
            idx = int(value) - 1
            target = tasks[idx]
            if idx < 0:
                raise IndexError
        except (ValueError, IndexError):
            raise WorkdocError(f"没有第 {value} 条子任务（共 {len(tasks)} 条）")
        if action == "rm":
            update(st["doc_id"], "block_delete", block_id=target["id"])
        else:
            done = "true" if action == "done" else "false"
            update(st["doc_id"], "block_replace", block_id=target["id"],
                   content=f'<checkbox done="{done}">{esc(target["text"])}</checkbox>')
    return refresh(session, st)


def _named(st, name, content):
    """Insert `<h3>name</h3>` + content in 图表与数据, or replace the block after an existing h3 of that name."""
    blocks = fetch(st["doc_id"])
    sec, _ = sections(blocks)
    body = sec.get(SECTIONS[1], [])
    for i, b in enumerate(body):
        if b["tag"] == "h3" and b["text"] == name:
            nxt = body[i + 1] if i + 1 < len(body) else None
            if nxt and nxt.get("id") and nxt["tag"] not in ("h2", "h3"):
                if nxt["tag"] in ("whiteboard", "img"):  # resource blocks cannot be replaced in place
                    update(st["doc_id"], "block_insert_after", block_id=b["id"], content=content)
                    update(st["doc_id"], "block_delete", block_id=nxt["id"])
                else:
                    update(st["doc_id"], "block_replace", block_id=nxt["id"], content=content)
            else:
                update(st["doc_id"], "block_insert_after", block_id=b["id"], content=content)
            return
    _insert(st, SECTIONS[1], f"<h3>{esc(name)}</h3>{content}")


def cmd_drop(session: str, name: str) -> list:
    st = need_doc(session)
    sec, _ = sections(fetch(st["doc_id"]))
    body = sec.get(SECTIONS[1], [])
    for i, b in enumerate(body):
        if b["tag"] == "h3" and b["text"] == name:
            ids = [b["id"]] + ([body[i + 1]["id"]] if i + 1 < len(body) and body[i + 1]["tag"] != "h3" else [])
            update(st["doc_id"], "block_delete", block_id=",".join(x for x in ids if x))
            return refresh(session, st)
    raise WorkdocError(f"「{SECTIONS[1]}」里没有名为 {name} 的一项")


def cmd_show(session: str) -> dict:
    st = need_state(session)
    if st.get("doc_id"):
        tasks = [{"text": t["text"], "done": is_done(t)} for t in tasks_of(fetch(st["doc_id"]))]
    else:
        tasks = st.get("tasks") or []
    return common.redact_obj({"doc_error": st.get("doc_error"), "doc_url": st.get("doc_url"), "chat_id": st.get("chat_id"),
            "title": st.get("title"), "status": st.get("status"), "goal": st.get("goal"), "summary": st.get("summary"),
            "card_message_id": st.get("card_message_id"), "shares": st.get("shares"),
            "tasks": [f"{i + 1}. [{'x' if t['done'] else ' '}] {t['text']}" for i, t in enumerate(tasks)]})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, *extra):
        p = sub.add_parser(name)
        p.add_argument("--session", required=True)
        for e in extra:
            p.add_argument(*e[0], **e[1])
        return p

    add("init", (["--spec"], {"required": True}))
    add("card", (["--goal"], {}), (["--summary"], {}), (["--status"], {}), (["--title"], {}), (["--origin"], {}))
    add("task", (["action"], {"choices": ["add", "done", "undo", "rm"]}), (["value"], {}))
    add("quote", (["text"], {}), (["--source"], {"default": ""}))
    add("link", (["title"], {}), (["url"], {}))
    add("ref", (["text"], {}))
    add("attach", (["file"], {}))
    add("table", (["--name"], {"required": True}), (["--file"], {"required": True}))
    add("chart", (["--name"], {"required": True}), (["--mermaid"], {"required": True}))
    add("image", (["--name"], {"required": True}), (["--file"], {"required": True}))
    add("drop", (["--name"], {"required": True}))
    add("show")
    a = ap.parse_args(argv)
    try:
        check_caller(a.session)
        if a.cmd == "init":
            out = cmd_init(a.session, json.loads(Path(a.spec).read_text(encoding="utf-8")))
        elif a.cmd == "card":
            out = {"notes": cmd_card(a.session, goal=a.goal, summary=a.summary, status=a.status, title=a.title,
                                     origin=a.origin)}
        elif a.cmd == "task":
            out = {"notes": cmd_task(a.session, a.action, a.value)}
        elif a.cmd == "quote":
            st = need_doc(a.session)
            src = f"<p>— {esc(a.source)}</p>" if a.source else ""
            _insert(st, SECTIONS[2], f"<blockquote><p>{esc(a.text)}</p>{src}</blockquote>")
            out = {"notes": refresh(a.session, st)}
        elif a.cmd in ("link", "ref"):
            st = need_doc(a.session)
            content = (f'<p><a href="{esc(a.url)}">{esc(a.title)}</a></p>' if a.cmd == "link"
                       else f"<p>{esc(a.text)}</p>")
            _insert(st, SECTIONS[3], content)
            out = {"notes": refresh(a.session, st)}
        elif a.cmd == "table":
            st = need_doc(a.session)
            _named(st, a.name, table_xml(read_table(Path(a.file))))
            out = {"notes": refresh(a.session, st)}
        elif a.cmd == "chart":
            st = need_doc(a.session)
            src = Path(a.mermaid).read_text(encoding="utf-8")
            try:
                _named(st, a.name, f'<whiteboard type="mermaid">{esc(src)}</whiteboard>')
                note = []
            except WorkdocError as exc:  # no whiteboard permission: keep the source readable instead
                _named(st, a.name, f'<pre lang="mermaid"><code>{esc(src)}</code></pre>')
                note = [f"画板没建成，先放了 Mermaid 源码（{exc}）"]
            out = {"notes": note + refresh(a.session, st)}
        elif a.cmd == "attach":
            st = need_doc(a.session)
            blocks = fetch(st["doc_id"])
            _, placeholder = _section_anchor(blocks, SECTIONS[3])
            media_insert(st["doc_id"], Path(a.file), "file", SECTIONS[3])
            if placeholder:
                update(st["doc_id"], "block_delete", block_id=",".join(b["id"] for b in placeholder))
            out = {"notes": refresh(a.session, st)}
        elif a.cmd == "image":
            st = need_doc(a.session)
            sec, _ = sections(fetch(st["doc_id"]))
            body = sec.get(SECTIONS[1], [])
            old = []
            for i, b in enumerate(body):
                if b["tag"] == "h3" and b["text"] == a.name:
                    if i + 1 < len(body) and body[i + 1]["tag"] not in ("h2", "h3") and body[i + 1].get("id"):
                        old = [body[i + 1]["id"]]
                    break
            else:
                _insert(st, SECTIONS[1], f"<h3>{esc(a.name)}</h3>")
            media_insert(st["doc_id"], Path(a.file), "image", a.name)
            if old:  # replace: the new image now sits right after the heading, drop the previous one
                update(st["doc_id"], "block_delete", block_id=",".join(old))
            out = {"notes": refresh(a.session, st)}
        elif a.cmd == "drop":
            out = {"notes": cmd_drop(a.session, a.name)}
        else:
            out = cmd_show(a.session)
    except WorkdocError as exc:
        print(json.dumps({"ok": False, "error": common.redact(str(exc))}, ensure_ascii=False))
        return 1
    print(json.dumps(common.redact_obj(dict(ok=True, **out)), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
