#!/usr/bin/env python3
"""BTC Ledger trend bot — causal EMA trend follower, rewritten from scratch.

Protocol: agent-fun/btc-ledger/v1. Standard input carries one NDJSON
candle per line (asset, t, open/high/low/close as integer pBTC strings,
volume always "0"); the bot answers each line with exactly one JSON
decision on stdout: {"action":"hold"}, {"action":"buy","pct":N} or
{"action":"sell","pct":N}, with N a whole number from 20 to 100.

Approach: trade ETH, SOL and RAY quoted in BTC on 15-minute candles,
starting from 1 BTC of paper money. For each asset the bot keeps the
log close and two exponential moving averages — a fast one (span 6
steps, ~1.5 h) and a slow one (span 24 steps, ~6 h) — plus the log
return over the last 6 steps. It buys only on a strong, confirmed move:
the 6-step return above +2% while the fast EMA and the price both sit
above the slow EMA. Each entry takes 70% of total holdings, at most
two positions at once. It sells a position in full when the 6-step
return flips below -1.5%, when the close drops 5% below the highest
close since entry, when the fast EMA crosses back under the slow EMA
after a minimum hold of 2 steps, or when the close falls 6% below the
fill price. A whole-account guard exits everything and pauses new
entries if estimated equity falls 5% below its peak.

Orders fill at the next candle's open, so the bot keeps its own mirror
of the ledger — BTC balance, positions and pending orders — and applies
each fill when the asset's next line arrives, never sizing a buy beyond
the free balance (pending buys reserve their spend).

Everything is causal: every signal uses only candles already seen.
There is no step-indexed schedule, no optimisation over the practice
candles, and no hard-coded trade, price or date. The bot is fully
deterministic — pure arithmetic, no randomness, clock or network —
and uses only the Python 3.13 standard library.
"""

import json
import math
import sys

TRADEABLE = ("ETH", "SOL", "RAY")
PBTC_PER_BTC = 10 ** 12          # prices and quantities use 1e-12 units
STARTING_BALANCE = 10 ** 12      # 1 BTC of paper money
FEE_NUM = 9970                   # 0.3% fee: a fill keeps 99.7% of notional
FEE_DEN = 10000
WINDOW_STEPS = 288               # 15-minute candles in the replay window


class Settings:
    """Tunable knobs, chosen for stability across neighbouring values."""

    def __init__(self):
        self.fast_span = 6        # fast EMA span, in 15-minute steps
        self.slow_span = 24       # slow EMA span, in 15-minute steps
        self.mom_steps = 6        # momentum lookback, in steps (1.5 h)
        self.mom_entry = 0.02     # minimum 6-step log return to enter
        self.breakout_steps = 0   # enter only above the max close of the
                                  # last N steps (0 = disabled)
        self.trail = 0.05         # trailing stop: exit if close < peak * (1 - trail)
        self.mom_exit = -0.015    # exit if 6-step log return falls below
                                  # this (0 = disabled)
        self.stop = 0.06          # hard stop: exit if close < entry * (1 - stop)
        self.entry_pct = 70       # buy size, percent of total holdings
        self.max_positions = 2    # maximum concurrent positions (pending
                                  # buys count toward the limit)
        self.cooldown = 4         # steps to wait before re-entering an
                                  # exited asset
        self.min_hold = 2         # minimum steps held before a trend exit
                                  # may fire
        self.guard = 0.05         # account drawdown that triggers exit-all
                                  # plus a pause on new entries
        self.tail_steps = 6       # do not open in the final N steps of
                                  # the window


class AssetState:
    """Everything the bot remembers about one asset."""

    def __init__(self):
        self.log_closes = []      # log closes, newest last (trimmed)
        self.ema_fast = None
        self.ema_slow = None
        self.qty = 0              # position, in 1e-12 units
        self.fill_px = None       # price the position filled at
        self.high_px = None       # highest close seen while holding
        self.fill_step = None
        self.reenter_after = -1   # earliest step a new entry is allowed


class TrendBot:
    def __init__(self, settings=None):
        self.cfg = settings or Settings()
        # Ledger mirror (integers, pBTC / 1e-12 units).
        self.balance = STARTING_BALANCE
        self.assets = {a: AssetState() for a in TRADEABLE}
        self.pending = []         # (asset, kind, amount, step_decided)
        self.reserved = 0         # BTC committed to pending buys
        self.latest_close = {a: None for a in TRADEABLE}
        # Window / account state.
        self.step = -1
        self.last_t = None
        self.equity_peak = STARTING_BALANCE
        self.paused = False

    # -- ledger mirror -------------------------------------------------

    def _settle(self, asset, open_px):
        """Apply (or drop) this asset's pending order at this line's open.

        Fills happen at the next candle's open; a pending order only
        fills if this line is exactly one step after the decision.
        Otherwise the order never fills and is dropped.
        """
        still_open = []
        for (a, kind, amount, decided_step) in self.pending:
            if a != asset:
                still_open.append((a, kind, amount, decided_step))
                continue
            if decided_step != self.step - 1:
                # No candle at the next step: never fills.
                if kind == "buy":
                    self.reserved -= amount
                continue
            st = self.assets[asset]
            if kind == "buy":
                spend = amount
                qty = (spend * FEE_NUM // FEE_DEN) * PBTC_PER_BTC // open_px
                self.reserved -= spend
                if qty <= 0:
                    continue  # rejected at the fill, takes no BTC
                self.balance -= spend
                st.qty += qty
                st.fill_px = open_px
                st.fill_step = self.step
                st.high_px = open_px
            else:  # sell: amount None means "the whole position"
                qty = st.qty if amount is None else min(amount, st.qty)
                if qty <= 0:
                    continue
                proceeds = (qty * open_px // PBTC_PER_BTC) * FEE_NUM // FEE_DEN
                self.balance += proceeds
                st.qty -= qty
                if st.qty == 0:
                    st.fill_px = None
                    st.high_px = None
                    st.fill_step = None
                    st.reenter_after = self.step + self.cfg.cooldown
        self.pending = still_open

    def _holdings(self):
        """Total holdings: BTC balance plus positions at latest closes."""
        total = self.balance
        for a in TRADEABLE:
            st = self.assets[a]
            if st.qty and self.latest_close[a] is not None:
                total += st.qty * self.latest_close[a] // PBTC_PER_BTC
        return total

    def _slots_used(self):
        # Filled positions plus buys still waiting to fill: a buy decided
        # on this step's earlier line already commits the slot.
        filled = sum(1 for a in TRADEABLE if self.assets[a].qty > 0)
        waiting = sum(1 for (a, k, _, _) in self.pending if k == "buy")
        return filled + waiting

    def _buy_waiting(self, asset):
        return any(a == asset and k == "buy"
                   for (a, k, _, _) in self.pending)

    # -- decisions ------------------------------------------------------

    def _exit_triggered(self, asset, close, logc, hist):
        """True when any exit rule fires for a held position.

        Checked in priority order: the account guard first, then the
        trailing stop, the hard stop, the trend (EMA) exit, and finally
        the momentum flip. The first rule that fires decides.
        """
        cfg = self.cfg
        st = self.assets[asset]
        if self.paused:
            return True
        if (st.high_px is not None
                and close < st.high_px * (1.0 - cfg.trail)):
            return True
        if (st.fill_px is not None
                and close < st.fill_px * (1.0 - cfg.stop)):
            return True
        if (self.step - (st.fill_step or 0) >= cfg.min_hold
                and st.ema_fast < st.ema_slow):
            return True
        if (cfg.mom_exit < 0 and len(hist) > cfg.mom_steps
                and logc - hist[-1 - cfg.mom_steps] < cfg.mom_exit):
            return True
        return False

    def decide(self, line):
        """Return one decision dict for one candle line."""
        asset = line.get("asset")
        if asset not in TRADEABLE:
            return {"action": "hold"}
        try:
            close = int(line["close"])
            open_px = int(line["open"])
        except (KeyError, TypeError, ValueError):
            return {"action": "hold"}
        if close <= 0 or open_px <= 0:
            return {"action": "hold"}

        t = line.get("t")
        if t != self.last_t:
            self.step += 1
            self.last_t = t

        # A fill for this asset happens before its line is answered.
        self._settle(asset, open_px)
        self.latest_close[asset] = close

        # Indicators from closes seen so far (causal only).
        cfg = self.cfg
        st = self.assets[asset]
        logc = math.log(close)
        hist = st.log_closes
        hist.append(logc)
        keep = max(cfg.slow_span, cfg.mom_steps, cfg.breakout_steps) + 2
        if len(hist) > keep:
            del hist[: len(hist) - keep]
        k_fast = 2.0 / (cfg.fast_span + 1)
        k_slow = 2.0 / (cfg.slow_span + 1)
        if st.ema_fast is None:
            st.ema_fast = logc
            st.ema_slow = logc
        else:
            st.ema_fast += k_fast * (logc - st.ema_fast)
            st.ema_slow += k_slow * (logc - st.ema_slow)

        # Track the peak close while in a position (trailing stop).
        if st.qty > 0 and st.high_px is not None:
            if close > st.high_px:
                st.high_px = close

        # Whole-account drawdown guard, on the mirrored equity.
        equity = self._holdings()
        if equity > self.equity_peak:
            self.equity_peak = equity
        if equity < self.equity_peak * (1.0 - cfg.guard):
            self.paused = True
        elif equity >= self.equity_peak * 0.995:
            self.paused = False

        # --- exits first: never hold a position the rules say to close.
        if st.qty > 0 and self._exit_triggered(asset, close, logc, hist):
            return self._close(asset, 100)

        # --- entries.
        if st.qty > 0 or self._buy_waiting(asset):
            return {"action": "hold"}
        if self.paused:
            return {"action": "hold"}
        if self.step < cfg.slow_span:
            return {"action": "hold"}  # warm-up: EMAs not meaningful yet
        if self.step >= WINDOW_STEPS - cfg.tail_steps:
            return {"action": "hold"}  # too late in the window to open
        if self.step < st.reenter_after:
            return {"action": "hold"}
        if self._slots_used() >= cfg.max_positions:
            return {"action": "hold"}

        mom = None
        if len(hist) > cfg.mom_steps:
            mom = logc - hist[-1 - cfg.mom_steps]
        if mom is None or mom < cfg.mom_entry:
            return {"action": "hold"}
        if not (st.ema_fast > st.ema_slow and logc > st.ema_slow):
            return {"action": "hold"}
        if cfg.breakout_steps > 0:
            # Donchian-style breakout: only enter at a fresh N-step high,
            # which keeps the bot out of sideways chop.
            n = cfg.breakout_steps
            if len(hist) <= n or logc <= max(hist[-1 - n:-1]):
                return {"action": "hold"}

        return self._open(asset, cfg.entry_pct)

    def _open(self, asset, pct):
        equity = self._holdings()
        spend = equity * pct // 100
        free = self.balance - self.reserved
        if spend > free:
            # Shrink to what the free balance allows, with a safety margin
            # for the small gap between mirrored and true equity.
            pct = int(free * 90 // 100 * 100 // equity) if equity else 0
            if pct < 20:
                return {"action": "hold"}
            spend = equity * pct // 100
        self.pending.append((asset, "buy", spend, self.step))
        self.reserved += spend
        return {"action": "buy", "pct": int(pct)}

    def _close(self, asset, pct):
        # A 100% sell always closes the whole position in the engine (the
        # engine caps the computed amount at the position), so mirror it
        # as a whole-position sell to keep the mirror exact.
        if pct >= 100:
            if self.assets[asset].qty <= 0:
                return {"action": "hold"}
            self.pending.append((asset, "sell", None, self.step))
            return {"action": "sell", "pct": 100}
        equity = self._holdings()
        close = self.latest_close[asset]
        amount = (equity * pct // 100) * PBTC_PER_BTC // close
        amount = min(amount, self.assets[asset].qty)
        if amount <= 0:
            return {"action": "hold"}
        self.pending.append((asset, "sell", amount, self.step))
        return {"action": "sell", "pct": int(pct)}


def main():
    bot = TrendBot()
    out = sys.stdout
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            line = json.loads(raw)
            if not isinstance(line, dict):
                raise ValueError("not an object")
        except Exception:
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        decision = bot.decide(line)
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
