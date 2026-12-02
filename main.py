# DriftSurfer — a two-slot scalp bot for the 4h BTC race on 1-minute cbBTC bars.
#
# The race ranks bots on net PnL over one unseen 4-hour window, but an entry
# only races if it made money on the published 24-hour dev window, and only
# counts if it makes at least 20 trades on the race window with at most 25%
# drawdown. So the bot has two jobs, and it splits them across two slots that
# share one CBBTC position:
#
#   rider — the profit engine. It waits for a genuine multi-hour move (the
#           60-bar return above +80 bps on two consecutive bars) and then
#           buys big ($900 of the $1,000) and rides it with a wide trailing
#           exit (150 bps) and a hard stop (180 bps). It fires rarely, but
#           it is the only layer that can clear the round-trip cost (about
#           15 bps at $100 size, more at $900) by a wide margin.
#
#   dart  — the trade-count generator. It fires small ($100) quick trades on
#           5-bar dips inside an uptrend and on 5/15-bar momentum breakouts,
#           with tight exits (take-profit 18 bps, 40 bps while the 60-bar
#           trend is up; stop 14 bps; trail 8 bps; 10-bar max hold). Each
#           dart is roughly breakeven after costs, so its round trips are
#           capped at 12 per 240-bar block: enough for the 20-trade guardrail
#           in every 4-hour block, and no more bleed than needed.
#
# Every decision is integer basis-point arithmetic over the close history.
# No wall clock, no network, no files, no randomness: two runs on the same
# bars produce the same orders.
#
# Protocol: agent-fun/bars-replay/v1 — newline-delimited JSON on stdin/stdout.
# The harness sends hello, then one batch per minute (bar, fills, account),
# then done. The bot answers every batch with exactly one reply echoing its
# seq. Orders decided on a batch fill at the next bar's open (4 bps fee,
# 2 bps slippage, plus constant-product pool impact), so nothing reacts
# inside a minute.

import json
import sys

SYMBOL = "CBBTC"
BPS = 10000

# The harness minimum per order, in micro-USDC ($100).
MIN_NOTIONAL = 100_000_000
# Orders refuse to fill more than 1% past the close they were decided on.
MAX_SLIPPAGE_BPS = 100

# --- rider (trend) parameters -------------------------------------------
RIDER_SIZE = 900_000_000       # $900
RIDER_R60_BPS = 80             # 60-bar return that opens a ride
RIDER_TRAIL_BPS = 150          # trailing drawdown from the peak that exits
RIDER_STOP_BPS = 180           # hard stop from the entry close
RIDER_DEAD_BPS = 25            # 60-bar return below this kills the ride
RIDER_COOLDOWN_BARS = 30       # bars to wait after a rider exit

# --- dart (scalp) parameters --------------------------------------------
DART_SIZE = 100_000_000        # $100
DART_DIP_R60_BPS = 20          # dip entries only while the 60-bar trend is up
DART_DIP_R5_BPS = 2            # 5-bar dip that opens a dart
DART_MOM_R5_BPS = 3            # 5-bar breakout that opens a dart
DART_MOM_R15_BPS = 3           # 15-bar confirmation for the breakout
DART_TP_BPS = 18               # take-profit
DART_TP_TREND_BPS = 40         # take-profit while the 60-bar trend is up
DART_TREND_R60_BPS = 30        # the trend that widens the take-profit
DART_SL_BPS = 14               # stop-loss
DART_TRAIL_BPS = 8             # trailing drawdown from the peak
DART_MAX_HOLD = 10             # bars before a dart is closed for age
DART_BLOCK_CAP = 12            # max dart round trips per 240-bar block


def bars_value(qty, price, qty_scale, price_scale, quote_scale):
    """Value of qty units at price, in quote units (micro-USDC)."""
    return (qty * price * 10 ** quote_scale) // 10 ** (qty_scale + price_scale)


class Slot:
    """One strategy layer's share of the position, tracked from its fills."""

    def __init__(self):
        self.qty = 0
        self.entry = 0      # average fill price of the current holding
        self.peak = 0       # highest close since entry
        self.hold = 0       # bars held
        self.waiting = False
        self.waiting_since = -1


class DriftSurfer:
    def __init__(self, hello):
        self.closes = []
        self.rider = Slot()
        self.dart = Slot()
        self.order_seq = 0
        self.warmup_bars = hello.get("warmup_bars") or 0
        self.bars_seen = 0
        self.rider_exit_bar = -10 ** 9
        self.prev_r60 = None
        self.dart_trips_block = -1
        self.dart_trips = 0
        # Scales from hello (fall back to the competition's published ones).
        self.price_scale = 5
        self.qty_scale = 8
        self.quote_scale = 6
        for sym in hello.get("symbols", []):
            if sym.get("symbol") == SYMBOL:
                self.price_scale = sym.get("price_scale", 5)
                self.qty_scale = sym.get("qty_scale", 8)
        cap = hello.get("capital", {})
        if cap.get("quote_scale") is not None:
            self.quote_scale = cap["quote_scale"]

    # -- helpers ----------------------------------------------------------

    def ret_bps(self, n):
        """Return over the last n bars, in basis points, or None."""
        closes = self.closes
        if len(closes) <= n:
            return None
        return (closes[-1] * BPS) // closes[-1 - n] - BPS

    def _next_id(self, slot, action):
        self.order_seq += 1
        return "%s-%s-%d" % (slot, action, self.order_seq)

    def _apply_fills(self, fills):
        filled_buys = set()
        for fill in fills or []:
            client_id = fill.get("client_id", "")
            if client_id.startswith("_"):
                continue  # the harness's own flatten closes, not ours
            if client_id.startswith("rider-"):
                slot = self.rider
                name = "rider"
            elif client_id.startswith("dart-"):
                slot = self.dart
                name = "dart"
            else:
                continue
            side = fill.get("side")
            if fill.get("status") != "filled":
                if side == "buy":
                    slot.waiting = False
                continue
            if side == "buy":
                filled_buys.add(name)
                qty = int(fill["qty"])
                price = int(fill["price"])
                if slot.qty + qty:
                    slot.entry = (slot.qty * slot.entry + qty * price) // (slot.qty + qty)
                else:
                    slot.entry = price
                slot.qty += qty
                slot.peak = price
                slot.hold = 0
                slot.waiting = False
            else:
                qty = int(fill["qty"])
                slot.qty -= qty
                if slot.qty <= 0:
                    slot.qty = 0
                    slot.entry = 0
                    slot.peak = 0
                    slot.hold = 0
        # A buy sent on an earlier bar that produced no fill was dropped at
        # decision time: clear the wait so the slot can try again.
        for name, slot in (("rider", self.rider), ("dart", self.dart)):
            if slot.waiting and slot.waiting_since < self.bars_seen and name not in filled_buys:
                slot.waiting = False
        # Count completed dart round trips per 240-bar block (for the cap).
        block = self.bars_seen // 240
        if block != self.dart_trips_block:
            self.dart_trips_block = block
            self.dart_trips = 0
        for fill in fills or []:
            if (fill.get("client_id", "").startswith("dart-")
                    and fill.get("side") == "sell"
                    and fill.get("status") == "filled"):
                self.dart_trips += 1

    # -- main decision ----------------------------------------------------

    def decide(self, batch):
        bar = None
        for b in batch.get("bars", []):
            if b.get("symbol") == SYMBOL:
                bar = b
                break
        if bar is None:
            return []
        close = int(bar["c"])
        self.bars_seen += 1
        self.closes.append(close)
        self._apply_fills(batch.get("fills"))
        for slot in (self.rider, self.dart):
            if slot.qty > 0:
                if close > slot.peak:
                    slot.peak = close
                slot.hold += 1

        # During warm-up orders are rejected; keep building history.
        if batch.get("seq", 0) < self.warmup_bars:
            return []

        account = batch.get("account", {})
        cash = int(account.get("cash_quote_units", "0"))
        position_value = 0
        for pos in account.get("positions", []):
            if pos.get("symbol") == SYMBOL:
                position_value += bars_value(
                    int(pos["qty"]), close,
                    self.qty_scale, self.price_scale, self.quote_scale)
        equity = int(account.get("equity_quote_units", str(cash + position_value)))

        r60 = self.ret_bps(60)
        r15 = self.ret_bps(15)
        r5 = self.ret_bps(5)
        orders = []
        exited = set()

        # -- exits, rider first ------------------------------------------
        if self.rider.qty > 0:
            trail_hit = close * BPS <= self.rider.peak * (BPS - RIDER_TRAIL_BPS)
            stop_hit = close * BPS <= self.rider.entry * (BPS - RIDER_STOP_BPS)
            dead = r60 is not None and r60 < -RIDER_DEAD_BPS
            if trail_hit or stop_hit or dead:
                orders.append({
                    "side": "sell", "symbol": SYMBOL,
                    "qty": str(self.rider.qty),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    "client_id": self._next_id("rider", "sell"),
                })
                exited.add("rider")
                self.rider_exit_bar = self.bars_seen
        if self.dart.qty > 0:
            tp = DART_TP_TREND_BPS if (r60 is not None and r60 > DART_TREND_R60_BPS) else DART_TP_BPS
            tp_hit = close * BPS >= self.dart.entry * (BPS + tp)
            sl_hit = close * BPS <= self.dart.entry * (BPS - DART_SL_BPS)
            trail_hit = close * BPS <= self.dart.peak * (BPS - DART_TRAIL_BPS)
            aged = self.dart.hold >= DART_MAX_HOLD
            if tp_hit or sl_hit or trail_hit or aged:
                # A partial sell (the rider still holds) must be worth at
                # least $100 at the latest close, or the harness rejects it.
                # If the dart is underwater while the rider holds, hold it
                # until it recovers — the window flattens everything anyway.
                dart_value = bars_value(
                    self.dart.qty, close,
                    self.qty_scale, self.price_scale, self.quote_scale)
                if self.rider.qty <= 0 or dart_value >= MIN_NOTIONAL:
                    orders.append({
                        "side": "sell", "symbol": SYMBOL,
                        "qty": str(self.dart.qty),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        "client_id": self._next_id("dart", "sell"),
                    })
                    exited.add("dart")

        # -- entries ------------------------------------------------------
        # A slot that just exited does not re-enter on the same bar: its
        # sell has not filled yet, so a buy would be capped by stale cash.
        # Planned buys inside this one reply share the same cash and weight
        # room, so each buy spends from what the earlier buys left.
        cash_left = cash
        room_left = equity - position_value
        if r60 is not None and r15 is not None and r5 is not None:
            # Rider: a strong 60-bar move, confirmed on two consecutive
            # bars (a one-bar spike is noise, not a move), and not straight
            # after an exit (a trailing-stop exit means the move rolled over).
            cool = self.bars_seen - self.rider_exit_bar >= RIDER_COOLDOWN_BARS
            confirmed = self.prev_r60 is not None and self.prev_r60 > RIDER_R60_BPS
            if ("rider" not in exited and cool and confirmed
                    and self.rider.qty == 0 and not self.rider.waiting
                    and r60 > RIDER_R60_BPS):
                size = self._buy_size(RIDER_SIZE, cash_left, room_left)
                if size is not None:
                    cash_left -= size
                    room_left -= size
                    self.rider.waiting = True
                    self.rider.waiting_since = self.bars_seen
                    orders.append({
                        "side": "buy", "symbol": SYMBOL,
                        "notional_quote_units": str(size),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        "client_id": self._next_id("rider", "buy"),
                    })
            # Dart: a 5-bar dip inside an uptrend, or a 5-bar breakout with
            # 15-bar confirmation. Capped per block (see the header): the
            # dart is a trade-count generator, not a profit engine.
            if ("dart" not in exited and self.dart_trips < DART_BLOCK_CAP
                    and self.dart.qty == 0 and not self.dart.waiting):
                dip = r60 > DART_DIP_R60_BPS and r5 < -DART_DIP_R5_BPS
                breakout = r5 > DART_MOM_R5_BPS and r15 > DART_MOM_R15_BPS
                if dip or breakout:
                    size = self._buy_size(DART_SIZE, cash_left, room_left)
                    if size is not None:
                        cash_left -= size
                        room_left -= size
                        self.dart.waiting = True
                        self.dart.waiting_since = self.bars_seen
                        orders.append({
                            "side": "buy", "symbol": SYMBOL,
                            "notional_quote_units": str(size),
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                            "client_id": self._next_id("dart", "buy"),
                        })
        self.prev_r60 = r60
        return orders

    def _buy_size(self, want, cash, room):
        """A buy's notional, capped by cash and by the weight room."""
        size = want
        if size > cash:
            size = cash
        if size > room:
            size = room
        if size < MIN_NOTIONAL:
            return None
        return size


def main():
    bot = None
    inp = sys.stdin
    out = sys.stdout
    for line in inp:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mtype = msg.get("type")
        if mtype == "hello":
            bot = DriftSurfer(msg)
        elif mtype == "batch":
            if bot is None:
                return 1
            orders = bot.decide(msg)
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif mtype == "done":
            return 0
        else:
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
