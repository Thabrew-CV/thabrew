# Backtest: hyperliquid 2026-03-22 to 2026-05-13

## Headline
  Trades:        45
  Start equity:  $1,000.00
  Final equity:  $1,011.88
  Total return:  1.19%
  Benchmark (BTC buy-and-hold): 19.57%

## Stats
  Win rate:           73.3%
  Avg win  ($):       2.97
  Avg loss ($):       -7.17
  Win/loss ratio:     0.41
  Profit factor:      1.14
  Max drawdown:       4.53%
  Sharpe (annual):    0.86

## Exit reasons
     trailing_stop: 35
              stop: 7
       regime_stop: 2
         time_stop: 1

## Acceptance criteria (docs/02-strategies.md)
  [PASS] Max drawdown         < 35%                               actual: 4.53
  [FAIL] Sharpe (annualised)  > 1.0                               actual: 0.86
  [PASS] Win rate             >= 35%                              actual: 73.3%
  [FAIL] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 0.41
  [FAIL] Number of trades     >= 100                              actual: 45
  [FAIL] vs BTC buy-and-hold  > 19.57%                            actual: 1.19%

## Overall: FAIL