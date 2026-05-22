# 05 — API Integrations

All external services this system talks to.

---

## Hyperliquid (primary crypto perps venue)

**Docs:** https://hyperliquid.gitbook.io/hyperliquid-docs/

**Auth:** API wallet — generate via Hyperliquid UI. Private key signs requests. Store in `.env` as `HYPERLIQUID_PRIVATE_KEY`. **Never commit.**

**Endpoints:**

- **Info API** (`https://api.hyperliquid.xyz/info`) — market data, account state. POST with JSON body.
- **Exchange API** (`https://api.hyperliquid.xyz/exchange`) — order placement. Signed.
- **WebSocket** (`wss://api.hyperliquid.xyz/ws`) — streaming candles, trades, order book, user events.

**SDK:** `hyperliquid-python-sdk` (official).

**Order types used:**

- Market orders for entries (TPSL attached same request).
- Limit orders for event-play entries needing price precision.
- TPSL orders for exchange-managed stop and TP.
- IOC for fast-fill discipline on event plays.

**Order sizing safeguards (`HyperliquidTradingClient`):**

- Size is rounded DOWN to the asset's `szDecimals` (from `meta()`); if it rounds to 0 the order is rejected (`entry_rejected`) rather than sent as a zero.
- **Dust-fill guard** (`HYPERLIQUID_MIN_ORDER_NOTIONAL_USD`, default $5): a near-empty margin account can *partially* fill a market order far below the intended size. Any fill whose notional is below the floor is **closed and rejected** (`entry_rejected`) so the book never carries a pointless dust position. 0 disables.
- Isolated margin is asserted post-entry; a cross-margined position is closed immediately (CLAUDE.md rule 11).

**Rate limits:** 1200/min Info, 1200/min Exchange. Plenty.

**Endpoint policy — market data always uses mainnet.** `HYPERLIQUID_TESTNET=true` only affects *order placement* and *authenticated account endpoints* (`HyperliquidTradingClient`). Market data reads (info endpoint candles, all_mids, volume, funding, universe — `HyperliquidReadClient`) always hit the mainnet info endpoint, regardless of the flag. Rationale:

  1. **Paper mode simulates against real market conditions.** Testnet has ~1/10,000th the liquidity of mainnet, so testnet volumes are not representative for any risk decision (the 24h floor is now $2M — see `docs/03-risk-rules.md` rule 11 — and the size-relative 0.5%-of-last-hour cap is the precise guard). Routing reads to mainnet means paper-mode and backtest signals see the same liquidity profile live trading would.
  2. **Backtests + live signal evaluation need representative liquidity.** Testnet candle volumes aren't meaningful for any strategy decision.
  3. **No credential leak risk.** The mainnet info endpoint is public and unauthenticated.

`HyperliquidReadClient(testnet=True)` is accepted for backward compatibility but logs a one-time `hyperliquid_read_client_testnet_ignored` warning so the operator notices the behavior change; the endpoint stays mainnet either way.

`HyperliquidTradingClient.from_credentials(testnet=...)` is untouched — that path routes signed order placement and authenticated balance/position reads to the testnet exchange endpoint when the flag is true.

**Gotchas:**

- Size in base units, not USD notional. Convert via current mark price.
- TPSL triggers on mark price by default. Good for us, less manipulation-prone.
- Funding paid hourly, not 8h. Adjust calculations.
- Symbols are e.g. `BTC`, not `BTC-PERP`. Map in `src/data/symbol_map.py`.

**Client:** `src/execution/hyperliquid_client.py` implements the `ExchangeClient` protocol.

---

## Binance (BACKTEST-ONLY data source)

**Status:** Historical OHLCV data only. **NOT a deployment venue.** No API keys, no trading, no funds, no live connection beyond public market-data REST endpoints.

**Why:** During Phase 2 backtest validation we discovered Bybit's USDT-perp candle history contains intermittent flash-spike bad ticks (e.g. AAVE 4h high recorded as $199,999.98 against a real price ~$330, with the corrupted value bleeding into the bar's *close* and the next bar's *open*). These corrupted bars invalidated chandelier-style trailing-stop simulations. Binance USDT-perp OHLCV is the de-facto reference dataset for crypto trend research, has multi-year clean history (2020+), and is freely accessible without authentication.

**Docs:** https://binance-docs.github.io/apidocs/futures/en/

**Auth:** None. Public OHLCV endpoints require no credentials.

**Access via:** CCXT (`ccxt.binanceusdm` for USDT-margined perps). We use the sync CCXT path wrapped in `asyncio.to_thread`, matching the pattern used for Bybit (avoids aiodns issues on Windows).

**Endpoints used:**

- `fetch_ohlcv(symbol, timeframe, since, limit)` — paginated klines.
- `fetch_tickers(params={"type": "future"})` — for universe-by-volume snapshots.

**Symbol convention:** Same CCXT shape as Bybit — `BTC/USDT:USDT`. Stored venue-native as `BTCUSDT` in the `candles` table with `venue='binance'`.

**Rate limits:** Binance perp public endpoints are generous (6000 weight / min, klines cost 1–10 per call depending on `limit`). A 4-year × top-30 × 4h+1d backfill is well within limits.

**Integrity checks applied at ingest** (see `docs/04-data-schema.md → Data sources & integrity`):

- Reject bars with bar-over-bar close change > 50% (almost certainly a bad tick — even FTX-collapse-class events are below this).
- Reject bars with `high > 1.5 × max(open, close)` or `low < min(open, close) / 1.5`.
- Reject zero-volume bars (these are almost always venue downtime, not real flat trading).
- Per symbol/timeframe, log the count of rejected bars after each backfill run for review.

**Operational guardrails:**

- **Never** add Binance credentials to `.env`. No `BINANCE_API_KEY` env var should exist.
- **Never** route a live order to Binance. The execution layer must error if `venue='binance'` reaches it.
- The data backfill script (`thabrew.scripts.backfill`) is the only code path allowed to talk to Binance.

**Client:** `src/thabrew/data/binance_client.py` (read-only).

---

## Bybit (backup crypto perps venue — DEFERRED, geofenced)

> **Venue availability — DEFERRED.** Bybit derivatives are not available
> from the operator's current jurisdiction (Sri Lanka). Phase 3
> testnet integration confirmed this end-to-end: spot reads (e.g.
> `fetch_balance`) succeed, the faucet credits the testnet account,
> but every derivative order placement returns
> `retCode: 10024, retMsg: "...regulatory restrictions...
> KYC_PROMPT_TOAST"`. This is a Bybit account-level block tied to
> jurisdiction, not a code bug. Testnet inherits the mainnet
> user-level restriction flag.
>
> **`src/thabrew/execution/bybit_client.py` remains in the repo,
> fully unit-tested, and ready to activate.** No deletion. The
> `ExchangeClient` Protocol is venue-agnostic; the order manager
> routes by `signal.venue`. With `BYBIT_API_KEY` / `BYBIT_API_SECRET`
> unset in `.env`, the runtime simply never sees a Bybit signal and
> the client is never constructed. To activate later (jurisdiction
> change, operating-entity change, or routing through an unrestricted
> region), populate the two env vars and the existing wiring picks it
> up automatically.
>
> See `docs/02-strategies.md → Strategy 1 universe` — while Bybit is
> deferred, the trend bot universe is restricted to Hyperliquid-listed
> symbols only. See `docs/07-build-phases.md → Phase 3 acceptance`
> for the formal HL-only acceptance.
>
> This is the same shape as the Polymarket geofence warning further
> down: both flagged at the venue level, both gated by jurisdiction,
> both with code preserved for the day access opens up.

**Docs:** https://bybit-exchange.github.io/docs/v5/intro

**Auth:** API key + secret, generated in Bybit UI. Use a sub-account if possible. Store as `BYBIT_API_KEY` and `BYBIT_API_SECRET`. Permissions: trading only, no withdrawal.

**Access via:** CCXT (`ccxt.bybit`). No native SDK needed.

**Order types:** Market with attached SL/TP (Bybit "TradeStop" params), conditional/bracket orders.

**Rate limits:** 600/min per UID. Plenty.

**Gotchas:**

- USDT-settled vs USDC-settled perps — pick one per symbol (USDT linear by default).
- Use **one-way mode** (not hedge mode).
- Set TIF explicitly when placing IOC.
- Sub-account API keys can't withdraw — good for safety, but fund the sub-account before live mode.

**Client:** `src/execution/bybit_client.py` (CCXT under the hood).

---

## Polymarket (prediction markets venue)

**Docs:** https://docs.polymarket.com/

**Auth:** Dual-wallet pattern:

1. **Primary wallet** (held in MetaMask or hardware) — funds USDC.e and MATIC. Stays cold-ish; only the bot's signer key is in `.env`.
2. **Bot signer key** (separate, generated for the bot) — signs CLOB orders. Stored as `POLYMARKET_PRIVATE_KEY`. Funded with ~$5 MATIC for gas.
3. **Proxy wallet address** — derived during Polymarket onboarding, holds your share-token positions. Stored as `POLYMARKET_PROXY_ADDRESS`.
4. **API credentials** (`POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`, `POLYMARKET_API_PASSPHRASE`) — derived from L1-to-L2 signing flow. If left blank in `.env`, the bot derives them at startup using `py-clob-client`.

**Three sub-APIs:**

### Gamma API (market metadata)

- Base: `https://gamma-api.polymarket.com`
- No auth for reads.
- Used by: market scanner. List markets, filter by tag/closing date, fetch market details (resolution source, token IDs, current prices).
- Documented patch needed for time-based array filters — see `polymarket_client.py` for the workaround.

### CLOB API (order book + execution)

- Base: `https://clob.polymarket.com`
- WS: `wss://clob-ws.polymarket.com`
- Auth: API key + secret + passphrase.
- Used for: get order book, place/cancel orders, fetch balances and positions, stream user events.

### Polygon RPC (on-chain ops)

- Approvals (one-time), position merges (combining matched YES + NO pairs back to USDC), redemptions after resolution.
- Recommend a private endpoint (Alchemy/QuickNode) as primary, free public nodes as fallback.
- Store as `POLYGON_RPC_URL`, `POLYGON_RPC_URLS` (comma-separated fallbacks), `POLYGON_WSS_URLS`.

**SDK:** `py-clob-client` (official, MIT). Don't roll your own signing.

**Order types used:**

- Limit buy at target price (patient entry, sit on the book).
- Limit sell (exit before resolution).
- Market orders avoided where possible — order books are often thin; market orders cause excess slippage.

**Minimum order:** 5 shares per order. At $0.05/share that's $0.25 minimum.

**Fees:** Verify current schedule before deploying. Factor into all edge calculations.

**Gotchas:**

- Polymarket geofences certain jurisdictions (US, UK confirmed blocked; others vary). Verify access from operator's actual location before funding.
- Tokens use ERC-1155 contract — different from typical ERC-20 token interactions.
- Resolution can take hours to days after the underlying event; redemption is a separate on-chain step.
- Merging YES + NO pairs back to USDC requires both sides; useful when you've taken both sides of a market for arbitrage.

**Client:** `src/execution/polymarket_client.py` — implements `ExchangeClient` with Polymarket extensions (no leverage, no exchange stops, redemption flow).

**Reference reading before implementation:** `docs/08-polymarket-integration.md`.

---

## Anthropic Claude API (LLM event router)

**Docs:** https://docs.claude.com/en/api/overview

**Auth:** API key from console.anthropic.com. Store as `ANTHROPIC_API_KEY`.

**SDK:** `anthropic` Python SDK.

**Models used:**

| Use case | Model | Why |
|---|---|---|
| Routine event analysis (every 5 min) | `claude-sonnet-4-6` | Strong reasoning, reasonable cost ($3/$15 per MTok) |
| Cost-sensitive fallback above daily budget | `claude-haiku-4-5-20251001` | ~5x cheaper ($1/$5), still capable |
| Weekly portfolio review (manual trigger) | `claude-opus-4-7` | Best reasoning, use sparingly ($5/$25) |

**Configuration:**

- Use structured output / tool use for JSON enforcement.
- `max_tokens`: 2000 for event analysis, 8000 for review.
- Timeouts: 30s for event, 120s for review.

**Cost guardrails:**

- Track every call in `llm_calls` table.
- Daily budget default $5. Above this, fall back to Haiku. Above 2x, halt LLM scanner.
- Alert via Telegram if daily spend > 80% of cap.

**Client:** `src/llm/client.py`. Prompts in `src/llm/prompts/`.

---

## Telegram Bot (notifications + approvals)

**Docs:** https://core.telegram.org/bots/api

**Setup:**

1. `@BotFather` → `/newbot` → save token as `TELEGRAM_BOT_TOKEN`.
2. Message your bot, then check `https://api.telegram.org/bot<token>/getUpdates` for your chat ID. Save as `TELEGRAM_CHAT_ID`.
3. Lock the bot to that chat ID — any message from another chat is ignored.

**Library:** `python-telegram-bot` v21+ (async).

**Commands:**

| Command | Effect |
|---|---|
| `/status` | Equity (all venues), positions, today's P&L, bot status |
| `/positions` | List open positions (perps + polymarket separately) |
| `/pnl [day\|week\|month]` | P&L for window |
| `/trades [n]` | Last N closed trades |
| `/halt [reason]` | Manually halt bot |
| `/resume` | Resume from manual halt |
| `/close <symbol_or_slug>` | Force-close a specific position |
| `/close_all` | Force-close everything |
| `/budget` | Today's LLM API spend |
| `/redemptions` | Pending Polymarket redemptions |

**Approval messages:** Inline keyboard with `Approve`, `Reject`, `Snooze 30m`. Callback data carries signal ID. 15-min timeout server-side.

Approval message format varies by venue — see `docs/02-strategies.md` for templates.

**Client:** `src/monitoring/telegram_bot.py`.

---

## News / Social / On-chain sources

Event scanner pulls from these. Each has a client in `src/data/feeds/`.

### CryptoPanic

- Free tier 100/day, or Pro at ~$10/month. Store as `CRYPTOPANIC_API_TOKEN`.
- `https://cryptopanic.com/api/v1/posts/`

### X / Twitter

- **Phase 1:** Nitter-based RSS or `snscrape` (free, less reliable).
- **Phase 3+:** Paid X API at ~$200/month if signals justify it.
- Target accounts: `src/data/feeds/twitter_targets.yaml`.

### CoinDesk + The Block RSS

- Free, no auth.
- `https://www.coindesk.com/arc/outboundfeeds/rss/`
- `https://www.theblock.co/rss.xml`

### Whale Alert

- Free tier 60/hour. Sufficient.
- `https://api.whale-alert.io/v1/transactions`
- Store as `WHALE_ALERT_API_KEY`.

### Coinalyze

- Funding, OI, liquidations across exchanges. Free tier with key.
- `https://api.coinalyze.net/v1/`
- Store as `COINALYZE_API_KEY`.

### Polymarket Gamma (also a "feed" for the event scanner)

- Active markets, new market listings, price movements > 5% in past hour.
- No auth, free.

---

## ExchangeClient protocol

Single interface that all three venue clients implement. Defined in `src/execution/protocol.py`. Some methods are venue-specific extensions:

```python
class ExchangeClient(Protocol):
    venue: str  # "hyperliquid" | "bybit" | "polymarket"

    async def get_balance(self) -> Balance: ...
    async def get_positions(self) -> list[Position]: ...

    # Perps-specific (no-op or raises NotImplementedError for Polymarket)
    async def place_market_with_brackets(
        self, symbol, side, quantity, leverage, stop_price, tp_price, client_order_id,
    ) -> OrderResult: ...

    # Polymarket-specific (no-op for perps venues)
    async def place_polymarket_limit(
        self, market_slug, outcome, shares, max_price, client_order_id,
    ) -> OrderResult: ...
    async def get_market_price(self, market_slug, outcome) -> float: ...
    async def redeem_resolved(self, condition_id) -> RedemptionResult: ...

    # Common
    async def cancel_order(self, order_id: str) -> None: ...
    async def close_position(self, symbol_or_slug: str) -> OrderResult: ...
    async def stream_user_events(self) -> AsyncIterator[UserEvent]: ...
    async def stream_market_data(self, symbols: list[str]) -> AsyncIterator[MarketTick]: ...
```

The dispatcher routes signals to the right client based on the signal's venue field. Strategies never call exchange-specific APIs.

---

## .env template

See `.env.example` at repo root for the full list of required variables.
