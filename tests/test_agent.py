import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tadaa import agent


@pytest.fixture
def web():
    """A stand-in for the web's api.php: records reports, hands out one order."""
    received = []
    orders = [[{"id": 7, "type": "ping"}]]

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.headers.get("X-Token"), body))
            out = {"ok": True, "commands": orders.pop() if orders else [], "interval_s": 30}
            data = json.dumps(out).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}/api.php", received
    srv.shutdown()


def cfg(url):
    c = dict(agent.DEFAULTS)
    c.update(url=url, token="secret", relay_url="http://127.0.0.1:9")  # nothing listens on :9
    return c


def test_report_without_relay_or_linux(web):
    url, _ = web
    r = agent.build_report(cfg(url), [])
    assert r["relay"] is None and r["relay_error"]
    assert "hostname" in r["system"]


def test_loop_sends_report_runs_order_and_acks(web):
    url, received = web
    agent.loop(cfg(url), once=True)
    assert len(received) == 2
    token, first = received[0]
    assert token == "secret" and first["acks"] == []
    _, second = received[1]
    assert second["acks"][0]["id"] == 7 and second["acks"][0]["ok"] is True


def test_unknown_order_is_refused():
    ack, follow = agent.execute({"id": 1, "type": "rm -rf /"}, cfg("x"))
    assert ack["ok"] is False and follow is None


def test_settings_order_reports_unreachable_relay():
    ack, _ = agent.execute({"id": 2, "type": "settings", "args": {"paused": True}}, cfg("x"))
    assert ack["ok"] is False and "not reachable" in ack["msg"]


def test_config_requires_https(tmp_path):
    p = tmp_path / "a.json"
    p.write_text(json.dumps({"url": "http://example.com/api.php", "token": "t"}))
    with pytest.raises(SystemExit):
        agent.load_config(str(p))
    p.write_text(json.dumps({"url": "https://example.com/api.php", "token": "t", "interval_s": 1}))
    assert agent.load_config(str(p))["interval_s"] == 10
