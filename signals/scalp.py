"""
Fast M1 trend-pullback scalp. Pure Python, shared by the live bot and the backtest.

Long (shorts are computed on price-mirrored bars):
  trend    M5 EMA20 above EMA50 and the last M5 close above EMA50
  pullback in the last `pullback_bars` M1 bars, price dipped to the M1 EMA21 (within touch_atr)
  trigger  the last closed M1 bar is bullish, closes above EMA9 and above the previous bar's
           high, and the previous bar closed at or below EMA9 (so it fires on the reclaim,
           not on every bar of a running trend)
  stop     below the pullback low (+buffer), at least min_sl_atr, at most max_sl_atr
  target   reward_risk x stop
"""

from __future__ import annotations

from dataclasses import dataclass, fields, replace

from signals.smc import Bars, Signal, atr


@dataclass(frozen=True)
class ScalpParams:
    trend_fast: int = 20
    trend_slow: int = 50
    ema_fast: int = 9
    ema_pullback: int = 21
    pullback_bars: int = 6
    touch_atr: float = 0.1
    sl_buffer_atr: float = 0.1
    min_sl_atr: float = 0.5
    max_sl_atr: float = 2.0
    reward_risk: float = 1.2
    atr_period: int = 14

    @classmethod
    def from_cfg(cls, cfg: dict) -> "ScalpParams":
        names = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in (cfg or {}).items() if k in names})


def ema(values: list[float], period: int) -> list[float]:
    """EMA seeded with the SMA of the first `period` values; earlier entries are None."""
    out: list = [None] * len(values)
    if len(values) < period:
        return out
    k = 2.0 / (period + 1)
    e = sum(values[:period]) / period
    out[period - 1] = e
    for i in range(period, len(values)):
        e = values[i] * k + e * (1 - k)
        out[i] = e
    return out


def trend(m5: Bars, p: ScalpParams) -> str | None:
    closes = m5.close
    if len(closes) < p.trend_slow + 5:
        return None
    fast, slow = ema(closes, p.trend_fast)[-1], ema(closes, p.trend_slow)[-1]
    if fast > slow and closes[-1] > slow:
        return "up"
    if fast < slow and closes[-1] < slow:
        return "down"
    return None


def find_scalp(m1: Bars, m5: Bars, p: ScalpParams, model: str = "scalp") -> Signal | None:
    """Signal on the LAST bar of m1 (call once per newly closed M1 bar). `model` names the
    signal and prefixes its setup key, for scalp variants such as btc_scalp."""
    t = trend(m5, p)
    if t == "up":
        s = _long(m1, p, "buy")
    elif t == "down":
        s = _long(m1.mirrored(), p, "sell")
        s = s.mirrored() if s else None
    else:
        return None
    if s is None:
        return None
    return replace(s, model=model, setup_key=model + s.setup_key[len("scalp"):],
                   why=f"{'up' if s.side == 'buy' else 'down'}trend pullback to EMA"
                          f"{p.ema_pullback}, reclaimed EMA{p.ema_fast}; "
                          f"pullback {'low' if s.side == 'buy' else 'high'} {s.swept:.5g}")


def _long(b: Bars, p: ScalpParams, side: str) -> Signal | None:
    n = len(b)
    if n < max(p.ema_pullback, p.atr_period) + p.pullback_bars + 3:
        return None
    a = atr(b, p.atr_period)
    if a <= 0:
        return None
    fast = ema(b.close, p.ema_fast)
    pull = ema(b.close, p.ema_pullback)
    t = n - 1
    if fast[t - 1] is None or pull[t - p.pullback_bars] is None:
        return None

    # trigger: bullish reclaim of the fast EMA, through the previous high
    if not (b.close[t] > b.open[t] and b.close[t] > fast[t] and b.close[t] > b.high[t - 1]
            and b.close[t - 1] <= fast[t - 1]):
        return None
    # trend still intact on M1: the pullback EMA is rising
    if pull[t] <= pull[t - p.pullback_bars]:
        return None
    # pullback: touched the EMA21 zone in the window before the trigger
    window = range(t - p.pullback_bars, t)
    if not any(b.low[j] <= pull[j] + p.touch_atr * a for j in window):
        return None

    low_idx = min(range(t - p.pullback_bars, t + 1), key=lambda j: b.low[j])
    entry = b.close[t]
    sl = min(b.low[low_idx] - p.sl_buffer_atr * a, entry - p.min_sl_atr * a)
    risk = entry - sl
    if risk <= 0 or risk > p.max_sl_atr * a:
        return None
    return Signal(side, entry, sl, entry + p.reward_risk * risk, b.low[low_idx], fast[t],
                  (0.0, 0.0), f"scalp:{side}:{b.time[low_idx].isoformat()}", model="scalp")
