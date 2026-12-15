"""使用 yt-dlp 的 HTTP 下载器和内存响应验证分轨切换，不访问外网。"""

import asyncio
import io
import json
from unittest.mock import AsyncMock

import pytest
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError, TransportError
from yt_dlp.utils import DownloadError

from src.shared import video
from src.shared.ytdlp_worker import _BiliDL, _BiliIE, _DownloadLog, _error_summary

_VIDEO = "https://v.bilivideo.com/v-30032.m4s?token=secret"
_AUDIO = "https://a.mcdn.bilivideo.cn:8082/a-30280.m4s?token=secret"
_ALT = "https://backup.bilivideo.com/a-30280.m4s?token=secret"
_ALT2 = "https://second.bilivideo.com/a-30280.m4s?token=secret"
_VIDEO_ALT = "https://v2.bilivideo.com/v-30032.m4s?token=secret"


@pytest.fixture
def downloader():
    opts = {
        "allowed_extractors": ["bilibili"], "logger": _DownloadLog(), "retries": 3,
        "continuedl": True, "noprogress": True, "quiet": True, "cachedir": False,
    }
    with _BiliDL(opts) as ydl:
        ydl.add_info_extractor(_BiliIE())
        yield ydl


def _formats(ydl, backups):
    ie = ydl.get_info_extractor("BiliBili")
    formats = ie.extract_formats({"dash": {
        "video": [{
            "id": 32, "baseUrl": _VIDEO, "backupUrl": [_VIDEO_ALT],
            "mimeType": "video/mp4", "codecs": "avc1",
        }],
        "audio": [{
            "id": 30280, "base_url": _AUDIO, "backup_url": backups,
            "mime_type": "audio/mp4", "codecs": "mp4a",
        }],
    }})
    return {fmt["format_id"]: fmt for fmt in formats}


def test_extract_only_same_track_trusted_alternatives(downloader):
    same_host = _AUDIO + "&other=1"
    formats = _formats(downloader, [
        _AUDIO, same_host, _ALT, _ALT, None, "file:///tmp/test",
        "https://a.bilivideo.com.example.org/file", "https://evil@a.bilivideo.com/file",
        "https://[invalid", "http://a.bilivideo.com/file", "https://127.0.0.1/file",
    ])
    assert formats["30280"]["_bili_cdn"] == [_AUDIO, _ALT, same_host]
    assert formats["30032"]["_bili_cdn"] == [_VIDEO, _VIDEO_ALT]
    assert "_bili_cdn" not in _formats(downloader, [])["30280"]


def _response(url, data, *, size=None, start=0):
    headers = {"Content-Length": str(size or len(data))}
    if start:
        total = start + len(data)
        headers["Content-Range"] = f"bytes {start}-{total - 1}/{total}"
    return Response(io.BytesIO(data), url, headers, status=206 if start else 200)


@pytest.mark.parametrize("supports_range", [True, False])
def test_audio_switch_after_short_read(downloader, monkeypatch, tmp_path, supports_range):
    formats = _formats(downloader, [_ALT])
    requests = []
    data = b"audio" * 4096

    def open_track(req):
        requests.append((req.url, req.headers.get("Range")))
        if req.url == _VIDEO:
            return _response(req.url, b"video")
        if req.url == _AUDIO:
            return _response(req.url, data[:4096], size=len(data))
        assert req.url == _ALT
        if supports_range:
            return _response(req.url, data[4096:], start=4096)
        return _response(req.url, data)

    monkeypatch.setattr(downloader, "urlopen", open_track)
    v, a = tmp_path / "v.mp4", tmp_path / "a.m4a"
    assert downloader.dl(str(v), formats["30032"])[0]
    assert downloader.dl(str(a), formats["30280"])[0]
    assert requests == [(_VIDEO, None), (_AUDIO, None), (_ALT, "bytes=4096-")]
    assert a.read_bytes() == data and v.read_bytes() == b"video"
    assert not list(tmp_path.glob("*.part"))
    assert downloader.params["retries"] == 3
    events = " ".join(downloader.params["logger"].cdn_events)
    assert "音频 a.mcdn.bilivideo.cn" in events and "backup.bilivideo.com 下载成功" in events
    assert "token" not in events and "secret" not in events


def test_network_failures_share_one_retry_budget(downloader, monkeypatch, tmp_path):
    fmt = _formats(downloader, [_ALT, _ALT2])["30280"]
    requests = []

    def offline(req):
        requests.append(req.url)
        if req.url == _ALT:
            raise HTTPError(Response(io.BytesIO(), req.url, {}, status=503))
        raise TransportError("The read operation timed out")

    monkeypatch.setattr(downloader, "urlopen", offline)
    with pytest.raises(DownloadError) as exc:
        downloader.dl(str(tmp_path / "audio.m4a"), fmt)
    assert requests == [_AUDIO, _ALT, _ALT2, _AUDIO]
    assert "网络超时（已重试 3 次）" in _error_summary(exc.value)
    assert downloader.params["retries"] == 3
    assert not list(tmp_path.iterdir())


def test_video_fallback_on_http_error(downloader, monkeypatch, tmp_path):
    fmt = _formats(downloader, [])["30032"]
    requests = []

    def serve(req):
        requests.append(req.url)
        if req.url == _VIDEO:
            raise HTTPError(Response(io.BytesIO(), req.url, {}, status=404))
        return _response(req.url, b"video")

    monkeypatch.setattr(downloader, "urlopen", serve)
    path = tmp_path / "video.mp4"
    assert downloader.dl(str(path), fmt)[0]
    assert path.read_bytes() == b"video"
    assert requests == [_VIDEO, _VIDEO_ALT]
    assert "HTTP 404" in downloader.params["logger"].cdn_events[0]


def test_no_backups_keeps_normal_retries(downloader, monkeypatch, tmp_path):
    fmt = _formats(downloader, [])["30280"]
    requests = []

    def serve(req):
        requests.append(req.url)
        if len(requests) == 1:
            raise TransportError("timed out")
        return _response(req.url, b"audio")

    monkeypatch.setattr(downloader, "urlopen", serve)
    assert downloader.dl(str(tmp_path / "audio.m4a"), fmt)[0]
    assert requests == [_AUDIO, _AUDIO]
    assert not downloader.params["logger"].cdn_events


def test_file_errors_do_not_switch_cdn(downloader, monkeypatch, tmp_path):
    fmt = _formats(downloader, [_ALT])["30280"]
    requests = []

    def fail(req):
        requests.append(req.url)
        raise DownloadError("unable to open for writing: No space left on device")

    monkeypatch.setattr(downloader, "urlopen", fail)
    with pytest.raises(DownloadError, match="No space"):
        downloader.dl(str(tmp_path / "audio.m4a"), fmt)
    assert requests == [_AUDIO]
    assert downloader.params["retries"] == 3
    assert not downloader.params["logger"].cdn_events


def test_cdn_log_is_visible_on_success(monkeypatch, caplog):
    result = {"id": "BV1h4kazAE7M", "cdn_events": ["音频 backup.bilivideo.com 下载成功"]}
    monkeypatch.setattr(video, "run_media_process", AsyncMock(return_value=json.dumps(result).encode()))
    with caplog.at_level("INFO", logger="video"):
        info = asyncio.run(video.extract_video(
            "https://www.bilibili.com/video/BV1h4kazAE7M?token=secret", {}, download=True,
        ))
    assert info == {"id": "BV1h4kazAE7M"}
    assert "BV1h4kazAE7M" in caplog.text and "音频" in caplog.text and "secret" not in caplog.text
