from datetime import timedelta

from conftest import LONG_SETUP, PARAMS, T0, make_bars

from backtest.run import load_csv, report, simulate, to_m5
from signals.smc import Bars


def _history():
    """Rising M1 warm-up (gives an M5 up-bias), then the long setup, then a rally to TP."""
    rows, p = [], 80.0
    for i in range(260):
        p += 0.12 if i % 50 < 30 else -0.1  # M5-sized swings, net up
        rows.append((p + 0.3, p - 0.3, p))
    shift = rows[-1][2] - LONG_SETUP[0][2] + 1.0
    rows += [(h + shift, l + shift, c + shift) for h, l, c in LONG_SETUP]
    last = rows[-1][2]
    rows += [(last + 1.5 * k + 0.5, last + 1.5 * k - 0.3, last + 1.5 * k) for k in range(1, 12)]
    return make_bars(rows, T0 - timedelta(minutes=260))


def test_to_m5_buckets():
    b = make_bars([(1, 0, 0.5)] * 12, T0)
    m5, last = to_m5(b)
    assert len(m5) == 3 and last == [4, 9, 11]


def test_simulate_takes_the_setup_and_hits_tp():
    trades = simulate(_history(), PARAMS, 0.05, "always", {}, entry_bars=150, trend_bars=300)
    assert trades, "expected the built setup to trade"
    tr = trades[-1]
    assert tr.side == "buy" and tr.outcome == "tp" and tr.r > 1.5
    assert "Trades" in report(trades)


def test_wide_spread_skips():
    assert simulate(_history(), PARAMS, 50.0, "always", {}) == []


def test_load_mt5_export(tmp_path):
    f = tmp_path / "x.csv"
    f.write_text("<DATE>\t<TIME>\t<OPEN>\t<HIGH>\t<LOW>\t<CLOSE>\t<TICKVOL>\t<VOL>\t<SPREAD>\n"
                 "2026.11.24\t10:00:00\t1.0\t2.0\t0.5\t1.5\t10\t0\t20\n")
    b: Bars = load_csv(str(f))
    assert b.time[0] == T0 and b.high[0] == 2.0


def test_two_models_and_walk_forward_run():
    import random
    from backtest.run import scalp_model, simulate_models, smc_model, walk_forward
    from signals.scalp import ScalpParams
    random.seed(3)
    rows, p = [], 2000.0
    for i in range(3000):
        o = p
        p += random.gauss(0.02 if (i // 400) % 2 == 0 else -0.02, 0.6)
        rows.append((max(o, p) + abs(random.gauss(0, .3)), min(o, p) - abs(random.gauss(0, .3)), p))
    m1 = make_bars(rows)
    trades = simulate_models(m1, [smc_model(PARAMS), scalp_model(ScalpParams())], 0.2, "always", {})
    assert {t.model for t in trades} <= {"smc", "scalp"}
    assert all(a.exit_time <= b.entry_time for a, b in zip(trades, trades[1:]))  # one at a time
    cfg = {"strategy": {}, "strategies": {"scalp": {}}, "risk": {}}
    lines, best = walk_forward(m1, cfg, 0.2, "always")
    assert any(l.startswith("Train") for l in lines) and best.reward_risk in (1.0, 1.2, 1.5)


def test_backtest_applies_live_filters():
    from backtest.run import simulate_models, smc_model
    base = simulate_models(_history(), [smc_model(PARAMS)], 0.05, "always", {})
    assert base
    strict = simulate_models(_history(), [smc_model(PARAMS, {"max_spread_to_sl": 0.001})],
                             0.05, "always", {})
    assert strict == []


def test_named_scalp_model_and_its_filters():
    import random
    from backtest.run import scalp_model, simulate_models
    from signals.scalp import ScalpParams
    random.seed(3)
    rows, p = [], 2000.0
    for i in range(3000):
        o = p
        p += random.gauss(0.02 if (i // 400) % 2 == 0 else -0.02, 0.6)
        rows.append((max(o, p) + abs(random.gauss(0, .3)), min(o, p) - abs(random.gauss(0, .3)), p))
    m1 = make_bars(rows)
    run = lambda cfg: simulate_models(m1, [scalp_model(ScalpParams(), cfg, "btc_scalp")], 0.2,
                                      "always", {})
    trades = run({})
    assert trades and {t.model for t in trades} == {"btc_scalp"}
    assert run({"hours": "00:00-00:01"}) == []
    assert len(run({"min_trend_atr": 0.5})) < len(trades)
