# Backtest [variantD_clean]: bybit 2024-05-14 to 2026-05-13

## Headline
  Trades:        467
  Start equity:  $1,000.00
  Final equity:  $240,187.23
  Total return:  23918.72%
  Benchmark (BTC buy-and-hold): 30.01%

## Stats
  Win rate:           26.8%
  Avg win  ($):       3222.79
  Avg loss ($):       -478.54
  Win/loss ratio:     6.73
  Profit factor:      2.46
  Max drawdown:       27.82%
  Sharpe (annual):    1.13

## Exit reasons
     trailing_stop: 295
              stop: 158
       regime_stop: 5
         time_stop: 9

## Trade duration (hours)
  p25 / p50 / p75 / max:   8.5 / 29.0 / 67.6 / 336.0
  mean:                    56.0
  buckets:
        <=4h: 88
       4-12h: 60
      12-24h: 67
        1-3d: 141
        3-7d: 71
         >7d: 40

## Acceptance criteria (docs/02-strategies.md)
  [PASS] Max drawdown         < 35%                               actual: 27.82
  [PASS] Sharpe (annualised)  > 1.0                               actual: 1.13
  [FAIL] Win rate             >= 35%                              actual: 26.8%
  [PASS] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 6.73
  [PASS] Number of trades     >= 100                              actual: 467
  [PASS] vs BTC buy-and-hold  > 30.01%                            actual: 23918.72%

## Overall: FAIL