"""配置自检测试：缺关键配置时启动警告。"""

import json
import logging
from pathlib import Path

from dotenv.parser import parse_stream
from nonebot.config import Config as NoneBotConfig

from src.shared import config as cfg


def test_example_has_known_keys_and_no_live_credentials(monkeypatch):
    example = Path(__file__).resolve().parents[1] / ".env.example"
    values = {}
    # 用 dotenv 解析引号和行尾注释，同时保留重复键的行号。实际加载由启动测试覆盖。
    with example.open(encoding="utf-8") as stream:
        for binding in parse_stream(stream):
            assert not binding.error, binding.original.line
            if binding.key is None:
                continue
            key = binding.key.lower()
            assert key not in values and binding.value is not None, (key, binding.original.line)
            values[key] = binding.value
    known = cfg.Config.model_fields.keys() | NoneBotConfig.model_fields.keys()
    assert values.keys() <= known, values.keys() - known
    assert {"superusers", "onebot_access_token", "llm_api_key", "group_whitelist"} <= values.keys()
    assert json.loads(values["superusers"]) == []
    for key, value in values.items():
        if key.endswith(("_api_key", "_cookie")):
            assert not value.strip(), key
    monkeypatch.setattr(cfg.plugin_config, "onebot_access_token", values["onebot_access_token"])
    assert not cfg.onebot_token_configured()


def test_unknown_disabled_plugin_warns_without_logging_group(monkeypatch, caplog):
    monkeypatch.setattr(cfg.plugin_config, "group_plugin_off", {123456: ["news", "bad_key"]})
    cfg.log_config_warnings()
    assert "group_plugin_off" in caplog.text and "news" in caplog.text
    assert "123456" not in caplog.text


def test_log_config_warnings_flags_missing_keys(monkeypatch, caplog):
    monkeypatch.setattr(cfg.plugin_config, "onebot_access_token", "")
    monkeypatch.setattr(cfg.plugin_config, "llm_api_key", "")
    monkeypatch.setattr(cfg.plugin_config, "group_whitelist", [])
    with caplog.at_level(logging.INFO, logger="config"):
        cfg.log_config_warnings()
    msgs = [r.getMessage() for r in caplog.records]
    assert any("onebot_access_token 为空" in m for m in msgs)
    assert any("llm_api_key 为空" in m for m in msgs)
    assert any("group_whitelist 为空" in m for m in msgs)


def test_log_config_warnings_quiet_when_configured(monkeypatch, caplog):
    monkeypatch.setattr(cfg.plugin_config, "onebot_access_token", "secret")
    monkeypatch.setattr(cfg.plugin_config, "llm_api_key", "sk-x")
    monkeypatch.setattr(cfg.plugin_config, "group_whitelist", [123])
    with caplog.at_level(logging.INFO, logger="config"):
        cfg.log_config_warnings()
    assert caplog.records == []
