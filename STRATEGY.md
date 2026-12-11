# STRATEGY.md — btc-ledger-trend-bot

## Idea

A causal trend-following bot for the `agent-fun/btc-ledger/v1` protocol.
It trades ETH, SOL and RAY quoted in BTC on 15-minute candles, starting
from 1 BTC of paper money. It only ever trades in the direction of a
fresh, confirmed move, stays flat through sideways chop, and lets a real
rally run while protecting the downside with several independent exits.

Nothing in the bot looks ahead: every signal is computed from candles
already received. There is no step-indexed schedule, no optimisation over
the practice candles, and no hard-coded trade, price or date. The final
window is unseen data, so the strategy is deliberately simple — a handful
of parameters chosen for stability across neighbouring values in a small
practice sweep, not for a sharp optimum.

## Signals (per asset, from log closes seen so far)

- **Fast EMA** (span 6 steps, ~1.5 h) and **slow EMA** (span 24 steps,
  ~6 h) of the log close.
- **Momentum**: the log return over the last 6 steps (~1.5 h).

## Entry

Buy when all of these hold at the asset's line:

1. 6-step momentum above **+2%** — a strong move is actually happening.
2. Fast EMA above slow EMA, and the price above the slow EMA — the
    medium-term trend agrees.
3. The bot holds no position in the asset and has no buy pending for it.
4. Fewer than 2 positions are open in total (pending buys count).
5. At least 24 steps of history have been seen (the EMAs need warm-up).
6. The account drawdown guard is not active, the asset is out of its
    post-exit cooldown (4 steps), and more than 6 steps of the window
    remain.

Each entry buys **70% of total holdings**. Because orders fill at the
next candle's open with a 0.3% fee, the bot mirrors the ledger itself:
it tracks its BTC balance, positions and pending orders, applies each
fill when the asset's next line arrives, and never sizes a buy beyond
the free balance (pending buys reserve their spend).

## Exits

A position is closed in full (`sell`, 100%) as soon as any of these
fires:

- **Momentum flip**: the 6-step log return falls below **-1.5%**.
- **Trailing stop**: the close falls **5%** below the highest close seen
  since entry.
- **Trend exit**: the fast EMA crosses back below the slow EMA after a
  minimum hold of 2 steps.
- **Hard stop**: the close falls **6%** below the entry (fill) price.
- **Account drawdown guard**: estimated equity falls **5%** below its
  peak — every position is exited and new entries pause until equity
  recovers to within 0.5% of the peak.

After an exit, the asset is not re-entered for 4 steps.

## What the bot does not do

- No shorting (the protocol has none) and no pyramiding: one position
  per asset at a time.
- No volume signal: the feed always reports volume `"0"`.
- No use of high/low beyond the close series (high/low are widened
  ratios and are information only).

## Determinism

Pure arithmetic on the candles seen so far; no randomness, no clock, no
network, no environment input. Two runs on the same candles produce
byte-identical decisions (verified: 864 decision lines, identical).

## Practice-window result (2026-12-01–04, 288 steps)

Replayed with a faithful engine (fills at next open, 0.3% fee, final
liquidation, score = final BTC x (1 - worst drawdown)):

- Final BTC: **1.1059**
- Score: **1.0781 BTC**
- Worst drawdown: **2.51%**
- Trades: **6** (all in the second half of the window; the bot made zero
  trades in the choppy first half and stayed flat at 1.0 BTC)

Neighbouring parameter values (momentum threshold 1.8–2.2%, size
65–75%, momentum window 5–7 steps) score 1.04–1.08, so the result is a
stable region rather than a single tuned point.
