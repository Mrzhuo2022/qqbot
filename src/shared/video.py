"""媒体插件共用的进程管理、下载额度与视频回执处理。"""

import asyncio
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from nonebot.adapters.onebot.v11 import MessageSegment
from nonebot.adapters.onebot.v11.exception import ActionFailed
from nonebot.exception import NetworkError, WebSocketClosed

from src.shared.config import plugin_config
from src.shared.rate_limit import RateLimiter

logger = logging.getLogger("video")
download_lock = asyncio.Lock()
download_limiter = RateLimiter(plugin_config.bili_dl_per_min, 60)
_VIDEO_ACK_TIMEOUT = 120
_UNCERTAIN_ACK_RE = re.compile(r"timeout|timed out|超时|EventChecker\s+Failed", re.I)


_VIDEO_SUFFIXES = (".mp4", ".mkv", ".webm", ".flv")
_CACHE_STEM = re.compile(r"(?:BV[A-Za-z0-9]+(?:_p\d+)?|(?:xhs|douyin|heybox)_[A-Za-z0-9]+)")
_sending: Counter[Path] = Counter()
_unconfirmed: dict[Path, float] = {}


def cached_video(path: Path) -> Path | None:
    if not plugin_config.bili_video_keep:
        return None
    limit = plugin_config.bili_video_max_mb * 1024 * 1024
    for suffix in _VIDEO_SUFFIXES:
        candidate = path.with_suffix(suffix)
        with suppress(FileNotFoundError):
            if (
                candidate.is_file()
                and not candidate.is_symlink()
                and 0 < candidate.stat().st_size <= limit
            ):
                return candidate
    return None


def cleanup_video_cache(directory: Path) -> int:
    """只清理机器人生成的缓存文件，跳过临时目录和仍在上传的文件。"""
    if not directory.is_dir():
        return 0
    cap = plugin_config.bili_video_cache_mb * 1024 * 1024
    days = plugin_config.bili_video_keep_days
    cutoff = time.time() - days * 86400
    files = []
    for path in directory.iterdir():
        if path.suffix not in _VIDEO_SUFFIXES or not _CACHE_STEM.fullmatch(path.stem):
            continue
        with suppress(FileNotFoundError):
            if path.is_file() and not path.is_symlink():
                stat = path.stat()
                files.append((stat.st_mtime, path, stat.st_size))
    total = sum(size for _, _, size in files)
    removed = 0
    for modified, path, size in sorted(files):
        if not ((days > 0 and modified < cutoff) or (cap > 0 and total > cap)):
            break
        if _sending[path] or _unconfirmed.get(path, 0) > time.monotonic():
            continue
        try:
            if path.stat().st_mtime != modified:
                continue
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("无法清理视频缓存 %s：%s", path.name, type(exc).__name__)
            continue
        else:
            removed += 1
        total -= size
    return removed


def ffmpeg_executable() -> str | None:
    configured = plugin_config.ffmpeg_path.strip()
    if configured and Path(configured).is_dir():
        return shutil.which("ffmpeg", path=configured)
    return shutil.which(configured or "ffmpeg")


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """只终止本次启动的媒体进程及其合成子进程，等待退出后才能回收工作目录。"""
    if proc.returncode is None:
        if os.name == "nt":
            with suppress(OSError, subprocess.TimeoutExpired):
                await asyncio.to_thread(
                    subprocess.run,
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=5,
                    check=False,
                )
        else:
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
        if proc.returncode is None:
            with suppress(ProcessLookupError, PermissionError):
                proc.kill()
    # communicate 被取消时，仍需读完管道缓冲才能可靠地等到 transport 关闭。
    if proc.stdout is not None:
        await proc.stdout.read()
    await proc.wait()


class MediaProcessError(RuntimeError):
    """只包含退出码或子进程返回的脱敏诊断，可写日志。"""


async def run_media_process(*args: str, payload: bytes | None = None) -> bytes:
    """调用方用 wait_for 设置整个操作的期限。密钥只通过管道传递。"""
    flags = (
        {"creationflags": subprocess.CREATE_NO_WINDOW}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdin=asyncio.subprocess.PIPE if payload is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        **flags,
    )
    try:
        stdout, _ = await proc.communicate(payload)
    finally:
        if proc.returncode is None:
            await _terminate(proc)
    if proc.returncode:
        raise MediaProcessError(f"媒体处理失败，退出码 {proc.returncode}")
    return stdout


async def extract_video(url: str, options: dict, *, download: bool) -> dict:
    payload = json.dumps({"url": url, "options": options, "download": download}).encode()
    worker = Path(__file__).with_name("ytdlp_worker.py")
    raw = await run_media_process(sys.executable, "-I", str(worker), payload=payload)
    result = json.loads(raw)
    events = result.pop("cdn_events", None)
    if events:
        bv = re.search(r"/(BV[a-zA-Z0-9]{10})", url)
        logger.info("B站 CDN %s：%s", bv[1] if bv else "", " → ".join(events))
    if "error" in result:
        raise MediaProcessError(f"yt-dlp {result['error']}")
    return result


def _video_delivery_uncertain(exc: Exception) -> bool:
    if isinstance(exc, (NetworkError, WebSocketClosed, OSError, asyncio.TimeoutError)):
        return True
    if isinstance(exc, ActionFailed):
        details = " ".join(str(exc.info.get(key, "")) for key in ("message", "wording"))
        return bool(_UNCERTAIN_ACK_RE.search(details))
    return False


async def send_video_file(matcher, path: Path, api_timeout: float | None) -> bool:
    """提交视频一次。返回是否可以立即清理临时文件。"""
    segment = MessageSegment.video(path.resolve().as_uri())
    timeout = None if api_timeout is None else max(api_timeout, _VIDEO_ACK_TIMEOUT)
    _sending[path] += 1
    try:
        await matcher.send(segment, _timeout=timeout)
    except Exception as exc:
        if _video_delivery_uncertain(exc):
            if plugin_config.bili_video_keep:
                _unconfirmed[path] = time.monotonic() + 300
                asyncio.get_running_loop().call_later(300, _expire_upload, path)
            logger.warning("QQ 未确认视频送达：%s（%s）", path.name, type(exc).__name__)
            return False
        logger.exception("视频发送失败：%s", path.name)
        await matcher.send("视频已下载，但发送失败，稍后再试试吧")
    finally:
        _sending[path] -= 1
        if not _sending[path]:
            del _sending[path]
    return True


def _expire_upload(path: Path) -> None:
    if _unconfirmed.get(path, 0) <= time.monotonic():
        _unconfirmed.pop(path, None)


async def cleanup_unconfirmed(workdir: TemporaryDirectory, delay: float = 300) -> None:
    try:
        await asyncio.sleep(delay)
    finally:
        workdir.cleanup()
