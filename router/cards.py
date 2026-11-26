"""Pinned status card for a session group.

Interactive card: title "会话名 · 任务名", header color by status (进行中 blue, 等你拍板 orange, 暂停 grey, 完成 green);
body: goal, summary, subtask progress and an "打开工作文档" button; footer: status, update time, maintainer.
config.update_multi=true so PATCH /im/v1/messages/<id> updates it in place. Pin with POST
/im/v1/chats/<chat>/top_notice/put_top_notice (PUT returns 404). If PATCH fails, send a new card and pin it.
"""
import time

import common

COLORS = {"进行中": "blue", "等你拍板": "orange", "暂停": "grey", "完成": "green"}
STATUSES = tuple(COLORS)


def build(*, session: str, title: str, goal: str, summary: str, status: str, done: int, total: int,
          doc_url: str = "", maintainer: str = "", now=None) -> dict:
    status = status if status in COLORS else "进行中"
    stamp = time.strftime("%m-%d %H:%M", time.localtime(now))
    elements = [
        {"tag": "markdown", "content": f"**当前目标**\n{goal or '（未填写）'}"},
        {"tag": "markdown", "content": f"**摘要**\n{summary or '（暂无）'}"},
        {"tag": "markdown", "content": f"**子任务** {done}/{total} 已完成" if total else "**子任务** 暂无"},
    ]
    if doc_url:
        elements.append({"tag": "action", "actions": [{
            "tag": "button", "type": "primary", "text": {"tag": "plain_text", "content": "打开工作文档"},
            "url": doc_url}]})
    elements.append({"tag": "hr"})
    elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content":
                     f"{status} · 更新于 {stamp} · 维护：{maintainer or session}"}]})
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"template": COLORS[status],
                   "title": {"tag": "plain_text", "content": f"{session} · {title}"[:100]}},
        "elements": elements,
    }


def pin(chat_id: str, message_id: str):
    return common.api("POST", f"/open-apis/im/v1/chats/{chat_id}/top_notice/put_top_notice",
                      data={"chat_top_notice": [{"action_type": "1", "message_id": message_id}]})


def patch(message_id: str, card: dict):
    import json
    return common.api("PATCH", f"/open-apis/im/v1/messages/{message_id}",
                      data={"content": json.dumps(card, ensure_ascii=False)})


def publish(chat_id: str, card: dict, message_id: str = None):
    """Update in place, or send + pin a new card. Returns (message_id, notes) where notes lists what failed."""
    notes = []
    if message_id:
        ok, _, err = patch(message_id, card)
        if ok:
            return message_id, notes
        notes.append(f"卡片原地更新失败（{err}），改为重发")
    mid, err = common.send_card(card, chat_id=chat_id)
    if not mid:
        notes.append(f"卡片发送失败（{err}）")
        return message_id, notes
    try:
        import levels
        levels.Poster(common.send, common.send_card).reset(chat_id)  # a new message: records start a new card
    except Exception:
        pass
    ok, _, err = pin(chat_id, mid)
    if not ok:
        notes.append(f"群置顶失败（{err}）")
    return mid, notes
