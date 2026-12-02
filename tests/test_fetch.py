"""SSRF 防护的地址判定测试（不依赖外网的纯函数部分）+ safe_fetch 流式行为。"""

import asyncio
import gzip

import httpx
import pytest

from src.shared import fetch as fetch_mod
from src.shared.config import plugin_config
from src.shared.fetch import PayloadTooLarge, UnsafeURL, ip_allowed, safe_fetch


def test_ip_allowed_public():
    assert ip_allowed("8.8.8.8")
    assert ip_allowed("1.1.1.1")
    assert ip_allowed("2606:4700:4700::1111")


def test_ip_allowed_blocks_private_ranges():
    for bad in (
        "127.0.0.1",          # 环回
        "10.0.0.5",           # 内网 A
        "172.16.1.1",         # 内网 B
        "192.168.1.1",        # 内网 C
        "169.254.169.254",    # 云元数据 / 链路本地
        "100.64.0.10",       # 运营商共享地址
        "0.0.0.0",            # 未指定
        "224.0.0.1",          # 组播
        "240.0.0.1",          # 保留
        "::1",                # v6 环回
        "fe80::1",            # v6 链路本地
        "fd00::1",            # v6 私有
        "fe80::1%eth0",       # 带 scope id
        "not-an-ip",
    ):
        assert not ip_allowed(bad), bad


def test_ip_allowed_blocks_ipv4_mapped_disguise():
    # ::ffff: 前缀包裹的内网地址不能因 v6 身份而漏过
    assert not ip_allowed("::ffff:127.0.0.1")
    assert not ip_allowed("::ffff:192.168.1.1")
    assert not ip_allowed("::ffff:169.254.169.254")
    assert ip_allowed("::ffff:8.8.8.8")


def test_ip_allowed_extra_nets_config(monkeypatch):
    monkeypatch.setattr(plugin_config, "ssrf_allow_nets", ["198.18.0.0/15"])
    assert ip_allowed("198.18.40.243")
    # 放行网段不能波及其他内网
    assert not ip_allowed("192.168.1.1")
    # 非法网段配置不炸，仅忽略
    monkeypatch.setattr(plugin_config, "ssrf_allow_nets", ["not-a-net"])
    assert not ip_allowed("198.18.40.243")


def test_resolve_public_ips_ip_literal():
    assert fetch_mod._resolve_public_ips("8.8.8.8") == ["8.8.8.8"]
    assert not fetch_mod._resolve_public_ips("127.0.0.1")
    assert not fetch_mod._resolve_public_ips("192.168.1.100")


def test_host_allowed_localhost_resolves_to_loopback():
    # hosts 文件解析，不依赖外网
    assert not fetch_mod._resolve_public_ips("localhost")


@pytest.mark.parametrize("url", [
    "ftp://example.com/x", "http://", "notaurl", "https://user:pass@example.com/",
    "http://127.0.0.1:8080/", "http://169.254.169.254/", "http://[::1]:8080/",
])
def test_safe_fetch_rejects_invalid_or_nonpublic_url(url):
    with pytest.raises(UnsafeURL):
        asyncio.run(safe_fetch(url))


# ── safe_fetch：流式读取、体积上限、重定向 ────────────────


@pytest.fixture
def allow_all_urls(monkeypatch):
    monkeypatch.setattr(fetch_mod, "_resolve_public_ips", lambda host: ["8.8.8.8"])


def test_safe_fetch_roundtrip(allow_all_urls):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/html; charset=utf-8"}, content="你好".encode()
        )

    resp = asyncio.run(safe_fetch("https://example.com/page", _transport=httpx.MockTransport(handler)))
    assert resp.status_code == 200
    assert resp.text == "你好"
    assert "text/html" in resp.headers["content-type"]
    assert str(resp.url) == "https://example.com/page"


def test_safe_fetch_rejects_oversize_content_length(allow_all_urls):
    # Content-Length 超限：连 body 都不用下就拒绝
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-length": str(10 * 1024 * 1024)}, content=b"tiny"
        )

    with pytest.raises(PayloadTooLarge):
        asyncio.run(
            safe_fetch(
                "https://example.com/big",
                max_bytes=1024,
                _transport=httpx.MockTransport(handler),
            )
        )


def test_safe_fetch_cuts_off_streamed_body(allow_all_urls):
    # 没有 Content-Length 时靠流式累计兜底，超限中途掐断
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 10_000)

    with pytest.raises(PayloadTooLarge):
        asyncio.run(
            safe_fetch(
                "https://example.com/stream",
                max_bytes=1024,
                _transport=httpx.MockTransport(handler),
            )
        )


def test_safe_fetch_follows_redirect(allow_all_urls):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/short":
            return httpx.Response(302, headers={"location": "https://example.com/final"})
        return httpx.Response(200, content=b"landing")

    resp = asyncio.run(safe_fetch("https://example.com/short", _transport=httpx.MockTransport(handler)))
    assert resp.status_code == 200
    assert resp.text == "landing"
    assert str(resp.url) == "https://example.com/final"


def test_safe_fetch_default_limit_from_config(allow_all_urls, monkeypatch):
    monkeypatch.setattr(plugin_config, "fetch_max_mb", 1)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (2 * 1024 * 1024))

    with pytest.raises(PayloadTooLarge):
        asyncio.run(
            safe_fetch("https://example.com/mb", _transport=httpx.MockTransport(handler))
        )


def test_safe_fetch_read_body_false_skips_content(allow_all_urls):
    """read_body=False：正文不读不解码（坏压缩数据也带不动），仍拿到最终 URL。"""

    reads = []

    async def handler(request: httpx.Request) -> httpx.Response:
        # 异步流式响应，模拟「声称 gzip 实际是坏数据」的服务端
        async def bad_body():
            reads.append(True)
            yield b"plain text"

        return httpx.Response(200, headers={"content-encoding": "gzip"}, content=bad_body())

    transport = httpx.MockTransport(handler)
    resp = asyncio.run(
        safe_fetch(
            "https://example.com/redirect-target",
            read_body=False,
            _transport=transport,
        )
    )
    assert resp.status_code == 200
    assert resp.content == b""  # 正文被跳过
    assert str(resp.url) == "https://example.com/redirect-target"
    assert not reads

    # 正文模式在服务端谎报 gzip 时回读原始字节，即使重定向额度为零。
    resp = asyncio.run(
        safe_fetch("https://example.com/redirect-target", max_redirects=0, _transport=transport)
    )
    assert resp.content == b"plain text"
    assert len(reads) == 2


def test_safe_fetch_read_body_false_still_validates_redirects(monkeypatch):
    """read_body=False 的重定向逐跳校验照常：跳到内网一样拒绝。"""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://127.0.0.1/x"})

    # 第一跳放行，仅 127.0.0.1 走拒绝路径；断言错误信息证明是第二跳拒的
    # 内网目标，而不是第一跳 DNS 失败碰巧抛错（离线环境也能测准）
    monkeypatch.setattr(
        fetch_mod, "_resolve_public_ips",
        lambda host: [] if host == "127.0.0.1" else ["8.8.8.8"],
    )
    with pytest.raises(UnsafeURL) as ei:
        asyncio.run(
            safe_fetch(
                "https://example.com/jump",
                read_body=False,
                max_redirects=2,
                _transport=httpx.MockTransport(handler),
            )
        )
    assert "127.0.0.1" in str(ei.value)


@pytest.mark.parametrize("redirect", [
    "http://example.com/final", "https://example.com:8443/final", "https://other.example/final",
])
def test_fetch_pins_ip_and_strips_credentials_on_origin_change(allow_all_urls, redirect):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/start":
            return httpx.Response(302, headers={
                "location": redirect, "set-cookie": "session=server; Path=/",
            })
        return httpx.Response(200, content=b"ok")

    resp = asyncio.run(safe_fetch(
        "https://example.com/start", _transport=httpx.MockTransport(handler),
        headers={"cookie": "session=client", "authorization": "Bearer token", "referer": "source"},
    ))
    first, second = requests
    assert first.url.host == second.url.host == "8.8.8.8"
    assert first.headers["host"] == "example.com"
    assert first.extensions["sni_hostname"] == "example.com"
    assert first.headers["cookie"] == "session=client"
    assert second.headers["host"] == httpx.URL(redirect).netloc.decode()
    assert not {"cookie", "authorization", "referer"}.intersection(second.headers)
    assert str(resp.url) == redirect


def test_bounded_gzip_decoding(allow_all_urls):
    body = b"x" * 100_000

    def handler(request):
        async def chunks():
            yield gzip.compress(body)

        return httpx.Response(200, headers={"content-encoding": "gzip"}, content=chunks())

    transport = httpx.MockTransport(handler)
    response = asyncio.run(safe_fetch("https://example.com/", _transport=transport))
    assert response.content == body
    with pytest.raises(PayloadTooLarge):
        asyncio.run(safe_fetch("https://example.com/", max_bytes=1024, _transport=transport))
