import logging
import os
from pathlib import Path

import nonebot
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

nonebot.init()

driver = nonebot.get_driver()

from src.shared.config import log_config_warnings, onebot_token_configured, plugin_config

if not driver.config.host.is_loopback and not onebot_token_configured():
    raise SystemExit("OneBot 监听非回环地址时，必须配置有效的 onebot_access_token")

driver.register_adapter(OneBotV11Adapter)

nonebot.load_plugins("src/plugins")

# 依赖 nonebot.init 完成后的配置（E402 在 pyproject 豁免）
from src.shared import chat_store, memory

# 创建当前版本的本地存储，清理过期会话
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
