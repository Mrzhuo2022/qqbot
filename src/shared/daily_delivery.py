"""定时推送的目标级送达记录，供新闻、日报和群聊晚报共用。"""

import asyncio
import datetime as dt
import logging
from collections.abc import Awaitable, Callable, Iterable
from itertools import chain

from nonebot import get_driver

from src.shared.storage import get_setting, remove_setting, set_setting
from src.shared.utils import parse_hhmm

logger = logging.getLogger("daily_delivery")
PUSH_RETRIES = 3
RETRY_DELAY_MIN = 30

Target = tuple[str, int]


def push_targets(groups: Iterable[int], users: Iterable[int] = ()) -> list[Target]:
    """保持配置顺序、去重。同一数字的群号与 QQ 号是不同的目标。"""
    return list(dict.fromkeys(chain(
        (("group_id", gid) for gid in groups),
        (("user_id", uid) for uid in users),
    )))


class DailyDelivery:
    def __init__(self, name: str):
        self.lock = asyncio.Lock()
        self._key = f"{name}:delivery"
        self._parts = f"{name}:parts"

    def _records(self) -> dict[str, list[str]]:
        saved = get_setting(self._key)
        if not isinstance(saved, dict):
            return {}
        return {date: targets for date, targets in saved.items() if isinstance(targets, list)}

    @staticmethod
    def _target_key(target: Target) -> str:
        field, identifier = target
        return f"{field}:{identifier}"

    def pending(self, date: str, targets: list[Target], *, force: bool) -> list[Target]:
        """在推送锁内筛出尚未处理的目标。"""
        if force:
            return targets
        completed = self._records().get(date, [])
        return [target for target in targets if self._target_key(target) not in completed]

    def _progress(self, day: str) -> dict:
        saved = get_setting(self._parts)
        if not isinstance(saved, dict) or saved.get("day") != day:
            return {}
        offsets = saved.get("offsets")
        return dict(offsets) if isinstance(offsets, dict) else {}

    def resume(self, day: str, target: Target, fingerprint: str) -> int:
        """只在日期、目标和正文都相同时恢复，不保存聊天或报告原文。"""
        saved = self._progress(day).get(self._target_key(target))
        if not isinstance(saved, dict) or saved.get("hash") != fingerprint:
            return 0
        offset = saved.get("offset")
        return offset if type(offset) is int and offset > 0 else 0

    def checkpoint(self, day: str, target: Target, fingerprint: str, offset: int) -> None:
        offsets = self._progress(day)
        offsets[self._target_key(target)] = {"hash": fingerprint, "offset": offset}
        set_setting(self._parts, {"day": day, "offsets": offsets})

    def clear_progress(self, day: str, target: Target) -> None:
        offsets = self._progress(day)
        if offsets.pop(self._target_key(target), None) is None:
            return
        if offsets:
            set_setting(self._parts, {"day": day, "offsets": offsets})
        else:
            remove_setting(self._parts)

    def complete(self, date: str, target: Target) -> None:
        """在推送锁内，确认一个目标后立即保存。保留最近七期，手动补发旧期也不覆盖新期。"""
        records = self._records()
        completed = records.get(date, [])
        key = self._target_key(target)
        if key not in completed:
            updated = {**records, date: [*completed, key]}
            set_setting(self._key, {day: updated[day] for day in sorted(updated)[-7:]})
        self.clear_progress(date, target)


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _save_attempt(retry_id: str, day: str, retries: int, due: dt.datetime) -> None:
    set_setting(f"retry:{retry_id}", {"day": day, "attempt": retries, "due": due.isoformat()})


def _schedule(scheduler, retry_id: str, callback, day: str, retries: int, due: dt.datetime):
    scheduler.add_job(
        callback, "date", run_date=due, args=[retries, day], id=retry_id,
        replace_existing=True, misfire_grace_time=None,
    )


def restore_retry(scheduler, retry_id: str, callback, day: str, *, enabled: bool) -> None:
    """启动时只重建仍在当日且仍启用的任务。过期的执行时间给协议端留出连接时间。"""
    key = f"retry:{retry_id}"
    saved = get_setting(key)
    if saved is None:
        return
    if not enabled or not isinstance(saved, dict) or saved.get("day") != day:
        remove_setting(key)
        return
    try:
        due = dt.datetime.fromisoformat(saved["due"])
        attempt = saved["attempt"]
        if due.utcoffset() is None or type(attempt) is not int or not 0 <= attempt <= PUSH_RETRIES:
            raise ValueError
    except (TypeError, ValueError, KeyError, OverflowError):
        logger.warning("%s 补发记录无效，跳过恢复", retry_id)
        remove_setting(key)
        return
    run_date = max(due, _utc_now() + dt.timedelta(seconds=15))
    _schedule(scheduler, retry_id, callback, day, attempt, run_date)
    logger.info("已恢复 %s 的 %s 推送任务", retry_id, day)


def register_daily(
    scheduler, when: str, job_id: str, callback, *, retry_id: str, today: Callable[[], str],
) -> None:
    parsed = parse_hhmm(when)

    @get_driver().on_startup
    async def restore() -> None:
        restore_retry(scheduler, retry_id, callback, today(), enabled=parsed is not None)

    if not parsed:
        if when.strip():
            logger.error("%s 时间应为 HH:MM 格式，未启用定时推送", job_id)
        return
    hour, minute = parsed
    scheduler.add_job(
        callback, "cron", hour=hour, minute=minute, id=job_id,
        replace_existing=True, misfire_grace_time=3600,
    )
    logger.info("%s 定时任务已注册：每天 %02d:%02d", job_id, hour, minute)


async def run_scheduled(
    scheduler, retry_id: str, callback, push: Callable[..., Awaitable[tuple[int, int, str]]],
    today: Callable[[], str], retries: int, report_day: str | None,
) -> None:
    """重试只属于首次触发的日期，跨日不再补发或写入下一期账本。"""
    day = report_day or today()
    key = f"retry:{retry_id}"
    if day != today():
        saved = get_setting(key)
        if isinstance(saved, dict) and saved.get("day") == day:
            remove_setting(key)
        logger.warning("%s 的 %s 补发已跨日，未发送的目标不再补发", retry_id, day)
        return
    # 首次推送中途退出也可恢复。已送达的目标由 DailyDelivery 逐个去重。
    _save_attempt(retry_id, day, retries, _utc_now())
    try:
        _, failed, msg = await push(expected_day=day)
    except Exception:
        logger.exception("%s 推送中断", retry_id)
        failed, msg = 1, "本次推送发生异常"
    logger.info("%s %s：%s", retry_id, day, msg)
    if failed and retries < PUSH_RETRIES and day == today():
        due = _utc_now() + dt.timedelta(minutes=RETRY_DELAY_MIN)
        _save_attempt(retry_id, day, retries + 1, due)
        _schedule(scheduler, retry_id, callback, day, retries + 1, due)
    else:
        remove_setting(key)
