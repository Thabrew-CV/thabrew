# Backtest [binance_spec]: binance 2022-04-06 to 2026-05-13

## Headline
  Trades:        684
  Start equity:  $1,000.00
  Final equity:  $1,055.26
  Total return:  5.53%
  Benchmark (BTC buy-and-hold): 79.68%

## Stats
  Win rate:           71.5%
  Avg win  ($):       3.24
  Avg loss ($):       -7.83
  Win/loss ratio:     0.41
  Profit factor:      1.04
  Max drawdown:       12.99%
  Sharpe (annual):    0.20

## Exit reasons
                tp: 13
     trailing_stop: 497
              stop: 112
       regime_stop: 48
         time_stop: 14

## Trade duration (hours)
  p25 / p50 / p75 / max:   4.5 / 8.2 / 16.0 / 49.8
  mean:                    12.1
  buckets:
        <=4h: 148
       4-12h: 303
      12-24h: 149
        1-3d: 84
        3-7d: 0
         >7d: 0

## Acceptance criteria (docs/02-strategies.md)
  [PASS] Max drawdown         < 35%                               actual: 12.99
  [FAIL] Sharpe (annualised)  > 1.0                               actual: 0.20
  [PASS] Win rate             >= 35%                              actual: 71.5%
  [FAIL] Win/loss ratio       >= 1.6 (avg winner / |avg loser|)   actual: 0.41
  [PASS] Number of trades     >= 100                              actual: 684
  [FAIL] vs BTC buy-and-hold  > 79.68%                            actual: 5.53%

## Overall: FAIL