"""独立 yt-dlp 进程，只经标准输入输出传递本次任务所需字段。"""

import json
import sys
from contextlib import redirect_stdout

import yt_dlp


def main() -> None:
    request = json.load(sys.stdin.buffer)
    opts = request["options"]
    if "match_filter" in opts:
        opts["match_filter"] = yt_dlp.utils.match_filter_func(opts["match_filter"])
    with redirect_stdout(sys.stderr), yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(request["url"], download=request["download"]) or {}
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
    sys.stdout.buffer.write(json.dumps(result).encode())


if __name__ == "__main__":
    main()
