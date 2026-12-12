"""AI 热点插件：/ainews 看 aihot.news 实时热点 Top10，每天定时推送 AI 日报。

- ainews_time：日报推送时间 HH:MM，留空关闭定时（/ainews 命令仍可用）
- ainews_groups：推送目标群号，留空跟随 group_whitelist
- ainews_users：推送目标个人 QQ 号（私聊），和群号可同时配
- ainews_api：aihot.news 站点地址，默认官方，一般不用改
- /ainews：当前热点 Top10；/ainews 日报：手动看今日日报；/ainews push：管理员立即推送
- 群级开关 /bot off AI热点：某群退出定时推送，/ainews 命令在该群也不可用
- 日报每天 08:00（北京时间）由源站生成，推送时间别配得比它早
- 日报内容来自第三方接口，按不可信数据处理；每天只推一次（按日报日期去重，落盘重启不重复推）
"""

import asyncio
import datetime as dt
import logging

import httpx
from nonebot import get_bot, on_command, require
from nonebot.adapters.onebot.v11 import Message, MessageEvent
from nonebot.params import CommandArg

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler

from src.shared.cache import TTLCache
from src.shared.config import plugin_config
from src.shared.daily_delivery import DailyDelivery, push_targets, register_daily, run_scheduled
from src.shared.storage import group_plugin_enabled_id
from src.shared.utils import (
    UA_HEADERS,
    clip,
    group_plugin_allowed,
    is_superuser,
    sanitize_bot_output,
    send_notice,
    send_reply,
)

logger = logging.getLogger("ainews")
_delivery = DailyDelivery("ainews")

HOT_TOPICS_PATH = "/api/v1/hot-topics"
DAILY_PATH = "/api/v1/dailies/latest"
CN_TZ = dt.timezone(dt.timedelta(hours=8))

# 热点榜源站 5 分钟刷新一次，本地缓存 10 分钟去抖；日报一天一份，缓存 3 小时
_hot_cache = TTLCache(maxsize=4, ttl=10 * 60)
_daily_cache = TTLCache(maxsize=4, ttl=3 * 3600)
def _item_url(x: dict) -> str:
    """条目链接：优先原文（links.original），缺失退回 aihot 站内页。"""
    links = x.get("links") if isinstance(x.get("links"), dict) else {}
    return str(links.get("original") or links.get("aihot") or "").strip()


def _now_cn() -> dt.datetime:
    return dt.datetime.now(CN_TZ)


def _today_cn() -> str:
    return _now_cn().date().isoformat()


async def _fetch_json(path: str) -> dict | None:
    base = plugin_config.ainews_api.rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=15, headers=UA_HEADERS) as client:
            resp = await client.get(base + path)
            resp.raise_for_status()
            data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception as e:
        logger.warning("aihot.news 接口失败 %s: %s", path, e)
        return None


def _extract_hot(payload: dict) -> list[tuple[str, str]] | None:
    """hot-topics 返回 {items: [{rank, title, links, ...}]}，取前 10 条 (标题, 链接)。

    链接优先原文（links.original），缺失退回 aihot 站内页（links.aihot）。
    """
    raw = payload.get("items")
    if not isinstance(raw, list):
        return None
    items: list[tuple[str, str]] = []
    for x in raw:
        if isinstance(x, dict):
            title = str(x.get("title", "")).strip()
            if not title:
                continue
            items.append((title, _item_url(x)))
        if len(items) >= 10:
            break
    return items or None


def _extract_daily(payload: dict) -> dict | None:
    """dailies/latest 返回 {report: {date, lead, sections, flashes, ...}}。"""
    report = payload.get("report")
    if not isinstance(report, dict) or not str(report.get("date", "")).strip():
        return None
    return report


def _fmt_hot(items: list[tuple[str, str]], now: dt.datetime | None = None) -> str:
    ts = (now or _now_cn()).strftime("%m-%d %H:%M")
    lines = [f"🔥 AI 热点 Top {len(items)} · {ts}", ""]
    for i, (title, url) in enumerate(items, 1):
        lines.append(f"{i}. {title}")
        if url:
            lines.append(url)
    return clip(sanitize_bot_output("\n".join(lines)), plugin_config.reply_max_chars)


def _fmt_daily(report: dict) -> str:
    lines = [f"📅 AI 日报 · {report.get('date')}"]
    lead = report.get("lead") if isinstance(report.get("lead"), dict) else {}
    title = str(lead.get("title", "")).strip()
    para = str(lead.get("leadParagraph", "")).strip()
    if title:
        lines += ["", title]
    if para:
        lines += [para]
    for sec in report.get("sections") or []:
        if not isinstance(sec, dict):
            continue
        label = str(sec.get("label", "")).strip()
        entries: list[str] = []
        n = 0
        for x in sec.get("items") or []:
            if not isinstance(x, dict):
                continue
            t = str(x.get("title", "")).strip()
            if not t:
                continue
            n += 1
            entries.append(f"{n}. {t}")
            url = _item_url(x)
            if url:
                entries.append(url)
        if entries:
            lines += ["", f"【{label}】", *entries]
    flashes: list[str] = []
    for x in report.get("flashes") or []:
        if isinstance(x, dict):
            t = str(x.get("title", "")).strip()
            if not t:
                continue
            flashes.append(f"· {t}")
            url = _item_url(x)
            if url:
                flashes.append(url)
    if flashes:
        lines += ["", "⚡ 快讯", *flashes]
    return clip(sanitize_bot_output("\n".join(lines)), plugin_config.reply_max_chars)


_hot_lock = asyncio.Lock()
_daily_lock = asyncio.Lock()


async def build_hot() -> str | None:
    async with _hot_lock:
        return await _load_hot()


async def _load_hot() -> str | None:
    cached = _hot_cache.get("hot")
    if cached is not None:
        return cached
    payload = await _fetch_json(HOT_TOPICS_PATH)
    if payload is None:
        return None
    items = _extract_hot(payload)
    if not items:
        return None
    text = _fmt_hot(items)
    _hot_cache.set("hot", text)
    return text


async def build_daily() -> tuple[str, str] | None:
    async with _daily_lock:
        return await _load_daily()


async def _load_daily() -> tuple[str, str] | None:
    """返回 (日报日期, 格式化文本)；源失败返回 None。"""
    cached = _daily_cache.get(_today_cn())
    if cached is not None:
        return cached
    payload = await _fetch_json(DAILY_PATH)
    if payload is None:
        return None
    report = _extract_daily(payload)
    if report is None:
        return None
    result = (str(report.get("date")), _fmt_daily(report))
    _daily_cache.set(result[0], result)
    return result


async def _push_daily(force: bool = False, *, expected_day: str | None = None) -> tuple[int, int, str]:
    """返回 (本次送达数, 待重试数, 描述)。无待处理目标时送达数为 -1。"""
    group_targets = [
        g
        for g in (plugin_config.ainews_groups or plugin_config.group_whitelist)
        if group_plugin_enabled_id(g, "ainews")
    ]
    targets = push_targets(group_targets, plugin_config.ainews_users)
    if not targets:
        return -1, 0, "没有推送目标：请配置 ainews_groups/ainews_users 或 group_whitelist"
    async with _delivery.lock:
        day = expected_day or _today_cn()
        if day != _today_cn():
            return -1, 0, "补发已跨日，停止发送"
        daily = await build_daily()
        if daily is None:
            return 0, len(targets), "日报源失败了，稍后再试"
        date, text = daily
        if not force and date != day:
            return 0, len(targets), f"AI 日报尚未更新（最新 {date}），稍后重试"
        pending = _delivery.pending(date, targets, force=force)
        if not pending:
            return -1, 0, "今天的日报已经推送过了"
        try:
            bot = get_bot()
        except Exception:
            return 0, len(pending), "没有已连接的 QQ，推送失败"
        ok = 0
        for target in pending:
            if day != _today_cn():
                break
            field, identifier = target
            if field == "group_id" and not group_plugin_enabled_id(identifier, "ainews"):
                continue
            api = "send_group_msg" if field == "group_id" else "send_private_msg"
            try:
                await bot.call_api(api, message=text, **{field: identifier})
            except Exception:
                logger.exception("日报推送失败：%s=%s", field, identifier)
            else:
                _delivery.complete(date, target)
                ok += 1
            await asyncio.sleep(1)
        return ok, len(pending) - ok, f"已推送到 {ok}/{len(pending)} 个目标"


async def push_daily(force: bool = False) -> str:
    return (await _push_daily(force))[2]


# 定时推送失败时每 30 分钟补发未送达目标，最多 3 次


async def _auto_push(retries: int = 0, report_day: str | None = None) -> None:
    await run_scheduled(
        scheduler, "ainews_retry", _auto_push, _push_daily, _today_cn, retries, report_day,
    )


def _register_job() -> None:
    register_daily(
        scheduler, plugin_config.ainews_time, "ainews_daily", _auto_push,
        retry_id="ainews_retry", today=_today_cn,
    )


_register_job()


ainews_cmd = on_command(
    "ainews",
    aliases={"AI热点", "ai热点"},
    rule=group_plugin_allowed("ainews"),
    priority=4,
    block=True,
)


@ainews_cmd.handle()
async def handle_ainews(event: MessageEvent, args: Message = CommandArg()):
    sub = str(args).strip()
    if sub == "日报":
        await send_notice(ainews_cmd, event, "⏳ 正在拿今日 AI 日报…")
        daily = await build_daily()
        if daily is None:
            await ainews_cmd.finish("日报源今天没拿到，稍后再试试吧")
        await send_reply(ainews_cmd, event, daily[1], plugin_config.reply_chunk_chars, quote=False)
        await ainews_cmd.finish()

    if sub == "push":
        if not is_superuser(event):
            await ainews_cmd.finish("只有管理员能手动推送")
        await send_notice(ainews_cmd, event, "⏳ 正在拿今日 AI 日报并推送，稍等一会儿…")
        await ainews_cmd.finish(await push_daily(force=True))

    await send_notice(ainews_cmd, event, "⏳ 正在拿 AI 热点榜…")
    hot = await build_hot()
    if hot is None:
        await ainews_cmd.finish("热点源今天没拿到，稍后再试试吧")
    await send_reply(ainews_cmd, event, hot, plugin_config.reply_chunk_chars, quote=False)
    await ainews_cmd.finish()
