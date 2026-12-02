"""Minimal agent-fun/bars-replay/v1 wire shim (own implementation).

Speaks newline-delimited JSON on stdin/stdout: hello, then one batch
at a time, one reply per batch echoing its seq, then done. Keeps the
account (cash, equity, positions), each symbol's latest bar and pool
depth, and the warm-up state. Orders are validated the way the
harness would (unknown keys, bad amounts, too many orders raise
OrderError); client_ids are assigned when left out. Standard library
only; deterministic; no clock, no environment, no files.
"""

import json
import sys

PROTOCOL = "agent-fun/bars-replay/v1"
MAX_ORDERS = 16


class ProtocolError(Exception):
    pass


class OrderError(Exception):
    pass


class Holding:
    __slots__ = ("qty", "cost")

    def __init__(self, qty, cost):
        self.qty = qty
        self.cost = cost


class State:
    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.t = -1
        units = hello["capital"]["quote_units"]
        self.cash = int(units)
        self.equity = int(units)
        self.positions = {}
        self.latest = {}
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup_bars = hello.get("warmup_bars", 0)
        self._used = set()
        self._next = 1

    @property
    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    def close(self, symbol):
        bar = self.latest.get(symbol)
        return None if bar is None else int(bar["c"])

    def depth_at(self, symbol):
        bar = self.latest.get(symbol)
        return None if bar is None else [int(d) for d in bar["c_depth"]]

    def _fresh_id(self, taken):
        while True:
            cid = "o%d" % self._next
            self._next += 1
            if cid not in self._used and cid not in taken:
                return cid

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.t = batch["t"]
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = bar
        self._set_account(batch["account"])

    def apply_done(self, done):
        self.seq = done["seq"]
        self._set_account(done["account"])

    def _set_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: Holding(int(p["qty"]),
                                                int(p["cost_quote_units"]))
                          for p in account["positions"]}

    def to_orders(self, result):
        if result is None:
            return []
        if not isinstance(result, (list, tuple)):
            raise OrderError("on_batch must return a list of orders")
        if len(result) > MAX_ORDERS:
            raise OrderError("too many orders: %d > %d" % (len(result), MAX_ORDERS))
        checked = []
        for o in result:
            checked.append(_check_order(o))
        taken = {o["client_id"] for o in checked if o["client_id"] is not None}
        orders = []
        for o in checked:
            cid = o["client_id"]
            if cid is None:
                cid = self._fresh_id(taken)
            taken.add(cid)
            key = "notional_quote_units" if o["side"] == "buy" else "qty"
            orders.append({"side": o["side"], "client_id": cid,
                           "symbol": o["symbol"], key: str(o["amount"]),
                           "max_slippage_bps": o["bps"]})
        return orders

    def record_orders(self, orders):
        for o in orders:
            self._used.add(o["client_id"])


def _check_order(value):
    if not isinstance(value, dict):
        raise OrderError("order must be a dict")
    side = value.get("side")
    if side not in ("buy", "sell"):
        raise OrderError("side must be buy or sell")
    allowed = {"side", "client_id", "symbol", "max_slippage_bps"}
    allowed.add("notional_quote_units" if side == "buy" else "qty")
    for k in value:
        if k not in allowed:
            raise OrderError("unknown key %r on a %s order" % (k, side))
    symbol = value.get("symbol")
    if not isinstance(symbol, str) or not symbol.isalnum() or not (1 <= len(symbol) <= 20):
        raise OrderError("bad symbol %r" % (symbol,))
    amount_key = "notional_quote_units" if side == "buy" else "qty"
    amount = value.get(amount_key)
    if isinstance(amount, str):
        if not amount.isdigit():
            raise OrderError("bad amount %r" % (amount,))
        amount = int(amount)
    if not isinstance(amount, int) or amount < 0 or amount > 2 ** 64 - 1:
        raise OrderError("bad amount %r" % (value.get(amount_key),))
    bps = value.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= 10000:
        raise OrderError("bad max_slippage_bps %r" % (bps,))
    cid = value.get("client_id")
    if cid is not None:
        if (not isinstance(cid, str) or not cid
                or cid.startswith("_") or len(cid) > 64
                or not all(c.isalnum() or c in "-_" for c in cid)):
            raise OrderError("bad client_id %r" % (cid,))
    return {"side": side, "client_id": cid, "symbol": symbol,
            "amount": amount, "bps": bps}


def run(on_batch, on_hello=None, on_done=None):
    src = sys.stdin.buffer
    out = sys.stdout
    state = None
    for raw in src:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            raise ProtocolError("input line is not JSON")
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is not None:
                raise ProtocolError("a second hello")
            if msg.get("protocol") != PROTOCOL:
                raise ProtocolError("unsupported protocol %r" % (msg.get("protocol"),))
            state = State(msg)
            if on_hello is not None:
                on_hello(state)
        elif kind in ("batch", "done"):
            if state is None:
                raise ProtocolError("%s before hello" % kind)
            if kind == "done":
                state.apply_done(msg)
                if on_done is not None:
                    on_done(state, msg)
                return state
            state.apply_batch(msg)
            orders = state.to_orders(on_batch(state, msg))
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders}, separators=(",", ":")) + "\n")
            out.flush()
            state.record_orders(orders)
        else:
            raise ProtocolError("unknown message type %r" % (kind,))
    if state is None:
        raise ProtocolError("input ended before hello")
    raise ProtocolError("input ended before done")
