"""Pydantic Settings — loads env vars from .env or process env.

Reference: docs/05-api-integrations.md for the canonical env var names.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Top-level settings. Flat layout; env var name = field name (uppercase)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Operational ─────────────────────────────────────────────────────────
    trading_mode: Literal["paper", "live"] = "paper"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_dir: Path = Path("./logs")
    database_url: str = "sqlite+aiosqlite:///./data/thabrew.db"

    # ── Hyperliquid ─────────────────────────────────────────────────────────
    hyperliquid_private_key: SecretStr | None = None
    hyperliquid_testnet: bool = True
    hyperliquid_main_address: str | None = None

    # ── Bybit ───────────────────────────────────────────────────────────────
    bybit_api_key: SecretStr | None = None
    bybit_api_secret: SecretStr | None = None
    bybit_testnet: bool = True

    # ── Polymarket ──────────────────────────────────────────────────────────
    polymarket_private_key: SecretStr | None = None
    polymarket_proxy_address: str | None = None
    polymarket_api_key: SecretStr | None = None
    polymarket_api_secret: SecretStr | None = None
    polymarket_api_passphrase: SecretStr | None = None

    # ── Polygon RPC ─────────────────────────────────────────────────────────
    polygon_rpc_url: str | None = None
    polygon_rpc_urls: str | None = None  # comma-separated fallbacks
    polygon_wss_urls: str | None = None

    # ── Anthropic ───────────────────────────────────────────────────────────
    anthropic_api_key: SecretStr | None = None
    anthropic_daily_budget_usd: float = 5.0
    # Phase 7: model routing + budget guardrails.
    llm_primary_model: str = Field(
        default="claude-sonnet-4-6",
        description="Default model for event analysis. Spec: docs/05-api-integrations.md.",
    )
    llm_fallback_model: str = Field(
        default="claude-haiku-4-5",
        description="Cheaper fallback used once daily spend crosses 1x budget.",
    )
    llm_alert_threshold_pct: float = Field(
        default=0.80,
        ge=0.0,
        le=1.0,
        description="Fire a Telegram alert once daily spend crosses this fraction "
        "of anthropic_daily_budget_usd. Idempotent per UTC day.",
    )
    llm_halt_threshold_multiplier: float = Field(
        default=2.0,
        gt=1.0,
        description="Scanner halts when daily spend exceeds "
        "(multiplier * anthropic_daily_budget_usd). Halts only the LLM scanner, "
        "not the whole bot — see docs/02-strategies.md Strategy 2.",
    )

    # ── Telegram ────────────────────────────────────────────────────────────
    telegram_bot_token: SecretStr | None = None
    telegram_chat_id: str | None = None

    # ── Data feeds ──────────────────────────────────────────────────────────
    cryptopanic_api_token: SecretStr | None = None
    whale_alert_api_key: SecretStr | None = None
    coinalyze_api_key: SecretStr | None = None

    # ── Hyperliquid REST endpoints (overridable for testnet/local mock) ─────
    hyperliquid_api_url: str = Field(
        default="https://api.hyperliquid.xyz",
        description="Mainnet info+exchange root. Switches to testnet when hyperliquid_testnet=True.",
    )

    # ── Strategies (toggles) ───────────────────────────────────────────────
    strategies_memecoin_enabled: bool = Field(
        default=False,
        description="Toggle for Strategy 4 (memecoin / early-listing sniper). "
        "OFF by default per docs/02-strategies.md → Strategy 4. When False, "
        "the scanner is not constructed; the strategy contributes zero "
        "overhead and zero exposure.",
    )

    # ── Paper-mode runtime (Phase 5) ────────────────────────────────────────
    paper_starting_equity_usd: float = Field(
        default=1000.0,
        gt=0,
        description="Starting equity in USD for paper mode. Defaults to the high "
        "end of the docs/CLAUDE.md '$500-1000 starting capital' band.",
    )
    paper_slippage_bps: float = Field(
        default=5.0,
        ge=0.0,
        description="One-side slippage applied to paper fills, in basis points. "
        "Defaults to 5 bps to match the backtest assumption — keep aligned so "
        "paper P&L stays comparable to backtest expected P&L.",
    )
    paper_bracket_poll_seconds: float = Field(
        default=5.0,
        gt=0.0,
        description="Bracket-trigger polling cadence for the paper venue. "
        "Lower = more responsive but more requests against the public mid feed.",
    )

    @field_validator("database_url")
    @classmethod
    def _ensure_async_driver(cls, v: str) -> str:
        """Force aiosqlite driver if user gave a bare sqlite:/// URL."""
        if v.startswith("sqlite:///") and not v.startswith("sqlite+"):
            return v.replace("sqlite:///", "sqlite+aiosqlite:///", 1)
        return v

    @property
    def is_live(self) -> bool:
        return self.trading_mode == "live"

    @property
    def hyperliquid_endpoint(self) -> str:
        """REST root, switched based on testnet flag."""
        if self.hyperliquid_testnet:
            return "https://api.hyperliquid-testnet.xyz"
        return self.hyperliquid_api_url

    @property
    def polygon_rpc_url_list(self) -> list[str]:
        urls: list[str] = []
        if self.polygon_rpc_url:
            urls.append(self.polygon_rpc_url)
        if self.polygon_rpc_urls:
            urls.extend(u.strip() for u in self.polygon_rpc_urls.split(",") if u.strip())
        return urls


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Singleton accessor. Call `get_settings.cache_clear()` in tests to reset."""
    return Settings()  # type: ignore[call-arg]
