"""群聊上下文缓冲：给 chat 注入"最近群里在聊什么"。

chat_store 管理每群的热缓存、过期规则和 SQLite 记录，重启后按需载入。
"""

import asyncio
import time
from collections import deque

from src.shared import chat_store
from src.shared.config import plugin_config
from src.shared.utils import sanitize_one_line

MAXLEN = 50


def init(db_path=None) -> None:
    """重新打开存储库，测试可指定临时路径。"""
    chat_store.init(db_path)


def _line(
    who: str, text: str, *, user_id: int | None = None,
    message_id: int | None = None, timestamp: int | None = None,
) -> chat_store.GroupLine | None:
    text = sanitize_one_line(text, 100)
    if not text:
        return None
    who = sanitize_one_line(who) or "某人"
    return {
        "text": f"{who}：{text}", "user_id": user_id, "message_id": message_id,
        "timestamp": int(time.time()) if timestamp is None else timestamp,
    }


def append(group_id: int, who: str, text: str, **metadata) -> bool:
    line = _line(who, text, **metadata)
    if not plugin_config.group_context_enabled or line is None:
        return False
    return chat_store.append_group_line(group_id, line, MAXLEN)


_pending: deque[tuple[int, chat_store.GroupLine, asyncio.Future]] = deque()
_writer: asyncio.Task | None = None
_last_write: asyncio.Future | None = None


async def _drain() -> None:
    while _pending:
        entries = [_pending.popleft() for _ in range(min(64, len(_pending)))]
        try:
            results = await asyncio.to_thread(
                chat_store.append_group_batch, [(g, line) for g, line, _ in entries], MAXLEN,
            )
        except Exception as exc:
            for _, _, future in entries:
                if not future.done():
                    future.set_exception(exc)
        else:
            for (_, _, future), result in zip(entries, results, strict=True):
                if not future.done():
                    future.set_result(result)


async def collect(group_id: int, who: str, text: str, **metadata) -> bool:
    """批量写高频群消息；事件继续分发时其上下文已经可读。"""
    global _writer, _last_write
    if not plugin_config.group_context_enabled:
        return True  # 关闭采集不影响独立的活跃统计
    line = _line(who, text, **metadata)
    if line is None:
        return False
    future = asyncio.get_running_loop().create_future()
    _last_write = future
    _pending.append((group_id, line, future))
    if _writer is None or _writer.done():
        _writer = asyncio.create_task(_drain())
    return await asyncio.shield(future)


async def flush() -> None:
    """清空或遗忘前等待已接收事件，避免后台写入复活旧消息。"""
    # 已取出正在写盘的批次也需等待，后续到达的事件则不阻塞本次清理。
    if _last_write is not None and not _last_write.done():
        await asyncio.shield(_last_write)


def recent(
    group_id: int, n: int, *, since_ts: int | None = None, until_ts: int | None = None,
    exclude_message_id: int | None = None, members_only: bool = False,
) -> list[str]:
    """最近 n 条记录，旧→新。members_only 排除没有群成员 ID 的机器人回复。"""
    if n <= 0 or not plugin_config.group_context_enabled:
        return []
    return chat_store.load_group_lines(
        group_id, since_ts=since_ts, until_ts=until_ts, exclude_message_id=exclude_message_id,
        members_only=members_only,
    )[-min(n, MAXLEN):]


def clear(group_id: int) -> None:
    chat_store.delete_group_lines(group_id)
