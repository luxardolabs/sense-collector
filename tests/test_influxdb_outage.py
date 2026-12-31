"""InfluxDB down, slow or restarting: readings are held in memory and stored when it is back.

The storage layer and the InfluxDB client are the real ones; the server is ours (loopback),
except where the test InfluxDB is named.
"""

import asyncio
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Callable

import pytest
from influxdb_client import Point
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync

from app.core import config
from app.storage import held_writes, influxdb
from app.storage.held_writes import HeldWrites
from app.storage.influxdb import InfluxDBStorage


class Server:
    """InfluxDB's write endpoint: `answer` is the status of each write, None never answers."""

    def __init__(self) -> None:
        self.answer: int | None = 204
        self.refuse_line = ""
        self.tries = 0
        self.stored: list[str] = []
        self.precisions: list[str] = []
        self._server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> None:
        self._server = await asyncio.start_server(
            self._serve, "127.0.0.1", self.port, limit=2**24
        )
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server.close_clients()
            self._server = None

    async def _serve(self, reader: asyncio.StreamReader, writer) -> None:
        try:
            while head := await reader.readuntil(b"\r\n\r\n"):
                length = 0
                for line in head.decode().split("\r\n"):
                    if line.lower().startswith("content-length:"):
                        length = int(line.split(":")[1])
                body = (await reader.readexactly(length)).decode()
                self.tries += 1
                status = self.answer
                if self.refuse_line and self.refuse_line in body:
                    status = 422
                if status is None:
                    await asyncio.sleep(3600)
                if status == 204:
                    self.stored += body.split("\n")
                    query = head.decode().split(" ")[1]
                    self.precisions.append(query.split("precision=")[1].split("&")[0])
                writer.write(
                    f"HTTP/1.1 {status} X\r\nContent-Length: 0\r\n\r\n".encode()
                )
                await writer.drain()
        except asyncio.IncompleteReadError, ConnectionError:
            pass
        finally:
            writer.close()


@pytest.fixture
async def server() -> AsyncIterator[Server]:
    srv = Server()
    await srv.start()
    yield srv
    await srv.stop()


@pytest.fixture(autouse=True)
def _fast(monkeypatch):
    monkeypatch.setattr(influxdb, "RETRY_DELAY", 0.02)
    monkeypatch.setattr(influxdb, "RETRY_DELAY_CAP", 0.05)
    monkeypatch.setattr(influxdb, "FIRST_TRY_LIMIT", 0.2)
    monkeypatch.setattr(influxdb, "CLOSE_LIMIT", 0.5)
    monkeypatch.setattr(config, "INFLUXDB_ENABLE_GZIP", False)


@pytest.fixture
async def storage(server: Server) -> AsyncIterator[InfluxDBStorage]:
    st = InfluxDBStorage(
        {
            "url": f"http://127.0.0.1:{server.port}",
            "token": "t",
            "org": "o",
            "bucket": "b",
        }
    )
    st.client = InfluxDBClientAsync(url=st.url, token="t", org="o")
    st.write_api = st.client.write_api()
    yield st
    st._closing.set()
    if st._retry_task is not None:
        st._retry_task.cancel()
    await st._close_client()


def _reading(second: int) -> list[Point]:
    return [Point("m").field("v", second).time(second, write_precision="s")]


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("status", [401, 403, 404, 408, 429, 500, 503])
@pytest.mark.asyncio
async def test_readings_of_an_outage_are_stored_in_order(server, storage, status):
    server.answer = status
    assert [await storage.write_points(_reading(s)) for s in range(1, 6)] == [True] * 5
    assert storage.write_stats == {"successful": 0, "failed": 0, "pending": 5}

    server.answer = 204
    await _until(lambda: storage._retry_task is None)
    assert server.stored == [f"m v={s}i {s}" for s in range(1, 6)]
    assert storage.write_stats == {"successful": 5, "failed": 0, "pending": 0}

    await storage.write_points(_reading(6))
    assert storage._retry_task is None
    assert server.stored[-1] == "m v=6i 6"


@pytest.mark.asyncio
async def test_a_server_that_is_gone_and_comes_back(server, storage):
    await server.stop()
    for second in (1, 2):
        assert await storage.write_points(_reading(second))
    await asyncio.sleep(0.1)
    await server.start()
    await _until(lambda: storage._retry_task is None)
    assert server.stored == ["m v=1i 1", "m v=2i 2"]


@pytest.mark.asyncio
async def test_a_server_that_never_answers_does_not_stop_the_reading(server, storage):
    """The WebSocket reader waits for each write. A wait as long as the client's timeout
    looked like a silent Sense and made the collector reconnect."""
    server.answer = None
    started = time.monotonic()
    async with asyncio.timeout(5):
        for second in range(20):
            await storage.write_points(_reading(second))
    assert time.monotonic() - started < 1
    assert storage.write_stats["pending"] == 20


def test_the_first_try_always_ends_before_the_reconnect_timer(monkeypatch):
    monkeypatch.setattr(influxdb, "FIRST_TRY_LIMIT", 5)
    monkeypatch.setattr(config, "WS_HEARTBEAT_TIMEOUT", 5)
    assert InfluxDBStorage._first_try_limit() == 2.5


@pytest.mark.parametrize("status", [400, 422])
@pytest.mark.asyncio
async def test_refused_data_is_not_tried_again(server, storage, status):
    server.answer = status
    assert await storage.write_points(_reading(1)) is False
    await asyncio.sleep(0.1)
    assert server.tries == 1
    assert storage.write_stats == {"successful": 0, "failed": 1, "pending": 0}


@pytest.mark.asyncio
async def test_one_refused_cycle_does_not_hold_up_the_others(server, storage):
    server.answer = 503
    for second in (1, 2, 3):
        await storage.write_points(_reading(second))
    server.refuse_line = "v=2i"
    server.answer = 204
    await _until(lambda: storage._retry_task is None)
    assert server.stored == ["m v=1i 1", "m v=3i 3"]
    assert storage.write_stats == {"successful": 2, "failed": 1, "pending": 0}


@pytest.mark.asyncio
async def test_each_point_keeps_its_own_precision(server, storage):
    server.answer = 503
    await storage.write_points(
        [
            Point("a").field("v", 1).time(5, write_precision="s"),
            Point("b").field("v", 1).time(5_000, write_precision="ms"),
        ]
    )
    server.answer = 204
    await _until(lambda: storage._retry_task is None)
    assert list(zip(server.stored, server.precisions, strict=True)) == [
        ("a v=1i 5", "s"),
        ("b v=1i 5000", "ms"),
    ]


@pytest.mark.asyncio
async def test_holding_can_be_switched_off(server, storage, monkeypatch):
    monkeypatch.setattr(config, "INFLUXDB_RETRY_MAX_SECONDS", 0)
    server.answer = 503
    assert await storage.write_points(_reading(1)) is False
    assert storage._retry_task is None
    assert storage.write_stats == {"successful": 0, "failed": 1, "pending": 0}


@pytest.mark.asyncio
async def test_what_is_dropped_is_counted_and_logged(server, storage, caplog):
    caplog.set_level(logging.INFO)
    storage.held.max_bytes = 3 * (held_writes._OVERHEAD + 10)
    server.answer = 503
    for second in range(1, 6):
        await storage.write_points(_reading(second))
    assert storage.write_stats == {"successful": 0, "failed": 2, "pending": 3}
    server.answer = 204
    await _until(lambda: storage._retry_task is None)
    assert server.stored == ["m v=3i 3", "m v=4i 4", "m v=5i 5"]
    assert "3 held points stored, 2 lost" in caplog.text


@pytest.mark.asyncio
async def test_a_long_outage_is_logged_about_once_a_minute(server, storage, caplog):
    server.answer = 503
    for second in range(50):
        await storage.write_points(_reading(second))
    await asyncio.sleep(0.3)
    assert server.tries > 3
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 2


@pytest.mark.asyncio
async def test_shutdown_stores_what_is_held_when_influxdb_is_back(
    server, storage, monkeypatch
):
    monkeypatch.setattr(influxdb, "RETRY_DELAY", 3600)
    monkeypatch.setattr(config, "QUEUE_TIMEOUT", 0.01)
    server.answer = 503
    await storage.write_points(_reading(1))
    server.answer = 204
    await storage.close()
    assert server.stored == ["m v=1i 1"]


@pytest.mark.parametrize("status", [503, None], ids=["refusing", "hanging"])
@pytest.mark.asyncio
async def test_shutdown_during_an_outage_is_quick_and_says_what_is_lost(
    server, storage, monkeypatch, caplog, status
):
    monkeypatch.setattr(config, "QUEUE_TIMEOUT", 0.01)
    server.answer = status
    await storage.write_points(_reading(1))
    await storage.write_points(_reading(2))
    started = time.monotonic()
    await storage.close()
    assert time.monotonic() - started < 2
    assert "2 held points lost" in caplog.text
    assert storage.write_stats == {"successful": 0, "failed": 2, "pending": 0}


def test_readings_past_the_age_limit_are_dropped(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(held_writes.time, "monotonic", lambda: now)
    held = HeldWrites(max_seconds=600, max_bytes=2**20)
    held.add(_reading(1))
    now += 400
    held.add(_reading(2))
    now += 201
    write = held.take()
    assert write is not None and write.lines == b"m v=2i 2"
    assert held.pop_dropped() == 1
    assert (held.points, held.size) == (0, 0)


def test_a_write_put_back_is_the_oldest_again():
    held = HeldWrites(max_seconds=600, max_bytes=2**20)
    held.add(_reading(1))
    held.add(_reading(2))
    first = held.take()
    assert first is not None
    held.put_back(first)
    assert held.take() == first
    assert held.points == 1


@pytest.mark.asyncio
async def test_a_real_influxdb_stores_the_held_readings_at_their_own_time(monkeypatch):
    params = {
        k: os.environ[f"TEST_INFLUXDB_{k.upper()}"]
        for k in ("url", "token", "org", "bucket")
    }
    monitor_id = f"outage-{uuid.uuid4().hex[:12]}"
    epoch = int(time.time()) - 30
    storage = InfluxDBStorage(params)
    await storage.connect()
    real_api = storage.write_api
    assert real_api is not None and storage.client is not None

    class Down:
        async def write(self, **_):
            raise ConnectionRefusedError("down")

    try:
        monkeypatch.setattr(storage, "write_api", Down())
        for second in range(3):
            assert await storage.persist_realtime_data(
                monitor_id=monitor_id,
                hertz=60.0,
                total_current=1.0,
                total_watts=100.0 + second,
                epoch=epoch + second,
                voltage=[],
                devices=[],
                channels=[],
            )
        monkeypatch.setattr(storage, "write_api", real_api)
        await _until(lambda: storage._retry_task is None)
        tables = await storage.client.query_api().query(
            f'from(bucket: "{params["bucket"]}") |> range(start: -1h) |> filter(fn: (r) '
            f'=> r.monitor_id == "{monitor_id}" and r._field == "watts")'
        )
    finally:
        await storage.close()
    rows = [
        (r.get_time().timestamp(), r.get_value()) for t in tables for r in t.records
    ]
    assert rows == [(epoch + s, 100.0 + s) for s in range(3)]
