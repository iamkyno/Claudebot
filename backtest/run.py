"""
Replay M1 history through the same SMC signals and risk rules the bot uses.

    python -m backtest.run --symbol XAUUSD --csv XAUUSD_M1.csv
    python -m backtest.run --symbol XAUUSD --api --days 30      (pulls M1 from the Exness API)

CSV: an MT5 export (Tools > History Center / Symbols > Bars > Export, tab-separated
<DATE> <TIME> <OPEN> ...), or any CSV with time,open,high,low,close columns.
Bars are bid prices; the spread is added on the ask side. Results are in R
(multiples of the stop distance), so they don't depend on lot size.
"""

from __future__ import annotations

import argparse
import csv
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from config.settings import load_config, strategy_models
from risk.guard import SAST, in_session, sast_day_start
from signals.filters import (ATR_LOOKBACK, atr_percentile, atr_series, check, ema_trend_dir, run_atr,
                             trend_strength)
from signals.scalp import ScalpParams, find_scalp
from signals.smc import Bars, SmcParams, find_entry, structure_bias


@dataclass
class Trade:
    side: str
    entry_time: datetime
    entry: float
    sl: float
    tp: float
    exit_time: datetime | None = None
    exit: float | None = None
    outcome: str = ""
    model: str = "smc"

    @property
    def r(self) -> float:
        risk = abs(self.entry - self.sl)
        move = self.exit - self.entry if self.side == "buy" else self.entry - self.exit
        return move / risk


def load_csv(path: str, server_utc_offset_hours: float = 0) -> Bars:
    off = timedelta(hours=server_utc_offset_hours)
    t, o, h, l, c = [], [], [], [], []
    with open(path, encoding="utf-8-sig") as f:
        first = f.readline()
        f.seek(0)
        if first.startswith("<DATE>"):
            rows = csv.DictReader(f, delimiter="\t")
            for r in rows:
                ts = datetime.strptime(f"{r['<DATE>']} {r['<TIME>']}", "%Y.%m.%d %H:%M:%S")
                t.append(ts.replace(tzinfo=timezone.utc) - off)
                o.append(float(r["<OPEN>"])); h.append(float(r["<HIGH>"]))
                l.append(float(r["<LOW>"])); c.append(float(r["<CLOSE>"]))
        else:
            for r in csv.DictReader(f):
                raw = r["time"]
                ts = (datetime.fromtimestamp(int(raw), timezone.utc) if raw.isdigit()
                      else datetime.fromisoformat(raw))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                t.append(ts - off)
                o.append(float(r["open"])); h.append(float(r["high"]))
                l.append(float(r["low"])); c.append(float(r["close"]))
    return Bars(t, o, h, l, c)


def to_m5(m1: Bars) -> tuple[Bars, list[int]]:
    """M5 bars plus, for each, the index of its last M1 bar."""
    t, o, h, l, c, last = [], [], [], [], [], []
    for i, ts in enumerate(m1.time):
        bucket = ts.replace(minute=ts.minute - ts.minute % 5, second=0, microsecond=0)
        if t and t[-1] == bucket:
            h[-1] = max(h[-1], m1.high[i]); l[-1] = min(l[-1], m1.low[i])
            c[-1] = m1.close[i]; last[-1] = i
        else:
            t.append(bucket); o.append(m1.open[i]); h.append(m1.high[i])
            l.append(m1.low[i]); c.append(m1.close[i]); last.append(i)
    return Bars(t, o, h, l, c), last


def smc_model(params: SmcParams, cfg: dict | None = None) -> dict:
    cache = {}

    def fn(m1w, m5w, m5_key):
        if cache.get("key") != m5_key:  # bias only changes when an M5 bar closes
            cache["key"], cache["bias"] = m5_key, structure_bias(m5w, params.trend_swing_length)
        return find_entry(m1w, cache["bias"], params)

    cfg = cfg or {}
    return {"name": "smc", "fn": fn, "rr": params.reward_risk, "cfg": cfg,
            "hold": cfg.get("max_hold_minutes"), "max_trades": cfg.get("max_trades_per_day")}


def scalp_model(params: ScalpParams, cfg: dict | None = None, name: str = "scalp") -> dict:
    cfg = cfg or {}
    return {"name": name, "fn": lambda m1w, m5w, _k: find_scalp(m1w, m5w, params, name),
            "rr": params.reward_risk, "hold": cfg.get("max_hold_minutes", 15), "cfg": cfg,
            "max_trades": cfg.get("max_trades_per_day")}


def simulate(m1: Bars, params: SmcParams, spread: float, sessions, risk_cfg: dict,
             entry_bars: int = 150, trend_bars: int = 300) -> list[Trade]:
    """SMC only (kept for existing callers)."""
    return simulate_models(m1, [smc_model(params)], spread, sessions, risk_cfg, entry_bars,
                           trend_bars)


def simulate_models(m1: Bars, models: list[dict], spread: float, sessions, risk_cfg: dict,
                    entry_bars: int = 150, trend_bars: int = 300, start: int = 0) -> list[Trade]:
    """Replays the live engine: one position per symbol, models checked in order (SMC first),
    each with its own target, time stop and daily cap. Entries only from bar `start`."""
    m5, m5_last = to_m5(m1)
    default_hold = int(risk_cfg.get("max_hold_minutes", 30))
    max_spread_to_sl = risk_cfg.get("max_spread_to_sl", 0.25)
    max_trades = risk_cfg.get("max_trades_per_day", 6)
    cooldown = risk_cfg.get("loss_cooldown_minutes") or 0
    last_exit = None  # (bar index, side, r) of the last closed trade

    trades: list[Trade] = []
    pos: Trade | None = None
    pos_idx, pos_hold = 0, default_hold
    pending = None
    seen: set[str] = set()
    per_day: dict = {}
    m5_done = 0
    atrs = None

    for t in range(max(entry_bars, 1), len(m1)):
        if pending is not None:  # fill at this bar's open
            sig, model = pending
            pending = None
            buy = sig.side == "buy"
            fill = m1.open[t] + (spread if buy else 0.0)
            sig = sig.repriced(fill, model["rr"])
            if (buy and sig.sl < fill) or (not buy and sig.sl > fill):
                pos = Trade(sig.side, m1.time[t], fill, sig.sl, sig.tp, model=model["name"])
                pos_idx, pos_hold = t, int(model["hold"] or default_hold)

        if pos is not None:
            buy = pos.side == "buy"
            hi = m1.high[t] + (0 if buy else spread)  # shorts exit at the ask
            lo = m1.low[t] + (0 if buy else spread)
            hit_sl = lo <= pos.sl if buy else hi >= pos.sl
            hit_tp = hi >= pos.tp if buy else lo <= pos.tp
            if hit_sl or hit_tp:  # both in one bar -> assume the stop (conservative)
                pos.exit, pos.outcome = (pos.sl, "sl") if hit_sl else (pos.tp, "tp")
            elif t - pos_idx + 1 >= pos_hold:
                pos.exit = m1.close[t] + (0 if buy else spread)
                pos.outcome = "time"
            if pos.exit is not None:
                pos.exit_time = m1.time[t]
                trades.append(pos)
                last_exit = (t, pos.side, pos.r)
                pos = None

        while m5_done < len(m5_last) and m5_last[m5_done] <= t:
            m5_done += 1
        if pos is not None or pending is not None or t < start:
            continue
        close_time = m1.time[t] + timedelta(minutes=1)
        if not in_session(close_time, sessions):
            continue
        m1w = m1.slice(t - entry_bars + 1, t + 1)
        m5w = m5.slice(max(0, m5_done - trend_bars), m5_done)
        day, _ = sast_day_start(close_time)
        ema_dir = strength = None
        local = close_time.astimezone(SAST)
        clock = local.hour * 60 + local.minute
        for model in models:
            sig = model["fn"](m1w, m5w, m5_done)
            if sig is None or sig.setup_key in seen:
                continue
            seen.add(sig.setup_key)
            mcfg = model.get("cfg") or {}
            if last_exit and last_exit[2] < 0 and last_exit[1] == sig.side and \
                    t - last_exit[0] < cooldown:
                continue  # same cooldown as the live engine
            if any(mcfg.get(k) is not None for k in
                   ("require_ema_trend", "max_spread_to_sl", "min_atr_percentile", "max_run_atr",
                    "min_trend_atr", "hours")):
                if ema_dir is None:
                    ema_dir = ema_trend_dir(m5w)
                    strength = trend_strength(m5w)
                pct = None
                if mcfg.get("min_atr_percentile") is not None:
                    if atrs is None:
                        atrs = atr_series(m1.high, m1.low, m1.close)
                    pct = atr_percentile(atrs[max(0, t - ATR_LOOKBACK): t + 1])
                if atrs is None:
                    atrs = atr_series(m1.high, m1.low, m1.close)
                run = run_atr(m1.close[max(0, t - 15): t + 1], atrs[t])
                if check(mcfg, sig.side, sig.risk, ema_dir=ema_dir, spread=spread, atr_pct=pct,
                         run=run, strength=strength, clock=clock):
                    continue  # same filters as the live engine (signals/filters.py)
            if per_day.get(day, 0) >= max_trades or spread > max_spread_to_sl * sig.risk:
                continue
            if model["max_trades"] is not None and \
                    per_day.get((day, model["name"]), 0) >= model["max_trades"]:
                continue
            per_day[day] = per_day.get(day, 0) + 1
            per_day[(day, model["name"])] = per_day.get((day, model["name"]), 0) + 1
            pending = (sig, model)
            break
    return trades


def report(trades: list[Trade]) -> str:
    if not trades:
        return "No trades."
    rs = [tr.r for tr in trades]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    equity = peak = dd = 0.0
    for r in rs:
        equity += r
        peak = max(peak, equity)
        dd = min(dd, equity - peak)
    pf = sum(wins) / -sum(losses) if losses and sum(losses) < 0 else float("inf")
    by = {k: sum(1 for tr in trades if tr.outcome == k) for k in ("tp", "sl", "time")}
    return (f"Trades {len(rs)} | win rate {len(wins) / len(rs):.1%} | "
            f"net {sum(rs):+.2f}R | avg {sum(rs) / len(rs):+.3f}R | PF {pf:.2f} | "
            f"max DD {dd:.2f}R | exits TP {by['tp']} SL {by['sl']} time {by['time']}")


def report_by_model(trades: list[Trade]) -> list[str]:
    names = sorted({t.model for t in trades})
    lines = [f"  {n:<6} {report([t for t in trades if t.model == n])}" for n in names]
    if len(names) > 1:
        lines.append(f"  {'all':<6} {report(trades)}")
    return lines or ["  No trades."]


def model_cfgs(cfg: dict) -> tuple[dict, dict]:
    """(smc, scalp) settings as the live engine merges them."""
    strategies = cfg.get("strategies") or {}
    return ({**(cfg.get("strategy") or {}), **(strategies.get("smc") or {})},
            strategies.get("scalp") or {})


def walk_forward(m1: Bars, cfg: dict, spread: float, sessions, train_frac: float = 2 / 3):
    """Tune scalp on the first part, then test everything on the untouched rest."""
    strat = cfg.get("strategy", {})
    smc_cfg, scalp_cfg = model_cfgs(cfg)
    risk_cfg = cfg.get("risk", {})
    eb, tb = strat.get("entry_bars", 150), strat.get("trend_bars", 300)
    split = int(len(m1) * train_frac)
    train = m1.slice(0, split)
    base = ScalpParams.from_cfg(scalp_cfg)

    grid = []
    for rr in (1.0, 1.2, 1.5):
        for pb in (4, 6, 8):
            p = replace(base, reward_risk=rr, pullback_bars=pb)
            tr = simulate_models(train, [scalp_model(p, scalp_cfg)], spread, sessions, risk_cfg, eb, tb)
            net = sum(t.r for t in tr)
            grid.append((net if len(tr) >= 10 else float("-inf"), rr, pb, len(tr), net))
    grid.sort(reverse=True)
    _, rr, pb, n, net = grid[0]
    best = replace(base, reward_risk=rr, pullback_bars=pb)

    out = [f"Train {train.time[0]:%d %b} – {train.time[-1]:%d %b} ({split} bars). "
           f"Best scalp: reward_risk {rr}, pullback_bars {pb} ({n} trades, {net:+.2f}R)",
           f"Test  {m1.time[split]:%d %b} – {m1.time[-1]:%d %b} (untouched):"]
    smc = smc_model(SmcParams.from_cfg(strat), smc_cfg)
    for label, models in (("SMC alone", [smc]),
                          ("scalp alone (tuned)", [scalp_model(best, scalp_cfg)]),
                          ("SMC + scalp (tuned)", [smc_model(SmcParams.from_cfg(strat), smc_cfg),
                                                   scalp_model(best, scalp_cfg)])):
        tr = simulate_models(m1, models, spread, sessions, risk_cfg, eb, tb, start=split)
        out.append(f" {label}:")
        out += report_by_model(tr)
    return out, best


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--symbol", required=True, help="base name from config, e.g. XAUUSD")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--csv")
    src.add_argument("--api", action="store_true")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--utc-offset", type=float, help="hours the CSV times are ahead of UTC")
    ap.add_argument("--spread", type=float, help="price units; default from config")
    ap.add_argument("--trades-csv", help="write every simulated trade here")
    ap.add_argument("--strategy", default="smc",
                    help="a model name from config (smc, scalp, btc_scalp...), or 'all'/'both'")
    ap.add_argument("--include-signal-only", action="store_true",
                    help="also test models whose enabled_symbols leave out this symbol")
    ap.add_argument("--walk-forward", action="store_true",
                    help="tune scalp on the first 2/3, test all on the last 1/3")
    args = ap.parse_args(argv)

    cfg = load_config()
    offset = 0  # CSV times are UTC; MT5 exports may need --utc-offset
    if args.csv:
        m1 = load_csv(args.csv, args.utc_offset if args.utc_offset is not None else offset)
    else:
        from config.settings import exness_credentials
        from exness.api import ExnessApi
        client = ExnessApi(**exness_credentials())  # read-only use
        client.connect()
        end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        m1 = client.history(client.resolve_symbol(args.symbol), "M1",
                            end - timedelta(days=args.days), end)

    sym_cfg = (cfg.get("symbols") or {}).get(args.symbol, {}) or {}
    spread = args.spread if args.spread is not None else \
        cfg.get("backtest", {}).get("spread", {}).get(args.symbol, 0.0)
    strat = cfg.get("strategy", {})
    sessions = sym_cfg.get("sessions", "always")
    print(f"{args.symbol}: {len(m1)} M1 bars, spread {spread}")
    if args.walk_forward:
        lines, _ = walk_forward(m1, cfg, spread, sessions)
        print("\n".join(lines))
        return
    models = []
    for name, kind, mcfg in strategy_models(cfg):
        if args.strategy not in (name, "both", "all"):
            continue
        if mcfg.get("symbols") is not None and args.symbol not in mcfg["symbols"]:
            continue  # this model doesn't run on the symbol at all
        if args.strategy != name and not mcfg.get("enabled", name == "smc"):
            continue
        only = mcfg.get("enabled_symbols")
        if only is not None and args.symbol not in only and not args.include_signal_only:
            print(f"({name} only logs signals on {args.symbol}; --include-signal-only tests it anyway)")
            continue
        models.append(smc_model(SmcParams.from_cfg(strat), mcfg) if kind == "smc" else
                      scalp_model(ScalpParams.from_cfg(mcfg), mcfg, name))
    trades = simulate_models(m1, models, spread, sessions, cfg.get("risk", {}),
                             strat.get("entry_bars", 150), strat.get("trend_bars", 300))
    if args.strategy == "smc":
        print(report(trades))
    else:
        print("\n".join(report_by_model(trades)))
    if args.trades_csv:
        with open(args.trades_csv, "w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["model", "side", "entry_time", "entry", "sl", "tp", "exit_time", "exit",
                        "outcome", "r"])
            for tr in trades:
                w.writerow([tr.model, tr.side, tr.entry_time.isoformat(), tr.entry, tr.sl, tr.tp,
                            tr.exit_time.isoformat(), tr.exit, tr.outcome, round(tr.r, 3)])


if __name__ == "__main__":
    main()
