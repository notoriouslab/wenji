"""Traditional-Chinese output conversion (WENJI_LLM_OUTPUT_ZH / _S2TWP)."""

from __future__ import annotations

import logging

import pytest

from wenji.aggregate.provider import llm_from_env
from wenji.core.zh import to_traditional, to_traditional_keep_wording
from wenji.web.app import _llm_client_from_env

opencc = pytest.importorskip("opencc", reason="s2twp extra not installed")


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for var in (
        "WENJI_LLM_BASE_URL",
        "WENJI_LLM_API_KEY",
        "WENJI_LLM_MODEL",
        "WENJI_LLM_OUTPUT_S2TWP",
        "WENJI_LLM_OUTPUT_ZH",
        "WENJI_LLM_FALLBACK_BASE_URL",
        "WENJI_LLM_FALLBACK_API_KEY",
        "WENJI_LLM_FALLBACK_MODEL",
    ):
        monkeypatch.delenv(var, raising=False)


def test_to_traditional_converts_simplified():
    assert to_traditional("这些来源规范了出差报支与灵粮堂") == "這些來源規範了出差報支與靈糧堂"


def test_to_traditional_is_idempotent_on_traditional():
    trad = "這些來源規範了出差報支與靈糧堂"
    assert to_traditional(trad) == trad


def test_to_traditional_empty_is_noop():
    assert to_traditional("") == ""


def _set_llm_env(monkeypatch):
    monkeypatch.setenv("WENJI_LLM_BASE_URL", "https://api.example.test/v1")
    monkeypatch.setenv("WENJI_LLM_API_KEY", "k")
    monkeypatch.setenv("WENJI_LLM_MODEL", "m")


@pytest.mark.parametrize("val", ["1", "true", "TRUE", "yes", "on"])
def test_env_flag_wires_traditional_transform(monkeypatch, val):
    _set_llm_env(monkeypatch)
    monkeypatch.setenv("WENJI_LLM_OUTPUT_S2TWP", val)
    client = _llm_client_from_env()
    assert client is not None
    assert client.output_transform is to_traditional


@pytest.mark.parametrize("val", ["", "0", "false", "no", "off", "maybe"])
def test_env_flag_off_leaves_transform_unset(monkeypatch, val):
    _set_llm_env(monkeypatch)
    if val:
        monkeypatch.setenv("WENJI_LLM_OUTPUT_S2TWP", val)
    client = _llm_client_from_env()
    assert client is not None
    assert client.output_transform is None


@pytest.mark.parametrize(
    "text",
    ["台北辦公室的證明文件與申請程序", "臺北與台北並存的平台", "", "ASCII only 123"],
)
def test_keep_wording_leaves_traditional_text_alone(text):
    assert to_traditional_keep_wording(text) == text


@pytest.mark.parametrize(
    ("simplified", "expected"),
    [
        ("这些来源规范", "這些來源規範"),
        ("台风来了，台北办公室停班", "颱風來了，台北辦公室停班"),
        ("证明文件与申请程序", "證明文件與申請程序"),
    ],
)
def test_keep_wording_converts_simplified(simplified, expected):
    assert to_traditional_keep_wording(simplified) == expected


@pytest.mark.parametrize(
    ("mode", "legacy", "expected"),
    [
        ("tw", None, to_traditional_keep_wording),
        (" TW ", None, to_traditional_keep_wording),
        ("twp", None, to_traditional),
        ("tw", "1", to_traditional_keep_wording),
        ("twp", "0", to_traditional),
        ("", "1", to_traditional),
    ],
)
def test_output_zh_selects_the_transform(monkeypatch, mode, legacy, expected):
    _set_llm_env(monkeypatch)
    monkeypatch.setenv("WENJI_LLM_OUTPUT_ZH", mode)
    if legacy is not None:
        monkeypatch.setenv("WENJI_LLM_OUTPUT_S2TWP", legacy)
    assert _llm_client_from_env().output_transform is expected


@pytest.mark.parametrize(("legacy", "expected"), [("1", to_traditional), ("0", None)])
def test_unknown_output_zh_warns_and_defers_to_the_old_flag(monkeypatch, caplog, legacy, expected):
    _set_llm_env(monkeypatch)
    monkeypatch.setenv("WENJI_LLM_OUTPUT_ZH", "s2tw")
    monkeypatch.setenv("WENJI_LLM_OUTPUT_S2TWP", legacy)
    with caplog.at_level(logging.WARNING):
        assert _llm_client_from_env().output_transform is expected
    assert "WENJI_LLM_OUTPUT_ZH" in caplog.text


def test_both_providers_convert_output(monkeypatch):
    _set_llm_env(monkeypatch)
    monkeypatch.setenv("WENJI_LLM_FALLBACK_BASE_URL", "https://backup.example.test/v1")
    monkeypatch.setenv("WENJI_LLM_FALLBACK_API_KEY", "k")
    monkeypatch.setenv("WENJI_LLM_FALLBACK_MODEL", "m")
    monkeypatch.setenv("WENJI_LLM_OUTPUT_ZH", "tw")
    transforms = [client.output_transform for _, client in llm_from_env().providers]
    assert transforms == [to_traditional_keep_wording] * 2
