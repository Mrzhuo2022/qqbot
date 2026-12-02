"""四种定时推送使用真实临时账本，验证部分成功、补发与强制重发。"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from src.plugins import ainews, daily_news, group_digest, hndaily
from src.shared import storage
from src.shared.config import plugin_config

REPORT_DAY = "2026-11-11"


@pytest.mark.parametrize(("plugin", "name", "group_option", "user_option"), [
    (daily_news, "news", "daily_news_groups", None),
    (ainews, "ainews", "ainews_groups", "ainews_users"),
    (hndaily, "hndaily", "hndaily_groups", "hndaily_users"),
    (group_digest, "digest", "digest_groups", None),
])
def test_auto_push_retries_only_pending_targets(
    monkeypatch, tmp_path, plugin, name, group_option, user_option,
):
    settings = tmp_path / "settings.json"
    monkeypatch.setattr(storage, "_settings_store", storage.JsonStore(settings))
    monkeypatch.setattr(plugin, "group_plugin_enabled_id", lambda *_: True)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    groups = [111, 111, 222]
    if name == "digest":
        groups.append(333)
    monkeypatch.setattr(plugin_config, group_option, groups)
    if user_option:
        monkeypatch.setattr(plugin_config, user_option, [111])

    builds = []
    if name == "hndaily":
        monkeypatch.setattr(plugin, "_today_cn", lambda: REPORT_DAY)
        monkeypatch.setattr(plugin, "build_latest", lambda: (REPORT_DAY, ["日报"]))
    elif name == "ainews":
        monkeypatch.setattr(plugin, "build_daily", AsyncMock(return_value=(REPORT_DAY, "日报")))
    else:
        monkeypatch.setattr(plugin, "_today", lambda: REPORT_DAY)
        if name == "digest":
            async def build_digest(bot, gid):
                builds.append(gid)
                return (None, "quiet") if gid == 333 else ("晚报", "ok")

            monkeypatch.setattr(plugin, "build_digest", build_digest)
        else:
            monkeypatch.setattr(plugin, "build_digest", AsyncMock(return_value="新闻"))

    failing = ("user_id", 111) if user_option else ("group_id", 222)
    called = []
    persisted_before_failure = []
    first_pass = True

    class Bot:
        self_id = "10000"

        async def call_api(self, api, **kwargs):
            field = "group_id" if "group_id" in kwargs else "user_id"
            target = (field, kwargs[field])
            called.append(target)
            if first_pass and target == failing:
                on_disk = storage.JsonStore(settings).get(f"{name}:delivery", {})
                persisted_before_failure.append("group_id:111" in on_disk.get(REPORT_DAY, []))
                raise RuntimeError("此目标暂时不可达")

    monkeypatch.setattr(plugin, "get_bot", Bot)
    scheduled = []

    def add_job(fn, trigger, **kwargs):
        assert trigger == "date"
        assert kwargs["run_date"].utcoffset() is not None
        scheduled.append((fn, kwargs["args"]))

    monkeypatch.setattr(plugin.scheduler, "add_job", add_job)
    auto_push = plugin._auto_digest if name == "digest" else plugin._auto_push

    async def run():
        nonlocal first_pass
        await auto_push()
        assert len(scheduled) == 1
        assert called.count(("group_id", 111)) == 1
        assert persisted_before_failure and all(persisted_before_failure)
        ledger = storage.JsonStore(settings)
        field, identifier = failing
        assert f"{field}:{identifier}" not in ledger.get(f"{name}:delivery")[REPORT_DAY]

        # 模拟重启后的账本读取，再执行补发任务。
        monkeypatch.setattr(storage, "_settings_store", ledger)
        first_pass = False
        called.clear()
        builds.clear()
        fn, args = scheduled.pop()
        await fn(*args)
        assert called == [failing]
        if name == "digest":
            assert builds == [222]
        assert scheduled == []

        await auto_push()  # 全部处理完成，同一期不重复发送
        assert called == [failing]
        assert scheduled == []

        called.clear()
        push = getattr(plugin, f"push_{name}", None) or plugin.push_daily
        await push(force=True)
        expected = [("group_id", 111), ("group_id", 222)]
        if user_option:
            expected.append(("user_id", 111))
        assert called == expected

    asyncio.run(run())


def test_parallel_pushes_do_not_duplicate_a_delivery(monkeypatch, tmp_path):
    monkeypatch.setattr(storage, "_settings_store", storage.JsonStore(tmp_path / "settings.json"))
    monkeypatch.setattr(plugin_config, "daily_news_groups", [111])
    monkeypatch.setattr(daily_news, "group_plugin_enabled_id", lambda *_: True)
    monkeypatch.setattr(daily_news, "build_digest", AsyncMock(return_value="新闻"))
    yield_to_loop = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    async def run():
        started, release = asyncio.Event(), asyncio.Event()
        bot = AsyncMock()

        async def send(*args, **kwargs):
            started.set()
            await release.wait()

        bot.call_api.side_effect = send
        monkeypatch.setattr(daily_news, "get_bot", lambda: bot)
        first = asyncio.create_task(daily_news._push_news())
        await asyncio.wait_for(started.wait(), timeout=1)
        second = asyncio.create_task(daily_news._push_news())
        await yield_to_loop(0)
        release.set()
        first_result, second_result = await asyncio.gather(first, second)
        assert first_result[:2] == (1, 0)
        assert second_result[:2] == (-1, 0)
        bot.call_api.assert_awaited_once()

    asyncio.run(run())
