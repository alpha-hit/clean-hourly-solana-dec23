#!/usr/bin/env python3
"""Harbourlight: a conviction-scaled hourly Solana paper-trading bot.

Protocol (bars-replay/v1, template solana-bars-1h): NDJSON on stdin and
stdout. The harness sends one ``hello`` naming the symbols, then a
``batch`` of hourly bars at a time; the bot answers each batch with one
``reply`` holding its ``orders``, until ``done``. Paper money only: no
network, no wallet, no real trades. Python standard library only, fully
deterministic (sorted iteration, no clock, no randomness).

Three original concepts were drafted for this forward hourly window,
ranked by net PnL with a buy-and-hold gate, one-bar fill lag and a fee
plus slippage on every side:

1. Donchian breakout pyramid (add a tranche on every new 24h high).
   Rejected: in a 72-bar window a breakout entry pays the top tick plus
   lag, and false breaks in hourly crypto chop the book to pieces.
2. Fixed-band mean-reversion grid (buy every -2% step, sell every +2%).
   Rejected: it averages into a genuine crash, has no trend participation
   to clear a buy-and-hold gate in a grind upward, and churns fees.
3. Harbourlight (chosen): exposure is a continuous conviction dial, not
   an in/out switch. Each name earns a target weight from a trend-quality
   score -- Kaufman efficiency ratio over 18 bars, EMA slope, distance
   from its recent high, and a pullback bonus for dipping toward the
   fast EMA while staying above the slow one -- scaled down by its own
   realised volatility. SOL is the harbour anchor (up to half the book);
   satellites must additionally beat SOL over 12 bars to earn a seat.
   The book rebalances toward targets every second bar only when the
   gap is worth the fees, trims in partial tranches as conviction fades,
   and checks hard risk exits every single bar.

Risk controls: at most four names, SOL capped at 50% of equity and any
satellite at 18%, total exposure capped at 95%, -5% hard cut per seat,
partial harvest after +6%, trailing exit after a banked gain, stale-seat
time stop, per-name cooldown after exits, a two-stage drawdown brake
(halve targets at -10% from peak equity, flatten and pause at -14%),
no new seats in the final bars, and order size capped by quoted depth.
Only closes already seen are used: no lookahead anywhere.
"""
import json
import math
import sys

MAX_NAMES = 4
SOL_CAP = 0.50
SAT_CAP = 0.18
TOTAL_CAP = 0.95
MAX_ORDERS = 10
SLIPPAGE_BPS = 100
MIN_NOTIONAL = 1_000_000       # 1 USDC in quote units (scale 6)
REBALANCE_EVERY = 2            # bars between conviction rebalances
GAP_BAND = 0.06               # weight gap worth paying fees for
HARD_CUT = -0.05
HARVEST_AT = 0.06              # bank a third of a seat here
HARVEST_FRAC = 1.0 / 3.0
TRAIL_ARM = 0.04
TRAIL_GAP = 0.028
TIME_STOP = 36                 # bars before a flat seat is freed
COOLDOWN = 5
CUT_COOLDOWN = 9
BRAKE_SOFT = 0.10
BRAKE_HARD = 0.14
STABLE_HINTS = ("USD", "DAI", "EUR")


def ret(closes, span):
    if len(closes) < 2:
        return 0.0
    base = closes[-1 - span] if len(closes) > span else closes[0]
    return closes[-1] / base - 1.0 if base > 0 else 0.0


def ema(closes, span):
    if not closes:
        return 0.0
    k = 2.0 / (span + 1.0)
    acc = closes[0]
    for v in closes[1:]:
        acc = v * k + acc * (1.0 - k)
    return acc


def efficiency(closes, span=18):
    """Kaufman efficiency ratio: net move / total path, signed by drift."""
    window = closes[-(span + 1):]
    if len(window) < 6:
        return 0.0
    path = sum(abs(b - a) for a, b in zip(window, window[1:]))
    if path <= 0:
        return 0.0
    return (window[-1] - window[0]) / path


def hourly_vol(closes, span=24):
    recent = closes[-(span + 1):]
    if len(recent) < 4:
        return 0.012
    rets = [math.log(b / a) for a, b in zip(recent, recent[1:])
            if a > 0 and b > 0]
    if len(rets) < 3:
        return 0.012
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(0.003, math.sqrt(var))


def off_high(closes, span=36):
    window = closes[-span:]
    if not window or max(window) <= 0:
        return 0.0
    return 1.0 - closes[-1] / max(window)


class Harbourlight:
    def __init__(self):
        self.symbols = []
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.closes = {}
        self.depth = {}
        self.counter = 0
        self.orders_sent = 0
        self.peak_equity = None
        self.brake_until = -1
        self.seat_since = {}
        self.seat_entry = {}
        self.seat_peak = {}
        self.harvested = {}
        self.cool_until = {}

    def next_id(self, seq):
        self.counter += 1
        return "h%d-%d" % (seq, self.counter)

    def tradable(self):
        return [s for s in self.symbols
                if not any(h in s.upper() for h in STABLE_HINTS)]

    def held_value(self, pos):
        sym = pos["symbol"]
        hist = self.closes.get(sym) or []
        if not hist or hist[-1] <= 0:
            return float(pos.get("cost_quote_units", 0))
        qty = int(pos["qty"]) / (10 ** self.qty_scale.get(sym, 0))
        price = hist[-1] / (10 ** self.price_scale.get(sym, 0))
        return qty * price * (10 ** self.quote_scale)

    def conviction(self, sym):
        """Target weight for one name, 0 when it earns no seat."""
        closes = self.closes.get(sym, [])
        if len(closes) < 8:
            return 0.0
        eff = efficiency(closes)                 # -1..1 trend quality
        fast, slow = ema(closes, 6), ema(closes, 24)
        slope = fast / slow - 1.0 if slow > 0 else 0.0
        r12 = ret(closes, 12)
        dip = off_high(closes)
        # Core score: clean drift and a rising fast EMA pay; being far
        # below the recent high only pays if the drift has turned up
        # (reclaim), never as a falling-knife average-down.
        score = 1.6 * eff + 6.0 * slope + 1.2 * r12
        if dip > 0.06 and eff > 0.05 and closes[-1] > closes[-2]:
            score += min(0.25, 2.0 * (dip - 0.06))   # washout reclaim
        # Pullback bonus: near the fast EMA, still above the slow one,
        # is the cheapest honest entry in an uptrend.
        if slow > 0 and closes[-1] > slow and fast > 0:
            near_fast = abs(closes[-1] / fast - 1.0)
            if near_fast < 0.008 and slope > 0:
                score += 0.08
        if score <= 0.10:
            return 0.0
        cap = SOL_CAP if sym == "SOL" else SAT_CAP
        vol_scale = min(1.2, max(0.5, 0.011 / hourly_vol(closes)))
        weight = cap * min(1.0, score) * vol_scale
        return min(cap, weight)

    def targets(self, seq):
        """Desired weight per symbol this bar."""
        sol_r12 = ret(self.closes.get("SOL", []), 12)
        scored = []
        for sym in self.tradable():
            if seq <= self.cool_until.get(sym, -1):
                continue
            w = self.conviction(sym)
            if w <= 0:
                continue
            # Satellites must outrun the anchor; otherwise SOL alone
            # carries the same beta with less fee drag.
            if sym != "SOL" and "SOL" in self.symbols:
                if ret(self.closes.get(sym, []), 12) < sol_r12 - 0.01:
                    continue
            scored.append((-w, sym, w))
        scored.sort()
        # SOL keeps its seat if it earned one; fill the rest by weight.
        picks = [(s, w) for _n, s, w in scored[:MAX_NAMES]]
        total = sum(w for _s, w in picks)
        if total > TOTAL_CAP:
            picks = [(s, w * TOTAL_CAP / total) for s, w in picks]
        return dict(picks)

    def starter(self):
        """First-bar exposure before any lookback exists: anchor-heavy,
        small satellite probes, replaced by conviction targets as soon
        as eight bars of history exist. Cash for the first day of a
        short window forfeits the buy-and-hold race outright."""
        names = self.tradable()
        picks = {}
        if "SOL" in names:
            picks["SOL"] = 0.42
        for sym in sorted(names):
            if sym not in picks and len(picks) < MAX_NAMES:
                picks[sym] = 0.12
        if "SOL" not in names and picks:
            picks = {s: 0.22 for s in picks}
        return picks

    def decide(self, batch):
        seq = int(batch.get("seq", 0))
        account = batch.get("account", {})
        equity = float(account.get("equity_quote_units", 0))
        cash = float(account.get("cash_quote_units", 0))
        positions = {p["symbol"]: p for p in account.get("positions", [])}
        if equity <= 0:
            return []
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        orders = []

        def sell(sym, fraction=1.0):
            pos = positions.get(sym)
            if not pos:
                return
            qty = int(int(pos["qty"]) * fraction)
            if qty <= 0:
                return
            orders.append({"side": "sell", "client_id": self.next_id(seq),
                           "symbol": sym, "qty": str(qty),
                           "max_slippage_bps": SLIPPAGE_BPS})
            # Keep the local book honest so a second sell this bar
            # (risk exit + rebalance trim) cannot oversell the seat.
            pos["qty"] = str(int(pos["qty"]) - qty)
            if fraction >= 1.0:
                positions.pop(sym, None)
                for store in (self.seat_since, self.seat_entry,
                              self.seat_peak, self.harvested):
                    store.pop(sym, None)
                self.cool_until[sym] = seq + COOLDOWN

        if drawdown >= BRAKE_HARD and positions:
            for sym in sorted(list(positions)):
                sell(sym)
                self.cool_until[sym] = seq + CUT_COOLDOWN
            self.brake_until = seq + CUT_COOLDOWN
            self.peak_equity = equity
            self.orders_sent += len(orders)
            return orders[:MAX_ORDERS]
        if seq <= self.brake_until:
            return []

        # Risk exits every bar, independent of the rebalance cadence.
        for sym in sorted(list(positions)):
            closes = self.closes.get(sym) or []
            if not closes:
                continue
            last = closes[-1]
            self.seat_peak[sym] = max(self.seat_peak.get(sym, last), last)
            entry = self.seat_entry.get(sym)
            if entry is None:
                if self.held_value(positions[sym]) < 0.02 * equity:
                    continue
                self.seat_since[sym] = seq
                self.seat_entry[sym] = last
                continue
            gain = last / entry - 1.0 if entry > 0 else 0.0
            held = seq - self.seat_since.get(sym, seq)
            peak = self.seat_peak[sym]
            if gain <= HARD_CUT:
                sell(sym)
                self.cool_until[sym] = seq + CUT_COOLDOWN
            elif held < 2:
                continue
            elif gain >= HARVEST_AT and not self.harvested.get(sym):
                sell(sym, HARVEST_FRAC)     # bank a third, ride the rest
                self.harvested[sym] = True
            elif peak > entry * (1.0 + TRAIL_ARM) \
                    and last < peak * (1.0 - TRAIL_GAP):
                sell(sym)
            elif held >= TIME_STOP and gain < 0.008:
                sell(sym)
            elif len(closes) >= 12 and efficiency(closes) < -0.25 \
                    and gain < 0.01:
                sell(sym)                   # drift turned cleanly down

        # Conviction rebalance every second bar; no fresh seats near
        # the end of a 72-bar window (fees with no time to earn back).
        if seq < 66 and (seq % REBALANCE_EVERY == 0 or seq < 2
                         or not positions):
            want = self.targets(seq)
            if not want and not positions and seq < 8:
                want = self.starter()
            if drawdown >= BRAKE_SOFT:
                want = {s: w * 0.5 for s, w in want.items()}
            # Fade out names that lost their seat (partial if the loss
            # is small is handled by the gap band below via want=0).
            spent = 0.0
            universe = sorted(set(want) | set(positions),
                              key=lambda s: (-want.get(s, 0.0), s))
            for sym in universe:
                if len(orders) >= MAX_ORDERS:
                    break
                pos = positions.get(sym)
                current = self.held_value(pos) / equity if pos else 0.0
                goal = want.get(sym, 0.0)
                gap = goal - current
                if pos and gap < -GAP_BAND:
                    sell(sym, fraction=min(1.0, -gap / current)
                         if current > 0 else 1.0)
                    if goal <= 0:
                        self.cool_until[sym] = seq + COOLDOWN
                    continue
                if gap <= GAP_BAND and pos:
                    continue
                if gap <= 0:
                    continue
                if sym not in positions and len(positions) >= MAX_NAMES:
                    continue
                notional = gap * equity
                if notional < 0.025 * equity:
                    continue
                depth = self.depth.get(sym)
                if depth:
                    notional = min(notional, 0.03 * depth)
                notional = min(notional, max(0.0, cash - spent) * 0.995)
                if notional < MIN_NOTIONAL:
                    continue
                spent += notional
                if sym not in positions:
                    closes = self.closes.get(sym) or [0.0]
                    self.seat_since[sym] = seq
                    self.seat_entry[sym] = closes[-1]
                    self.seat_peak[sym] = closes[-1]
                    self.harvested[sym] = False
                orders.append({"side": "buy",
                               "client_id": self.next_id(seq),
                               "symbol": sym,
                               "notional_quote_units": str(int(notional)),
                               "max_slippage_bps": SLIPPAGE_BPS})
        self.orders_sent += len(orders)
        return orders[:MAX_ORDERS]

    def handle(self, msg):
        kind = msg.get("type")
        if kind == "hello":
            self.quote_scale = int(msg.get("capital", {}).get("quote_scale", 6))
            for entry in msg.get("symbols", []):
                sym = entry["symbol"]
                if sym not in self.symbols:
                    self.symbols.append(sym)
                self.price_scale[sym] = int(entry.get("price_scale", 0))
                self.qty_scale[sym] = int(entry.get("qty_scale", 0))
                self.closes.setdefault(sym, [])
            return None
        if kind == "batch":
            for bar in msg.get("bars", []):
                sym = bar["symbol"]
                if sym not in self.closes:
                    self.closes[sym] = []
                    self.symbols.append(sym)
                self.closes[sym].append(float(int(bar["c"])))
                depths = bar.get("c_depth") or []
                if depths:
                    self.depth[sym] = float(int(depths[0]))
            return {"type": "reply", "seq": int(msg.get("seq", 0)),
                    "orders": self.decide(msg)}
        return None


def main():
    bot = Harbourlight()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = bot.handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        if msg.get("type") == "done":
            break


if __name__ == "__main__":
    main()
