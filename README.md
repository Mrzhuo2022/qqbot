# QQ 个人机器人

第一次部署建议使用独立 QQ 号，只放行测试群。接入模型前，先确认群成员接受聊天内容交给所选服务处理。

1. 在项目根目录执行 `uv sync --locked`，将 [.env.example](.env.example) 复制为 `.env`。设置随机的 `onebot_access_token`、模型密钥 `llm_api_key`、管理员 `superusers=["你的QQ号"]` 和测试群 `group_whitelist=[123456789]`。
2. 使用 [NapCat](napcat/docker-compose.yml) 时，先在 `napcat/.env` 单独设置 `WEBUI_TOKEN`，再到 `napcat/` 执行 `docker compose up -d`。在 [WebUI](http://127.0.0.1:6099) 扫码登录。
3. 同机部署时，将协议端的反向 WebSocket 指向 `ws://127.0.0.1:8080/onebot/v11/ws`，令牌与 `onebot_access_token` 保持一致。在项目根目录执行 `uv run --locked python bot.py`，到测试群发 `/help`，再 @机器人试聊。

## 换机与恢复

先停机，备份 `.env` 和整个 `data/`，限制备份访问权限。换机时核对原时区。恢复后先核对提醒、推送和群开关。

需要保留旧 `.db` 数据时，备份后、首次启动前执行 `uv run --locked python -m src.migrate_legacy`，核对导入数量和跳过提示。仅在确认无群号的旧记忆适合用于私聊时，才在首次导入时追加 `--private-facts`。原库和备份需单独管理，`/forget` 不会清除这些副本。

[MIT](LICENSE)
