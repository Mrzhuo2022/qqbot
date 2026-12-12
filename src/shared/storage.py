"""简单的 JSON 持久化：定时任务去重标记、提醒等运行时状态，重启不丢。

数据落在项目根的 data/ 目录，原子写入（临时文件 + replace）。
聊天记录类的高频数据不用这里（见 chat_store.py 的 SQLite 存储），
提醒/去重标记这类低频小数据走 JsonStore 足够。
群级功能开关：.env 的 group_plugin_off 是默认状态，/bot off|on 写入的
运行时覆盖（settings.json）优先于它——改开关不用动 .env 重启。
"""

import json
import shutil
import time
from pathlib import Path
from typing import NoReturn

from nonebot.adapters.onebot.v11 import GroupMessageEvent, MessageEvent

from src.shared.config import plugin_config

DATA_DIR = Path("data")


class JsonStore:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            raw = self.path.read_text("utf-8")
        except FileNotFoundError:
            self._data = {}
            return
        except UnicodeDecodeError as exc:
            self._reject_corrupt(exc)
        # 其他 I/O 错误直接上抛，不能把不可读的账本当成空账本。
        try:
            self._data = json.loads(raw)
            if not isinstance(self._data, dict):
                raise ValueError("状态文件的根节点必须是对象")
        except (ValueError, RecursionError) as exc:
            self._reject_corrupt(exc)

    def _reject_corrupt(self, exc: Exception) -> NoReturn:
        backup = self.path.with_name(f"{self.path.name}.{time.time_ns()}.corrupt")
        shutil.copyfile(self.path, backup)
        raise ValueError(f"状态文件损坏，已保留原件及备份 {backup}，请修复后启动") from exc

    @property
    def data(self) -> dict:
        return self._data

    def get(self, key: str, default=None):
        return self._data.get(key, default)

    def set(self, key: str, value) -> None:
        updated = {**self._data, key: value}
        self._save(updated)
        self._data = updated

    def remove(self, key: str) -> None:
        updated = self._data.copy()
        updated.pop(key, None)
        self._save(updated)
        self._data = updated

    def save(self) -> None:
        self._save(self._data)

    def _save(self, data: dict) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
        tmp.replace(self.path)


_settings_store = JsonStore(DATA_DIR / "settings.json")


# ── 会话 key：群聊/私聊的隔离标识 ───────────────────────

def session_key_str(event: MessageEvent) -> str:
    if isinstance(event, GroupMessageEvent):
        return f"g:{event.group_id}:{event.user_id}"
    return f"p:{event.user_id}:{event.user_id}"


# ── 通用设置（定时任务去重标记等）────────────────────────

def get_setting(key: str, default=None):
    return _settings_store.get(key, default)


def set_setting(key: str, value) -> None:
    _settings_store.set(key, value)


def remove_setting(key: str) -> None:
    if key in _settings_store.data:
        _settings_store.remove(key)


# ── 群级功能开关（.env 默认 + /bot off|on 运行时覆盖）────

# 所有支持群级开关的插件名（group_plugin_off 的合法值也来自这里）
PLUGINS = (
    "chat", "link_parser", "video_parser", "media_parser", "forward_parser",
    "chat_analyze", "quote", "news", "ainews", "hndaily", "search",
    "group_digest", "remind", "rank", "weather", "translate", "image_gen",
    "proactive", "voice",
)


def group_allowed_id(group_id: int) -> bool:
    return not plugin_config.group_whitelist or group_id in plugin_config.group_whitelist


def group_plugin_enabled_id(group_id: int, plugin: str) -> bool:
    """/bot off|on 的手动开关优先；没有手动设置时看 .env 的 group_plugin_off。"""
    if not group_allowed_id(group_id):
        return False
    override = group_plugin_override_id(group_id, plugin)
    if override is not None:
        return override
    return plugin not in plugin_config.group_plugin_off.get(group_id, [])


def group_plugin_enabled(event: GroupMessageEvent, plugin: str) -> bool:
    return group_plugin_enabled_id(event.group_id, plugin)


def group_plugin_override_id(group_id: int, plugin: str) -> bool | None:
    """运行时手动开关（/bot off|on 写入 settings.json）；None = 跟随默认。"""
    data = _settings_store.get(f"gplugin:{group_id}")
    if isinstance(data, dict) and plugin in data:
        return bool(data[plugin])
    return None


def set_group_plugin_id(group_id: int, plugin: str, enabled: bool) -> None:
    """/bot off|on 的落点；该群其他插件的手动开关不受影响。"""
    key = f"gplugin:{group_id}"
    data = _settings_store.get(key)
    data = dict(data) if isinstance(data, dict) else {}
    data[plugin] = enabled
    _settings_store.set(key, data)


def _digest_subscriptions() -> dict[str, bool]:
    saved = get_setting("digest:subscriptions", {})
    if not isinstance(saved, dict) or any(
        not key.isascii() or not key.isdecimal() or len(key) > 18 or not isinstance(value, bool)
        for key, value in saved.items()
    ):
        raise ValueError("群回顾订阅记录损坏，请检查 settings.json")
    return saved


def digest_targets() -> list[int]:
    """订阅仅覆盖接收意愿，群白名单及功能开关仍然有效。"""
    defaults = plugin_config.digest_groups or plugin_config.group_whitelist
    targets = dict.fromkeys(defaults)
    for key, subscribed in _digest_subscriptions().items():
        if subscribed:
            targets[int(key)] = None
        else:
            targets.pop(int(key), None)
    return [gid for gid in targets if group_allowed_id(gid)]


def set_digest_subscription(group_id: int, subscribed: bool) -> None:
    if not group_allowed_id(group_id):
        raise ValueError("目标群不在白名单")
    set_setting("digest:subscriptions", {**_digest_subscriptions(), str(group_id): subscribed})
