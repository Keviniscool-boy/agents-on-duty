"""用户可翻阅的持久化原文；与模型最近消息窗口分别读取。"""

import base64
import binascii
import json
from datetime import datetime

from storage.after_sales import get_handoff_history


class InvalidHistoryCursor(ValueError):
    pass


def _decode_cursor(cursor: str, session_id: str, user_id: str) -> tuple:
    try:
        if len(cursor) > 1024:
            raise ValueError
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        data = json.loads(raw)
        timestamp, source, row_id = data["k"]
        if data["v"] != 1 or data["s"] != session_id or data["u"] != user_id:
            raise ValueError
        if source not in {"chat", "handoff", "question"} or type(row_id) is not int or not 0 < row_id < 2**63:
            raise ValueError
        if datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S.%f").strftime("%Y-%m-%d %H:%M:%S.%f") != timestamp:
            raise ValueError
        return timestamp, source, row_id
    except (ValueError, TypeError, KeyError, binascii.Error, UnicodeError) as exc:
        raise InvalidHistoryCursor("历史消息游标无效，请重新打开会话") from exc


def read_history_page(store, session_id: str, user_id: str, limit: int = 30, before: str | None = None) -> dict:
    """返回按时间正序显示的一页；next_cursor 只用于继续向前翻阅。"""
    boundary = _decode_cursor(before, session_id, user_id) if before else None
    candidates = store.get_message_archive(session_id, user_id, limit + 1, boundary)
    candidates.extend(get_handoff_history(session_id, user_id, limit + 1, boundary))
    candidates.sort(key=lambda item: item["_sort_key"], reverse=True)
    selected = candidates[:limit]
    has_more = len(candidates) > limit
    cursor = None
    if has_more:
        data = {"v": 1, "s": session_id, "u": user_id, "k": selected[-1]["_sort_key"]}
        cursor = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")
    messages = [{key: value for key, value in item.items() if key != "_sort_key"} for item in reversed(selected)]
    return {"session_id": session_id, "messages": messages, "has_more": has_more, "next_cursor": cursor}
