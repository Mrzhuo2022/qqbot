"""会话存储：多轮对话历史 + 群聊上下文缓冲，SQLite 落盘（data/chat.sqlite3）。

与 memory.py 的长期记忆分开：这边是"聊天记录"（/reset、/bot clear all 可清、
按天自动过期），那边是"用户画像"（/bot forget 清）。

- sessions：key -> messages(JSON) + summary（旧对话压缩摘要）。
  key 形如 g:{群号}:{用户} / p:{用户}:{用户}，群与会话天然按 key 隔离。
- group_context：group_id -> lines(JSON)，每群独立一行。

每次写入只更新对应的会话或群，updated_at 用于过期清理。
同步存储操作通过一把重入锁保护连接和群聊缓存。
"""

import json
import logging
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypedDict

from src.shared.config import plugin_config
from src.shared.storage import DATA_DIR

logger = logging.getLogger("chat_store")

DB_PATH = DATA_DIR / "chat.sqlite3"

# 周期性过期清理的最小间隔（秒），插在写入路径里按需触发
_PRUNE_INTERVAL = 6 * 3600

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_last_prune = time.monotonic()


class GroupLine(TypedDict):
    text: str
    user_id: int | None
    message_id: int | None
    timestamp: int


_group_cache: dict[int, tuple[str, list[GroupLine]]] = {}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    key        TEXT PRIMARY KEY,
    updated_at TEXT NOT NULL,
    messages   TEXT NOT NULL,
    summary    TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS group_context (
    group_id   INTEGER PRIMARY KEY,
    updated_at TEXT NOT NULL,
    lines      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at);
"""


def init(path: Path | None = None) -> None:
    """打开 SQLite 连接并创建所需表，测试可传临时路径。"""
    global _conn, DB_PATH
    with _lock:
        if path is not None:
            DB_PATH = Path(path)
        if _conn is not None:
            _conn.close()
        _group_cache.clear()
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB_PATH, check_same_thread=False)
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript(SCHEMA)


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        init()
    return _conn


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ── 多轮会话（每人每群独立）─────────────────────────────

def load_session_full(key: str) -> tuple[list[dict], str]:
    """返回 (历史消息, 旧对话摘要)；摘要可能为空串。"""
    row = None
    with _lock:
        row = _db().execute(
            "SELECT messages, summary FROM sessions WHERE key=? AND updated_at>=?",
            (key, _history_cutoff(datetime.now())),
        ).fetchone()
    if not row:
        return [], ""
    try:
        data = json.loads(row[0])
    except ValueError:
        logger.warning("会话 %s 的历史损坏，按空处理", key)
        data = []
    history = [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []
    return history, str(row[1] or "")


def load_session(key: str) -> list[dict]:
    return load_session_full(key)[0]


def save_session(key: str, messages: list[dict], summary: str = "") -> None:
    with _lock:
        _db().execute(
            "INSERT INTO sessions(key, updated_at, messages, summary) VALUES(?,?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET "
            "updated_at=excluded.updated_at, messages=excluded.messages, "
            "summary=excluded.summary",
            (key, _now(), json.dumps(messages, ensure_ascii=False), summary),
        )
        _db().commit()
    _maybe_prune()


def delete_session(key: str) -> None:
    with _lock:
        _db().execute("DELETE FROM sessions WHERE key=?", (key,))
        _db().commit()


def delete_sessions(prefix: str) -> int:
    """删除所有 key 以 prefix 开头的会话（如 g:{群号}: 清空整群），返回条数。"""
    with _lock:
        cur = _db().execute(
            "DELETE FROM sessions WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
        )
        _db().commit()
    return cur.rowcount


def forget_user_sessions(user_id: int) -> int:
    """删除某个用户的所有会话：私聊 p:{uid}:{uid} + 各群里 g:*:{uid}。

    user_id 是整数，拼接模式串没有注入风险。/forget 的隐私承诺要清到
    多轮对话历史，所以和 memory.forget_user 搭配使用。
    """
    uid = str(int(user_id))
    with _lock:
        cur = _db().execute(
            "DELETE FROM sessions WHERE key LIKE ? OR key LIKE ?",
            (f"p:{uid}:%", f"%:{uid}"),
        )
        _db().commit()
    return cur.rowcount


def session_count() -> int:
    with _lock:
        row = _db().execute(
            "SELECT COUNT(*) FROM sessions WHERE updated_at>=?", (_history_cutoff(datetime.now()),)
        ).fetchone()
    return int(row[0]) if row else 0


# ── 群聊上下文缓冲（每群一份）───────────────────────────

def _expiry_cutoff(keep_days: int, now: datetime) -> str:
    return (now - timedelta(days=keep_days)).isoformat(timespec="seconds")


def _history_cutoff(now: datetime) -> str:
    keep_days = plugin_config.llm_history_ttl_days
    return _expiry_cutoff(keep_days, now) if keep_days > 0 else ""


def _decode_group_lines(raw: str) -> list[GroupLine]:
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [
        line for line in data
        if isinstance(line, dict) and isinstance(line.get("text"), str)
        and isinstance(line.get("timestamp"), int)
    ]


def _read_group_lines(group_id: int, now: datetime) -> list[GroupLine]:
    """在存储锁内读取缓存或数据库，按群最后写入时间判定过期。"""
    cutoff = _history_cutoff(now)
    cached = _group_cache.get(group_id)
    if cached is not None:
        updated_at, lines = cached
        if updated_at >= cutoff:
            return lines
        del _group_cache[group_id]
        return []

    row = _db().execute(
        "SELECT updated_at, lines FROM group_context WHERE group_id=?", (group_id,)
    ).fetchone()
    if not row or row[0] < cutoff:
        return []
    lines = _decode_group_lines(row[1])
    _group_cache[group_id] = (row[0], lines)
    return lines


def load_group_lines(
    group_id: int, *, since_ts: int | None = None, until_ts: int | None = None,
    exclude_message_id: int | None = None, members_only: bool = False,
) -> list[str]:
    with _lock:
        lines = _read_group_lines(group_id, datetime.now())
        return [
            line["text"]
            for line in lines
            if (since_ts is None or line["timestamp"] >= since_ts)
            and (until_ts is None or line["timestamp"] < until_ts)
            and (exclude_message_id is None or line.get("message_id") != exclude_message_id)
            and (not members_only or line.get("user_id") is not None)
        ]


def _write_group_lines(group_id: int, updated_at: str, lines: list[GroupLine]) -> None:
    _db().execute(
        "INSERT INTO group_context(group_id, updated_at, lines) VALUES(?,?,?) "
        "ON CONFLICT(group_id) DO UPDATE SET "
        "updated_at=excluded.updated_at, lines=excluded.lines",
        (group_id, updated_at, json.dumps(lines, ensure_ascii=False)),
    )


def append_group_line(group_id: int, line: GroupLine, max_lines: int) -> bool:
    return append_group_batch([(group_id, line)], max_lines)[0]


def append_group_batch(batch: list[tuple[int, GroupLine]], max_lines: int) -> list[bool]:
    """一批事件按接收顺序去重，每群只序列化一次，提交成功后再发布缓存。"""
    with _lock:
        now = datetime.now()
        updated_at = now.isoformat(timespec="seconds")
        changed: dict[int, list[GroupLine]] = {}
        added = []
        for gid, line in batch:
            previous = changed[gid] if gid in changed else _read_group_lines(gid, now)
            mid = line["message_id"]
            if mid is not None and any(item.get("message_id") == mid for item in previous):
                added.append(False)
                continue
            changed[gid] = [*previous, line][-max_lines:]
            added.append(True)
        with _db():
            for gid, lines in changed.items():
                _write_group_lines(gid, updated_at, lines)
        for gid, lines in changed.items():
            _group_cache[gid] = (updated_at, lines)
    _maybe_prune()
    return added


def forget_group_author(user_id: int) -> int:
    """删除可归属的本地群缓存记录，保留其他人的消息和原过期时间。"""
    removed = 0
    with _lock, _db():
        for gid, updated_at, raw in _db().execute(
            "SELECT group_id, updated_at, lines FROM group_context"
        ).fetchall():
            lines = _decode_group_lines(raw)
            kept = [line for line in lines if line.get("user_id") != user_id]
            if len(kept) < len(lines):
                _write_group_lines(gid, updated_at, kept)
                _group_cache.pop(gid, None)
                removed += len(lines) - len(kept)
    return removed


def update_session_compaction(
    key: str, old_summary: str, consumed: list[dict], summary: str,
) -> bool:
    """仅在摘要与待压缩前缀仍匹配时写回，保留并发追加的消息与原活跃时间。"""
    with _lock:
        history, current_summary = load_session_full(key)
        if current_summary != old_summary or history[:len(consumed)] != consumed:
            return False
        _db().execute(
            "UPDATE sessions SET messages=?, summary=? WHERE key=?",
            (json.dumps(history[len(consumed):], ensure_ascii=False), summary, key),
        )
        _db().commit()
        return True


def delete_group_lines(group_id: int) -> None:
    with _lock:
        _db().execute("DELETE FROM group_context WHERE group_id=?", (group_id,))
        _db().commit()
        _group_cache.pop(group_id, None)


# ── 过期清理 ────────────────────────────────────────────

def prune(keep_days: int) -> int:
    """删除超过 keep_days 天没更新的会话与群上下文，返回清理的行数。"""
    with _lock:
        cutoff = _expiry_cutoff(keep_days, datetime.now())
        n1 = _db().execute(
            "DELETE FROM sessions WHERE updated_at < ?", (cutoff,)
        ).rowcount
        n2 = _db().execute(
            "DELETE FROM group_context WHERE updated_at < ?", (cutoff,)
        ).rowcount
        _db().commit()
        if n2:
            _group_cache.clear()
    return n1 + n2


def _maybe_prune() -> None:
    """写入路径里按需触发的过期清理；关掉 TTL（keep_days<=0）时什么都不做。"""
    global _last_prune
    keep_days = plugin_config.llm_history_ttl_days
    if keep_days <= 0 or time.monotonic() - _last_prune < _PRUNE_INTERVAL:
        return
    _last_prune = time.monotonic()
    try:
        removed = prune(keep_days)
        if removed:
            logger.info("已清理 %d 个超过 %d 天未活跃的会话/群上下文", removed, keep_days)
    except Exception:
        logger.exception("会话过期清理失败")
