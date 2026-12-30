"""Send the backend's logs and errors to observe.quip.network (OneUptime), QUI-2861.

Off unless ONEUPTIME_TELEMETRY_KEY is set. When on:

- everything the ``backend`` package logs at INFO and above is sent, and WARNING and
  above from uvicorn and every library. Errors carry their full traceback, which
  OneUptime groups into exceptions;
- uvicorn's access log and its per-connection websocket lines are never sent, and what
  is sent has visitor data taken out first (see ``redact``);
- sending happens on its own thread. A slow or unreachable observe never holds up a
  request: records wait in a bounded queue, and are dropped when it is full.
"""

from __future__ import annotations

import atexit
import ipaddress
import logging
import os
import queue
import re
import sys
import threading
import time
import traceback
from typing import Any

import httpx

DEFAULT_ENDPOINT = "https://observe.quip.network/telemetry/otlp"
DEFAULT_SERVICE_NAME = "qtw-backend"

QUEUE_SIZE = 2000
BATCH_SIZE = 200
BATCH_WAIT_S = 5.0
SEND_TIMEOUT_S = 10.0
RETRY_FIRST_S = 5.0
RETRY_MAX_S = 300.0
CLOSE_TIMEOUT_S = 3.0
MAX_TEXT = 16_000

_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Values SQLAlchemy and Postgres put in their errors: whole rows, names, emails.
    (re.compile(r"\[parameters: .*"), "[parameters: <redacted>]"),
    (re.compile(r"(DETAIL:\s*).*"), r"\1<redacted>"),
    # The rejected input in a pydantic error.
    (re.compile(r"input_value=.*?(?=, input_type=|\]|$)", re.M), "input_value=<redacted>"),
    # user:password@ in a URL, then agent tokens sent as ?t=.
    (re.compile(r"(://)[^/\s@]+@"), r"\1<redacted>@"),
    (re.compile(r"([?&]t=)[^&\s\"']+"), r"\1<redacted>"),
    (re.compile(r"[\w.+%-]+@[\w-]+(?:\.[\w-]+)+"), "<email>"),
)
_IP_CANDIDATE = re.compile(r"(?<![\w.:])(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F:]*:[0-9a-fA-F:.]*)(?![\w.])")


def _redact_ip(match: re.Match[str]) -> str:
    text = match.group()
    address, port = text, ""
    if text.count(":") == 1:  # v4 with a port
        address, port = text.split(":")
        port = f":{port}"
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return text
    return text if ip.is_loopback or ip.is_unspecified else f"<ip>{port}"


def redact(text: str) -> str:
    """Take emails, IP addresses, tokens, passwords and database values out of ``text``."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return _IP_CANDIDATE.sub(_redact_ip, text)


def _severity(level: int) -> tuple[int, str]:
    if level >= logging.CRITICAL:
        return 21, "FATAL"
    if level >= logging.ERROR:
        return 17, "ERROR"
    if level >= logging.WARNING:
        return 13, "WARN"
    if level >= logging.INFO:
        return 9, "INFO"
    return 5, "DEBUG"


def _attribute(key: str, value: str) -> dict[str, Any]:
    return {"key": key, "value": {"stringValue": value}}


def _clip(text: str) -> str:
    """Keep both ends: a traceback starts with "Traceback" and ends with the error."""
    if len(text) <= MAX_TEXT:
        return text
    half = MAX_TEXT // 2
    return f"{text[:half]}\n... cut ...\n{text[-half:]}"


def to_otlp(record: logging.LogRecord) -> dict[str, Any]:
    """One log record as an OTLP JSON logRecord, redacted."""
    number, name = _severity(record.levelno)
    body = redact(record.getMessage())
    attributes = [_attribute("logger", record.name)]
    if record.exc_info and record.exc_info[0] is not None:
        kind, error, tb = record.exc_info
        stack = redact("".join(traceback.format_exception(kind, error, tb)))
        attributes += [
            _attribute("exception.type", kind.__name__),
            _attribute("exception.message", _clip(redact(str(error)))),
            _attribute("exception.stacktrace", _clip(stack)),
        ]
        body = f"{body}\n{stack}"
    return {
        "timeUnixNano": str(int(record.created * 1e9)),
        "severityNumber": number,
        "severityText": name,
        "body": {"stringValue": _clip(body)},
        "attributes": attributes,
    }


class ObserveHandler(logging.Handler):
    """Queues records and posts them in batches from its own thread."""

    def __init__(self, *, url: str, key: str, service_name: str) -> None:
        super().__init__(logging.INFO)
        self._url = url
        self._service_name = service_name
        self._client = httpx.Client(headers={"x-oneuptime-token": key}, timeout=SEND_TIMEOUT_S)
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(QUEUE_SIZE)
        self._closing = threading.Event()
        self._reported = False
        self._thread = threading.Thread(target=self._run, name="observe-logs", daemon=True)
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("uvicorn") and record.levelno < logging.WARNING:
            return  # connection lines, with the visitor's address
        if threading.current_thread() is self._thread:
            return  # never ship what sending itself logs
        try:
            self._queue.put_nowait(to_otlp(record))
        except queue.Full:
            pass
        except Exception:  # noqa: BLE001 — logging must never break the caller
            self.handleError(record)

    def close(self) -> None:
        """Send what is waiting, for at most CLOSE_TIMEOUT_S, then stop."""
        self._closing.set()
        self._thread.join(CLOSE_TIMEOUT_S)
        super().close()

    def _run(self) -> None:
        while True:
            batch = self._next_batch()
            if batch:
                self._deliver(batch)
            elif self._closing.is_set():
                return

    def _next_batch(self) -> list[dict[str, Any]]:
        batch: list[dict[str, Any]] = []
        deadline = time.monotonic() + BATCH_WAIT_S
        while len(batch) < BATCH_SIZE:
            left = 0.0 if self._closing.is_set() else deadline - time.monotonic()
            try:
                # Short waits, so close() is noticed at once.
                batch.append(self._queue.get(timeout=min(max(left, 0.001), 0.25)))
            except queue.Empty:
                if left <= 0:
                    break
        return batch

    def _deliver(self, batch: list[dict[str, Any]]) -> None:
        payload = {
            "resourceLogs": [
                {
                    # No host.name: OneUptime would list the container as a host to watch.
                    "resource": {"attributes": [_attribute("service.name", self._service_name)]},
                    "scopeLogs": [{"scope": {"name": "backend"}, "logRecords": batch}],
                }
            ]
        }
        wait = RETRY_FIRST_S
        while True:
            try:
                status = self._client.post(self._url, json=payload).status_code
            except Exception as exc:  # noqa: BLE001 — this thread has to survive anything
                problem = type(exc).__name__
            else:
                if status < 300:
                    self._reported = False
                    return
                problem = f"HTTP {status}"
                if status < 500 and status != 429:
                    self._report(f"{problem}, dropped {len(batch)} records")
                    return
            self._report(f"{problem}, retrying")
            if self._closing.wait(wait):
                return
            wait = min(wait * 2, RETRY_MAX_S)

    def _report(self, problem: str) -> None:
        """Say so once per outage, on stderr only."""
        if not self._reported:
            self._reported = True
            print(f"observe logs: {problem}", file=sys.stderr, flush=True)


def setup() -> ObserveHandler | None:
    """Start sending, if a key is set. Call after uvicorn has configured its loggers."""
    key = os.environ.get("ONEUPTIME_TELEMETRY_KEY", "").strip()
    if not key:
        return None
    root = logging.getLogger()
    for existing in root.handlers:
        if isinstance(existing, ObserveHandler):
            return existing

    endpoint = os.environ.get("TELEMETRY_ENDPOINT", "").strip() or DEFAULT_ENDPOINT
    handler = ObserveHandler(
        url=f"{endpoint.rstrip('/')}/v1/logs",
        key=key,
        service_name=os.environ.get("TELEMETRY_SERVICE_NAME", "").strip() or DEFAULT_SERVICE_NAME,
    )
    if not root.handlers:
        # Without any handler Python prints warnings to stderr by itself, and stops doing
        # so once there is one. Keep them in the container's own log.
        console = logging.StreamHandler()
        console.setLevel(logging.WARNING)
        console.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        root.addHandler(console)
    root.addHandler(handler)
    uvicorn_logger = logging.getLogger("uvicorn")
    if not uvicorn_logger.propagate:  # uvicorn's own setup keeps its lines from the root logger
        uvicorn_logger.addHandler(handler)
    logging.getLogger("backend").setLevel(logging.INFO)
    atexit.register(handler.close)
    return handler


def shutdown() -> None:
    """Send what is waiting. uvicorn ends on SIGTERM without running atexit, so the app
    calls this as it stops; atexit covers a startup that failed."""
    for handler in logging.getLogger().handlers:
        if isinstance(handler, ObserveHandler):
            handler.close()
