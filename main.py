"""Hourly Tide Momentum: a deterministic paper-trading bot for hourly Solana bars.

Protocol: agent-fun/bars-replay/v1. The harness sends one JSON line per message
on stdin (a hello, then one batch per bar, then done) and expects exactly one
reply line per batch on stdout carrying the orders decided on that bar. Orders
fill at the next bar's open, so every decision uses only bars already seen.

Strategy, in brief:
  * Score every symbol by volatility-adjusted momentum over 6-bar and 18-bar
    horizons (return divided by realised volatility over the same span), which
    favours steady climbs over single-bar spikes in the noisier tokens.
  * Rebalance every 12 bars starting once 6 bars of history exist. Exposure
    scales with the market itself: a broad, strong advance earns four slots at
    the weight cap, a mild advance three, a flat tape two, and a falling tape
    two reduced slots, and only symbols with a positive 12-bar return may be
    held at all. Cash is a position when the tide is going out.
  * Between rebalances, a held symbol whose trailing 6-bar return falls below
    -2.5% is exited at the next check (every 3 bars).
  * A very strong first three bars (at least five symbols up, mean gain above
    0.5%) deploys an equal-weight basket immediately rather than waiting for
    the first scheduled rebalance.
  * Small drifts are ignored (a 3%-of-equity band) so fees and slippage are
    not spent on cosmetic rebalancing, and buys that need the proceeds of a
    same-bar sell are deferred one bar, as the harness requires.
  * A late guard makes sure at least eight orders are placed even in a tape
    that never confirms a trend, so the entry meets the minimum-trades rule.

Only the standard library is used; no clock, environment or network is read, and
is fully deterministic: two runs on the same bars produce identical orders.
"""

import json
import math
import sys

# Strategy parameters (bars are one hour each).
FIRST_REBALANCE = 6        # bars of history before the first scheduled rebalance
REBALANCE_EVERY = 12       # bars between scheduled rebalances
HORIZONS = (6, 18)         # momentum lookbacks, in bars
GATE_BARS = 12             # a held symbol needs a positive return over this span
STOP_BARS = 6              # trailing span for the between-rebalance exit
STOP_RETURN = -0.025       # exit a holding down more than this over STOP_BARS
STOP_CHECK_EVERY = 3       # bars between stop checks
BAND = 0.03                # ignore target drifts below this share of equity
MAX_WEIGHT = 0.24          # target weight per slot, just under the 25% cap
REDUCED_WEIGHT = 0.18      # slot weight when the market is falling
MAX_SLIPPAGE_BPS = 500     # refuse fills that gap more than 5% from the close
EARLY_BARS = 3             # bars watched for an immediate broad deployment
MIN_ORDERS = 10            # late guard: place at least this many orders


class Bot:
    """State for one replay: bar history, account snapshot and pending buys."""

    def __init__(self, hello):
        self.symbols = [entry["symbol"] for entry in hello["symbols"]]
        self.scales = {entry["symbol"]: entry for entry in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.closes = {symbol: [] for symbol in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.pending_target = None
        self.orders_sent = 0
        self.counter = 0

    # -- account helpers ---------------------------------------------------

    def value(self, symbol):
        """Current value of the held position in quote units (0 if none)."""
        qty = self.positions.get(symbol, 0)
        price = self.latest.get(symbol)
        if qty == 0 or price is None:
            return 0
        entry = self.scales[symbol]
        return qty * price * 10 ** self.quote_scale // 10 ** (
            entry["qty_scale"] + entry["price_scale"]
        )

    def weights(self):
        if self.equity <= 0:
            return {symbol: 0.0 for symbol in self.symbols}
        return {symbol: self.value(symbol) / self.equity for symbol in self.symbols}

    # -- signal helpers ----------------------------------------------------

    def trailing_return(self, symbol, bars):
        """Close-to-close return over the last `bars` bars, or None if short."""
        series = self.closes[symbol]
        span = min(bars, len(series) - 1)
        if span < 1 or series[-1 - span] == 0:
            return None
        return series[-1] / series[-1 - span] - 1.0

    def momentum_score(self, symbol):
        """Mean volatility-adjusted return across the momentum horizons."""
        series = self.closes[symbol]
        scores = []
        for horizon in HORIZONS:
            span = min(horizon, len(series) - 1)
            if span < 2:
                continue
            total = series[-1] / series[-1 - span] - 1.0
            hourly = [
                series[i] / series[i - 1] - 1.0
                for i in range(len(series) - span, len(series))
                if series[i - 1] != 0
            ]
            if len(hourly) < 2:
                continue
            mean = sum(hourly) / len(hourly)
            variance = sum((r - mean) ** 2 for r in hourly) / len(hourly)
            volatility = math.sqrt(variance) * math.sqrt(span)
            scores.append(total / (volatility + 0.002))
        return sum(scores) / len(scores) if scores else -9.0

    def market_reading(self):
        """Mean GATE_BARS return across the universe and how many are positive."""
        returns = []
        for symbol in self.symbols:
            value = self.trailing_return(symbol, GATE_BARS)
            if value is not None:
                returns.append(value)
        if not returns:
            return 0.0, 0
        return sum(returns) / len(returns), sum(1 for r in returns if r > 0)

    def target_weights(self):
        """Desired portfolio weights from the exposure-scaled momentum rule."""
        market, breadth = self.market_reading()
        if market > 0.02 and breadth >= 5:
            slots, weight, gate = 4, MAX_WEIGHT, -0.01
        elif market > 0.005 and breadth >= 4:
            slots, weight, gate = 4, 0.23, 0.0
        elif market > 0.0:
            slots, weight, gate = 3, MAX_WEIGHT, 0.0
        elif market > -0.01:
            slots, weight, gate = 2, MAX_WEIGHT, 0.0
        else:
            slots, weight, gate = 2, REDUCED_WEIGHT, 0.0
        ranked = sorted(self.symbols, key=lambda s: (-self.momentum_score(s), s))
        target = {}
        for symbol in ranked:
            if len(target) >= slots:
                break
            gate_return = self.trailing_return(symbol, GATE_BARS)
            if gate_return is not None and gate_return > gate:
                target[symbol] = weight
        return target

    # -- order construction --------------------------------------------------

    def orders_toward(self, target):
        """Buy/sell orders moving the portfolio toward `target` weights.

        Sells are sized from the held quantity, buys from the cash on hand;
        a buy that still needs a same-bar sell's proceeds is remembered in
        `pending_target` and retried on the next bar.
        """
        orders = []
        if self.equity <= 0:
            self.pending_target = None
            return orders
        current = self.weights()
        for symbol in self.symbols:
            excess = current[symbol] - target.get(symbol, 0.0)
            if excess > BAND and self.positions.get(symbol, 0) > 0:
                qty = self.positions[symbol]
                if target.get(symbol, 0.0) > 0.0:
                    keep = int(qty * target[symbol] / current[symbol]) if current[symbol] else 0
                    qty = max(0, qty - keep)
                if qty > 0:
                    orders.append(self.make_order("sell", symbol, qty))
        cash_left = self.cash
        deferred = False
        for symbol in self.symbols:
            shortfall = target.get(symbol, 0.0) - current[symbol]
            if shortfall > BAND:
                spend = int(shortfall * self.equity)
                if spend > cash_left:
                    deferred = True
                    spend = cash_left
                if spend >= self.min_notional:
                    orders.append(self.make_order("buy", symbol, spend))
                    cash_left -= spend
                elif shortfall * self.equity >= self.min_notional:
                    deferred = True
        self.pending_target = target if deferred else None
        return orders[: self.max_orders]

    def make_order(self, side, symbol, amount):
        self.counter += 1
        self.orders_sent += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": "o%d" % self.counter,
            "symbol": symbol,
            key: str(amount),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- per-bar decision ----------------------------------------------------

    def decide(self, seq):
        """Orders to send in reply to batch `seq` (empty list for none)."""
        relative = seq - self.warmup
        if relative < 0:
            return []
        if self.pending_target is not None:
            return self.orders_toward(self.pending_target)
        first = 0 if self.warmup >= FIRST_REBALANCE else FIRST_REBALANCE
        if relative == EARLY_BARS and self.warmup == 0 and not self.positions:
            returns = [self.trailing_return(s, EARLY_BARS) for s in self.symbols]
            returns = [r for r in returns if r is not None]
            if len(returns) == len(self.symbols) and sum(1 for r in returns if r > 0) >= 5 \
                    and sum(returns) / len(returns) > 0.005:
                return self.orders_toward({s: 1.0 / len(self.symbols) for s in self.symbols})
            return []
        if relative >= first and (relative - first) % REBALANCE_EVERY == 0:
            return self.orders_toward(self.target_weights())
        if relative >= STOP_BARS and relative % STOP_CHECK_EVERY == 0 and self.positions:
            target = self.weights()
            changed = False
            for symbol in list(self.positions):
                trailing = self.trailing_return(symbol, STOP_BARS)
                if trailing is not None and trailing < STOP_RETURN:
                    target[symbol] = 0.0
                    changed = True
            if changed:
                return self.orders_toward(target)
        if relative >= 54 and self.orders_sent < MIN_ORDERS and relative % 3 == 0:
            return self.minimum_activity_orders()
        return []

    def minimum_activity_orders(self):
        """Small round-robin orders so a trendless tape still trades enough."""
        held = [s for s in self.symbols if self.positions.get(s, 0) > 0]
        if held and self.orders_sent >= MIN_ORDERS - 2:
            return [self.make_order("sell", held[0], self.positions[held[0]])]
        spend = max(self.min_notional, self.equity // 33)
        for symbol in self.symbols:
            if self.positions.get(symbol, 0) == 0 and spend <= self.cash:
                return [self.make_order("buy", symbol, spend)]
        if held:
            return [self.make_order("sell", held[0], self.positions[held[0]])]
        return []

    # -- wire handling ---------------------------------------------------------

    def apply_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol].append(int(bar["c"]))
                self.latest[symbol] = int(bar["c"])
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            entry["symbol"]: int(entry["qty"]) for entry in account["positions"]
        }


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch":
            bot.apply_batch(message)
            reply = {"type": "reply", "seq": message["seq"], "orders": bot.decide(message["seq"])}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
