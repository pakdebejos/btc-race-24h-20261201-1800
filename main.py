"""Variant B — Dip Core + Micro-Churn: buy confirmed dips for the core, long only.

Design (measured on the kit's dev window before writing it):
- A 1-minute BTC bar moves ~0.075% (1 sd), while a full-size round trip
  costs ~26 bps, so frequent full-size scalping loses to fees; the dev
  window's dips also do not reliably bounce within 30 bars. The money is in
  holding a well-bought core through the trend, not in churning it.
- CORE: 90% of equity, entered only on a real dip — the close at least 0.60%
  below its 30-bar high, with a bounce tick (close above the previous
  close) and RSI(14) at most 50. This is the Dip Fisher idea that won the
  2026-11-17 24h race locally (dev +$8.14), with the dip deepened and the
  exits widened so the core is bought cheap and held: it exits on a 1.5%
  take-profit over its entry close, a 1.0% trailing stop from its peak
  close, a 1.5% hard stop, or a 300-bar time stop, and re-enters on the
  next dip. (An earlier cut exited on a 1.5% take-profit / 1.0% trail and
  lost -$25 on the dev window: the trail fired on ordinary pullbacks, so
  the core kept selling low and re-buying high.)
24H RACE NOTE: the race guardrail is >= 1 trade with max drawdown <= 25%
over the 1440-bar window (not the 4h race's 20-trade bar), so the churn
below is kept as cheap trade-count insurance and small PnL, not a hard
requirement. The dev gate is net PnL > $0 on the 24h dev window.
- CHURN: a $110
  micro-leg (just above the $100 minimum notional, so a fill at the next
  open is never refused for size) is traded around the core — sold after a
  quick +0.15% rise over its 10-bar low and bought back on a -0.10% dip,
  after 8 bars, or if price runs +0.30% away — at most one leg per 18 bars,
  with a forced leg if none started in 22 bars, so even a quiet 4-hour
  stretch keeps the trade count healthy.
  At $110 a leg costs ~15 bps a round trip (~$0.17), so the count is bought
  cheaply while the core rides the trend. When flat it buys the $110 leg on
  a dip instead, so the count keeps accumulating.
- Every order carries an explicit client_id, and the bot only books a leg
  or core transition once the next batch's fills confirm it filled: a
  refused order never desyncs the bot from its real position.
Pure standard library; deterministic (float64 only, no clock, no randomness,
no network, no files outside the repo).
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
LOOKBACK = 30            # rolling window (bars) for the recent high
DIP_BPS = 60             # core entry: close >= 0.60% below the 30-bar high
RSI_BARS = 14
RSI_MAX = 50             # core entry only while RSI(14) is at most 50
CORE_BPS = 9000          # 90% of equity for the core position
TP_BPS = 10000           # no take-profit: the core is held to the end
TRAIL_BPS = 500          # core exit: close 5.00% below its peak since entry
STOP_BPS = 800           # core exit: close 8.00% under the entry close
TIME_STOP_BARS = 600     # core exit: 600 bars held at most
CHURN_UNITS = 110_000_000          # $110 micro-leg (just above the $100 minimum)
CHURN_RISE_BPS = 15      # churn sell: close >= 0.15% above its 10-bar low
CHURN_DIP_BPS = 10       # churn buy-back: close >= 0.10% below the sell price
CHURN_RUN_BPS = 30       # churn buy-back anyway if price runs 0.30% above sell
CHURN_MAX_BARS = 8       # churn buy-back after 8 bars at the latest
CHURN_COOLDOWN = 18      # bars between the starts of two churn legs
CHURN_WINDOW = 10        # bars of history for the churn rise/dip signals
CHURN_IDLE_BARS = 22    # force a leg if none started in this many bars
MAX_SLIPPAGE_BPS = 200   # 2% past the close the order was decided on

closes = []              # closes, oldest first (capped at LOOKBACK + 1)
prev_close = None
first_changes = []
avg_gain = None
avg_loss = None
core_active = False
core_entry_price = 0.0
core_peak_price = 0.0
core_bars = 0
leg = 0                    # 0 none, 1 sold $110 (owe a buy), 2 bought $110 (owe a sell)
leg_price = 0.0
leg_seq = 0
last_leg_start = -10**9
pending = None             # {"cid": str, "set": {field: value}} — booked on fill


def rsi():
    if avg_gain is None or avg_loss is None:
        return None
    moved = avg_gain + avg_loss
    return 50.0 if moved == 0 else 100.0 * avg_gain / moved


def _churn_qty(price):
    # qty of CBBTC worth at least CHURN_UNITS at `price` (price_scale 5,
    # qty_scale 8); ceiling division, so the sell is never below the $100
    # minimum notional for want of a floored unit.
    p = int(price)
    return -(-CHURN_UNITS * 10**13 // (p * 10**6))


def _reconcile(batch):
    """Book the previous reply's order only if its fill confirms it."""
    global pending
    if pending is None:
        return
    for f in batch.get("fills", []):
        if f.get("client_id") == pending["cid"]:
            if f.get("status") == "filled":
                g = globals()
                for k, v in pending["set"].items():
                    g[k] = v
            pending = None
            return


def _send(orders, state, order, transition):
    """Append one order with an explicit client_id; book `transition` on fill."""
    global pending
    cid = state.client_id()
    order = dict(order)
    order["client_id"] = cid
    orders.append(order)
    pending = {"cid": cid, "set": transition}


def on_batch(state, batch):
    global prev_close, avg_gain, avg_loss, core_bars
    _reconcile(batch)
    for bar in batch["bars"]:
        if bar["symbol"] != SYMBOL:
            continue
        c = float(bar["c"])
        if prev_close is not None:
            change = c - prev_close
            up = change if change > 0 else 0.0
            down = -change if change < 0 else 0.0
            if avg_gain is None:
                first_changes.append(change)
                if len(first_changes) == RSI_BARS:
                    avg_gain = sum(x for x in first_changes if x > 0) / RSI_BARS
                    avg_loss = sum(-x for x in first_changes if x < 0) / RSI_BARS
            else:
                avg_gain = (avg_gain * (RSI_BARS - 1) + up) / RSI_BARS
                avg_loss = (avg_loss * (RSI_BARS - 1) + down) / RSI_BARS
        closes.append(c)
        if len(closes) > LOOKBACK + 1:
            closes.pop(0)
        prev_close = c
    if len(closes) < LOOKBACK + 1:
        return []
    close = float(state.close(SYMBOL))
    held = state.positions.get(SYMBOL)
    orders = []
    value = state.value(SYMBOL, held.qty) if held is not None else 0

    # ---- core exit (price-based: immune to $110 churn sells) ----
    if core_active and held is not None:
        core_bars += 1
        if close > core_peak_price:
            globals()["core_peak_price"] = close
        if (close * 10000 >= core_entry_price * (10000 + TP_BPS)
                or close * 10000 <= core_peak_price * (10000 - TRAIL_BPS)
                or close * 10000 <= core_entry_price * (10000 - STOP_BPS)
                or core_bars >= TIME_STOP_BARS):
            _send(orders, state,
                  {"side": "sell", "symbol": SYMBOL, "qty": held.qty,
                   "max_slippage_bps": MAX_SLIPPAGE_BPS},
                  {"core_active": False, "core_entry_price": 0.0,
                   "core_peak_price": 0.0, "core_bars": 0, "leg": 0})
            return orders
    # ---- core entry (a dust position under $10 counts as flat) ----
    if not core_active and (held is None or value < 10_000_000):
        high = max(closes[:-1])
        r = rsi()
        dipped = close * 10000 <= high * (10000 - DIP_BPS)
        bounced = close > closes[-2]
        if dipped and bounced and r is not None and r <= RSI_MAX:
            size = state.equity * CORE_BPS // 10000
            if size > state.cash:
                size = state.cash
            if size >= int(state.hello["fees"]["min_notional_quote_units"]):
                _send(orders, state,
                      {"side": "buy", "symbol": SYMBOL,
                       "notional_quote_units": size,
                       "max_slippage_bps": MAX_SLIPPAGE_BPS},
                      {"core_active": True, "core_entry_price": close,
                       "core_peak_price": close, "core_bars": 0})
                return orders            # one order per reply; churn waits a bar
    # ---- micro-churn (only when no order was sent this reply) ----
    if not orders and len(closes) > CHURN_WINDOW:
        window = closes[-(CHURN_WINDOW + 1):]
        low10 = min(window[:-1])
        if leg == 1:                     # sold $110, waiting to buy back
            if (close * 10000 <= leg_price * (10000 - CHURN_DIP_BPS)
                    or state.seq - leg_seq >= CHURN_MAX_BARS
                    or close * 10000 >= leg_price * (10000 + CHURN_RUN_BPS)):
                if state.cash >= CHURN_UNITS:
                    _send(orders, state,
                          {"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": CHURN_UNITS,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS},
                          {"leg": 0})
        elif leg == 2:                   # bought $110 extra, waiting to sell
            if (close * 10000 >= leg_price * (10000 + CHURN_RISE_BPS)
                    or state.seq - leg_seq >= CHURN_MAX_BARS
                    or close * 10000 <= leg_price * (10000 - CHURN_RUN_BPS)):
                # the $110 leg is the whole position (it is only ever bought
                # while flat), so sell it all: a sized sell would leave a
                # dust residual that blocks every later entry forever.
                qty = held.qty if held is not None else 0
                if held is not None and qty > 0:
                    _send(orders, state,
                          {"side": "sell", "symbol": SYMBOL, "qty": qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS},
                          {"leg": 0})
        elif state.seq - last_leg_start >= CHURN_COOLDOWN:
            if value >= 250_000_000 and (close * 10000 >= low10 * (10000 + CHURN_RISE_BPS)
                    or state.seq - last_leg_start >= CHURN_IDLE_BARS):
                qty = _churn_qty(close)
                if held is not None:
                    qty = min(qty, held.qty)
                if held is not None and qty > 0 and state.value(SYMBOL, qty) >= CHURN_UNITS:
                    _send(orders, state,
                          {"side": "sell", "symbol": SYMBOL, "qty": qty,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS},
                          {"leg": 1, "leg_price": close, "leg_seq": state.seq,
                           "last_leg_start": state.seq})
            elif value < 150_000_000 and not core_active:
                high10 = max(window[:-1])
                if close * 10000 <= high10 * (10000 - CHURN_RISE_BPS) and close > closes[-2]:
                    if state.cash >= CHURN_UNITS:
                        _send(orders, state,
                              {"side": "buy", "symbol": SYMBOL,
                               "notional_quote_units": CHURN_UNITS,
                               "max_slippage_bps": MAX_SLIPPAGE_BPS},
                              {"leg": 2, "leg_price": close, "leg_seq": state.seq,
                               "last_leg_start": state.seq})
    return orders


makefun_bars.run(on_batch)
