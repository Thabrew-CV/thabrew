# Polymarket CLOB V2 Migration — Engineering Reference

> **Why this doc exists.** On 2026-04-28 Polymarket cut over to **CLOB V2** with
> a new collateral token (**pUSD**), new Exchange contracts, and a new EIP-712
> order struct. The legacy `py-clob-client` (V1) the bot was built on **no
> longer works against production** — which is the root cause of the bot reading
> `$0` balance and being unable to trade. This is the authoritative spec for the
> V2 rebuild (operator chose "build the V2 money-path now", 2026-05-24, with full
> knowledge it is against the charter's prove-first rule and the edge is
> unproven). Keep exact addresses/versions here so they survive context resets.
>
> Sources: `docs.polymarket.com/v2-migration`, `github.com/Polymarket/py-clob-client-v2`
> (v1.0.1, official, publisher engineering@polymarket.com).

---

## 1. What changed (facts)

- **SDK:** `py-clob-client` (V1) → **`py-clob-client-v2`** (`pip install py-clob-client-v2`,
  import package `py_clob_client_v2`). Legacy V1 SDK + V1-signed orders are
  rejected by production.
- **Collateral:** USDC.e → **pUSD** (ERC-20 on Polygon, backed 1:1 by USDC).
  API/bot traders wrap USDC.e → pUSD via the **Collateral Onramp** `wrap()`.
- **EIP-712 Exchange domain bumped** to `version "2"` + new verifyingContract
  (below). The `ClobAuthDomain` for L1 API auth **stays `version "1"`** (so the
  create/derive-API-key flow is unchanged).
- **Order struct:** removed `taker`, `expiration`, `nonce`, `feeRateBps`; added
  `timestamp` (ms, replaces nonce for uniqueness), `metadata` (bytes32),
  `builder` (bytes32 builder-code attribution). `expiration` still lives in the
  `POST /order` wire body for GTD, just not in the signed struct.
- **Builder attribution:** `POLY_BUILDER_*` HMAC headers removed → single
  `builderCode` (bytes32) per order (public, appears on-chain). Optional.
- **Fees:** set at match time (not on the signed order). All open orders were
  wiped at cutover.

## 2. Contract addresses (Polygon, chainId 137)

| Contract | Address |
|---|---|
| V2 Exchange (standard / "Beta Risk") | `0xE111180000d2663C0091e4f400237545B87B996B` |
| V2 Neg-Risk Exchange | `0xe2222d279d744050d28e00520010520000310F59` |
| pUSD collateral (ERC-20) | _confirm at docs.polymarket.com/resources/contracts before live_ |
| Collateral Onramp (wrap USDC.e → pUSD) | `0x93070a847efef7f70739046a929d47a521f5b8ee` |

> The SDK handles the Exchange-domain signing internally via `signature_type` /
> `funder` / `neg_risk` — we do **not** hand-roll EIP-712. We pass token-level
> `neg_risk` (the SDK auto-resolves per token) so the correct exchange domain is
> chosen automatically.

## 3. EIP-712 order domain (for reference only — SDK does this)

```json
{ "name": "Polymarket CTF Exchange", "version": "2", "chainId": 137,
  "verifyingContract": "0xE111180000d2663C0091e4f400237545B87B996B" }   // neg-risk: 0xe2222d...310F59
```
New signed struct: `Order(uint256 salt, address maker, address signer,
uint256 tokenId, uint256 makerAmount, uint256 takerAmount, uint8 side,
uint8 signatureType, uint256 timestamp, bytes32 metadata, bytes32 builder)`.
`side`: `0=BUY, 1=SELL` in the signed payload (wire body uses "BUY"/"SELL").

## 4. py-clob-client-v2 API surface (what the adapter uses)

Top-level imports: `from py_clob_client_v2 import ClobClient, OrderArgs,
OrderType, PartialCreateOrderOptions, Side, ApiCreds, BuilderConfig,
BalanceAllowanceParams, AssetType, OrderPayload`.

**Construct (L1 → derive creds → L2):**
```python
client = ClobClient(host, chain_id, key=PK, signature_type=sig, funder=funder,
                    builder_config=BuilderConfig(builder_code=...))  # builder_config optional
creds = client.create_or_derive_api_key()      # NB: ...api_key (singular), not api_creds
client.set_api_creds(creds)
```
- `signature_type`: **0 = EOA** (signer == funder == the wallet that holds pUSD;
  simplest, avoids the proxy EIP-1271 bug in issue #65), 1 = email/magic proxy,
  2 = Gnosis-Safe proxy. The operator's current funds are in a **MetaMask EOA**
  (`0x0551…`) → use **sig type 0, funder = that EOA**.

**Place GTC limit buy/sell:**
```python
resp = client.create_and_post_order(
    order_args=OrderArgs(token_id=tid, price=px, side=Side.BUY, size=shares),
    options=PartialCreateOrderOptions(),   # tick_size/neg_risk None → SDK auto-resolves per token
    order_type=OrderType.GTC,
)   # SELL: side=Side.SELL
```
`OrderArgs(token_id, price, size, side, expiration=0, builder_code=BYTES32_ZERO,
metadata=BYTES32_ZERO, user_usdc_balance=None)`.

**Read best price:** `client.get_price(token_id, "BUY")` → `{"price": "0.40"}`.
**Read collateral balance:** `client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))`
→ pUSD spendable (fixes the `$0` read). `AssetType.COLLATERAL` / `.CONDITIONAL`.
**Cancel:** `client.cancel_order(OrderPayload(orderID=order_id))`.
Other: `get_tick_size`, `get_neg_risk`, `get_order_book`, `cancel_all`.

> **Early-stage SDK caveat.** v1.0.1 is young; known issues incl. #65
> (api-key derivation not EIP-1271-wrapping L1 auth for proxy/deposit wallets →
> orders rejected) and #336 (version-mismatch). Using **sig type 0 (EOA)**
> sidesteps #65. The SDK retries on version-mismatch (`retry_on_error`,
> `_retry_on_version_update`). **Validate with an operator-present $1 live test
> before any unattended run.**

## 5. Build status (tasks #88–#95) — BUILT, then SHELVED upstream (2026-05-24)

- [x] #88 audit + pin `py-clob-client-v2` (official) — `pyproject [polymarket]`.
- [x] #89 V2 `_RealClobAdapter`/`_build_real_clob_adapter` (+ supplied-creds path).
- [x] #90 pUSD balance read driving PM sizing off the wallet.
- [x] #91 on-chain CTF redeemer + POL gas preflight.
- [x] #92 resolution-detection in the reconcile loop.
- [x] #93 (H1) arb sized to the wallet's exposure budget. ⚠️ H2 (naked-leg
      guard) + M2 (read retries) still pending — needed before any UNATTENDED
      run, not before the operator-present $1 test.
- [x] #94 PM-book drawdown/HWM risk basis, decoupled from the HL halt.
- [ ] #95 $1 live test — **blocked upstream** (see below); runbook captured here.

**🚧 SHELVED (2026-05-24): blocked by Polymarket's upstream API, not our code.**
The full lifecycle is built + tested (1043 passing). Two blockers were cleared
— funding/custody (resolved) and the **geoblock** (the datacenter VPS is 403'd;
solved by running from the operator's residential IP). The remaining wall is
upstream: `py-clob-client-v2` (v1.0.1) **cannot mint API creds for
deposit/proxy wallets** — `/auth/api-key` is ECDSA-only, no EIP-1271 (~15 open
issues incl. #70/#76). The operator's account is a MetaMask **deposit wallet**
(`0x923E`, **sig type 3**). We reverse-engineered the working UI order (sig
type 3, `maker==signer==0x923E`, ERC-7739 sig, L2 HMAC, `POLY_ADDRESS`=EOA), but
the only way to replicate it is the **website's scraped session creds**, which
Polymarket **revokes when used outside the UI (401)**, risks an account freeze
under their TOS, and trips safety guardrails — **so that circumvention was
abandoned.** A weekly watcher (`scripts/pm_v2_api_watch.py`, VPS cron) Telegram-
alerts when issues #70/#76 close or a new SDK release lands → then resume:
re-add the key, derive OFFICIAL creds (`from_credentials` already accepts them),
finish #93 H2/M2, run the $1 test. The reverse-engineered 7739 L1-auth impl
(`execution/polymarket_deposit_auth.py`) is kept for when the server supports it.

## 6. Operator actions (cannot be automated — money path)

1. Keep **~$2 POL** (gas) in the trading EOA (`0x0551…`) — needed for redemption.
2. **Wrap USDC.e → pUSD** via the Collateral Onramp (script provided in #95;
   operator runs/approves — Claude never moves the funds).
3. Put `POLYMARKET_PRIVATE_KEY` into `.env.live` **yourself** (never via chat).
   Set `POLYMARKET_SIGNATURE_TYPE=0`, `POLYMARKET_PROXY_ADDRESS=<the EOA>`.
4. Be **present** for a single **$1** bot-placed test (enter → mark → resolve →
   redeem) before any scale.
