from __future__ import annotations

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient

from backend import telemetry
from backend.api.app import create_app


@pytest.fixture
def collector():
    """A stand-in for observe: keeps what it is sent, answers with ``statuses`` first, then 200."""

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            status = server.statuses.pop(0) if server.statuses else 200
            server.requests.append((self.path, self.headers["x-oneuptime-token"], status, body))
            self.send_response(status)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.requests, server.statuses = [], []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def telemetry_on(collector, monkeypatch):
    monkeypatch.setenv("ONEUPTIME_TELEMETRY_KEY", "test-key")
    monkeypatch.setenv("TELEMETRY_ENDPOINT", f"http://127.0.0.1:{collector.server_port}/otlp/")
    monkeypatch.setattr(telemetry, "BATCH_WAIT_S", 0.05)
    monkeypatch.setattr(telemetry, "RETRY_FIRST_S", 0.05)
    loggers = [logging.getLogger(n) for n in (None, "uvicorn", "backend")]
    before = [(lg, lg.handlers[:], lg.level) for lg in loggers]
    handler = telemetry.setup()
    yield handler
    handler.close()
    for lg, handlers, level in before:
        lg.handlers[:] = handlers
        lg.setLevel(level)


def _records(collector):
    return [
        r
        for _, _, status, body in list(collector.requests)
        if status == 200
        for r in body["resourceLogs"][0]["scopeLogs"][0]["logRecords"]
    ]


def _wait_for(collector, count):
    deadline = time.monotonic() + 5
    while len(_records(collector)) < count and time.monotonic() < deadline:
        time.sleep(0.01)
    return _records(collector)


def _attrs(record):
    return {a["key"]: a["value"]["stringValue"] for a in record["attributes"]}


def test_without_a_key_nothing_is_set_up(monkeypatch):
    monkeypatch.delenv("ONEUPTIME_TELEMETRY_KEY", raising=False)
    before = logging.getLogger().handlers[:]
    assert telemetry.setup() is None
    assert logging.getLogger().handlers == before


def test_an_error_arrives_with_its_traceback(collector, telemetry_on):
    try:
        raise ValueError("bad basket for ada@example.com")
    except ValueError:
        logging.getLogger("uvicorn.error").exception("Exception in ASGI application")

    (record,) = _wait_for(collector, 1)
    path, key, _, body = collector.requests[0]
    assert (path, key) == ("/otlp/v1/logs", "test-key")
    resource = body["resourceLogs"][0]["resource"]["attributes"]
    assert resource == [{"key": "service.name", "value": {"stringValue": "qtw-backend"}}]
    assert (record["severityNumber"], record["severityText"]) == (17, "ERROR")
    attrs = _attrs(record)
    assert attrs["exception.type"] == "ValueError"
    assert attrs["exception.message"] == "bad basket for <email>"
    assert attrs["exception.stacktrace"].startswith("Traceback (most recent call last)")
    assert "ada@" not in json.dumps(body)


def test_connection_and_access_lines_stay_out(collector, telemetry_on):
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
    logging.getLogger("uvicorn.access").propagate = False  # as uvicorn configures it
    logging.getLogger("uvicorn.access").info('%s - "GET / HTTP/1.1" 200', "203.0.113.9:1")
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
    logging.getLogger("uvicorn.error").info('%s - "WebSocket /ws" [accepted]', "203.0.113.9:1")
    logging.getLogger("httpx").info("HTTP Request: GET https://api.example.com")
    logging.getLogger("backend.api.app").info("market data source: X")

    records = _wait_for(collector, 1)
    time.sleep(0.2)
    assert [r["body"]["stringValue"] for r in _records(collector)] == ["market data source: X"]
    assert records[0]["severityText"] == "INFO"


def test_a_failed_send_is_tried_again(collector, telemetry_on):
    collector.statuses[:] = [503, 429]
    logging.getLogger("backend").warning("kept")
    assert [r["body"]["stringValue"] for r in _wait_for(collector, 1)] == ["kept"]
    assert [status for _, _, status, _ in collector.requests] == [503, 429, 200]


def test_a_refused_key_is_not_tried_again(collector, telemetry_on, capsys):
    collector.statuses[:] = [401]
    logging.getLogger("backend").warning("refused")
    time.sleep(0.4)
    assert len(collector.requests) == 1
    assert "HTTP 401" in capsys.readouterr().err


def test_an_unreachable_observe_never_blocks_logging(monkeypatch, telemetry_on, collector):
    monkeypatch.setattr(telemetry_on, "_url", "http://127.0.0.1:1/v1/logs")
    started = time.monotonic()
    for _ in range(telemetry.QUEUE_SIZE * 2):
        logging.getLogger("backend.x").info("line")
    assert time.monotonic() - started < 3


def test_close_sends_what_is_waiting(collector, telemetry_on, monkeypatch):
    monkeypatch.setattr(telemetry, "BATCH_WAIT_S", 60)
    time.sleep(0.1)  # let the thread start a batch with the long wait
    logging.getLogger("backend").error("last words")
    telemetry_on.close()
    assert [r["body"]["stringValue"] for r in _records(collector)] == ["last words"]


def test_the_app_sends_what_is_waiting_as_it_stops(collector, telemetry_on, monkeypatch):
    monkeypatch.setattr(telemetry, "BATCH_WAIT_S", 60)
    with TestClient(create_app()):
        logging.getLogger("backend").error("just before the stop")
    assert "just before the stop" in [r["body"]["stringValue"] for r in _records(collector)]


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("mail to ada.l+x@mail.example.co failed", "mail to <email> failed"),
        ("from 203.0.113.9:5123 and 2001:db8::1", "from <ip>:5123 and <ip>"),
        ("connect to 127.0.0.1:8000 at 12:39:40", "connect to 127.0.0.1:8000 at 12:39:40"),
        ("postgresql://qtw:s3cret@db.host:5432/x", "postgresql://<redacted>@db.host:5432/x"),
        ("/ws/agents/7?t=abc.def&x=1", "/ws/agents/7?t=<redacted>&x=1"),
        ("DETAIL:  Key (name)=(Ada) exists", "DETAIL:  <redacted>"),
        ("[parameters: {'name': 'Ada]', 'k': 1}]", "[parameters: <redacted>]"),
        (
            "[type=string_too_long, input_value='Ada', input_type=str]",
            "[type=string_too_long, input_value=<redacted>, input_type=str]",
        ),
        ("solver::race took 0.5 s", "solver::race took 0.5 s"),
    ],
)
def test_redaction(raw, clean):
    assert telemetry.redact(raw) == clean


def test_a_long_traceback_keeps_both_ends():
    text = telemetry._clip("Traceback" + "x" * 50_000 + "KeyError: 'end'")
    assert len(text) < telemetry.MAX_TEXT + 50
    assert text.startswith("Traceback") and text.endswith("KeyError: 'end'")
