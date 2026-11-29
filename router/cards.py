"""Pinned status card for a session group.

Interactive card: title "会话名 · 任务名", header color by status (进行中 blue, 等你拍板 orange, 暂停 grey, 完成 green);
body: goal, summary, subtask progress and an "打开工作文档" button; footer: status, update time, maintainer.
JSON 2.0 (common.card_v2, update_multi true) so PATCH /im/v1/messages/<id> updates it in place. Pin with POST
/im/v1/chats/<chat>/top_notice/put_top_notice (PUT returns 404). If PATCH fails, send a new card and pin it.
"""
import time

import common

COLORS = {"进行中": "blue", "等你拍板": "orange", "暂停": "grey", "完成": "green"}
STATUSES = tuple(COLORS)


def build(*, session: str, title: str, goal: str, summary: str, status: str, done: int, total: int,
          doc_url: str = "", maintainer: str = "", now=None) -> dict:
    status = status if status in COLORS else "进行中"
    session = common.redact(session or "")
    title = common.redact(title or "")
    goal = common.redact(goal or "")
    summary = common.redact(summary or "")
    doc_url = common.redact(doc_url or "")
    maintainer = common.redact(maintainer or "")
    stamp = time.strftime("%m-%d %H:%M", time.localtime(now))
    elements = [
        {"tag": "markdown", "content": f"**当前目标**\n{goal or '（未填写）'}"},
        {"tag": "markdown", "content": f"**摘要**\n{summary or '（暂无）'}"},
        {"tag": "markdown", "content": f"**子任务** {done}/{total} 已完成" if total else "**子任务** 暂无"},
    ]
    if doc_url:
        elements.append(common.card_button("打开工作文档", doc_url))
    elements.append({"tag": "hr"})
    elements.append(common.card_note(f"{status} · 更新于 {stamp} · 维护：{maintainer or session}", markdown=False))
    return common.card_v2(elements, title=f"{session} · {title}", template=COLORS[status])


def pin(chat_id: str, message_id: str):
    return common.api("POST", f"/open-apis/im/v1/chats/{chat_id}/top_notice/put_top_notice",
                      data={"chat_top_notice": [{"action_type": "1", "message_id": message_id}]})


def patch(message_id: str, card: dict):
    import json
    safe_card = common.redact_obj(card)
    return common.api("PATCH", f"/open-apis/im/v1/messages/{message_id}",
                      data={"content": json.dumps(safe_card, ensure_ascii=False)})


def publish(chat_id: str, card: dict, message_id: str = None):
    """Update in place, or send + pin a new card. Returns (message_id, notes) where notes lists what failed."""
    notes = []
    if message_id:
        ok, _, err = patch(message_id, card)
        if ok:
            return message_id, notes
        notes.append(f"卡片原地更新失败（{common.redact(str(err))}），改为重发")
    mid, err = common.send_card(card, chat_id=chat_id)
    if not mid:
        notes.append(f"卡片发送失败（{common.redact(str(err))}）")
        return message_id, notes
    try:
        import levels
        levels.Poster(common.send, common.send_card).reset(chat_id)  # a new message: records start a new card
    except Exception:
        pass
    ok, _, err = pin(chat_id, mid)
    if not ok:
        notes.append(f"群置顶失败（{common.redact(str(err))}）")
    return mid, notes
