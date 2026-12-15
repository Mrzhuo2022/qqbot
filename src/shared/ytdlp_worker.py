"""独立 yt-dlp 进程，只经标准输入输出传递本次任务所需字段。"""

import json
import re
import sys
from contextlib import redirect_stdout
from urllib.parse import urlsplit

import yt_dlp
from yt_dlp.extractor.bilibili import BiliBiliIE
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import DownloadError

_ERROR_PATTERNS = (
    (r"-352\b", "B站风控 -352"),
    (r"timed? out|timeout", "网络超时"),
    (r"connection reset|connection aborted|remote end closed|unexpected.eof", "连接中断"),
    (r"ffmpeg is not installed|ffmpeg not found", "未找到 FFmpeg"),
    (r"postprocessing|ffmpeg", "音视频后处理失败"),
    (r"requested format is not available", "无可用的目标格式"),
    (r"login required|log in|sign in|需要登录", "需要登录"),
    (r"no space left", "磁盘空间不足"),
    (r"permission denied", "文件访问被拒绝"),
)


def _error_summary(exc: Exception) -> str:
    """只传递固定分类和数字。原始异常可能含 Cookie、签名链接或视频标题。"""
    text = str(exc)
    short = re.search(r"Downloaded ([0-9]{1,18}) bytes, expected ([0-9]{1,18}) bytes", text)
    http = re.search(r"HTTP Error ([1-5][0-9]{2})\b", text)
    if short:
        reason = f"下载中断，收到 {short[1]} 字节，预期 {short[2]} 字节"
    elif http:
        reason = f"HTTP {http[1]}"
    else:
        reason = next(
            (label for pattern, label in _ERROR_PATTERNS if re.search(pattern, text, re.I)),
            "未分类错误",
        )
    retries = re.search(r"Giving up after ([0-9]{1,3}) retries", text)
    suffix = f"（已重试 {retries[1]} 次）" if retries else ""
    return f"{type(exc).__name__} · {reason}{suffix}"


class _DownloadLog:
    """yt-dlp 遇到大小上限时可能只输出提示并返回，未抛异常。"""

    def __init__(self) -> None:
        self.oversized = False
        self.cdn_events: list[str] = []

    def debug(self, message: str) -> None:
        if message.lstrip().startswith("[download] File is larger than max-filesize"):
            self.oversized = True

    def warning(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        pass


def _cdn_host(url: str) -> str:
    """仅接受 B 站媒体域名，日志不含签名、路径或用户信息。"""
    try:
        parsed = urlsplit(url)
        # B 站 MCDN 音轨实测会使用 HTTPS 8082。
        if parsed.scheme != "https" or parsed.username is not None:
            return ""
        if parsed.port not in (None, 443, 8082):
            return ""
        host = parsed.hostname or ""
    except ValueError:
        return ""
    return host if re.fullmatch(r"[a-z0-9.-]+\.bilivideo\.(?:com|cn)", host) else ""


def _track_urls(track: dict) -> list[str]:
    """只在同一条 DASH 轨道内切换。每台主机先试一个地址，再试同主机的其他签名。"""
    primary = track.get("baseUrl") or track.get("base_url") or track.get("url")
    backups = track.get("backupUrl") or track.get("backup_url")
    if not isinstance(primary, str) or not isinstance(backups, list):
        return []
    urls = [primary]
    hosts = {_cdn_host(primary)}
    same_host = []
    for url in backups:
        if not isinstance(url, str) or url in urls or url in same_host:
            continue
        host = _cdn_host(url)
        if host:
            (same_host if host in hosts else urls).append(url)
            hosts.add(host)
    return urls + same_host


class _BiliIE(BiliBiliIE):
    """补回 yt-dlp 提取格式时省略的同轨备用 URL，不改变选轨逻辑。"""

    IE_NAME = BiliBiliIE.IE_NAME

    @classmethod
    def ie_key(cls):
        return BiliBiliIE.ie_key()

    def extract_formats(self, play_info):
        formats = super().extract_formats(play_info)
        dash = (play_info or {}).get("dash") or {}
        by_url = {fmt["url"]: fmt for fmt in formats if fmt.get("url")}
        tracks = [
            *(dash.get("video") or []), *(dash.get("audio") or []),
            *((dash.get("dolby") or {}).get("audio") or []),
            (dash.get("flac") or {}).get("audio"),
        ]
        for track in tracks:
            if isinstance(track, dict):
                urls = _track_urls(track)
                if len(urls) > 1 and urls[0] in by_url:
                    by_url[urls[0]]["_bili_cdn"] = urls
        return formats


class _BiliDL(yt_dlp.YoutubeDL):
    def dl(self, name, info, subtitle=False, test=False):
        urls = info.get("_bili_cdn")
        if subtitle or test or not urls or info.get("url") != urls[0]:
            return super().dl(name, info, subtitle, test)

        # 单个 worker 串行下载各轨。把 HTTP 重试预算移到节点轮换层，
        # 每次沿用原文件名，由 yt-dlp 校验 Range 并续写已有的 .part。
        retries = self.params.get("retries", 0)
        track = "音频" if info.get("vcodec") == "none" else "视频"
        events = self.params["logger"].cdn_events
        self.params["retries"] = 0
        try:
            for attempt in range(retries + 1):
                url = urls[attempt % len(urls)]
                host = _cdn_host(url) or "主节点"
                try:
                    result = super().dl(name, {**info, "url": url})
                except (DownloadError, HTTPError, TransportError) as exc:
                    # HttpFD 在重试耗尽时会把网络错误包装为 DownloadError。
                    # 文件写入等本地错误应直接上报。
                    markers = ("[download] Got error:", "Did not get any data blocks")
                    if isinstance(exc, DownloadError) and not any(m in str(exc) for m in markers):
                        raise
                    if isinstance(exc, HTTPError):
                        exc.close()
                    events.append(f"{track} {host} 失败（{_error_summary(exc)}）")
                    if attempt == retries:
                        raise DownloadError(f"{exc}. Giving up after {attempt} retries") from exc
                    continue
                if attempt and result[0]:
                    events.append(f"{track} {host} 下载成功")
                return result
        finally:
            self.params["retries"] = retries


def _extract(request: dict, log: _DownloadLog) -> dict:
    opts = request["options"]
    opts["logger"] = log
    if "match_filter" in opts:
        opts["match_filter"] = yt_dlp.utils.match_filter_func(opts["match_filter"])
    bili = request["download"] and opts.get("allowed_extractors") == ["bilibili"]
    downloader = _BiliDL if bili else yt_dlp.YoutubeDL
    with redirect_stdout(sys.stderr), downloader(opts) as ydl:
        if bili:
            ydl.add_info_extractor(_BiliIE())
        info = ydl.extract_info(request["url"], download=request["download"]) or {}
    if log.oversized:
        return {"oversized": True}
    result = {
        key: info[key]
        for key in ("id", "title", "duration", "description", "uploader", "filepath", "_filename")
        if key in info
    }
    if "entries" in info:
        result["entries"] = []
    result["requested_downloads"] = [
        {"filepath": item.get("filepath")}
        for item in info.get("requested_downloads") or []
        if isinstance(item, dict)
    ]
    return result


def main() -> None:
    request = json.load(sys.stdin.buffer)
    log = _DownloadLog()
    try:
        result = _extract(request, log)
    except Exception as exc:
        result = {"error": _error_summary(exc)}
    if log.cdn_events:
        result["cdn_events"] = log.cdn_events
    sys.stdout.buffer.write(json.dumps(result).encode())


if __name__ == "__main__":
    main()
