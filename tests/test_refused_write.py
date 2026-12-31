"""A refused InfluxDB write, answered by a hostile or merely odd server.

Everything goes through the real client, the real storage layer and the real logging setup;
only the HTTP server is ours (loopback), except where the test InfluxDB is named.
"""

import asyncio
import json
import logging
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import aiohttp
import httpx
import pytest
from influxdb_client import Point
from influxdb_client.client.exceptions import InfluxDBError
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from app.main import setup_logging
from app.storage.influxdb import InfluxDBStorage

INFLUX_TOKEN = "influx-SECRET-token-0123456789=="
TOUCHED = ("general", "api", "storage", "httpx", "httpcore", "hpack", "h2")


@pytest.fixture(autouse=True)
def _restore_logging(monkeypatch):
    for var in ("LOG_FORMAT", "LOG_LEVEL", "LOG_MODULE_LEVELS"):
        monkeypatch.delenv(var, raising=False)
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    levels = {name: logging.getLogger(name).level for name in TOUCHED}
    monkeypatch.setattr(logging.Logger, "makeRecord", logging.Logger.makeRecord)
    yield
    for handler in root.handlers:
        handler.filters.clear()
    root.handlers[:] = handlers
    root.setLevel(level)
    for name, value in levels.items():
        logging.getLogger(name).setLevel(value)


@pytest.fixture
def real_influx():
    return {
        k: os.environ[f"TEST_INFLUXDB_{k.upper()}"]
        for k in ("url", "token", "org", "bucket")
    }


class _Server(ThreadingHTTPServer):
    status = 422
    body = b"{}"
    writes = 0


class _Handler(BaseHTTPRequestHandler):
    server: _Server

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(204)
        self.send_header("X-Influxdb-Version", "v2.7")
        self.end_headers()

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.writes += 1
        auth = self.headers.get("Authorization", "").encode()
        body = self.server.body.replace(b"@AUTH@", auth)
        self.send_response(self.server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Set-Cookie", "gw=COOKIE-SECRET")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def server():
    srv = _Server(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _storage(server) -> InfluxDBStorage:
    return InfluxDBStorage(
        {
            "url": f"http://127.0.0.1:{server.server_address[1]}",
            "token": INFLUX_TOKEN,
            "org": "o",
            "bucket": "b",
        }
    )


async def _refused(server, points=1) -> tuple[InfluxDBStorage, object]:
    storage = _storage(server)
    storage.client = InfluxDBClientAsync(
        url=storage.url, token=storage.token, org=storage.org
    )
    storage.write_api = storage.client.write_api()
    try:
        result: object = await storage.write_points(
            [Point("m").field("v", i) for i in range(points)]
        )
    except Exception as e:
        result = e
    finally:
        await storage.client.close()
    return storage, result


def _message(text: str) -> bytes:
    return json.dumps({"code": "invalid", "message": text}).encode()


def _nested(depth: int) -> bytes:
    return b'{"message": ' + b"[" * depth + b"]" * depth + b"}"


def test_a_refusal_is_logged_with_its_reason_and_no_header(server, capsys):
    setup_logging()
    server.body = _message("field type conflict")
    storage, result = asyncio.run(_refused(server))
    out = capsys.readouterr().out
    assert result is False
    assert "InfluxDB write failed (HTTP 422): field type conflict" in out
    assert "COOKIE-SECRET" not in out
    assert storage.write_stats["failed"] == 1


@pytest.mark.parametrize(
    "text",
    [
        "'@AUTH@' not a valid key=value pair (missing equal-sign) in Authorization header",
        "Authorization: @AUTH@ refused",
    ],
    ids=["gateway", "plain-echo"],
)
@pytest.mark.parametrize("fmt", ["json", "text"])
def test_the_influxdb_token_a_gateway_quotes_is_not_logged(
    server, capsys, monkeypatch, fmt, text
):
    monkeypatch.setenv("LOG_FORMAT", fmt)
    setup_logging()
    server.status, server.body = 403, _message(text)
    asyncio.run(_refused(server))
    out = capsys.readouterr().out
    assert "HTTP 403" in out
    assert INFLUX_TOKEN not in out, out


@pytest.mark.parametrize("depth", [2_000, 20_000, 100_000, 1_000_000])
def test_a_deeply_nested_body_never_escapes_write_points(server, capsys, depth):
    setup_logging()
    server.body = _nested(depth)
    storage, result = asyncio.run(_refused(server))
    assert storage.write_stats["failed"] == 1
    assert result is False, repr(result)
    assert "InfluxDB write failed" in capsys.readouterr().out


def test_a_nested_body_does_not_skip_the_second_write_of_a_status(server):
    setup_logging()
    server.body = _nested(1_000_000)

    async def go():
        storage = _storage(server)
        await storage.connect()
        try:
            await storage.persist_monitor_status(
                "m1",
                {
                    "monitor_info": {"online": True},
                    "device_detection": {"found": [{"name": "Fridge"}]},
                },
            )
        except Exception as e:
            return e
        finally:
            await storage.close()
        return None

    escaped = asyncio.run(go())
    assert (type(escaped).__name__, server.writes) == ("NoneType", 2)


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_a_huge_message_is_bounded_in_the_log(server, capsys, monkeypatch, fmt):
    monkeypatch.setenv("LOG_FORMAT", fmt)
    setup_logging()
    server.body = _message("A" * 5_000_000)
    asyncio.run(_refused(server))
    out = capsys.readouterr().out
    assert "InfluxDB write failed" in out
    assert len(out) < 100_000, "one refusal logged " + str(len(out)) + " characters"


FORGED = (
    "x\n2026-10-10 12:00:00,000 CRITICAL general forged\r\x1b[2J\x7f\x9b2J\x85\u2028\u2029"
    "\ud800end %s %(a)s"
)


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_the_servers_message_cannot_forge_a_line(server, capsys, monkeypatch, fmt):
    monkeypatch.setenv("LOG_FORMAT", fmt)
    setup_logging()
    server.body = _message(FORGED)
    _, result = asyncio.run(_refused(server))
    out = capsys.readouterr().out
    assert result is False
    assert "end %s %(a)s" in out
    lines = [x for x in out.splitlines() if x]
    assert len(lines) == 1, lines
    assert not any(c in out for c in "\x1b\x7f\x9b\x85\u2028\u2029\r")


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"null",
        b'"text"',
        b"3",
        b'{"message": ""}',
        b'{"message": null}',
        b'{"message": ' + b"9" * 6000 + b"}",
        b"9" * 6000,
        b"\xff\xfe\x00bad",
        b"\xef\xbb\xbf" + b'{"message": "bom"}',
        b'{"message": "\xff"}',
        '{"message": "a"}'.encode("utf-16"),
        b"<html>secret page</html>",
    ],
    ids=[
        "empty",
        "null",
        "string",
        "number",
        "empty-message",
        "null-message",
        "huge-int-message",
        "huge-int",
        "binary",
        "bom",
        "bad-utf8",
        "utf16",
        "html",
    ],
)
def test_an_odd_body_is_counted_and_logged_with_its_status(server, capsys, body):
    setup_logging()
    server.status, server.body = 503, body
    storage, result = asyncio.run(_refused(server, points=3))
    out = capsys.readouterr().out
    assert result is False
    assert storage.write_stats == {"successful": 0, "failed": 3, "pending": 0}
    assert "secret page" not in out
    assert "COOKIE-SECRET" not in out
    assert "503" in out, out


@pytest.mark.parametrize("fmt", ["json", "text"])
def test_the_other_errors_the_collector_logs_keep_their_text(capsys, monkeypatch, fmt):
    """What the REST, WebSocket and ping paths log."""
    monkeypatch.setenv("LOG_FORMAT", fmt)
    setup_logging()
    api = logging.getLogger("api")
    request = httpx.Request("GET", "https://sense/x", headers={"authorization": "HDR"})
    response = httpx.Response(503, request=request, headers={"set-cookie": "a=COOKIE"})
    with pytest.raises(httpx.HTTPStatusError) as http:
        response.raise_for_status()
    refused = InvalidStatus(
        Response(503, "Unavailable", Headers({"Set-Cookie": "a=COOKIE"}))
    )
    api.error("HTTP error: %s", http.value)
    api.error("Failed to connect WebSocket: %s", refused)
    api.error("API request error: %s", httpx.ConnectError("refused by peer"))
    api.error("ping: %s", aiohttp.ClientError("cannot connect"))
    out = capsys.readouterr().out
    assert "503 Service Unavailable" in out
    assert "HTTP 503" in out
    assert "refused by peer" in out
    assert "cannot connect" in out
    assert "withheld" not in out
    assert "COOKIE" not in out
    assert "HDR" not in out


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "refused"),
    [
        ("Bobs-bedroom " + "N" * 70_000, 1),
        ("Fridge\nm v=1\x1b[2J", 0),
        ("a,b=c d\\", 0),
    ],
    ids=["too-long", "newline", "metachars"],
)
async def test_real_influxdb_with_a_hostile_device_name(
    real_influx, capsys, name, refused
):
    setup_logging()
    storage = InfluxDBStorage(real_influx)
    await storage.connect()
    try:
        await storage.persist_monitor_status(
            f"adv-{time.time_ns()}",
            {
                "monitor_info": {"online": True},
                "device_detection": {"found": [{"name": name}]},
            },
        )
    finally:
        await storage.close()
    out = capsys.readouterr().out
    bad = [x for x in out.splitlines() if "write failed" in x]
    # an over-long name makes InfluxDB refuse the write; the others are stored
    assert len(bad) == refused, [x[:700] for x in bad]
    assert all(len(x) < 1000 for x in bad), [len(x) for x in bad]
    assert not any("Bobs-bedroom" in x for x in bad), [x[:700] for x in bad]


@pytest.mark.asyncio
async def test_real_influxdb_parse_error_quotes_the_refused_line(real_influx, capsys):
    setup_logging()
    storage = InfluxDBStorage(real_influx)
    async with InfluxDBClientAsync(
        url=real_influx["url"], token=real_influx["token"], org=real_influx["org"]
    ) as client:
        with pytest.raises(InfluxDBError) as refused:
            await client.write_api().write(
                bucket=real_influx["bucket"],
                record="sense_devices,device_name=Bobs-bedroom watts=notanumber",
            )
    storage._log_write_error(refused.value)
    out = capsys.readouterr().out
    assert "Bobs-bedroom" not in out, out
    assert "unable to parse a line: invalid number" in out, out
