"""在收集插件前隔离配置和所有相对路径，避免读取或改写部署状态。"""

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import nonebot

_original_dir = Path.cwd()
_test_dir = TemporaryDirectory(prefix="qqbot-tests-")


def pytest_sessionstart(session):
    os.chdir(_test_dir.name)
    nonebot.init()


def pytest_unconfigure(config):
    for name in ("src.shared.chat_store", "src.shared.memory"):
        module = sys.modules.get(name)
        if module and module._conn is not None:
            module._conn.close()
            module._conn = None
    os.chdir(_original_dir)
    _test_dir.cleanup()
