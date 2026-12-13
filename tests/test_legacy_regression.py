import sqlite3
from contextlib import closing

import pytest

from src.migrate_legacy import migrate
from src.shared import chat_store, memory


def _create(path, script):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)


def _rows(path, query):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute(query).fetchall()


def _dump(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        return list(conn.iterdump())


@pytest.fixture
def legacy(tmp_path):
    _create(tmp_path / "chat.db", """
        CREATE TABLE sessions(key,updated_at,messages);
        INSERT INTO sessions VALUES ('g:42:7','2026-12-01','[{"content":"原话"}]');
        CREATE TABLE group_context(group_id,updated_at,lines);
        INSERT INTO group_context VALUES (42,'2026-12-01','["无作者的缓存"]');
    """)
    _create(tmp_path / "memory.db", """
        CREATE TABLE members(user_id,nickname,first_seen,last_seen,chat_count);
        CREATE TABLE facts(id,user_id,fact,created_at);
        CREATE TABLE activity(group_id,user_id,day,msgs,nickname);
        INSERT INTO members VALUES (7,'甲','','',1);
        INSERT INTO facts VALUES (1,7,'旧事实','2025-01-01');
        INSERT INTO activity VALUES (42,7,'2025-01-01',2,'甲');
    """)
    return tmp_path


@pytest.mark.parametrize("summary", ["", "一条摘要"])
@pytest.mark.parametrize("private", [False, True])
def test_import_preserves_sources_and_excludes_unscoped_data(legacy, summary, private, monkeypatch):
    if summary:
        _create(legacy / "chat.db", """
            ALTER TABLE sessions ADD COLUMN summary TEXT;
            UPDATE sessions SET summary='一条摘要';
        """)
    sources = {path: path.read_bytes() for path in legacy.glob("*.db")}
    expected = {"会话": 1, "档案": 1, "活跃": 1}
    if private:
        expected["私聊事实"] = 1
    imported = migrate(legacy, private_facts=private)
    assert expected.items() <= imported.items()
    chat, mem = legacy / "chat.sqlite3", legacy / "memory.sqlite3"
    before = _dump(chat), _dump(mem)
    repeated = migrate(legacy, private_facts=True)
    assert not any(repeated.get(key) for key in ("会话", "档案", "活跃", "私聊事实"))
    assert (_dump(chat), _dump(mem)) == before
    assert _rows(chat, "SELECT key, updated_at, messages, summary FROM sessions") == [
        ("g:42:7", "2026-12-01", '[{"content":"原话"}]', summary)
    ]
    assert not _rows(chat, "SELECT * FROM group_context")
    assert _rows(mem, "SELECT user_id, nickname, chat_count FROM members") == [(7, "甲", 1)]
    assert _rows(mem, "SELECT group_id, user_id, day, msgs, nickname FROM activity") == [
        (42, 7, "2025-01-01", 2, "甲")
    ]
    assert _rows(mem, "SELECT user_id, group_id, fact FROM facts") == (
        [(7, 0, "旧事实")] if private else []
    )
    with closing(sqlite3.connect(mem)) as conn, monkeypatch.context() as patch:
        patch.setattr(memory, "_conn", conn)
        assert memory.get_profile(7)["facts"] == (["旧事实"] if private else [])
        assert not memory.get_facts(7, 42)
    for path, original in sources.items():
        assert path.read_bytes() == original


@pytest.mark.parametrize(("name", "seed"), [
    ("chat", "INSERT INTO sessions VALUES ('p:9:9','2026-11-01','[]','已有摘要')"),
    ("chat", "INSERT INTO group_context VALUES (99,'2026-11-01','[]')"),
    ("memory", "INSERT INTO members(user_id) VALUES (9)"),
    ("memory", "INSERT INTO activity(group_id,user_id,day) VALUES (99,9,'2026-11-01')"),
    ("memory", "INSERT INTO facts(user_id,fact,created_at,updated_at) VALUES (9,'保留','','')"),
])
def test_skip_whole_occupied_database_but_import_the_other(legacy, name, seed):
    path = legacy / f"{name}.sqlite3"
    schema = chat_store.SCHEMA if name == "chat" else memory.SCHEMA
    _create(path, schema + seed)
    before = _dump(path)
    migrate(legacy, private_facts=True)
    assert _dump(path) == before
    if name == "chat":
        assert _rows(legacy / "memory.sqlite3", "SELECT nickname FROM members") == [("甲",)]
    else:
        assert _rows(legacy / "chat.sqlite3", "SELECT key FROM sessions") == [("g:42:7",)]


def test_duplicate_fact_rolls_back_entire_memory_import(legacy):
    _create(legacy / "memory.db", "INSERT INTO facts VALUES (2,7,'旧事实','2026-12-01')")
    with pytest.raises(sqlite3.IntegrityError):
        migrate(legacy, private_facts=True)
    for table in ("members", "activity", "facts"):
        assert not _rows(legacy / "memory.sqlite3", f"SELECT * FROM {table}")
    assert _rows(legacy / "chat.sqlite3", "SELECT key FROM sessions") == [("g:42:7",)]
