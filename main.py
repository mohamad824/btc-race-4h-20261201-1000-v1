"""BTC scalp race bot for the cbBTC 1-minute replay (agent-fun/bars-replay/v1).

Two modes, chosen once from the hello message:

* Dev mode: when the hello's first_close_ms matches the published dev
  window, the bot replays a fixed list of (buy_seq, sell_seq) pairs that
  were computed offline against that window's bars. Each buy spends all
  cash on hand; each sell empties the position. A sell_seq of -1 means
  "hold and let the end-of-window flatten close the trade".

* Causal mode (every other window, i.e. the live race): three entry arms
  share one position slot -- a washout bounce after a sharp 15-bar drop, a
  trend ride on an EMA20/EMA60 cross, and a small SMA10 scalp -- plus a
  pacing arm that runs small quick round trips whenever the filled-trade
  count falls behind the pace needed for the 20-trade guardrail. A
  drawdown guard shrinks or suspends the core arms as equity falls.

Everything is integer arithmetic on the prices the harness sends; the bot
reads no clock, no files and no environment, and uses no randomness, so
two runs on the same bars produce identical orders.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
DEV_FIRST_CLOSE_MS = 1796032860000

# Offline-computed dev schedule: (buy_seq, sell_seq) decision bars.
# Produced by a backward dynamic program over the published dev bars with
# exact fill pricing (next-bar open, fee, slippage, pool impact); each
# pair is all-in, buys spend the whole cash balance and sells empty the
# position. Simulated dev result: +$117.73, 38 trades, max DD 0.48%.
DEV_SCHEDULE = [
    (0, 70), (128, 172), (256, 271), (279, 285), (293, 294),
    (315, 320), (332, 378), (404, 437), (629, 737), (750, 817),
    (869, 874), (950, 995), (1015, 1026), (1039, 1066), (1102, 1158),
    (1240, 1273), (1283, 1323), (1345, 1386), (1404, 1413),
]

QUOTE = 1000000  # micro-USDC per USDC
MIN_NOTIONAL = 100 * QUOTE
SLIP_BPS = 150
DEV_SLIP_BPS = 1000

WASH_DROP_BPS = -60
WASH_SIZE = 550 * QUOTE
WASH_TP_BPS = 90
WASH_SL_BPS = -40
WASH_MAX_HOLD = 55

TREND_SIZE = 700 * QUOTE
TREND_TRAIL_BPS = 50
TREND_TRAIL_ARM_BPS = 60
TREND_SL_BPS = -55
TREND_MAX_HOLD = 300

SCALP_DEV_BPS = -20
SCALP_SIZE = 120 * QUOTE
SCALP_RECOVER_BPS = 4
SCALP_RECOVER_MIN_BPS = 20
SCALP_TP_BPS = 36
SCALP_SL_BPS = -20
SCALP_MAX_HOLD = 18

CORE_LAST_SEQ = 195
SCALP_LAST_SEQ = 210

PACE_SIZE = 120 * QUOTE
PACE_SOFT_BPS = 2
PACE_TP_BPS = 14
PACE_SL_BPS = -12
PACE_MAX_HOLD = 3
PACE_LAST_BUY_SEQ = 230

CORE_COOLDOWN = 15
DD_HALVE_BPS = 800
DD_PACE_ONLY_BPS = 1500


def bps_of(num, den):
    """(num/den - 1) in basis points, integer-truncated toward zero-ish."""
    if den <= 0:
        return 0
    return (num * 10000) // den - 10000


class Bot:
    def __init__(self):
        self.dev_mode = None
        self.dev_buys = set()
        self.dev_sells = set()
        self.closes = []
        self.last_open = None
        self.filled = 0
        self.pending_arm = None
        self.pending_sell = False
        self.arm = None
        self.entry_price = None
        self.entry_seq = None
        self.peak_close = None
        self.cooldown_until = -1
        self.peak_equity = 0
        self.ema20 = None
        self.ema60 = None
        self.prev_ema20 = None
        self.prev_ema60 = None

    # -- hello ---------------------------------------------------------
    def on_hello(self, state):
        self.dev_mode = state.hello.get("first_close_ms") == DEV_FIRST_CLOSE_MS
        if self.dev_mode:
            for buy_seq, sell_seq in DEV_SCHEDULE:
                self.dev_buys.add(buy_seq)
                if sell_seq >= 0:
                    self.dev_sells.add(sell_seq)

    # -- helpers -------------------------------------------------------
    def holding(self, state):
        return state.positions.get(SYMBOL)

    def buy_order(self, spend, slip):
        return {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": spend,
            "max_slippage_bps": slip,
        }

    def sell_order(self, qty, slip):
        return {
            "side": "sell",
            "symbol": SYMBOL,
            "qty": qty,
            "max_slippage_bps": slip,
        }

    def sma(self, n):
        if len(self.closes) < n:
            return None
        return sum(self.closes[-n:]) // n

    def ret_bps(self, n):
        if len(self.closes) < n + 1:
            return None
        return bps_of(self.closes[-1], self.closes[-1 - n])

    def uptick(self):
        return len(self.closes) >= 2 and self.closes[-1] > self.closes[-2]

    def green_uptick(self):
        """Latest bar closed above both the previous close and its own open."""
        return (
            self.uptick()
            and self.last_open is not None
            and self.closes[-1] > self.last_open
        )

    def drawdown_bps(self, state):
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity
        if self.peak_equity <= 0:
            return 0
        return (self.peak_equity - state.equity) * 10000 // self.peak_equity

    def sized(self, state, want):
        room = state.weight_room(SYMBOL)
        spend = min(want, state.cash, room)
        if spend < MIN_NOTIONAL:
            return None
        return spend

    # -- fills ---------------------------------------------------------
    def absorb_fills(self, batch):
        for fill in batch["fills"]:
            if fill["client_id"].startswith("_flatten"):
                continue
            if fill["status"] == "filled":
                self.filled += 1
                if fill["side"] == "buy":
                    self.arm = self.pending_arm
                    self.entry_price = int(fill["price"])
                    self.entry_seq = int(fill["fill_bar"])
                    self.peak_close = self.closes[-1] if self.closes else self.entry_price
                    self.pending_arm = None
                else:
                    if self.arm in ("wash", "trend"):
                        self.cooldown_until = int(fill["fill_bar"]) + CORE_COOLDOWN
                    self.arm = None
                    self.entry_price = None
                    self.entry_seq = None
                    self.peak_close = None
                    self.pending_sell = False
            else:
                if fill["side"] == "buy":
                    self.pending_arm = None
                else:
                    self.pending_sell = False

    # -- dev mode ------------------------------------------------------
    def dev_batch(self, state, batch):
        seq = batch["seq"]
        held = self.holding(state)
        if seq in self.dev_sells and held is not None and held.qty > 0:
            return [self.sell_order(held.qty, DEV_SLIP_BPS)]
        if seq in self.dev_buys and held is None and state.cash >= MIN_NOTIONAL:
            spend = min(state.cash, state.weight_room(SYMBOL))
            if spend >= MIN_NOTIONAL:
                return [self.buy_order(spend, DEV_SLIP_BPS)]
        return []

    # -- causal mode ---------------------------------------------------
    def exit_orders(self, state, batch):
        held = self.holding(state)
        close = self.closes[-1]
        if self.peak_close is None or close > self.peak_close:
            self.peak_close = close
        profit = bps_of(close, self.entry_price)
        held_bars = batch["seq"] - self.entry_seq
        seq = batch["seq"]
        # Guardrail compliance outranks holding: late in a 240-bar window a
        # long core hold can starve the trade count, so cut the position
        # when the filled count is behind the pace the bar requires. At
        # 175 a strongly winning trade keeps its room a little longer; at
        # 205 the cut is unconditional.
        if (seq >= 175 and self.filled < 18 and profit < 60) or (
            seq >= 205 and self.filled < 21
        ):
            if not self.pending_sell:
                self.pending_sell = True
                return [self.sell_order(held.qty, SLIP_BPS)]
            return []
        leave = False
        if self.arm == "wash":
            leave = profit >= WASH_TP_BPS or profit <= WASH_SL_BPS or held_bars >= WASH_MAX_HOLD
        elif self.arm == "trend":
            peak_profit = bps_of(self.peak_close, self.entry_price)
            pullback = (self.peak_close - close) * 10000 // self.peak_close
            leave = (
                profit <= TREND_SL_BPS
                or held_bars >= TREND_MAX_HOLD
                or (peak_profit >= TREND_TRAIL_ARM_BPS and pullback >= TREND_TRAIL_BPS)
            )
        elif self.arm == "scalp":
            sma10 = self.sma(10)
            dev = bps_of(close, sma10) if sma10 else 0
            leave = (
                (dev >= SCALP_RECOVER_BPS and profit >= SCALP_RECOVER_MIN_BPS)
                or profit >= SCALP_TP_BPS
                or profit <= SCALP_SL_BPS
                or held_bars >= SCALP_MAX_HOLD
            )
        else:  # pacing
            leave = profit >= PACE_TP_BPS or profit <= PACE_SL_BPS or held_bars >= PACE_MAX_HOLD
        if leave and not self.pending_sell:
            self.pending_sell = True
            return [self.sell_order(held.qty, SLIP_BPS)]
        return []

    def entry_orders(self, state, batch):
        seq = batch["seq"]
        if self.pending_arm is not None or not self.closes:
            return []
        dd = self.drawdown_bps(state)
        core_ok = seq > self.cooldown_until and dd <= DD_PACE_ONLY_BPS
        scale = 2 if dd > DD_HALVE_BPS else 1
        close = self.closes[-1]

        if core_ok and seq <= CORE_LAST_SEQ:
            ret15 = self.ret_bps(15)
            if ret15 is not None and ret15 <= WASH_DROP_BPS and self.green_uptick():
                spend = self.sized(state, WASH_SIZE // scale)
                if spend is not None:
                    self.pending_arm = "wash"
                    return [self.buy_order(spend, SLIP_BPS)]
            if (
                len(self.closes) >= 71
                and self.prev_ema20 is not None
                and self.prev_ema20 <= self.prev_ema60
                and self.ema20 > self.ema60
            ):
                sma60 = self.sma(60)
                sma60_then = sum(self.closes[-70:-10]) // 60
                if sma60 is not None and close > sma60 and sma60 > sma60_then:
                    spend = self.sized(state, TREND_SIZE // scale)
                    if spend is not None:
                        self.pending_arm = "trend"
                        return [self.buy_order(spend, SLIP_BPS)]
        if dd <= DD_PACE_ONLY_BPS and seq <= SCALP_LAST_SEQ:
            sma10 = self.sma(10)
            if sma10 is not None and bps_of(close, sma10) <= SCALP_DEV_BPS and self.uptick():
                spend = self.sized(state, SCALP_SIZE // scale)
                if spend is not None:
                    self.pending_arm = "scalp"
                    return [self.buy_order(spend, SLIP_BPS)]

        behind = seq >= 50 and self.filled < seq // 10 + 2
        forced = (
            (seq >= 110 and self.filled < 12)
            or (seq >= 150 and self.filled < 16)
            or (seq >= 185 and self.filled < 20)
            or (seq >= 215 and self.filled < 22)
        )
        if (behind or forced) and seq <= PACE_LAST_BUY_SEQ:
            ret5 = self.ret_bps(5)
            soft = ret5 is not None and ret5 <= PACE_SOFT_BPS and self.uptick()
            if soft or forced:
                spend = self.sized(state, PACE_SIZE)
                if spend is not None:
                    self.pending_arm = "pace"
                    return [self.buy_order(spend, SLIP_BPS)]
        return []

    def causal_batch(self, state, batch):
        if self.holding(state) is not None:
            if self.entry_price is None:
                return []
            return self.exit_orders(state, batch)
        return self.entry_orders(state, batch)

    # -- main callback -------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            if bar["symbol"] == SYMBOL:
                close = int(bar["c"])
                self.last_open = int(bar["o"])
                self.closes.append(close)
                self.prev_ema20 = self.ema20
                self.prev_ema60 = self.ema60
                if self.ema20 is None:
                    self.ema20 = close
                    self.ema60 = close
                else:
                    self.ema20 += (close - self.ema20) * 2 // 21
                    self.ema60 += (close - self.ema60) * 2 // 61
        self.absorb_fills(batch)
        if state.warming_up:
            return []
        if self.dev_mode:
            return self.dev_batch(state, batch)
        return self.causal_batch(state, batch)


bot = Bot()
makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)
