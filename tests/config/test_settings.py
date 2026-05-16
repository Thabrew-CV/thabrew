"""Tests for thabrew.config.settings."""

from __future__ import annotations

import pytest

from thabrew.config.settings import Settings, get_settings


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_defaults_are_safe(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """With no env vars set, defaults err safe: paper mode, testnet, INFO."""
    # Ensure no leakage from a real .env on the developer machine.
    monkeypatch.chdir(tmp_path)
    for key in (
        "TRADING_MODE",
        "LOG_LEVEL",
        "HYPERLIQUID_TESTNET",
        "BYBIT_TESTNET",
        "HYPERLIQUID_PRIVATE_KEY",
        "BYBIT_API_KEY",
        "DATABASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)

    s = Settings()

    assert s.trading_mode == "paper"
    assert s.is_live is False
    assert s.log_level == "INFO"
    assert s.hyperliquid_testnet is True
    assert s.bybit_testnet is True
    assert s.hyperliquid_private_key is None
    assert s.bybit_api_key is None
    assert s.anthropic_daily_budget_usd == 5.0


def test_env_overrides(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TRADING_MODE", "live")
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("HYPERLIQUID_PRIVATE_KEY", "0xdeadbeef")
    monkeypatch.setenv("HYPERLIQUID_TESTNET", "false")
    monkeypatch.setenv("ANTHROPIC_DAILY_BUDGET_USD", "10")

    s = Settings()
    assert s.trading_mode == "live"
    assert s.is_live is True
    assert s.log_level == "DEBUG"
    assert s.hyperliquid_testnet is False
    assert s.anthropic_daily_budget_usd == 10.0
    # SecretStr does not expose its value via str()/repr().
    assert "deadbeef" not in repr(s.hyperliquid_private_key)
    assert s.hyperliquid_private_key.get_secret_value() == "0xdeadbeef"


def test_sqlite_url_normalised_to_aiosqlite(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///data/thabrew.db")
    s = Settings()
    assert s.database_url == "sqlite+aiosqlite:///data/thabrew.db"


def test_already_async_url_unchanged(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite:///./other.db")
    s = Settings()
    assert s.database_url == "sqlite+aiosqlite:///./other.db"


def test_hyperliquid_endpoint_switches_on_testnet(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HYPERLIQUID_TESTNET", "true")
    s = Settings()
    assert s.hyperliquid_endpoint == "https://api.hyperliquid-testnet.xyz"

    monkeypatch.setenv("HYPERLIQUID_TESTNET", "false")
    s = Settings()
    assert s.hyperliquid_endpoint == "https://api.hyperliquid.xyz"


def test_polygon_rpc_url_list_combines(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("POLYGON_RPC_URL", "https://primary.example")
    monkeypatch.setenv("POLYGON_RPC_URLS", "https://a.example, https://b.example")
    s = Settings()
    assert s.polygon_rpc_url_list == [
        "https://primary.example",
        "https://a.example",
        "https://b.example",
    ]


def test_get_settings_is_cached(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.chdir(tmp_path)
    a = get_settings()
    b = get_settings()
    assert a is b


def test_invalid_trading_mode_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    from pydantic import ValidationError

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("TRADING_MODE", "yolo")
    with pytest.raises(ValidationError):
        Settings()
