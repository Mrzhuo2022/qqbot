"""群聊上下文共享缓冲测试（临时库，覆盖隔离/持久化）。"""

from datetime import datetime, timedelta

import pytest

from src.shared import chat_store, group_context
from src.shared.config import plugin_config


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path):
    """每个测试指向独立的临时库，并清空内存缓存。"""
    group_context.init(tmp_path / "ctx.db")
    yield


def test_append_and_recent():
    group_context.clear(1)
    group_context.append(1, "小明", "今天天气不错")
    group_context.append(1, "小红", "晚上吃火锅")
    assert group_context.recent(1, 5) == ["小明：今天天气不错", "小红：晚上吃火锅"]


def test_recent_caps_at_n():
    for i in range(10):
        group_context.append(2, f"u{i}", f"msg{i}")
    recent = group_context.recent(2, 3)
    assert recent == ["u7：msg7", "u8：msg8", "u9：msg9"]


def test_recent_zero_or_empty_group():
    assert group_context.recent(99, 5) == []
    assert group_context.recent(99, 0) == []


def test_append_truncates_long_text():
    group_context.append(3, "小明", "长" * 500)
    item = group_context.recent(3, 1)[0]
    assert len(item) <= 100 + len("小明：")


def test_append_sanitizes_speaker_name():
    """名片带 CQ 码/换行时进缓冲前洗掉（缓冲内容会拼进提示词）。"""
    group_context.append(4, "[CQ:at,qq=all]张\n三", "内容")
    assert group_context.recent(4, 1)[0] == "张 三：内容"


def test_append_all_dirty_name_falls_back():
    """洗完只剩空串的名字兜底成「某人」，不出「：内容」这种残行。"""
    group_context.append(5, "[CQ:at,qq=all]", "内容")
    assert group_context.recent(5, 1)[0] == "某人：内容"


def test_buffers_are_isolated_per_group():
    group_context.append(10, "A", "hello")
    assert group_context.recent(11, 5) == []


def test_survives_restart(tmp_path):
    """重启（内存缓存清空）后从库里懒加载回来。"""
    group_context.append(7, "小明", "重启前的消息")
    group_context.init(tmp_path / "ctx.db")  # 模拟重启：清内存、重连同一个库
    assert group_context.recent(7, 5) == ["小明：重启前的消息"]


def test_clear_wipes_memory_and_disk():
    group_context.append(8, "小明", "会话内容")
    group_context.clear(8)
    group_context.init()  # 再清一次内存，确认磁盘上也没了
    assert group_context.recent(8, 5) == []


def test_buffer_caps_at_maxlen():
    for i in range(group_context.MAXLEN + 10):
        group_context.append(9, "u", f"m{i}")
    lines = group_context.recent(9, group_context.MAXLEN + 5)
    assert len(lines) == group_context.MAXLEN
    assert lines[-1] == f"u：m{group_context.MAXLEN + 9}"


@pytest.fixture
def clock(monkeypatch):
    class Clock(datetime):
        current = datetime(2026, 11, 1, 12)

        @classmethod
        def now(cls):
            return cls.current

    monkeypatch.setattr(chat_store, "datetime", Clock)
    return Clock


def test_prune_evicts_persisted_and_cached_group_lines(monkeypatch, clock):
    # 保留更长的读取 TTL，单独验证调用 prune() 清库时也清理缓存。
    monkeypatch.setattr(plugin_config, "llm_history_ttl_days", 30)
    group_context.append(1, "旧用户", "清理前")
    clock.current += timedelta(days=15)
    group_context.append(2, "新用户", "仍在保留期")

    assert chat_store.prune(14) == 1
    assert group_context.recent(1, 5) == []
    assert group_context.recent(2, 5) == ["新用户：仍在保留期"]
    group_context.append(1, "新用户", "清理后")
    group_context.init()
    assert group_context.recent(1, 5) == ["新用户：清理后"]


@pytest.mark.parametrize("restart", [False, True])
def test_expired_group_lines_not_read_or_carried_into_new_messages(monkeypatch, clock, restart):
    monkeypatch.setattr(plugin_config, "llm_history_ttl_days", 14)
    monkeypatch.setattr(chat_store, "_maybe_prune", lambda: None)
    group_context.append(1, "旧用户", "先读再写")
    group_context.append(2, "旧用户", "直接追加")
    clock.current += timedelta(days=15)
    if restart:
        group_context.init()

    assert group_context.recent(1, 5) == []
    group_context.append(1, "新用户", "新消息")
    group_context.append(2, "新用户", "新消息")
    group_context.init()
    assert group_context.recent(1, 5) == ["新用户：新消息"]
    assert group_context.recent(2, 5) == ["新用户：新消息"]


def test_group_ttl_disabled_keeps_history(monkeypatch, clock):
    monkeypatch.setattr(plugin_config, "llm_history_ttl_days", 0)
    group_context.append(1, "用户", "旧消息")
    clock.current += timedelta(days=100)
    group_context.append(1, "用户", "新消息")
    assert group_context.recent(1, 5) == ["用户：旧消息", "用户：新消息"]


def test_forget_author_removes_only_their_structured_group_messages():
    group_context.append(1, "同名", "用户甲", user_id=1, message_id=1, timestamp=100)
    group_context.append(1, "同名", "用户乙", user_id=2, message_id=2, timestamp=101)
    group_context.append(2, "甲", "用户甲在另一群", user_id=1, message_id=3, timestamp=102)
    assert chat_store.forget_group_author(1) == 2
    assert group_context.recent(1, 10) == ["同名：用户乙"]
    assert group_context.recent(2, 10) == []
    group_context.init()
    assert group_context.recent(1, 10, since_ts=100) == ["同名：用户乙"]
