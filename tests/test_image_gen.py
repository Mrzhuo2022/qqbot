"""图像生成共享模块测试：配置门控、b64/URL 解析、兼容参数回退、同主机直连。"""

import asyncio
import base64
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import BadRequestError
from openai.types.image import Image

from src.plugins import image_gen as draw
from src.plugins.image_gen import parse_nl_prompt
from src.shared import image_gen
from src.shared.config import plugin_config


def _cfg(monkeypatch, **kw):
    monkeypatch.setattr(plugin_config, "image_gen_api_key", kw.get("key", "sk-test"))
    monkeypatch.setattr(plugin_config, "image_gen_model", kw.get("model", "test-model"))
    monkeypatch.setattr(plugin_config, "image_gen_base_url", kw.get("base", ""))
    monkeypatch.setattr(plugin_config, "image_gen_size", kw.get("size", "1024x1024"))


class _FakeResp:
    def __init__(self, items):
        self.data = items


def _bad_request_error():
    req = httpx.Request("POST", "https://api.example.com/v1/images/generations")
    resp = httpx.Response(400, request=req, json={"error": {"message": "unknown param"}})
    return BadRequestError("unknown param", response=resp, body=None)


def test_ready_requires_key_and_model(monkeypatch):
    _cfg(monkeypatch, key="", model="")
    assert not image_gen.image_gen_ready()
    _cfg(monkeypatch, key="sk-test", model="")
    assert not image_gen.image_gen_ready()
    _cfg(monkeypatch)
    assert image_gen.image_gen_ready()


def test_generate_b64(monkeypatch):
    _cfg(monkeypatch)
    raw = b"PNG-DATA"
    captured = {}

    class _FakeImages:
        async def generate(self, **kwargs):
            captured.update(kwargs)
            return _FakeResp([
                Image(b64_json=base64.b64encode(raw).decode())
            ])

    class _FakeClient:
        def __init__(self):
            self.images = _FakeImages()

    monkeypatch.setattr(image_gen, "_client", lambda *_a: _FakeClient())
    out = asyncio.run(image_gen.generate("一只猫"))
    assert out == raw
    assert captured["model"] == "test-model"
    assert captured["size"] == "1024x1024"
    assert captured["response_format"] == "b64_json"


def test_generate_retries_without_optional_params(monkeypatch):
    _cfg(monkeypatch)
    calls = []

    class _FakeImages:
        async def generate(self, **kwargs):
            calls.append(kwargs)
            if "response_format" in kwargs:
                raise _bad_request_error()
            return _FakeResp([Image(b64_json=base64.b64encode(b"ok").decode())])

    class _FakeClient:
        def __init__(self):
            self.images = _FakeImages()

    monkeypatch.setattr(image_gen, "_client", lambda *_a: _FakeClient())
    out = asyncio.run(image_gen.generate("一只猫"))
    assert out == b"ok"
    assert len(calls) == 2
    assert "response_format" not in calls[1] and "size" not in calls[1]


def test_generate_url_download(monkeypatch):
    _cfg(monkeypatch)

    class _FakeImages:
        async def generate(self, **kwargs):
            return _FakeResp([Image(url="https://img.example.com/pic.png")])

    class _FakeClient:
        def __init__(self):
            self.images = _FakeImages()

    async def fake_fetch(url, **kw):
        assert url == "https://img.example.com/pic.png"
        return httpx.Response(200, content=b"URL-BYTES", request=httpx.Request("GET", url))

    monkeypatch.setattr(image_gen, "_client", lambda *_a: _FakeClient())
    monkeypatch.setattr(image_gen, "safe_fetch", fake_fetch)
    assert asyncio.run(image_gen.generate("一只猫")) == b"URL-BYTES"


def test_generate_url_rejects_cross_host_unsafe(monkeypatch):
    """服务返回的内网/异主机 URL：safe_fetch 拦下后不放行直连。"""
    _cfg(monkeypatch, base="https://api.example.com/v1")

    class _FakeImages:
        async def generate(self, **kwargs):
            return _FakeResp([Image(url="https://169.254.169.254/latest")])

    class _FakeClient:
        def __init__(self):
            self.images = _FakeImages()

    from src.shared.fetch import UnsafeURL

    async def fake_fetch(url, **kw):
        raise UnsafeURL("内网")

    monkeypatch.setattr(image_gen, "_client", lambda *_a: _FakeClient())
    monkeypatch.setattr(image_gen, "safe_fetch", fake_fetch)
    with pytest.raises(UnsafeURL):
        asyncio.run(image_gen.generate("一只猫"))


def test_generate_url_allows_same_origin_direct(monkeypatch):
    """本机生图服务只允许同协议、主机和端口的图片 URL 直连。"""
    _cfg(monkeypatch, base="http://127.0.0.1:8787/v1")

    class _FakeImages:
        async def generate(self, **kwargs):
            return _FakeResp([Image(url="http://127.0.0.1:8787/img/1.png")])

    class _FakeClient:
        def __init__(self):
            self.images = _FakeImages()

    from src.shared.fetch import UnsafeURL

    async def fake_fetch(url, **kw):
        raise UnsafeURL("本机地址被 SSRF 防护拦截")

    class _FakeHttp:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        @asynccontextmanager
        async def stream(self, method, url, **kw):
            assert url == "http://127.0.0.1:8787/img/1.png"
            yield httpx.Response(
                200, content=b"LOCAL-BYTES", request=httpx.Request(method, url),
            )

    monkeypatch.setattr(image_gen, "_client", lambda *_a: _FakeClient())
    monkeypatch.setattr(image_gen, "safe_fetch", fake_fetch)
    monkeypatch.setattr(image_gen.httpx, "AsyncClient", _FakeHttp)
    assert asyncio.run(image_gen.generate("一只猫")) == b"LOCAL-BYTES"
    with pytest.raises(UnsafeURL):
        asyncio.run(image_gen._download("http://127.0.0.1:8788/img/1.png"))


def test_generate_unconfigured_raises(monkeypatch):
    _cfg(monkeypatch, key="", model="")
    with pytest.raises(RuntimeError):
        asyncio.run(image_gen.generate("一只猫"))

# ── 自然语言触发解析（parse_nl_prompt）──────────────────────


def test_nl_prompt_basic_forms():
    assert parse_nl_prompt("画一张戴墨镜的橘猫") == "戴墨镜的橘猫"
    assert parse_nl_prompt("画个夕阳下的海滩") == "夕阳下的海滩"
    assert parse_nl_prompt("画只橘猫在打鼓") == "橘猫在打鼓"
    assert parse_nl_prompt("帮我画一张赛博朋克城市") == "赛博朋克城市"
    assert parse_nl_prompt("给我画一幅星空") == "星空"
    assert parse_nl_prompt("麻烦画个猪") == "猪"


def test_nl_prompt_strips_trailing_particles():
    assert parse_nl_prompt("画一张猫吧") == "猫"
    assert parse_nl_prompt("画一个城堡。") == "城堡"


def test_nl_prompt_rejects_non_imperative():
    # 没有量词的「画」开头闲聊、别人画的叙述句、问句、命令都不触发
    assert parse_nl_prompt("画画好难") is None
    assert parse_nl_prompt("画得不错") is None
    assert parse_nl_prompt("他画了一张地图") is None
    assert parse_nl_prompt("我画了个圈") is None
    assert parse_nl_prompt("画一张猫吗？") is None
    assert parse_nl_prompt("画一张猫要多久") is None
    assert parse_nl_prompt("/生图 猫") is None
    assert parse_nl_prompt("") is None
    assert parse_nl_prompt("今天天气不错") is None

@pytest.mark.parametrize("state", ["full", "timeout", "cancel"])
def test_draw_queue_limits_and_cancellation(monkeypatch, state):
    class Finished(Exception):
        pass

    async def finish(*args):
        raise Finished(*args)

    matcher = SimpleNamespace(finish=finish)
    notice = AsyncMock()
    generate = AsyncMock()
    monkeypatch.setattr(draw, "_gen_lock", asyncio.Lock())
    monkeypatch.setattr(draw, "_admitted", 1)
    monkeypatch.setattr(draw, "_limiter", SimpleNamespace(check=lambda _: True))
    monkeypatch.setattr(draw, "send_notice", notice)
    monkeypatch.setattr(image_gen, "generate", generate)
    monkeypatch.setattr(plugin_config, "image_gen_queue_size", 0 if state == "full" else 1)
    monkeypatch.setattr(plugin_config, "image_gen_queue_timeout", 0.05)

    async def run():
        async with draw._gen_lock:
            task = asyncio.create_task(draw._do_draw(matcher, SimpleNamespace(user_id=7), "猫"))
            if state == "cancel":
                await asyncio.sleep(0)
                assert draw._admitted == 2
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(Finished, match="已满" if state == "full" else "排队超时"):
                    await task
            assert draw._gen_lock.locked()
            assert draw._admitted == 1

    asyncio.run(run())
    generate.assert_not_awaited()
    assert notice.await_count == int(state != "full")
