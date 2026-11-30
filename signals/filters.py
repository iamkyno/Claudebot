"""
Trade filters shared by the live engine and the backtest, so both apply the same rules.

Each entry model can set these under strategies.<model> in config/config.yaml:

  require_ema_trend: true     the M5 EMA20/EMA50 trend must point the same way as the trade
  max_spread_to_sl: 0.10      the spread may be at most this share of the stop distance
  min_atr_percentile: 33      skip quiet markets: M1 ATR(14) must be at or above this percentile
                              of the previous 1440 M1 bars (about 24 hours of trading)
  max_run_atr: 0              pullback-only: skip if price moved more than this many ATR toward
                              the trade over the last 15 M1 bars (0 = it must have pulled back)
  min_trend_atr: 0.5          the M5 EMA20-EMA50 gap must be at least this many M5 ATRs in the
                              trade's direction (a firm trend, not a flat one)
  hours: "04:00-20:00"        only trade between these SAST times

Chosen on 30 days of real Exness bid/ask data (27 Oct - 26 Nov 2026): picked on the first
20 days, kept only where they also helped on the last 10.
"""

from __future__ import annotations

import bisect

from signals.scalp import ema
from signals.smc import Bars

ATR_LOOKBACK = 1440


def ordinal(n: float) -> str:
    n = int(round(n))
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def ema_trend_dir(m5: Bars, fast: int = 20, slow: int = 50) -> int:
    """+1 if EMA(fast) is above EMA(slow) on the M5 closes, -1 if below, 0 if unknown/equal."""
    if len(m5) < slow:
        return 0
    f, s = ema(m5.close, fast)[-1], ema(m5.close, slow)[-1]
    return 1 if f > s else -1 if f < s else 0


def atr_series(high: list[float], low: list[float], close: list[float],
               period: int = 14) -> list[float]:
    """Rolling mean of true range, one value per bar."""
    out, trs, acc = [], [], 0.0
    for i in range(len(close)):
        tr = high[i] - low[i] if i == 0 else \
            max(high[i], close[i - 1]) - min(low[i], close[i - 1])
        trs.append(tr)
        acc += tr
        if i >= period:
            acc -= trs[i - period]
        out.append(acc / min(i + 1, period))
    return out


def atr_percentile(atrs: list[float], lookback: int = ATR_LOOKBACK,
                   min_history: int = 50) -> float | None:
    """Where the latest ATR ranks among the previous `lookback` values, 0-100.
    None when there isn't enough history to judge."""
    if len(atrs) < min_history + 1:
        return None
    prev = sorted(atrs[max(0, len(atrs) - 1 - lookback):-1])
    return bisect.bisect_left(prev, atrs[-1]) / len(prev) * 100


def run_atr(close: list[float], atr_now: float, bars: int = 15) -> float | None:
    """Price change over the last `bars` closes, in ATRs (positive = up)."""
    if len(close) <= bars or atr_now <= 0:
        return None
    return (close[-1] - close[-1 - bars]) / atr_now


def trend_strength(m5: Bars, fast: int = 20, slow: int = 50, period: int = 14) -> float | None:
    """(EMA fast - EMA slow) on M5 closes, in M5 ATRs (positive = uptrend)."""
    if len(m5) < slow:
        return None
    a = atr_series(m5.high, m5.low, m5.close, period)[-1]
    if a <= 0:
        return None
    return (ema(m5.close, fast)[-1] - ema(m5.close, slow)[-1]) / a


def _minutes(hhmm: str) -> int:
    h, m = hhmm.strip().split(":")
    return int(h) * 60 + int(m)


def in_hours(window: str, clock: int) -> bool:
    """Is `clock` (minutes after SAST midnight) inside "HH:MM-HH:MM"? Wraps past midnight."""
    start, end = (_minutes(x) for x in window.split("-"))
    return start <= clock < end if start <= end else clock >= start or clock < end


def check(cfg: dict, side: str, risk: float, *, ema_dir: int = 0, spread: float | None = None,
          atr_pct: float | None = None, run: float | None = None,
          strength: float | None = None, clock: int | None = None) -> str:
    """'' if a signal passes this model's filters, else the reason it doesn't.
    `risk` is the signal's stop distance before the entry is repriced to bid/ask;
    `clock` is minutes after SAST midnight."""
    hours = cfg.get("hours")
    if hours and clock is not None and not in_hours(hours, clock):
        return f"outside this model's hours ({hours} SAST)"
    if cfg.get("require_ema_trend") and ema_dir:
        if ema_dir != (1 if side == "buy" else -1):
            return "M5 EMA trend points the other way"
    max_spread = cfg.get("max_spread_to_sl")
    if max_spread is not None and spread is not None and risk > 0 and spread > max_spread * risk:
        return (f"spread {spread:.5g} is {spread / risk:.0%} of the stop "
                f"(max {max_spread:.0%})")
    min_pct = cfg.get("min_atr_percentile")
    if min_pct is not None and atr_pct is not None and atr_pct < min_pct:
        return (f"quiet market: volatility at the {ordinal(atr_pct)} percentile of the last "
                f"24h (min {ordinal(min_pct)})")
    max_run = cfg.get("max_run_atr")
    if max_run is not None and run is not None:
        toward = run if side == "buy" else -run
        if toward > max_run:
            return (f"no pullback: price already moved {toward:.1f} ATR toward the trade in the "
                    f"last 15 min (max {max_run:g})")
    min_trend = cfg.get("min_trend_atr")
    if min_trend is not None and strength is not None:
        toward = strength if side == "buy" else -strength
        if toward < min_trend:
            return (f"weak trend: M5 EMA20/50 gap is {toward:.2f} ATR in the trade's direction "
                    f"(min {min_trend:g})")
    return ""
