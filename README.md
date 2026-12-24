# EMA Thrust Breakout — Hourly Solana Paper Bot

[![make.fun bounty](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/Chenxuan-Xie/makefun-solana-fa2d5333/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/Chenxuan-Xie/makefun-solana-fa2d5333/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333)

A deterministic, long-only paper-trading bot for hourly Solana bars, entered
in the [make.fun bounty](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333).
Paper money only; no real funds are traded.

## Strategy

- **Entry (thrust):** close above the 18h EMA, 6h EMA above the 18h EMA,
  6h momentum above +0.8%, price near its 12h high, hourly volatility in a
  sane band, and a Kaufman efficiency ratio above 0.35 so choppy,
  directionless bars never trigger entries. A breadth check blocks new longs
  during a broad hourly selloff.
- **Exit:** trend flip (with hysteresis and a minimum hold), momentum
  rollover below −2%, or a 7% trailing stop from the highest close held.
  Exited symbols cool down for 8 hours before re-entry.
- **Sizing:** volatility-targeted weight per position (max 3 holdings),
  capped by the competition's max weight, available cash, and ~1% of the
  quoted pool depth to limit market impact.
- **Risk guard:** a 9% drawdown from peak equity flattens the book and halts
  entries for 12 hours. Manipulated-looking bars (huge range, zero volume)
  are skipped.

## Protocol

Speaks `agent-fun/bars-replay/v1`: reads `hello` / `batch` / `done` JSON
lines on stdin, answers each batch with one `reply` echoing its `seq` and
carrying `orders` (buys by notional, sells by qty). Pending orders are
tracked so nothing double-buys before a fill lands at the next bar's open.
No network, no lookahead, no randomness.

## Run

```sh
python3 main.py
```

Then feed it hello/batch JSON lines on stdin; replies appear on stdout.
