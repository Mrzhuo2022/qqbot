"""会话历史压缩（滚动摘要）测试：阈值触发、失败回退、开关。"""

import asyncio

import src.shared.llm as llm
from src.shared import chat_store
from src.shared.config import plugin_config


def _msgs(n: int) -> list[dict]:
    """构造 n 条交替消息。"""
    return [
        {"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i}"}
        for i in range(n)
    ]


def test_shrink_below_threshold_noop(monkeypatch):
    monkeypatch.setattr(plugin_config, "llm_max_context_rounds", 8)
    history = _msgs(10)  # 10 <= 8*2
    out = asyncio.run(llm._shrink_history(history, ""))
    assert len(history) == 10
    assert out == ""


def test_shrink_compresses_into_summary(monkeypatch):
    monkeypatch.setattr(plugin_config, "llm_max_context_rounds", 8)
    monkeypatch.setattr(plugin_config, "llm_history_compress", True)
    monkeypatch.setattr(plugin_config, "llm_compress_keep_rounds", 3)

    async def fake_chat(system, prompt, **kwargs):
        assert "摘要" in system
        return "旧对话的合并摘要"

    monkeypatch.setattr(llm, "llm_chat", fake_chat)

    history = _msgs(20)  # > 16 触发压缩
    summary = asyncio.run(llm._shrink_history(history, "更早的摘要"))
    assert summary == "旧对话的合并摘要"
    assert len(history) == 6  # keep_rounds*2 条原文
    assert history[-1]["content"] == "m19"
    assert history[0]["content"] == "m14"


def test_shrink_keeps_pending_history_on_error(monkeypatch):
    monkeypatch.setattr(plugin_config, "llm_max_context_rounds", 8)
    monkeypatch.setattr(plugin_config, "llm_history_compress", True)
    monkeypatch.setattr(plugin_config, "llm_compress_keep_rounds", 3)

    async def boom(*a, **kw):
        raise RuntimeError("LLM 挂了")

    monkeypatch.setattr(llm, "llm_chat", boom)

    history = _msgs(20)
    summary = asyncio.run(llm._shrink_history(history, "原有摘要"))
    assert summary == "原有摘要"
    assert history == _msgs(20)


def test_shrink_keeps_pending_history_on_summary_timeout(monkeypatch, caplog):
    monkeypatch.setattr(plugin_config, "llm_max_context_rounds", 8)
    monkeypatch.setattr(plugin_config, "llm_history_compress", True)
    monkeypatch.setattr(plugin_config, "llm_compress_keep_rounds", 3)
    monkeypatch.setattr(plugin_config, "llm_timeout", 0.05)
    calls = []

    async def slow(*a, **kw):
        calls.append(1)
        if len(calls) == 1:
            return "未完成的部分摘要"
        await asyncio.sleep(0.5)
        return "不应写入"

    monkeypatch.setattr(llm, "llm_chat", slow)

    history = _msgs(20)
    history[0]["content"] = "旧对话" * 1000
    before = list(history)
    summary = asyncio.run(llm._shrink_history(history, "原有摘要"))
    assert len(calls) == 2
    assert summary == "原有摘要" and history == before
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelname == "WARNING" and record.exc_info is None
    assert "压缩超时" in record.getMessage() and "旧对话" not in caplog.text


def test_shrink_allows_fallback_after_primary_timeout(monkeypatch):
    monkeypatch.setattr(plugin_config, "llm_timeout", 0.5)
    monkeypatch.setattr(plugin_config, "llm_api_key", "test")
    monkeypatch.setattr(plugin_config, "llm_max_context_rounds", 2)
    monkeypatch.setattr(plugin_config, "llm_compress_keep_rounds", 1)
    monkeypatch.setattr(plugin_config, "llm_history_compress", True)
    monkeypatch.setattr(llm, "_main_failures", 0)
    monkeypatch.setattr(llm, "_pick_order", lambda _: ["main", "fallback"])
    monkeypatch.setattr(llm, "_channel", lambda channel, _: (None, channel))
    calls = []

    async def call(client, model, messages):
        calls.append(model)
        if model == "main":
            await asyncio.Event().wait()
        return "备用模型生成的摘要"

    monkeypatch.setattr(llm, "_call_channel", call)
    history = _msgs(6)
    assert asyncio.run(llm._shrink_history(history, "")) == "备用模型生成的摘要"
    assert calls == ["main", "fallback"] and history == _msgs(6)[-2:]


def test_shrink_disabled_truncates(monkeypatch):
    monkeypatch.setattr(plugin_config, "llm_max_context_rounds", 8)
    monkeypatch.setattr(plugin_config, "llm_history_compress", False)

    history = _msgs(20)
    summary = asyncio.run(llm._shrink_history(history, ""))
    assert len(history) == 16
    assert summary == ""


def test_shrink_caps_keep_rounds_at_max(monkeypatch):
    monkeypatch.setattr(plugin_config, "llm_max_context_rounds", 2)
    monkeypatch.setattr(plugin_config, "llm_history_compress", True)
    monkeypatch.setattr(plugin_config, "llm_compress_keep_rounds", 6)

    async def summarize(*args):
        return "旧对话"

    monkeypatch.setattr(llm, "_summarize_history", summarize)
    history = _msgs(6)
    assert asyncio.run(llm._shrink_history(history, "")) == "旧对话"
    assert history == _msgs(6)[-4:]


def test_summary_batches_cover_all_consumed_messages(monkeypatch):
    prompts = []

    async def fake_chat(system, prompt):
        prompts.append(prompt)
        return "更新的摘要"

    monkeypatch.setattr(llm, "llm_chat", fake_chat)
    old_messages = _msgs(4)
    old_messages[0]["content"] = "长" * 4500
    old_messages[2]["content"] = "必须保留这条更正"
    result = asyncio.run(llm._summarize_history("旧摘要", old_messages))
    assert result == "更新的摘要"
    assert len(prompts) >= 3
    assert "旧摘要" in prompts[0] and "必须保留这条更正" in prompts[-1]
    assert all(len(prompt) <= 3000 for prompt in prompts)


def test_compaction_runs_off_reply_path_and_keeps_new_messages(monkeypatch, tmp_path):
    chat_store.init(tmp_path / "chat.db")
    monkeypatch.setattr(plugin_config, "llm_api_key", "test")
    monkeypatch.setattr(plugin_config, "llm_max_context_rounds", 2)
    monkeypatch.setattr(plugin_config, "llm_compress_keep_rounds", 1)
    monkeypatch.setattr(plugin_config, "llm_history_compress", True)
    monkeypatch.setattr(llm, "_pick_order", lambda _: ["main"])
    monkeypatch.setattr(llm, "_channel", lambda *_: (None, "test"))
    key = "p:501:501"
    chat_store.save_session(key, _msgs(4))
    tasks = []
    monkeypatch.setattr(llm, "spawn", lambda coro: tasks.append(asyncio.create_task(coro)))

    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def compact(*args):
            started.set()
            await release.wait()
            return "完成的摘要"

        async def reply(*args):
            return "正常回复"

        monkeypatch.setattr(llm, "_summarize_history", compact)
        monkeypatch.setattr(llm, "_call_channel", reply)
        assert await asyncio.wait_for(llm.llm_chat("sys", "第一条新消息", key), 1) == "正常回复"
        await asyncio.wait_for(started.wait(), 1)
        assert await llm.llm_chat("sys", "第二条新消息", key) == "正常回复"
        release.set()
        await asyncio.gather(*tasks)

    asyncio.run(run())
    history, summary = chat_store.load_session_full(key)
    assert summary == "完成的摘要"
    assert [m["content"] for m in history if m["role"] == "user"] == ["第一条新消息", "第二条新消息"]
