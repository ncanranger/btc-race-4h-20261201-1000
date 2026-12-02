"""Minimal agent-fun/bars-replay/v1 wire shim (own implementation).

Speaks newline-delimited JSON on stdin/stdout: hello, then one batch
at a time, one reply per batch echoing its seq, then done. It keeps
the account (cash, equity, positions), each symbol's latest bar and
pool depth, and the warm-up state. Orders are checked the way the
harness would check them (unknown keys, bad amounts, too many orders
raise OrderError); client_ids are filled in when the bot leaves them
out. Standard library only; deterministic; no clock, no environment,
no files.
"""

import json
import sys

PROTOCOL_ID = "agent-fun/bars-replay/v1"
MAX_ORDERS_PER_REPLY = 16
MAX_AMOUNT = 2 ** 64 - 1


class ProtocolError(Exception):
    pass


class OrderError(Exception):
    pass


class Position:
    """One open holding: base units and their cost in quote units."""

    __slots__ = ("qty", "cost")

    def __init__(self, qty, cost):
        self.qty = qty
        self.cost = cost

class Session:
    """The account and market view the bot sees, updated per message."""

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
        self._used_ids = set()
        self._next_id = 1

    @property
    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    def _bar_for(self, symbol):
        return self.latest.get(symbol)

    def close(self, symbol):
        bar = self._bar_for(symbol)
        if bar is None:
            return None
        return int(bar["c"])

    def depth_at(self, symbol):
        bar = self._bar_for(symbol)
        if bar is None:
            return None
        return [int(d) for d in bar["c_depth"]]

    def _new_client_id(self, taken):
        while True:
            cid = "o%d" % self._next_id
            self._next_id += 1
            if cid not in self._used_ids and cid not in taken:
                return cid

    def ingest_batch(self, batch):
        self.seq = batch["seq"]
        self.t = batch["t"]
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = bar
        self._sync_account(batch["account"])

    def ingest_done(self, done):
        self.seq = done["seq"]
        self._sync_account(done["account"])

    def _sync_account(self, account):
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: Position(int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }

    def checked_orders(self, result):
        """Validate the bot's reply and fill in missing client_ids."""
        if result is None:
            return []
        if not isinstance(result, (list, tuple)):
            raise OrderError("on_batch must return a list of orders")
        if len(result) > MAX_ORDERS_PER_REPLY:
            raise OrderError("too many orders: %d > %d"
                             % (len(result), MAX_ORDERS_PER_REPLY))
        checked = [_validate_order(o) for o in result]
        taken = {o["client_id"] for o in checked
                 if o["client_id"] is not None}
        orders = []
        for o in checked:
            cid = o["client_id"]
            if cid is None:
                cid = self._new_client_id(taken)
            taken.add(cid)
            key = "notional_quote_units" if o["side"] == "buy" else "qty"
            orders.append({
                "side": o["side"],
                "client_id": cid,
                "symbol": o["symbol"],
                key: str(o["amount"]),
                "max_slippage_bps": o["bps"],
            })
        return orders

    def remember_orders(self, orders):
        for o in orders:
            self._used_ids.add(o["client_id"])


def _validate_symbol(symbol):
    """A symbol is 1-20 alphanumeric characters, or the order is bad."""
    if not isinstance(symbol, str) or not symbol.isalnum():
        raise OrderError("bad symbol %r" % (symbol,))
    if not 1 <= len(symbol) <= 20:
        raise OrderError("bad symbol %r" % (symbol,))
    return symbol


def _validate_client_id(cid):
    """A client_id is empty (assigned later) or a short safe token."""
    if cid is None:
        return None
    ok = (isinstance(cid, str) and cid and not cid.startswith("_")
          and len(cid) <= 64
          and all(c.isalnum() or c in "-_" for c in cid))
    if not ok:
        raise OrderError("bad client_id %r" % (cid,))
    return cid

def _validate_order(value):
    """Check one order dict and normalise it, or raise OrderError."""
    if not isinstance(value, dict):
        raise OrderError("order must be a dict")
    side = value.get("side")
    if side not in ("buy", "sell"):
        raise OrderError("side must be buy or sell")
    amount_key = "notional_quote_units" if side == "buy" else "qty"
    allowed = {"side", "client_id", "symbol", "max_slippage_bps", amount_key}
    for k in value:
        if k not in allowed:
            raise OrderError("unknown key %r on a %s order" % (k, side))
    symbol = _validate_symbol(value.get("symbol"))
    amount = value.get(amount_key)
    if isinstance(amount, str):
        if not amount.isdigit():
            raise OrderError("bad amount %r" % (amount,))
        amount = int(amount)
    if not isinstance(amount, int) or amount < 0 or amount > MAX_AMOUNT:
        raise OrderError("bad amount %r" % (value.get(amount_key),))
    bps = value.get("max_slippage_bps")
    if type(bps) is not int or not 0 <= bps <= 10000:
        raise OrderError("bad max_slippage_bps %r" % (bps,))
    cid = _validate_client_id(value.get("client_id"))
    return {"side": side, "client_id": cid, "symbol": symbol,
            "amount": amount, "bps": bps}


def _read_message(raw):
    """Decode one input line; blank lines are skipped (None)."""
    line = raw.decode("utf-8").strip()
    if not line:
        return None
    try:
        return json.loads(line)
    except ValueError:
        raise ProtocolError("input line is not JSON")


def _dispatch(session, msg, on_batch, on_hello, on_done):
    """Handle one message; returns the (possibly new) session."""
    kind = msg.get("type") if isinstance(msg, dict) else None
    if kind == "hello":
        if session is not None:
            raise ProtocolError("a second hello")
        if msg.get("protocol") != PROTOCOL_ID:
            raise ProtocolError("unsupported protocol %r" % (msg.get("protocol"),))
        session = Session(msg)
        if on_hello is not None:
            on_hello(session)
        return session
    if kind in ("batch", "done"):
        if session is None:
            raise ProtocolError("%s before hello" % kind)
        if kind == "done":
            session.ingest_done(msg)
            if on_done is not None:
                on_done(session, msg)
            return session
        session.ingest_batch(msg)
        orders = session.checked_orders(on_batch(session, msg))
        sys.stdout.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                     "orders": orders},
                                    separators=(",", ":")) + "\n")
        sys.stdout.flush()
        session.remember_orders(orders)
        return session
    raise ProtocolError("unknown message type %r" % (kind,))


def run(on_batch, on_hello=None, on_done=None):
    session = None
    finished = False
    for raw in sys.stdin.buffer:
        msg = _read_message(raw)
        if msg is None:
            continue
        kind = msg.get("type") if isinstance(msg, dict) else None
        session = _dispatch(session, msg, on_batch, on_hello, on_done)
        if kind == "done":
            finished = True
            return session
    if session is None:
        raise ProtocolError("input ended before hello")
    if not finished:
        raise ProtocolError("input ended before done")
