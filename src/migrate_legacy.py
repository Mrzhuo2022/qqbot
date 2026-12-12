"""停机后运行 python -m src.migrate_legacy。只向空库导入，不删除旧数据。"""

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path


def migrate(directory: Path, *, private_facts: bool = False) -> dict[str, int]:
    from src.shared import chat_store, memory

    counts = {}
    for name, schema, tables in (
        ("chat", chat_store.SCHEMA, ("sessions", "group_context")),
        ("memory", memory.SCHEMA, ("members", "activity", "facts")),
    ):
        source = directory / f"{name}.db"
        if not source.is_file():
            continue
        dest = directory / f"{name}.sqlite3"
        with closing(sqlite3.connect(dest.resolve().as_uri(), uri=True)) as conn:
            conn.executescript(schema)
            conn.execute("ATTACH DATABASE ? AS old", (source.resolve().as_uri() + "?mode=ro",))
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if any(
                    conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() for table in tables
                ):
                    counts[f"{name} 新库非空，跳过"] = 1
                    continue
                if name == "chat":
                    cols = {r[1] for r in conn.execute("PRAGMA old.table_info(sessions)")}
                    summary = "summary" if "summary" in cols else "''"
                    counts["会话"] = conn.execute(
                        "INSERT INTO sessions(key, updated_at, messages, summary) "
                        f"SELECT key, updated_at, messages, {summary} FROM old.sessions"
                    ).rowcount
                    # 旧群缓存只有文本，缺少可供 /forget 删除的作者信息。
                else:
                    counts["档案"] = conn.execute(
                        "INSERT INTO members(user_id,nickname,first_seen,last_seen,chat_count) "
                        "SELECT user_id,nickname,first_seen,last_seen,chat_count FROM old.members"
                    ).rowcount
                    counts["活跃"] = conn.execute(
                        "INSERT INTO activity(group_id,user_id,day,msgs,nickname) "
                        "SELECT group_id,user_id,day,msgs,nickname FROM old.activity"
                    ).rowcount
                    if private_facts:
                        counts["私聊事实"] = conn.execute(
                            "INSERT INTO facts(user_id,group_id,fact,created_at,updated_at) "
                            "SELECT user_id,0,fact,created_at,created_at FROM old.facts ORDER BY id"
                        ).rowcount
    return counts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-facts", action="store_true", help="将无范围的旧事实仅导入私聊")
    args = parser.parse_args()
    import nonebot

    nonebot.init()
    print(migrate(Path("data"), private_facts=args.private_facts) or "未找到旧库")
