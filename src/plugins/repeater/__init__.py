"""群复读机：不同群友连续发出相同的纯文字，每轮只跟一次。"""

import logging
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256

from nonebot import on_message
from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageSegment
from nonebot.message import event_preprocessor
from nonebot.typing import T_State

from src.shared.storage import group_plugin_enabled
from src.shared.utils import has_command_prefix, sanitize_bot_output

logger = logging.getLogger("repeater")


@dataclass
class _Streak:
    digest: bytes
    first_user: int
    repeated: bool = False


# 按机器人和群隔离，只保留最近活跃群的摘要，不额外存储聊天原文。
_streaks: OrderedDict[tuple[int, int], _Streak] = OrderedDict()


def _plain_text(event: GroupMessageEvent) -> str | None:
    # 适配器可能已从 message 中移除了 @ 和引用，按原始消息判断。
    if event.to_me or event.reply or any(not seg.is_text() for seg in event.original_message):
        return None
    text = event.original_message.extract_plain_text()
    if not text.strip() or has_command_prefix(text) or sanitize_bot_output(text) != text.strip():
        return None
    return text


@event_preprocessor
async def observe(event: GroupMessageEvent, state: T_State) -> None:
    # 在插件分发前同步更新，确保被其他插件截走的命令、图片等也会打断连续消息。
    if event.user_id == event.self_id:
        return
    key = (event.self_id, event.group_id)
    if not group_plugin_enabled(event, "repeater") or not (text := _plain_text(event)):
        _streaks.pop(key, None)
        return

    digest = sha256(text.encode()).digest()
    streak = _streaks.get(key)
    if streak is None or streak.digest != digest:
        _streaks[key] = _Streak(digest, event.user_id)
    elif not streak.repeated and streak.first_user != event.user_id:
        streak.repeated = True
        state["repeater_text"] = text
    _streaks.move_to_end(key)
    if len(_streaks) > 1024:
        _streaks.popitem(last=False)


async def _triggered(event: GroupMessageEvent, state: T_State) -> bool:
    return "repeater_text" in state and group_plugin_enabled(event, "repeater")


# 聊天、命令和链接解析优先。复读时不再触发主动回复。
repeater_matcher = on_message(rule=_triggered, priority=15, block=True)


@repeater_matcher.handle()
async def repeat(event: GroupMessageEvent, state: T_State) -> None:
    try:
        await repeater_matcher.send(MessageSegment.text(state["repeater_text"]))
    except Exception as exc:
        logger.warning("群 %s 复读发送失败：%s", event.group_id, type(exc).__name__)
