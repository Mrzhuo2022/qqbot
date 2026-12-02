"""定时推送的目标级送达记录，供新闻、日报和群聊晚报共用。"""

import asyncio
from collections.abc import Iterable
from itertools import chain

from src.shared.storage import get_setting, set_setting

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
