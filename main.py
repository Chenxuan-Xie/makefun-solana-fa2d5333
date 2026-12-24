#!/usr/bin/env python3
"""Hourly Solana paper bot: EMA thrust / breakout momentum.

Protocol: agent-fun/bars-replay/v1. Reads hello/batch/done JSON lines on
stdin, answers every batch with one reply line echoing its seq, carrying
orders (buy by notional, sell by qty). Orders fill at the next bar's open,
so the bot tracks pending orders and never double-buys before a fill lands.
Long only, deterministic, no network, no lookahead: every signal uses bars
already received.
"""
import json
import math
import sys
from collections import defaultdict, deque

FAST, SLOW = 6, 18          # EMA spans (hours)
ROC_H = 6                   # momentum lookback
MAX_HOLDINGS = 3
HISTORY = 96


def ema_series(values, span):
    if not values:
        return []
    k = 2.0 / (span + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + k * (v - out[-1]))
    return out


def efficiency(closes, window=12):
    """Kaufman efficiency: net move over path length. Near 0 = pure chop."""
    if len(closes) <= window:
        return 0.0
    path_len = sum(abs(closes[i] - closes[i - 1])
                   for i in range(len(closes) - window, len(closes)))
    if path_len <= 0:
        return 0.0
    return abs(closes[-1] - closes[-1 - window]) / path_len


def log_vol(closes, window):
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(max(1, len(closes) - window), len(closes))
            if closes[i - 1] > 0 and closes[i] > 0]
    if len(rets) < 3:
        return None
    mean = sum(rets) / len(rets)
    return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))


class ThrustBot:
    def __init__(self):
        self.symbols = {}                 # symbol -> scale info from hello
        self.quote_scale = 6
        self.caps = {}
        self.fees = {}
        self.warmup = 0
        self.closes = defaultdict(lambda: deque(maxlen=HISTORY))
        self.highs = defaultdict(lambda: deque(maxlen=HISTORY))
        self.pending = {}                 # symbol -> side awaiting fill
        self.peak_since_entry = {}        # symbol -> highest close held
        self.entered_seq = {}
        self.cooldown_until = {}          # symbol -> first seq it may re-enter
        self.last_bar = {}                # symbol -> raw bar (depth, range)
        self.peak_equity = 0.0
        self.halt_until = 0
        self.counter = 0

    # -- protocol ---------------------------------------------------------
    def on_hello(self, msg):
        self.quote_scale = int(msg["capital"]["quote_scale"])
        self.caps = msg.get("caps") or {}
        self.fees = msg.get("fees") or {}
        self.warmup = int(msg.get("warmup_bars") or 0)
        for s in msg.get("symbols") or []:
            self.symbols[s["symbol"]] = s

    def on_batch(self, msg):
        seq = int(msg["seq"])
        for fill in msg.get("fills") or []:
            if self.pending.get(fill.get("symbol")) == fill.get("side"):
                del self.pending[fill["symbol"]]
        account = msg.get("account") or {}
        positions = {p["symbol"]: p for p in account.get("positions") or []
                     if int(p.get("qty") or 0) > 0}
        cash = int(account.get("cash_quote_units") or 0) / 10 ** self.quote_scale
        equity = int(account.get("equity_quote_units") or 0) / 10 ** self.quote_scale
        if equity <= 0:
            equity = cash

        fresh = {}
        for bar in msg.get("bars") or []:
            sym = bar["symbol"]
            meta = self.symbols.get(sym)
            if meta is None:
                continue
            scale = 10 ** int(meta["price_scale"])
            close = int(bar["c"]) / scale
            high = int(bar["h"]) / scale
            if close <= 0 or high <= 0:
                continue
            self.closes[sym].append(close)
            self.highs[sym].append(high)
            fresh[sym] = bar
            self.last_bar[sym] = bar
            if sym in positions or self.pending.get(sym) == "buy":
                self.peak_since_entry[sym] = max(
                    self.peak_since_entry.get(sym, close), close)
        for sym in list(self.peak_since_entry):
            if sym not in positions and self.pending.get(sym) != "buy":
                del self.peak_since_entry[sym]
                self.entered_seq.pop(sym, None)

        orders = []
        if seq < self.warmup:
            return orders
        # Portfolio drawdown guard: 9% off the equity peak flattens the book
        # and halts new entries for 12 hours.
        self.peak_equity = max(self.peak_equity, equity)
        if positions and self.peak_equity > 0 \
                and equity < self.peak_equity * 0.91:
            self.halt_until = seq + 12
            self.peak_equity = equity
            for sym, pos in sorted(positions.items()):
                if sym not in self.pending:
                    orders.append(self._sell(sym, pos["qty"]))
                    self.pending[sym] = "sell"
                    self.cooldown_until[sym] = seq + 12
            return orders
        max_orders = int(self.caps.get("max_orders_per_bar") or 8)
        max_open = int(self.caps.get("max_open_positions") or MAX_HOLDINGS)
        max_weight = int(self.caps.get("max_weight_bps") or 10000) / 10000.0
        min_notional = int(self.fees.get("min_notional_quote_units") or 0) / 10 ** self.quote_scale

        # --- exits first: trend flip, momentum rollover, trailing stop ---
        for sym, pos in sorted(positions.items()):
            closes = list(self.closes[sym])
            if len(closes) < SLOW or sym in self.pending:
                continue
            fast = ema_series(closes, FAST)[-1]
            slow = ema_series(closes, SLOW)[-1]
            roc = closes[-1] / closes[-1 - ROC_H] - 1.0
            peak = self.peak_since_entry.get(sym, closes[-1])
            draw = closes[-1] / peak - 1.0 if peak > 0 else 0.0
            held_for = seq - self.entered_seq.get(sym, seq)
            trend_dead = fast < slow * 0.998 and held_for >= 4
            if trend_dead or roc < -0.02 or draw < -0.07:
                orders.append(self._sell(sym, pos["qty"]))
                self.pending[sym] = "sell"
                self.cooldown_until[sym] = seq + 8
            if len(orders) >= max_orders:
                return orders

        # --- entries: ranked thrust candidates ---
        held = set(positions) | {s for s, side in self.pending.items() if side == "buy"}
        slots = min(MAX_HOLDINGS, max_open) - len(held)
        if slots <= 0 or cash <= 0 or equity <= 0 or seq < self.halt_until:
            return orders
        # Breadth: do not open longs into a broad hourly selloff.
        rocs = []
        for sym in fresh:
            closes = list(self.closes[sym])
            if len(closes) > ROC_H:
                rocs.append(closes[-1] / closes[-1 - ROC_H] - 1.0)
        if rocs and sorted(rocs)[len(rocs) // 2] < -0.02:
            return orders
        candidates = []
        for sym in fresh:
            if sym in held or seq < self.cooldown_until.get(sym, 0):
                continue
            closes = list(self.closes[sym])
            if len(closes) < SLOW + ROC_H:
                continue
            fast = ema_series(closes, FAST)[-1]
            slow = ema_series(closes, SLOW)[-1]
            roc = closes[-1] / closes[-1 - ROC_H] - 1.0
            vol = log_vol(closes, 12)
            if vol is None or not (0.0015 <= vol <= 0.045):
                continue
            bar = self.last_bar[sym]
            scale = 10 ** int(self.symbols[sym]["price_scale"])
            bar_range = (int(bar["h"]) - int(bar["l"])) / scale / closes[-1]
            if bar_range > 0.18 or bar.get("v") == "0":
                continue  # manipulated / stale bar: not a trustworthy thrust
            near_high = closes[-1] >= 0.98 * max(list(self.highs[sym])[-12:])
            if closes[-1] > slow and fast > slow * 1.001 and roc > 0.008 \
                    and near_high and efficiency(closes) > 0.35:
                score = roc + (fast / slow - 1.0)
                candidates.append((score, sym, vol))
        candidates.sort(reverse=True)
        for _score, sym, vol in candidates[:slots]:
            if len(orders) >= max_orders:
                break
            weight = min(0.38, max(0.12, 0.32 * 0.012 / vol), max_weight * 0.98)
            depth = min(int(d) for d in self.last_bar[sym].get("c_depth") or [0]) \
                / 10 ** self.quote_scale
            # Cap impact: never take more than ~1% of quoted pool depth.
            notional = min(equity * weight, cash * 0.97, depth * 0.01)
            if notional < max(min_notional, equity * 0.02):
                continue
            orders.append(self._buy(sym, notional))
            self.pending[sym] = "buy"
            self.entered_seq[sym] = seq
            self.peak_since_entry[sym] = list(self.closes[sym])[-1]
            cash -= notional
        return orders

    def _buy(self, sym, notional_usd):
        self.counter += 1
        return {"side": "buy", "client_id": f"thrust-{self.counter}",
                "symbol": sym,
                "notional_quote_units": str(int(notional_usd * 10 ** self.quote_scale)),
                "max_slippage_bps": 120}

    def _sell(self, sym, qty):
        self.counter += 1
        return {"side": "sell", "client_id": f"thrust-{self.counter}",
                "symbol": sym, "qty": str(qty), "max_slippage_bps": 150}


def main():
    bot = ThrustBot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot.on_hello(msg)
        elif kind == "batch":
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            out.write(json.dumps({"type": "reply", "seq": int(msg["seq"]),
                                  "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
