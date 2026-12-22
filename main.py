"""Paper bot for a sealed seventy-two-hour hourly-bars final.

Entries close before the final window exists, so this strategy keys
only on flow shapes visible in bars already received, never on a
calendar fitted to the practice window. Cash is the default state.

Two engines share one risk shell:

* Washout reclaim. When a symbol trades more than a tenth below the
  highest print of its last twenty-four hours yet has already
  climbed more than one percent over the last three hours without
  dropping hard on the latest bar, forced selling looks exhausted.
  The bot takes a full quarter-weight slot, four names at most,
  ranked by washout depth tempered by the reclaim speed. Thin
  holiday pools overshoot on capitulation; the reclaim leg is where
  the money is made, so entries wait for it instead of catching the
  fall itself.

* Basket trend sleeve. At twelve-bar checkpoints, if the equal
  weight basket gained over one percent across twelve hours, the
  book scales toward ninety percent gross spread evenly over every
  symbol. A straight-up final then still beats holding the basket
  instead of watching it from cash. The sleeve is dropped at a
  checkpoint where the basket has rolled below minus half a percent
  over twelve hours.

Every position answers to a six percent hard stop, a trailing exit
that arms after a four percent gain and fires two and a half percent
under the position peak, and a thirty-six-hour time exit for reclaim
trades. An equity brake flattens the book at a ten percent drawdown
from peak and stands down until equity recovers, far inside the
twenty-five percent guardrail. If a dead window produces almost no
orders, two small late buys keep the eight-trade minimum reachable.

Orders decided on one bar fill at the next bar open through the
vendored bars-replay shim. Deterministic, standard library only, no
clock, no network, no environment reads.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

DEPTH_TRIGGER = 0.10
RECLAIM_MIN = 0.01
LAST_BAR_FLOOR = -0.01
SLOT_FRACTION = 0.25
SLOT_LIMIT = 4
STOP_LOSS = 0.06
TRAIL_ARM = 0.04
TRAIL_GAP = 0.025
HOLD_LIMIT = 36
BRAKE_DRAWDOWN = 0.10
TREND_TRIGGER = 0.01
TREND_CUT = -0.005
TREND_GROSS = 0.90
CHECK_SPACING = 12
BUY_SLIP = 300
SELL_SLIP = 500
MIN_SPEND = 200_000_000


class QuietEmber:
    """Stateful decision maker fed one batch of bars at a time."""

    def __init__(self):
        self.history = {}
        self.day_highs = {}
        self.entry_age = {}
        self.best_price = {}
        self.sleeve_names = set()
        self.equity_peak = None
        self.standing_down = False
        self.sent_orders = 0
        self.insurance_used = 0

    def absorb(self, batch):
        for bar in batch["bars"]:
            name = bar["symbol"]
            self.history.setdefault(name, []).append(int(bar["c"]))
            self.day_highs.setdefault(name, []).append(int(bar["h"]))

    def basket_move(self, names, span):
        moves = []
        for name in names:
            series = self.history.get(name, [])
            if len(series) > span and series[-1 - span] > 0:
                moves.append(series[-1] / series[-1 - span] - 1.0)
        return sum(moves) / len(moves) if moves else 0.0

    def position_value(self, state, name):
        held = state.positions.get(name)
        return state.value(name, held.qty) if held else 0

    def exit_orders(self, state, names, age, basket12):
        orders = []
        leaving = set()
        for name in names:
            held = state.positions.get(name)
            if held is None or held.qty <= 0:
                continue
            close = state.close(name)
            if close is None:
                continue
            self.best_price[name] = max(self.best_price.get(name, close), close)
            gain = self.position_value(state, name) / held.cost - 1.0 if held.cost else 0.0
            age_held = age - self.entry_age.get(name, age)
            checkpoint = age >= CHECK_SPACING and age % CHECK_SPACING == 0
            should_leave = (
                self.standing_down
                or gain < -STOP_LOSS
                or (gain > TRAIL_ARM and close < self.best_price[name] * (1.0 - TRAIL_GAP))
                or (name in self.sleeve_names and checkpoint and basket12 < TREND_CUT)
                or (name not in self.sleeve_names and age_held >= HOLD_LIMIT)
            )
            if should_leave and age_held >= 2:
                orders.append({
                    "side": "sell",
                    "symbol": name,
                    "qty": held.qty,
                    "max_slippage_bps": SELL_SLIP,
                })
                leaving.add(name)
        return orders, leaving

    def reclaim_orders(self, state, names, age, leaving, committed):
        if age < 6:
            return []
        ranked = []
        for name in names:
            if name in state.positions or name in leaving:
                continue
            series = self.history.get(name, [])
            if len(series) < 7:
                continue
            peak = max(self.day_highs[name][-24:])
            depth = 1.0 - series[-1] / peak if peak else 0.0
            climb3 = series[-1] / series[-4] - 1.0
            last_move = series[-1] / series[-2] - 1.0
            if depth > DEPTH_TRIGGER and climb3 > RECLAIM_MIN and last_move > LAST_BAR_FLOOR:
                ranked.append((depth * (1.0 + min(climb3 * 8.0, 1.0)), name))
        ranked.sort(reverse=True)
        still_open = sum(1 for n in names if n in state.positions and n not in leaving)
        free_slots = SLOT_LIMIT - still_open
        orders = []
        spent = committed
        for _rank, name in ranked[:max(free_slots, 0)]:
            # Cap by cash actually held, not only marked equity.
            spend = int(min(SLOT_FRACTION * state.equity, state.cash - spent, state.cash))
            headroom = int(0.25 * state.equity) - self.position_value(state, name)
            spend = min(spend, max(headroom, 0))
            if spend > MIN_SPEND:
                orders.append({
                    "side": "buy",
                    "symbol": name,
                    "notional_quote_units": spend,
                    "max_slippage_bps": BUY_SLIP,
                })
                spent += spend
                self.entry_age[name] = age
                self.best_price.pop(name, None)
        return orders

    def sleeve_orders(self, state, names, age, basket12, leaving, committed):
        if age < CHECK_SPACING or age % CHECK_SPACING != 0:
            return []
        if basket12 <= TREND_TRIGGER or not state.equity:
            return []
        gross = sum(self.position_value(state, n) for n in names) / state.equity
        if gross >= TREND_GROSS:
            return []
        orders = []
        spent = committed
        target = TREND_GROSS / len(names)
        for name in names:
            if name in leaving or state.close(name) is None:
                continue
            current = self.position_value(state, name) / state.equity
            if target <= current + 0.03:
                continue
            spend = int((target - current) * state.equity)
            headroom = int(0.25 * state.equity) - self.position_value(state, name)
            spend = min(spend, max(headroom, 0), state.cash - spent)
            if spend > 0:
                orders.append({
                    "side": "buy",
                    "symbol": name,
                    "notional_quote_units": spend,
                    "max_slippage_bps": BUY_SLIP,
                })
                spent += spend
                self.sleeve_names.add(name)
                self.entry_age.setdefault(name, age)
        return orders

    def insurance_order(self, state, names, age, queued):
        if self.insurance_used >= 2 or age < 48 + 12 * self.insurance_used:
            return []
        if self.sent_orders + queued >= 10:
            return []
        self.insurance_used += 1
        for name in names:
            if name in state.positions or state.close(name) is None:
                continue
            ticket = int(0.02 * state.equity)
            if state.cash > ticket:
                self.entry_age[name] = age
                return [{
                    "side": "buy",
                    "symbol": name,
                    "notional_quote_units": ticket,
                    "max_slippage_bps": BUY_SLIP,
                }]
        return []

    def on_batch(self, state, batch):
        self.absorb(batch)
        if state.warming_up:
            return []
        names = [entry["symbol"] for entry in state.hello["symbols"]]
        age = state.seq - state.warmup_bars
        if state.equity <= 0:
            return []
        if self.equity_peak is None or state.equity > self.equity_peak:
            self.equity_peak = state.equity
        drawdown = 1.0 - state.equity / self.equity_peak if self.equity_peak else 0.0
        if drawdown > BRAKE_DRAWDOWN:
            self.standing_down = True
        elif self.standing_down and drawdown < BRAKE_DRAWDOWN * 0.35:
            self.standing_down = False
        basket12 = self.basket_move(names, 12)
        orders, leaving = self.exit_orders(state, names, age, basket12)
        if not self.standing_down:
            committed = sum(o.get("notional_quote_units", 0) for o in orders)
            fresh = self.reclaim_orders(state, names, age, leaving, committed)
            orders += fresh
            committed += sum(o.get("notional_quote_units", 0) for o in fresh)
            orders += self.sleeve_orders(state, names, age, basket12, leaving, committed)
            orders += self.insurance_order(state, names, age, len(orders))
        for order in orders:
            if order["side"] == "sell":
                self.sleeve_names.discard(order["symbol"])
                self.best_price.pop(order["symbol"], None)
        orders.sort(key=lambda item: 0 if item["side"] == "sell" else 1)
        orders = orders[:state.hello["caps"]["max_orders_per_bar"]]
        self.sent_orders += len(orders)
        return orders


BOT = QuietEmber()

if __name__ == "__main__":
    makefun_bars.run(BOT.on_batch)
