# Backtest [variantC]: bybit 2024-05-14 to 2026-05-13

## Headline
  Trades:        53
  Start equity:  $1,000.00
  Final equity:  $940.25
  Total return:  -5.97%
  Benchmark (BTC buy-and-hold): 30.01%

## Stats
  Win rate:           54.7%
  Avg win  ($):       4.14
  Avg loss ($):       -7.49
  Win/loss ratio:     0.55
  Profit factor:      0.67
  Max drawdown:       9.61%
  Sharpe (annual):    -0.79

## Exit reasons
                tp: 2
     trailing_stop: 29
              stop: 17
       regime_stop: 1
         time_stop: 4

## Acceptance criteria (docs/02-strategies.md)
  [PASS] Max drawdown         < 35%                               actual: 9.61
  [FAIL] Sharpe (annualised)  > 1.0                               actual: -0.79
  [PASS] Win rate             >= 35%                              actual: 54.7%
  [FAIL] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 0.55
  [FAIL] Number of trades     >= 100                              actual: 53
  [FAIL] vs BTC buy-and-hold  > 30.01%                            actual: -5.97%

## Overall: FAIL