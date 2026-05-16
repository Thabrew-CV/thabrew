# Backtest [notrailing]: bybit 2024-05-14 to 2026-05-13

## Headline
  Trades:        191
  Start equity:  $1,000.00
  Final equity:  $517.49
  Total return:  -48.25%
  Benchmark (BTC buy-and-hold): 30.01%

## Stats
  Win rate:           10.5%
  Avg win  ($):       16.23
  Avg loss ($):       -4.72
  Win/loss ratio:     3.44
  Profit factor:      0.40
  Max drawdown:       50.86%
  Sharpe (annual):    -2.74

## Exit reasons
                tp: 18
     trailing_stop: 2
              stop: 102
       regime_stop: 13
         time_stop: 56

## Acceptance criteria (docs/02-strategies.md)
  [FAIL] Max drawdown         < 35%                               actual: 50.86
  [FAIL] Sharpe (annualised)  > 1.0                               actual: -2.74
  [FAIL] Win rate             >= 35%                              actual: 10.5%
  [PASS] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 3.44
  [PASS] Number of trades     >= 100                              actual: 191
  [FAIL] vs BTC buy-and-hold  > 30.01%                            actual: -48.25%

## Overall: FAIL