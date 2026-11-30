from datetime import timedelta

import pytest
from conftest import LONG_SETUP, T0, FakeClient, make_bars, uptrend_m5

from bot.engine import Engine
from bot.notifier import Notifier
from execution.executor import DryRunExecutor, LiveExecutor, ModeError, check_mode
from journal.store import Journal

CFG = {
    "allow_live": True,
    "live_account_id": "123456",
    "symbols": {"XAUUSD": {"sessions": "always"}},
    "strategy": {"max_sl_atr": 10},
    "risk": {"risk_per_trade_pct": 1.0, "max_hold_minutes": 30},
}


def _engine(client, executor, tmp_path, now=T0 + timedelta(minutes=19), cfg=CFG):
    return Engine(cfg, client, executor, Journal(":memory:"), Notifier(False), root=tmp_path,
                  now=lambda: now)


def test_check_mode():
    check_mode("dry-run", "1", {})
    with pytest.raises(ModeError, match="allow_live"):
        check_mode("live", "123456", {"live_account_id": "123456"})
    with pytest.raises(ModeError, match="doesn't match"):
        check_mode("live", "999", {"allow_live": True, "live_account_id": "123456"})
    with pytest.raises(ModeError, match="not set"):
        check_mode("live", "123456", {"allow_live": True})
    with pytest.raises(ModeError):
        check_mode("demo", "123456", CFG)
    check_mode("live", "123456", CFG)


def test_dry_run_journals_but_sends_nothing(tmp_path):
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
    eng = _engine(client, DryRunExecutor(), tmp_path)
    eng.run_once()
    assert client.orders == []
    row = eng.journal.db.execute("SELECT * FROM orders").fetchone()
    assert row["status"] == "dry-run" and row["symbol"] == "XAUUSDm" and row["side"] == "buy"
    assert row["volume"] > 0
    eng.run_once()  # same bar again -> nothing new
    assert eng.journal.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_live_places_and_syncs_close(tmp_path):
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
    eng = _engine(client, LiveExecutor(client, CFG), tmp_path)
    eng.run_once()
    assert len(client.orders) == 1
    sym, side, vol, sl, tp = client.orders[0]
    assert side == "buy" and sl < 103.0 < tp
    client.open_positions.clear()  # SL/TP hit at the broker
    eng.run_once()
    row = eng.journal.db.execute("SELECT * FROM orders").fetchone()
    assert row["status"] == "closed" and row["profit"] == 12.5


def test_lot_cap_applies(tmp_path):
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
    cfg = {**CFG, "risk": {**CFG["risk"], "max_lots_per_trade": 0.01}}
    _engine(client, LiveExecutor(client, cfg), tmp_path, cfg=cfg).run_once()
    assert client.orders[0][2] == 0.01


def test_wrong_account_is_refused(tmp_path):
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
    eng = _engine(client, LiveExecutor(client, {**CFG, "live_account_id": "777"}), tmp_path)
    eng.run_once()
    assert client.orders == []
    assert eng.journal.db.execute("SELECT decision FROM signals").fetchone()["decision"] == "refused"


def test_api_error_marks_signal_failed(tmp_path):
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())

    def boom(*a, **k):
        raise RuntimeError("HTTP 503")

    client.market_order = boom
    eng = _engine(client, LiveExecutor(client, CFG), tmp_path)
    eng.run_once()
    assert eng.journal.db.execute("SELECT decision FROM signals").fetchone()["decision"] == "failed"


def test_time_stop_closes_stale_position(tmp_path):
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
    j = Journal(":memory:")
    ex = LiveExecutor(client, CFG)
    Engine(CFG, client, ex, j, Notifier(False), root=tmp_path,
           now=lambda: T0 + timedelta(minutes=19)).run_once()
    assert len(client.open_positions) == 1
    Engine(CFG, client, ex, j, Notifier(False), root=tmp_path,
           now=lambda: T0 + timedelta(minutes=60)).run_once()
    assert client.open_positions == []


def test_kill_file_blocks(tmp_path):
    (tmp_path / "KILL").touch()
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
    eng = _engine(client, LiveExecutor(client, CFG), tmp_path)
    eng.run_once()
    assert client.orders == []


def test_idle_pass_makes_no_api_calls(tmp_path):
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
    calls = []
    client.account = lambda: calls.append(1) or __import__("types").SimpleNamespace(equity=10_000)
    t = [T0 + timedelta(minutes=19)]
    eng = Engine(CFG, client, DryRunExecutor(), Journal(":memory:"), Notifier(False),
                 root=tmp_path, now=lambda: t[0])
    eng.run_once()
    t[0] += timedelta(seconds=30)  # next candle not closed yet
    eng.run_once()
    assert len(calls) == 1


def _scalp_cfg(**scalp):
    return {**CFG, "risk": {**CFG["risk"], "sizing": "fixed", "fixed_lots": 0.01, "max_risk_usd": 50},
            "strategies": {"scalp": {"enabled": True, "max_sl_atr": 4, "max_hold_minutes": 15, **scalp}}}


def _scalp_client():
    from test_scalp import pullback_rows
    return FakeClient(make_bars(pullback_rows()), uptrend_m5(80), bid=127.15, ask=127.2)


def test_scalp_model_trades_fixed_lot(tmp_path):
    client = _scalp_client()
    cfg = _scalp_cfg()
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert len(client.orders) == 1 and client.orders[0][1] == "buy" and client.orders[0][2] == 0.01
    row = eng.journal.db.execute("SELECT strategy, status FROM orders").fetchone()
    assert tuple(row) == ("scalp", "open")
    assert eng.symbol_status["XAUUSDm"]["models"] == {"smc": "no setup", "scalp": "SETUP BUY"}


def test_scalp_time_stop_is_its_own(tmp_path):
    client = _scalp_client()
    cfg = _scalp_cfg()
    j = Journal(":memory:")
    ex = LiveExecutor(client, cfg)
    Engine(cfg, client, ex, j, Notifier(False), root=tmp_path,
           now=lambda: T0 + timedelta(minutes=66)).run_once()
    assert client.open_positions
    Engine(cfg, client, ex, j, Notifier(False), root=tmp_path,  # 16 min later: past scalp's 15
           now=lambda: T0 + timedelta(minutes=82)).run_once()
    assert client.open_positions == []


def test_scalp_signal_only_when_symbol_not_enabled(tmp_path):
    client = _scalp_client()
    cfg = _scalp_cfg(enabled_symbols=["BTCUSD"])
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert client.orders == []
    assert eng.journal.db.execute("SELECT decision FROM signals").fetchone()[0] == "signal-only"


def test_dollar_cap_blocks_oversized_trade(tmp_path):
    client = _scalp_client()
    cfg = _scalp_cfg()
    cfg["risk"]["max_risk_usd"] = 0.5
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert client.orders == []
    note = eng.journal.db.execute("SELECT note FROM signals").fetchone()[0]
    assert "would risk" in note and "cap $0.50" in note


def test_smc_skipped_when_ema_trend_disagrees(tmp_path, monkeypatch):
    import bot.engine as engine_mod
    monkeypatch.setattr(engine_mod, "ema_trend_dir", lambda m5: -1)  # EMAs point down
    client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
    cfg = {**CFG, "strategies": {"smc": {"require_ema_trend": True}}}
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, cfg=cfg)
    eng.run_once()
    assert client.orders == []
    row = eng.journal.db.execute("SELECT decision, note FROM signals").fetchone()
    assert row["decision"] == "blocked" and "EMA trend" in row["note"]


def test_scalp_spread_filter(tmp_path):
    client = _scalp_client()
    client.bid, client.ask = 126.7, 127.2  # 0.5 spread on a ~3.4 stop = 15%
    cfg = _scalp_cfg(max_spread_to_sl=0.10)
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert client.orders == []
    assert "of the stop (max 10%)" in eng.journal.db.execute("SELECT note FROM signals").fetchone()[0]


def _hist(rng):
    """1500 earlier M1 bars, each `rng` wide."""
    rows = [(100 + rng, 100, 100 + rng / 2)] * 1500
    return make_bars(rows, T0 - timedelta(minutes=1500))


def test_scalp_quiet_market_filter(tmp_path):
    client = _scalp_client()
    client.hist = _hist(10.0)  # the last 24h were far busier than now -> quiet
    cfg = _scalp_cfg(min_atr_percentile=33)
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert client.orders == [] and client.history_calls == 1
    assert "quiet market" in eng.journal.db.execute("SELECT note FROM signals").fetchone()[0]


def test_scalp_trades_when_market_is_busy(tmp_path):
    client = _scalp_client()
    client.hist = _hist(0.2)  # now is busier than the last 24h
    cfg = _scalp_cfg(min_atr_percentile=33, max_spread_to_sl=0.10)
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert len(client.orders) == 1


def test_history_loaded_once_then_extended(tmp_path):
    client = _scalp_client()
    client.hist = _hist(0.2)
    cfg = _scalp_cfg(min_atr_percentile=33)
    eng = _engine(client, DryRunExecutor(), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    n = len(eng._hist["XAUUSDm"]["t"])
    eng._last_bar.clear()  # force another scan of the same candles
    eng.run_once()
    assert client.history_calls == 1 and len(eng._hist["XAUUSDm"]["t"]) == n
    assert eng._hist["XAUUSDm"]["t"] == sorted(set(eng._hist["XAUUSDm"]["t"]))  # no duplicates


def test_cooldown_after_same_direction_loss(tmp_path):
    client = _scalp_client()
    cfg = _scalp_cfg()
    cfg["risk"]["loss_cooldown_minutes"] = 30
    now = T0 + timedelta(minutes=66)
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=now, cfg=cfg)
    oid = eng.journal.record_order(None, "live", "XAUUSDm", "buy", 0.01, 127, 125, 129, 5,
                                   now - timedelta(minutes=20), "scalp")
    eng.journal.close_order(oid, now - timedelta(minutes=10), 125, -2.0)
    eng.run_once()
    assert client.orders == []
    assert "cooldown: a buy lost 10 min ago" in eng.journal.db.execute(
        "SELECT note FROM signals").fetchone()[0]


def test_no_cooldown_after_a_win_or_long_ago(tmp_path):
    for profit, ago in ((2.0, 10), (-2.0, 45)):
        client = _scalp_client()
        cfg = _scalp_cfg()
        cfg["risk"]["loss_cooldown_minutes"] = 30
        now = T0 + timedelta(minutes=66)
        eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=now, cfg=cfg)
        oid = eng.journal.record_order(None, "live", "XAUUSDm", "buy", 0.01, 127, 125, 129, 5,
                                       now - timedelta(minutes=60), "scalp")
        eng.journal.close_order(oid, now - timedelta(minutes=ago), 125, profit)
        eng.run_once()
        assert len(client.orders) == 1


def test_pullback_only_blocks_chasing(tmp_path):
    client = _scalp_client()  # trigger closes above where price was 15 min earlier
    cfg = _scalp_cfg(max_run_atr=0)
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert client.orders == []
    assert "no pullback" in eng.journal.db.execute("SELECT note FROM signals").fetchone()[0]


def test_strategy_models_copies_scalp_settings():
    from config.settings import strategy_models
    cfg = {"strategy": {"reward_risk": 1.8}, "strategies": {
        "scalp": {"enabled": True, "enabled_symbols": ["XAUUSD"], "symbols": ["XAUUSD"],
                  "pullback_bars": 8, "reward_risk": 1.0},
        "btc_scalp": {"type": "scalp", "symbols": ["BTCUSD"], "reward_risk": 1.5}}}
    models = {n: (k, c) for n, k, c in strategy_models(cfg)}
    kind, btc = models["btc_scalp"]
    assert kind == "scalp" and btc["pullback_bars"] == 8 and btc["reward_risk"] == 1.5
    assert btc["symbols"] == ["BTCUSD"] and "enabled" not in btc and "enabled_symbols" not in btc
    with pytest.raises(ValueError):
        strategy_models({"strategies": {"oops": {"reward_risk": 2}}})


def test_scalp_variant_trades_under_its_own_name(tmp_path):
    client = _scalp_client()
    cfg = _scalp_cfg(symbols=["BTCUSD"])  # gold's scalp doesn't run on this symbol...
    cfg["strategies"]["gold_scalp"] = {"type": "scalp", "enabled": True, "symbols": ["XAUUSD"],
                                       "max_hold_minutes": 20}
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert len(client.orders) == 1
    assert eng.journal.db.execute("SELECT strategy FROM orders").fetchone()[0] == "gold_scalp"
    key, strategy = eng.journal.db.execute("SELECT setup_key, strategy FROM signals").fetchone()
    assert strategy == "gold_scalp" and key.startswith("gold_scalp:buy:")
    assert eng.symbol_status["XAUUSDm"]["models"] == {"smc": "no setup", "gold_scalp": "SETUP BUY"}
    assert eng.holds["gold_scalp"] == timedelta(minutes=20)


def test_variant_outside_its_hours_is_blocked(tmp_path):
    client = _scalp_client()
    cfg = _scalp_cfg(hours="00:00-00:01")
    eng = _engine(client, LiveExecutor(client, cfg), tmp_path, now=T0 + timedelta(minutes=66), cfg=cfg)
    eng.run_once()
    assert client.orders == []
    assert "hours" in eng.journal.db.execute("SELECT note FROM signals").fetchone()[0]
