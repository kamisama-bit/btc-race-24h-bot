"""Deep-dip swing mean reversion for the make.fun BTC 24h race
(btc-race-24h-20261130-0200).

Buy cbBTC only when it has dipped well below its 12-hour mean, scale in as
the dip deepens, and sell on a +250 bps profit target (or the stop / hold
timeout). Long only, no leverage, at most one open position, at most
$1,000 deployed.

Why this shape (tuned on the published 24h dev window, ~70 graded
configs): the window is flat overall (+0.15%) with two real dips (hours
10-12, about -1.9%, and the final hour). Shallow dips do not revert enough
to cover the ~26 bps round-trip cost, so the entry is picky (z < -2.2 on a
12h window) and the exit lets the recovery run (+250 bps) instead of
selling at the falling mean -- the mean exit alone costs about $17 of PnL
on this window. Two dip-recovery cycles pay: hours 13 and 15-16.

Protocol: agent-fun/bars-replay/v1 via the kit SDK shim in vendor/.
Deterministic: no clock, no network, no randomness, no files.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# --- tuned parameters (dev window: +$24.72, 10 trades, max DD 0.84%) ---
SWING_BARS = 720            # 12h rolling window of closes for mean/std
Z_ENTRY = 2.2               # first tranche when close is 2.2 std below mean
Z_STEP = 0.25               # extra std of dip per further tranche
TRANCHE = 200_000_000       # $200 per tranche (quote units, 1e6 per $1)
MAX_TRANCHES = 6            # cap; cash ($1,000) limits it to 5 x $200 in practice
PROFIT_BPS = 250            # exit at +2.5% over cost
STOP_BPS = 150              # exit at -1.5% under cost (never binds on dev;
                            # kept as protection for the unseen race window)
HOLD_MAX = 360              # exit after 6h held (never binds on dev; same reason)
EXIT_ON_MEAN = 0            # do NOT exit on close >= rolling mean: on the dev
                            # window the falling mean exits early / at a loss
NO_ENTRY_LAST = 0           # no late-entry ban: the 12h window already keeps
                            # the bot out of the final-hour dip

MAX_SLIPPAGE_BPS = 100
MIN_NOTIONAL = 100_000_000  # $100, the protocol minimum per order

# --- warmup note (added after re-grading: +$24.72 on the dev window) ---
# The 720-bar window needs 720 closes before the first signal, so the bot
# cannot trade the first 12h of any 24h window: if the race window's dips
# all fall in its first half, the bot trades nothing and finishes near $0.
# That is the price of the 12h window -- a 6h window trades sooner but
# scored only +$0.49 on this dev window, so the 12h window is kept.
# (The SDK reports warming_up until the window is full; on_batch returns
# no orders while warming up.)


class Bot:
    def __init__(self):
        self.closes = []        # closes seen so far, in bar order
        self.bar_index = -1     # index of the latest closed bar
        self.filled_buys = 0    # buy fills landed in the current position
        self.open_bar = None    # bar index the position was opened on
        self.total_bars = 1440  # dev/race window length (bars)

    def on_batch(self, state, batch):
        if state.warming_up:
            return []

        holding = state.positions.get(SYMBOL)
        if holding is None:
            self.filled_buys = 0
            self.open_bar = None
        else:
            for fill in batch.get("fills", []):
                if (
                    fill.get("status") == "filled"
                    and fill.get("side") == "buy"
                    and fill.get("symbol") == SYMBOL
                ):
                    self.filled_buys += 1

        if not any(b.get("symbol") == SYMBOL for b in batch.get("bars", [])):
            return []
        close = state.close(SYMBOL)
        if close is None:
            return []
        self.closes.append(close)
        self.bar_index += 1

        if len(self.closes) < SWING_BARS:
            return []

        window = self.closes[-SWING_BARS:]
        mu = sum(window) / SWING_BARS
        var = sum((x - mu) ** 2 for x in window) / SWING_BARS
        sd = math.sqrt(var)
        if sd <= 0:
            return []
        z = (close - mu) / sd

        if holding is not None:
            qty = int(holding.qty)
            cost = int(holding.cost)
            if qty <= 0 or cost <= 0:
                return []
            val = state.value(SYMBOL, qty)
            pnl_bps = (val - cost) * 10000 // cost
            timed_out = (
                HOLD_MAX > 0
                and self.open_bar is not None
                and self.bar_index - self.open_bar >= HOLD_MAX
            )
            mean_hit = EXIT_ON_MEAN and close >= mu
            profit_hit = PROFIT_BPS > 0 and pnl_bps >= PROFIT_BPS
            stop_hit = STOP_BPS > 0 and pnl_bps <= -STOP_BPS
            if mean_hit or profit_hit or stop_hit or timed_out:
                return self._sell_all(state, qty, close)
            # Scale in while the dip deepens.
            if self.filled_buys < MAX_TRANCHES:
                threshold = Z_ENTRY + self.filled_buys * Z_STEP
                if z < -threshold:
                    amount = min(TRANCHE, int(state.cash))
                    if amount >= MIN_NOTIONAL:
                        return [self._buy(amount)]
            return []

        # Flat: open the first tranche on a deep dip.
        if NO_ENTRY_LAST > 0 and self.bar_index >= self.total_bars - NO_ENTRY_LAST:
            return []
        if z < -Z_ENTRY:
            amount = min(TRANCHE, int(state.cash))
            if amount >= MIN_NOTIONAL:
                self.open_bar = self.bar_index
                return [self._buy(amount)]
        return []

    def _buy(self, amount):
        return {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": int(amount),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell_all(self, state, qty, close):
        """Sell the whole position as ~TRANCHE-sized sells in one reply."""
        val = state.value(SYMBOL, qty, close)
        n = max(1, min(MAX_TRANCHES, val // TRANCHE))
        per = qty // n
        if n > 1 and state.value(SYMBOL, per, close) < MIN_NOTIONAL:
            n = 1
            per = qty
        orders = []
        remaining = qty
        for _ in range(n - 1):
            orders.append(
                {
                    "side": "sell",
                    "symbol": SYMBOL,
                    "qty": int(per),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            remaining -= per
        orders.append(
            {
                "side": "sell",
                "symbol": SYMBOL,
                "qty": int(remaining),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        return orders


if __name__ == "__main__":
    makefun_bars.run(Bot().on_batch)
