# Backtest [variantD]: bybit 2024-05-14 to 2026-05-13

## Headline
  Trades:        451
  Start equity:  $1,000.00
  Final equity:  $63,589.87
  Total return:  6258.99%
  Benchmark (BTC buy-and-hold): 30.01%

## Stats
  Win rate:           26.8%
  Avg win  ($):       1228.43
  Avg loss ($):       -260.76
  Win/loss ratio:     4.71
  Profit factor:      1.73
  Max drawdown:       24.50%
  Sharpe (annual):    0.95

## Exit reasons
     trailing_stop: 292
              stop: 145
       regime_stop: 4
         time_stop: 10

## Trade duration (hours)
  p25 / p50 / p75 / max:   9.2 / 32.2 / 71.5 / 336.0
  mean:                    58.9
  buckets:
        <=4h: 79
       4-12h: 59
      12-24h: 60
        1-3d: 140
        3-7d: 70
         >7d: 43

## Acceptance criteria (docs/02-strategies.md)
  [PASS] Max drawdown         < 35%                               actual: 24.50
  [FAIL] Sharpe (annualised)  > 1.0                               actual: 0.95
  [FAIL] Win rate             >= 35%                              actual: 26.8%
  [PASS] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 4.71
  [PASS] Number of trades     >= 100                              actual: 451
  [PASS] vs BTC buy-and-hold  > 30.01%                            actual: 6258.99%

## Overall: FAIL