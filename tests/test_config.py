"""配置自检测试：缺关键配置时启动警告。"""

import json
import logging
from pathlib import Path

from src.shared import config as cfg


def test_example_tracks_config_fields_and_defaults():
    example = Path(__file__).resolve().parents[1] / ".env.example"
    values = {}
    for line in example.read_text("utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        assert sep and key not in values, key
        values[key] = value
    assert values.pop("superusers") == "[]"
    assert values.pop("onebot_access_token") == "please-change-me"
    defaults = cfg.Config().model_dump(exclude={"onebot_access_token", "llm_system_prompt"})
    assert values.keys() == defaults.keys()
    for key, default in defaults.items():
        value = values[key] if isinstance(default, str) else json.loads(values[key])
        assert value == default, key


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
