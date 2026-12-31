"""InfluxDBStorage against a REAL InfluxDB — the image the bundled stacks run.

`make test` starts an ephemeral InfluxDB (compose profile `test`, service
`sense_test_influxdb`) on an isolated network and passes its coordinates as TEST_INFLUXDB_*.
These tests write through the collector's own storage layer and read the points back with
Flux, so line protocol, precision, tags and auth are proven against the server, not a mock.
"""

import asyncio
import json
import logging
import os
import time
import uuid
from datetime import UTC, datetime

import pytest
from influxdb_client.client.exceptions import InfluxDBError
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync

from app.collector.client import SenseCollector
from app.core import config
from app.core.logging_config import configure_logging
from app.storage.influxdb import InfluxDBStorage

ENV_KEYS = ("url", "token", "org", "bucket")


@pytest.fixture
def influx_params() -> dict[str, str]:
    params = {k: os.environ.get(f"TEST_INFLUXDB_{k.upper()}", "") for k in ENV_KEYS}
    missing = [f"TEST_INFLUXDB_{k.upper()}" for k, v in params.items() if not v]
    if missing:
        pytest.fail(
            f"{', '.join(missing)} unset — run the suite with `make test`, which starts "
            "the real InfluxDB these tests write to"
        )
    return params


async def _query(params: dict[str, str], flux: str) -> list[dict[str, object]]:
    async with InfluxDBClientAsync(
        url=params["url"], token=params["token"], org=params["org"]
    ) as client:
        tables = await client.query_api().query(flux)
    return [record.values for table in tables for record in table.records]


@pytest.mark.asyncio
async def test_realtime_cycle_round_trips(influx_params: dict[str, str]) -> None:
    monitor_id = f"live-{uuid.uuid4().hex[:12]}"
    epoch = int(time.time()) - 5
    storage = InfluxDBStorage(influx_params)
    await storage.connect()
    try:
        await storage.device_queue.set_device_name("dev-fridge", "Fridge")
        await storage.persist_realtime_data(
            monitor_id=monitor_id,
            hertz=60.0,
            total_current=12.5,
            total_watts=1450.0,
            epoch=epoch,
            voltage=[121.0, 120.5],
            devices=[{"id": "dev-fridge", "name": "dev-fridge", "w": 140.0}],
            channels=[700.0, 750.0],
        )
    finally:
        await storage.close()

    # 1 mains total + 2 legs + 1 o11y + 1 device, all in one batch.
    assert storage.write_stats == {"successful": 5, "failed": 0, "pending": 0}

    rows = await _query(
        influx_params,
        f'from(bucket: "{influx_params["bucket"]}") |> range(start: -1h) '
        f'|> filter(fn: (r) => r.monitor_id == "{monitor_id}")',
    )
    by_key = {
        (r["_measurement"], r.get("leg"), r.get("device_name"), r["_field"]): r
        for r in rows
    }

    mains = by_key[("sense_mains", None, None, "watts")]
    assert mains["_value"] == 1450.0
    # Written with second precision at the payload's epoch, not the write time.
    assert mains["_time"] == datetime.fromtimestamp(epoch, UTC)
    assert by_key[("sense_mains", "L2", None, "voltage")]["_value"] == 120.5
    # The device is tagged with the cached friendly name, not the raw id in the payload.
    assert by_key[("sense_devices", None, "Fridge", "watts")]["_value"] == 140.0
    assert ("sense_o11y", None, None, "time_difference") in by_key


@pytest.mark.asyncio
async def test_rejected_token_is_counted_not_raised(
    influx_params: dict[str, str],
) -> None:
    storage = InfluxDBStorage({**influx_params, "token": "not-a-valid-token"})
    # ping() is unauthenticated, so connect succeeds; the write is what the server refuses.
    await storage.connect()
    try:
        await storage.persist_monitor_status(
            f"live-{uuid.uuid4().hex[:12]}", {"monitor_info": {"online": True}}
        )
    finally:
        await storage.close()

    assert storage.write_stats["successful"] == 0
    assert storage.write_stats["failed"] == 1


@pytest.mark.asyncio
async def test_integral_json_numbers_do_not_conflict_with_float_fields(
    influx_params: dict[str, str],
) -> None:
    """InfluxDB fixes a field's type per shard: an int after a float is refused (422).

    Sense spells most readings as floats, but a whole number can arrive as a JSON int and
    an omitted device `w` defaults to 0. Both frames must land, whichever comes first.
    """
    monitor_id = f"live-{uuid.uuid4().hex[:12]}"
    epoch = int(time.time()) - 10
    storage = InfluxDBStorage(influx_params)
    await storage.connect()
    try:
        await storage.device_queue.set_device_name("dev-tv", "TV")
        frame = {
            "monitor_id": monitor_id,
            "total_current": 12,
            "voltage": [121, 120],
        }
        await storage.persist_realtime_data(
            **frame,
            hertz=60.0,
            total_watts=1450.0,
            epoch=epoch,
            devices=[{"id": "dev-tv", "w": 55.5, "sd": {"w": 1.5, "v": 120.0}}],
            channels=[700.0, 750.0],
        )
        await storage.persist_realtime_data(
            **frame,
            hertz=60,
            total_watts=1500,
            epoch=epoch + 1,
            devices=[{"id": "dev-tv", "sd": {"w": 2, "v": 120}}],
            channels=[700, 800],
        )
    finally:
        await storage.close()

    rows = await _query(
        influx_params,
        f'from(bucket: "{influx_params["bucket"]}") |> range(start: -1h) '
        f'|> filter(fn: (r) => r.monitor_id == "{monitor_id}")',
    )
    second = {
        (r["_measurement"], r.get("leg"), r["_field"]): r["_value"]
        for r in rows
        if r["_time"] == datetime.fromtimestamp(epoch + 1, UTC)
    }
    assert second[("sense_mains", None, "watts")] == 1500.0
    assert second[("sense_mains", None, "hertz")] == 60.0
    assert second[("sense_mains", "L2", "watts")] == 800.0
    assert second[("sense_devices", None, "watts")] == 0.0
    assert second[("sense_devices", None, "sd_watts")] == 2.0
    assert storage.write_stats["failed"] == 0


@pytest.mark.asyncio
async def test_a_refused_write_is_logged_with_the_servers_reason(
    influx_params: dict[str, str],
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A field-type conflict (422) keeps the server's reason in the log line, and none of the
    response headers the client's ApiException quotes beside it."""
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", root.handlers[:])
    monkeypatch.setattr(logging.Logger, "makeRecord", logging.Logger.makeRecord)
    configure_logging(service="s", version="v")
    measurement = f"conflict_{uuid.uuid4().hex[:10]}"
    async with InfluxDBClientAsync(
        url=influx_params["url"], token=influx_params["token"], org=influx_params["org"]
    ) as client:
        write = client.write_api()
        await write.write(bucket=influx_params["bucket"], record=f"{measurement} f=1i")
        with pytest.raises(InfluxDBError) as refused:
            await write.write(
                bucket=influx_params["bucket"], record=f'{measurement} f="s"'
            )
    assert "conflict" in str(refused.value)

    InfluxDBStorage(influx_params)._log_write_error(refused.value)

    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x]
    (line,) = [x for x in lines if x["logger"] == "storage"]
    assert "conflict" in line["message"], line["message"]
    assert "withheld" not in line["message"]
    assert "HTTP 422" in line["message"]
    assert "X-Influxdb" not in line["message"]


@pytest.mark.asyncio
async def test_a_timeline_event_is_accepted_whole(
    influx_params: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """InfluxDB answers 422 to a field named `time`, the point's own timestamp column. An event
    is written at once when its device has a name, and from the queue once it gets one."""
    monitor_id = f"live-{uuid.uuid4().hex[:12]}"
    epoch = int(time.time()) - 5
    storage = InfluxDBStorage(influx_params)
    await storage.connect()
    try:
        for device_id, name in (("dev-oven", "Oven"), ("dev-ac", "dev-ac")):
            await storage.persist_timeline_data(
                monitor_id=monitor_id,
                device_id=device_id,
                device_name=name,
                time=epoch,
                event_type="new_timeline",
                icon="stove",
                body=f"{name} turned on",
                device_state="DeviceOn",
                user_device_type="Oven",
                device_transition_from_state="DeviceOff",
            )
        await storage.process_queued_timeline_events("dev-ac", "AC Unit", "ac")
    finally:
        await storage.close()

    assert "write failed" not in caplog.text
    assert storage.write_stats == {"successful": 2, "failed": 0, "pending": 0}
    rows = await _query(
        influx_params,
        f'from(bucket: "{influx_params["bucket"]}") |> range(start: -1h) '
        f'|> filter(fn: (r) => r.monitor_id == "{monitor_id}" and r._field == "body")',
    )
    assert {r["device_name"]: r["_value"] for r in rows} == {
        "Oven": "Oven turned on",
        "AC Unit": "AC Unit turned on",
    }
    assert all(
        isinstance(r["_time"], datetime) and int(r["_time"].timestamp()) == epoch
        for r in rows
    )


@pytest.fixture
def data_change_measurement(monkeypatch: pytest.MonkeyPatch) -> str:
    """A measurement of the test's own: InfluxDB fixes a field's type per measurement."""
    name = f"data_change_{uuid.uuid4().hex[:12]}"
    monkeypatch.setattr(config, "MEASUREMENT_DATA_CHANGE", name)
    return name


async def _send_data_changes(
    params: dict[str, str], payloads: list[dict[str, object]]
) -> dict[str, int]:
    """Send Sense payloads through the collector's own handler into InfluxDB."""
    storage = InfluxDBStorage(params)
    collector = SenseCollector("user", "password", storage)
    collector.monitor_id = "m1"
    await storage.connect()
    try:
        for payload in payloads:
            await collector.handle_data_change(payload)
    finally:
        await storage.close()
    return dict(storage.write_stats)


async def _data_changes(
    params: dict[str, str], measurement: str
) -> list[dict[str, object]]:
    """Each stored event as its fields, oldest first."""
    events: dict[object, dict[str, object]] = {}
    for row in await _query(
        params,
        f'from(bucket: "{params["bucket"]}") |> range(start: -1h) '
        f'|> filter(fn: (r) => r._measurement == "{measurement}")',
    ):
        events.setdefault(row["_time"], {})[str(row["_field"])] = row["_value"]
    return [events[time] for time in sorted(events, key=str)]


@pytest.mark.asyncio
async def test_data_changes_in_one_second_are_all_kept(
    influx_params: dict[str, str], data_change_measurement: str
) -> None:
    """Sense leaves the version out as a monitor comes back online, and an event with no
    device shares its tags with every other one."""
    # start early in a second, so the three events share it
    await asyncio.sleep(1.02 - time.time() % 1)
    stats = await _send_data_changes(
        influx_params, [{"user_version": 7, "guid": "g1"}, {"guid": "g2"}, {"guid": 3}]
    )
    assert stats["failed"] == 0
    assert await _data_changes(influx_params, data_change_measurement) == [
        {"guid": "g1", "user_version": 7},
        {"guid": "g2"},
        {"guid": "3"},
    ]


@pytest.mark.asyncio
async def test_a_data_change_with_a_null_guid_is_kept(
    influx_params: dict[str, str], data_change_measurement: str
) -> None:
    stats = await _send_data_changes(influx_params, [{"guid": None}])
    assert stats == {"successful": 1, "failed": 0, "pending": 0}
    assert len(await _data_changes(influx_params, data_change_measurement)) == 1


@pytest.mark.asyncio
async def test_a_shard_with_a_text_version_costs_the_version_not_the_event(
    influx_params: dict[str, str], data_change_measurement: str
) -> None:
    async with InfluxDBClientAsync(
        url=influx_params["url"],
        token=influx_params["token"],
        org=influx_params["org"],
    ) as client:
        await client.write_api().write(
            bucket=influx_params["bucket"],
            record=f'{data_change_measurement},device_id=old guid="g0",user_version=""',
        )
    stats = await _send_data_changes(influx_params, [{"user_version": 7, "guid": "g1"}])
    assert stats == {"successful": 1, "failed": 1, "pending": 0}
    events = await _data_changes(influx_params, data_change_measurement)
    assert events[-1] == {"guid": "g1"}
