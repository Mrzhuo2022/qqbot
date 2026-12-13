"""在隔离副本验证真实入口与 pytest 收集，不连接协议端。"""

import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _run(cwd: Path, *args: str, host="127.0.0.1", failure=None):
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", *args],
        cwd=cwd,
        env={**os.environ, "HOST": host, "PYTHONPATH": "", "LOG_LEVEL": "INFO"},
        capture_output=True,
        timeout=45,
    )
    assert b"private-input-sentinel" not in proc.stdout + proc.stderr
    output = (proc.stdout + proc.stderr).decode("utf-8", "replace")
    if failure:
        assert proc.returncode != 0 and failure in output, output[-3000:]
    else:
        assert proc.returncode == 0, output[-3000:]


def _copy_project(tmp_path):
    shutil.copytree(ROOT / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
    for name in ("bot.py", "pyproject.toml"):
        shutil.copyfile(ROOT / name, tmp_path / name)
    shutil.copyfile(ROOT / ".env.example", tmp_path / ".env")


@pytest.mark.parametrize("token", ["", "please-change-me"])
def test_public_bind_requires_real_token(tmp_path, monkeypatch, token):
    _copy_project(tmp_path)
    monkeypatch.setenv("ONEBOT_ACCESS_TOKEN", token)
    _run(tmp_path, "-c", "import bot", host="0.0.0.0", failure="onebot_access_token")
    assert not (tmp_path / "data" / "chat.sqlite3").exists()


def test_startup_stops_with_one_backup_for_corrupt_settings(tmp_path):
    _copy_project(tmp_path)
    path = tmp_path / "data" / "settings.json"
    path.parent.mkdir()
    original = b'{"reminders":['
    path.write_bytes(original)
    _run(tmp_path, "-c", "import bot", failure=".corrupt")
    assert path.read_bytes() == original
    assert [p.read_bytes() for p in path.parent.glob("*.corrupt")] == [original]


def test_startup_and_collection_preserve_settings(tmp_path):
    _copy_project(tmp_path)
    settings = tmp_path / "data" / "settings.json"
    settings.parent.mkdir()
    original = b'{"reminders":[{"id":1,"uid":2,"due":"2020-01-01T00:00:00","text":"test"}]}'
    settings.write_bytes(original)
    legacy = settings.parent / "chat.db"
    with closing(sqlite3.connect(legacy)) as conn:
        conn.executescript("""
            CREATE TABLE sessions(key,updated_at,messages);
            INSERT INTO sessions VALUES ('g:12:7','2099-01-01','[]');
        """)
    before = legacy.read_bytes()
    _run(
        tmp_path,
        "-c",
        r"""
from pathlib import Path
import re
import bot
import nonebot
from nonebot.rule import CommandRule
from nonebot_plugin_apscheduler import scheduler
from src.plugins import image_gen, translate
from src.plugins.help_cmd import build_help
expected = {p.parent.name for p in Path("src/plugins").glob("*/__init__.py")}
loaded = {p.name for p in nonebot.get_loaded_plugins()}
assert expected and expected <= loaded, expected - loaded
assert "/" in bot.driver.config.command_start
commands = {}
admin_priorities, public_priorities = [], []
for name in expected:
    for matcher in nonebot.get_plugin(name).matcher:
        for checker in matcher.rule.checkers:
            if isinstance(checker.call, CommandRule):
                is_admin = name == "admin"
                priorities = admin_priorities if is_admin else public_priorities
                priorities.append(matcher.priority)
                for cmd in checker.call.cmds:
                    assert cmd not in commands, cmd
                    commands[cmd] = is_admin
assert max(admin_priorities) < min(public_priorities)
assert max(public_priorities) < min(translate.nl_translate.priority, image_gen.nl_draw.priority)
for admin in (False, True):
    listed = set(re.findall(r"(?<![\w/])/([\w-]+)", build_help(admin).casefold()))
    visible = {cmd[0].casefold() for cmd, restricted in commands.items() if admin or not restricted}
    assert visible == listed, visible ^ listed
assert scheduler.get_job("remind:1") is None
assert Path("data/chat.sqlite3").is_file() and Path("data/memory.sqlite3").is_file()
import asyncio
import logging
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, Message
from nonebot.message import handle_event
bot.plugin_config.group_whitelist = [42]
event = GroupMessageEvent(
    time=1, self_id=999, post_type="message", message_type="group", sub_type="normal",
    user_id=7, message_id=1, group_id=99, sender={"user_id": 7}, font=0,
    message=Message("private-input-sentinel"), raw_message="private-input-sentinel",
)
logging.getLogger("httpx").info("private-input-sentinel")
asyncio.run(handle_event(Bot(nonebot.get_adapter(bot.OneBotV11Adapter), "999"), event))
""",
    )
    assert settings.read_bytes() == original
    assert legacy.read_bytes() == before
    with closing(sqlite3.connect(settings.parent / "chat.sqlite3")) as conn:
        assert not conn.execute("SELECT * FROM sessions").fetchall()

    tests = tmp_path / "tests"
    tests.mkdir()
    for name in ("conftest.py", "test_remind.py"):
        shutil.copyfile(ROOT / "tests" / name, tests / name)
    # 部署配置故意无效，收集时若读取了它，配置校验会失败。
    (tmp_path / ".env").write_text("reply_max_chars=-1", encoding="utf-8")
    _run(tmp_path, "-m", "pytest", "--collect-only", "-q")
    assert settings.read_bytes() == original


def test_real_scheduler_restores_only_pending_digest_on_restart(tmp_path):
    _copy_project(tmp_path)
    scenario = """
import asyncio
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
import bot
from nonebot_plugin_apscheduler import scheduler
from src.plugins import group_digest as digest
from src.shared import storage

stage = sys.argv[1]
day = "2026-12-12"
class FixedDate(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 12, 23, 0, tzinfo=tz)

digest.dt = SimpleNamespace(datetime=FixedDate)
bot.plugin_config.digest_groups = [11, 22]
bot.plugin_config.group_whitelist = [11, 22]
bot.plugin_config.digest_forward_chars = 80
attempted = []

class FakeBot:
    self_id = "999"
    async def call_api(self, api, **data):
        gid = data["group_id"]
        attempted.append(gid)
        if stage == "first" and gid == 22:
            raise RuntimeError("offline")
        assert api == "send_group_forward_msg"
        assert len(data["messages"]) > 1
        return {"message_id": gid}

digest.get_bot = FakeBot
digest.build_digest = AsyncMock(return_value=("回顾内容" * 100, "ok"))

async def run():
    # 暂停自动执行，只手动触发指定任务，不连接 QQ。
    scheduler.start(paused=True)
    async with bot.driver._lifespan:
        cron = scheduler.get_job("group_digest")
        now = datetime(2026, 12, 12, 22, 59, tzinfo=scheduler.timezone)
        assert cron.trigger.get_next_fire_time(None, now) == now.replace(hour=23, minute=0)
        if stage == "first":
            assert scheduler.get_job("group_digest_retry") is None
            await cron.func()
            assert set(attempted) == {11, 22}
            assert scheduler.get_job("group_digest_retry").args == (1, day)
        else:
            retry = scheduler.get_job("group_digest_retry")
            assert retry and retry.args == (1, day)
            await retry.func(*retry.args)
            assert attempted == [22]
            assert storage.get_setting("retry:group_digest_retry") is None
            assert storage.get_setting("digest:delivery")[day] == ["group_id:11", "group_id:22"]
asyncio.run(run())
"""
    _run(tmp_path, "-c", scenario, "first")
    _run(tmp_path, "-c", scenario, "restart")
