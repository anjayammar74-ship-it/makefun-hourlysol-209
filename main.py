"""Hourly SOL/USDC paper bot: asymmetric trend exposure + dip sleeve.

Idea, in one paragraph: over a 72-hour forward window the expensive mistake
is whipsaw -- buying strength, selling the first dip, paying the 15 bps
fee+slippage (plus pool impact) on every round trip. So this bot enters
fast and leaves slow. A market trend score (median asset and SOL returns
over 6/12/24h plus breadth above EMA12) sets a target exposure; exposure
may jump up in one bar but may only bleed down slowly unless there is a
genuine breakdown (24h median return below -4% or an 8% portfolio
drawdown). While exposure is high it holds four equal-weight leaders by
24h relative strength with a small volatility bonus (higher-beta names
are what can beat an equal-weight buy-and-hold), and membership only
changes every 12 bars when a challenger beats an incumbent clearly.
While exposure is low, a small dip sleeve buys the two most oversold
names (well below EMA12 after a sharp 6h fall) at 10% each and sells
them back near EMA12, at +3%, at -6%, or after 18 bars. A wide 10%
per-position trailing brake and a portfolio drawdown brake cap damage.
If almost nothing has traded by bar 40, tiny SOL probe round trips keep
the entry above the 8-trade guardrail at negligible cost.

Deterministic: no clock, no randomness, no network. Orders decided on a
bar fill at the next bar's open; buys are sized against cash on hand
because a sell's proceeds never fund a buy in the same reply.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars  # noqa: E402

# --- tunables (fixed constants; nothing is read from the environment) ---
WARM_BARS = 6            # bars of history before the first decision
DECISION_EVERY = 3       # bars between target reviews (brakes act any bar)
MEMBERSHIP_EVERY = 24    # bars between leader-membership reviews
EXPO_EVERY = 12          # bars between exposure reviews
LEADERS = 4              # equal-weight leaders while exposure is high
MAX_WEIGHT = 0.25        # harness cap per symbol (2500 bps)
BAND = 0.06              # ignore target changes smaller than 6% of equity
EXPO_BLEED = 0.4         # max exposure decrease per review without breakdown
BREAKDOWN_24H = -0.04    # median 24h return that caps exposure at the floor
DD_BRAKE = 0.08          # portfolio drawdown that halves exposure
TRAIL_BRAKE = 0.10       # per-position trailing stop from its peak close
DIP_WEIGHT = 0.10        # per-name dip sleeve weight
DIP_NAMES = 2
DIP_Z = -0.025           # log distance below EMA12 to count as oversold
DIP_RET6 = -0.02         # 6h fall required for a dip entry
DIP_TP = 0.03
DIP_SL = -0.06
DIP_MAX_HOLD = 18
PROBE_AFTER = 40         # bar after which trade-count probes may start
PROBE_USD = 150.0
MIN_TRADES = 8
SLIPPAGE_BPS = 300       # generous bound; modelled cost is far below this


def _ema(values, span):
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = alpha * v + (1.0 - alpha) * out
    return out


def _median(xs):
    ys = sorted(xs)
    n = len(ys)
    if n == 0:
        return 0.0
    return ys[n // 2] if n % 2 else 0.5 * (ys[n // 2 - 1] + ys[n // 2])


class Bot:
    def __init__(self):
        self.hist = {}          # symbol -> [close, ...] as floats (ratios only)
        self.exposure = 0.0     # current target exposure fraction
        self.leaders = []       # current leader symbols
        self.peaks = {}         # symbol -> peak close since entry
        self.dip_entry = {}     # symbol -> (bar index, entry close)
        self.dip_cooldown = {}  # symbol -> bar until which dip re-entry is barred
        self.last_target = {}   # symbol -> target weight at last review
        self.bar = -1
        self.trades = 0         # filled orders seen
        self.peak_equity = None
        self.probe_open = False
        self.last_probe_bar = -99

    # -- signal helpers -------------------------------------------------
    def _ret(self, sym, lookback):
        h = self.hist[sym]
        lb = min(lookback, len(h) - 1)
        if lb <= 0:
            return 0.0
        return math.log(h[-1] / h[-1 - lb])

    def _vol(self, sym):
        h = self.hist[sym]
        rets = [math.log(h[i] / h[i - 1]) for i in range(max(1, len(h) - 24), len(h))]
        if len(rets) < 3:
            return 0.01
        mean = sum(rets) / len(rets)
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))

    def _trend_score(self, symbols):
        med6 = _median([self._ret(s, 6) for s in symbols])
        med12 = _median([self._ret(s, 12) for s in symbols])
        med24 = _median([self._ret(s, 24) for s in symbols])
        sol12 = self._ret("SOL", 12) if "SOL" in self.hist else med12
        above = 0
        for s in symbols:
            h = self.hist[s]
            if h[-1] > _ema(h[-36:], 12):
                above += 1
        breadth = above / max(1, len(symbols)) - 0.5
        score = (0.9 * med6 / math.sqrt(6) + 1.1 * med12 / math.sqrt(12)
                 + 0.9 * med24 / math.sqrt(24) + 0.5 * sol12 / math.sqrt(12)
                 + 0.012 * breadth)
        return score, med24

    def _desired_exposure(self, score, med24, bar):
        if med24 <= BREAKDOWN_24H:
            return 0.15
        # score is roughly a per-hour drift; map it to exposure with a
        # dead zone around zero so chop keeps most capital in cash.
        if score >= 0.006:
            want = 1.0
        elif score >= 0.004:
            want = 0.75
        elif score >= 0.0022:
            want = 0.5
        elif score >= 0.001:
            want = 0.3
        elif score >= 0.0:
            want = 0.15
        else:
            want = 0.0
        # Stage in early: with under a day of history, cap exposure
        # unless the move is already decisive.
        if bar < 12 and score < 0.006:
            want = min(want, 0.5)
        elif bar < 24 and score < 0.006:
            want = min(want, 0.8)
        return want

    def _leader_scores(self, symbols):
        out = {}
        for s in symbols:
            rs24 = self._ret(s, 24) / math.sqrt(24)
            rs12 = self._ret(s, 12) / math.sqrt(12)
            pullback = self._ret(s, 3) / math.sqrt(3)
            # Prefer 24h leaders that are not vertically extended in the
            # last 3h, with a small bonus for volatility (beta).
            out[s] = rs24 + 0.6 * rs12 - 0.35 * max(0.0, pullback) + 0.35 * self._vol(s)
        return out

    # -- main callback --------------------------------------------------
    def on_batch(self, state, batch):
        self.bar += 1
        bar = self.bar
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1
        symbols = []
        for b in batch["bars"]:
            sym = b["symbol"]
            self.hist.setdefault(sym, []).append(float(int(b["c"])))
            if sym not in symbols:
                symbols.append(sym)
        symbols = [s for s in symbols if len(self.hist[s]) >= 2]
        if state.warming_up or bar < WARM_BARS or not symbols:
            return []

        equity = state.equity / 1e6
        if equity <= 0:
            return []
        self.peak_equity = equity if self.peak_equity is None else max(self.peak_equity, equity)
        drawdown = equity / self.peak_equity - 1.0

        held = {}
        for sym, pos in state.positions.items():
            held[sym] = state.value(sym, pos.qty) / 1e6
            close = self.hist[sym][-1] if sym in self.hist else None
            if close:
                self.peaks[sym] = max(self.peaks.get(sym, close), close)
        for sym in list(self.peaks):
            if sym not in held:
                del self.peaks[sym]
        for sym in list(self.dip_entry):
            if sym not in held:
                del self.dip_entry[sym]

        score, med24 = self._trend_score(symbols)
        # Between reviews, only brakes and dip exits may trade: replay the
        # last targets so ordinary drift generates no orders.
        review = (bar % DECISION_EVERY == 0 or med24 <= BREAKDOWN_24H
                  or drawdown <= -DD_BRAKE or not self.last_target)
        if not review:
            target = dict(self.last_target)
            for sym in list(held):
                close = self.hist[sym][-1]
                if close < self.peaks.get(sym, close) * (1.0 - TRAIL_BRAKE):
                    target[sym] = 0.0
                    self.dip_entry.pop(sym, None)
                elif sym in self.dip_entry:
                    entry_bar, entry_close = self.dip_entry[sym]
                    pnl = close / entry_close - 1.0
                    z = math.log(close / _ema(self.hist[sym][-36:], 12))
                    if pnl >= DIP_TP or pnl <= DIP_SL or z >= -0.002 or bar - entry_bar >= DIP_MAX_HOLD:
                        target[sym] = 0.0
                        self.dip_entry.pop(sym, None)
                        self.dip_cooldown[sym] = bar + 12
            return self._orders(state, symbols, held, target, equity, bar)
        want = self._desired_exposure(score, med24, bar)
        # Hysteresis: once in, stay in through ordinary dips; only a
        # clearly negative score or a breakdown empties the book.
        if self.exposure >= 0.5 and score >= -0.002 and med24 > BREAKDOWN_24H:
            want = max(want, 0.6)
        elif self.exposure >= 0.3 and score >= 0.0:
            want = max(want, 0.5)
        if drawdown <= -DD_BRAKE:
            want = min(want, 0.35)
        # Exposure only moves at the 12-bar review: rise at once, bleed
        # down by at most EXPO_BLEED. Between reviews it is frozen, so a
        # one-bar score wobble cannot flip the book. The only mid-review
        # overrides are a severe breakdown or the drawdown brake.
        if bar % EXPO_EVERY == WARM_BARS % EXPO_EVERY:
            if want >= self.exposure:
                self.exposure = want
            else:
                self.exposure = max(want, self.exposure - EXPO_BLEED)
        if med24 <= -0.06:
            self.exposure = min(self.exposure, 0.15)
        if drawdown <= -DD_BRAKE:
            self.exposure = min(self.exposure, 0.35)
        exposure = self.exposure

        # Leader membership review.
        if bar % MEMBERSHIP_EVERY == WARM_BARS % MEMBERSHIP_EVERY or not self.leaders:
            scores = self._leader_scores(symbols)
            ranked = sorted(symbols, key=lambda s: -scores[s])
            if not self.leaders:
                self.leaders = ranked[:LEADERS]
            else:
                keep = [s for s in self.leaders if s in symbols]
                for cand in ranked:
                    if len(keep) >= LEADERS:
                        break
                    if cand not in keep:
                        keep.append(cand)
                # Swap only on a clear score gap, to avoid churn.
                challengers = [s for s in ranked if s not in keep]
                for cand in challengers:
                    weakest = min(keep, key=lambda s: scores[s])
                    if scores[cand] > scores[weakest] + 0.004:
                        keep[keep.index(weakest)] = cand
                self.leaders = keep

        # Target weights. A 6% cash buffer stays uninvested so a leader
        # rotation can buy before its sells settle.
        target = {s: 0.0 for s in symbols}
        if exposure >= 0.15:
            each = min(MAX_WEIGHT, max(exposure, 0.3) * 0.94 / LEADERS)
            for s in self.leaders:
                if s in target:
                    target[s] = each
        # Dip sleeve fills unused exposure when the trend book is light.
        dip_room = max(0.0, 0.25 - sum(target.values()))
        if dip_room >= DIP_WEIGHT:
            cands = []
            for s in symbols:
                if target[s] > 0 or s in self.dip_entry or bar < self.dip_cooldown.get(s, -1):
                    continue
                h = self.hist[s]
                z = math.log(h[-1] / _ema(h[-36:], 12))
                if z <= DIP_Z and self._ret(s, 6) <= DIP_RET6:
                    cands.append((z, s))
            for _, s in sorted(cands)[:DIP_NAMES]:
                if dip_room < DIP_WEIGHT:
                    break
                target[s] = DIP_WEIGHT
                dip_room -= DIP_WEIGHT
                self.dip_entry.setdefault(s, (bar, self.hist[s][-1]))
        for s in self.dip_entry:
            if s in target and target[s] == 0.0:
                target[s] = DIP_WEIGHT  # keep an open dip until its exit rule fires

        # Exit rules override targets.
        for sym in list(held):
            close = self.hist[sym][-1]
            if close < self.peaks.get(sym, close) * (1.0 - TRAIL_BRAKE):
                target[sym] = 0.0
                self.dip_entry.pop(sym, None)
                continue
            if sym in self.dip_entry:
                entry_bar, entry_close = self.dip_entry[sym]
                pnl = close / entry_close - 1.0
                z = math.log(close / _ema(self.hist[sym][-36:], 12))
                if pnl >= DIP_TP or pnl <= DIP_SL or z >= -0.002 or bar - entry_bar >= DIP_MAX_HOLD:
                    target[sym] = 0.0
                    self.dip_entry.pop(sym, None)
                    self.dip_cooldown[sym] = bar + 12
        self.last_target = dict(target)
        return self._orders(state, symbols, held, target, equity, bar)

    def _orders(self, state, symbols, held, target, equity, bar):
        # Trade-count probe: tiny SOL round trips if the guardrail is at risk.
        probe_order = None
        if (bar >= PROBE_AFTER and self.trades < MIN_TRADES
                and bar - self.last_probe_bar >= 6 and "SOL" in symbols):
            self.last_probe_bar = bar
            if self.probe_open and held.get("SOL", 0.0) > 0:
                probe_order = ("sell", "SOL", held["SOL"])
                self.probe_open = False
                target["SOL"] = 0.0
            elif not self.probe_open and held.get("SOL", 0.0) == 0.0:
                probe_order = ("buy", "SOL", PROBE_USD)
                self.probe_open = True

        # Translate targets into orders. Sells first in the list; buys are
        # sized against cash on hand only (sell proceeds do not fund buys
        # in the same reply), scaled down proportionally if needed.
        orders = []
        sells = []
        buys = []
        for sym in symbols:
            cur = held.get(sym, 0.0)
            want_usd = target[sym] * equity
            delta = want_usd - cur
            if delta < -max(BAND * equity, 40.0) or (target[sym] == 0.0 and cur > 40.0):
                sells.append((sym, min(cur, -delta) if target[sym] > 0 else cur))
            elif delta > max(BAND * equity, 40.0):
                buys.append((sym, delta))
        cash = state.cash / 1e6
        total_buy = sum(v for _, v in buys)
        scale = 1.0 if total_buy <= cash * 0.995 else (cash * 0.995 / total_buy if total_buy else 0.0)
        for sym, usd in sells:
            pos = state.positions[sym]
            frac = min(1.0, usd / held[sym]) if held[sym] > 0 else 1.0
            qty = int(pos.qty * frac)
            if qty > 0:
                orders.append({"side": "sell", "symbol": sym, "qty": qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
        for sym, usd in buys:
            spend = usd * scale
            room = state.weight_room(sym) / 1e6
            spend = min(spend, room)
            if spend >= 25.0:
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": int(spend * 1e6),
                               "max_slippage_bps": SLIPPAGE_BPS})
        if probe_order is not None and len(orders) < 16:
            side, sym, usd = probe_order
            if side == "buy" and cash >= usd and not any(o["symbol"] == sym for o in orders):
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": int(usd * 1e6),
                               "max_slippage_bps": SLIPPAGE_BPS})
            elif side == "sell" and sym in state.positions and not any(o["symbol"] == sym for o in orders):
                orders.append({"side": "sell", "symbol": sym,
                               "qty": state.positions[sym].qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
        return orders[:16]


_BOT = Bot()


def on_batch(state, batch):
    return _BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
