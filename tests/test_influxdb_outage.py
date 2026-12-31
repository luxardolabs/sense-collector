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
        self.delay = 0.0
        self.raw: bytes | None = None
        self.body = ""
        self.largest = 2**24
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
                if length > self.largest:
                    status = 504
                if status is None:
                    await asyncio.sleep(3600)
                await asyncio.sleep(self.delay)
                if self.raw is not None:
                    writer.write(self.raw)
                    await writer.drain()
                    return
                if status == 204:
                    self.stored += body.split("\n")
                    query = head.decode().split(" ")[1]
                    self.precisions.append(query.split("precision=")[1].split("&")[0])
                writer.write(
                    f"HTTP/1.1 {status} X\r\nContent-Length: {len(self.body)}\r\n\r\n"
                    f"{self.body}".encode()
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
    monkeypatch.setattr(influxdb, "FIRST_TRY_LIMIT", 3)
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
    assert "Shut down with 2 held points not stored" in caplog.text
    assert storage.write_stats == {"successful": 0, "failed": 2, "pending": 0}


def test_readings_past_the_age_limit_are_dropped(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(held_writes.time, "monotonic", lambda: now)
    held = HeldWrites(max_seconds=600, max_bytes=2**20)
    held.add(_reading(1))
    now += 400
    held.add(_reading(2))
    now += 201
    assert [w.lines for w in held.take(0)] == [b"m v=2i 2"]
    held.settle()
    assert held.pop_dropped() == 1
    assert (held.points, held.size) == (0, 0)


def test_writes_put_back_are_the_oldest_again():
    held = HeldWrites(max_seconds=600, max_bytes=2**20)
    for second in (1, 2, 3):
        held.add(_reading(second))
    taken = held.take(2 * (held_writes._OVERHEAD + 10))
    assert [w.lines for w in taken] == [b"m v=1i 1", b"m v=2i 2"]
    assert held.points == 3
    held.put_back()
    assert [w.lines for w in held.take(2**20)] == [
        b"m v=1i 1",
        b"m v=2i 2",
        b"m v=3i 3",
    ]


@pytest.mark.parametrize("hold", [600, 0], ids=["held", "holding-off"])
@pytest.mark.asyncio
async def test_a_write_cancelled_in_its_first_try_is_not_lost_silently(
    server, storage, monkeypatch, hold
):
    """Shutdown and a reconnect cancel the reader while it waits for InfluxDB."""
    monkeypatch.setattr(config, "INFLUXDB_RETRY_MAX_SECONDS", hold)
    server.answer = None
    task = asyncio.create_task(storage.write_points(_reading(1)))
    await _until(lambda: server.tries == 1)
    task.cancel()
    await asyncio.wait({task})
    assert task.cancelled()
    if hold:
        server.answer = 204
        await _until(lambda: storage._retry_task is None)
        assert server.stored == ["m v=1i 1"]
    assert storage.write_stats["successful"] == (1 if hold else 0)
    assert storage.write_stats["failed"] == (0 if hold else 1)


@pytest.mark.asyncio
async def test_shutdown_stores_a_long_backlog_over_a_slow_network(
    server, storage, monkeypatch
):
    """600 cycles at 20 ms a request: one request each would take 12 s of the 3 there are."""
    monkeypatch.setattr(influxdb, "RETRY_DELAY", 3600)
    server.answer = 503
    for second in range(600):
        await storage.write_points(_reading(second))
    server.answer, server.delay = 204, 0.02
    await storage._finish_held()
    assert server.stored == [f"m v={s}i {s}" for s in range(600)]
    assert storage.write_stats == {"successful": 600, "failed": 0, "pending": 0}


@pytest.mark.asyncio
async def test_shutdown_tries_afresh_when_the_last_try_hangs(server, storage):
    server.answer = None
    await storage.write_points(_reading(1))
    await _until(lambda: server.tries == 2)
    server.answer = 204
    await storage._finish_held()
    assert server.stored == ["m v=1i 1"]


@pytest.mark.asyncio
async def test_held_counts_the_write_being_tried(server, storage):
    server.answer = None
    await storage.write_points(_reading(1))
    await _until(lambda: server.tries == 2)
    await storage.write_points(_reading(2))
    assert storage.write_stats["pending"] == 2


@pytest.mark.asyncio
async def test_no_recovery_is_logged_when_everything_expired(server, storage, caplog):
    """The network is gone: no new reading comes, and the held ones grow too old."""
    caplog.set_level(logging.INFO)
    storage.held.max_seconds = 0.1
    server.answer = 503
    await storage.write_points(_reading(1))
    await _until(lambda: storage._retry_task is None)
    assert "takes writes again" not in caplog.text.replace("until InfluxDB takes", "")
    assert "without InfluxDB: 1 points lost" in caplog.text


@pytest.mark.asyncio
async def test_each_reason_is_logged_once(server, storage, caplog):
    """InfluxDB is back but refuses the token: the operator has to learn that."""
    server.answer = 503
    await storage.write_points(_reading(1))
    server.answer = 401
    await asyncio.sleep(0.3)
    messages = [r.getMessage() for r in caplog.records]
    assert len([m for m in messages if "401 Unauthorized" in m]) == 1
    assert len([m for m in messages if "Holding" in m]) == 1


@pytest.mark.asyncio
async def test_what_is_lost_while_catching_up_is_logged(
    server, storage, caplog, monkeypatch
):
    monkeypatch.setattr(influxdb, "RETRY_LOG_INTERVAL", 0.05)
    monkeypatch.setattr(influxdb, "BATCH_BYTES", 1)
    storage.held.max_bytes = 5 * (held_writes._OVERHEAD + 10)
    server.answer = 503
    for second in range(20):
        await storage.write_points(_reading(second))
    server.answer, server.delay = 204, 0.05
    await _until(lambda: storage._retry_task is None)
    assert "InfluxDB outage" in caplog.text and "15 lost" in caplog.text


@pytest.mark.asyncio
async def test_a_short_token_in_a_malformed_answer_is_not_logged(
    server, storage, caplog
):
    storage.token = "short-tok-12"
    server.raw = b"HTTP/1.1 502 Bad\r\nAuthorization : Token short-tok-12\r\n\r\n"
    await storage.write_points(_reading(1))
    assert "InfluxDB did not answer a write" in caplog.text
    assert "short-tok-12" not in caplog.text


@pytest.mark.asyncio
async def test_a_name_that_is_not_valid_text_costs_only_its_own_point(server, storage):
    server.answer = 503
    await storage.write_points(_reading(1))
    broken = Point("m").tag("device_name", "Lamp \ud83d").field("v", 1).time(2, "s")
    assert await storage.write_points([broken, *_reading(3)]) is False
    assert storage.write_stats == {"successful": 0, "failed": 1, "pending": 2}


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


@pytest.mark.asyncio
async def test_a_page_in_place_of_influxdb_is_an_outage(server, storage, caplog):
    """A gateway's maintenance page, or the login page it redirects to, answers 200."""
    caplog.set_level(logging.INFO)
    server.answer = 200
    for second in (1, 2):
        await storage.write_points(_reading(second))
    await asyncio.sleep(0.1)
    assert storage.write_stats == {"successful": 0, "failed": 0, "pending": 2}
    assert "NotInfluxDBError" in caplog.text
    server.answer = 204
    await _until(lambda: storage._retry_task is None)
    assert server.stored == ["m v=1i 1", "m v=2i 2"]


@pytest.mark.asyncio
async def test_a_point_without_any_value_is_not_an_outage(server, storage):
    """InfluxDB answers a write of nothing with a 500."""
    empty = Point("m").field("v", None).time(1, write_precision="s")
    assert await storage.write_points([empty]) is False
    assert server.tries == 0
    assert await storage.write_points([empty, *_reading(2)]) is False
    assert server.stored == ["m v=2i 2"]
    assert storage.write_stats == {"successful": 1, "failed": 2, "pending": 0}


@pytest.mark.asyncio
async def test_a_hanging_try_does_not_make_new_readings_the_ones_dropped(
    server, storage
):
    storage.held.max_bytes = 80 * (held_writes._OVERHEAD + 10)
    server.answer = 503
    for second in range(80):
        await storage.write_points(_reading(second))
    tries = server.tries
    server.answer = None
    await _until(lambda: server.tries > tries)
    for second in range(80, 160):
        await storage.write_points(_reading(second))
    for write in storage.held._writes:
        assert int(write.lines.split()[-1]) >= 80
    assert len(storage.held._writes) >= 60


@pytest.mark.asyncio
async def test_one_refused_cycle_in_a_long_backlog_is_found_quickly(server, storage):
    server.answer = 503
    for second in range(600):
        await storage.write_points(_reading(second))
    server.refuse_line = "v=333i"
    server.answer = 204
    tries = server.tries
    await _until(lambda: storage._retry_task is None)
    assert sorted(int(x.split()[-1]) for x in server.stored) == [
        s for s in range(600) if s != 333
    ]
    assert storage.write_stats == {"successful": 599, "failed": 1, "pending": 0}
    assert server.tries - tries < 40


@pytest.mark.parametrize("longer", [1, 2], ids=["first", "second"])
@pytest.mark.asyncio
async def test_a_refused_cycle_longer_than_its_neighbour_is_found(
    server, storage, longer
):
    server.answer = 503
    for second in (1, 2):
        text = "x" * (500 if second == longer else 1)
        await storage.write_points([Point("m").field("v", text).time(second, "s")])
    server.refuse_line = "xx"
    server.answer = 204
    await _until(lambda: storage._retry_task is None)
    assert server.stored == [f'm v="x" {3 - longer}']
    assert storage.write_stats == {"successful": 1, "failed": 1, "pending": 0}


@pytest.mark.asyncio
async def test_a_try_that_times_out_is_made_smaller(server, storage, monkeypatch):
    """A server too slow for a large request still takes small ones."""
    sizes: list[int] = []
    real = storage.write_api.write

    async def slow_for_large(**what):
        sizes.append(len(what["record"]))
        if sizes[-1] > 200:
            raise TimeoutError
        return await real(**what)

    server.answer = 503
    for second in range(100):
        await storage.write_points(_reading(second))
    server.answer = 204
    monkeypatch.setattr(storage.write_api, "write", slow_for_large)
    await _until(lambda: storage._retry_task is None)
    assert server.stored == [f"m v={s}i {s}" for s in range(100)]


@pytest.mark.asyncio
async def test_the_end_line_counts_what_a_partial_refusal_stored(
    server, storage, caplog
):
    """InfluxDB stores a refused write's good points and names how many it dropped."""
    caplog.set_level(logging.INFO)
    server.answer = 503
    await storage.write_points([*_reading(1), *_reading(2), *_reading(3)])
    server.answer = 422
    server.body = '{"message": "partial write: field type conflict dropped=1"}'
    await _until(lambda: storage._retry_task is None)
    assert storage.write_stats == {"successful": 2, "failed": 1, "pending": 0}
    assert "2 held points stored, 1 lost" in caplog.text


@pytest.mark.asyncio
async def test_a_gateways_other_refusal_does_not_empty_what_is_held(server, storage):
    """nginx answers 405 to a write that reaches a static maintenance page."""
    server.answer = 405
    for second in (1, 2):
        assert await storage.write_points(_reading(second))
    server.answer = 204
    await _until(lambda: storage._retry_task is None)
    assert server.stored == ["m v=1i 1", "m v=2i 2"]


@pytest.mark.asyncio
async def test_a_gateways_timeout_makes_the_next_try_smaller(server, storage):
    server.answer = 503
    for second in range(100):
        await storage.write_points(_reading(second))
    server.largest = 200
    server.answer = 204
    await _until(lambda: storage._retry_task is None)
    assert server.stored == [f"m v={s}i {s}" for s in range(100)]


@pytest.mark.asyncio
async def test_shutdown_stores_what_is_held_whatever_the_device_queue_holds(
    server, storage, monkeypatch
):
    monkeypatch.setattr(influxdb, "RETRY_DELAY", 3600)
    monkeypatch.setattr(config, "QUEUE_TIMEOUT", 0.01)
    server.answer = 503
    await storage.write_points(_reading(1))
    server.answer = 204
    storage.device_queue.queue.put_nowait(
        {"device_id": ["odd"], "monitor_id": "1", "watts": 1.0, "timestamp": 1}
    )
    with pytest.raises(TypeError):
        await storage.close()
    assert server.stored == ["m v=1i 1"]
    assert storage.client is None
