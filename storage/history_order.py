"""MySQL 原文与 SQLite 人工通知使用同一 UTC 时间排序格式。"""

from datetime import datetime, timezone


def history_timestamp(value: str | datetime) -> str:
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    # 历史 MySQL DATETIME 没有时区，写入约定是 UTC。
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
