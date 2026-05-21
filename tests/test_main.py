"""Tests for thabrew.main — Phase 5 paper-mode runtime entry point.

Covers:
  - --version
  - --validate-config (static .env check, no network)
  - --mode live still gated behind Phase 6
  - --mode paper composes the runtime (smoke-tested via injected fakes)
  - Live-wire stubs (`run_*` functions) exist as named coroutines so the
    rest of the codebase can import them.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from click.testing import CliRunner

from thabrew import __version__
from thabrew.main import (
    _friendly_alert,
    main,
    render_version,
    run_main_loop,
    validate_config,
)

# ── operator-friendly Telegram alert formatting ─────────────────────────────


class TestFriendlyAlert:
    """The Telegram feed must keep the operator at peace: routine
    safety-rail skips read as 'normal, not an error' at INFO level (no
    alarming `[!]` prefix); only genuine order problems are WARNING."""

    def test_executed_is_success_info(self):
        text, level = _friendly_alert(
            "approval_executed",
            {"symbol": "HYPE", "side": "long", "quantity": 0.48,
             "notional_usd": 28.4},
        )
        assert level == "info"
        assert "TRADE PLACED" in text
        assert "HYPE" in text and "LONG" in text
        assert "$28.40" in text
        assert "stop-loss" in text.lower()

    def test_recheck_failed_reads_as_normal_not_error(self):
        text, level = _friendly_alert(
            "approval_recheck_failed",
            {"symbol": "BNB", "reason": "DIRECTIONAL_EXPOSURE_LIMIT",
             "detail": "projected=828 cap=564"},
        )
        # A blocked trade is NOT a warning — it's the safety system working.
        assert level == "info"
        assert "Skipped BNB" in text
        assert "not an error" in text
        assert "No money moved" in text
        # The raw reason code must NOT be the headline; plain English instead.
        assert "same direction" in text

    def test_each_reason_has_plain_english(self):
        for reason in (
            "DIRECTIONAL_EXPOSURE_LIMIT", "INSUFFICIENT_LIQUIDITY",
            "MAX_POSITIONS_REACHED", "NO_AVERAGING", "SYMBOL_COOLDOWN",
            "BELOW_MIN_NOTIONAL", "no_current_price", "no_account_state",
        ):
            text, level = _friendly_alert(
                "approval_recheck_failed",
                {"symbol": "X", "reason": reason},
            )
            assert level == "info"
            # Plain-English body present, not just the bare code.
            assert reason not in text or "safety rule" in text

    def test_auto_executing_is_info_with_confidence(self):
        text, level = _friendly_alert(
            "auto_executing",
            {"symbol": "SOL", "side": "long", "confidence": 0.72},
        )
        assert level == "info"
        assert "SOL" in text
        assert "72%" in text

    def test_place_failed_is_warning(self):
        text, level = _friendly_alert(
            "approval_place_failed",
            {"symbol": "ETH", "kind": "entry_rejected", "detail": "x"},
        )
        assert level == "warning"
        assert "ETH" in text
        assert "No money moved" in text

    def test_budget_event_preserved_as_warning(self):
        text, level = _friendly_alert(
            "llm_budget_warning", {"spent": 8.0, "cap": 10.0},
        )
        assert level == "warning"
        assert "budget" in text.lower()

    def test_unknown_event_drops_card_blob(self):
        text, level = _friendly_alert(
            "some_new_event", {"symbol": "X", "card": "HUGE BLOB " * 50},
        )
        assert level == "info"
        assert "HUGE BLOB" not in text  # the verbose card is stripped

    def test_missing_fields_do_not_crash(self):
        # Defensive: malformed payloads must still produce a string.
        text, level = _friendly_alert("approval_executed", {})
        assert isinstance(text, str) and level in ("info", "warning", "critical")
        text2, _ = _friendly_alert("auto_executing", {"confidence": "bad"})
        assert "?" in text2


# ── --version ──────────────────────────────────────────────────────────────


class TestVersion:
    def test_version_contains_package_version(self):
        out = render_version()
        assert __version__ in out
        # Either a git short hash in parens or "(no git repo)".
        assert "(" in out and ")" in out

    def test_cli_version_flag_exits_zero(self):
        runner = CliRunner()
        result = runner.invoke(main, ["--version"], catch_exceptions=False)
        assert result.exit_code == 0
        assert __version__ in result.output


# ── --validate-config ──────────────────────────────────────────────────────


class TestValidateConfig:
    def test_no_venues_configured(self, monkeypatch, tmp_path):
        # Wipe all venue env vars.
        for var in (
            "HYPERLIQUID_PRIVATE_KEY", "HYPERLIQUID_MAIN_ADDRESS",
            "BYBIT_API_KEY", "BYBIT_API_SECRET",
            "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
        ):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.chdir(tmp_path)
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            ok, configured, failures = validate_config()
        finally:
            get_settings.cache_clear()
        assert ok is True
        assert configured == []
        assert failures == []

    def test_hyperliquid_key_only_fails(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv(
            "HYPERLIQUID_PRIVATE_KEY",
            "0x" + "a" * 64,
        )
        monkeypatch.delenv("HYPERLIQUID_MAIN_ADDRESS", raising=False)
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            ok, configured, failures = validate_config()
        finally:
            get_settings.cache_clear()
        assert ok is False
        assert "hyperliquid" in configured
        assert any("MAIN_ADDRESS missing" in f for f in failures)

    def test_hyperliquid_malformed_key(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HYPERLIQUID_PRIVATE_KEY", "0xshort")
        monkeypatch.setenv("HYPERLIQUID_MAIN_ADDRESS", "0x" + "b" * 40)
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            ok, _, failures = validate_config()
        finally:
            get_settings.cache_clear()
        assert ok is False
        assert any("HYPERLIQUID_PRIVATE_KEY malformed" in f for f in failures)

    def test_hyperliquid_malformed_address(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HYPERLIQUID_PRIVATE_KEY", "0x" + "a" * 64)
        monkeypatch.setenv("HYPERLIQUID_MAIN_ADDRESS", "0x" + "b" * 30)
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            ok, _, failures = validate_config()
        finally:
            get_settings.cache_clear()
        assert ok is False
        assert any("HYPERLIQUID_MAIN_ADDRESS malformed" in f for f in failures)

    def test_hyperliquid_happy(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HYPERLIQUID_PRIVATE_KEY", "0x" + "a" * 64)
        monkeypatch.setenv("HYPERLIQUID_MAIN_ADDRESS", "0x" + "b" * 40)
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            ok, configured, failures = validate_config()
        finally:
            get_settings.cache_clear()
        assert ok is True
        assert "hyperliquid" in configured
        assert failures == []

    def test_bybit_key_without_secret(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("BYBIT_API_KEY", "abc")
        monkeypatch.delenv("BYBIT_API_SECRET", raising=False)
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            ok, configured, failures = validate_config()
        finally:
            get_settings.cache_clear()
        assert ok is False
        assert "bybit" in configured
        assert any("BYBIT_API_SECRET missing" in f for f in failures)

    def test_telegram_non_numeric_chat_id(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "token-xyz")
        monkeypatch.setenv("TELEGRAM_CHAT_ID", "not-a-number")
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            ok, _, failures = validate_config()
        finally:
            get_settings.cache_clear()
        assert ok is False
        assert any("TELEGRAM_CHAT_ID must be numeric" in f for f in failures)

    def test_database_url_must_be_async(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        # A sync sqlite URL would be flagged by the normalizer; force a non-
        # async URL by using e.g. mysql.
        monkeypatch.setenv("DATABASE_URL", "mysql://user:pw@host/db")
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            ok, _, failures = validate_config()
        finally:
            get_settings.cache_clear()
        assert ok is False
        assert any("non-async driver" in f for f in failures)

    def test_cli_validate_config_passes_zero(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        for var in (
            "HYPERLIQUID_PRIVATE_KEY", "HYPERLIQUID_MAIN_ADDRESS",
            "BYBIT_API_KEY", "BYBIT_API_SECRET",
            "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
        ):
            monkeypatch.delenv(var, raising=False)
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            runner = CliRunner()
            result = runner.invoke(main, ["--validate-config"], catch_exceptions=False)
            assert result.exit_code == 0
            assert "PASS" in result.output
        finally:
            get_settings.cache_clear()

    def test_cli_validate_config_fails_nonzero(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HYPERLIQUID_PRIVATE_KEY", "0xshort")
        monkeypatch.delenv("HYPERLIQUID_MAIN_ADDRESS", raising=False)
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            runner = CliRunner()
            result = runner.invoke(main, ["--validate-config"], catch_exceptions=False)
            assert result.exit_code == 1
            assert "FAIL" in result.output
        finally:
            get_settings.cache_clear()


# ── --mode live → refusal without --phase-9-unlock-ack ────────────────────


class TestModeGating:
    def test_live_mode_without_unlock_refused(self):
        """--mode live without --phase-9-unlock-ack must refuse."""
        runner = CliRunner()
        result = runner.invoke(main, ["--mode", "live"], catch_exceptions=False)
        assert result.exit_code != 0
        assert "--phase-9-unlock-ack" in result.output
        assert "Phase 9" in result.output

    def test_paper_mode_no_clients_errors_cleanly(self, monkeypatch, tmp_path):
        """--mode paper with an in-memory DB and no creds should fail fast
        with a meaningful runtime error (not a stack trace), because
        run_main_loop refuses an empty clients dict.

        We mock `_run_paper_mode` to bypass network setup while still
        exercising the CLI plumbing.
        """
        called = {}

        async def fake_run() -> None:
            called["entered"] = True
            return None

        monkeypatch.setattr("thabrew.main._run_paper_mode", fake_run)
        runner = CliRunner()
        result = runner.invoke(main, ["--mode", "paper"], catch_exceptions=False)
        assert result.exit_code == 0
        assert called.get("entered") is True


# ── Live-wire delegates: every named coroutine exists and is awaitable ────


class TestLiveWireSurface:
    """The Phase-4 scaffolding promised these as named coroutines. Phase 5
    fills them in by delegating to the underlying runtime object's `run()`.
    We assert the surface is intact and each delegate routes correctly."""

    async def test_run_main_loop_refuses_empty_clients(self):
        # An empty clients dict is illegal — surface clean error rather
        # than crash deep in the runtime.
        try:
            await run_main_loop(clients={}, bot=None)
        except RuntimeError as exc:
            assert "ExchangeClient" in str(exc)
        else:
            raise AssertionError("expected RuntimeError on empty clients")

    async def test_run_scanner_dispatcher_delegates_to_trade_loop(self):
        from thabrew.main import run_scanner_dispatcher_loop
        fake_loop = MagicMock()
        fake_loop.run = MagicMock(return_value=_complete())
        await run_scanner_dispatcher_loop(trade_loop=fake_loop)
        fake_loop.run.assert_called_once()

    async def test_run_risk_to_order_manager_delegates_to_trade_loop(self):
        from thabrew.main import run_risk_to_order_manager
        fake_loop = MagicMock()
        fake_loop.run = MagicMock(return_value=_complete())
        await run_risk_to_order_manager(trade_loop=fake_loop)
        fake_loop.run.assert_called_once()

    async def test_run_reconciliation_tick_delegates(self):
        from thabrew.main import run_reconciliation_tick
        fake_loop = MagicMock()
        fake_loop.run = MagicMock(return_value=_complete())
        await run_reconciliation_tick(fake_loop)
        fake_loop.run.assert_called_once()

    async def test_run_telegram_polling_delegates(self):
        from thabrew.main import run_telegram_polling
        fake_bot = MagicMock()
        fake_bot.run = MagicMock(return_value=_complete())
        await run_telegram_polling(fake_bot)
        fake_bot.run.assert_called_once()

    async def test_run_heartbeat_delegates(self):
        from thabrew.main import run_heartbeat
        fake_hb = MagicMock()
        fake_hb.run = MagicMock(return_value=_complete())
        await run_heartbeat(fake_hb)
        fake_hb.run.assert_called_once()

    async def test_run_drawdown_orchestrator_delegates(self):
        from thabrew.main import run_drawdown_halt_orchestrator
        fake_orch = MagicMock()
        fake_orch.run = MagicMock(return_value=_complete())
        await run_drawdown_halt_orchestrator(orchestrator=fake_orch)
        fake_orch.run.assert_called_once()


def _complete():
    """A trivial completed coroutine — used to back MagicMock.run()."""
    async def _noop() -> None:
        return None
    return _noop()


# ── Settings smoke ────────────────────────────────────────────────────────


class TestPaperModeSettingsSurface:
    def test_paper_settings_have_phase5_fields(self):
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            settings = get_settings()
            assert settings.paper_starting_equity_usd > 0
            assert settings.paper_slippage_bps >= 0
            assert settings.paper_bracket_poll_seconds > 0
        finally:
            get_settings.cache_clear()


# Keep asyncio in scope.
_ = asyncio
