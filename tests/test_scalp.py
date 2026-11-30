from dataclasses import replace

from conftest import make_bars, uptrend_m5

from signals.scalp import ScalpParams, ema, find_scalp, trend

P = ScalpParams(max_sl_atr=4)


def pullback_rows(trigger=True):
    rows, p = [], 100.0
    for _ in range(60):  # steady uptrend
        p += 0.5
        rows.append((p + 0.3, p - 0.3, p))
    for _ in range(5):  # dip into the EMA21
        p -= 1.2
        rows.append((p + 1.3, p - 0.3, p))
    if trigger:  # bullish reclaim of the EMA9 through the previous high
        rows.append((p + 3.4, p - 0.1, p + 3.2))
    else:  # weak bounce that stays under the EMA9
        rows.append((p + 0.8, p - 0.2, p + 0.6))
    return rows


def test_ema_matches_manual():
    e = ema([1, 2, 3, 4, 5], 3)
    assert e[:2] == [None, None] and e[2] == 2.0 and abs(e[3] - 3.0) < 1e-9


def test_long_on_pullback_reclaim():
    sig = find_scalp(make_bars(pullback_rows()), uptrend_m5(80), P)
    assert sig is not None and sig.side == "buy" and sig.model == "scalp"
    assert sig.sl < min(r[1] for r in pullback_rows()[-7:]) and sig.tp > sig.entry
    assert abs((sig.tp - sig.entry) - P.reward_risk * (sig.entry - sig.sl)) < 1e-9
    assert sig.setup_key.startswith("scalp:buy:") and "pullback" in sig.reason


def test_mirrored_gives_short():
    m1 = make_bars(pullback_rows()).mirrored()
    short = find_scalp(m1, uptrend_m5(80).mirrored(), P)
    long = find_scalp(make_bars(pullback_rows()), uptrend_m5(80), P)
    assert short.side == "sell" and short.entry == -long.entry and short.sl == -long.sl
    assert short.sl > short.entry > short.tp


def test_no_trade_against_m5_trend_or_without_reclaim():
    assert find_scalp(make_bars(pullback_rows()), uptrend_m5(80).mirrored(), P) is None
    assert find_scalp(make_bars(pullback_rows(trigger=False)), uptrend_m5(80), P) is None


def test_too_wide_stop_skipped():
    assert find_scalp(make_bars(pullback_rows()), uptrend_m5(80), replace(P, max_sl_atr=2)) is None


def test_trend_needs_enough_bars():
    assert trend(uptrend_m5(30), P) is None and trend(uptrend_m5(80), P) == "up"
