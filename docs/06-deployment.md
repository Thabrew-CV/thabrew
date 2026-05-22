# 06 — Deployment

How to run Thabrew on your machine, then on a VPS for production.

---

## Local development

### Prerequisites

- Python 3.11+
- `uv` (recommended) or `pip`
- Git
- SQLite (bundled with Python)

### Setup

```bash
git clone <repo>
cd thabrew

# Virtual env + deps
uv venv
source .venv/bin/activate
uv pip install -e ".[dev]"

# Config
cp .env.example .env
# Edit .env, fill in API keys (use Hyperliquid testnet keys for now)

# DB init
alembic upgrade head

# Run tests
pytest

# Backtest a strategy
python -m thabrew.scripts.backtest --strategy trend --start 2023-01-01 --end 2024-12-31

# Run in paper mode (no real orders)
python -m thabrew.main --mode paper

# Run live (only after paper reconciliation passes)
python -m thabrew.main --mode live
```

### Pre-commit hooks

`ruff` and `mypy` as pre-commit hooks. Config in `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/astral-sh/ruff-pre-commit
    rev: v0.6.0
    hooks:
      - id: ruff
      - id: ruff-format
  - repo: https://github.com/pre-commit/mirrors-mypy
    rev: v1.11.0
    hooks:
      - id: mypy
```

Install with `pre-commit install`.

---

## Production: Hetzner VPS

### Sizing

Phase 1–3: **Hetzner CX22** (2 vCPU, 4 GB RAM, 40 GB SSD) — ~€4.51/month.

Upgrade to CX32 if running multiple instances or adding Postgres locally.

### Provisioning

1. Create CX22 in Hetzner Cloud Console, Ubuntu 24.04, Frankfurt or Helsinki.
2. SSH in as root. Create a non-root user `thabrew`. Disable root SSH.
3. UFW firewall: allow only SSH (port 22) and outbound.
4. Install Python 3.12, `uv`, `git`, `sqlite3`.
5. Generate SSH key for the `thabrew` user, add to GitHub deploy keys (read-only).

### Deploy

```bash
# As `thabrew` user
cd ~
git clone git@github.com:<you>/thabrew.git
cd thabrew

uv venv
source .venv/bin/activate
uv pip install -e .

# Production env file (NOT committed)
sudo install -m 0600 -o thabrew -g thabrew /dev/null /etc/thabrew.env
sudo nano /etc/thabrew.env  # paste production env vars

# DB init
alembic upgrade head
```

### systemd service

Create `/etc/systemd/system/thabrew.service`:

```ini
[Unit]
Description=Thabrew Trading System
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=thabrew
WorkingDirectory=/home/thabrew/thabrew
EnvironmentFile=/etc/thabrew.env
ExecStart=/home/thabrew/thabrew/.venv/bin/python -m thabrew.main --mode live
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=thabrew

# Hardening
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
ProtectHome=read-only
ReadWritePaths=/home/thabrew/thabrew/logs /home/thabrew/thabrew/data /home/thabrew/thabrew/backups

[Install]
WantedBy=multi-user.target
```

Enable and start:

```bash
sudo systemctl daemon-reload
sudo systemctl enable thabrew
sudo systemctl start thabrew
sudo systemctl status thabrew
journalctl -u thabrew -f  # tail logs
```

### Telegram bot as a separate service?

No. Runs in-process as an async task within Thabrew. Single process = fewer moving parts.

### Backups service

`/etc/systemd/system/thabrew-backup.service` and `.timer` for hourly SQLite snapshot:

```ini
# thabrew-backup.service
[Unit]
Description=Thabrew DB Backup
[Service]
Type=oneshot
User=thabrew
ExecStart=/home/thabrew/thabrew/scripts/backup_db.sh

# thabrew-backup.timer
[Unit]
Description=Hourly Thabrew DB Backup
[Timer]
OnCalendar=hourly
Persistent=true
[Install]
WantedBy=timers.target
```

`scripts/backup_db.sh` copies `data/thabrew.db` to `backups/thabrew_$(date +%Y%m%d_%H).db` and prunes older than 7 days.

### Off-VPS backup

Daily cron rsyncs `backups/` to a separate location (Hetzner Storage Box ~€3.20/month, or any S3-compatible bucket).

---

## Secrets management

| Where | What | How |
|---|---|---|
| Local dev | `.env` in repo root | `python-dotenv` reads automatically. `.env` is gitignored. |
| Production | `/etc/thabrew.env`, mode 0600, owned by `thabrew` | systemd `EnvironmentFile` loads it. Not readable by other users. |
| Never | Anywhere in code, in logs, in error messages | Code must use `repr(api_key)[:6] + "..."` if it ever has to surface a key (debugging only). |

When rotating keys:

1. Generate new key on the exchange / API provider.
2. Update `/etc/thabrew.env`.
3. `sudo systemctl restart thabrew`.
4. Revoke old key after confirming new key works.

---

## Logging

- Structured JSON logs via `structlog`.
- One log file per component, in `logs/`, all prefixed `thabrew-`:
  - `logs/thabrew-main.jsonl`
  - `logs/thabrew-strategy.jsonl`
  - `logs/thabrew-risk.jsonl`
  - `logs/thabrew-execution.jsonl`
  - `logs/thabrew-exchange.jsonl`
  - `logs/thabrew-llm.jsonl`
- Rotated daily, compressed after 1 day, deleted after 30 days.
- Also written to systemd journal (`journalctl -u thabrew`).

Important events also push to Telegram regardless of log level: drawdown halts, daily loss halts, reconciliation mismatches, LLM budget warnings, exchange API errors.

---

## Monitoring & health

- Heartbeat: Thabrew pings Telegram once an hour with a one-line status. If no ping for 90 minutes, **operator should investigate**.
- Equity curve: dumped daily to `backups/thabrew-equity-YYYYMMDD.csv` for off-system analysis.

### Operator Telegram commands

The bot answers these from the authorised chat:

- `/status`, `/positions`, `/pnl`, `/trades` — read-only state.
- `/budget`, `/redemptions` — AI spend bands; Polymarket redemption status.
- `/halt`, `/resume` — manual kill-switch / clear.
- **`/close <symbol>`** — flatten one position (e.g. `/close AVAX`). **`/close_all`** — flatten everything. Both route through `OrderManager.force_close` (real exchange close) and reply with realised P&L.

> The `/close` family needs the OrderManagers wired into the bot via
> `register_order_managers` at composition (done in `run_main_loop`).
> Without it the commands reply "no order manager registered for venue …".
> This is the operator's manual flatten path — closing a live position is a
> trade the **operator** triggers; the assistant never sends it directly.

### New runtime knobs (2026-05)

- `HYPERLIQUID_MIN_ORDER_NOTIONAL_USD` (default 5.0) — dust-fill guard; rejects margin-starved partial fills below this notional. 0 disables.
- `LLM_TRIAGE_ENABLED` (recommended `true`), `LLM_TRIAGE_MODEL`, `LLM_TRIAGE_MAX_KEEP` — the Haiku triage gate (see `docs/02-strategies.md → Live inference pipeline`).

---

## Rollback procedure

1. `sudo systemctl stop thabrew`
2. `cd /home/thabrew/thabrew && git checkout <previous-tag>`
3. `uv pip install -e .`
4. `alembic downgrade -1` if migrations rolled forward (only if downgrade is safe)
5. `sudo systemctl start thabrew`
6. Tail logs to confirm clean startup.

If a bad deploy left positions in an inconsistent state, **manually close all positions on the exchange UI first**, then roll back, then run reconciliation.

---

## What this doc does NOT cover

- HA / failover. Single VPS for now.
- Multi-region. Same.
- Kubernetes. Massive overkill for this scale.
