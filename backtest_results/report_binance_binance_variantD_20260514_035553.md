# Backtest [binance_variantD]: binance 2022-04-06 to 2026-05-13

## Headline
  Trades:        1047
  Start equity:  $1,000.00
  Final equity:  $788.86
  Total return:  -21.11%
  Benchmark (BTC buy-and-hold): 79.68%

## Stats
  Win rate:           35.6%
  Avg win  ($):       10.38
  Avg loss ($):       -6.06
  Win/loss ratio:     1.71
  Profit factor:      0.95
  Max drawdown:       37.56%
  Sharpe (annual):    -0.13

## Exit reasons
     trailing_stop: 762
              stop: 274
       regime_stop: 10
         time_stop: 1

## Trade duration (hours)
  p25 / p50 / p75 / max:   21.6 / 46.0 / 81.6 / 336.0
  mean:                    59.0
  buckets:
        <=4h: 35
       4-12h: 111
      12-24h: 163
        1-3d: 431
        3-7d: 265
         >7d: 42

## Acceptance criteria (docs/02-strategies.md)
  [FAIL] Max drawdown         < 35%                               actual: 37.56
  [FAIL] Sharpe (annualised)  > 1.0                               actual: -0.13
  [PASS] Win rate             >= 35%                              actual: 35.6%
  [PASS] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 1.71
  [PASS] Number of trades     >= 100                              actual: 1047
  [FAIL] vs BTC buy-and-hold  > 79.68%                            actual: -21.11%

## Overall: FAIL