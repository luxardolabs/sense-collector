"""What the log line of a failed InfluxDB write never holds, and what it keeps."""

import asyncio
import json
import os
import socket
import threading
import time
import tracemalloc
from unittest.mock import MagicMock
from urllib.parse import quote, quote_plus

import pytest
from influxdb_client import Point
from influxdb_client.client.exceptions import InfluxDBError
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync

from app.core.privacy import redact
from app.main import setup_logging
from app.storage.influxdb import InfluxDBStorage
from tests.test_refused_write import (
    INFLUX_TOKEN,
    _message,
    _refused,
    _restore_logging,
    server,
)

__all__ = ["_restore_logging", "server"]


@pytest.fixture
def real_influx():
    return {
        k: os.environ[f"TEST_INFLUXDB_{k.upper()}"]
        for k in ("url", "token", "org", "bucket")
    }


def _reason(text: str, token: str = INFLUX_TOKEN) -> str | None:
    storage = InfluxDBStorage(
        {"url": "http://127.0.0.1:1", "token": token, "org": "o", "bucket": "b"}
    )
    error = InfluxDBError(message="boom")
    error.response = MagicMock(status=400, data=json.dumps({"message": text}))
    return storage._server_reason(error)


def test_a_plain_reason_is_kept_whole():
    assert _reason("field type conflict") == "field type conflict"


# An apostrophe in a name is not the end of the line InfluxDB quotes.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name",
    [
        "Bob's SECRETROOM " + "N" * 70_000,
        "it's Bob's SECRETROOM " + "N" * 70_000,
        "'SECRETROOM " + "N" * 70_000,
        "SECRETROOM " + "N" * 70_000,
    ],
    ids=["apostrophe", "two", "leading", "none"],
)
async def test_real_long_name_with_an_apostrophe(real_influx, capsys, name):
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
    bad = [x for x in capsys.readouterr().out.splitlines() if "write failed" in x]
    assert len(bad) == 1
    assert "SECRETROOM" not in bad[0], bad[0][:600]


# Several refused lines in one answer: none of them is logged, wherever the message is cut.
@pytest.mark.asyncio
async def test_real_many_refused_lines(real_influx, capsys):
    setup_logging()
    storage = InfluxDBStorage(real_influx)
    leaked = []
    async with InfluxDBClientAsync(
        url=real_influx["url"], token=real_influx["token"], org=real_influx["org"]
    ) as client:
        for pad in range(0, 100, 10):
            lines = [
                f"sense_devices,device_name=SECRETROOM{i:03d} watts=notanumber"
                for i in range(80)
            ]
            lines[0] = "p" * (pad + 1) + lines[0]
            with pytest.raises(InfluxDBError) as refused:
                await client.write_api().write(
                    bucket=real_influx["bucket"], record="\n".join(lines)
                )
            storage._log_write_error(refused.value)
            out = capsys.readouterr().out
            if "SECRETROOM" in out:
                leaked.append(out[:500])
    assert not leaked, (len(leaked), leaked[0])


@pytest.mark.asyncio
async def test_real_long_line_keeps_its_diagnosis(real_influx):
    storage = InfluxDBStorage(real_influx)
    async with InfluxDBClientAsync(
        url=real_influx["url"], token=real_influx["token"], org=real_influx["org"]
    ) as client:
        with pytest.raises(InfluxDBError) as refused:
            await client.write_api().write(
                bucket=real_influx["bucket"],
                record="m,name=" + "N" * 70_000 + " v=1",
            )
    tail = json.loads(refused.value.response.data)["message"][-120:]
    reason = storage._server_reason(refused.value)
    assert reason is not None
    assert reason != "unable to parse a line", (
        refused.value.response.status,
        "server said ..." + tail,
    )


# A gateway can echo the token encoded, cut short or re-cased.
@pytest.mark.parametrize(
    ("echo", "secret"),
    [
        (quote(INFLUX_TOKEN, safe=""), "SECRET-token-0123456789"),
        (INFLUX_TOKEN[:-3] + "...", "SECRET-token-012345678"),
        (INFLUX_TOKEN.rstrip("="), "SECRET-token-0123456789"),
        (INFLUX_TOKEN.lower(), "secret-token-0123456789"),
        (INFLUX_TOKEN, "SECRET-token"),
    ],
    ids=["percent-encoded", "truncated", "unpadded", "lowercased", "exact"],
)
def test_token_variants(server, capsys, echo, secret):
    setup_logging()
    server.status = 403
    server.body = _message(f"bad header Authorization: Token {echo}")
    asyncio.run(_refused(server))
    out = capsys.readouterr().out
    assert "HTTP 403" in out
    assert secret not in out, out


def test_token_configured_with_a_trailing_space():
    # HTTP strips the header's trailing space, so the echo is the token without it
    reason = _reason(f"Authorization: Token {INFLUX_TOKEN}", INFLUX_TOKEN + " ")
    assert reason is not None
    assert "SECRET-token" not in reason, reason


def test_a_huge_dropped_count_never_escapes_write_points(server, capsys):
    setup_logging()
    server.status, server.body = 422, _message("partial write dropped=" + "9" * 5000)
    storage, result = asyncio.run(_refused(server))
    assert result is False, repr(result)[:200]
    assert storage.write_stats["failed"] == 1
    assert "write failed" in capsys.readouterr().out


@pytest.mark.parametrize(
    "text",
    [
        "unable to parse " * 400_000,
        "unable to parse '" * 400_000,
        "unable to parse '" + "'" * 5_000_000 + "x",
    ],
    ids=["no-quote", "quotes", "apostrophes"],
)
def test_hostile_message_time(text):
    start = time.perf_counter()
    _reason(text)
    assert time.perf_counter() - start < 5


# An answer that is not HTTP raises the client's own error, which quotes the bad bytes.
@pytest.mark.parametrize(
    "raw",
    [
        b"HTTP/1.1 4x3 bad @AUTH@\r\n\r\n",
        b"@AUTH@\r\n\r\n",
        b"HTTP/1.1 403 no\r\nbad header @AUTH@\r\n\r\n",
        b"HTTP/1.1 403 no\r\nContent-Length: @AUTH@\r\n\r\n",
        b"HTTP/1.1 403 no\r\nTransfer-Encoding: chunked\r\n\r\n@AUTH@\r\n",
        b"HTTP/1.1 302 no\r\nLocation: ftp://x/@AUTH@\r\nContent-Length: 0\r\n\r\n",
    ],
    ids=["status", "line", "header", "length", "chunk", "redirect"],
)
def test_token_in_a_malformed_answer(capsys, raw):
    setup_logging()
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = listener.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(65536)
            auth = next(
                x.split(b": ", 1)[1]
                for x in data.split(b"\r\n")
                if x.lower().startswith(b"authorization")
            )
            conn.sendall(raw.replace(b"@AUTH@", auth))

    threading.Thread(target=serve, daemon=True).start()
    fake = MagicMock(server_address=listener.getsockname())
    try:
        _, result = asyncio.run(_refused(fake))
    finally:
        listener.close()
    out = capsys.readouterr().out
    assert result is False, repr(result)
    at = out.find("SECRET-token")
    assert at < 0, out[max(0, at - 300) : at + 60]


HEADER = f"Authorization: Token {INFLUX_TOKEN}"

ECHOES = {
    "header-encoded": quote(HEADER, safe=""),
    "header-encoded-plus": quote_plus(HEADER),
    "value-encoded-after-eq": "h=" + quote(f"Token {INFLUX_TOKEN}", safe=""),
    "json-encoded": quote(json.dumps({"auth": f"Token {INFLUX_TOKEN}"}), safe=""),
    "colon-encoded-no-space": quote(f"Authorization:Token {INFLUX_TOKEN}", safe=""),
}


@pytest.mark.parametrize("echo", ECHOES.values(), ids=ECHOES)
def test_encoded_header_in_the_message(server, capsys, echo):
    setup_logging()
    server.status = 403
    server.body = _message(f"denied: /login?{echo}")
    asyncio.run(_refused(server))
    out = capsys.readouterr().out
    assert "HTTP 403" in out
    assert "SECRET-token" not in out, out


def _malformed(raw: bytes, token: str) -> object:
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = listener.accept()
        with conn:
            data = b""
            while b"\r\n\r\n" not in data:
                data += conn.recv(65536)
            auth = next(
                x.split(b": ", 1)[1]
                for x in data.split(b"\r\n")
                if x.lower().startswith(b"authorization")
            )
            enc = quote(b"Authorization: " + auth, safe="").encode()
            conn.sendall(raw.replace(b"@AUTH@", auth).replace(b"@ENC@", enc))

    threading.Thread(target=serve, daemon=True).start()

    async def write():
        storage = InfluxDBStorage(
            {
                "url": f"http://127.0.0.1:{listener.getsockname()[1]}",
                "token": token,
                "org": "o",
                "bucket": "b",
            }
        )
        storage.client = InfluxDBClientAsync(url=storage.url, token=token, org="o")
        storage.write_api = storage.client.write_api()
        try:
            return await storage.write_points([Point("m").field("v", 1)])
        finally:
            await storage.client.close()

    try:
        return asyncio.run(write())
    finally:
        listener.close()


@pytest.mark.parametrize(
    ("raw", "token"),
    [
        (
            b"HTTP/1.1 302 no\r\nLocation: ftp://x/?h=@ENC@\r\nContent-Length: 0\r\n\r\n",
            INFLUX_TOKEN,
        ),
        (b"HTTP/1.1 4x3 bad @ENC@\r\n\r\n", INFLUX_TOKEN),
        (b"HTTP/1.1 403 no\r\nbad header\t@AUTH@\r\n\r\n", INFLUX_TOKEN),
        (b"HTTP/1.1 403 no\r\nbad header @AUTH@\r\n\r\n", f'"{INFLUX_TOKEN}"'),
    ],
    ids=["redirect-encoded", "status-encoded", "tab", "quoted-token"],
)
def test_an_encoded_or_quoted_token_in_a_malformed_answer(capsys, raw, token):
    setup_logging()
    assert _malformed(raw, token) is False
    out = capsys.readouterr().out
    at = out.find("SECRET-token")
    assert at < 0, out[max(0, at - 300) : at + 60]


def test_quoted_token_echoed_escaped():
    token = f'"{INFLUX_TOKEN}"'
    reason = _reason("bad header " + json.dumps(f"Token {token}"), token)
    assert reason is not None
    assert "SECRET-token" not in reason, reason


# connect(): the ping answers the header back.
@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
@pytest.mark.parametrize("enc", [False, True])
def test_the_startup_ping_never_logs_the_token(capsys, monkeypatch, level, enc):
    monkeypatch.setenv("LOG_LEVEL", level)
    setup_logging()
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = listener.accept()
        with conn:
            conn.recv(65536)
            echo = quote(HEADER, safe="") if enc else HEADER
            conn.sendall(f"HTTP/1.1 4x3 {echo}\r\n\r\n".encode())

    threading.Thread(target=serve, daemon=True).start()
    storage = InfluxDBStorage(
        {
            "url": f"http://127.0.0.1:{listener.getsockname()[1]}",
            "token": INFLUX_TOKEN,
            "org": "o",
            "bucket": "b",
        }
    )
    with pytest.raises(SystemExit):
        asyncio.run(storage.connect())
    listener.close()
    out = capsys.readouterr().out
    assert "InfluxDB" in out
    assert "SECRET-token" not in out, out


@pytest.mark.parametrize("digits", ["0", "3", "9" * 18, "9" * 5000, "\u0663"])
def test_the_dropped_count_stays_within_what_was_sent(digits):
    error = MagicMock(message=f"dropped={digits}")
    error.response.status = 422
    assert 0 <= InfluxDBStorage._dropped_count(error, 5) <= 5


# The cut, the quoted line and the token never expose each other.
@pytest.mark.parametrize("pad", range(240, 310, 5))
def test_cut_order(pad):
    reason = _reason(
        "x" * pad + f" {HEADER} unable to parse 'm,name=SECRETROOM {HEADER}' tail"
    )
    assert reason is not None
    assert "SECRET" not in reason, reason
    assert len(reason) <= 300


@pytest.mark.parametrize("scheme", ["Token", "Bearer"])
@pytest.mark.parametrize("separator", ["%20", "+", " "])
def test_both_schemes_are_known_in_an_encoded_echo(scheme, separator):
    text = f"x%20{scheme}{separator}{INFLUX_TOKEN}"
    assert "SECRET-token" not in redact({"message": text})["message"]


@pytest.mark.parametrize("fill", ["+", " ", "%20"])
def test_a_long_run_of_separators_costs_no_memory_per_character(fill):
    text = "token" + fill * 1_000_000
    tracemalloc.start()
    try:
        redact({"message": text})
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 30_000_000, peak
