"""Tests for wenji.config.llm — LLMConfig + env loader."""

from __future__ import annotations

import dataclasses

import pytest

from wenji.config import LLMConfig, load_llm_config_from_env


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in (
        "WENJI_LLM_BASE_URL",
        "WENJI_LLM_API_KEY",
        "WENJI_LLM_MODEL",
        "WENJI_LLM_TIMEOUT",
        "WENJI_LLM_EXTRA_BODY",
    ):
        monkeypatch.delenv(var, raising=False)


def test_disabled_when_all_unset():
    cfg = load_llm_config_from_env()
    assert cfg.enabled is False
    assert set(cfg.missing_fields()) == {
        "WENJI_LLM_BASE_URL",
        "WENJI_LLM_API_KEY",
        "WENJI_LLM_MODEL",
    }


def test_disabled_when_only_key_set(monkeypatch):
    monkeypatch.setenv("WENJI_LLM_API_KEY", "k")
    cfg = load_llm_config_from_env()
    assert cfg.enabled is False
    assert "WENJI_LLM_BASE_URL" in cfg.missing_fields()
    assert "WENJI_LLM_MODEL" in cfg.missing_fields()


def test_disabled_when_only_url_and_key_set(monkeypatch):
    monkeypatch.setenv("WENJI_LLM_BASE_URL", "https://x.test")
    monkeypatch.setenv("WENJI_LLM_API_KEY", "k")
    cfg = load_llm_config_from_env()
    assert cfg.enabled is False
    assert cfg.missing_fields() == ["WENJI_LLM_MODEL"]


def test_enabled_when_all_three_set(monkeypatch):
    monkeypatch.setenv("WENJI_LLM_BASE_URL", "https://x.test/v1")
    monkeypatch.setenv("WENJI_LLM_API_KEY", "k")
    monkeypatch.setenv("WENJI_LLM_MODEL", "m")
    cfg = load_llm_config_from_env()
    assert cfg.enabled is True
    assert cfg.missing_fields() == []
    assert cfg.timeout == 10.0


def test_custom_timeout(monkeypatch):
    monkeypatch.setenv("WENJI_LLM_BASE_URL", "u")
    monkeypatch.setenv("WENJI_LLM_API_KEY", "k")
    monkeypatch.setenv("WENJI_LLM_MODEL", "m")
    monkeypatch.setenv("WENJI_LLM_TIMEOUT", "5.0")
    cfg = load_llm_config_from_env()
    assert cfg.timeout == 5.0


def test_invalid_timeout_falls_back(monkeypatch):
    monkeypatch.setenv("WENJI_LLM_BASE_URL", "u")
    monkeypatch.setenv("WENJI_LLM_API_KEY", "k")
    monkeypatch.setenv("WENJI_LLM_MODEL", "m")
    monkeypatch.setenv("WENJI_LLM_TIMEOUT", "not-a-float")
    cfg = load_llm_config_from_env()
    assert cfg.timeout == 10.0


def test_empty_string_treated_as_unset(monkeypatch):
    monkeypatch.setenv("WENJI_LLM_BASE_URL", "")
    monkeypatch.setenv("WENJI_LLM_API_KEY", "k")
    monkeypatch.setenv("WENJI_LLM_MODEL", "m")
    cfg = load_llm_config_from_env()
    assert cfg.enabled is False
    assert "WENJI_LLM_BASE_URL" in cfg.missing_fields()


def test_dataclass_frozen():
    cfg = LLMConfig(base_url="u", api_key="k", model="m")
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.timeout = 5.0  # frozen dataclass; type: ignore


def test_extra_body_parsed_from_json(monkeypatch):
    monkeypatch.setenv(
        "WENJI_LLM_EXTRA_BODY", '{"chat_template_kwargs": {"enable_thinking": false}}'
    )
    cfg = load_llm_config_from_env()
    assert cfg.extra_body == {"chat_template_kwargs": {"enable_thinking": False}}


@pytest.mark.parametrize("raw", ["{not json secret-value", '["secret-value"]', '"secret-value"'])
def test_extra_body_invalid_is_ignored_without_logging_value(monkeypatch, caplog, raw):
    monkeypatch.setenv("WENJI_LLM_EXTRA_BODY", raw)
    assert load_llm_config_from_env().extra_body == {}
    assert "WENJI_LLM_EXTRA_BODY" in caplog.text
    assert "secret-value" not in caplog.text


@pytest.mark.parametrize("raw", ["", "  "])
def test_extra_body_blank_is_silent(monkeypatch, caplog, raw):
    monkeypatch.setenv("WENJI_LLM_EXTRA_BODY", raw)
    assert load_llm_config_from_env().extra_body == {}
    assert caplog.text == ""
