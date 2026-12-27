"""LLM state in ``GET /healthz`` and the active check in ``wenji doctor --llm``."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from wenji.aggregate.llm import FallbackLLMClient, LLMClient, LLMClientError
from wenji.cli import app as cli_app
from wenji.web.app import create_app

runner = CliRunner()

PRIMARY = {
    "WENJI_LLM_BASE_URL": "https://primary.example.test/v1",
    "WENJI_LLM_API_KEY": "primary-key",
    "WENJI_LLM_MODEL": "primary-model",
}
BACKUP = {
    "WENJI_LLM_FALLBACK_BASE_URL": "https://backup.example.test/v1",
    "WENJI_LLM_FALLBACK_API_KEY": "backup-key",
    "WENJI_LLM_FALLBACK_MODEL": "backup-model",
}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in [*PRIMARY, *BACKUP]:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def providers(monkeypatch: pytest.MonkeyPatch):
    """Route every provider to a fake server; returns (statuses, called hosts)."""
    statuses = {"primary.example.test": 200, "backup.example.test": 200}
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(
            statuses[request.url.host], json={"choices": [{"message": {"content": "好"}}]}
        )

    original = LLMClient.__post_init__

    def with_transport(self: LLMClient) -> None:
        original(self)
        self._transport = httpx.MockTransport(handler)

    monkeypatch.setattr(LLMClient, "__post_init__", with_transport)
    return statuses, hosts


def _set(monkeypatch: pytest.MonkeyPatch, *groups: dict[str, str]) -> None:
    for group in groups:
        for name, value in group.items():
            monkeypatch.setenv(name, value)


def _healthz(db: Path, llm=None) -> httpx.Response:
    response = TestClient(create_app(db_path=db, llm_client=llm)).get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    return response


def test_healthz_llm_unconfigured(healthy_db_file: Path) -> None:
    assert _healthz(healthy_db_file).json()["llm"] == {
        "configured": False,
        "active": None,
        "providers": [],
    }


def test_healthz_llm_without_status_method(healthy_db_file: Path) -> None:
    class _Custom:
        def chat(self, messages):
            return "x"

    assert _healthz(healthy_db_file, _Custom()).json()["llm"] == {
        "configured": True,
        "active": None,
        "providers": [],
    }


def test_healthz_reports_running_on_the_backup(
    healthy_db_file: Path, monkeypatch, providers
) -> None:
    statuses, hosts = providers
    _set(monkeypatch, PRIMARY, BACKUP)
    client = FallbackLLMClient(_env_providers())
    assert client.chat([]) == "好"
    llm = _healthz(healthy_db_file, client).json()["llm"]
    assert (llm["configured"], llm["active"]) == (True, "primary")

    statuses["primary.example.test"] = 410
    client.chat([])
    hosts.clear()
    response = _healthz(healthy_db_file, client)
    llm = response.json()["llm"]
    assert llm["active"] == "backup"
    primary, backup = llm["providers"]
    assert primary["cooling_down"] is True
    assert primary["last_failure"]["reason"] == "model_unavailable"
    assert backup == {"role": "backup", "cooling_down": False, "last_failure": None}
    assert hosts == [], "reading health must not spend provider quota"
    for secret in ("example.test", "primary-model", "backup-model", "-key", "http"):
        assert secret not in response.text


def test_healthz_stays_ok_when_every_provider_fails(
    healthy_db_file: Path, monkeypatch, providers
) -> None:
    statuses, _ = providers
    statuses.update({"primary.example.test": 401, "backup.example.test": 500})
    _set(monkeypatch, PRIMARY, BACKUP)
    client = FallbackLLMClient(_env_providers())
    with pytest.raises(LLMClientError):
        client.chat([])
    llm = _healthz(healthy_db_file, client).json()["llm"]
    assert llm["active"] is None
    assert [p["last_failure"]["reason"] for p in llm["providers"]] == ["auth", "server_error"]


def _env_providers():
    from wenji.aggregate.provider import llm_from_env

    return llm_from_env().providers


def _doctor(db: Path, *flags: str):
    return runner.invoke(cli_app, ["doctor", "--db", str(db), *flags])


def test_doctor_llm_all_ok(healthy_db_file: Path, monkeypatch, providers) -> None:
    _, hosts = providers
    _set(monkeypatch, PRIMARY, BACKUP)
    result = _doctor(healthy_db_file, "--llm")
    assert result.exit_code == 0, result.output
    assert "primary (primary-model): OK" in result.stdout
    assert "backup (backup-model): OK" in result.stdout
    assert hosts == ["primary.example.test", "backup.example.test"], "each called once"


def test_doctor_llm_one_failure_exits_one(healthy_db_file: Path, monkeypatch, providers) -> None:
    statuses, hosts = providers
    statuses["primary.example.test"] = 401
    _set(monkeypatch, PRIMARY, BACKUP)
    result = _doctor(healthy_db_file, "--llm")
    assert result.exit_code == 1
    assert "primary (primary-model): FAIL (auth)" in result.stdout
    assert "backup (backup-model): OK" in result.stdout, "a failure must not hide the others"
    assert "-key" not in result.output
    assert len(hosts) == 2


def test_doctor_llm_reports_unexpected_errors(
    healthy_db_file: Path, monkeypatch, providers
) -> None:
    _set(monkeypatch, PRIMARY)

    def boom(self, messages):
        raise RuntimeError("secret detail")

    monkeypatch.setattr(LLMClient, "chat", boom)
    result = _doctor(healthy_db_file, "--llm")
    assert result.exit_code == 1
    assert "primary (primary-model): FAIL (RuntimeError)" in result.stdout


def test_doctor_llm_unconfigured_keeps_exit_code(healthy_db_file: Path) -> None:
    result = _doctor(healthy_db_file, "--llm")
    assert result.exit_code == 0
    assert "not configured" in result.stdout


def test_doctor_llm_ok_does_not_mask_db_failure(
    healthy_db_file: Path, monkeypatch, providers
) -> None:
    from wenji.core.db import connect

    conn = connect(healthy_db_file)
    conn.execute("DELETE FROM chunks_fts")
    conn.commit()
    conn.close()
    _set(monkeypatch, PRIMARY)
    result = _doctor(healthy_db_file, "--llm")
    assert result.exit_code == 1
    assert "primary (primary-model): OK" in result.stdout


def test_doctor_without_flag_makes_no_request(
    healthy_db_file: Path, monkeypatch, providers
) -> None:
    _, hosts = providers
    _set(monkeypatch, PRIMARY, BACKUP)
    result = _doctor(healthy_db_file)
    assert result.exit_code == 0
    assert hosts == []
    assert "LLM" not in result.stdout
