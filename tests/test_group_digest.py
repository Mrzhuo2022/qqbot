"""群聊晚报插件测试：生成门槛、素材时间过滤、推送去重与群级开关。"""

import asyncio

from src.plugins import group_digest as gd
from src.shared import daily_delivery
from src.shared.config import plugin_config

TS_START, TS_END = gd._day_bounds(gd._today())
TS_TODAY = TS_START + 3600
TS_YESTERDAY = TS_TODAY - 86400


def _msg(mid, uid, text, ts=TS_TODAY):
    return {
        "message_id": mid,
        "time": ts,
        "sender": {"user_id": uid, "card": f"用户{uid}"},
        "message": [{"type": "text", "data": {"text": text}}],
    }


class FakeBot:
    def __init__(self, messages, self_id=888, send_ok=True):
        self.self_id = self_id
        self._messages = messages
        self._send_ok = send_ok
        self.sent = []

    async def call_api(self, api, **params):
        if api == "get_group_msg_history":
            return {"messages": self._messages}
        if api == "send_group_msg":
            if not self._send_ok:
                raise RuntimeError("send failed")
            self.sent.append(params)
            return {"message_id": len(self.sent)}
        raise RuntimeError(api)


def _patch_llm(monkeypatch, reply="【今日话题】大家聊了测试。", ready=True, fail=False):
    captured = {}

    async def fake_chat(system, prompt, *args, **kwargs):
        if fail:
            raise RuntimeError("llm down")
        captured["system"], captured["prompt"] = system, prompt
        return reply

    monkeypatch.setattr(gd.llm, "llm_ready", lambda: ready)
    monkeypatch.setattr(gd.llm, "llm_chat", fake_chat)
    return captured


def test_build_digest_ok(monkeypatch):
    monkeypatch.setattr(plugin_config, "digest_min_messages", 3)
    captured = _patch_llm(monkeypatch, reply="【今日话题】聊了聊晚报。")
    bot = FakeBot([_msg(i, i, f"消息{i}") for i in range(1, 4)])
    digest, why = asyncio.run(gd.build_digest(bot, 10000))
    assert why == "ok"
    assert gd._today() in digest
    assert "【今日话题】聊了聊晚报。" in digest
    # 素材按不可信数据边界交给 LLM
    assert "<untrusted_data>" in captured["prompt"]
    assert "用户1：消息1" in captured["prompt"]


def test_build_digest_quiet_today(monkeypatch):
    monkeypatch.setattr(plugin_config, "digest_min_messages", 3)
    captured = _patch_llm(monkeypatch, fail=True)  # 不该走到 LLM
    bot = FakeBot([
        _msg(1, 1, "今天的话", ts=TS_TODAY),
        _msg(2, 2, "昨天的话", ts=TS_YESTERDAY),
        _msg(3, 3, "更昨天的话", ts=TS_YESTERDAY),
    ])
    digest, why = asyncio.run(gd.build_digest(bot, 10000))
    assert (digest, why) == (None, "quiet")
    assert "prompt" not in captured


def test_build_digest_llm_not_ready(monkeypatch):
    monkeypatch.setattr(plugin_config, "digest_min_messages", 1)
    _patch_llm(monkeypatch, ready=False)
    bot = FakeBot([_msg(1, 1, "话")])
    digest, why = asyncio.run(gd.build_digest(bot, 10000))
    assert (digest, why) == (None, "llm")


def test_build_digest_llm_error(monkeypatch):
    monkeypatch.setattr(plugin_config, "digest_min_messages", 1)
    _patch_llm(monkeypatch, fail=True)
    bot = FakeBot([_msg(1, 1, "话")])
    digest, why = asyncio.run(gd.build_digest(bot, 10000))
    assert (digest, why) == (None, "error")


def test_collect_today_falls_back_to_only_dated_current_messages(tmp_path):
    class DeadApiBot:
        self_id = 888

        async def call_api(self, api, **params):
            raise RuntimeError("no history api")

    gd.group_context.init(tmp_path / "chat.db")
    gd.group_context.append(10000, "一", "昨天", user_id=1, timestamp=TS_YESTERDAY)
    gd.group_context.append(10000, "二", "今天", user_id=2, timestamp=TS_TODAY)
    gd.group_context.append(10000, "三", "明天", user_id=3, timestamp=TS_END)
    gd.group_context.append(10000, "我", "机器人回复", timestamp=TS_TODAY)
    window = gd._day_window(gd._today())
    assert asyncio.run(gd._collect_history(DeadApiBot(), 10000, window)) == (["二：今天"], "本地缓存")


def test_report_uses_scheduler_day_and_excludes_next_midnight(monkeypatch):
    import datetime as dt

    monkeypatch.setattr(gd.scheduler, "timezone", dt.timezone(dt.timedelta(hours=-5)))
    monkeypatch.setattr(plugin_config, "digest_min_messages", 1)
    day = "2026-01-01"
    start, end = gd._day_bounds(day)
    assert start == dt.datetime(2026, 1, 1, 5, tzinfo=dt.timezone.utc).timestamp()
    messages = [_msg(i, 1, str(i), ts) for i, ts in enumerate([start-1, start, end-1, end])]
    captured = _patch_llm(monkeypatch)
    text, status = asyncio.run(gd.build_digest(FakeBot(messages), 1, day=day))
    assert status == "ok" and day in text
    assert "用户1：1\n用户1：2" in captured["prompt"]
    assert "用户1：0" not in captured["prompt"] and "用户1：3" not in captured["prompt"]


def test_push_digest_marks_pushed_only_when_delivered(monkeypatch):
    monkeypatch.setattr(plugin_config, "digest_groups", [111, 222])
    saved: dict = {}
    monkeypatch.setattr(daily_delivery, "get_setting", saved.get)
    monkeypatch.setattr(daily_delivery, "set_setting", lambda k, v: saved.__setitem__(k, v))
    monkeypatch.setattr(gd, "group_plugin_enabled_id", lambda g, p: True)

    async def fake_digest(bot, gid, *, day):
        return ("🌙 群聊晚报", "ok")

    async def nosleep(_):
        return None

    monkeypatch.setattr(gd, "build_digest", fake_digest)
    monkeypatch.setattr(asyncio, "sleep", nosleep)

    monkeypatch.setattr(gd, "get_bot", lambda: FakeBot([], send_ok=False))
    result = asyncio.run(gd.push_digest(force=True))
    assert "0/2" in result
    assert "digest:delivery" not in saved

    ok_bot = FakeBot([])
    monkeypatch.setattr(gd, "get_bot", lambda: ok_bot)
    result = asyncio.run(gd.push_digest(force=True))
    assert "2/2" in result
    assert saved["digest:delivery"][gd._today()] == ["group_id:111", "group_id:222"]
    assert [p["group_id"] for p in ok_bot.sent] == [111, 222]


def test_push_digest_skips_disabled_group(monkeypatch):
    monkeypatch.setattr(plugin_config, "digest_groups", [111, 222])
    monkeypatch.setattr(daily_delivery, "get_setting", lambda k, d=None: None)
    monkeypatch.setattr(daily_delivery, "set_setting", lambda k, v: None)
    # 群 222 关掉了晚报插件
    monkeypatch.setattr(gd, "group_plugin_enabled_id", lambda g, p: g != 222)

    async def fake_digest(bot, gid, *, day):
        return ("🌙 群聊晚报", "ok")

    async def nosleep(_):
        return None

    monkeypatch.setattr(gd, "build_digest", fake_digest)
    monkeypatch.setattr(asyncio, "sleep", nosleep)
    bot = FakeBot([])
    monkeypatch.setattr(gd, "get_bot", lambda: bot)
    result = asyncio.run(gd.push_digest(force=True))
    assert "1/1" in result
    assert [p["group_id"] for p in bot.sent] == [111]


def test_push_digest_dedup_today(monkeypatch):
    monkeypatch.setattr(plugin_config, "digest_groups", [111])
    monkeypatch.setattr(gd, "group_plugin_enabled_id", lambda g, p: True)
    settings = {"digest:delivery": {gd._today(): ["group_id:111"]}}
    monkeypatch.setattr(daily_delivery, "get_setting", settings.get)
    result = asyncio.run(gd.push_digest())
    assert "已经推过" in result


def test_reason_text_covers_all_failures():
    for why in ("quiet", "llm", "error"):
        assert gd.REASON_TEXT[why]


# ── 定时推送失败自动重试 ──────────────────────────────────

def _patch_retry_env(monkeypatch, push_result):
    scheduled = []

    async def fake_push(force=False, *, expected_day=None):
        return push_result

    monkeypatch.setattr(gd, "_push_digest", fake_push)
    monkeypatch.setattr(
        gd.scheduler, "add_job",
        lambda *a, **k: scheduled.append((k.get("args"), k.get("id"))),
    )
    return scheduled


def test_auto_digest_retries_when_failed(monkeypatch):
    scheduled = _patch_retry_env(monkeypatch, (0, 2, "晚报已推送到 0/2 个群，2 个群失败"))
    asyncio.run(gd._auto_digest())
    assert scheduled == [([1, gd._today()], "group_digest_retry")]


def test_auto_digest_no_retry_for_quiet_or_pushed(monkeypatch):
    # 全部安静跳过：不是故障，不重试
    scheduled = _patch_retry_env(monkeypatch, (0, 0, "晚报已推送到 0/2 个群，2 个群今天素材不够"))
    asyncio.run(gd._auto_digest())
    assert scheduled == []

    # 已推过
    scheduled = _patch_retry_env(monkeypatch, (-1, 0, "今天已经推过了"))
    asyncio.run(gd._auto_digest())
    assert scheduled == []

def test_auto_digest_stops_at_retry_cap(monkeypatch):
    scheduled = _patch_retry_env(monkeypatch, (0, 2, "全失败"))
    asyncio.run(gd._auto_digest(retries=daily_delivery.PUSH_RETRIES))
    assert scheduled == []


def test_push_digest_summary_separates_quiet_and_failed(monkeypatch):
    monkeypatch.setattr(plugin_config, "digest_groups", [111, 222])
    monkeypatch.setattr(daily_delivery, "get_setting", lambda k, d=None: None)
    monkeypatch.setattr(daily_delivery, "set_setting", lambda k, v: None)
    monkeypatch.setattr(gd, "group_plugin_enabled_id", lambda g, p: True)

    async def fake_digest(bot, gid, *, day):
        return (None, "quiet") if gid == 111 else (None, "llm")

    async def nosleep(_):
        return None

    monkeypatch.setattr(gd, "build_digest", fake_digest)
    monkeypatch.setattr(asyncio, "sleep", nosleep)
    monkeypatch.setattr(gd, "get_bot", lambda: FakeBot([]))
    result = asyncio.run(gd.push_digest(force=True))
    assert "0/2" in result and "1 个群今天素材不够" in result and "1 个群失败" in result
