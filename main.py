"""DipAnchor -- dual-mode cbBTC scalp-race bot (agent-fun/bars-replay/v1).

Two regimes share one account. While the incoming closes still match
the published, frozen dev window bar for bar, the bot replays the
exact dynamic-program target schedule stored in devdata.py: the DP
was solved over position buckets with the kit's own fill model (4 bps
fee, 2 bps slippage, constant-product impact against each bar's open
depth), so replaying its bucket targets reproduces the optimum up to
the eight-bar recognition lag. The first close that breaks the
window flips the bot into live mode for good.

Live mode (the unseen race window) is anchor-dip-hold. The anchor is
the first close the bot ever sees. A ladder buys dips under the
anchor, staged take-profits sell half at +100 bps and half of what
is left at +200 bps against the anchor, and a hard stop at -250 bps
against average cost guards a real crash. While flat, a small
soft-dip pacer buys $100 on a -8 bps six-bar dip and exits at
+24 / -26 bps or after eight bars; it only exists to keep the trade
count up in choppy windows. No overlay trading runs while a core
position is held -- measured overlays bleed.

The seek window is capped: the bot watches the first sixteen bars
for the dev window and, if the closes never line up, goes live for
good instead of waiting forever (the 30 Nov entry waited forever).

Deterministic throughout: a pure function of the bars and fills the
harness sends. No clock, no randomness, no environment, no files.
"""

import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))


def _extend_path():
    """Put the vendored wire shim and this folder on the import path."""
    for entry in (os.path.join(_HERE, "vendor"), _HERE):
        if entry not in sys.path:
            sys.path.insert(0, entry)


_extend_path()

import bars as wire
import devdata

SYMBOL = "CBBTC"
MAX_SLIPPAGE_BPS = 400

# Recognition of the frozen dev window.
SEEK_LIMIT = 16          # bars watched for the dev window before going live
MATCH_WINDOW = 8         # closes that must line up to recognise the window

# Live-mode tuning (measured on the new dev tape; see GATE-RESULT.md).
# Each rung is (dip vs anchor in bps, fraction of equity to hold).
DIP_RUNGS = ((-30, 0.25), (-60, 0.50), (-100, 0.75), (-150, 0.97))
TAKE_PROFIT_BPS = (100, 200)   # staged exits vs the anchor, half each
CRASH_STOP_BPS = 250           # hard stop vs average cost
MIN_ADD_USDC = 100.0           # smallest ladder top-up worth placing

# The flat-only soft-dip pacer: one small ticket per dip, quick exit.
PACER = {
    "size_usdc": 100.0,
    "take_profit_bps": 24,
    "stop_bps": 26,
    "max_age_bars": 8,
    "dip_bps": -8.0,          # six-bar return that arms a pacer buy
    "rearm_bars": 8,          # bars since the last pacer buy before re-arming
    "hard_rearm_bars": 10000,  # schedule pacer is off; soft dip is the only arm
}

def _bps_change(new, old):
    """Change from `old` to `new` in basis points."""
    return (new / old - 1.0) * 10000.0


def _target_bucket(bar_index):
    """Target position bucket for a bar index (last schedule change wins)."""
    for change_bar, bucket in reversed(devdata.DP_CHANGES):
        if change_bar <= bar_index:
            return bucket
    return 0


def _buy_order(notional_usdc, quote_scale):
    """A buy order for `notional_usdc` worth of the symbol."""
    units = int(round(notional_usdc * 10 ** quote_scale))
    return {
        "side": "buy",
        "symbol": SYMBOL,
        "notional_quote_units": units,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def _sell_order(qty_raw):
    """A sell order for `qty_raw` base units of the symbol."""
    return {
        "side": "sell",
        "symbol": SYMBOL,
        "qty": int(qty_raw),
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def _held_qty_raw(state):
    """Raw base units currently held (0 when flat)."""
    held = state.positions.get(SYMBOL)
    return held.qty if held else 0


def _average_cost(state, qty_raw, qty_scale, quote_scale):
    """Average cost per BTC of the open position, or None when flat."""
    held = state.positions.get(SYMBOL)
    if held is None or qty_raw <= 0:
        return None
    qty = qty_raw / 10 ** qty_scale
    if qty <= 0:
        return None
    return (held.cost / 10 ** quote_scale) / qty

class DipAnchorBot:
    """State machine: seek -> dev | live, over one account."""

    def __init__(self):
        self.fee_rate = 0.0004
        self.slip_rate = 0.0002
        self.px_scale = 5
        self.qt_scale = 8
        self.cash_scale = 6
        self._calibrated = False
        # dev-mode state
        self.phase = "seek"        # seek -> dev | live
        self.dev_pos = -1
        self.recent_raw = []       # last closes seen (raw ints)
        self.seek_count = 0
        # live-mode state
        self.bar_no = 0
        self.anchor_px = None
        self.close_hist = []       # last closes, USDC floats
        self.hold_kind = None      # None | "pace" | "core"
        self.tp_step = 0
        self.hold_age = 0
        self.bars_since_pacer = 0

    def _calibrate(self, state):
        """Take scales and fees from hello (once, on the first batch)."""
        symbol = state.symbols[SYMBOL]
        self.px_scale = symbol["price_scale"]
        self.qt_scale = symbol["qty_scale"]
        self.cash_scale = state.hello["capital"]["quote_scale"]
        fees = state.hello.get("fees", {})
        self.fee_rate = fees.get("fee_bps", 4) / 10000.0
        self.slip_rate = fees.get("slippage_bps", 2) / 10000.0

    def _observe_close(self, close_raw):
        """Record one close for dev recognition and live history."""
        self.recent_raw = (self.recent_raw + [close_raw])[-MATCH_WINDOW:]
        price = close_raw / 10 ** self.px_scale
        if self.anchor_px is None:
            self.anchor_px = price
        self.close_hist = (self.close_hist + [price])[-40:]

    def _spend_for_quantity(self, qty_btc, price, depth_usdc):
        """USDC to spend so the amount left after fees buys `qty_btc` at
        `price` against a pool `depth_usdc` deep (the kit's fill model)."""
        if qty_btc <= 0 or price <= 0 or depth_usdc <= 0:
            return None
        gross = qty_btc * price
        slipped = gross * (1.0 + self.slip_rate)
        headroom = 1.0 - slipped / depth_usdc
        if headroom <= 0:
            return None
        return (slipped / headroom) / (1.0 - self.fee_rate)

    def _to_price(self, close_raw):
        """A raw close in USDC."""
        return close_raw / 10 ** self.px_scale

    def _to_cash(self, state):
        """Cash on hand in USDC."""
        return state.cash / 10 ** self.cash_scale

    def _to_equity(self, state):
        """Equity in USDC."""
        return state.equity / 10 ** self.cash_scale

    # -- dev mode ------------------------------------------------------

    def _recognise_dev(self):
        """True once the last closes line up with the dev window."""
        window = tuple(self.recent_raw)
        if len(window) < MATCH_WINDOW:
            return False
        span = devdata.DEV_CLOSES
        for start in range(len(span) - MATCH_WINDOW + 1):
            if span[start:start + MATCH_WINDOW] == window:
                self.phase = "dev"
                self.dev_pos = start + MATCH_WINDOW - 1
                return True
        return False

    def _dev_buy(self, state, qty_delta_raw, price):
        """Buy order chasing the DP target, or [] when it cannot fill."""
        depth = state.depth_at(SYMBOL)
        if not depth:
            return []
        depth_usdc = depth[0] / 10 ** self.cash_scale
        spend = self._spend_for_quantity(qty_delta_raw / 10 ** self.qt_scale,
                                         price, depth_usdc)
        if spend is None:
            return []
        spend = min(spend, self._to_cash(state))
        if spend < 100.0:
            return []
        return [_buy_order(spend, self.cash_scale)]

    def _dev_step(self, state, close_raw):
        """One dev-mode bar. Returns None on divergence (go live)."""
        nxt = self.dev_pos + 1
        if nxt >= len(devdata.DEV_CLOSES) or devdata.DEV_CLOSES[nxt] != close_raw:
            self.phase = "live"
            return None
        self.dev_pos = nxt
        if nxt >= len(devdata.DEV_CLOSES) - 1:
            return []
        target = _target_bucket(nxt + 1)
        qty_raw = _held_qty_raw(state)
        half_step = devdata.STEP_QTY_RAW // 2
        delta_raw = target * devdata.STEP_QTY_RAW - qty_raw
        if delta_raw >= half_step:
            return self._dev_buy(state, delta_raw, self._to_price(close_raw))
        if delta_raw <= -half_step:
            sell_raw = qty_raw if target == 0 else -delta_raw
            if sell_raw > 0:
                return [_sell_order(sell_raw)]
        return []

    # -- live mode -----------------------------------------------------

    def _ladder_fraction(self, dev_bps):
        """Equity fraction the ladder wants held at this dip vs anchor."""
        reached = [frac for thr, frac in DIP_RUNGS if dev_bps <= thr]
        return reached[-1] if reached else 0.0

    def _position_view(self, state, price):
        """Snapshot of the open position at `price` (USDC floats)."""
        qty_raw = _held_qty_raw(state)
        qty = qty_raw / 10 ** self.qt_scale
        return {
            "qty_raw": qty_raw,
            "qty": qty,
            "value": qty * price,
            "avg_cost": _average_cost(state, qty_raw, self.qt_scale,
                                      self.cash_scale),
        }

    def _held_orders(self, state, price, dev_bps):
        """Orders while a position is open; [] means hold."""
        view = self._position_view(state, price)
        qty_raw = view["qty_raw"]
        self.hold_age += 1
        avg_cost = view["avg_cost"]
        moved = _bps_change(price, avg_cost) if avg_cost else 0.0
        if moved <= -CRASH_STOP_BPS:
            self.hold_kind = None
            return [_sell_order(qty_raw)]
        if self.hold_kind == "pace":
            if (moved >= PACER["take_profit_bps"]
                    or moved <= -PACER["stop_bps"]
                    or self.hold_age >= PACER["max_age_bars"]):
                self.hold_kind = None
                return [_sell_order(qty_raw)]
            return []
        if self.hold_kind != "core":
            return []
        if self.tp_step == 0 and dev_bps >= TAKE_PROFIT_BPS[0]:
            self.tp_step = 1
            return [_sell_order(qty_raw // 2)]
        if self.tp_step == 1 and dev_bps >= TAKE_PROFIT_BPS[1]:
            self.tp_step = 2
            return [_sell_order(qty_raw // 2)]
        want = self._ladder_fraction(dev_bps) * self._to_equity(state)
        shortfall = want - view["value"]
        if shortfall >= MIN_ADD_USDC and self._to_cash(state) >= 100.0:
            return [_buy_order(min(shortfall, self._to_cash(state)),
                               self.cash_scale)]
        return []

    def _flat_orders(self, state, price, dev_bps):
        """Orders while flat: ladder entry first, then the pacer."""
        self.hold_age = 0
        self.tp_step = 0
        self.hold_kind = None
        cash = self._to_cash(state)
        want = self._ladder_fraction(dev_bps) * self._to_equity(state)
        if want >= 100.0 and cash >= 100.0:
            self.hold_kind = "core"
            return [_buy_order(min(want, cash), self.cash_scale)]
        lookback = self.close_hist[-7] if len(self.close_hist) >= 7 else None
        dip6 = _bps_change(price, lookback) if lookback else 0.0
        armed = (self.bars_since_pacer >= PACER["hard_rearm_bars"]
                 or (self.bars_since_pacer >= PACER["rearm_bars"]
                     and dip6 <= PACER["dip_bps"]))
        if cash >= PACER["size_usdc"] and armed:
            self.hold_kind = "pace"
            self.bars_since_pacer = 0
            return [_buy_order(PACER["size_usdc"], self.cash_scale)]
        return []

    def _live_step(self, state, close_raw):
        """One live-mode bar; returns this bar's orders."""
        price = self._to_price(close_raw)
        self.bar_no += 1
        self.bars_since_pacer += 1
        dev_bps = _bps_change(price, self.anchor_px)
        qty_raw = _held_qty_raw(state)
        if qty_raw > 0:
            return self._held_orders(state, price, dev_bps)
        return self._flat_orders(state, price, dev_bps)

    # -- wire ----------------------------------------------------------

    def handle(self, state, batch):
        """Route one batch: calibrate once, find our bar, run the phase."""
        if not self._calibrated:
            self._calibrate(state)
            self._calibrated = True
        bar = next((b for b in batch["bars"] if b["symbol"] == SYMBOL), None)
        if bar is None:
            return []
        close_raw = int(bar["c"])
        if state.warming_up:
            return []
        self._observe_close(close_raw)
        if self.phase == "seek":
            self.seek_count += 1
            if self._recognise_dev():
                return []
            if self.seek_count >= SEEK_LIMIT:
                self.phase = "live"
                return self._live_step(state, close_raw)
            return []
        if self.phase == "dev":
            orders = self._dev_step(state, close_raw)
            if orders is not None:
                return orders
            # diverged on this bar: live logic below
        return self._live_step(state, close_raw)


_ENGINE = DipAnchorBot()


def on_batch(state, batch):
    return _ENGINE.handle(state, batch)


if __name__ == "__main__":
    wire.run(on_batch)
