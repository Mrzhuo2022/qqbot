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
        monkeypatch.setattr(plugin, "_today_cn", lambda: REPORT_DAY)
        monkeypatch.setattr(plugin, "build_daily", AsyncMock(return_value=(REPORT_DAY, "日报")))
    else:
        monkeypatch.setattr(plugin, "_today", lambda: REPORT_DAY)
        if name == "digest":
            async def build_digest(bot, gid, *, day):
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

@pytest.mark.parametrize(("plugin", "callback", "push", "today"), [
    (group_digest, "_auto_digest", "_push_digest", "_today"),
    (daily_news, "_auto_push", "_push_news", "_today"),
    (ainews, "_auto_push", "_push_daily", "_today_cn"),
    (hndaily, "_auto_push", "_push_daily", "_today_cn"),
])
def test_retry_must_not_touch_tomorrows_ledger(monkeypatch, plugin, callback, push, today):
    first = AsyncMock(return_value=(1, 1, "稍后再试"))
    monkeypatch.setattr(plugin, push, first)
    monkeypatch.setattr(plugin, today, lambda: REPORT_DAY)
    scheduled = []
    monkeypatch.setattr(plugin.scheduler, "add_job", lambda fn, *a, **k: scheduled.append((fn, k)))
    asyncio.run(getattr(plugin, callback)(retries=2))
    fn, options = scheduled.pop()
    assert options["args"] == [3, REPORT_DAY]
    monkeypatch.setattr(plugin, today, lambda: "2026-11-12")
    asyncio.run(fn(*options["args"]))
    first.assert_awaited_once_with(expected_day=REPORT_DAY)
    assert not scheduled


def test_midnight_during_digest_generation(monkeypatch, tmp_path):
    day = REPORT_DAY
    store = storage.JsonStore(tmp_path / "settings.json")
    monkeypatch.setattr(storage, "_settings_store", store)
    monkeypatch.setattr(plugin_config, "digest_groups", [1, 2])
    monkeypatch.setattr(group_digest, "_today", lambda: day)
    bot = AsyncMock()
    monkeypatch.setattr(group_digest, "get_bot", lambda: bot)

    async def crosses_midnight(bot, gid, *, day):
        assert day == REPORT_DAY
        monkeypatch.setattr(group_digest, "_today", lambda: "2026-11-12")
        return None, "quiet"

    monkeypatch.setattr(group_digest, "build_digest", crosses_midnight)
    asyncio.run(group_digest._push_digest())
    assert store.data == {}
    monkeypatch.setattr(group_digest, "build_digest", AsyncMock(return_value=("新晚报", "ok")))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert asyncio.run(group_digest._push_digest())[:2] == (2, 0)
    assert store.get("digest:delivery") == {"2026-11-12": ["group_id:1", "group_id:2"]}


def test_early_ai_preview_cannot_suppress_today(monkeypatch, tmp_path):
    store = storage.JsonStore(tmp_path / "s.json")
    monkeypatch.setattr(storage, "_settings_store", store)
    monkeypatch.setattr(plugin_config, "ainews_groups", [12])
    monkeypatch.setattr(plugin_config, "ainews_users", [])
    monkeypatch.setattr(ainews, "_today_cn", lambda: REPORT_DAY)
    monkeypatch.setattr(ainews._daily_cache, "_data", {})
    fetch = AsyncMock(side_effect=[
        {"report": {"date": "2026-11-10"}}, {"report": {"date": "2026-11-10"}},
        {"report": {"date": REPORT_DAY}},
    ])
    bot = AsyncMock()
    monkeypatch.setattr(ainews, "_fetch_json", fetch)
    monkeypatch.setattr(ainews, "get_bot", lambda: bot)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    assert asyncio.run(ainews.build_daily())[0] == "2026-11-10"
    assert asyncio.run(ainews._push_daily())[:2] == (0, 1)
    bot.call_api.assert_not_awaited()
    assert asyncio.run(ainews._push_daily())[:2] == (1, 0)
    assert store.get("ainews:delivery") == {REPORT_DAY: ["group_id:12"]}


def test_news_rejects_stale_and_coalesces_concurrent_fetch(monkeypatch):
    monkeypatch.setattr(daily_news, "_today", lambda: REPORT_DAY)
    monkeypatch.setattr(daily_news._digest_cache, "_data", {})
    monkeypatch.setattr(daily_news, "_build_lock", asyncio.Lock())
    monkeypatch.setattr(plugin_config, "daily_news_intro", False)
    calls = []

    async def fetch():
        await asyncio.sleep(0)
        calls.append(1)
        return ("2026-11-10" if len(calls) == 1 else REPORT_DAY, ["内容"], "")

    async def run():
        assert await daily_news.build_digest() is None
        return await asyncio.gather(*(daily_news.build_digest() for _ in range(5)))

    monkeypatch.setattr(daily_news, "_fetch_news", fetch)
    assert all(REPORT_DAY in text for text in asyncio.run(run()))
    assert len(calls) == 2


@pytest.mark.parametrize("failure", [False, True])
def test_hn_fallback_full_text_and_delivery_mark(monkeypatch, tmp_path, failure):
    store = storage.JsonStore(tmp_path / "s.json")
    monkeypatch.setattr(storage, "_settings_store", store)
    monkeypatch.setattr(plugin_config, "hndaily_groups", [12])
    monkeypatch.setattr(plugin_config, "hndaily_users", [])
    monkeypatch.setattr(plugin_config, "reply_chunk_chars", 1000)
    monkeypatch.setattr(hndaily, "_today_cn", lambda: REPORT_DAY)
    nodes = ["标题", "正文" * 2200, "https://example.test/end"]
    monkeypatch.setattr(hndaily, "build_latest", lambda: (REPORT_DAY, nodes))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    parts = []

    class Bot:
        self_id = "999"

        async def call_api(self, api, **data):
            if "forward" in api or (failure and len(parts) == 2):
                raise RuntimeError("模拟发送失败")
            parts.append(data["message"])

    monkeypatch.setattr(hndaily, "get_bot", Bot)
    result = asyncio.run(hndaily._push_daily())
    if failure:
        assert result[:2] == (0, 1) and not store.data
    else:
        assert result[:2] == (1, 0)
        assert "".join(parts) == "\n\n".join(nodes)
        assert max(map(len, parts)) <= 1000


def test_hn_does_not_continue_fallback_after_midnight(monkeypatch, tmp_path):
    store = storage.JsonStore(tmp_path / "s.json")
    monkeypatch.setattr(storage, "_settings_store", store)
    monkeypatch.setattr(plugin_config, "hndaily_groups", [12])
    monkeypatch.setattr(plugin_config, "hndaily_users", [])
    monkeypatch.setattr(plugin_config, "reply_chunk_chars", 10)
    monkeypatch.setattr(hndaily, "_today_cn", lambda: REPORT_DAY)
    monkeypatch.setattr(hndaily, "build_latest", lambda: (REPORT_DAY, ["头条" * 60]))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    parts = []

    class Bot:
        self_id = "999"

        async def call_api(self, api, **data):
            if "forward" in api:
                raise RuntimeError("协议端未支持合并转发")
            parts.append(data["message"])
            monkeypatch.setattr(hndaily, "_today_cn", lambda: "2026-11-12")

    monkeypatch.setattr(hndaily, "get_bot", Bot)
    assert asyncio.run(hndaily._push_daily())[:2] == (0, 1)
    assert len(parts) == 1 and not store.data


def test_explicit_push_groups_are_subject_to_whitelist_and_runtime_switch(tmp_path, monkeypatch):
    store = storage.JsonStore(tmp_path / "state.json")
    monkeypatch.setattr(storage, "_settings_store", store)
    monkeypatch.setattr(plugin_config, "group_whitelist", [11, 22])
    monkeypatch.setattr(plugin_config, "daily_news_groups", [11, 22, 33])
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    bot = AsyncMock()
    monkeypatch.setattr(daily_news, "get_bot", lambda: bot)

    async def build():
        storage.set_group_plugin_id(22, "news", False)
        return "新闻内容"

    monkeypatch.setattr(daily_news, "build_digest", build)
    asyncio.run(daily_news._push_news(force=True))
    bot.call_api.assert_awaited_once_with("send_group_msg", group_id=11, message="新闻内容")
