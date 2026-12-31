import re
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from influxdb_client import Point
from influxdb_client.client.exceptions import InfluxDBError

from app.core import config
from app.storage.influxdb import DeviceDataQueue, InfluxDBStorage


@pytest.fixture
def influxdb_params():
    """Create test InfluxDB parameters."""
    return {
        "url": "http://localhost:8086",
        "token": "test-token",
        "org": "test-org",
        "bucket": "test-bucket",
    }


@pytest.fixture
def mock_influxdb_client():
    """Patch the asyncio-native client so start()/shutdown() never touch the network."""
    with patch("app.storage.influxdb.InfluxDBClientAsync") as mock_cls:
        client = MagicMock()
        client.ping = AsyncMock(return_value=True)
        client.close = AsyncMock()
        client.write_api = MagicMock(return_value=AsyncMock())
        mock_cls.return_value = client
        yield client


@pytest.mark.asyncio
async def test_write_points_writes_batch(influxdb_params):
    """write_points awaits ONE batched write for the cycle and counts it."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    await storage.write_points([Point("test").field("value", 1)])
    storage.write_api.write.assert_awaited_once()
    assert storage.write_stats["successful"] == 1


@pytest.mark.asyncio
async def test_write_points_empty_is_noop(influxdb_params):
    """An empty point list must not hit the write API."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    await storage.write_points([])
    storage.write_api.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_write_error_logged_not_raised(influxdb_params):
    """A write failure is caught + counted, never raised — the next cycle retries."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    storage.write_api.write.side_effect = InfluxDBError(message="boom")
    await storage.write_points([Point("test").field("value", 1)])  # must not raise
    assert storage.write_stats["failed"] == 1


@pytest.mark.asyncio
async def test_device_data_queue_add_and_get():
    """Test adding and getting from device data queue."""
    queue = DeviceDataQueue(max_size=10)

    # Add item
    await queue.add_device_data("device1", "monitor1", 100.0, 1234567890)

    # Get item
    item = await queue.get_next_item()

    assert item is not None
    assert item["device_id"] == "device1"
    assert item["watts"] == 100.0


@pytest.mark.asyncio
async def test_device_data_queue_full():
    """Test queue behavior when full."""
    queue = DeviceDataQueue(max_size=1)

    # Fill queue
    await queue.add_device_data("device1", "monitor1", 100.0, 1234567890)

    # Try to add another (should drop)
    await queue.add_device_data("device2", "monitor1", 200.0, 1234567890)

    # Only first item should be retrievable
    item = await queue.get_next_item()
    assert item["device_id"] == "device1"

    # Queue should be empty now
    with patch("app.core.config.QUEUE_TIMEOUT", 0.1):
        item2 = await queue.get_next_item()
        assert item2 is None


@pytest.mark.asyncio
async def test_device_data_queue_name_cache():
    """Test device name caching."""
    queue = DeviceDataQueue()

    # Set and get device name
    await queue.set_device_name("device1", "Test Device")
    name = await queue.get_device_name("device1")

    assert name == "Test Device"

    # Non-existent device
    name2 = await queue.get_device_name("device2")
    assert name2 is None


@pytest.mark.asyncio
async def test_influxdb_storage_init_success(influxdb_params):
    """Test successful InfluxDB storage initialization (no I/O — client opens in start())."""
    storage = InfluxDBStorage(influxdb_params)

    assert storage.bucket == "test-bucket"
    assert storage.org == "test-org"
    # __init__ does no I/O — the async client + queue processor come up in start().
    assert storage.client is None
    assert storage.write_api is None
    assert storage.queue_processor_task is None


@pytest.mark.asyncio
async def test_influxdb_storage_init_validation_error():
    """Test InfluxDB storage initialization with missing parameters."""
    invalid_params = {"url": "http://localhost:8086"}  # Missing required fields

    with pytest.raises(ValueError, match="Missing required InfluxDB parameter: token"):
        InfluxDBStorage(invalid_params)


@pytest.mark.asyncio
async def test_influxdb_storage_init_invalid_url():
    """Test InfluxDB storage initialization with invalid URL."""
    invalid_params = {
        "url": "invalid-url",
        "token": "test-token",
        "org": "test-org",
        "bucket": "test-bucket",
    }

    with pytest.raises(ValueError, match="Invalid InfluxDB URL format"):
        InfluxDBStorage(invalid_params)


@pytest.mark.asyncio
async def test_persist_realtime_data(influxdb_params, mock_influxdb_client):
    """Test persisting realtime sensor data."""
    storage = InfluxDBStorage(influxdb_params)

    # Mock the write_points method
    storage.write_points = AsyncMock()

    await storage.persist_realtime_data(
        monitor_id="monitor1",
        hertz=60.0,
        total_current=10.5,
        total_watts=1200.0,
        epoch=1234567890,
        voltage=[120.0, 120.0],
        devices=[
            {"id": "device1", "name": "Device 1", "w": 100, "icon": "icon1"},
            {
                "id": "device2",
                "name": "Device 2",
                "w": 200,
                "icon": "icon2",
                "sd": {"w": 195, "i": 1.6, "v": 120},
            },
        ],
        channels=[600.0, 600.0],
    )

    storage.write_points.assert_called_once()
    points = storage.write_points.call_args[0][0]

    # Verify we have the expected number of points
    # 1 main + 2 channels + 1 o11y + 2 devices = 6 points
    assert len(points) >= 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "epoch",
    [1e20, -1e20, float("inf"), float("-inf"), float("nan"), True, "1700000000", None],
)
async def test_a_realtime_frame_with_an_unusable_epoch_writes_nothing(
    influxdb_params, epoch, caplog
):
    """The epoch stamps every point of the frame: one that is not a finite number in
    InfluxDB's timestamp range leaves no time to write them at, so the frame is unusable
    and nothing is written, without raising out of the storage layer."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    usable = await storage.persist_realtime_data(
        monitor_id="monitor1",
        hertz=60.0,
        total_current=10.5,
        total_watts=1200.0,
        epoch=epoch,
        voltage=[120.0, 120.0],
        devices=[{"id": "device1", "name": "Device 1", "w": 100}],
        channels=[600.0, 600.0],
    )

    assert usable is False
    storage.write_points.assert_not_called()
    assert "epoch" in caplog.text


@pytest.mark.asyncio
async def test_a_float_epoch_is_written_as_whole_seconds(influxdb_params):
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    usable = await storage.persist_realtime_data(
        monitor_id="monitor1",
        hertz=None,
        total_current=10.5,
        total_watts=1200.0,
        epoch=1700000000.75,
        voltage=[],
        devices=[],
        channels=[],
    )

    assert usable is True
    points = storage.write_points.call_args[0][0]
    assert all(p._time == 1700000000 for p in points)


@pytest.mark.asyncio
async def test_persist_device_data_regular(influxdb_params, mock_influxdb_client):
    """Test persisting regular device data."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    device_data = {
        "device": {
            "id": "device1",
            "name": "Test Device",
            "icon": "lightbulb",
            "last_state": "on",
            "last_state_time": "2024-01-01T12:00:00Z",
        },
        "usage": {
            "avg_monthly_KWH": 50.5,
            "yearly_cost": 12000,
        },  # Will be divided by 100
    }

    await storage.persist_device_data("monitor1", device_data)

    storage.write_points.assert_called_once()
    points = storage.write_points.call_args[0][0]
    assert len(points) == 1


@pytest.mark.asyncio
async def test_persist_device_data_always_on(influxdb_params, mock_influxdb_client):
    """Test persisting always-on device data."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    device_data = {
        "device": {"id": "always_on", "name": "Always On", "icon": "always_on"},
        "usage": {
            "avg_monthly_KWH": 100,
            "comparison": {
                "comparison_text": "Higher than average",
                "cohort": {"id": "cohort1", "state": "CA"},
            },
        },
        "always_on": {
            "devices": [{"id": "ao_device1", "w": 10}, {"id": "ao_device2", "w": 20}]
        },
    }

    await storage.persist_device_data("monitor1", device_data)

    # Should write main point and comparison point
    assert storage.write_points.call_count >= 2

    # Check that devices were queued
    assert storage.device_queue.queue.qsize() == 2


@pytest.mark.asyncio
async def test_persist_timeline_data(influxdb_params, mock_influxdb_client):
    """Test persisting timeline event data."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    await storage.persist_timeline_data(
        monitor_id="monitor1",
        device_id="device1",
        device_name="Test Device",
        time=1234567890,
        event_type="on",
        icon="lightbulb",
        body="Device turned on",
        device_state="on",
        user_device_type="light",
        device_transition_from_state="off",
    )

    storage.write_points.assert_called_once()
    points = storage.write_points.call_args[0][0]
    assert len(points) == 1


@pytest.mark.asyncio
async def test_persist_hello_event(influxdb_params, mock_influxdb_client):
    """Test persisting hello event."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    await storage.persist_hello_event("monitor1", True, 1234567890)

    storage.write_points.assert_called_once()
    points = storage.write_points.call_args[0][0]
    assert len(points) == 1


@pytest.mark.asyncio
async def test_persist_monitor_status(influxdb_params, mock_influxdb_client):
    """Test persisting monitor status."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    monitor_status = {
        "monitor_info": {
            "online": True,
            "version": "2.0.0",
            "wifi_strength": -50,
            "ip_address": "192.168.1.100",
        },
        "signals": {"progress": 100, "status": "OK"},
        "device_detection": {
            "in_progress": [{"name": "Device 1", "icon": "icon1", "progress": 50}],
            "found": [{"name": "Device 2", "icon": "icon2", "progress": 100}],
        },
    }

    await storage.persist_monitor_status("monitor1", monitor_status)

    # Should be called twice: once for monitor info, once for device detection
    assert storage.write_points.call_count == 2


@pytest.mark.asyncio
async def test_process_device_queue_batch(influxdb_params, mock_influxdb_client):
    """Test processing device queue in batches."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    # Add multiple items to queue
    for i in range(3):
        await storage.device_queue.add_device_data(
            f"device{i}", "monitor1", float(i * 10), 1234567890
        )

    # Set device names
    for i in range(3):
        await storage.device_queue.set_device_name(f"device{i}", f"Device {i}")

    # Process batch
    batch = []
    for _ in range(3):
        item = await storage.device_queue.get_next_item()
        if item:
            batch.append(item)

    await storage._process_device_batch(batch)

    storage.write_points.assert_called_once()
    points = storage.write_points.call_args[0][0]
    assert len(points) == 3


@pytest.mark.asyncio
async def test_shutdown(influxdb_params):
    """Test graceful shutdown: remaining items processed + async client closed."""
    storage = InfluxDBStorage(influxdb_params)
    client = AsyncMock()
    storage.client = client  # simulate a connected client

    # Add some items to queue
    await storage.device_queue.add_device_data("device1", "monitor1", 100.0, 1234567890)
    await storage.device_queue.set_device_name("device1", "Device 1")

    storage._process_device_batch = AsyncMock()

    await storage.close()

    assert storage.is_shutting_down is True
    storage._process_device_batch.assert_called_once()
    client.close.assert_awaited_once()


# --------------------------------------------------- connection + write error branches


@pytest.mark.asyncio
async def test_connect_exits_when_influxdb_is_unreachable(
    influxdb_params, mock_influxdb_client
):
    """An unreachable InfluxDB must fail fast at startup, not silently drop every write."""
    mock_influxdb_client.ping = AsyncMock(side_effect=OSError("connection refused"))
    storage = InfluxDBStorage(influxdb_params)
    with pytest.raises(SystemExit):
        await storage.connect()
    # the half-open client is released rather than leaked
    assert storage.client is None


@pytest.mark.asyncio
async def test_connect_exits_when_the_health_check_reports_unhealthy(
    influxdb_params, mock_influxdb_client
):
    mock_influxdb_client.ping = AsyncMock(return_value=False)
    storage = InfluxDBStorage(influxdb_params)
    with pytest.raises(SystemExit):
        await storage.connect()
    assert storage.client is None


@pytest.mark.asyncio
async def test_connect_starts_the_queue_processor_once(
    influxdb_params, mock_influxdb_client
):
    storage = InfluxDBStorage(influxdb_params)
    await storage.connect()
    first = storage.queue_processor_task
    await storage.connect()
    assert storage.queue_processor_task is first
    storage.is_shutting_down = True
    await storage.close()


def _influx_error(status):
    err = InfluxDBError(message="boom")
    err.response = MagicMock()
    err.response.status = status
    return err


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "401 Unauthorized"),
        (404, "404 Not Found"),
        (500, "InfluxDB write failed"),
    ],
    ids=["unauthorized", "missing-bucket", "other"],
)
def test_write_error_guidance_is_actionable(influxdb_params, caplog, status, expected):
    """A 401/404 is an operator misconfiguration — the log must say which, not just 'failed'."""
    storage = InfluxDBStorage(influxdb_params)
    storage._log_write_error(_influx_error(status))
    assert expected in caplog.text


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (
            '{"code": "invalid", "message": "field type conflict"}',
            "field type conflict",
        ),
        (b'{"message": "field type conflict"}', "field type conflict"),
        ("<html>proxy page</html>", None),
        ('{"code": "invalid"}', None),
        ('{"message": {"nested": 1}}', None),
        ("[]", None),
        (None, None),
    ],
    ids=["json", "bytes", "not-json", "no-message", "not-text", "not-object", "empty"],
)
def test_only_the_message_field_is_read_from_a_refusal(influxdb_params, body, reason):
    error = InfluxDBError(message="boom")
    error.response = MagicMock(status=422, data=body)
    assert InfluxDBStorage(influxdb_params)._server_reason(error) == reason


def test_write_error_guidance_names_the_bucket_and_org(influxdb_params, caplog):
    storage = InfluxDBStorage(influxdb_params)
    storage._log_write_error(_influx_error(401))
    assert "test-bucket" in caplog.text
    assert "test-org" in caplog.text


@pytest.mark.asyncio
async def test_write_points_counts_failures(influxdb_params):
    """A failed batch must be counted, so the periodic summary reports real data loss."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    storage.write_api.write = AsyncMock(side_effect=_influx_error(401))
    await storage.write_points([Point("m").field("v", 1), Point("m").field("v", 2)])
    assert storage.write_stats["failed"] == 2
    assert storage.write_stats["successful"] == 0


@pytest.mark.asyncio
async def test_write_points_without_a_write_api_is_a_noop(influxdb_params):
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = None
    await storage.write_points([Point("m").field("v", 1)])
    assert storage.write_stats["successful"] == 0


@pytest.mark.asyncio
async def test_write_points_survives_a_non_influx_error(influxdb_params):
    """Anything the client raises must be counted and logged, never propagated."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    storage.write_api.write = AsyncMock(side_effect=OSError("socket reset"))
    await storage.write_points([Point("m").field("v", 1)])
    assert storage.write_stats["failed"] == 1


@pytest.mark.asyncio
async def test_close_client_is_idempotent(influxdb_params, mock_influxdb_client):
    storage = InfluxDBStorage(influxdb_params)
    await storage.connect()
    storage.is_shutting_down = True
    await storage._close_client()
    await storage._close_client()
    assert storage.client is None
    assert storage.write_api is None


@pytest.mark.asyncio
async def test_close_client_survives_a_failing_close(influxdb_params):
    """Teardown must continue even if releasing the session raises."""
    storage = InfluxDBStorage(influxdb_params)
    storage.client = MagicMock()
    storage.client.close = AsyncMock(side_effect=OSError("already gone"))
    await storage._close_client()
    assert storage.client is None


@pytest.mark.asyncio
async def test_unnamed_devices_never_starve_the_event_loop(influxdb_params):
    """A full batch of always-on contributors with no cached name must not spin the loop.

    The watchdog runs on another thread: a starved loop never reaches its own timeouts, so
    only a cross-thread flag can stop the processor and let the assertion report.
    """
    import asyncio
    import threading

    from app.core import config

    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    for i in range(config.QUEUE_BATCH_SIZE):
        await storage.device_queue.add_device_data(f"ghost{i}", "monitor1", 1.0, 0)

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.01)

    watchdog = threading.Timer(3.0, lambda: setattr(storage, "is_shutting_down", True))
    watchdog.start()
    tick_task = asyncio.create_task(ticker())
    processor = asyncio.create_task(storage.process_device_queue())
    try:
        await asyncio.sleep(1.0)
        ticks_in_one_second = ticks
    finally:
        storage.is_shutting_down = True
        watchdog.cancel()
        await asyncio.wait_for(processor, timeout=5)
        tick_task.cancel()

    assert ticks_in_one_second >= 20, (
        f"event loop starved: {ticks_in_one_second} ticks in 1s"
    )
    assert storage.device_queue.queue.qsize() == 0, (
        "unnamed items must not be re-queued"
    )


@pytest.mark.asyncio
async def test_dropped_unnamed_readings_are_logged_once_per_batch(
    influxdb_params, caplog
):
    """A dropped reading is visible at the default level, once per batch, not per item."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()
    batch = [
        {"device_id": d, "monitor_id": "m", "watts": 1.0, "timestamp": 0}
        for d in ("ghost-a", "ghost-b", "ghost-a")
    ]
    with caplog.at_level("WARNING", logger="storage"):
        await storage._process_device_batch(batch)

    drops = [r for r in caplog.records if "Dropped readings" in r.getMessage()]
    assert len(drops) == 1
    assert "2 always-on device(s)" in drops[0].getMessage()
    storage.write_points.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_partial_write_counts_only_the_dropped_points(influxdb_params):
    """A 422 partial write stored most of the batch: only `dropped=N` points failed."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    error = InfluxDBError(message="partial write: field type conflict ... dropped=1")
    error.response = MagicMock(status=422)
    storage.write_api.write.side_effect = error

    await storage.write_points([Point("m").field("v", float(i)) for i in range(6)])

    assert storage.write_stats["failed"] == 1
    assert storage.write_stats["successful"] == 5


def test_integral_readings_are_written_as_floats():
    """The line protocol carries no `i` suffix for a whole-number reading."""
    from app.storage.influxdb import _num

    line = (
        Point("m").field("watts", _num(1500)).field("on", _num(True)).to_line_protocol()
    )
    assert "watts=1500i" not in line
    assert "watts=1500" in line
    assert "on=true" in line


def test_an_int_too_large_for_a_float_passes_through():
    """float() would raise OverflowError, which no catch on the realtime path expects."""
    from app.storage.influxdb import _num

    assert _num(10**400) == 10**400


@pytest.mark.asyncio
async def test_rest_usage_fields_keep_the_type_sense_sends(influxdb_params):
    """Whole-number usage fields stay integers: existing buckets already hold them so."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()
    detail = {
        "device": {"id": "fridge", "name": "Fridge"},
        "usage": {"avg_monthly_cost": 1500, "avg_monthly_KWH": 30.5},
    }

    await storage.persist_device_data("monitor1", detail)

    line = storage.write_points.call_args[0][0][0].to_line_protocol()
    assert "avg_monthly_cost=1500i" in line
    assert "avg_monthly_KWH=30.5" in line


@pytest.mark.asyncio
async def test_one_unserialisable_field_costs_its_point_not_the_cycle(influxdb_params):
    """A dict where Sense should send a number makes line protocol raise; only that
    device's point may be lost, never the household's mains and every other device."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    await storage.device_queue.set_device_name("tv", "TV")
    await storage.device_queue.set_device_name("fridge", "Fridge")

    await storage.persist_realtime_data(
        monitor_id="m",
        hertz=60.0,
        total_current=12.5,
        total_watts=1450.0,
        epoch=1_760_000_000,
        voltage=[121.0, 120.5],
        devices=[
            {"id": "tv", "w": 55.0, "ao_w": {"w": 3.0}},
            {"id": "fridge", "w": 140.0},
        ],
        channels=[700.0, 750.0],
    )

    storage.write_api.write.assert_awaited_once()
    written = storage.write_api.write.await_args.kwargs["record"]
    lines = [p.to_line_protocol() for p in written]
    assert any(line.startswith("sense_mains,monitor_id=m ") for line in lines)
    assert any("device_name=Fridge" in line for line in lines)
    assert not any("device_name=TV" in line for line in lines)
    assert storage.write_stats == {"successful": 5, "failed": 1, "pending": 0}


@pytest.mark.parametrize(
    "bad_device",
    [None, "fridge", {"id": "x", "sd": None}, {"id": "y", "sd": []}],
    ids=["null", "string", "sd-null", "sd-list"],
)
@pytest.mark.asyncio
async def test_a_malformed_device_entry_is_skipped_not_the_frame(
    influxdb_params, bad_device
):
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    await storage.persist_realtime_data(
        monitor_id="m",
        hertz=60.0,
        total_current=1.0,
        total_watts=100.0,
        epoch=1_760_000_000,
        voltage=[120.0, 120.0],
        devices=[bad_device, {"id": "good", "name": "Good", "w": 5.0}],
        channels=[50.0, 50.0],
    )
    storage.write_api.write.assert_awaited_once()
    lines = [
        p.to_line_protocol()
        for p in storage.write_api.write.await_args.kwargs["record"]
    ]
    assert any(line.startswith("sense_mains,monitor_id=m ") for line in lines)
    assert any("device_id=good" in line for line in lines)


@pytest.mark.asyncio
async def test_a_device_name_ending_in_a_backslash_keeps_its_name(influxdb_params):
    """Line protocol cannot end a tag in `\\`; the client then appends a space and
    InfluxDB stores `Garage ` — a name no device has."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    await storage.device_queue.set_device_name("g", "Garage\\")
    await storage.persist_realtime_data(
        monitor_id="m",
        hertz=60.0,
        total_current=1.0,
        total_watts=100.0,
        epoch=1_760_000_000,
        voltage=[],
        devices=[{"id": "g", "w": 5.0}],
        channels=[],
    )
    lines = [
        p.to_line_protocol()
        for p in storage.write_api.write.await_args.kwargs["record"]
    ]
    device = next(line for line in lines if line.startswith("sense_devices"))
    assert "device_name=Garage," in device or "device_name=Garage " in device
    assert "Garage\\" not in device


@pytest.mark.asyncio
async def test_two_events_in_one_second_are_two_points(influxdb_params):
    """Sense stamps timeline events with milliseconds; at second precision an on and an
    off in the same second share a timestamp and the later one overwrites the earlier."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()
    for t, kind in (
        ("2026-10-25T16:40:00.100Z", "DeviceOn"),
        ("2026-10-25T16:40:00.900Z", "DeviceOff"),
    ):
        await storage.persist_timeline_data(
            monitor_id="m",
            device_id="d",
            device_name="Kettle",
            time=t,
            event_type=kind,
            icon="",
            body="",
            device_state="",
            user_device_type="",
            device_transition_from_state="",
        )
    stamps = {
        call.args[0][0].to_line_protocol().rsplit(" ", 1)[1]
        for call in storage.write_points.await_args_list
    }
    assert len(stamps) == 2, stamps


@pytest.mark.asyncio
async def test_shutdown_writes_the_timeline_events_still_waiting_for_a_name(
    influxdb_params,
):
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()
    await storage.device_queue.set_device_name("ac", "AC Unit")
    await storage.persist_timeline_data(
        monitor_id="m",
        device_id="ac",
        device_name="ac",  # the device-detail cache missed, so it waits for a name
        time="2026-10-25T16:40:00.100Z",
        event_type="DeviceOn",
        icon="",
        body="ac turned on",
        device_state="",
        user_device_type="",
        device_transition_from_state="",
    )
    storage.write_points.assert_not_awaited()

    await storage.close()

    written = [p for call in storage.write_points.await_args_list for p in call.args[0]]
    assert any("device_name=AC\\ Unit" in p.to_line_protocol() for p in written)
    assert storage.timeline_event_queue == {}


@pytest.mark.asyncio
async def test_shutdown_writes_the_batch_the_processor_was_collecting(
    influxdb_params,
):
    import asyncio

    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()
    await storage.device_queue.set_device_name("ao1", "Router")
    processor = asyncio.create_task(storage.process_device_queue())
    storage.queue_processor_task = processor
    await storage.device_queue.add_device_data("ao1", "m", 7.0, 1_760_000_000)
    await asyncio.sleep(0.05)  # taken off the queue, held in the batch being collected

    await storage.close()

    written = [p for call in storage.write_points.await_args_list for p in call.args[0]]
    assert any("device_name=Router" in p.to_line_protocol() for p in written)


@pytest.mark.parametrize("name", [42, ["a"], None])
@pytest.mark.asyncio
async def test_a_non_string_device_name_does_not_escape_the_write(
    influxdb_params, name
):
    """Sense names are untrusted: a number, a list or a null must not raise."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    await storage.persist_realtime_data(
        monitor_id="m",
        hertz=60.0,
        total_current=1.0,
        total_watts=100.0,
        epoch=1_760_000_000,
        voltage=[],
        devices=[{"id": "d", "name": name, "w": 5.0}],
        channels=[],
    )
    storage.write_api.write.assert_awaited_once()


def test_a_name_of_only_backslashes_is_stored_without_a_trailing_backslash():
    from app.storage.influxdb import _tag

    line = (
        Point("m").tag("device_name", _tag("\\\\")).field("v", 1.0).to_line_protocol()
    )
    assert "\\ " not in line.split(" ", 1)[0] + " "


@pytest.mark.asyncio
async def test_shutdown_closes_the_client_even_when_a_queued_event_is_malformed(
    influxdb_params, mock_influxdb_client
):
    storage = InfluxDBStorage(influxdb_params)
    await storage.connect()
    storage.timeline_event_queue["d"] = [
        {
            "monitor_id": "m",
            "device_id": "d",
            "time": "2026-10-25T16:40:00.100Z",
            "event_type": "DeviceOn",
            "icon": "",
            "body": None,  # Sense may send a null body
            "device_state": "",
            "user_device_type": "",
            "device_transition_from_state": "",
        }
    ]

    await storage.close()

    mock_influxdb_client.close.assert_awaited_once()
    assert storage.client is None


@pytest.mark.asyncio
async def test_shutdown_writes_every_queued_device_in_one_batch(influxdb_params):
    """Each write may take up to the InfluxDB timeout; one per device would outlast
    Docker's stop grace."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()
    for device in ("a", "b", "c"):
        await storage.persist_timeline_data(
            monitor_id="m",
            device_id=device,
            device_name=device,
            time="2026-10-25T16:40:00.100Z",
            event_type="DeviceOn",
            icon="",
            body="",
            device_state="",
            user_device_type="",
            device_transition_from_state="",
        )

    await storage.close()

    assert storage.write_points.await_count == 1
    assert len(storage.write_points.await_args.args[0]) == 3


def _lines(storage) -> list[str]:
    return [
        p.to_line_protocol()
        for call in storage.write_points.call_args_list
        for p in call.args[0]
    ]


@pytest.mark.asyncio
async def test_always_on_yearly_cost_is_in_the_same_unit_as_every_device(
    influxdb_params, mock_influxdb_client
):
    """Regular devices write yearly_cost divided by YEARLY_COST_DIVISOR as a float; the
    always_on point wrote the raw 5000i, a hundred times larger under the same name."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock(return_value=True)
    usage = {"yearly_cost": 5000}
    await storage.persist_device_data(
        "m1", {"device": {"id": "fridge", "name": "Fridge"}, "usage": usage}
    )
    await storage.persist_device_data(
        "m1", {"device": {"id": "always_on", "name": "Always On"}, "usage": usage}
    )
    lines = _lines(storage)
    regular = next(x for x in lines if x.startswith(config.MEASUREMENT_DEVICES + ","))
    always_on = next(
        x for x in lines if x.startswith(config.MEASUREMENT_ALWAYS_ON + ",")
    )
    cost = re.compile(r"yearly_cost=([^,\s]+)")
    assert cost.search(always_on)[1] == cost.search(regular)[1]
    assert not cost.search(always_on)[1].endswith("i")


@pytest.mark.asyncio
async def test_always_on_comparison_fields_have_one_type_each(
    influxdb_params, mock_influxdb_client
):
    """InfluxDB fixes a field's type per shard: cohort_avg_w 120 after 120.5, or a count
    of 3.0 after 3, dropped the whole comparison point with a 422."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock(return_value=True)
    for avg, count in ((120.5, 3), (120, 3.0)):
        comparison = {"cohort_avg_w": avg, "count": count, "display_count": count}
        await storage.persist_device_data(
            "m1",
            {
                "device": {"id": "always_on", "name": "Always On"},
                "usage": {"comparison": comparison},
            },
        )
    lines = [
        x
        for x in _lines(storage)
        if x.startswith(config.MEASUREMENT_ALWAYS_ON_COMPARISON + ",")
    ]
    assert len(lines) == 2
    for line in lines:
        assert not re.search(r"cohort_avg_w=[^,\s]+i\b", line), line
        assert re.search(r"\bcount=3i\b", line), line
        assert re.search(r"display_count=3i\b", line), line


def test_a_yearly_cost_sense_spells_oddly_is_converted_or_left_out_never_raised():
    """A numeric string was converted by the old regular path; an int too large for a
    float raised OverflowError past every catch and lost the always_on detail."""
    from app.storage.influxdb import _yearly_cost

    assert _yearly_cost("5000") == 5000 / config.YEARLY_COST_DIVISOR
    assert _yearly_cost(10**400) is None
    assert _yearly_cost("not a number") is None
    assert _yearly_cost(True) is None


def test_a_count_beyond_int64_stays_a_float():
    """1e20 as an int is out of InfluxDB's int64 range: the server refuses the whole
    comparison point."""
    from app.storage.influxdb import _whole

    assert _whole(3.0) == 3 and isinstance(_whole(3.0), int)
    assert _whole(1e20) == 1e20 and isinstance(_whole(1e20), float)
    assert _whole(-(2.0**63)) == -(2**63)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["garbage", "0001-01-01T00:00:00+05:00"])
async def test_one_unusable_event_time_costs_only_its_own_event(influxdb_params, bad):
    """A time before year 1 in UTC overflows when it is written as line protocol."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    for time in (bad, "2026-01-01T00:00:00.123Z"):
        await storage.persist_timeline_data(
            "m", "d", "Fridge", time, "t", "i", "b", "s", "u", "f"
        )
    assert storage.write_stats == {"successful": 1, "failed": 1, "pending": 0}


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["garbage", "0001-01-01T00:00:00+05:00"])
async def test_an_unusable_event_time_leaves_no_event_queued(influxdb_params, bad):
    storage = InfluxDBStorage(influxdb_params)
    storage.write_api = AsyncMock()
    await storage.persist_timeline_data(
        "m", "d", "d", bad, "t", "i", "b", "s", "u", "f"
    )
    await storage.process_queued_timeline_events("d", "Fridge", "fridge")
    assert "d" not in storage.timeline_event_queue


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version", "expected"),
    [
        (7, "user_version=7i"),
        (7.0, "user_version=7i"),
        ("", None),
        (None, None),
        ("7a", None),
        (True, None),
        (7.5, None),
        (2**63, None),
        ({"nested": 1}, None),
    ],
)
async def test_a_data_change_version_is_an_integer_or_left_out(
    influxdb_params, version, expected
):
    """Buckets hold user_version as an integer: any other type is refused and takes the
    whole event with it."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    await storage.persist_data_change_event("m", "ac", version, "g1", None, 1)

    lines = [p.to_line_protocol() for p in storage.write_points.call_args[0][0]]
    event = "data_change_event,device_id=ac,monitor_id=m"
    versions = [] if expected is None else [f"{event} {expected} 1"]
    assert lines == [f'{event} guid="g1" 1', *versions]


@pytest.mark.asyncio
@pytest.mark.parametrize(("guid", "written"), [(None, ""), (12, "12"), ("", "")])
async def test_a_data_change_guid_is_always_text(influxdb_params, guid, written):
    """The field is what keeps an event without a version from being an empty line."""
    storage = InfluxDBStorage(influxdb_params)
    storage.write_points = AsyncMock()

    await storage.persist_data_change_event("m", "ac", None, guid, None, 1)

    lines = [p.to_line_protocol() for p in storage.write_points.call_args[0][0]]
    assert lines == [f'data_change_event,device_id=ac,monitor_id=m guid="{written}" 1']
