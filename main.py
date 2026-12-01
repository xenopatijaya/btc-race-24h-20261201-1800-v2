"""Regime-guarded trend bot for the 24h BTC race (bars-replay/v1), v2.

The harness sends hello once, then one batch per 1-minute bar; this bot
answers every batch with its orders for the next bar's open. Strategy: an
EMA trend scale (fast/slow on closes) with a volatility-scaled deadband
and hold-in-neutral hysteresis, so it rides multi-hour trends, sits flat
through downtrends, and does not churn in chop. Position moves toward its
target in $150 steps, one order per bar, which keeps the constant-product
impact tiny. A two-tier drawdown brake caps exposure at one third of
equity while equity sits more than 1% below its peak, and flattens the
position entirely beyond a 2% drawdown, so a whipsaw regime cannot bleed
the account. All indicator math is fixed-point integer arithmetic, so
every execution makes bit-identical decisions.

v2 changes vs v1 (each validated on the dev window plus a robustness
suite of cold blocks, a sign-flipped mirror, sliding windows and block
bootstrap): faster EMA pair (40/195) and a 4.75x entry deadband capture
trends earlier; a 0.85x exit deadband leaves fading trends sooner; $150
steps build and exit faster; the deep brake tier truncates the loss tail
in shuffled/choppy regimes.
"""
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10000
SCALE = 1_000_000
MIN_NOTIONAL = 100_000_000  # $100 in raw quote units

# --- strategy parameters (validated on the dev window + robustness suite) ---
FAST = 40
SLOW = 195
WARMUP = 181            # bars of history before the first order
STEP = 150_000_000      # $150 per bar toward the target
TRADE_THRESH = 100_000_000
UP_DB_X100 = 475        # up deadband = 4.75 x rolling volatility
DOWN_DB_X100 = 85       # down deadband = 0.85 x rolling volatility
VOL_WIN = 120
IMPACT_GUARD_BPS = 50
MAX_SLIP = 100
BRAKE_DD_BPS = 100      # drawdown brake: cap exposure below this equity drawdown
BRAKE_CAP_NUM = 1
BRAKE_CAP_DEN = 3
BRAKE_DEEP_DD_BPS = 200  # beyond this drawdown the brake flattens the position
BRAKE_RELEASE_BPS = 0   # 0 = brake releases only on a new equity peak
FAST_STEP = 0           # >0: build faster when the trend is very strong
FAST_SPREAD_BPS = 50
VOL_FLOOR_BPS = 0       # minimum volatility estimate (stabilizes the early deadband)
PACE_BAR = 1200         # guardrail insurance: one small buy if never traded by here
PACE_AMT = 100_000_000
START_CASH = 1_000_000_000


class Bot:
    def __init__(self):
        self.ema_f = None
        self.ema_s = None
        self.closes = []
        self.state = "neutral"  # 'up' | 'down' | 'neutral'
        self.k = -1
        self.eq_peak = 0
        self.braked = False
        self.ever_held = False

    def _ema(self, ema, close_scaled, n):
        return ema + (close_scaled - ema) * 2 // (n + 1)

    def _vol_bps(self):
        cs = self.closes[-(VOL_WIN + 1):]
        if len(cs) < 3:
            return 0
        rets = [(cs[i] - cs[i - 1]) * BPS // cs[i - 1] for i in range(1, len(cs))]
        m = sum(rets) // len(rets)
        var = sum((r - m) ** 2 for r in rets) // len(rets)
        return math.isqrt(var)

    def on_batch(self, state, batch):
        self.k += 1
        close = state.close(SYMBOL)
        if close is None:
            return []
        cs = close * SCALE
        if self.ema_f is None:
            self.ema_f = cs
            self.ema_s = cs
        else:
            self.ema_f = self._ema(self.ema_f, cs, FAST)
            self.ema_s = self._ema(self.ema_s, cs, SLOW)
        self.closes.append(close)
        if self.k < WARMUP:
            return []

        spread_bps = (self.ema_f - self.ema_s) * BPS // self.ema_s
        vol = self._vol_bps()
        if vol < VOL_FLOOR_BPS:
            vol = VOL_FLOOR_BPS
        up_db = max(1, vol * UP_DB_X100 // 100)
        down_db = max(1, vol * DOWN_DB_X100 // 100)
        if spread_bps > up_db:
            self.state = "up"
        elif spread_bps < -down_db:
            self.state = "down"
        # inside the deadband the state holds: no churn on noise

        holding = state.positions.get(SYMBOL)
        qty = holding.qty if holding else 0
        cost = holding.cost if holding else 0
        pos_val = state.value(SYMBOL, qty, close)
        equity = state.cash + pos_val

        # pace fallback: guarantee at least one filled trade (the guardrail)
        # with a single small buy late in the window if never held a position
        if qty > 0:
            self.ever_held = True
        traded = self.ever_held or cost > 0 or state.cash != START_CASH
        if self.k >= PACE_BAR and not traded:
            amt = min(PACE_AMT, state.cash)
            depth = state.depth_at(SYMBOL)
            if amt >= MIN_NOTIONAL and not (depth and amt * BPS // depth[0] > IMPACT_GUARD_BPS):
                return [{"side": "buy", "symbol": SYMBOL,
                         "notional_quote_units": amt, "max_slippage_bps": MAX_SLIP}]

        if self.state == "up":
            target = equity
        elif self.state == "down":
            target = 0
        else:
            target = pos_val

        # two-tier drawdown brake: cap exposure at one third of equity while
        # equity sits more than BRAKE_DD_BPS below its peak, and flatten
        # entirely beyond BRAKE_DEEP_DD_BPS; releases on a new equity peak,
        # or when a strong up trend re-confirms (spread beyond
        # BRAKE_RELEASE_BPS)
        if equity > self.eq_peak:
            self.eq_peak = equity
            self.braked = False
        elif self.eq_peak > 0 and (self.eq_peak - equity) * BPS // self.eq_peak > BRAKE_DD_BPS:
            self.braked = True
        if self.braked and BRAKE_RELEASE_BPS > 0 and self.state == "up" and spread_bps >= BRAKE_RELEASE_BPS:
            self.braked = False
        if self.braked:
            dd_bps = (self.eq_peak - equity) * BPS // self.eq_peak if self.eq_peak > 0 else 0
            if dd_bps > BRAKE_DEEP_DD_BPS:
                target = 0
            else:
                target = min(target, equity * BRAKE_CAP_NUM // BRAKE_CAP_DEN)

        diff = target - pos_val
        step = STEP
        if FAST_STEP > 0 and self.state == "up" and spread_bps >= FAST_SPREAD_BPS:
            step = FAST_STEP
        if diff >= TRADE_THRESH:
            amt = min(diff, step, state.cash)
            if amt < MIN_NOTIONAL:
                return []
            depth = state.depth_at(SYMBOL)
            if depth and amt * BPS // depth[0] > IMPACT_GUARD_BPS:
                return []
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": amt, "max_slippage_bps": MAX_SLIP}]
        if diff <= -TRADE_THRESH or (target == 0 and pos_val > 0 and diff < 0):
            if qty <= 0:
                return []
            want = min(-diff, STEP) if diff <= -TRADE_THRESH else pos_val
            # ceiling sizing so the sell clears the $100 minimum notional
            q = (want * 10**7 + close - 1) // close + 10
            if q >= qty:
                q = qty
            else:
                val = (q * close * 1_000_000) // 10**13
                if val < MIN_NOTIONAL:
                    q = (MIN_NOTIONAL * 10**7 + close - 1) // close + 10
                    if q > qty:
                        q = qty
            return [{"side": "sell", "symbol": SYMBOL,
                     "qty": q, "max_slippage_bps": MAX_SLIP}]
        return []


_bot = Bot()
makefun_bars.run(_bot.on_batch)
