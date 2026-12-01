"""Orders whose result is unknown: never resent, never lost, and their symbol stays blocked."""

import json
import socket
import sqlite3
import urllib.error
from datetime import timedelta

import pytest
from conftest import LONG_SETUP, T0, FakeClient, make_bars, uptrend_m5
from test_api import NOW, FakeExness, _api
from test_engine import CFG

from bot.engine import Engine
from bot.notifier import Notifier
from execution.executor import LiveExecutor
from exness.api import ExnessApiError, OpenedTrade, OrderNotAccepted
from journal import resolve
from journal.store import Journal

SENT = T0 + timedelta(minutes=19)
NAME = "XAUUSDm"


# --- API client ------------------------------------------------------------------------

def _order(api, **kw):
    return api.market_order(NAME, "buy", 0.05, 1995, 2010, **kw)


def _replace(fake, match, answer):
    orig = fake.route

    def route(method, host, path, query, body):
        if match(method, path):
            return answer()
        return orig(method, host, path, query, body)

    fake.route = route


def _raise(e):
    def f():
        raise e
    return f


def _posts(fake):
    return sum(c[0] == "POST" for c in fake.calls)


def test_callbacks_run_around_the_send():
    fake, seen = FakeExness(), []
    api = _api(fake, trading=True)
    _order(api, on_send=lambda known: seen.append((known, _posts(fake))),
           on_ack=lambda op: seen.append((op, _posts(fake))))
    assert seen == [([], 0), ("9", 1)]


def test_nothing_is_sent_if_it_cant_be_saved():
    fake = FakeExness()
    api = _api(fake, trading=True)
    with pytest.raises(sqlite3.OperationalError):
        _order(api, on_send=lambda known: _raise(sqlite3.OperationalError("disk I/O error"))())
    assert _posts(fake) == 0


@pytest.mark.parametrize("status,refused", [(400, True), (403, True), (429, True),
                                            (408, False), (409, False), (500, False), (503, False)])
def test_only_clear_refusals_count_as_not_accepted(status, refused):
    fake = FakeExness()
    api = _api(fake, trading=True)
    _replace(fake, lambda m, p: m == "POST", lambda: fake.ok({"code": 1}, status))
    with pytest.raises(ExnessApiError) as e:
        _order(api)
    assert isinstance(e.value, OrderNotAccepted) == refused and _posts(fake) == 1


@pytest.mark.parametrize("reason,refused", [(socket.gaierror(8, "dns"), True),
                                            (ConnectionRefusedError(61, "refused"), True),
                                            (ConnectionResetError(54, "reset"), False),
                                            (socket.timeout("timed out"), False)])
def test_connection_errors(reason, refused):
    fake = FakeExness()
    api = _api(fake, trading=True)
    _replace(fake, lambda m, p: m == "POST", _raise(urllib.error.URLError(reason)))
    with pytest.raises(OrderNotAccepted if refused else urllib.error.URLError):
        _order(api)
    assert _posts(fake) == 1


def test_refused_status_check_doesnt_mean_the_order_was_refused():
    fake = FakeExness()
    api = _api(fake, trading=True)
    _replace(fake, lambda m, p: "/operations/" in p, lambda: fake.ok({"code": 1}, 403))
    with pytest.raises(ExnessApiError) as e:
        _order(api)
    assert not isinstance(e.value, OrderNotAccepted)


def test_still_pending_is_not_a_failure():
    fake = FakeExness()
    api = _api(fake, trading=True)
    api.order_timeout = -1
    with pytest.raises(ExnessApiError, match="still pending"):
        _order(api)


def test_operation_status():
    fake = FakeExness()
    api = _api(fake)
    assert api.operation_status("9") == "pending"
    _replace(fake, lambda m, p: "/operations/" in p, lambda: fake.ok({"code": 1}, 404))
    assert api.operation_status("9") is None


def _find(api, known=()):
    return api.find_opened(NAME, "buy", NOW - timedelta(minutes=1), NOW + timedelta(minutes=5),
                           set(known))


def _deals(fake, items, **page):
    _replace(fake, lambda m, p: p.endswith("/deals"),
             lambda: fake.ok({"items": [{"deal": d} for d in items], "has_more": False, **page}))


def _deal(**kw):
    return {"deal_id": "1", "type": "open", "position_id": "777", "instrument": NAME,
            "direction": "buy", "volume": "0.05", "price": "2000.2",
            "create_time": "2026-11-24T10:00:31Z", **kw}


def test_find_opened_sees_open_and_already_closed_trades_once():
    fake = FakeExness()
    api = _api(fake, trading=True)
    _deals(fake, [_deal(), _deal(position_id="778"), _deal(position_id="1", direction="sell"),
                  _deal(position_id="2", instrument="BTCUSDm"), _deal(position_id="3", type="close"),
                  _deal(position_id="4", create_time="2026-11-24T09:00:00Z")])
    assert [t.ticket for t in _find(api)] == [777, 778]
    fake.positions.append({"position_id": "777", "direction": "buy", "instrument": NAME,
                           "state": "open", "volume": "0.02", "initial_volume": "0.05",
                           "open_price": "2000.2", "create_time": "2026-11-24T10:00:31Z"})
    trades = {t.ticket: t for t in _find(api)}
    assert set(trades) == {777, 778} and trades[777].volume == 0.05
    assert [t.ticket for t in _find(api, known=[777])] == [778]
    assert "deal_type=open" in fake.calls[-1][3]


def test_find_opened_never_treats_incomplete_history_as_none():
    for items, page in (([], {"has_more": True}), ([], {"has_more": True, "next_cursor": "x"}),
                        ([_deal(position_id=None)], {})):
        fake = FakeExness()
        api = _api(fake)
        _deals(fake, items, **page)
        with pytest.raises(ExnessApiError):
            _find(api)


# --- engine ----------------------------------------------------------------------------

class Alerts(Notifier):
    def __init__(self):
        super().__init__(False)
        self.sent = []

    def send(self, text):
        self.sent.append(text)


class Bot:
    """A live engine whose order is sent, then fails with `error`."""

    def __init__(self, tmp_path, error=None, op=None, db=":memory:"):
        self.client = FakeClient(make_bars(LONG_SETUP), uptrend_m5())
        self.now, self.alerts, self.sends = SENT, Alerts(), 0
        self.journal, self.root = Journal(db), tmp_path

        def market_order(*a, on_send=None, on_ack=None):
            on_send([5])
            self.sends += 1
            if op:
                on_ack(op)
            raise error or socket.timeout("The read operation timed out")

        self.client.market_order = market_order
        self.start()

    def start(self):
        self.eng = Engine(CFG, self.client, LiveExecutor(self.client, CFG), self.journal,
                          self.alerts, root=self.root, now=lambda: self.now)

    def run(self, after=None):
        if after is not None:
            self.now = SENT + after
        self.eng.run_once()

    def order(self):
        return self.journal.db.execute("SELECT * FROM orders").fetchone()

    def decision(self):
        return self.journal.db.execute("SELECT decision FROM signals").fetchone()[0]

    def trade(self, ticket=777, volume=None, after=1):
        return OpenedTrade(ticket, 103.1, volume or self.order()["volume"],
                           SENT + timedelta(seconds=after))


def test_timeout_is_saved_and_counts_as_a_trade(tmp_path):
    bot = Bot(tmp_path, op="9")
    bot.run()
    o = bot.order()
    assert (o["status"], o["operation_id"], json.loads(o["known_tickets"])) == ("pending", "9", [5])
    assert bot.decision() == "unconfirmed" and "don't place it again" in bot.alerts.sent[-1]
    assert bot.journal.orders_since("live", T0) == 1


def test_clear_refusal_is_failed_and_doesnt_block(tmp_path):
    bot = Bot(tmp_path, error=OrderNotAccepted("HTTP 400", 400))
    bot.run()
    assert bot.order() is None and bot.decision() == "failed"


def test_new_signals_are_blocked_after_a_restart_and_nothing_is_resent(tmp_path):
    db = tmp_path / "journal.db"
    bot = Bot(tmp_path, db=db)
    bot.run()
    bot.journal.db.execute("UPDATE signals SET setup_key='older'")  # the same setup is now new
    bot.journal.db.commit()
    bot.journal.db.close()
    bot.journal = Journal(db)
    bot.start()
    bot.run(timedelta(seconds=10))
    rows = bot.journal.db.execute("SELECT decision, note FROM signals ORDER BY id").fetchall()
    assert rows[1]["decision"] == "blocked" and "still unconfirmed" in rows[1]["note"]
    assert bot.sends == 1 and bot.order()["status"] == "pending"


def test_open_trade_is_found_tracked_and_time_stopped(tmp_path):
    bot = Bot(tmp_path)
    bot.run()
    t = bot.trade()
    bot.client.found = [t]
    pos = type("P", (), {"ticket": 777, "symbol": NAME, "type": "buy", "volume": t.volume})()
    bot.client.open_positions = [pos]
    bot.run(timedelta(seconds=5))
    o = bot.order()
    assert (o["status"], o["ticket"], o["price"]) == ("open", 777, 103.1)
    assert o["opened_at"] == t.created.isoformat() and bot.decision() == "placed"
    bot.run(timedelta(minutes=31))
    assert bot.client.open_positions == []


def test_trade_that_already_closed_gets_its_result(tmp_path):
    bot = Bot(tmp_path)
    bot.run()
    bot.client.found = [bot.trade()]
    bot.run(timedelta(seconds=5))
    assert bot.order()["status"] == "closed" and bot.order()["profit"] == 12.5


def test_not_placed_only_after_the_wait(tmp_path):
    bot = Bot(tmp_path)
    bot.run()
    bot.run(timedelta(minutes=5))
    assert bot.order()["status"] == "pending"
    bot.run(timedelta(minutes=5, seconds=1))
    assert bot.order() is None and bot.decision() == "failed"


def test_failed_check_never_counts_as_not_placed(tmp_path):
    bot = Bot(tmp_path)
    bot.run()
    bot.client.find_opened = lambda *a: _raise(socket.timeout("timed out"))()
    bot.run(timedelta(hours=2))
    assert bot.order()["status"] == "pending"
    assert "couldn't check order" in bot.eng.last_error["message"]


def test_operation_rejected(tmp_path):
    bot = Bot(tmp_path, op="9")
    bot.run()
    bot.client.op_status = "rejected"
    bot.run(timedelta(seconds=5))
    assert bot.order() is None and bot.decision() == "failed"


@pytest.mark.parametrize("status", ["pending", "confirmed", None])
def test_accepted_order_with_no_trade_found_stays_blocked(tmp_path, status):
    bot = Bot(tmp_path, op="9")
    bot.run()
    bot.client.op_status = status
    for hours in (1, 30):
        bot.run(timedelta(hours=hours))
    assert bot.order()["status"] == "pending"
    assert sum("journal.resolve" in s for s in bot.alerts.sent) == 1  # one alert, not every pass


def test_unclear_matches_are_left_for_the_user(tmp_path):
    for make in (lambda b: [b.trade(777), b.trade(778)],  # two possible trades
                 lambda b: [b.trade(volume=99)],          # different size
                 lambda b: [b.trade(after=120)]):         # opened too late
        bot = Bot(tmp_path)
        bot.run()
        bot.client.found = make(bot)
        bot.run(timedelta(minutes=6))
        assert bot.order()["status"] == "pending"
        assert "777" in bot.alerts.sent[-1] and "journal.resolve" in bot.alerts.sent[-1]


def test_pending_operation_isnt_matched_yet(tmp_path):
    bot = Bot(tmp_path, op="9")
    bot.run()
    bot.client.found, bot.client.op_status = [bot.trade()], "pending"
    bot.run(timedelta(seconds=5))
    assert bot.order()["status"] == "pending"
    bot.client.op_status = "confirmed"
    bot.run(timedelta(seconds=10))
    assert bot.order()["ticket"] == 777


def test_database_error_after_a_fill_doesnt_lose_the_trade(tmp_path):
    bot = Bot(tmp_path)
    del bot.client.market_order  # back to FakeClient's, which fills
    real = bot.journal.confirm_order
    bot.journal.confirm_order = lambda *a, **k: _raise(sqlite3.OperationalError("disk I/O error"))()
    bot.run()
    assert len(bot.client.orders) == 1 and bot.order()["status"] == "pending"
    bot.journal.confirm_order = real
    bot.client.found = [bot.trade(ticket=1001)]
    bot.run(timedelta(seconds=5))
    assert (bot.order()["status"], bot.order()["ticket"]) == ("open", 1001)


def test_failing_to_save_the_operation_id_doesnt_stop_the_order(tmp_path):
    bot = Bot(tmp_path, op="9")
    bot.journal.set_operation = lambda *a: _raise(sqlite3.OperationalError("disk I/O error"))()
    bot.run()
    assert bot.sends == 1 and bot.order()["status"] == "pending"
    assert "timed out" in bot.eng.last_error["message"]


# --- resolving by hand -----------------------------------------------------------------

def test_resolve(tmp_path, capsys):
    bot = Bot(tmp_path)
    bot.run()
    oid = str(bot.order()["id"])
    resolve.main([], bot.journal)
    assert f"#{oid}" in capsys.readouterr().out
    for bad in ([oid], ["--not-placed"], [oid, "--ticket", "0"], ["999", "--not-placed"]):
        with pytest.raises(SystemExit):
            resolve.main(bad, bot.journal)
    assert bot.order()["status"] == "pending"
    resolve.main([oid, "--ticket", "777"], bot.journal)
    assert (bot.order()["status"], bot.order()["ticket"]) == ("open", 777)
    with pytest.raises(SystemExit):  # already settled
        resolve.main([oid, "--not-placed"], bot.journal)
    assert bot.order()["status"] == "open"


def test_resolve_not_placed(tmp_path):
    bot = Bot(tmp_path)
    bot.run()
    resolve.main([str(bot.order()["id"]), "--not-placed"], bot.journal)
    assert bot.order() is None and bot.decision() == "failed"
