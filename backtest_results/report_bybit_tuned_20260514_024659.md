# Backtest [tuned]: bybit 2024-05-14 to 2026-05-13

## Headline
  Trades:        203
  Start equity:  $1,000.00
  Final equity:  $746.69
  Total return:  -25.33%
  Benchmark (BTC buy-and-hold): 30.01%

## Stats
  Win rate:           50.2%
  Avg win  ($):       3.97
  Avg loss ($):       -6.52
  Win/loss ratio:     0.61
  Profit factor:      0.62
  Max drawdown:       29.14%
  Sharpe (annual):    -1.74

## Exit reasons
                tp: 3
     trailing_stop: 100
              stop: 71
       regime_stop: 10
         time_stop: 19

## Acceptance criteria (docs/02-strategies.md)
  [PASS] Max drawdown         < 35%                               actual: 29.14
  [FAIL] Sharpe (annualised)  > 1.0                               actual: -1.74
  [PASS] Win rate             >= 35%                              actual: 50.2%
  [FAIL] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 0.61
  [PASS] Number of trades     >= 100                              actual: 203
  [FAIL] vs BTC buy-and-hold  > 30.01%                            actual: -25.33%

## Overall: FAIL