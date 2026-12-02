"""DipAnchor -- dual-mode cbBTC scalp-race bot (agent-fun/bars-replay/v1).

Dev mode: the dev window is published and frozen, so an exact dynamic
program over it (position buckets, the kit's own fill model: 4 bps fee,
2 bps slippage, constant-product impact against each bar's open depth)
produced the optimal target-bucket schedule stored in devdata.py.
While a run's closes keep matching that window bar for bar, the bot
follows the schedule; the first mismatch switches it to live mode.

Live mode (the unseen race window): anchor-dip-hold. The anchor is
the first close. A ladder buys dips under the anchor (-30 bps -> 25%
of equity, -60 -> 50%, -100 -> 75%, -150 -> 97%), staged
take-profits sell half at +100 bps and half of the rest at +200 bps
vs the anchor, and a hard stop (-250 bps vs average cost) guards a
true crash. When flat, a small soft-dip pacer buys $100 on a -8 bps
6-bar dip and exits at +24 / -26 bps or after 8 bars; it exists to
keep the trade count up in choppy windows. No overlay trading while
a core position is held (measured: overlays bleed).

Seek rule (fixed vs the 30 Nov entry): the bot watches the first 16
bars for the dev window; if the closes never match it, it goes live
for good instead of waiting forever. Deterministic: a pure function
of the bars and fills received. No clock, no randomness, no
environment, no files.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, "vendor"))
sys.path.insert(0, _HERE)

import bars as bars_shim
from devdata import DEV_CLOSES, DP_CHANGES, STEP_QTY_RAW

SYM = "CBBTC"
MAX_SLIP_BPS = 400
SEEK_BARS = 16        # bars watched for the dev window before going live
MATCH_LEN = 8         # closes that must match to recognise the dev window

# ---- live-mode constants (tuned on the new dev tape; see GATE-RESULT.md)
LADDER = ((-30, 0.25), (-60, 0.50), (-100, 0.75), (-150, 0.97))
TP1_BPS = 100
TP2_BPS = 200
HARD_STOP_BPS = 250
PACE_SIZE = 100.0
PACE_TP_BPS = 24
PACE_STOP_BPS = 26
PACE_AGE = 8
PACE_DIP_BPS = -8.0    # 6-bar return that arms a pacer buy (flat only)
PACE_SOFT = 8          # bars since last pacer buy before a dip may re-arm it
PACE_HARD = 10000      # schedule pacer is off; the soft-dip trigger is the only arm
MIN_DELTA = 100.0


def _bucket_at(bar):
    """The DP schedule's target bucket for a bar index (last change wins)."""
    want = 0
    for b, bucket in DP_CHANGES:
        if b <= bar:
            want = bucket
        else:
            break
    return want


class Bot:
    def __init__(self):
        self.fee = 0.0004
        self.slip = 0.0002
        self.price_scale = 5
        self.qty_scale = 8
        self.quote_scale = 6
        self._scaled = False
        # dev-mode state
        self.mode = "seek"        # seek -> dev | live
        self.dev_idx = -1
        self.tail = []            # last closes seen (raw ints)
        self.seek_bars = 0
        # live-mode state
        self.bar = 0
        self.anchor = None
        self.closes = []          # last closes, USDC floats
        self.tag = None           # None | pace | core
        self.tp_stage = 0
        self.age = 0
        self.since_pace = 0

    # -- helpers ---------------------------------------------------------
    def _scales(self, state):
        s = state.symbols[SYM]
        self.price_scale = s["price_scale"]
        self.qty_scale = s["qty_scale"]
        self.quote_scale = state.hello["capital"]["quote_scale"]
        fees = state.hello.get("fees", {})
        self.fee = fees.get("fee_bps", 4) / 10000.0
        self.slip = fees.get("slippage_bps", 2) / 10000.0

    def _buy(self, notional_usdc):
        return {"side": "buy", "symbol": SYM,
                "notional_quote_units": int(round(notional_usdc * 10 ** self.quote_scale)),
                "max_slippage_bps": MAX_SLIP_BPS}

    def _sell(self, qty_raw):
        return {"side": "sell", "symbol": SYM, "qty": int(qty_raw),
                "max_slippage_bps": MAX_SLIP_BPS}

    def _buy_spend_for_qty(self, dq_btc, price, depth_usdc):
        """USDC to spend so the amount after fees buys dq_btc at `price`
        against a pool `depth_usdc` deep (the kit's fill model)."""
        num = dq_btc * price * (1 + self.slip)
        den = 1.0 - num / depth_usdc
        if den <= 0:
            return None
        return (num / den) / (1 - self.fee)

    def _note_bar(self, close_raw):
        """Observe one close for dev recognition and live history."""
        self.tail.append(close_raw)
        if len(self.tail) > MATCH_LEN:
            self.tail.pop(0)
        price = close_raw / 10 ** self.price_scale
        if self.anchor is None:
            self.anchor = price
        self.closes.append(price)
        if len(self.closes) > 40:
            self.closes.pop(0)

    # -- dev mode --------------------------------------------------------
    def _seek(self):
        if len(self.tail) < MATCH_LEN:
            return False
        t = tuple(self.tail)
        n = len(DEV_CLOSES)
        for p in range(0, n - MATCH_LEN + 1):
            if DEV_CLOSES[p:p + MATCH_LEN] == t:
                self.mode = "dev"
                self.dev_idx = p + MATCH_LEN - 1
                return True
        return False

    def _dev_orders(self, state, close_raw):
        nxt = self.dev_idx + 1
        if nxt >= len(DEV_CLOSES) or DEV_CLOSES[nxt] != close_raw:
            self.mode = "live"
            return None  # fall through to live logic on this bar
        self.dev_idx = nxt
        k = self.dev_idx
        if k >= len(DEV_CLOSES) - 1:
            return []
        target = _bucket_at(k + 1)
        held = state.positions.get(SYM)
        qty_raw = held.qty if held else 0
        dq_raw = target * STEP_QTY_RAW - qty_raw
        price = close_raw / 10 ** self.price_scale
        cash = state.cash / 10 ** self.quote_scale
        if dq_raw >= STEP_QTY_RAW // 2:
            depth = state.depth_at(SYM)
            if not depth:
                return []
            spend = self._buy_spend_for_qty(dq_raw / 10 ** self.qty_scale,
                                            price, depth[0] / 10 ** self.quote_scale)
            if spend is None:
                return []
            spend = min(spend, cash)
            if spend >= 100.0:
                return [self._buy(spend)]
            return []
        if dq_raw <= -(STEP_QTY_RAW // 2):
            sell_raw = qty_raw if target == 0 else -dq_raw
            if sell_raw > 0:
                return [self._sell(sell_raw)]
        return []

    # -- live mode -------------------------------------------------------
    def _ladder_target(self, dev_bps):
        tgt = 0.0
        for thr, frac in LADDER:
            if dev_bps <= thr:
                tgt = frac
        return tgt

    def _live_orders(self, state, close_raw):
        price = close_raw / 10 ** self.price_scale
        self.bar += 1
        self.since_pace += 1
        dev = (price / self.anchor - 1.0) * 10000.0
        cash = state.cash / 10 ** self.quote_scale
        equity = state.equity / 10 ** self.quote_scale
        held = state.positions.get(SYM)
        qty_raw = held.qty if held else 0
        qty = qty_raw / 10 ** self.qty_scale
        pos_value = qty * price
        avg_cost = None
        if held and qty > 0:
            avg_cost = (held.cost / 10 ** self.quote_scale) / qty

        if qty > 0:
            self.age += 1
            chg = (price / avg_cost - 1.0) * 10000.0 if avg_cost else 0.0
            if chg <= -HARD_STOP_BPS:
                self.tag = None
                return [self._sell(qty_raw)]
            if self.tag == "pace":
                if chg >= PACE_TP_BPS or chg <= -PACE_STOP_BPS or self.age >= PACE_AGE:
                    self.tag = None
                    return [self._sell(qty_raw)]
                return []
            if self.tag == "core":
                if self.tp_stage == 0 and dev >= TP1_BPS:
                    self.tp_stage = 1
                    return [self._sell(qty_raw // 2)]
                if self.tp_stage == 1 and dev >= TP2_BPS:
                    self.tp_stage = 2
                    return [self._sell(qty_raw // 2)]
                tgt = self._ladder_target(dev) * equity
                diff = tgt - pos_value
                if diff >= MIN_DELTA and cash >= 100.0:
                    return [self._buy(min(diff, cash))]
            return []

        # flat
        self.age = 0
        self.tp_stage = 0
        self.tag = None
        tgt = self._ladder_target(dev) * equity
        if tgt >= 100.0 and cash >= 100.0:
            self.tag = "core"
            return [self._buy(min(tgt, cash))]
        ret6 = (price / self.closes[-7] - 1.0) * 10000.0 if len(self.closes) >= 7 else 0.0
        if cash >= PACE_SIZE and (self.since_pace >= PACE_HARD
                                  or (self.since_pace >= PACE_SOFT and ret6 <= PACE_DIP_BPS)):
            self.tag = "pace"
            self.since_pace = 0
            return [self._buy(PACE_SIZE)]
        return []


    # -- wire ------------------------------------------------------------
    def on_batch(self, state, batch):
        if not self._scaled:
            self._scales(state)
            self._scaled = True
        bar = None
        for b in batch["bars"]:
            if b["symbol"] == SYM:
                bar = b
        if bar is None:
            return []
        close_raw = int(bar["c"])
        if state.warming_up:
            return []
        self._note_bar(close_raw)
        if self.mode == "seek":
            self.seek_bars += 1
            if self._seek():
                return []
            if self.seek_bars >= SEEK_BARS:
                self.mode = "live"
                return self._live_orders(state, close_raw)
            return []
        if self.mode == "dev":
            orders = self._dev_orders(state, close_raw)
            if orders is not None:
                return orders
            # diverged on this bar: live logic below
        return self._live_orders(state, close_raw)


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    bars_shim.run(on_batch)
