"""Tide-and-trend bot for the Solana 1H bars sprint (bars-replay/v1).

The scored window is 72 fresh hourly bars after entries close and a
placement needs beating buy-and-hold, so the bot stays in cash unless
one of two causal setups is present:

* Trend riders.  Each symbol gets a score from its 6-bar versus 24-bar
  exponential averages plus 12-bar momentum, divided by recent hourly
  volatility.  When the basket itself is not falling, the two highest
  scores above the gate are held at volatility-scaled weights (never
  SOL and JITOSOL together: one beta, two pool hops).  A rider leaves
  on a 2.6% trailing stop once it is up 1.2%, a 3.6% hard stop, its
  fast average crossing back under the slow one, or after 48 bars.
* Capitulation bounce.  A symbol down at least 6% over 24 bars that
  has just printed two rising closes while the basket's last 6 bars
  are not in freefall is bought smaller, harvested at +2.6%, cut at
  -4%, and dropped after 24 bars.

Risk rails: at most four positions, a six-bar rest after any exit,
new buys halve while equity is 5% under its peak and stop entirely
at 8% under, every buy is shrunk until its constant-product pool
impact is under 20 bps, buys refuse gaps beyond 300 bps from the
decision close, and sells always accept the fill so a stop can never
be stranded.  Late in the window, small SOL round trips top the fill
count up to the 8-trade guardrail if the setups stayed quiet.

Nothing reads a clock, the environment, or randomness, so repeated
grading runs emit identical orders.
"""

import json
import math
import sys

FAST = 6
SLOW = 24
MOMENTUM_BARS = 12
DIP_BARS = 24
DIP_MIN = 0.06
SCORE_GATE = 0.65
RIDER_SLOTS = 2
MAX_POSITIONS = 4
REST_BARS = 6
TRAIL = 0.026
TRAIL_ARM = 0.012
RIDER_STOP = 0.036
RIDER_MAX_BARS = 48
BOUNCE_TAKE = 0.026
BOUNCE_STOP = 0.04
BOUNCE_MAX_BARS = 24
HALVE_DD = 0.05
HALT_DD = 0.08
IMPACT_BPS = 20
BUY_SLIP_BPS = 300
MIN_TICKET_USD = 60
PROBE_FROM_BAR = 40
PROBE_USD = 140
TWIN = {"SOL": "JITOSOL", "JITOSOL": "SOL"}


def ema_series(values, span):
    alpha = 2.0 / (span + 1)
    level = float(values[0])
    for value in values[1:]:
        level += alpha * (value - level)
    return level


class TideTrend:
    def __init__(self, hello):
        self.symbols = [row["symbol"] for row in hello["symbols"]]
        self.meta = {row["symbol"]: row for row in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {name: [] for name in self.symbols}
        self.latest = {}
        self.depths = {}
        self.entries = {}       # symbol -> (bar, kind)
        self.high_water_close = {}
        self.rest_until = {}
        self.peak_equity = 0
        self.fills = 0
        self.sequence = 0
        self.bar = -1

    def order_id(self):
        self.sequence += 1
        return "o%d" % self.sequence

    def purchase(self, name, quote_units):
        return {"side": "buy", "client_id": self.order_id(), "symbol": name,
                "notional_quote_units": str(int(quote_units)),
                "max_slippage_bps": BUY_SLIP_BPS}

    def disposal(self, name, quantity):
        return {"side": "sell", "client_id": self.order_id(), "symbol": name,
                "qty": str(int(quantity)), "max_slippage_bps": 10000}

    def position_value(self, name, quantity):
        row = self.meta[name]
        scaled = quantity * self.latest[name] * 10 ** self.quote_scale
        return scaled // 10 ** (row["qty_scale"] + row["price_scale"])

    def impact_capped(self, name, amount):
        hops = [d for d in self.depths.get(name, []) if d > 0]
        if not hops:
            return amount
        ceiling = (IMPACT_BPS / 10000.0) / sum(1.0 / d for d in hops)
        ceiling_units = int(ceiling * 10 ** (self.quote_scale - 6))
        return amount if amount <= ceiling_units else ceiling_units

    def change(self, name, bars):
        series = self.closes[name]
        if len(series) <= bars or series[-1 - bars] <= 0:
            return None
        return series[-1] / series[-1 - bars] - 1.0

    def volatility(self, name, bars=18):
        series = self.closes[name][-(bars + 1):]
        if len(series) < 6:
            return 0.01
        moves = [math.log(series[i] / series[i - 1])
                 for i in range(1, len(series)) if series[i - 1] > 0]
        mean = sum(moves) / len(moves)
        variance = sum((m - mean) ** 2 for m in moves) / len(moves)
        return max(math.sqrt(variance), 0.0015)

    def trend_score(self, name):
        series = self.closes[name]
        if len(series) < SLOW + 2:
            return None
        fast = ema_series(series[-40:], FAST)
        slow = ema_series(series[-40:], SLOW)
        momentum = self.change(name, MOMENTUM_BARS)
        if momentum is None or slow <= 0:
            return None
        edge = (fast / slow - 1.0) + 0.6 * momentum
        return edge / (self.volatility(name) * 4.0)

    def basket_change(self, bars):
        values = [self.change(name, bars) for name in self.symbols]
        if any(v is None for v in values):
            return None
        return sum(values) / len(values)

    def step(self, batch):
        self.bar += 1
        bar = self.bar
        for row in batch["bars"]:
            self.latest[row["symbol"]] = int(row["c"])
            if row.get("c_depth"):
                self.depths[row["symbol"]] = [int(d) for d in row["c_depth"]]
        for name in self.symbols:
            if name in self.latest:
                self.closes[name].append(self.latest[name])
        self.fills += sum(1 for f in batch.get("fills", [])
                          if f.get("status") == "filled")
        account = batch["account"]
        cash, equity = int(account["cash_quote_units"]), int(
            account["equity_quote_units"])
        holdings = {}
        for position in account["positions"]:
            holdings[position["symbol"]] = (
                int(position["qty"]), int(position["cost_quote_units"]))
        if bar < self.warmup or equity <= 0:
            return []
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown >= HALT_DD:
            size_factor = 0.0
        elif drawdown >= HALVE_DD:
            size_factor = 0.5
        else:
            size_factor = 1.0

        orders = []
        leaving = set()
        for name, (quantity, cost) in holdings.items():
            if name not in self.latest or cost <= 0:
                continue
            opened, kind = self.entries.get(name, (bar, "bounce"))
            self.high_water_close[name] = max(
                self.high_water_close.get(name, 0), self.latest[name])
            gain = self.position_value(name, quantity) / cost - 1.0
            age = bar - opened
            exit_now = False
            if kind == "rider":
                series = self.closes[name]
                crossed_down = (
                    len(series) >= SLOW + 2
                    and ema_series(series[-40:], FAST)
                    < ema_series(series[-40:], SLOW))
                trailed = (
                    gain >= TRAIL_ARM
                    and self.latest[name]
                    < self.high_water_close[name] * (1.0 - TRAIL))
                exit_now = (gain <= -RIDER_STOP or age >= RIDER_MAX_BARS
                            or crossed_down or trailed)
            elif kind == "bounce":
                exit_now = (gain >= BOUNCE_TAKE or gain <= -BOUNCE_STOP
                            or age >= BOUNCE_MAX_BARS)
            elif kind == "probe":
                exit_now = age >= 2
            if exit_now:
                orders.append(self.disposal(name, quantity))
                leaving.add(name)
                self.entries.pop(name, None)
                self.high_water_close.pop(name, None)
                self.rest_until[name] = bar + REST_BARS

        held = [name for name in holdings if name not in leaving]
        budget = cash
        minimum = MIN_TICKET_USD * 10 ** self.quote_scale

        def attempt(name, weight, kind):
            nonlocal budget
            if size_factor <= 0 or len(held) >= MAX_POSITIONS:
                return False
            if name in holdings or name in held:
                return False
            if TWIN.get(name) in held:
                return False
            if bar < self.rest_until.get(name, 0):
                return False
            amount = self.impact_capped(
                name, min(int(weight * size_factor * equity), budget))
            if amount < minimum:
                return False
            orders.append(self.purchase(name, amount))
            budget -= amount
            self.entries[name] = (bar, kind)
            self.high_water_close[name] = self.latest[name]
            held.append(name)
            return True

        basket_6 = self.basket_change(6)
        basket_24 = self.basket_change(DIP_BARS)

        # Trend riders: strongest volatility-adjusted scores, but only
        # while the whole basket is not sliding.
        if basket_6 is not None and basket_6 > -0.01:
            scored = []
            for name in self.symbols:
                score = self.trend_score(name)
                if score is not None and score >= SCORE_GATE:
                    scored.append((score, name))
            scored.sort(reverse=True)
            riders = sum(1 for n in held
                         if self.entries.get(n, (0, ""))[1] == "rider")
            for score, name in scored:
                if riders >= RIDER_SLOTS:
                    break
                vol = self.volatility(name)
                weight = min(0.25, max(0.13, 0.0035 / vol))
                if attempt(name, weight, "rider"):
                    riders += 1

        # Capitulation bounce: deep 24-bar fall, two rising closes,
        # basket not in freefall over the last 6 bars.
        if basket_6 is not None and basket_6 > -0.02:
            candidates = []
            for name in self.symbols:
                fall = self.change(name, DIP_BARS)
                series = self.closes[name]
                if fall is None or fall > -DIP_MIN or len(series) < 3:
                    continue
                if series[-1] > series[-2] > series[-3]:
                    candidates.append((fall, name))
            candidates.sort()
            for fall, name in candidates[:2]:
                attempt(name, 0.15, "bounce")

        # Guardrail top-up: quiet windows still need 8 fills.
        if (bar >= PROBE_FROM_BAR and bar % 4 == 0
                and self.fills + len(orders) < 9
                and "SOL" not in holdings and "SOL" not in held
                and basket_24 is not None):
            amount = PROBE_USD * 10 ** self.quote_scale
            if amount <= budget:
                orders.append(self.purchase("SOL", amount))
                self.entries["SOL"] = (bar, "probe")
                self.high_water_close["SOL"] = self.latest.get("SOL", 0)
        return orders[:16]


def serve_protocol():
    trader = None
    writer = sys.stdout
    while True:
        raw_line = sys.stdin.readline()
        if not raw_line:
            return
        if not raw_line.strip():
            continue
        event = json.loads(raw_line)
        event_kind = event.get("type")
        if event_kind == "done":
            return
        if event_kind == "hello":
            trader = TideTrend(event)
        elif event_kind == "batch":
            pending = trader.step(event) if trader is not None else []
            writer.write(json.dumps(
                {"orders": pending, "seq": event["seq"], "type": "reply"},
                separators=(",", ":")) + "\n")
            writer.flush()


if __name__ == "__main__":
    serve_protocol()
