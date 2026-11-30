"""
Local dashboard for the bot.  ./run.sh starts it with the bot; on its own:

    python -m dashboard.server [--port 8080]

Listens on 127.0.0.1 only. Reads logs/status.json (written by the bot each pass),
the SQLite journal and logs/bot.log. Its one write is the KILL file toggle.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import threading
from collections import deque
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

log = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
STALE_SECONDS = 30


def _journal_path(root: Path) -> Path:
    try:
        import yaml
        cfg = yaml.safe_load((root / "config" / "config.yaml").read_text(encoding="utf-8")) or {}
        return root / (cfg.get("journal") or {}).get("path", "journal/journal.db")
    except Exception:
        return root / "journal" / "journal.db"


def _rows(db: Path, sql: str, args=()) -> list[dict]:
    if not db.exists():
        return []
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    except sqlite3.OperationalError:  # tables not created yet
        return []
    finally:
        con.close()


def _tail(path: Path, n: int = 150) -> list[str]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8", errors="replace") as f:
        return [line.rstrip("\n") for line in deque(f, maxlen=n)]


def build_state(root: Path, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    status_path = root / "logs" / "status.json"
    try:
        status = json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        status = {}
    age = None
    if status.get("heartbeat"):
        age = (now - datetime.fromisoformat(status["heartbeat"])).total_seconds()
    mode = status.get("mode") or "live"
    db = _journal_path(root)
    signals = _rows(db, "SELECT id, ts, symbol, side, entry, sl, tp, reason, decision, note, strategy "
                        "FROM signals WHERE mode=? ORDER BY id DESC LIMIT 100", (mode,))
    orders = _rows(db, "SELECT id, symbol, side, volume, price, sl, tp, ticket, status, "
                       "opened_at, closed_at, exit_price, profit, strategy FROM orders WHERE mode=? "
                       "ORDER BY id DESC LIMIT 100", (mode,))
    closed = [o for o in orders if o["status"] == "closed" and o["profit"] is not None]
    wins = [o for o in closed if o["profit"] > 0]
    return {
        "now": now.isoformat(),
        "running": age is not None and age < STALE_SECONDS,
        "heartbeat_age": age,
        "status": status,
        "kill": (root / "KILL").exists(),
        "signals": signals,
        "orders": orders,
        "summary": {"closed": len(closed), "wins": len(wins),
                    "net": round(sum(o["profit"] for o in closed), 2)},
        "log": _tail(root / "logs" / "bot.log"),
    }


def make_handler(root: Path):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):  # keep the bot's console quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, default=str).encode(), "application/json")

        def _local_request(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            return host in ("127.0.0.1", "localhost")

        def do_GET(self):
            if not self._local_request():
                return self._json({"error": "local only"}, 403)
            if self.path in ("/", "/index.html"):
                return self._send(200, (HERE / "index.html").read_bytes(),
                                  "text/html; charset=utf-8")
            if self.path == "/api/state":
                return self._json(build_state(root))
            self._json({"error": "not found"}, 404)

        def do_POST(self):
            # The custom header can't be sent cross-site without a CORS preflight,
            # which this server never answers, so other web pages can't flip the switch.
            if not self._local_request() or self.headers.get("X-Claudebot") != "1":
                return self._json({"error": "forbidden"}, 403)
            if self.path != "/api/kill":
                return self._json({"error": "not found"}, 404)
            try:
                length = min(int(self.headers.get("Content-Length") or 0), 1024)
                on = bool(json.loads(self.rfile.read(length) or b"{}").get("on"))
            except (ValueError, AttributeError):
                return self._json({"error": "bad request"}, 400)
            kill = root / "KILL"
            if on:
                kill.touch()
            elif kill.exists():
                kill.unlink()
            log.warning(f"Kill switch {'ON' if on else 'OFF'} (from dashboard)")
            self._json({"kill": kill.exists()})

    return Handler


def serve(root: Path, port: int = 8080) -> ThreadingHTTPServer:
    return ThreadingHTTPServer(("127.0.0.1", port), make_handler(root))


def start_in_background(root: Path, port: int = 8080) -> str | None:
    try:
        httpd = serve(root, port)
    except OSError as e:
        log.warning(f"Dashboard not started on port {port}: {e}")
        return None
    threading.Thread(target=httpd.serve_forever, daemon=True, name="dashboard").start()
    return f"http://127.0.0.1:{port}"


def main(argv=None):
    from config.settings import ROOT
    ap = argparse.ArgumentParser(description="Claudebot dashboard")
    ap.add_argument("--port", type=int, default=8080)
    args = ap.parse_args(argv)
    httpd = serve(ROOT, args.port)
    print(f"Dashboard: http://127.0.0.1:{args.port}  (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
