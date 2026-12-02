"""群聊上下文缓冲：给 chat 注入"最近群里在聊什么"。

chat_store 管理每群的热缓存、过期规则和 SQLite 记录，重启后按需载入。
"""

import time

from src.shared import chat_store
from src.shared.utils import sanitize_one_line

MAXLEN = 50


def init(db_path=None) -> None:
    """重新打开存储库，测试可指定临时路径。"""
    chat_store.init(db_path)


def append(
    group_id: int, who: str, text: str, *, user_id: int | None = None,
    message_id: int | None = None, timestamp: int | None = None,
) -> bool:
    text = sanitize_one_line(text, 100)
    if not text:
        return False
    who = sanitize_one_line(who) or "某人"
    return chat_store.append_group_line(group_id, {
        "text": f"{who}：{text}", "user_id": user_id, "message_id": message_id,
        "timestamp": int(time.time()) if timestamp is None else timestamp,
    }, MAXLEN)


def recent(
    group_id: int, n: int, *, since_ts: int | None = None, exclude_message_id: int | None = None,
) -> list[str]:
    """最近 n 条记录，旧→新。"""
    if n <= 0:
        return []
    return chat_store.load_group_lines(
        group_id, since_ts=since_ts, exclude_message_id=exclude_message_id,
    )[-min(n, MAXLEN):]


def clear(group_id: int) -> None:
    chat_store.delete_group_lines(group_id)
