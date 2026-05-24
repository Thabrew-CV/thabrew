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
    hyperliquid_min_order_notional_usd: float = Field(
        default=5.0,
        ge=0.0,
        description="Dust-fill floor. If the venue partially fills an order "
        "far below the intended size (near-empty margin), positions below "
        "this notional are closed and rejected instead of kept as a "
        "pointless dust trade. 0 disables. Legit trades are ~$100 notional, "
        "so $5 only catches margin-starved scraps.",
    )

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
    # How you sign in to Polymarket determines how orders are signed:
    #   0 = MetaMask / hardware wallet (standard EOA)
    #   1 = Email / Magic login
    #   2 = Browser-wallet proxy
    # The CLOB client derives its API creds from the private key, so the
    # api_key/secret/passphrase above are optional.
    polymarket_signature_type: int = 0
    # Paper-mode bankroll (USD) used as the Polymarket active-capital basis
    # for sizing + the exposure cap when no live pUSD balance can be read
    # (paper runs, or before the wallet is funded). Live mode reads the real
    # pUSD wallet balance instead (docs/POLYMARKET-V2-MIGRATION.md; audit H3).
    polymarket_paper_capital_usd: float = 100.0
    # Master gate for LIVE auto-execution (the arb scanner placing real
    # orders). Default OFF: with creds present the bot still runs the shadow
    # scanner + reconciler (marks / resolution / redemption) but places no
    # unsupervised auto-bets — the prove-first / controlled-test posture.
    # Flip to true only after the operator-present $1 test + #93 hardening.
    polymarket_live_execution_enabled: bool = False
    # Minimum native POL (gas) the wallet must hold before the redeemer will
    # broadcast an on-chain redemption tx. Below this it alerts + raises so
    # the reconciler retries later instead of sending a doomed tx (audit CR4).
    polymarket_min_gas_pol: float = 0.02
    # How often (seconds) the reconciler marks open Polymarket positions to
    # the current price (no exchange stream exists; marks are stale until
    # this runs). 120s is plenty for a small, slow-moving event book.
    polymarket_reconcile_interval_seconds: float = 120.0
    # ── Polymarket SHADOW mode (2026-05-23 pivot) ───────────────────────────
    # Runs the structural-arb scanner against LIVE Polymarket prices at $0
    # risk (read-only Gamma + CLOB — no credentials, no orders), logging each
    # opportunity to system_events so we can PROVE the validated edge appears
    # (and how often / how big) BEFORE funding the wallet. No LLM, no cost.
    polymarket_shadow_enabled: bool = Field(
        default=False,
        description="Run the Polymarket arb scanner in observe-only shadow "
        "mode (live prices, $0 risk, no creds). Proves the structural edge "
        "before any real money — the discipline skipped on Hyperliquid.",
    )
    polymarket_shadow_interval_seconds: float = Field(
        default=300.0,
        gt=0.0,
        description="Shadow arb scan interval. 5 min is plenty — arbs are "
        "rare and the public Gamma/CLOB reads should be gentle.",
    )

    # ── X (Twitter) catalyst feed (POLYMARKET-STRATEGY §3) ──────────────────
    # Lean catalyst source feeding the existing LLM router. Dormant until a
    # credential is set AND a live fetcher adapter is wired (post §8 API
    # verification). Either path works: Grok (xAI) real-time X access, or the
    # X API v2 recent-search bearer token.
    x_feed_enabled: bool = False
    grok_api_key: SecretStr | None = None
    x_api_bearer_token: SecretStr | None = None
    # Comma-separated curated handle watchlist + keyword streams (NOT the
    # firehose). e.g. "DeItaone,FirstSquawk" / "cpi,rate cut,etf".
    x_watchlist: str = ""
    x_keywords: str = ""
    # Cost throttle: only hit the paid X/Grok search this often (the scanner
    # polls far faster). 300s default; raise to ~900s to stretch a small
    # X-API balance across a multi-week pilot.
    x_poll_interval_seconds: float = 300.0
    # Posts pulled per call. On X-API pay-per-use each post is a billed read
    # (~$0.005), so keep this low for cost control.
    x_max_results: int = 10
    # X is a POLYMARKET-project cost (it's an event/catalyst feed). Daily spend
    # budget: target ~$5/day, HARD stop at $10/day. The feed estimates spend as
    # posts_returned x x_cost_per_post_usd, warns at the soft cap, and stops
    # polling for the UTC day at the hard cap. (docs/COSTING.md)
    x_daily_budget_usd: float = 5.0
    x_daily_hard_cap_usd: float = 10.0
    x_cost_per_post_usd: float = 0.005

    # ── Polygon RPC ─────────────────────────────────────────────────────────
    polygon_rpc_url: str | None = None
    polygon_rpc_urls: str | None = None  # comma-separated fallbacks
    polygon_wss_urls: str | None = None

    # ── Anthropic ───────────────────────────────────────────────────────────
    # Per the two-projects doctrine (Hyperliquid and Polymarket are separate
    # books with separate capital + cost budgets — see docs/COSTING.md):
    #   - anthropic_daily_budget_usd        → the HYPERLIQUID AI budget ($5/day)
    #   - anthropic_daily_budget_usd_polymarket → the POLYMARKET AI budget ($5/day)
    # The router is a single shared brain today, so the PM budget is provisioned
    # here + reported separately; independent PM enforcement lands when the
    # Polymarket book is funded + activated (its AI spend is $0 until then).
    anthropic_api_key: SecretStr | None = None
    anthropic_daily_budget_usd: float = 5.0
    anthropic_daily_budget_usd_polymarket: float = 5.0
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

    # ── Phase A · venture-grade inference stack ─────────────────────────────
    llm_verification_model: str = Field(
        default="claude-opus-4-7",
        description="Model used for the Opus second-opinion verifier on high-"
        "confidence proposals AND for the daily prompt-improver / weekly meta-"
        "audit cron jobs. Always Opus by design — these are the rare paths "
        "where the 5x premium over Sonnet actually earns its keep.",
    )
    llm_enable_multi_angle: bool = Field(
        default=True,
        description="When True, every event surfaced to the LLM goes through "
        "3 parallel Sonnet calls (bull thesis, bear thesis, synthesizer) "
        "instead of one. Strongly improves calibration on hard cases. ~3x "
        "input-token cost per event but still well inside the daily cap.",
    )
    llm_verification_threshold: float = Field(
        default=0.75,
        ge=0.0,
        le=1.0,
        description="Opus second-opinion verifier fires on proposals with "
        "confidence >= this threshold. Below the threshold, verifier is "
        "skipped (cost saving — low-conf trades aren't worth Opus money).",
    )
    # ── Phase 7.6e · Haiku triage gate ──────────────────────────────────────
    llm_triage_enabled: bool = Field(
        default=False,
        description="When True, a cheap Haiku call screens each scan's fresh "
        "news BEFORE the expensive Sonnet multi-angle pass, keeping only "
        "genuinely-tradeable catalysts. Stops the bot going blind mid-day on "
        "budget. When on, the keyword relevance pre-filter is loosened so "
        "Haiku (not a regex) judges relevance — wider, smarter intake.",
    )
    llm_triage_model: str = Field(
        default="claude-haiku-4-5-20251001",
        description="Model for the triage gate. Must be cheap (Haiku) — this "
        "call runs on every scan that has fresh news.",
    )
    llm_triage_max_keep: int = Field(
        default=8,
        ge=1,
        description="Max items the triage gate forwards to deep analysis per "
        "scan. Caps a news flood from triggering a Sonnet storm.",
    )
    llm_daily_prompt_improver_enabled: bool = Field(
        default=True,
        description="At UTC midnight each day, Opus reviews the last 24h of "
        "(proposal, outcome) pairs and suggests prompt edits. Writes to "
        "system_events; NEVER auto-applies (operator reviews).",
    )
    llm_weekly_meta_audit_dow: int = Field(
        default=6,  # Sunday (Python weekday: Mon=0)
        ge=0,
        le=6,
        description="Day-of-week (0=Mon, 6=Sun) when Opus runs the full "
        "weekly meta-audit: per-tier calibration table, drift detection, "
        "per-strategy P&L attribution, config recommendations. Report "
        "posted to Telegram.",
    )

    # ── Phase A · scan cadence ──────────────────────────────────────────────
    scanner_interval_seconds: float = Field(
        default=120.0,
        gt=0.0,
        description="EventScanner tick interval in seconds. Lower = more "
        "frequent catalyst checks = higher trade volume potential, capped "
        "by pre-filter rejection rate. Was 300s (5 min) in Phase 7; 120s "
        "(2 min) is the Phase A default to lift the daily-trade ceiling.",
    )

    # ── Phase A layer 3 · proactive market sweep ───────────────────────────
    market_sweep_enabled: bool = Field(
        default=False,
        description="Enable the hourly proactive market sweep. When True, "
        "MarketSweepStrategy runs in parallel with EventScanner: every "
        "`market_sweep_interval_seconds` it asks the LLM to evaluate "
        "raw OHLCV+funding for each symbol in `market_sweep_symbols`. "
        "Default False so the feature ships dormant; operator flips on "
        "after reviewing the prompt and the first dry-run cycle.",
    )
    market_sweep_interval_seconds: float = Field(
        default=3600.0,
        gt=0.0,
        description="Market-sweep tick interval in seconds. Default 1h "
        "matches the 1h candle resolution the LLM analyzes.",
    )
    market_sweep_symbols: str = Field(
        default="BTC,ETH,SOL,BNB,XRP,AVAX,ARB,OP",
        description="Comma-separated Hyperliquid perp symbols to sweep. "
        "Keep to the top-liquidity universe; less-liquid markets have "
        "noisy bars and worse slippage on execution.",
    )
    event_relevance_enabled: bool = Field(
        default=True,
        description="Gate news through the free, rules-based relevance "
        "pre-filter before the expensive multi-angle LLM analysis: only "
        "items that name a coin in `market_sweep_symbols` (by ticker or "
        "common alias) reach the LLM. Cuts the wasted spend on "
        "deep-analysing untradeable headlines. Set False to restore the "
        "old permissive behaviour (every fresh headline gets analysed).",
    )

    # ── Phase A · auto-execute (live mode) ──────────────────────────────────
    live_auto_execute_confidence_floor: float = Field(
        default=1.01,
        ge=0.0,
        description="Live-mode only. When the LLM-emitted (verified) confidence "
        ">= this floor, the order auto-executes immediately and the operator "
        "gets a Telegram NOTIFICATION (not an approval card). Below this "
        "floor, the existing Telegram approval card flow runs unchanged. "
        "Default 1.01 means 'never auto-execute' — operator must lower it "
        "consciously. Recommended once paper has 30+ trades: 0.80. "
        "Paper mode is unaffected (paper has always auto-executed).",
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
    # The real live starting capital the operator deposited. Used as the
    # baseline for the control center's "started $X" + since-start
    # profitability (NOT the earliest equity snapshot, which can be a
    # mid-deposit partial balance). Bump this if more capital is added.
    live_starting_capital_usd: float = Field(
        default=71.0,
        gt=0,
        description="Real deposited live capital (USD). Baseline for "
        "since-start profitability in the control center.",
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
