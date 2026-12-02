"""带 SSRF 防护的安全抓取。

群友可以发任意链接让 bot 去抓，若不设防，内网服务（127.0.0.1、
192.168.x.x、云元数据 169.254.169.254 等）都会被探测且内容经总结回显到群里。
规则：只允许 http(s) + 解析后全部 IP 都是公网地址；重定向手动逐跳跟随，
每一跳都重新校验，并直接连接已校验的 IP；响应体流式读取并限制体积。
"""

import asyncio
import ipaddress
import socket
import zlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from src.shared.config import plugin_config


class UnsafeURL(Exception):
    """目标不是可抓取的公网地址。"""


class PayloadTooLarge(Exception):
    """响应体超过 max_bytes 上限，已在下载中途掐断。"""


def ip_allowed(raw: str) -> bool:
    """IP 字面量（v4/v6，含 scope id 形式）是否为可访问的公网地址。"""
    try:
        ip = ipaddress.ip_address(raw.split("%")[0])
    except ValueError:
        return False
    # IPv4-mapped IPv6（::ffff:1.2.3.4）按内嵌的 IPv4 判定，防伪装绕过
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # 放行网段优先：本机代理（Clash 等 fake-IP 模式）会把所有域名解析成
    # 198.18.0.0/15，由代理接管并转发，不是真实内网
    for net in plugin_config.ssrf_allow_nets:
        try:
            if ip in ipaddress.ip_network(net, strict=False):
                return True
        except ValueError:
            continue
    return (
        ip.is_global
        and not ip.is_reserved
        and not ip.is_multicast
        and not getattr(ip, "is_site_local", False)
    )


def _resolve_public_ips(host: str) -> list[str]:
    """保留系统地址排序，但任一结果不安全时拒绝整个主机。"""
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return []
    ips = list(dict.fromkeys(info[4][0] for info in infos))
    return ips if all(ip_allowed(ip) for ip in ips) else []


def _web_url(url: str | httpx.URL) -> httpx.URL:
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as e:
        raise UnsafeURL("无效的网页地址") from e
    if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo:
        raise UnsafeURL("仅接受不含用户名和密码的 HTTP(S) 地址")
    return parsed


def web_host(url: str, *, secure: bool = False) -> str:
    """取实际请求使用的域名；secure 要求标准 HTTPS 来源。"""
    try:
        parsed = _web_url(url)
    except UnsafeURL:
        return ""
    if secure and (parsed.scheme != "https" or parsed.port is not None):
        return ""
    return parsed.raw_host.decode("ascii").rstrip(".")


class _PublicTransport(httpx.AsyncBaseTransport):
    """连接已校验的地址，保留原 Host 和 TLS 证书校验的域名。"""

    def __init__(self, backend: httpx.AsyncBaseTransport | None):
        # 底层按 IP 复用连接。同一 IP 可能托管多个域名，禁用跨请求复用。
        self._backend = backend if backend is not None else httpx.AsyncHTTPTransport(
            limits=httpx.Limits(max_keepalive_connections=0),
        )

    async def aclose(self) -> None:
        await self._backend.aclose()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = _web_url(request.url)
        host = url.raw_host.decode("ascii")
        addresses = await asyncio.to_thread(_resolve_public_ips, host)
        if not addresses:
            raise UnsafeURL(f"拒绝抓取不可访问的公网主机：{host}")
        headers = httpx.Headers(request.headers)
        headers["Host"] = url.netloc.decode("ascii")
        extensions = {**request.extensions, "sni_hostname": host}
        for index, address in enumerate(addresses):
            # HTTPX 的 copy_with 对 IPv6 主机需要带方括号。
            pinned_host = f"[{address}]" if ":" in address else address
            pinned = httpx.Request(
                request.method, url.copy_with(host=pinned_host),
                headers=headers, stream=request.stream, extensions=extensions,
            )
            try:
                return await self._backend.handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if index == len(addresses) - 1:
                    raise
        raise AssertionError("已校验的地址列表为空")


@asynccontextmanager
async def _public_stream(
    url: str,
    headers: dict | None,
    timeout: float,
    max_redirects: int,
    transport: httpx.AsyncBaseTransport | None,
) -> AsyncIterator[httpx.Response]:
    url = _web_url(url)
    origin = (url.scheme, url.raw_host, url.port)
    original_headers = httpx.Headers(headers)
    original_headers.setdefault("Accept-Encoding", "identity")
    async with httpx.AsyncClient(
        timeout=timeout, transport=_PublicTransport(transport), trust_env=False,
    ) as client:
        for _ in range(max_redirects + 1):
            # 不沿用服务端 Set-Cookie。调用方提供的凭据仅限初始来源（协议、域名、端口）。
            client.cookies.clear()
            hop_headers = httpx.Headers(original_headers)
            if (url.scheme, url.raw_host, url.port) != origin:
                for name in ("cookie", "authorization", "referer"):
                    hop_headers.pop(name, None)
            async with client.stream("GET", url, headers=hop_headers, follow_redirects=False) as resp:
                if resp.is_redirect and resp.has_redirect_location:
                    # HTTPX 已按原域名解析相对地址，并保留了原始请求 URL。
                    url = _web_url(resp.next_request.url)
                    continue
                yield resp
                return
    raise UnsafeURL("重定向次数过多")


async def _bounded_chunks(
    resp: httpx.Response, max_bytes: int, *, raw: bool = False,
) -> AsyncIterator[bytes]:
    content_length = resp.headers.get("content-length", "")
    if content_length.isdigit() and int(content_length) > max_bytes:
        raise PayloadTooLarge(f"响应体积超过 {max_bytes} 字节")
    if resp.is_stream_consumed:
        if len(resp.content) > max_bytes:
            raise PayloadTooLarge(f"响应体超过 {max_bytes} 字节")
        yield resp.content
        return

    encoding = "identity" if raw else resp.headers.get("content-encoding", "identity")
    encoding = encoding.strip().lower()
    if encoding not in ("", "identity", "gzip", "deflate"):
        raise httpx.DecodingError("服务端返回了未协商的压缩编码", request=resp.request)
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    wire_bytes, written = 0, 0
    try:
        async for chunk in resp.aiter_raw():
            wire_bytes += len(chunk)
            if wire_bytes > max_bytes:
                raise PayloadTooLarge(f"响应体超过 {max_bytes} 字节，已中断下载")
            if encoding == "deflate" and decoder is None:
                decoder = zlib.decompressobj()
                try:
                    decoded = decoder.decompress(chunk, max_bytes + 1)
                except zlib.error:
                    decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    decoded = decoder.decompress(chunk, max_bytes + 1)
            else:
                decoded = decoder.decompress(chunk, max_bytes - written + 1) if decoder else chunk
            written += len(decoded)
            if written > max_bytes:
                raise PayloadTooLarge(f"响应体解压后超过 {max_bytes} 字节，已中断下载")
            if decoded:
                yield decoded
    except zlib.error as e:
        raise httpx.DecodingError("响应体与声明的压缩编码不匹配", request=resp.request) from e
    if decoder and wire_bytes and not decoder.eof:
        raise httpx.DecodingError("压缩响应体不完整", request=resp.request)


async def read_bounded(resp: httpx.Response, max_bytes: int, *, raw: bool = False) -> bytes:
    """读取带体积上限的响应正文。"""
    buf = bytearray()
    async for chunk in _bounded_chunks(resp, max_bytes, raw=raw):
        buf.extend(chunk)
    return bytes(buf)


async def safe_fetch(
    url: str,
    *,
    headers: dict | None = None,
    timeout: float = 20.0,
    max_redirects: int = 3,
    max_bytes: int | None = None,
    read_body: bool = True,
    _transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.Response:
    """抓取 URL，每一跳（含重定向目标）都校验公网地址，违规则抛 UnsafeURL。

    响应体流式读取，超过 max_bytes（默认 fetch_max_mb）中途掐断并抛
    PayloadTooLarge，防止把超大文件整个读进内存。
    read_body=False 时不读正文、不解码（响应体为空，仅供取 .url/.headers）：
    给只要「跳转后最终 URL」的调用方用，免疫服务端的压缩编码问题。
    """
    if max_bytes is None:
        max_bytes = plugin_config.fetch_max_mb * 1024 * 1024
    async def fetch(raw: bool) -> httpx.Response:
        async with _public_stream(url, headers, timeout, max_redirects, _transport) as resp:
            body = await read_bounded(resp, max_bytes, raw=raw) if read_body else b""
            return httpx.Response(
                resp.status_code, headers=_clean_transfer_headers(resp.headers),
                content=body, request=resp.request,
            )

    async def fetch_with_fallback() -> httpx.Response:
        try:
            return await fetch(raw=False)
        except httpx.DecodingError:
            # 部分 CDN 谎报 Content-Encoding。原样读一次，不占用重定向额度。
            return await fetch(raw=True)

    return await asyncio.wait_for(fetch_with_fallback(), timeout=timeout)


async def download_public_file(
    url: str, dest: Path, *, headers: dict, timeout: float, max_bytes: int,
) -> None:
    """流式下载到调用方的临时路径，调用方负责发布和清理。"""
    async with _public_stream(url, headers, timeout, 3, None) as resp:
        resp.raise_for_status()
        with dest.open("wb") as output:
            async for chunk in _bounded_chunks(resp, max_bytes):
                output.write(chunk)


async def fetch_image(url: str, *, headers: dict | None = None) -> tuple[bytes, str] | None:
    """下载常见图片格式，兼容没有正确 Content-Type 的 CDN。"""
    resp = await safe_fetch(url, headers=headers, max_bytes=plugin_config.image_max_mb * 1024 * 1024)
    resp.raise_for_status()
    data = resp.content
    for prefix, mime in (
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"BM", "image/bmp"),
    ):
        if data.startswith(prefix):
            return data, mime
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return data, "image/webp"
    return None


def _clean_transfer_headers(headers: httpx.Headers) -> httpx.Headers:
    """去掉解压相关的传输头：重建的响应体已是最终字节，这些头不再成立。"""
    cleaned = httpx.Headers(headers)
    cleaned.pop("content-encoding", None)
    cleaned.pop("content-length", None)
    return cleaned
