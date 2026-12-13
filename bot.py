import logging
import os
import sys
from pathlib import Path

import nonebot
from nonebot import log
from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter
from nonebot.log import LoguruHandler

# .env/data/插件目录都用相对路径，锚定到脚本所在目录，
# 从任意工作目录启动（服务、计划任务、IDE）都能找对位置
os.chdir(Path(__file__).resolve().parent)

# 插件里用的是标准 logging，接到 nonebot 的日志格式上才有输出
logging.basicConfig(level=logging.INFO, handlers=[LoguruHandler()], force=True)
# uvicorn 有自己的 handler，屏蔽其向 root 传播避免重复打印
for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
    logging.getLogger(name).propagate = False


def _console_filter(record: dict) -> bool:
    # NoneBot 在预处理器运行前就会以 SUCCESS 级别打印完整的事件原文。
    if record["function"] == "handle_event" and record["level"].name == "SUCCESS":
        return False
    return log.default_filter(record)


log.logger.remove(log.logger_id)
log.logger_id = log.logger.add(
    sys.stdout, level=0, diagnose=False, filter=_console_filter, format=log.default_format,
)
# HTTPX 默认的 INFO 日志包含完整请求 URL（可能含查询词和签名）。
logging.getLogger("httpx").setLevel(logging.WARNING)
nonebot.init()

driver = nonebot.get_driver()

from src.shared.config import log_config_warnings, onebot_token_configured, plugin_config

if not driver.config.host.is_loopback and not onebot_token_configured():
    raise SystemExit("OneBot 监听非回环地址时，必须配置有效的 onebot_access_token")

driver.register_adapter(OneBotV11Adapter)

# 先加载共享状态，损坏时只备份一次，避免各插件分别重试。
from src.shared import chat_store, memory

nonebot.load_plugins("src/plugins")
if nonebot.get_plugin("chat") is None:
    raise SystemExit("聊天插件未加载，无法执行群消息白名单过滤，停止启动")

if any(Path("data", name).is_file() for name in ("chat.db", "memory.db")):
    logging.warning(
        "检测到旧 .db 文件，启动时不会自动导入。如需迁移，请先停机备份，"
        "按 docs/data-maintenance.md 操作。查看参数请运行 uv run --locked python -m src.migrate_legacy --help"
    )

# 初始化本地存储，清理过期会话
chat_store.init()
memory.init()
if plugin_config.llm_history_ttl_days > 0:
    removed = chat_store.prune(plugin_config.llm_history_ttl_days)
    if removed:
        logging.info(
            "启动清理：删除 %d 个超过 %d 天未活跃的会话/群上下文",
            removed, plugin_config.llm_history_ttl_days,
        )

log_config_warnings()

if __name__ == "__main__":
    nonebot.run()
