"""通过真实 NoneBot 分发测试消息，所有对外调用使用内存替身。"""

import asyncio
import itertools
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import AsyncMock
from weakref import WeakValueDictionary

import httpx
import pytest
from nonebot import get_driver
from nonebot.adapters.onebot.v11 import (
    Bot,
    GroupMessageEvent,
    Message,
    MessageSegment,
    PrivateMessageEvent,
)
from nonebot.adapters.onebot.v11.event import Reply, Sender
from nonebot.matcher import Matcher
from nonebot.message import handle_event

from src.plugins import (
    admin,
    chat,
    forward_parser,
    group_digest,
    help_cmd,
    image_gen,
    link_parser,
    media_parser,
    proactive,
    search,
    translate,
    video_parser,
)
from src.plugins import (
    memory as profile,
)
from src.shared import chat_store, group_context, llm, memory, storage
from src.shared.config import plugin_config as cfg
from src.shared.rate_limit import RateLimiter

_ids = itertools.count(500)


def event(content, group=42, *, mention=False, user=7):
    message = Message(content)
    data = dict(
        time=123456,
        self_id=999,
        post_type="message",
        user_id=user,
        message_id=next(_ids),
        message=message,
        raw_message=str(message),
        font=0,
        to_me=mention,
        sender={"user_id": user, "nickname": "测试成员"},
    )
    if group is None:
        return PrivateMessageEvent(**data, sub_type="friend", message_type="private")
    return GroupMessageEvent(**data, group_id=group, sub_type="normal", message_type="group")


class OfflineBot(Bot):
    def __init__(self):
        super().__init__(
            SimpleNamespace(get_name=lambda: "OneBot V11", config=get_driver().config), "999"
        )
        self.sent = []
        self.forward_ids = []

    async def call_api(self, api, **data):
        if api == "get_forward_msg":
            self.forward_ids.append(data)
            return {
                "message": [
                    {
                        "type": "node",
                        "data": {
                            "nickname": "甲",
                            "content": "这是合并转发内容" * 6,
                        },
                    }
                ]
            }
        assert api == "send_msg"
        self.sent.append(str(data["message"]))
        return {"message_id": 1}


@pytest.fixture
def bot(tmp_path, monkeypatch):
    # 引入所有本测试使用的真实 matcher，独立执行该文件时同样有效。
    assert admin.bot_cmd and profile.profile_cmd and help_cmd.help_cmd and translate.translate_cmd
    monkeypatch.setattr(storage, "_settings_store", storage.JsonStore(tmp_path / "settings.json"))
    monkeypatch.setattr(cfg, "group_whitelist", [42])
    monkeypatch.setattr(cfg, "group_plugin_off", {})
    monkeypatch.setattr(cfg, "llm_api_key", "dummy")
    monkeypatch.setattr(cfg, "llm_vision_model", "test")
    monkeypatch.setattr(cfg, "proactive_enabled", False)
    monkeypatch.setattr(cfg, "memory_enabled", False)
    monkeypatch.setattr(cfg, "search_tavily_api_key", "dummy")
    monkeypatch.setattr(get_driver().config, "superusers", {"7"})
    # 每个用例有独立的事件循环，等待过的会话锁不能跨循环复用。
    monkeypatch.setattr(llm, "_sessions", WeakValueDictionary())
    monkeypatch.setattr(llm, "_channel", lambda *_: (None, "dummy"))
    monkeypatch.setattr(llm, "_call_channel", AsyncMock(return_value="模型回复"))
    monkeypatch.setattr(
        httpx.AsyncClient, "send", AsyncMock(side_effect=AssertionError("禁止联网"))
    )
    for plugin in (chat, search, video_parser, link_parser, forward_parser):
        monkeypatch.setattr(plugin, "_limiter", RateLimiter(12, 60))
    monkeypatch.setattr(chat, "_user_limiter", RateLimiter(4, 60))
    monkeypatch.setattr(group_digest, "_limiter", RateLimiter(4, 60))
    chat_store.init(tmp_path / "chat.db")
    memory.init(tmp_path / "memory.db")
    yield OfflineBot()
    httpx.AsyncClient.send.assert_not_awaited()


def test_message_routing_priorities():
    stages = (
        (admin.bot_cmd,),
        (search.chat_search,),
        (translate.nl_translate, image_gen.nl_draw),
        (video_parser.video_matcher,),
        (media_parser.media_matcher,),
        (forward_parser.forward_matcher,),
        (link_parser.link_matcher,),
        (chat.chat_matcher,),
        (proactive.proactive_matcher,),
    )
    for earlier, later in itertools.pairwise(stages):
        assert max(m.priority for m in earlier) < min(m.priority for m in later), (earlier, later)


def test_group_whitelist_before_all_matchers(bot):
    async def run():
        for cmd in ("/help", "/profile", "/forget", "/reset", "/bot status", "你好"):
            await handle_event(bot, event(cmd, group=404, mention=True))
        assert not bot.sent
        assert not group_context.recent(404, 1)
        await handle_event(bot, event("/help"))
        assert "我会的事" in bot.sent[-1]
        await handle_event(bot, event("/profile", group=None))
        assert "你的档案" in bot.sent[-1]
        await handle_event(bot, event("/bot status"))
        assert "运行时长" in bot.sent[-1]

    asyncio.run(run())


def test_disabled_command_does_not_become_chat(bot):
    storage.set_group_plugin_id(42, "translate", False)
    asyncio.run(handle_event(bot, event("/translate en 测试", mention=True)))
    llm._call_channel.assert_not_awaited()
    assert bot.sent == []


@pytest.mark.parametrize(("feature", "command"), [
    ("news", "news"),
    ("ainews", "ainews"),
    ("hndaily", "hndaily"),
    ("group_digest", "digest"),
    ("group_digest", "回顾"),
    ("chat_analyze", "jev"),
    ("image_gen", "image"),
    ("rank", "rank"),
    ("quote", "quote"),
    ("remind", "remind"),
    ("search", "search"),
    ("translate", "translate"),
    ("weather", "weather"),
])
def test_group_switch_controls_real_command_dispatch(bot, monkeypatch, feature, command):
    module = "daily_news" if feature == "news" else feature
    import_module(f"src.plugins.{module}")
    assert feature in storage.PLUGINS
    run = AsyncMock()
    monkeypatch.setattr(Matcher, "run", run)

    async def dispatch():
        await handle_event(bot, event(f"/{command}"))
        run.assert_awaited_once()
        run.reset_mock()
        storage.set_group_plugin_id(42, feature, False)
        await handle_event(bot, event(f"/{command}", mention=True))
        run.assert_not_awaited()

    asyncio.run(dispatch())


def test_search_before_video(bot, monkeypatch):
    monkeypatch.setattr(search, "search_web", AsyncMock(return_value=([], "tavily", False)))
    monkeypatch.setattr(video_parser, "_fetch_bili_info", AsyncMock())
    asyncio.run(handle_event(bot, event("搜一下 BV1U8tz6AE1o", mention=True)))
    search.search_web.assert_awaited_once()
    video_parser._fetch_bili_info.assert_not_awaited()
    assert len(bot.sent) == 2


@pytest.mark.parametrize("group", [42, None])
def test_forward_standard_id_and_response(bot, group):
    evt = event(MessageSegment.forward("bundle-123"), group, mention=True)
    asyncio.run(handle_event(bot, evt))
    assert bot.forward_ids == [{"id": "bundle-123"}]
    assert "合并转发总结" in bot.sent[-1]
    llm._call_channel.assert_awaited_once()


@pytest.mark.parametrize("card", [
    MessageSegment.json('{"meta":{"title":"邮件通知"}}'),
    MessageSegment.xml("<msg />"),
    MessageSegment("card", {"title": "通知"}),
])
def test_private_notification_cards_are_silent(bot, card):
    evt = event(card + MessageSegment.text("  "), group=None, mention=True)
    evt.sub_type = "group"
    asyncio.run(handle_event(bot, evt))
    assert not bot.sent
    llm._call_channel.assert_not_awaited()


@pytest.mark.parametrize("content", [
    MessageSegment.text("你好"),
    MessageSegment.image("test"),
    MessageSegment.json("{}") + MessageSegment.text("这是什么"),
    MessageSegment.xml("<msg />") + MessageSegment.image("test"),
])
def test_private_chat_keeps_text_and_images(bot, monkeypatch, content):
    monkeypatch.setattr(chat, "_download_image", AsyncMock(return_value="data:image/png;base64,AA"))
    asyncio.run(handle_event(bot, event(content, group=None)))
    llm._call_channel.assert_awaited_once()
    assert bot.sent == ["模型回复"]


def test_group_card_mention_still_triggers_chat(bot):
    asyncio.run(handle_event(bot, event(MessageSegment.json("{}"), mention=True)))
    assert len(bot.sent) == 1 and bot.sent[0] in chat._IDLE_REPLIES


def test_private_video_share_card_still_reaches_parser(bot, monkeypatch):
    monkeypatch.setattr(cfg, "bili_video_download", True)
    monkeypatch.setattr(cfg, "bili_video_silent", True)
    monkeypatch.setattr(video_parser, "_send_video", AsyncMock())
    card = MessageSegment.json('{"url":"https://www.bilibili.com/video/BV1nD1nzZErP"}')
    asyncio.run(handle_event(bot, event(card, group=None)))
    video_parser._send_video.assert_awaited_once()
    llm._call_channel.assert_not_awaited()


def test_private_link_before_chat(bot, monkeypatch):
    url = "https://mp.weixin.qq.com/s/test"
    response = httpx.Response(200, text="page", request=httpx.Request("GET", url))
    monkeypatch.setattr(link_parser, "safe_fetch", AsyncMock(return_value=response))
    monkeypatch.setattr(link_parser, "_parse_page", lambda *_: ("标题", None, [], "正文" * 60))
    asyncio.run(handle_event(bot, event(url, None, mention=True)))
    assert "AI 总结" in bot.sent[-1]
    assert chat_store.session_count() == 0


@pytest.mark.parametrize("clear", ["/reset", "/bot clear all", "/forget"])
def test_clear_during_image_download(bot, monkeypatch, clear):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def delayed_image(_):
            started.set()
            await release.wait()
            return "data:image/png;base64,AA"

        monkeypatch.setattr(chat, "_download_image", delayed_image)
        evt = event(MessageSegment.image("test") + MessageSegment.text("清空前"), mention=True)
        task = asyncio.create_task(handle_event(bot, evt))
        await asyncio.wait_for(started.wait(), timeout=3)
        await handle_event(bot, event(clear))
        assert len(bot.sent) == 1
        release.set()
        await asyncio.wait_for(task, timeout=3)
        llm._call_channel.assert_not_awaited()
        assert len(bot.sent) == 1 and chat_store.session_count() == 0
        await handle_event(bot, event("新会话", mention=True))
        assert "模型回复" in bot.sent[-1]
        assert chat_store.load_session("g:42:7")[0]["content"] == "新会话"

    asyncio.run(run())


def test_rejected_user_does_not_consume_group_quota(bot):
    async def run():
        for _ in range(12):
            await handle_event(bot, event("我的问题", mention=True))
        assert len(bot.sent) == 4
        await handle_event(bot, event("其他人", mention=True, user=8))
        assert len(bot.sent) == 5

    asyncio.run(run())


@pytest.mark.parametrize("clear", ["/reset", "/bot clear all", "/forget"])
def test_clear_during_reply_prevents_sending_and_queue_replay(bot, monkeypatch, clear):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def blocked(*_):
            started.set()
            await release.wait()
            return "清空前的回复"

        call = AsyncMock(side_effect=blocked)
        monkeypatch.setattr(llm, "_call_channel", call)
        first = asyncio.create_task(handle_event(bot, event("第一个问题", mention=True)))
        await asyncio.wait_for(started.wait(), 3)
        waiting = asyncio.Event()
        original = llm.llm_chat

        async def queued(*args, **kwargs):
            waiting.set()
            return await original(*args, **kwargs)

        monkeypatch.setattr(llm, "llm_chat", queued)
        second = asyncio.create_task(handle_event(bot, event("排队问题", mention=True)))
        await asyncio.wait_for(waiting.wait(), 3)
        await handle_event(bot, event(clear))
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        assert call.await_count == 1
        assert len(bot.sent) == 1 and "清空前的回复" not in bot.sent[0]
        assert chat_store.session_count() == 0
        if clear != "/reset":
            assert not group_context.recent(42, 10)

    asyncio.run(run())


def test_chat_quoted_message_is_answered_once(bot):
    evt = event("为什么", mention=True)
    evt.reply = Reply(
        time=123450,
        message_type="group",
        message_id=10,
        real_id=10,
        sender=Sender(user_id=999),
        message=Message("引用中的文字"),
    )
    asyncio.run(handle_event(bot, evt))
    llm._call_channel.assert_awaited_once()
    assert "引用中的文字" in llm._call_channel.await_args.args[2][-1]["content"]
    assert len(bot.sent) == 1


@pytest.mark.parametrize("command", ["/catchup 2h", "/回顾 100", "/群聊回顾 今天", "/晚报", "/digest"])
def test_review_command_forwards_once_without_chat(bot, monkeypatch, command):
    import time

    original = bot.call_api
    calls = []
    forwards = []
    rows = [
        {"group_id": 42, "message_id": i, "sender": {"user_id": 22, "nickname": "小李"},
         "message": "讨论周末的活动", "time": int(time.time())}
        for i in range(12)
    ]

    async def api(action, **params):
        calls.append(action)
        if action == "get_group_msg_history":
            assert params["group_id"] == 42
            return {"messages": rows}
        if action == "send_group_forward_msg":
            assert params["group_id"] == 42
            forwards.append(params["messages"])
            return {"message_id": 501}
        return await original(action, **params)

    monkeypatch.setattr(bot, "call_api", api)
    monkeypatch.setattr(cfg, "digest_forward_chars", 70)
    answer = "已确认周六集合，具体地点待定。" * 90 + "最后一条"
    llm._call_channel.return_value = answer
    asyncio.run(handle_event(bot, event(command, mention=True)))
    llm._call_channel.assert_awaited_once()
    assert calls == ["send_msg", "get_group_msg_history", "send_group_forward_msg"]
    assert len(forwards) == 1 and len(forwards[0]) > 1
    body = "".join(node["data"]["content"][0]["data"]["text"] for node in forwards[0])
    assert answer in body
    assert chat_store.session_count() == 0
    assert storage.get_setting("digest:delivery") is None


def test_catchup_private_disabled_and_invalid_requests_never_read_history(bot):
    async def run():
        await handle_event(bot, event("/回顾 今天", group=None))
        assert "私聊" in bot.sent[-1]
        await handle_event(bot, event("/回顾 0h"))
        assert "用法" in bot.sent[-1]
        await handle_event(bot, event("/bot off 回顾"))
        assert not storage.group_plugin_enabled_id(42, "group_digest")
        count = len(bot.sent)
        await handle_event(bot, event("/catchup", mention=True))
        await handle_event(bot, event("/晚报", mention=True))
        await handle_event(bot, event("/回顾 2h", group=55))
        assert len(bot.sent) == count
        llm._call_channel.assert_not_awaited()

    asyncio.run(run())


def test_digest_subscription_admin_scope_persistence_and_status(bot, monkeypatch):
    monkeypatch.setattr(cfg, "group_whitelist", [])
    monkeypatch.setattr(cfg, "digest_groups", [])
    monkeypatch.setattr(cfg, "digest_time", "23:00")

    async def run():
        assert not storage.digest_targets()
        await handle_event(bot, event("/bot 订阅 回顾", user=8))
        await handle_event(bot, event("/bot 订阅 回顾", group=None))
        assert not storage.digest_targets()
        await handle_event(bot, event("/bot 订阅 回顾"))
        assert "23:00" in bot.sent[-1]
        path = storage._settings_store.path
        monkeypatch.setattr(storage, "_settings_store", storage.JsonStore(path))
        assert storage.digest_targets() == [42]
        await handle_event(bot, event("/bot status"))
        assert "本群已订阅每日回顾" in bot.sent[-1]
        monkeypatch.setattr(cfg, "group_whitelist", [77])
        assert 42 not in storage.digest_targets()
        monkeypatch.setattr(cfg, "group_whitelist", [42])
        await handle_event(bot, event("/bot 退订 回顾"))
        assert not storage.digest_targets()
        assert storage.group_plugin_enabled_id(42, "group_digest")

    asyncio.run(run())
