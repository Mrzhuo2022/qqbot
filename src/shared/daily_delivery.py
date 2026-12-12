"""定时推送的目标级送达记录，供新闻、日报和群聊晚报共用。"""

import asyncio
import datetime as dt
import logging
from collections.abc import Awaitable, Callable, Iterable
from itertools import chain

from src.shared.storage import get_setting, set_setting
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

    def complete(self, date: str, target: Target) -> None:
        """在推送锁内，确认一个目标后立即保存。保留最近七期，手动补发旧期也不覆盖新期。"""
        records = self._records()
        completed = records.get(date, [])
        key = self._target_key(target)
        if key in completed:
            return
        updated = {**records, date: [*completed, key]}
        set_setting(self._key, {day: updated[day] for day in sorted(updated)[-7:]})


def register_daily(scheduler, when: str, job_id: str, callback) -> None:
    parsed = parse_hhmm(when)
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
    if day != today():
        logger.warning("%s 的 %s 补发已跨日，未发送的目标不再补发", retry_id, day)
        return
    try:
        _, failed, msg = await push(expected_day=day)
    except Exception:
        logger.exception("%s 推送中断", retry_id)
        failed, msg = 1, "本次推送发生异常"
    logger.info("%s %s：%s", retry_id, day, msg)
    if failed and retries < PUSH_RETRIES and day == today():
        scheduler.add_job(
            callback, "date",
            run_date=dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=RETRY_DELAY_MIN),
            args=[retries + 1, day], id=retry_id, replace_existing=True, misfire_grace_time=1800,
        )
