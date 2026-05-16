# Backtest [binance_variantC]: binance 2022-04-06 to 2026-05-13

## Headline
  Trades:        214
  Start equity:  $1,000.00
  Final equity:  $919.62
  Total return:  -8.04%
  Benchmark (BTC buy-and-hold): 79.68%

## Stats
  Win rate:           69.2%
  Avg win  ($):       2.33
  Avg loss ($):       -6.44
  Win/loss ratio:     0.36
  Profit factor:      0.81
  Max drawdown:       10.52%
  Sharpe (annual):    -0.42

## Exit reasons
                tp: 1
     trailing_stop: 158
              stop: 34
       regime_stop: 15
         time_stop: 6

## Trade duration (hours)
  p25 / p50 / p75 / max:   4.8 / 8.8 / 18.9 / 48.0
  mean:                    13.1
  buckets:
        <=4h: 38
       4-12h: 91
      12-24h: 57
        1-3d: 28
        3-7d: 0
         >7d: 0

## Acceptance criteria (docs/02-strategies.md)
  [PASS] Max drawdown         < 35%                               actual: 10.52
  [FAIL] Sharpe (annualised)  > 1.0                               actual: -0.42
  [PASS] Win rate             >= 35%                              actual: 69.2%
  [FAIL] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 0.36
  [PASS] Number of trades     >= 100                              actual: 214
  [FAIL] vs BTC buy-and-hold  > 79.68%                            actual: -8.04%

## Overall: FAIL