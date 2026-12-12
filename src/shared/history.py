"""QQ 侧群历史消息的拉取与解析（get_group_msg_history）。

chat_analyze 的 /jev 与 group_digest 的晚报都用这里补拉消息：
本地缓冲（group_context）每群只保留最近 50 条，QQ 侧提供更完整的历史。
"""

import logging
from dataclasses import dataclass

from nonebot.adapters import Bot
from nonebot.adapters.onebot.v11 import Message

from src.shared.utils import has_command_prefix, sanitize_one_line

logger = logging.getLogger("history")

# 群历史里的媒体消息记占位标签，和缓冲里 chat 插件的记法一致
MEDIA_LABELS = {
    "image": "[图片]", "record": "[语音]", "video": "[视频]",
    "file": "[文件]", "forward": "[合并转发]", "json": "[卡片]",
}


def segments_text(segs) -> str:
    """OneBot 消息段 → 纯文本（媒体用占位标签），无文字返回空串。

    segs 可能是 dict 数组（JSON 响应）或 Message 对象（CQ 码解析结果）。
    """
    if isinstance(segs, str):
        try:
            segs = Message(segs)
        except Exception:
            return ""
    if not isinstance(segs, (list, tuple, Message)):
        return ""
    parts = []
    for seg in segs:
        if isinstance(seg, dict):
            stype, data = seg.get("type"), seg.get("data") or {}
        else:
            stype = getattr(seg, "type", None)
            data = getattr(seg, "data", None) or {}
        if not isinstance(data, dict) or not isinstance(stype, str):
            continue
        if stype == "text":
            parts.append(str(data.get("text", "")))
        elif stype in MEDIA_LABELS:
            parts.append(MEDIA_LABELS[stype])
    return "".join(parts).strip()


def _timestamp(row: dict) -> int:
    try:
        return int(row.get("time") or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _mentions(segments, user_id: int) -> bool:
    if isinstance(segments, str):
        segments = Message(segments)
    for seg in segments or []:
        kind = seg.get("type") if isinstance(seg, dict) else getattr(seg, "type", None)
        data = seg.get("data") if isinstance(seg, dict) else getattr(seg, "data", None)
        if kind == "at" and isinstance(data, dict) and str(data.get("qq")) == str(user_id):
            return True
    return False


@dataclass(frozen=True)
class HistoryResult:
    lines: list[str]
    partial: bool = False


async def fetch_group_lines(
    bot: Bot, group_id: int, self_id, count: int,
    since_ts: int | None = None, exclude_message_id=None, until_ts: int | None = None,
) -> list[str] | None:
    """短上下文只取一页。接口失败返回 None，无有效素材返回空列表。"""
    result = await fetch_history(
        bot, group_id, self_id, count, since_ts=since_ts, exclude_message_id=exclude_message_id,
        until_ts=until_ts, review=False,
    )
    return result.lines if result is not None else None


async def fetch_history(
    bot: Bot,
    group_id: int,
    self_id,
    count: int,
    since_ts: int | None = None,
    exclude_message_id=None,
    until_ts: int | None = None,
    *,
    review: bool = True,
    highlight_user: int | None = None,
) -> HistoryResult | None:
    """按时间从旧到新读取本群消息。首批失败返回 None，后续失败标明只取到部分历史。

    回顾按协议端提供的 message_seq 向前翻页，限制页数并去除重叠消息。
    时间范围为 [since_ts, until_ts)。没有可用游标时仅使用已获得的记录。
    """
    if count <= 0:
        return HistoryResult([])
    lines: list[tuple[int, int, str]] = []
    partial = False
    seen = set()
    cursors = set()
    params = {"group_id": group_id, "count": min(100, count + 10) if review else count}
    # 允许跨页时有呼叫机器人、命令、重复记录等无效素材。
    max_pages = min(12, (count + 99) // 100 + 2) if review else 1
    for page_num in range(max_pages):
        try:
            resp = await bot.call_api("get_group_msg_history", **params)
        except Exception as exc:
            logger.warning("拉取群 %s 历史消息失败：%s", group_id, type(exc).__name__)
            resp = None
        rows = resp.get("messages") if isinstance(resp, dict) else None
        if rows == []:
            break
        page = [
            row for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and str(row.get("group_id", group_id)) == str(group_id)
        ]
        if review and since_ts is not None:
            page = [row for row in page if _timestamp(row) > 0]
        if not page:
            if not page_num:
                return None
            partial = True
            break
        if review:
            page.sort(key=_timestamp)
        for m in page:
            mid = m.get("message_id")
            if exclude_message_id is not None and str(mid) == str(exclude_message_id):
                continue
            timestamp = _timestamp(m)
            if since_ts is not None and timestamp < since_ts:
                continue
            if until_ts is not None and timestamp >= until_ts:
                continue
            sender = m.get("sender") or {}
            if not isinstance(sender, dict):
                continue
            uid = sender.get("user_id", m.get("user_id"))
            if str(uid) == str(self_id):
                continue
            segments = m.get("message") or m.get("raw_message")
            text = segments_text(segments)
            if not text or has_command_prefix(text):
                continue
            if review:
                identity = mid if mid is not None else m.get("message_seq")
                if identity is not None:
                    if str(identity) in seen:
                        continue
                    seen.add(str(identity))
            fallback = "群成员" if review else str(uid or "群成员")
            who = sanitize_one_line(str(sender.get("card") or sender.get("nickname") or fallback))
            mention = highlight_user is not None and _mentions(segments, highlight_user)
            prefix = "【提到提问者】" if mention else ""
            lines.append((timestamp, -page_num, f"{prefix}{who}：{sanitize_one_line(text, 100)}"))
        if not review or len(lines) >= count or (since_ts is not None and _timestamp(page[0]) < since_ts):
            break
        cursor = page[0].get("message_seq")
        if not isinstance(cursor, (str, int)) or not cursor or cursor in cursors:
            partial = len(rows) >= params["count"] or bool(cursors and len(page) > 1)
            break
        cursors.add(cursor)
        params["message_seq"] = cursor
    else:
        partial = True
    if review:
        lines.sort(key=lambda item: item[:2])
    return HistoryResult([line for _, _, line in lines[-count:]], partial)


async def fetch_group_activity(
    bot: Bot,
    group_id: int,
    self_id,
    count: int,
    since_ts: int | None = None,
) -> dict[int, dict] | None:
    """拉群最近消息统计每人的发言条数（水群排行用）；接口失败返回 None。

    口径与路过统计（memory.record_seen）一致：不算 bot 自己、不算带前缀的命令，
    其余消息（含纯媒体）都计入；同一个人的昵称取最近一条消息里的。
    """
    try:
        resp = await bot.call_api("get_group_msg_history", group_id=group_id, count=count)
    except Exception as e:
        logger.warning("拉取群 %s 历史消息失败: %s", group_id, e)
        return None
    tally: dict[int, dict] = {}
    for m in resp.get("messages") or []:
        if not isinstance(m, dict):
            continue
        if since_ts is not None and int(m.get("time") or 0) < since_ts:
            continue
        sender = m.get("sender") or {}
        uid = sender.get("user_id")
        if uid is None or str(uid) == str(self_id):
            continue
        text = segments_text(m.get("message") or m.get("raw_message"))
        if has_command_prefix(text):
            continue
        try:
            uid = int(uid)
        except (TypeError, ValueError):
            continue
        entry = tally.setdefault(uid, {"nickname": "", "msgs": 0})
        entry["nickname"] = (
            sender.get("card") or sender.get("nickname") or entry["nickname"] or str(uid)
        )
        entry["msgs"] += 1
    return tally
