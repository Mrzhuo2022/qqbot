"""会话存储 SQLite 层测试，覆盖隔离、持久化和清理。"""

import src.shared.chat_store as chat_store
from src.shared import group_context
from src.shared.config import plugin_config


def test_session_roundtrip(tmp_path):
    chat_store.init(tmp_path / "chat.db")
    assert chat_store.load_session("g:1:100") == []

    msgs = [{"role": "user", "content": "你好"}, {"role": "assistant", "content": "嗨"}]
    chat_store.save_session("g:1:100", msgs)
    chat_store.save_session("p:200:200", [{"role": "user", "content": "在吗"}])

    assert chat_store.load_session("g:1:100") == msgs
    assert chat_store.session_count() == 2


def test_sessions_isolated_by_key(tmp_path):
    """不同群、群与私聊之间的历史互不可见。"""
    chat_store.init(tmp_path / "chat.db")
    chat_store.save_session("g:1:100", [{"role": "user", "content": "群1的话"}])
    chat_store.save_session("g:2:100", [{"role": "user", "content": "群2的话"}])
    chat_store.save_session("p:100:100", [{"role": "user", "content": "私聊的话"}])

    assert chat_store.load_session("g:1:100") == [{"role": "user", "content": "群1的话"}]
    assert "群1" not in chat_store.load_session("g:2:100")[0]["content"]
    assert "群" not in chat_store.load_session("p:100:100")[0]["content"]


def test_save_session_upserts_single_row(tmp_path):
    """重复保存同一会话是覆盖而不是新增，行数不膨胀。"""
    chat_store.init(tmp_path / "chat.db")
    for i in range(5):
        chat_store.save_session("g:1:100", [{"role": "user", "content": f"m{i}"}])
    assert chat_store.session_count() == 1
    assert chat_store.load_session("g:1:100") == [{"role": "user", "content": "m4"}]


def test_delete_session_and_prefix(tmp_path):
    chat_store.init(tmp_path / "chat.db")
    for key in ("g:1:100", "g:1:200", "g:2:100", "p:1:1"):
        chat_store.save_session(key, [])

    assert chat_store.delete_sessions("g:1:") == 2
    assert chat_store.session_count() == 2

    chat_store.delete_session("p:1:1")
    assert chat_store.session_count() == 1
    assert chat_store.load_session("p:1:1") == []


def test_prune_removes_stale_rows(tmp_path):
    chat_store.init(tmp_path / "chat.db")
    chat_store.save_session("g:1:100", [])
    group_context.append(1, "a", "hi", user_id=1, timestamp=1)
    # 手工把 updated_at 改旧来模拟"过期"
    with chat_store._lock:
        chat_store._db().execute(
            "UPDATE sessions SET updated_at='2020-01-01T00:00:00'"
        )
        chat_store._db().execute(
            "UPDATE group_context SET updated_at='2020-01-01T00:00:00'"
        )
        chat_store._db().commit()

    assert chat_store.prune(14) == 2
    assert chat_store.session_count() == 0
    assert chat_store.load_group_lines(1) == []


def test_expired_session_and_summary_are_invisible_before_prune(monkeypatch, tmp_path):
    chat_store.init(tmp_path / "chat.db")
    monkeypatch.setattr(plugin_config, "llm_history_ttl_days", 14)
    key = "p:1:1"
    chat_store.save_session(key, [{"role": "user", "content": "旧内容"}], "旧摘要")
    with chat_store._lock, chat_store._db() as db:
        db.execute("UPDATE sessions SET updated_at='2000-01-01T00:00:00' WHERE key=?", (key,))
    assert chat_store.load_session_full(key) == ([], "")
    assert not chat_store.update_session_compaction(
        key, "旧摘要", [{"role": "user", "content": "旧内容"}], "不应写回",
    )
    chat_store.save_session(key, [{"role": "user", "content": "新内容"}])
    assert chat_store.load_session_full(key) == ([{"role": "user", "content": "新内容"}], "")


def test_group_lines_roundtrip(tmp_path):
    chat_store.init(tmp_path / "chat.db")
    assert chat_store.load_group_lines(42) == []

    group_context.append(42, "a", "你好", user_id=1, timestamp=1)
    group_context.append(42, "b", "吃了吗", user_id=2, timestamp=2)
    chat_store.init(tmp_path / "chat.db")
    assert chat_store.load_group_lines(42) == ["a：你好", "b：吃了吗"]
    chat_store.delete_group_lines(42)
    assert chat_store.load_group_lines(42) == []


def test_summary_roundtrip(tmp_path):
    """滚动摘要随会话存取，可显式清空。"""
    chat_store.init(tmp_path / "chat.db")
    msgs = [{"role": "user", "content": "我在准备考研"}]
    chat_store.save_session("g:1:100", msgs, "用户在准备考研，目标院校未定")

    history, summary = chat_store.load_session_full("g:1:100")
    assert history == msgs
    assert summary == "用户在准备考研，目标院校未定"
    assert chat_store.load_session("g:1:100") == msgs

    chat_store.save_session("g:1:100", msgs, "")
    assert chat_store.load_session_full("g:1:100")[1] == ""


def test_forget_user_sessions(tmp_path):
    """/forget 用：清掉某人私聊 + 各群里的会话，别人的不动。"""
    chat_store.init(tmp_path / "chat.db")
    for key in ("g:1:100", "g:2:100", "p:100:100", "g:1:200", "p:200:200"):
        chat_store.save_session(key, [{"role": "user", "content": "x"}])

    assert chat_store.forget_user_sessions(100) == 3
    assert chat_store.session_count() == 2
    assert chat_store.load_session("g:1:200") == [{"role": "user", "content": "x"}]
    # 不存在的用户清 0 条
    assert chat_store.forget_user_sessions(999) == 0
