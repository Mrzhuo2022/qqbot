"""群回顾和日报的合并转发、纯文本回退与按目标续发。"""

import asyncio
import hashlib
import logging
from collections.abc import Callable

from nonebot.adapters import Bot
from nonebot.exception import NetworkError

from src.shared.config import plugin_config
from src.shared.daily_delivery import DailyDelivery, Target
from src.shared.utils import sanitize_bot_output, split_message

logger = logging.getLogger("reports")


def forward_nodes(self_id: str, nickname: str, texts: list[str]) -> list[dict]:
    """使用机器人自己的身份构造文本节点，不转发原始群消息。"""
    return [
        {
            "type": "node",
            "data": {
                "user_id": str(self_id),
                "nickname": nickname,
                "content": [{"type": "text", "data": {"text": text}}],
            },
        }
        for text in texts
        if text.strip()
    ]


async def send_report(
    bot: Bot,
    target: Target,
    text: str,
    *,
    nodes: list[dict] | None,
    allowed: Callable[[], bool],
    delivery: DailyDelivery | None = None,
    date: str = "",
    force: bool = False,
) -> bool:
    """全部发完才返回 True。合并转发失败后按确认过的字符偏移量续发。"""
    text = sanitize_bot_output(text)
    if not text or not allowed():
        return False
    field, identifier = target
    channel = "group" if field == "group_id" else "private"
    recipient = {field: identifier}
    fingerprint = hashlib.sha256(text.encode()).hexdigest()
    offset = 0
    if delivery:
        if force:
            delivery.clear_progress(date, target)
        else:
            offset = delivery.resume(date, target, fingerprint)
            if offset > len(text):
                offset = 0
    if nodes and not offset:
        try:
            await bot.call_api(f"send_{channel}_forward_msg", messages=nodes, **recipient)
            return True
        except (NetworkError, OSError, asyncio.TimeoutError):
            # 超时或断线时可能已经送达，不能立即再发一遍全文。
            raise
        except Exception as exc:
            logger.warning("合并转发失败，改用纯文本：%s", type(exc).__name__)

    sent = False
    for part in split_message(text[offset:], plugin_config.reply_chunk_chars):
        offset += len(part)
        if not part.strip():
            continue
        if sent:
            await asyncio.sleep(0.5)
        if not allowed():
            return False
        await bot.call_api(f"send_{channel}_msg", message=part, **recipient)
        sent = True
        if delivery and offset < len(text):
            delivery.checkpoint(date, target, fingerprint, offset)
    return True
