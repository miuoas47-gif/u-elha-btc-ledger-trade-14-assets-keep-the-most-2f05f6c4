#!/usr/bin/env python3
"""BTC Ledger bot — trade ETH, SOL and RAY against BTC on 15-minute candles.

Protocol (agent-fun/btc-ledger/v1): the harness sends one JSON line per
candle on stdin, {"asset","t","open","high","low","close","volume"}, prices
as decimal integer strings in pBTC (10^-12 BTC) per whole unit. The bot
answers each line with exactly one JSON decision on stdout before the next
line arrives: {"action":"hold"} or {"action":"buy","pct":N} /
{"action":"sell","pct":N} with N a whole percent from 20 to 100.

The bot keeps its own exact-integer ledger (pBTC cash, positions in 10^-12
units, pending orders) mirroring the harness rules, so every size it sends
is affordable and every fill is accounted for:

* a buy of N spends floor(E * N / 100) pBTC, E = cash + positions at latest
  closes; it fills at the asset's next open, qty =
  floor(floor(spend * 9970 / 10000) * 10^12 / open), cash falling only then.
* a sell of N sells floor(E * N / 100) worth at the latest close (or the
  whole position when that is as much or more); it fills at the next open
  for floor(value(qty, open) * 9970 / 10000) pBTC.
* every trade pays a 0.3% fee, so a round trip costs ~0.6% before the
  one-step fill lag. Entries therefore need a real edge, not noise.

Strategy (see STRATEGY.md): per-asset trend following on BTC-quoted log
closes. Enter when the fast EMA (8 steps) sits above the slow EMA
(24 steps) and the 16-step momentum clears +2%. Exit in full on a trend
flip, a -3% 16-step momentum, or a 3% trailing stop below the peak since
entry. Buys risk 50% of total holdings per asset. When no asset trends up,
the bot sits in BTC, which keeps the worst drawdown shallow — the score
is final BTC times (1 - worst drawdown), so not losing matters as much as
winning.

Deterministic: no randomness, no wall clock, no network, no input besides
stdin. Only the Python standard library is used.
"""

import json
import math
import sys

PBTC = 10 ** 12            # pBTC per BTC; also 10^-12 units per whole unit
START_PBTC = PBTC          # the bot starts with 1 BTC of paper money
FEE_NUM = 9970             # 0.3% fee: keep 9970 of every 10000
FEE_DEN = 10000

# Strategy parameters (tuned on the kit's practice window, 2026-12-01..04;
# chosen in the flat, robust region of the grid, not at a sharp peak).
FAST_SPAN = 8              # fast EMA span, in 15-minute steps
SLOW_SPAN = 24             # slow EMA span
MOM_STEPS = 16             # momentum lookback (16 steps = 4 hours)
ENTRY_TREND = 0.002        # fast EMA must beat slow EMA by this (log units)
ENTRY_MOM = 0.02           # 16-step return must clear +2% to enter
EXIT_TREND = 0.001         # trend flip threshold for an exit (log units)
EXIT_MOM = -0.03           # 16-step return below -3% exits
STOP_PCT = 0.03            # trailing stop: 3% below the peak since entry
COOLDOWN_STEPS = 4         # steps to wait before re-entering an asset
BUY_PCT = 50               # target size of a new position, % of holdings
MIN_PCT = 20               # harness minimum trade size, % of holdings


def after_fee(amount):
    return (amount * FEE_NUM) // FEE_DEN


def value_pbtc(qty, price):
    return (qty * price) // PBTC


class Bot:
    def __init__(self):
        self.cash = START_PBTC
        self.pos = {}            # asset -> qty in 10^-12 units
        self.pending = {}        # asset -> ("buy", spend, step) | ("sell", qty, step)
        self.closes = {}         # asset -> list of log closes (float)
        self.latest_close = {}   # asset -> latest close price (int pBTC)
        self.entry_peak = {}     # asset -> highest close since entry
        self.cooldown_until = {}  # asset -> step index before which no entry
        self.step = -1
        self.last_t = None

    # -- ledger ---------------------------------------------------------

    def projected_state(self):
        """Cash and positions as the harness sees them at this line: every
        order decided on the previous step has already filled (before this
        step's first line), including orders for assets whose line has not
        arrived yet this step. Those fills are priced at the asset's next
        open, which is not known until its line arrives, so they are
        projected at the latest close; the real fill replaces the estimate
        when the asset's own line arrives."""
        cash = self.cash
        pos = dict(self.pos)
        for asset in sorted(self.pending):
            order = self.pending[asset]
            if order[0] == "buy":
                spend = order[1]
                qty = (after_fee(spend) * PBTC) // self.latest_close[asset]
                if qty > 0:
                    cash -= spend
                    pos[asset] = pos.get(asset, 0) + qty
            else:
                qty = order[1]
                if qty > 0:
                    cash += after_fee(value_pbtc(qty, self.latest_close[asset]))
                    remaining = pos.get(asset, 0) - qty
                    if remaining > 0:
                        pos[asset] = remaining
                    else:
                        pos.pop(asset, None)
        return cash, pos

    def total_holdings(self):
        cash, pos = self.projected_state()
        total = cash
        for asset in sorted(pos):
            total += value_pbtc(pos[asset], self.latest_close[asset])
        return total, cash

    def apply_pending_fill(self, asset, open_price):
        """Fill this asset's pending order at the candle's open, if it was
        decided on the immediately previous step. An order whose asset had
        no candle at the next step was rejected by the harness, so drop it
        unfilled instead."""
        order = self.pending.pop(asset, None)
        if order is None:
            return
        kind = order[0]
        decided_step = order[2]
        if decided_step != self.step - 1:
            return  # rejected (no candle at the next step): never filled
        if kind == "buy":
            spend = order[1]
            qty = (after_fee(spend) * PBTC) // open_price
            if qty > 0:
                self.cash -= spend
                self.pos[asset] = self.pos.get(asset, 0) + qty
        else:
            qty = order[1]
            if qty > 0:
                proceeds = after_fee(value_pbtc(qty, open_price))
                self.cash += proceeds
                remaining = self.pos.get(asset, 0) - qty
                if remaining > 0:
                    self.pos[asset] = remaining
                else:
                    self.pos.pop(asset, None)
                    self.entry_peak.pop(asset, None)

    # -- signals ----------------------------------------------------------

    @staticmethod
    def ema(values, span):
        k = 2.0 / (span + 1.0)
        out = values[0]
        for v in values[1:]:
            out = k * v + (1.0 - k) * out
        return out

    def decide(self, asset, close):
        closes = self.closes[asset]
        closes.append(math.log(close))
        self.latest_close[asset] = close
        n = len(closes)

        holding = self.pos.get(asset, 0) > 0
        pending_buy = asset in self.pending and self.pending[asset][0] == "buy"
        if n < SLOW_SPAN + 1:
            return {"action": "hold"}

        fast = self.ema(closes, FAST_SPAN)
        slow = self.ema(closes, SLOW_SPAN)
        trend = fast - slow
        momentum = math.exp(closes[-1] - closes[-1 - MOM_STEPS]) - 1.0

        if holding or pending_buy:
            peak = self.entry_peak.get(asset)
            if peak is None or close > peak:
                self.entry_peak[asset] = close
                peak = close
            stop_hit = close < peak * (1.0 - STOP_PCT)
            if trend < -EXIT_TREND or momentum < EXIT_MOM or stop_hit:
                self.cooldown_until[asset] = self.step + COOLDOWN_STEPS
                return {"action": "sell", "pct": 100}
            return {"action": "hold"}

        if self.step < self.cooldown_until.get(asset, -1):
            return {"action": "hold"}
        if trend > ENTRY_TREND and momentum > ENTRY_MOM:
            total, cash = self.total_holdings()
            spend = min((total * BUY_PCT) // 100, cash)
            if spend <= 0:
                return {"action": "hold"}
            pct = (spend * 100) // total
            if pct < MIN_PCT:
                return {"action": "hold"}
            return {"action": "buy", "pct": int(min(pct, 100))}
        return {"action": "hold"}

    # -- one line ---------------------------------------------------------

    def on_line(self, line):
        msg = json.loads(line)
        asset = msg["asset"]
        t = msg["t"]
        open_price = int(msg["open"])
        close = int(msg["close"])

        if t != self.last_t:
            self.step += 1
            self.last_t = t
        if asset not in self.closes:
            self.closes[asset] = []

        self.apply_pending_fill(asset, open_price)
        decision = self.decide(asset, close)

        if decision["action"] == "buy":
            total, cash = self.total_holdings()
            spend = (total * decision["pct"]) // 100
            if 0 < spend <= cash:
                self.pending[asset] = ("buy", spend, self.step)
            else:
                decision = {"action": "hold"}
        elif decision["action"] == "sell":
            have = self.pos.get(asset, 0)
            if have <= 0:
                decision = {"action": "hold"}
            else:
                total, _cash = self.total_holdings()
                want = (total * decision["pct"]) // 100
                qty = (want * PBTC) // self.latest_close[asset]
                qty = min(qty, have)
                if qty > 0:
                    self.pending[asset] = ("sell", qty, self.step)
                else:
                    decision = {"action": "hold"}
        return decision


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            decision = bot.on_line(line)
        except Exception:
            # Any problem with one line must never kill the run: an
            # answer that is not a well-formed decision counts as a hold.
            decision = {"action": "hold"}
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
