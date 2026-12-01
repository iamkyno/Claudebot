"""One pass of the bot: sync closed trades, then scan each symbol on a fresh M1 close."""

from __future__ import annotations

import bisect
import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config.settings import strategy_models
from execution.executor import ModeError
from exness.api import OrderNotAccepted
from risk.guard import (SAST, Context, Decision, RiskGuard, fixed_lot, in_session, lot_size,
                        sast_day_start)
from signals.filters import (atr_percentile, atr_series, check, ema_trend_dir, ordinal, run_atr,
                             trend_strength)
from signals.scalp import ScalpParams, find_scalp
from signals.scalp import trend as scalp_trend
from signals.smc import SmcParams, find_entry, structure_bias

log = logging.getLogger(__name__)

# An unconfirmed order is linked to a trade only if it opened this close to the send time
# (either side, as the Mac's clock and the server's can differ)...
MATCH_WINDOW = timedelta(seconds=60)
# ...and, with no operation ID, counts as not placed only if nothing has opened by then.
CONFIRM_WAIT = timedelta(minutes=5)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Engine:
    def __init__(self, cfg: dict, client, executor, journal, notifier, root: Path | None = None,
                 now=_utcnow):
        self.cfg, self.client, self.executor = cfg, client, executor
        self.journal, self.notifier, self.now = journal, notifier, now
        self.mode = executor.mode
        self.params = SmcParams.from_cfg(cfg.get("strategy"))
        self.strategy = cfg.get("strategy", {})
        self.risk_cfg = cfg.get("risk", {})
        self.guard = RiskGuard(self.risk_cfg, root)
        self.sessions = {}
        self.symbols = {}
        for base, scfg in (cfg.get("symbols") or {}).items():
            name = client.resolve_symbol(base)
            self.symbols[base] = name
            self.sessions[name] = (scfg or {}).get("sessions", "always")
        self.models = self._load_models(cfg)
        self.holds = {m["name"]: m["hold"] for m in self.models}
        self.max_hold = max(self.holds.values(), default=timedelta(minutes=30))
        # Symbols where a model that trades there needs the 24h volatility percentile
        self._needs_atr = {n for n in self.symbols.values() if any(
            m["cfg"].get("min_atr_percentile") is not None
            and self._runs_on(m, n)
            and (m["trade_symbols"] is None or n in m["trade_symbols"]) for m in self.models)}
        self._hist: dict[str, dict] = {}
        self._last_bar: dict[str, datetime] = {}
        self._m5: dict[str, tuple[datetime, object]] = {}
        self._loss_alerted_day = None
        self._stuck_alerted: set[int] = set()
        self.root = root
        self.symbol_status: dict[str, dict] = {}
        self.last_error: dict | None = None
        self.write_status(now())
        log.info(f"Trading {', '.join(self.symbols.values())} in {self.mode} mode")

    def _load_models(self, cfg: dict) -> list[dict]:
        """Entry models. SMC settings live under `strategy:`; switches, the scalp model and
        scalp variants (type: scalp, e.g. btc_scalp) under `strategies:`."""
        default_hold = self.risk_cfg.get("max_hold_minutes", 30)
        models = []
        for name, kind, mcfg in strategy_models(cfg):
            if not mcfg.get("enabled", name == "smc"):
                continue
            if kind == "smc":
                models.append({"name": name, "kind": kind, "fn": lambda m1, m5: find_entry(
                    m1, structure_bias(m5, self.params.trend_swing_length), self.params),
                    "rr": self.params.reward_risk, "cfg": mcfg})
            else:
                sp = ScalpParams.from_cfg(mcfg)
                models.append({"name": name, "kind": kind, "params": sp, "cfg": mcfg,
                               "rr": sp.reward_risk, "fn": lambda m1, m5, sp=sp, name=name:
                               find_scalp(m1, m5, sp, name)})
        for m in models:
            m["hold"] = timedelta(minutes=m["cfg"].get("max_hold_minutes", default_hold))
            m["max_trades"] = m["cfg"].get("max_trades_per_day")
            for key, field in (("trade_symbols", "enabled_symbols"), ("run_symbols", "symbols")):
                only = m["cfg"].get(field)
                m[key] = None if only is None else {self.symbols.get(b, b) for b in only}
        return models

    @staticmethod
    def _runs_on(model: dict, name: str) -> bool:
        """`symbols:` limits where a model runs at all; `enabled_symbols:` where it trades."""
        return model["run_symbols"] is None or name in model["run_symbols"]

    def _bar_due(self, name: str, now: datetime) -> bool:
        last = self._last_bar.get(name)
        return last is None or now >= last + timedelta(minutes=2, seconds=2)

    def run_once(self):
        now = self.now()
        due = any(self._bar_due(n, now) for n in self.symbols.values())
        if not due and not (self.mode != "dry-run" and (
                self.journal.open_orders(self.mode) or self.journal.pending_orders(self.mode))):
            self.write_status(now)  # heartbeat only; no API calls this pass
            return
        equity = self.client.account().equity
        day, day_start_utc = sast_day_start(now)
        start_equity = self.journal.day_start_equity(day, self.mode, equity)
        self._check_pending(now)  # first, so a trade it finds is synced in this pass
        self._sync_positions(now)
        for name in self.symbols.values():
            try:
                self._scan(name, now, equity, start_equity, day_start_utc)
            except Exception as e:
                log.exception(f"{name}: scan failed")
                self.record_error(f"{name}: {e}")
        self.write_status(now, equity, start_equity, day_start_utc)

    # --- dashboard status --------------------------------------------------------------
    def record_error(self, message: str):
        self.last_error = {"time": self.now().isoformat(), "message": message[:500]}

    def write_status(self, now, equity=None, start_equity=None, day_start_utc=None):
        """logs/status.json, read by the dashboard. Written atomically; never raises."""
        if self.root is None:
            return
        try:
            prev = {}
            path = self.root / "logs" / "status.json"
            path.parent.mkdir(exist_ok=True)
            if equity is None and path.exists():
                prev = json.loads(path.read_text(encoding="utf-8"))
            data = {
                "heartbeat": now.isoformat(), "mode": self.mode, "pid": os.getpid(),
                "account_id": str(getattr(self.client, "account_id", "")),
                "equity": equity if equity is not None else prev.get("equity"),
                "day_start_equity": start_equity if start_equity is not None
                else prev.get("day_start_equity"),
                "trades_today": self.journal.orders_since(self.mode, day_start_utc)
                if day_start_utc else prev.get("trades_today"),
                "symbols": self.symbol_status, "last_error": self.last_error,
                "risk": {k: self.risk_cfg.get(k) for k in (
                    "risk_per_trade_pct", "max_lots_per_trade", "max_trades_per_day",
                    "max_daily_loss_pct", "max_daily_loss_usd", "max_hold_minutes",
                    "sizing", "fixed_lots", "max_risk_usd")},
                "models": [m["name"] for m in self.models],
            }
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, default=str), encoding="utf-8")
            os.replace(tmp, path)
        except Exception:
            log.debug("status write failed", exc_info=True)

    # --- orders whose result is unknown ----------------------------------------------
    def _check_pending(self, now: datetime):
        """Find out what happened to unconfirmed orders. Only reads; never resends."""
        if self.mode == "dry-run":
            return
        for order in self.journal.pending_orders(self.mode):
            try:
                self._check_order(order, now)
            except Exception as e:  # still pending, so its symbol stays blocked
                log.warning(f"{order['symbol']}: couldn't check order #{order['id']}: {e}")
                self.record_error(f"{order['symbol']}: couldn't check order #{order['id']}: {e}")

    def _check_order(self, order, now: datetime):
        oid, name, op = order["id"], order["symbol"], order["operation_id"]
        status = self.client.operation_status(op) if op else None
        if status in ("rejected", "failed"):
            self._not_placed(order, f"Exness: {status}")
            return
        sent = datetime.fromisoformat(order["opened_at"])
        known = set(json.loads(order["known_tickets"] or "[]")) | self.journal.tickets(self.mode)
        found = self.client.find_opened(name, order["side"], sent - MATCH_WINDOW,
                                        sent + CONFIRM_WAIT, known)
        if len(found) == 1 and status != "pending":
            t = found[0]
            if abs(t.volume - order["volume"]) < 1e-9 and abs(t.created - sent) <= MATCH_WINDOW:
                if self.journal.confirm_order(oid, t.ticket, "confirmed by a later check",
                                              t.price, t.volume, t.created):
                    log.info(f"{name}: order #{oid} was placed, ticket {t.ticket}")
                    self.notifier.send(f"{name}: unconfirmed order #{oid} was placed "
                                       f"(ticket {t.ticket}). The bot is tracking it.")
                return
        if now - sent <= CONFIRM_WAIT:
            return
        if not found and not op:
            self._not_placed(order, "no matching trade found on Exness")
        elif oid not in self._stuck_alerted:
            self._stuck_alerted.add(oid)
            seen = ", ".join(str(t.ticket) for t in found) or "none"
            msg = (f"{name}: can't tell what happened to order #{oid} (status: "
                   f"{status or 'unknown'}, possible tickets: {seen}). New {name} trades stay "
                   "blocked. Check Exness, then run: python -m journal.resolve")
            log.error(msg)
            self.record_error(msg)
            self.notifier.send(msg)

    def _not_placed(self, order, why: str):
        if self.journal.reject_order(order["id"], why):
            log.info(f"{order['symbol']}: order #{order['id']} wasn't placed: {why}")
            self.notifier.send(f"{order['symbol']}: unconfirmed order #{order['id']} wasn't "
                               f"placed ({why}). New trades are allowed again.")

    # --- open/closed position upkeep -----------------------------------------------
    def _sync_positions(self, now: datetime):
        if self.mode == "dry-run":
            return
        live = {p.ticket: p for p in self.client.positions()}
        for order in self.journal.open_orders(self.mode):
            pos = live.get(order["ticket"])
            if pos is not None:
                opened = datetime.fromisoformat(order["opened_at"])
                hold = self.holds.get(order["strategy"], self.max_hold)
                if now - opened >= hold:
                    res = self.executor.close(pos)
                    log.info(f"{order['symbol']}: {order['strategy']} time stop after {hold} "
                             f"-> {res.message}")
                continue
            closed = self.client.closed_result(order["ticket"],
                                               datetime.fromisoformat(order["opened_at"]))
            if closed:
                self.journal.close_order(order["id"], closed.exit_time, closed.exit_price,
                                         closed.profit)
                self.notifier.trade_closed(self.mode, order["symbol"], closed.profit,
                                           order["strategy"])

    def _open_count(self, name: str, now: datetime) -> int:
        if self.mode == "dry-run":  # treat a dry-run trade as open for max_hold minutes
            return self.journal.orders_since(self.mode, now - self.max_hold, name)
        return len(self.client.positions(name))

    # --- signal -> order -----------------------------------------------------------
    def _scan(self, name, now, equity, start_equity, day_start_utc):
        last = self._last_bar.get(name)
        if not self._bar_due(name, now):
            return  # next M1 bar hasn't closed yet: save the API calls
        m1 = self.client.rates(name, "M1", self.strategy.get("entry_bars", 150))
        if len(m1) == 0 or last == m1.time[-1]:
            return
        self._last_bar[name] = m1.time[-1]

        m5_key = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        cached = self._m5.get(name)
        if cached and cached[0] == m5_key:
            m5 = cached[1]  # bias only changes when an M5 bar closes
        else:
            m5 = self.client.rates(name, "M5", self.strategy.get("trend_bars", 300))
            self._m5[name] = (m5_key, m5)
        bias = structure_bias(m5, self.params.trend_swing_length)
        atr_pct = self._atr_pct(name, m1, now) if name in self._needs_atr else None
        local = now.astimezone(SAST)
        market = {"ema_dir": ema_trend_dir(m5), "atr_pct": atr_pct,
                  "run": run_atr(m1.close, atr_series(m1.high, m1.low, m1.close)[-1]),
                  "strength": trend_strength(m5), "clock": local.hour * 60 + local.minute}
        models = [m for m in self.models if self._runs_on(m, name)]
        closed_at = (m1.time[-1] + timedelta(minutes=1)).astimezone(SAST).strftime("%H:%M")
        session = in_session(now, self.sessions[name])
        found = {}
        for m in models:
            try:
                found[m["name"]] = m["fn"](m1, m5)
            except Exception as e:  # one model's bug must not stop the other
                log.exception(f"{name}: {m['name']} model failed")
                self.record_error(f"{name} {m['name']}: {e}")
                found[m["name"]] = None
        states = {k: ("SETUP " + v.side.upper() if v else "no setup") for k, v in found.items()}
        status = " | ".join(f"{k}: {v}" for k, v in states.items()) or "no models enabled"
        if not session:
            status += " (outside trading hours)"
        trend_txt = f"M5 bias {bias or 'none'}"
        scalps = [m for m in models if m["kind"] == "scalp"]
        if scalps:
            trend_txt += f", EMA trend {scalp_trend(m5, scalps[0]['params']) or 'none'}"
        if atr_pct is not None:
            trend_txt += f", volatility {ordinal(atr_pct)} percentile"
        log.info(f"{name:<7} M1 {closed_at} SAST close {m1.close[-1]:.6g} | {trend_txt} | "
                 f"equity {equity:.2f} | {status}")
        self.symbol_status[name] = {"bar": closed_at, "close": m1.close[-1], "bias": bias,
                                    "status": status, "models": states, "in_session": session,
                                    "closes": [round(c, 6) for c in m1.close[-60:]]}
        for m in models:  # SMC first: its trade fills the symbol's one open slot
            sig = found.get(m["name"])
            if sig is not None:
                self._handle(name, m, sig, now, equity, start_equity, day_start_utc, market)

    def _atr_pct(self, name: str, m1, now: datetime) -> float | None:
        """Volatility percentile over ~24h of M1 bars. The history is loaded once (and again
        after a gap, e.g. a weekend or the Mac sleeping), then extended from the candles
        each scan already fetched."""
        h = self._hist.get(name)
        if h is None or m1.time[0] > h["t"][-1] + timedelta(minutes=1):
            try:
                back = self.client.history(name, "M1", now - timedelta(days=4), m1.time[0])
                h = {"t": list(back.time), "h": list(back.high), "l": list(back.low),
                     "c": list(back.close)}
            except Exception as e:
                log.warning(f"{name}: couldn't load M1 history for the volatility filter: {e}")
                h = {"t": [], "h": [], "l": [], "c": []}
            self._hist[name] = h
        cut = bisect.bisect_left(h["t"], m1.time[0])
        for key, src in (("t", m1.time), ("h", m1.high), ("l", m1.low), ("c", m1.close)):
            del h[key][cut:]
            h[key].extend(src)
            del h[key][:-1700]
        return atr_percentile(atr_series(h["h"], h["l"], h["c"]))

    def _cooldown(self, name: str, side: str, now: datetime) -> str:
        """No new trade in the direction that just lost on this symbol, for a while."""
        minutes = self.risk_cfg.get("loss_cooldown_minutes")
        if not minutes:
            return ""
        last = self.journal.last_closed(self.mode, name)
        if last is None or last["profit"] is None or last["profit"] >= 0 or last["side"] != side:
            return ""
        ago = now - datetime.fromisoformat(last["closed_at"])
        if ago < timedelta(minutes=minutes):
            return (f"cooldown: a {side} lost {int(ago.total_seconds() // 60)} min ago "
                    f"(waiting {minutes} min)")
        return ""

    def _size(self, sig, spec, equity) -> tuple[float, str]:
        r = self.risk_cfg
        if r.get("sizing", "percent") == "fixed":
            return fixed_lot(sig.entry, sig.sl, spec, r.get("fixed_lots", 0.01), r.get("max_risk_usd"))
        lots = lot_size(equity, r.get("risk_per_trade_pct", 0.5), sig.entry, sig.sl, spec,
                        r.get("max_lots_per_trade"))
        return lots, "" if lots > 0 else "risk budget below the minimum lot"

    def _handle(self, name, model, sig, now, equity, start_equity, day_start_utc,
                market: dict | None = None):
        sid = self.journal.record_signal(self.mode, name, sig, now)
        if sid is None:
            return  # setup already handled
        tag = model["name"]
        if model["trade_symbols"] is not None and name not in model["trade_symbols"]:
            self.journal.set_decision(sid, "signal-only", f"{tag} isn't enabled for trading on {name}")
            log.info(f"{name}: {tag} {sig.side} signal logged only (not enabled for this symbol)")
            return

        pending = self.journal.pending_orders(self.mode, name)
        why = (f"order #{pending[0]['id']} is still unconfirmed" if pending
               else self._cooldown(name, sig.side, now))
        if why:
            self.journal.set_decision(sid, "blocked", why)
            log.info(f"{name}: {tag} {sig.side} signal skipped: {why}")
            return
        bid, ask, _ = self.client.tick(name)
        why = check(model["cfg"], sig.side, sig.risk, spread=ask - bid, **(market or {}))
        if why:
            self.journal.set_decision(sid, "blocked", why)
            log.info(f"{name}: {tag} {sig.side} signal skipped: {why}")
            return
        sig = sig.repriced(ask if sig.side == "buy" else bid, model["rr"])
        spec = self.client.spec(name)
        ctx = Context(now, bid, ask, equity, start_equity,
                      self.journal.orders_since(self.mode, day_start_utc),
                      self._open_count(name, now), tag,
                      self.journal.orders_since(self.mode, day_start_utc, strategy=tag),
                      model["max_trades"])
        decision = self.guard.evaluate(sig, ctx, self.sessions[name], spec)
        volume = 0.0
        if decision.ok:
            volume, why = self._size(sig, spec, equity)
            if volume <= 0:
                decision = Decision(False, why)
        if not decision.ok:
            self.journal.set_decision(sid, "blocked", decision.reason)
            log.info(f"{name}: {tag} {sig.side} signal blocked: {decision.reason}")
            if self.guard.daily_loss_hit(ctx) and self._loss_alerted_day != day_start_utc:
                self._loss_alerted_day = day_start_utc
                self.notifier.send("Daily loss limit hit — no new trades until SAST midnight.")
            return

        oid = None

        def on_send(known):
            nonlocal oid
            oid = self.journal.begin_order(sid, self.mode, name, sig.side, volume, sig.entry,
                                           sig.sl, sig.tp, self.now(), tag, known)

        def on_ack(operation_id):
            try:
                self.journal.set_operation(oid, operation_id)
            except sqlite3.Error:  # already sent: keep waiting for the result
                log.exception(f"{name}: couldn't save operation {operation_id} "
                              f"for order #{oid}")

        try:
            res = self.executor.place(name, sig.side, volume, sig.sl, sig.tp, sig.entry,
                                      comment=f"{tag}#{sid}", on_send=on_send, on_ack=on_ack)
        except ModeError as e:
            self.journal.set_decision(sid, "refused", str(e))
            log.error(str(e))
            self.notifier.send(f"Order refused: {e}")
            return
        except Exception as e:  # API/network error: record it, don't lose the signal
            if oid is not None and not isinstance(e, OrderNotAccepted):
                log.exception(f"{name}: order #{oid} unconfirmed")
                self.record_error(f"{name}: order #{oid} unconfirmed, checking Exness: {e}")
                self.notifier.send(f"{name} {tag} order #{oid} is unconfirmed: {e}\n"
                                   f"It may be open, so don't place it again. New {name} trades "
                                   "are blocked while the bot checks Exness.")
                self.journal.set_decision(sid, "unconfirmed", str(e))
                return
            log.exception(f"{name}: order failed")
            if oid is None:
                self.journal.set_decision(sid, "failed", str(e))
            else:
                self.journal.reject_order(oid, str(e))
            self.notifier.send(f"{name} {tag} order failed: {e}")
            return
        if not res.ok:
            if oid is None:
                self.journal.set_decision(sid, "failed", res.message)
            else:
                self.journal.reject_order(oid, res.message)
            self.notifier.send(f"{name} {tag} order failed: {res.message}")
            return
        if oid is None:  # dry run: nothing was sent
            self.journal.set_decision(sid, "placed", res.message)
            self.journal.record_order(sid, self.mode, name, sig.side, res.volume,
                                      res.price or sig.entry, sig.sl, sig.tp, res.ticket, now, tag)
        else:
            self.journal.confirm_order(oid, res.ticket, res.message, res.price, res.volume)
        self.notifier.trade_opened(self.mode, name, sig.side, res.volume, res.price or sig.entry,
                                   sig.sl, sig.tp, sig.reason, tag)
