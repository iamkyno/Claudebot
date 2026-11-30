from conftest import make_bars, uptrend_m5

from signals.filters import (atr_percentile, atr_series, check, ema_trend_dir, in_hours, ordinal,
                             trend_strength)


def test_ema_trend_dir():
    assert ema_trend_dir(uptrend_m5(80)) == 1
    assert ema_trend_dir(uptrend_m5(80).mirrored()) == -1
    assert ema_trend_dir(uptrend_m5(30)) == 0  # not enough bars for EMA50


def test_atr_series_and_percentile():
    b = make_bars([(10 + r, 10, 10 + r / 2) for r in [1.0] * 20 + [3.0]])
    atrs = atr_series(b.high, b.low, b.close, period=1)
    assert atrs[0] == 1.0 and atrs[-1] >= 2.5
    assert atr_percentile(atrs, min_history=10) == 100.0
    assert atr_percentile(atrs[:5], min_history=10) is None
    assert atr_percentile([5.0] * 60 + [1.0]) == 0.0


def test_check_reasons():
    assert check({}, "buy", 1.0, ema_dir=-1, spread=9, atr_pct=0) == ""  # no filters set
    cfg = {"require_ema_trend": True, "max_spread_to_sl": 0.10, "min_atr_percentile": 33}
    assert check(cfg, "buy", 2.0, ema_dir=1, spread=0.2, atr_pct=50) == ""
    assert "EMA trend" in check(cfg, "buy", 2.0, ema_dir=-1, spread=0.2, atr_pct=50)
    assert check(cfg, "sell", 2.0, ema_dir=-1, spread=0.2, atr_pct=50) == ""
    assert check(cfg, "buy", 2.0, ema_dir=0, spread=0.2, atr_pct=50) == ""  # unknown trend passes
    assert "12% of the stop" in check(cfg, "buy", 2.0, ema_dir=1, spread=0.24, atr_pct=50)
    assert "quiet market" in check(cfg, "buy", 2.0, ema_dir=1, spread=0.2, atr_pct=20)
    assert check(cfg, "buy", 2.0, ema_dir=1, spread=0.2, atr_pct=None) == ""  # no history yet


def test_ordinal():
    assert [ordinal(n) for n in (1, 2, 3, 4, 11, 12, 13, 21, 22, 33, 100)] == \
        ["1st", "2nd", "3rd", "4th", "11th", "12th", "13th", "21st", "22nd", "33rd", "100th"]


def test_pullback_only_rule():
    from signals.filters import run_atr
    cfg = {"max_run_atr": 0}
    assert "no pullback" in check(cfg, "buy", 1.0, run=0.5)
    assert check(cfg, "buy", 1.0, run=-0.2) == ""
    assert "no pullback" in check(cfg, "sell", 1.0, run=-0.5)
    assert check(cfg, "sell", 1.0, run=0.3) == ""
    assert run_atr([1.0] * 16 + [3.0], 2.0) == 1.0 and run_atr([1.0] * 5, 1.0) is None


def test_trend_strength_sign_and_history():
    assert trend_strength(uptrend_m5(80)) > 0
    assert trend_strength(uptrend_m5(80).mirrored()) < 0
    assert trend_strength(uptrend_m5(30)) is None


def test_in_hours_including_past_midnight():
    assert in_hours("04:00-20:00", 4 * 60) and in_hours("04:00-20:00", 19 * 60 + 59)
    assert not in_hours("04:00-20:00", 20 * 60) and not in_hours("04:00-20:00", 3 * 60)
    assert in_hours("22:00-02:00", 23 * 60) and in_hours("22:00-02:00", 60)
    assert not in_hours("22:00-02:00", 12 * 60)


def test_hours_and_trend_strength_filters():
    cfg = {"hours": "04:00-20:00", "min_trend_atr": 0.5}
    assert check(cfg, "buy", 1.0, clock=10 * 60, strength=0.8) == ""
    assert "hours" in check(cfg, "buy", 1.0, clock=21 * 60, strength=0.8)
    assert "weak trend" in check(cfg, "buy", 1.0, clock=10 * 60, strength=0.3)
    assert check(cfg, "sell", 1.0, clock=10 * 60, strength=-0.8) == ""
    assert "weak trend" in check(cfg, "sell", 1.0, clock=10 * 60, strength=0.8)
    assert check({}, "buy", 1.0, clock=21 * 60, strength=-5) == ""  # unset = no filter
