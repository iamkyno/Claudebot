import json
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from dashboard.server import build_state, serve
from journal.store import Journal


@pytest.fixture()
def root(tmp_path):
    (tmp_path / "logs").mkdir()
    now = datetime.now(timezone.utc)
    (tmp_path / "logs" / "status.json").write_text(json.dumps(
        {"heartbeat": now.isoformat(), "mode": "live", "equity": 100.0}))
    (tmp_path / "logs" / "bot.log").write_text("a\nb INFO x\n")
    j = Journal(tmp_path / "journal" / "journal.db")
    j.record_order(None, "live", "XAUUSD", "buy", 0.01, 3500, 3495, 3510, 7, now)
    j.close_order(1, now, 3510, 1.5)
    return tmp_path


def test_state(root):
    s = build_state(root)
    assert s["running"] and s["status"]["equity"] == 100.0 and not s["kill"]
    assert s["summary"] == {"closed": 1, "wins": 1, "net": 1.5}
    assert s["log"][-1] == "b INFO x"
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    assert build_state(root, later)["running"] is False


def test_empty_folder_does_not_crash(tmp_path):
    s = build_state(tmp_path)
    assert s["running"] is False and s["orders"] == [] and s["log"] == []


def _post(port, body, headers):
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/kill", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **headers}, method="POST")
    return urllib.request.urlopen(req, timeout=5)


def test_http_and_kill_switch(root):
    httpd = serve(root, 0)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        page = urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read()
        assert b"Claudebot" in page
        state = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/api/state").read())
        assert state["running"]
        with pytest.raises(urllib.error.HTTPError):  # no custom header -> refused
            _post(port, {"on": True}, {})
        assert not (root / "KILL").exists()
        _post(port, {"on": True}, {"X-Claudebot": "1"})
        assert (root / "KILL").exists()
        _post(port, {"on": False}, {"X-Claudebot": "1"})
        assert not (root / "KILL").exists()
    finally:
        httpd.shutdown()
