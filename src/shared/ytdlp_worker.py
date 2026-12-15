"""独立 yt-dlp 进程，只经标准输入输出传递本次任务所需字段。"""

import json
import re
import sys
from contextlib import redirect_stdout

import yt_dlp

_ERROR_PATTERNS = (
    (r"-352\b", "B站风控 -352"),
    (r"timed? out|timeout", "网络超时"),
    (r"connection reset|connection aborted|remote end closed", "连接中断"),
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

    oversized = False

    def debug(self, message: str) -> None:
        if message.lstrip().startswith("[download] File is larger than max-filesize"):
            self.oversized = True

    def warning(self, message: str) -> None:
        pass

    def error(self, message: str) -> None:
        pass


def _extract(request: dict) -> dict:
    opts = request["options"]
    log = _DownloadLog()
    opts["logger"] = log
    if "match_filter" in opts:
        opts["match_filter"] = yt_dlp.utils.match_filter_func(opts["match_filter"])
    with redirect_stdout(sys.stderr), yt_dlp.YoutubeDL(opts) as ydl:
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
    try:
        result = _extract(request)
    except Exception as exc:
        result = {"error": _error_summary(exc)}
    sys.stdout.buffer.write(json.dumps(result).encode())


if __name__ == "__main__":
    main()
