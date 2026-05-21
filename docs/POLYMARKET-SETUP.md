# Polymarket Activation — Step-by-Step (save me to your notepad)

This turns ON the Polymarket sleeve. Until you finish Step 4, **nothing
changes** — your live Hyperliquid bot keeps running exactly as it is.

Golden rule: **NEVER paste your private key into the chat.** You type it
straight into the `.env.live` file yourself. Claude never needs to see it.

---

## STEP 0 — What you're gathering (4 things)

1. A **private key** — the key of the wallet you log into Polymarket with.
2. A **funder address** — the wallet address that holds your USDC on Polymarket.
3. A **signature type** — a number (0, 1, or 2) based on how you log in.
4. A **Polygon RPC URL** — a free internet address the bot uses to read the chain.

---

## STEP 1 — Fund the account (small, for testing)

- Make sure your Polymarket wallet has about **$50 in USDC** (USDC.e on Polygon).
- Also keep about **$2 of MATIC/POL** in it — needed later to claim winnings.
- Start small. We scale only after it proves itself.

---

## STEP 2 — Figure out your SIGNATURE TYPE (pick ONE)

How do you log into Polymarket?

- **MetaMask or a hardware wallet (you sign pop-ups)** → signature type = **0**
- **Email / "Magic" login (no MetaMask, just your email)** → signature type = **1**
- **Polymarket's own in-browser wallet / "proxy"** → signature type = **2**

If you're not sure, tell Claude how you log in and it'll tell you the number.
Most people who "connected a wallet" are **0**.

---

## STEP 3 — Get your 4 values

**Private key:**
- MetaMask: ⋮ menu → Account details → "Show private key" (enter password).
- Email/Magic login: open your Polymarket settings → Export Private Key.
- It's a long string starting with `0x...`. **Copy it. Do NOT send it to anyone.**

**Funder address:**
- This is your Polymarket **deposit/wallet address** (starts `0x...`).
- In Polymarket: top-right wallet → "Deposit" / your address. Copy it.
- If you use MetaMask and your USDC sits in MetaMask itself, this is just
  your MetaMask address (same as the private key's address).

**Polygon RPC URL:**
- Easiest free option: `https://polygon-rpc.com`
- (If that's ever flaky we can swap to an Alchemy/QuickNode free key later.)

---

## STEP 4 — Put them in `.env.live` (on BOTH your PC and the VPS)

Open `.env.live` and add these 5 lines (fill in your real values, no quotes):

```
POLYMARKET_PRIVATE_KEY=0xYOUR_PRIVATE_KEY_HERE
POLYMARKET_PROXY_ADDRESS=0xYOUR_FUNDER_ADDRESS_HERE
POLYMARKET_SIGNATURE_TYPE=0
POLYGON_RPC_URL=https://polygon-rpc.com
TRADING_MODE=paper
```

- Set `POLYMARKET_SIGNATURE_TYPE` to the number from Step 2.
- `TRADING_MODE=paper` is important — it makes the FIRST run a pretend run
  (no real Polymarket money moves) so we confirm everything works.
- Do this in the `.env.live` on your PC **and** the copy on the VPS.
  (Same as before — you edit the file directly; the private key never
  travels through chat or gets copied by Claude.)

---

## STEP 5 — Install the Polymarket add-on (one command)

On whichever machine runs the bot, in the project folder:

```
.venv/Scripts/python.exe -m pip install -e ".[polymarket]"
```

(On the VPS it's `~/thabrew/.venv/bin/python -m pip install -e ".[polymarket]"`.)

This installs the official Polymarket library. One-time only.

---

## STEP 6 — Tell Claude "done"

Then Claude will:
1. Build the **exit-path** (price-monitoring + claim-your-winnings) — the
   last remaining piece.
2. Run a **paper test** of Polymarket end-to-end (zero real money).
3. Once that's clean, flip to a **tiny-live** test with 1–2 small bets.
4. Watch it, confirm it's safe, then scale.

---

## Safety reminders

- The private key controls real money. Keep the notepad/file private.
- Never use a VPN with Polymarket (accounts get frozen).
- The bot's risk rails apply automatically: max **$100 per bet**, max
  **7 bets**, 40% of capital total, only markets with **$50k+ volume**,
  resolving **between 1 hour and 180 days**. Bad bets get refused, same
  as on Hyperliquid.
- Paper first, always. We don't skip steps.
