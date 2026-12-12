"""仅在临时库中检查升级、恢复、并发清理与配置边界。"""

import asyncio
import datetime as dt
import sqlite3
from contextlib import closing
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import ValidationError

from src.migrate_legacy import migrate
from src.plugins import remind
from src.shared import chat_store, config, group_context, llm, memory, storage
from src.shared.config import plugin_config
from src.shared.rate_limit import RateLimiter, check_all


def test_reschedule_keeps_legacy_and_unknown_records(tmp_path, monkeypatch):
    store = storage.JsonStore(tmp_path / "settings.json")
    monkeypatch.setattr(storage, "_settings_store", store)
    now = remind._now().replace(microsecond=0)
    future = now + dt.timedelta(hours=4)
    legacy = future.astimezone().replace(tzinfo=None)
    bad = {"id": 3, "due": future.isoformat()}
    base = {"uid": 1, "text": "提醒"}
    store.set(
        "reminders",
        [
            dict(base, id=1, due=legacy.isoformat()),
            dict(base, id=2, due=future.isoformat()),
            bad,
            dict(base, id=4, due=(now - dt.timedelta(hours=2)).isoformat()),
        ],
    )
    mock = Mock()
    monkeypatch.setattr(remind.scheduler, "add_job", mock)
    remind._reschedule_all()
    first = store.path.read_bytes()
    assert [r["id"] for r in store.get("reminders")] == [1, 2, 3]
    assert store.get("reminders")[0]["due"] == future.isoformat()
    assert store.get("reminders")[-1] == bad
    remind._reschedule_all()
    assert first == store.path.read_bytes()
    remind._save(remind._load())
    assert store.get("reminders")[-1] == bad
    assert mock.call_count == 4
    assert all(call.kwargs["run_date"] == future for call in mock.call_args_list)


@pytest.mark.parametrize("off", [True, False])
def test_reminder_rechecks_group_at_delivery(tmp_path, monkeypatch, off):
    store = storage.JsonStore(tmp_path / "settings.json")
    monkeypatch.setattr(storage, "_settings_store", store)
    store.set(
        "reminders", [{"id": 1, "gid": 10, "uid": 15, "text": "测试", "due": "2026-12-12T09:00:00"}]
    )
    monkeypatch.setattr(plugin_config, "group_whitelist", [10] if off else [11])
    if off:
        storage.set_group_plugin_id(10, "remind", False)
    get_bot = Mock()
    monkeypatch.setattr(remind, "get_bot", get_bot)
    asyncio.run(remind._fire(1))
    get_bot.assert_not_called()
    assert store.get("reminders") == []


@pytest.mark.parametrize("include_facts", [False, True])
def test_legacy_import_empty_only_and_scoped(tmp_path, include_facts):
    with closing(sqlite3.connect(tmp_path / "chat.db")) as old:
        old.executescript("""
        CREATE TABLE sessions(key,updated_at,messages,summary);
        INSERT INTO sessions VALUES ('g:42:7','2026-12-01','[]','一条摘要');
        """)
    with closing(sqlite3.connect(tmp_path / "memory.db")) as old:
        old.executescript("""
        CREATE TABLE members(user_id,nickname,first_seen,last_seen,chat_count);
        CREATE TABLE facts(id,user_id,fact,created_at);
        CREATE TABLE activity(group_id,user_id,day,msgs,nickname);
        INSERT INTO members VALUES (7,'甲','','',1);
        INSERT INTO facts VALUES (1,7,'旧事实','2025-01-01');
        INSERT INTO activity VALUES (42,7,'2025-01-01',2,'甲');
        """)
    expected = {"会话": 1, "档案": 1, "活跃": 1}
    if include_facts:
        expected["私聊事实"] = 1
    assert migrate(tmp_path, private_facts=include_facts) == expected
    assert "会话" not in migrate(tmp_path, private_facts=True)
    memory.init(tmp_path / "memory.sqlite3")
    assert memory.get_profile(7)["facts"] == (["旧事实"] if include_facts else [])
    assert not memory.get_facts(7, 42)


def test_fact_order_and_eviction_on_frozen_clock(tmp_path, monkeypatch):
    class Frozen(dt.datetime):
        @classmethod
        def now(cls):
            return cls(2026, 12, 12)

    monkeypatch.setattr(memory, "datetime", Frozen)
    memory.init(tmp_path / "memory.db")
    memory.add_facts(1, ["住在深圳", "喜欢米粉"])
    old = memory.get_facts(1)[-1]
    memory.apply_fact_ops(1, [], [(old, "住在广州")], [])
    memory.add_facts(1, ["喜欢牛肉"], max_facts=2)
    assert memory.get_profile(1)["facts"] == ["喜欢牛肉", "住在广州"]


def test_queue_drops_pre_reset_calls(tmp_path, monkeypatch):
    chat_store.init(tmp_path / "chat.db")
    monkeypatch.setattr(plugin_config, "llm_api_key", "fake")
    call = AsyncMock()
    monkeypatch.setattr(llm, "_call_channel", call)

    async def run():
        ticket = llm.begin_session("g:1:2")
        async with ticket.session.lock:
            waiting = asyncio.create_task(llm.llm_chat("sys", "old", key=ticket.key, ticket=ticket))
            await asyncio.sleep(0)
            llm.reset_history(ticket.key)
        with pytest.raises(llm.SessionCleared):
            await waiting
        call.assert_not_awaited()

    asyncio.run(run())


def test_batched_context_order_and_disable(tmp_path, monkeypatch):
    group_context.init(tmp_path / "chat.db")
    write = Mock(wraps=chat_store._write_group_lines)
    monkeypatch.setattr(chat_store, "_write_group_lines", write)

    async def run():
        return await asyncio.gather(
            *(group_context.collect(1, "甲", str(i), message_id=i) for i in [0, 1, 1, 2, 3])
        )

    assert asyncio.run(run()) == [True, True, False, True, True]
    assert group_context.recent(1, 4) == [f"甲：{i}" for i in range(4)]
    assert write.call_count == 1
    monkeypatch.setattr(plugin_config, "group_context_enabled", False)
    assert group_context.recent(1, 2) == []
    assert not group_context.append(1, "甲", "不保存")
    assert asyncio.run(group_context.collect(1, "甲", "不保存"))
    assert write.call_count == 1


def test_model_channel_config(monkeypatch):
    for k, v in {
        "llm_api_key": "main",
        "llm_base_url": "https://model.test/v1",
        "llm_fallback_model": "other",
        "llm_fallback_api_key": "alternate",
        "llm_fallback_base_url": "",
        "llm_vision_model": "vision",
        "llm_vision_api_key": "",
        "llm_vision_base_url": "https://other.test/v1",
    }.items():
        monkeypatch.setattr(plugin_config, k, v)
    assert llm._pick_order(False) == ["main"]
    assert not llm.vision_ready()
    with pytest.raises(RuntimeError):
        llm._get_client(vision=True)
    with pytest.raises(RuntimeError):
        llm._get_fallback_client()
    monkeypatch.setattr(plugin_config, "llm_vision_base_url", "https://model.test:443/other")
    assert config.vision_key() == "main"
    monkeypatch.setattr(plugin_config, "llm_vision_base_url", "http://model.test/other")
    assert not config.vision_key()
    monkeypatch.setattr(plugin_config, "llm_vision_api_key", "vision-key")
    assert config.vision_key() == "vision-key"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"llm_vision_base_url": "file:///tmp"},
        {"reply_chunk_chars": 0},
        {"image_gen_queue_size": -1},
        {"proactive_chance": 1.5},
        {"llm_timeout": -1},
    ],
)
def test_invalid_config_fails_early(kwargs):
    with pytest.raises(ValidationError):
        config.Config(**kwargs)


def test_group_rate_failure_does_not_charge_member():
    group, member = RateLimiter(1, 60), RateLimiter(1, 60)
    assert group.check(1)
    assert not check_all((member, 2), (group, 1))
    assert member.check(2)


def test_context_flush_waits_for_cancelled_collectors(monkeypatch, tmp_path):
    import threading

    group_context.init(tmp_path / "chat.db")
    original = chat_store.append_group_batch
    release = threading.Event()

    async def run():
        loop = asyncio.get_running_loop()
        writing = asyncio.Event()

        def blocked(*args):
            loop.call_soon_threadsafe(writing.set)
            assert release.wait(3)
            return original(*args)

        monkeypatch.setattr(chat_store, "append_group_batch", blocked)
        collect = asyncio.create_task(group_context.collect(1, "甲", "旧记录"))
        try:
            await asyncio.wait_for(writing.wait(), 3)
            collect.cancel()
            with pytest.raises(asyncio.CancelledError):
                await collect
            flush = asyncio.create_task(group_context.flush())
            await asyncio.sleep(0)
            assert not flush.done()
        finally:
            release.set()
        await asyncio.wait_for(flush, 3)
        assert group_context.recent(1, 1) == ["甲：旧记录"]
        group_context.clear(1)
        assert group_context.recent(1, 1) == []

    asyncio.run(run())


def test_memory_schema_upgrade_preserves_existing_facts(tmp_path):
    path = tmp_path / "memory.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("""
        CREATE TABLE facts (
            id INTEGER PRIMARY KEY, user_id INTEGER, group_id INTEGER, fact TEXT,
            created_at TEXT, updated_at TEXT, version INTEGER DEFAULT 1,
            UNIQUE(user_id, group_id, fact)
        );
        INSERT INTO facts VALUES (1,7,42,'旧记录','2025-01-01','2025-01-01',1);
        """)
    memory.init(path)
    memory.add_facts(7, ["新记录"], group_id=42)
    memory.init(path)
    assert [f.text for f in memory.get_facts(7, 42)] == ["新记录", "旧记录"]


def test_temporary_read_error_never_replaces_settings(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    original = b'{"reminders": []}'
    path.write_bytes(original)
    with monkeypatch.context() as patch:
        patch.setattr(type(path), "read_text", Mock(side_effect=PermissionError("busy")))
        with pytest.raises(PermissionError):
            storage.JsonStore(path)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob("*.corrupt"))


def test_failed_settings_save_does_not_change_memory_or_disk(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    store = storage.JsonStore(path)
    store.set("count", 1)
    monkeypatch.setattr(type(path), "replace", Mock(side_effect=OSError("busy")))
    with pytest.raises(OSError):
        store.set("count", 2)
    assert store.get("count") == 1
    assert storage.JsonStore(path).get("count") == 1
