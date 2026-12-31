import asyncio
import contextlib
import json
import logging
import math
import re
import time
from datetime import UTC, datetime
from typing import Any

import aiohttp
import pytz
from dateutil import parser
from influxdb_client import Point
from influxdb_client.client.exceptions import InfluxDBError
from influxdb_client.client.influxdb_client_async import InfluxDBClientAsync
from influxdb_client.client.write_api_async import WriteApiAsync

from app.core import config
from app.core.privacy import hide_tokens
from app.storage.held_writes import HeldWrite, HeldWrites
from app.utils.logging import storage_logger

# Expected failures when turning an untrusted payload into points: a missing or renamed key,
# a wrong-shaped value, a short list. Excludes AttributeError and friends on purpose — a
# broken collector must surface, not disappear into a log line.
MALFORMED_PAYLOAD = (KeyError, IndexError, TypeError, ValueError)

# The above plus what an actual InfluxDB write can fail with.
WRITE_ERRORS = (*MALFORMED_PAYLOAD, OSError, InfluxDBError)


class NotInfluxDBError(ConnectionError):
    """Something else answered a write: a gateway's page, or the login page it redirects to."""


# What says InfluxDB is not there, or not ready, whatever the write holds.
NO_ANSWER = (OSError, TimeoutError, aiohttp.ClientError)
NOT_WRITTEN = (InfluxDBError, *NO_ANSWER)
# The answers that refuse the data itself. Later writes can get past any other: a token,
# organization or bucket still being restored, a rate limit, a gateway's page.
_REFUSED_STATUS = frozenset({400, 413, 422})
# The answers of a server or a gateway that gave up waiting.
_TIMEOUT_STATUS = frozenset({408, 504})
# Seconds a cycle's own write may take before it is held: the WebSocket reader waits for it,
# and 30 seconds without a power update make the collector reconnect to Sense.
FIRST_TRY_LIMIT = 3
# Seconds between tries while InfluxDB takes no writes, doubled up to the second one.
RETRY_DELAY = 1
RETRY_DELAY_CAP = 10
RETRY_LOG_INTERVAL = 60
# At most about how much of what is held goes into one request, and what share of the size
# limit: what is being sent cannot be dropped to make room for newer readings.
BATCH_BYTES = 1024**2
BATCH_SHARE = 8
# Seconds shutdown spends on storing what is held; Docker kills the container after 10.
CLOSE_LIMIT = 3

_DROPPED = re.compile(r"dropped=(\d{1,18})")

# InfluxDB quotes the refused line, device names included, in a parse error. Greedy to
# the last quote, since a name can hold one, and to the end when none closes it.
_QUOTED_LINE = re.compile(r"(unable to parse )'(?:.*'|.*)", re.DOTALL)
_REASON_LOGGED = 300


def _status(error: BaseException) -> int | None:
    """The HTTP status of the answer an InfluxDB client error carries, if it has one."""
    status = getattr(getattr(error, "response", None), "status", None)
    return status if isinstance(status, int) else None


def _worth_retrying(error: Exception) -> bool:
    """Whether the same write can succeed later. Sending it twice stores it once: a point
    with the same tags and time replaces itself."""
    if isinstance(error, NO_ANSWER):
        return True
    status = _status(error)
    return status is not None and status not in _REFUSED_STATUS


def _tag(value: Any) -> Any:
    """A tag value line protocol can carry exactly: it cannot end in a backslash (the
    client then appends a space, and InfluxDB stores a name no device has). A non-string
    passes through: Point.tag stringifies it, and leaves None out."""
    if not isinstance(value, str):
        return value
    return value.rstrip("\\") or value.replace("\\", "/")


def _as_float(value: Any) -> float | None:
    """`value` as a float, or None when it is not a number (or a numeric string)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except TypeError, ValueError, OverflowError:
        return None


def _whole(value: Any) -> Any:
    """A count as an int, so `3.0` and `3` land in the same integer field. Anything that
    is not a whole number, or is beyond InfluxDB's int64 range, passes through unchanged."""
    if isinstance(value, float) and value.is_integer() and -(2**63) <= value < 2**63:
        return int(value)
    return value


def _version_number(value: Any) -> int | None:
    """A version as an int, the type buckets hold it in, or None when it is not a whole
    number within int64. Sense leaves the version out of some data changes: the field is
    then left out too, because InfluxDB refuses the event over a field of another type."""
    number = _whole(value)
    if isinstance(number, bool) or not isinstance(number, int):
        return None
    return number if -(2**63) <= number < 2**63 else None


def _yearly_cost(value: Any) -> float | None:
    """Sense's yearly_cost (cents) in the unit every device's field carries: a float
    divided by YEARLY_COST_DIVISOR. A numeric string is converted too. None when it is no
    number (or too large for a float), so the field is left out instead of losing the
    point."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        return float(value) / config.YEARLY_COST_DIVISOR
    except ValueError, OverflowError:
        return None


def _event_precision(time: Any) -> str:
    """Sense stamps timeline events with milliseconds (ISO strings); at second precision
    an on and an off in the same second would share a timestamp and overwrite."""
    return "ms" if isinstance(time, str) else "s"


# InfluxDB stores a timestamp as int64 nanoseconds: seconds outside this range cannot be written.
_MAX_EPOCH_SECONDS = (2**63 - 1) // 1_000_000_000


def _epoch_seconds(value: Any) -> int | None:
    """A realtime frame's epoch as whole seconds, or None when it is not a finite number
    InfluxDB can store (a bool, a string, NaN, infinity, or beyond the int64-nanosecond
    range all have no time to write at)."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if not math.isfinite(value) or not 0 <= value <= _MAX_EPOCH_SECONDS:
        return None
    return int(value)


def _num(value: Any) -> Any:
    """A realtime reading as float, so its InfluxDB field type never depends on spelling.

    InfluxDB fixes a field's type per shard and refuses a later write of the other type, so
    a JSON `60` after `60.0` (or a defaulted `0`) would drop the whole line. Realtime
    readings are floats in every captured payload, so float is the type buckets already
    hold. REST usage fields are not passed through here: Sense sends some of them (cents)
    as whole numbers, which buckets already hold as integers. Booleans, non-numbers and an
    int too large for a float pass through unchanged.
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return value
    try:
        return float(value)
    except OverflowError:
        return value


class DeviceDataQueue:
    """Manages device data queue with size limits and proper async handling."""

    def __init__(self, max_size: int = 1000):
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=max_size)
        self.device_name_cache: dict[str, str] = {}
        self.cache_lock = asyncio.Lock()

    async def add_device_data(
        self, device_id: str, monitor_id: str, watts: float, timestamp: int
    ) -> None:
        """Add device data to queue for processing. Drops (does not block) when full."""
        try:
            # put_nowait (not await put) so a full queue drops the newest item instead of
            # blocking the caller forever — await put() never raises QueueFull.
            self.queue.put_nowait(
                {
                    "device_id": device_id,
                    "monitor_id": monitor_id,
                    "watts": watts,
                    "timestamp": timestamp,
                }
            )
        except asyncio.QueueFull:
            storage_logger.warning(
                "Device data queue full, dropping data for device %s", device_id
            )

    async def get_device_name(self, device_id: str) -> str | None:
        """Get cached device name."""
        async with self.cache_lock:
            return self.device_name_cache.get(device_id)

    async def set_device_name(self, device_id: str, name: str) -> None:
        """Cache device name (bounded, FIFO eviction)."""
        async with self.cache_lock:
            # device_id originates from remote payloads — cap the cache so it can't grow
            # without limit. Names are re-populated hourly by fetch_devices, so evicting the
            # oldest is harmless in practice.
            if (
                device_id not in self.device_name_cache
                and len(self.device_name_cache) >= config.DEVICE_CACHE_MAX_SIZE
            ):
                del self.device_name_cache[next(iter(self.device_name_cache))]
            self.device_name_cache[device_id] = name

    async def get_next_item(self) -> dict[str, Any] | None:
        """Get next item from queue with timeout."""
        try:
            return await asyncio.wait_for(
                self.queue.get(), timeout=config.QUEUE_TIMEOUT
            )
        except TimeoutError:
            return None


class InfluxDBStorage:
    """Handles all InfluxDB storage operations with proper error handling and cleanup."""

    def __init__(self, influxdb_params: dict[str, str]):
        # Validate connection parameters
        self._validate_params(influxdb_params)

        self.url = influxdb_params["url"]
        self.token = influxdb_params["token"]
        self.bucket = influxdb_params["bucket"]
        self.org = influxdb_params["org"]

        # Fleet ingestion standard: the asyncio-native client (aiohttp). It must be created
        # inside a running loop, so __init__ only validates config — connect() opens the
        # connection. Every cycle's write is awaited inline; only what InfluxDB does not take
        # is held, and _store_held() writes it once InfluxDB is back.
        self.client: InfluxDBClientAsync | None = None
        self.write_api: WriteApiAsync | None = None

        # Device data queue with proper async handling
        self.device_queue = DeviceDataQueue(max_size=config.QUEUE_SIZE_DEVICE)
        self.is_shutting_down = False
        self.queue_processor_task: asyncio.Task[None] | None = None

        # Queue for timeline events awaiting device names
        self.timeline_event_queue: dict[str, list[dict[str, Any]]] = {}
        self.timeline_queue_lock = asyncio.Lock()

        # Track write statistics
        self.write_stats = {"successful": 0, "failed": 0, "pending": 0}

        self.held = HeldWrites(
            config.INFLUXDB_RETRY_MAX_SECONDS, config.INFLUXDB_RETRY_MAX_MB * 1024**2
        )
        self._retry_task: asyncio.Task[None] | None = None
        self._closing = asyncio.Event()
        # What the current outage has been logged for; empty when there is none.
        self._outage_reasons: set[int | str] = set()
        self._failed_before_outage = 0

    async def connect(self) -> None:
        """Open the asyncio-native InfluxDB connection and start the queue processor.

        The async client must be created inside a running loop. ping() (unauthenticated)
        fails fast on an unreachable/unhealthy server; auth/bucket problems instead surface
        on the first write (see write_points) and are retried.
        """
        self.client = InfluxDBClientAsync(
            url=self.url,
            token=self.token,
            org=self.org,
            timeout=config.INFLUXDB_TIMEOUT,
            enable_gzip=config.INFLUXDB_ENABLE_GZIP,
        )
        try:
            healthy = await self.client.ping()
        except Exception as e:
            await self._close_client()
            storage_logger.error(
                "Could not reach InfluxDB at %s: %s: %s", self.url, type(e).__name__, e
            )
            raise SystemExit(1) from None
        if not healthy:
            await self._close_client()
            storage_logger.error("InfluxDB health check failed at %s", self.url)
            raise SystemExit(1)

        self.write_api = self.client.write_api()
        storage_logger.info("Successfully connected to InfluxDB")
        if self.queue_processor_task is None:
            self.queue_processor_task = asyncio.create_task(self.process_device_queue())

    async def _close_client(self) -> None:
        """Close the async client if open (releases the aiohttp session), ignoring errors."""
        if self.client is not None:
            # swallowed-exceptions: best-effort release of the aiohttp session on shutdown;
            # a failure here must not stop the rest of the teardown from running.
            # Still true at b15ee4503c (added 2026-09-05, reviewed 2026-12-20)
            with contextlib.suppress(OSError, InfluxDBError):
                await self.client.close()
            self.client = None
            self.write_api = None

    def _validate_params(self, params: dict[str, str]) -> None:
        """Validate InfluxDB connection parameters."""
        required = ["url", "token", "org", "bucket"]
        for key in required:
            if not params.get(key):
                raise ValueError(f"Missing required InfluxDB parameter: {key}")

        # Validate URL format
        url = params["url"]
        if not url.startswith(("http://", "https://")):
            raise ValueError(f"Invalid InfluxDB URL format: {url}")

    async def write_points(self, points: list[Point]) -> bool:
        """Write the cycle's points as ONE batched async write, awaited inline; True when
        every point was written, or is held until InfluxDB takes writes again.

        Each Point already carries its own timestamp precision (set in the persist methods),
        so no write_precision is passed here. Auth/bucket errors are logged with actionable
        guidance but never crash the collector.
        """
        if not points:
            return True
        if self.write_api is None:
            return False

        # A value line protocol cannot carry (a dict or list where Sense should send a
        # number, a name that is not valid text) raises while the client serialises the batch, which would lose every point
        # in it. Such a point is set aside alone.
        writable: list[Point] = []
        for point in points:
            try:
                line = point.to_line_protocol().encode()
            except (TypeError, ValueError, OverflowError) as e:
                self.write_stats["failed"] += 1
                storage_logger.error("Dropping one unwritable point: %s", e)
                continue
            if line:
                writable.append(point)
            else:
                # InfluxDB answers a write of nothing with a 500, as if it were down.
                self.write_stats["failed"] += 1
                storage_logger.error("Dropping one point without any value")
        lost = len(points) - len(writable)
        points = writable
        if not points:
            return False

        if self._retry_task is not None:
            self._hold(points)
            return lost == 0

        can_hold = config.INFLUXDB_RETRY_MAX_SECONDS > 0
        try:
            # Guard the eager line-protocol serialization — only pay it when DEBUG is on.
            if storage_logger.isEnabledFor(logging.DEBUG):
                for p in points:
                    storage_logger.debug("Writing point: %s", p.to_line_protocol())
            async with asyncio.timeout(self._first_try_limit() if can_hold else None):
                await self._write(self.write_api, record=points)
            self.write_stats["successful"] += len(points)
        except asyncio.CancelledError:
            # Shutdown or a reconnect: whether InfluxDB took the write is not known.
            if can_hold:
                self._hold(points)
            else:
                self.write_stats["failed"] += len(points)
            raise
        except NOT_WRITTEN as e:
            if not can_hold or not _worth_retrying(e):
                self._count_failed_write(e, len(points))
                return False
            self._log_outage(e)
            self._hold(points)
        except Exception:
            self.write_stats["failed"] += len(points)
            storage_logger.exception("Error writing to InfluxDB")
            return False
        return lost == 0

    async def _write(self, api: WriteApiAsync, **what: Any) -> None:
        """One write request. The client answers False for a success that is not InfluxDB's
        own (204, or 201 from a compatible server)."""
        if await api.write(bucket=self.bucket, org=self.org, **what) is False:
            raise NotInfluxDBError

    @staticmethod
    def _first_try_limit() -> float:
        """Never so long that the wait alone looks like a silent Sense."""
        return min(FIRST_TRY_LIMIT, config.WS_HEARTBEAT_TIMEOUT / 2)

    def _count_failed_write(self, error: Exception, sent: int) -> int:
        """Count and log a write that is not tried again; how many points it stored all the
        same."""
        dropped = sent
        if isinstance(error, InfluxDBError):
            dropped = self._dropped_count(error, sent)
        self.write_stats["failed"] += dropped
        self.write_stats["successful"] += sent - dropped
        self._log_failure(error)
        return sent - dropped

    def _log_failure(self, error: Exception) -> None:
        """Log why a write failed. A client error's own text is left out: it can quote a
        gateway's answer, and that the request's Authorization header."""
        if isinstance(error, InfluxDBError):
            self._log_write_error(error)
        else:
            storage_logger.error(
                "InfluxDB did not answer a write: %s", type(error).__name__
            )

    def _hold(self, points: list[Point]) -> None:
        """Keep points for _store_held(), and start it when it is not running."""
        self.held.add(points)
        self._count_held()
        if self._retry_task is None:
            self._retry_task = asyncio.create_task(self._store_held())

    def _count_held(self) -> None:
        """Bring the statistics up to date with what is held and what was dropped."""
        self.write_stats["failed"] += self.held.pop_dropped()
        self.write_stats["pending"] = self.held.points

    def _log_outage(self, error: Exception) -> None:
        """Say once per outage that readings are held, and each reason for it once."""
        reason = _status(error) or type(error).__name__
        if reason in self._outage_reasons:
            return
        self._log_failure(error)
        if not self._outage_reasons:
            storage_logger.warning(
                "Holding new readings in memory until InfluxDB takes writes again, for up "
                "to %s seconds or %s MB",
                config.INFLUXDB_RETRY_MAX_SECONDS,
                config.INFLUXDB_RETRY_MAX_MB,
            )
            self._failed_before_outage = self.write_stats["failed"]
        self._outage_reasons.add(reason)

    async def _store_held(self) -> None:
        """Write what is held, oldest first, waiting between tries while InfluxDB takes no
        writes. Ends when nothing is held; new writes then go straight to InfluxDB again."""
        started = last_logged = time.monotonic()
        delay = RETRY_DELAY
        stored = 0
        largest = min(BATCH_BYTES, self.held.max_bytes // BATCH_SHARE)
        limit = largest
        try:
            await self._pause(delay)
            while self.write_api is not None and (batch := self.held.take(limit)):
                points = sum(write.points for write in batch)
                half = sum(write.size for write in batch) // 2
                try:
                    await self._write_held(batch)
                except asyncio.CancelledError:
                    self.held.put_back()
                    raise
                except NOT_WRITTEN as e:
                    if _worth_retrying(e):
                        if isinstance(e, TimeoutError) or _status(e) in _TIMEOUT_STATUS:
                            # It can be the size that InfluxDB is too slow for.
                            limit = half
                        self.held.put_back()
                        self._count_held()
                        self._log_outage(e)
                        if self._closing.is_set():
                            return
                        await self._pause(delay)
                        delay = min(delay * 2, RETRY_DELAY_CAP)
                    elif len(batch) > 1:
                        # One refused cycle must not cost the others: close in on it.
                        self.held.put_back()
                        limit = half
                    else:
                        self.held.settle()
                        stored += self._count_failed_write(e, points)
                except Exception:
                    self.held.settle()
                    self.write_stats["failed"] += points
                    storage_logger.exception("Error writing held points to InfluxDB")
                else:
                    self.held.settle()
                    self.write_stats["successful"] += points
                    stored += points
                    delay = RETRY_DELAY
                    limit = min(max(limit, 1) * 2, largest)
                self._count_held()
                if time.monotonic() - last_logged >= RETRY_LOG_INTERVAL:
                    last_logged = time.monotonic()
                    storage_logger.warning(
                        "InfluxDB outage, %.0fs so far: %s points held, %s stored, %s lost",
                        last_logged - started,
                        self.held.points,
                        stored,
                        self.write_stats["failed"] - self._failed_before_outage,
                    )
            self._count_held()
            self._log_outage_end(time.monotonic() - started, stored)
        finally:
            self._retry_task = None

    async def _write_held(self, batch: list[HeldWrite]) -> None:
        """Send held writes as one request per time precision, each in order."""
        lines: dict[str, list[bytes]] = {}
        for write in batch:
            lines.setdefault(write.precision, []).append(write.lines)
        for precision, group in lines.items():
            if self.write_api is not None:
                await self._write(
                    self.write_api,
                    record=b"\n".join(group),
                    write_precision=precision,
                )

    def _log_outage_end(self, seconds: float, stored: int) -> None:
        """Say how an outage that was logged ended. Everything held can also have passed the
        limits, which says nothing about InfluxDB."""
        if not self._outage_reasons:
            return
        self._outage_reasons.clear()
        lost = self.write_stats["failed"] - self._failed_before_outage
        if stored:
            storage_logger.info(
                "InfluxDB takes writes again after %.0fs: %s held points stored, %s lost",
                seconds,
                stored,
                lost,
            )
        else:
            storage_logger.warning(
                "Nothing is held any more after %.0fs without InfluxDB: %s points lost",
                seconds,
                lost,
            )

    async def _pause(self, seconds: float) -> None:
        """Sleep, cut short by shutdown."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._closing.wait(), timeout=seconds)

    async def _finish_held(self) -> None:
        """Shutdown: a fresh try at what is held, then give up the rest."""
        self._closing.set()
        # The try in flight can be one InfluxDB will never answer.
        if self._retry_task is not None:
            await self._stop(self._retry_task)
        if self.held.points:
            task = self._retry_task = asyncio.create_task(self._store_held())
            await asyncio.wait({task}, timeout=CLOSE_LIMIT)
            await self._stop(task)
        lost = self.held.points
        self.held.drop_all()
        self._count_held()
        if lost:
            storage_logger.error("Shut down with %s held points not stored", lost)

    @staticmethod
    async def _stop(task: asyncio.Task[None]) -> None:
        task.cancel()
        await asyncio.wait({task})

    @staticmethod
    def _dropped_count(error: InfluxDBError, sent: int) -> int:
        """How many points a failed write lost: a 422 partial write names its `dropped=N`."""
        status = _status(error)
        match = _DROPPED.search(str(getattr(error, "message", "") or error))
        if status == 422 and match:
            return min(int(match.group(1)), sent)
        return sent

    def _server_reason(self, error: InfluxDBError) -> str | None:
        """The `message` of a JSON error body, safe to log, or None when there is none.

        The logging module withholds the client's error, whose text quotes every response
        header and the whole body. This one field says why the write was refused. A gateway
        can put the request's Authorization header in it, and InfluxDB the refused line, so
        the token and that line are cut out and the length is bounded.
        """
        body = getattr(getattr(error, "response", None), "data", None)
        if not isinstance(body, str | bytes):
            return None
        try:
            reason = json.loads(body)["message"]
        except ValueError, KeyError, TypeError, RecursionError:
            return None
        if not isinstance(reason, str):
            return None
        # HTTP strips the header's outer spaces, so an echo of the token has none
        if token := self.token.strip():
            reason = reason.replace(token, "[REDACTED]")
        # cut last: a slice can part a token from its scheme, or a quote from its end
        return _QUOTED_LINE.sub(r"\1a line", hide_tokens(reason))[:_REASON_LOGGED]

    def _log_write_error(self, error: InfluxDBError) -> None:
        """Log an InfluxDB write failure with actionable guidance (auth/bucket)."""
        status = _status(error)
        if status == 401:
            storage_logger.error(
                "InfluxDB rejected the write (401 Unauthorized) — check the token has write "
                "access to bucket '%s' in org '%s'.",
                self.bucket,
                self.org,
            )
        elif status == 404:
            storage_logger.error(
                "InfluxDB write failed (404 Not Found) — bucket '%s' or org '%s' does not exist.",
                self.bucket,
                self.org,
            )
        elif reason := self._server_reason(error):
            storage_logger.error("InfluxDB write failed (HTTP %s): %s", status, reason)
        else:
            storage_logger.error("InfluxDB write failed: %s", error)

    async def process_device_queue(self) -> None:
        """Process device data queue efficiently."""
        storage_logger.info("Starting device queue processor")

        while not self.is_shutting_down:
            try:
                # Process items in batches
                batch: list[dict[str, Any]] = []
                batch_timeout = (
                    config.QUEUE_BATCH_TIMEOUT
                )  # Collect items for configured timeout
                batch_start = time.time()

                while (
                    len(batch) < config.QUEUE_BATCH_SIZE
                    and (time.time() - batch_start) < batch_timeout
                    and not self.is_shutting_down
                ):
                    item = await self.device_queue.get_next_item()
                    if item:
                        batch.append(item)

                if batch:
                    await self._process_device_batch(batch)

            except Exception as e:
                storage_logger.error("Error in device queue processor: %s", e)
                await asyncio.sleep(config.API_WORKER_ERROR_SLEEP)

        storage_logger.info("Device queue processor stopped")

    async def _process_device_batch(self, batch: list[dict[str, Any]]) -> None:
        """Process a batch of device data."""
        points = []
        unnamed: set[str] = set()

        for item in batch:
            device_id = item["device_id"]
            device_name = await self.device_queue.get_device_name(device_id)

            if device_name:
                point = (
                    Point(config.MEASUREMENT_ALWAYS_ON_DEVICES)
                    .tag("monitor_id", item["monitor_id"])
                    .tag("parent_device_id", "always_on")
                    .tag("device_id", device_id)
                    .tag("device_name", _tag(device_name))
                    .field("watts", _num(item["watts"]))
                    .time(item["timestamp"], write_precision="s")
                )
                points.append(point)
            else:
                # Dropped, not re-queued: the next always_on persist sends the reading again,
                # and a re-queued item comes straight back out of a non-empty asyncio.Queue
                # without yielding, so a full batch of unnamed ids spins the event loop.
                unnamed.add(device_id)

        if unnamed:
            storage_logger.warning(
                "Dropped readings for %s always-on device(s) with no cached name: %s",
                len(unnamed),
                ", ".join(sorted(unnamed)[:10]),
            )
        if points:
            await self.write_points(points)
        # Yield once per batch so the queue processor can never monopolise the loop.
        await asyncio.sleep(0)

    async def persist_realtime_data(
        self,
        monitor_id: str,
        hertz: float | None,
        total_current: float,
        total_watts: float,
        epoch: int,
        voltage: list[float],
        devices: list[Any],  # straight from the Sense payload: entries are not trusted
        channels: list[float],
    ) -> bool:
        """Persist real-time sensor data; True when the mains reading itself was usable.

        Usable means the epoch is a timestamp InfluxDB can store (otherwise nothing is
        written) and current and watts (and hertz, when the monitor measures it) are finite
        numbers, judged here before the write: the answer is about what the collector received, never about whether
        InfluxDB took it (the healthcheck reports on the collector, not the sink).
        """
        storage_logger.debug(
            "Persisting realtime data: %sW, %s devices, %sHz",
            total_watts,
            len(devices),
            hertz,
        )

        seconds = _epoch_seconds(epoch)
        if seconds is None:
            # Every point of the frame is stamped with this time, so none can be written.
            storage_logger.warning(
                "Realtime frame skipped: its epoch %r is not a usable timestamp", epoch
            )
            return False
        epoch = seconds

        current_time = datetime.now(UTC)
        epoch_time = datetime.fromtimestamp(epoch, UTC)
        time_difference = (current_time - epoch_time).total_seconds()

        storage_logger.debug("Time difference: %s", time_difference)

        try:
            points = []

            # Main power data
            mains = (float(total_current), _num(total_watts)) + (
                () if hertz is None else (_num(hertz),)
            )
            usable = all(isinstance(v, float) and math.isfinite(v) for v in mains)
            main_point = (
                Point(config.MEASUREMENT_MAINS)
                .tag("monitor_id", monitor_id)
                .field("current", mains[0])
                .field("watts", mains[1])
                .time(epoch, write_precision="s")
            )
            if hertz is not None:
                main_point.field("hertz", mains[2])
            points.append(main_point)

            # Channel data
            if len(channels) >= 2:
                for i, (ch_watts, ch_voltage) in enumerate(
                    zip(
                        channels[: config.MAX_CHANNELS],
                        voltage[: config.MAX_CHANNELS]
                        if voltage
                        else [config.DEFAULT_VOLTAGE, config.DEFAULT_VOLTAGE],
                        strict=False,
                    )
                ):
                    leg = f"L{i + 1}"
                    points.append(
                        Point(config.MEASUREMENT_MAINS)
                        .tag("monitor_id", monitor_id)
                        .tag("leg", leg)
                        .field("watts", _num(ch_watts))
                        .field("voltage", _num(ch_voltage))
                        .time(epoch, write_precision="s")
                    )

            # Time sync monitoring
            points.append(
                Point(config.MEASUREMENT_O11Y)
                .tag("monitor_id", monitor_id)
                .field("time_difference", time_difference)
                .time(epoch, write_precision="s")
            )

            # Device data
            for device in devices:
                # A null, a string or a list where Sense should send a device object is
                # skipped alone; the frame's other points still go.
                if not isinstance(device, dict):
                    continue
                device_id = device.get("id")
                if not device_id:
                    continue

                device_watts = _num(device.get("w", 0.0))
                # Prefer the friendly name from the device-list cache (fetch_devices ->
                # set_device_name). The realtime payload's `name` is the device ID for
                # some accounts, which would otherwise tag sense_devices with raw IDs.
                cached_name = await self.device_queue.get_device_name(device_id)
                device_name = cached_name or device.get("name") or "Unknown"
                device_icon = device.get("icon", "")
                device_sd = device.get("sd")
                if not isinstance(device_sd, dict):
                    device_sd = {}
                is_plug = any(
                    device_sd.get(key) is not None for key in ["w", "i", "v", "e"]
                )

                device_point = (
                    Point(config.MEASUREMENT_DEVICES)
                    .tag("monitor_id", monitor_id)
                    .tag("device_id", device_id)
                    .tag("device_name", _tag(device_name))
                    .tag("is_plug", str(is_plug).lower())
                    .field("icon", device_icon)
                    .field("watts", device_watts)
                )

                # Add plug-specific fields if available
                if device_sd.get("w") is not None:
                    device_point.field("sd_watts", _num(device_sd["w"]))
                # One plug's unreadable current must not cost the frame its other points.
                sd_current = _as_float(device_sd.get("i"))
                if sd_current is not None:
                    device_point.field("sd_current", sd_current)
                if device_sd.get("v") is not None:
                    device_point.field("sd_voltage", _num(device_sd["v"]))
                if device_sd.get("e") is not None:
                    device_point.field("sd_energy", _num(device_sd["e"]))
                if device.get("ao_w") is not None:
                    device_point.field("always_on_watts", _num(device["ao_w"]))
                if device.get("ao_st") is not None:
                    device_point.field("always_on_state", device["ao_st"])

                device_point.time(epoch, write_precision="s")
                points.append(device_point)

            await self.write_points(points)

        except WRITE_ERRORS as e:
            # The frame never reached a write: the collector itself could not use it.
            storage_logger.error("Error preparing realtime data points: %s", e)
            return False
        if not usable:
            storage_logger.debug(
                "Realtime frame without usable mains values: %s", mains
            )
        return usable

    async def persist_device_data(
        self, monitor_id: str, device_data: dict[str, Any]
    ) -> bool:
        """Persist device details and usage data.

        False only when the detail point was refused, so the caller can fetch again rather
        than cache a detail InfluxDB never received. A detail held during an outage is True:
        it is stored when InfluxDB is back, and fetching it again would double it. A payload that cannot be
        written at all is True: fetching it again would only spend the API's rate limit.
        """
        try:
            device_info = device_data.get("device", {})
            device_id = device_info.get("id")
            device_name = device_info.get("name", "Unknown")
            icon = device_info.get("icon", "")

            if not device_id:
                storage_logger.warning("Device data missing device ID")
                return True

            storage_logger.debug(
                "Persisting device data for %s (%s)", device_name, device_id
            )

            # Cache the device name
            await self.device_queue.set_device_name(device_id, device_name)

            # Process any queued timeline events for this device
            await self.process_queued_timeline_events(device_id, device_name, icon)

            timestamp = int(datetime.now(UTC).timestamp())

            if device_id == "always_on":
                return await self.process_always_on_device(
                    device_id, device_name, device_data, timestamp, monitor_id, icon
                )
            return await self.process_regular_device(
                device_id, device_name, device_data, timestamp, monitor_id, icon
            )

        except MALFORMED_PAYLOAD as e:
            storage_logger.error("Error in persist_device_data: %s", e)
            return True

    async def process_regular_device(
        self,
        device_id: str,
        device_name: str,
        device_data: dict[str, Any],
        timestamp: int,
        monitor_id: str,
        icon: str,
    ) -> bool:
        """Process regular device data; True when its detail point was written."""
        storage_logger.debug(
            "Processing regular device: %s - %s", device_id, device_name
        )

        device_detail_point = (
            Point(config.MEASUREMENT_DEVICES)
            .tag("device_id", device_id)
            .tag("device_name", _tag(device_name))
            .tag("monitor_id", monitor_id)
            .field("icon", icon)
            .time(timestamp, write_precision="s")
        )

        device_info = device_data.get("device", {})

        # Add device state information
        if device_info.get("last_state") is not None:
            device_detail_point.field("last_state", device_info["last_state"])

        if "last_state_time" in device_info:
            try:
                last_state_timestamp = parser.parse(
                    device_info["last_state_time"]
                ).astimezone(pytz.UTC)
                last_state_timestamp_seconds = int(last_state_timestamp.timestamp())
                device_detail_point.field(
                    "last_state_time", last_state_timestamp_seconds
                )
            except (ValueError, TypeError, OverflowError) as e:
                storage_logger.error("Error parsing last_state_time: %s", e)

        # Add usage data
        usage = device_data.get("usage", {})
        for field, value in usage.items():
            if value is not None:
                if field == "yearly_cost":
                    cost = _yearly_cost(value)
                    if cost is not None:
                        device_detail_point.field(field, cost)
                else:
                    device_detail_point.field(field, value)

        # Add additional info
        if device_data.get("info") is not None:
            device_detail_point.field("info", str(device_data["info"]))

        return await self.write_points([device_detail_point])

    async def process_always_on_device(
        self,
        device_id: str,
        device_name: str,
        device_data: dict[str, Any],
        timestamp: int,
        monitor_id: str,
        icon: str,
    ) -> bool:
        """Process always-on device data; True when its detail point was written."""
        storage_logger.debug(
            "Processing always_on device: %s - %s", device_id, device_name
        )

        usage = device_data.get("usage", {})
        always_on = device_data.get("always_on", {})
        comparison = usage.get("comparison", {})

        # Main always-on metrics
        device_detail_point = (
            Point(config.MEASUREMENT_ALWAYS_ON)
            .tag("device_id", device_id)
            .tag("device_name", _tag(device_name))
            .tag("monitor_id", monitor_id)
            .field("icon", icon)
        )

        # Add usage fields
        usage_fields = [
            "avg_monthly_KWH",
            "avg_monthly_pct",
            "avg_watts",
            "yearly_KWH",
            "yearly_cost",
            "avg_monthly_cost",
            "current_ao_wattage",
        ]
        for field in usage_fields:
            value = usage.get(field)
            if field == "yearly_cost":
                # The unit regular devices write; the raw cents were 100x under one name.
                value = _yearly_cost(value)
            if value is not None:
                device_detail_point.field(field, value)

        device_detail_point.time(timestamp, write_precision="s")
        detail_written = await self.write_points([device_detail_point])

        # Comparison data
        if comparison:
            comparison_point = (
                Point(config.MEASUREMENT_ALWAYS_ON_COMPARISON)
                .tag("device_id", device_id)
                .tag("monitor_id", monitor_id)
            )

            comparison_fields = [
                "comparison_text",
                "comparison_summary_text",
                "title",
                "count",
                "display_count",
                "cohort_marker",
                "cohort_avg_w",
            ]
            # One type per field, whatever JSON spelling Sense uses: a shard refuses a
            # write of the other type and drops the whole point.
            pinned = {"count": _whole, "display_count": _whole, "cohort_avg_w": _num}
            for field in comparison_fields:
                value = comparison.get(field)
                if field in pinned:
                    value = pinned[field](value)
                if value is not None:
                    comparison_point.field(field, value)

            # Cohort data
            cohort = comparison.get("cohort", {})
            if cohort:
                cohort_fields = {
                    "id": "cohort_id",
                    "area_code": "cohort_area_code",
                    "state": "cohort_state",
                    "home_size": "cohort_home_size",
                }
                for src, dst in cohort_fields.items():
                    value = cohort.get(src)
                    if value is not None:
                        comparison_point.field(dst, value)

            comparison_point.time(timestamp, write_precision="s")
            await self.write_points([comparison_point])

        # Individual always-on devices
        for device in always_on.get("devices", []):
            device_id = device.get("id")
            device_watts = _num(device.get("w", 0.0))

            if device_id:
                await self.device_queue.add_device_data(
                    device_id, monitor_id, device_watts, timestamp
                )
        return detail_written

    async def persist_timeline_data(
        self,
        monitor_id: str,
        device_id: str,
        device_name: str,
        time: int,
        event_type: str,
        icon: str,
        body: str,
        device_state: str,
        user_device_type: str,
        device_transition_from_state: str,
    ) -> None:
        """Persist timeline event data."""
        # If device_name is just the device_id, it means we don't have the real name yet
        # Queue it for later processing when device details are available
        if device_name == device_id:
            await self._queue_timeline_event(
                monitor_id,
                device_id,
                time,
                event_type,
                icon,
                body,
                device_state,
                user_device_type,
                device_transition_from_state,
            )
            return

        timeline_point = (
            Point(config.MEASUREMENT_EVENT)
            .tag("monitor_id", monitor_id)
            .tag("device_id", device_id)
            .tag("device_name", _tag(device_name))
            .field("type", event_type)
            .field("icon", icon)
            .field("body", body)
            .field("device_state", device_state)
            .field("user_device_type", user_device_type)
            .field("device_transition_from_state", device_transition_from_state)
            .time(time, write_precision=_event_precision(time))
        )
        await self.write_points([timeline_point])

    async def _queue_timeline_event(
        self,
        monitor_id: str,
        device_id: str,
        time: int,
        event_type: str,
        icon: str,
        body: str,
        device_state: str,
        user_device_type: str,
        device_transition_from_state: str,
    ) -> None:
        """Queue timeline event for later processing when device name is available."""
        async with self.timeline_queue_lock:
            # Bounded so a feed of never-resolving device_ids can't grow the heap without
            # limit: cap distinct devices (evict oldest, dropping its unresolved events) and
            # cap events per device (drop oldest).
            if (
                device_id not in self.timeline_event_queue
                and len(self.timeline_event_queue) >= config.DEVICE_CACHE_MAX_SIZE
            ):
                oldest = next(iter(self.timeline_event_queue))
                dropped = len(self.timeline_event_queue.pop(oldest))
                storage_logger.warning(
                    "Timeline queue at capacity (%s devices); dropped %s unresolved event(s) "
                    "for device %s",
                    config.DEVICE_CACHE_MAX_SIZE,
                    dropped,
                    oldest,
                )

            events = self.timeline_event_queue.setdefault(device_id, [])
            if len(events) >= config.QUEUE_BATCH_SIZE:
                events.pop(0)

            events.append(
                {
                    "monitor_id": monitor_id,
                    "device_id": device_id,
                    "time": time,
                    "event_type": event_type,
                    "icon": icon,
                    "body": body,
                    "device_state": device_state,
                    "user_device_type": user_device_type,
                    "device_transition_from_state": device_transition_from_state,
                }
            )
            storage_logger.debug(
                "Queued timeline event for device %s - waiting for device name",
                device_id,
            )

    async def process_queued_timeline_events(
        self, device_id: str, device_name: str, device_icon: str
    ) -> None:
        """Process queued timeline events when device details become available."""
        async with self.timeline_queue_lock:
            if device_id in self.timeline_event_queue:
                events = self.timeline_event_queue[device_id]
                storage_logger.debug(
                    "Processing %s queued timeline events for %s (%s)",
                    len(events),
                    device_name,
                    device_id,
                )

                points = self._queued_event_points(device_id, device_name, device_icon)
                if points:
                    await self.write_points(points)

                # Remove processed events
                del self.timeline_event_queue[device_id]

    def _queued_event_points(
        self, device_id: str, device_name: str, device_icon: str
    ) -> list[Point]:
        """One device's queued timeline events as points, named `device_name`."""
        points = []
        for event in self.timeline_event_queue.get(device_id, []):
            # The body names the device by id until its name is known; Sense may send null.
            body = str(event["body"] or "").replace(device_id, device_name)
            points.append(
                Point(config.MEASUREMENT_EVENT)
                .tag("monitor_id", event["monitor_id"])
                .tag("device_id", device_id)
                .tag("device_name", _tag(device_name))
                .field("type", event["event_type"])
                .field("icon", device_icon)
                .field("body", body)
                .field("device_state", event["device_state"])
                .field("user_device_type", event["user_device_type"])
                .field(
                    "device_transition_from_state",
                    event["device_transition_from_state"],
                )
                .time(event["time"], write_precision=_event_precision(event["time"]))
            )
        return points

    async def persist_hello_event(
        self, monitor_id: str, online_status: bool, timestamp: int
    ) -> None:
        """Persist hello/connection event."""
        hello_point = (
            Point(config.MEASUREMENT_HELLO)
            .tag("monitor_id", monitor_id)
            .field("online", online_status)
            .time(timestamp, write_precision="s")
        )
        await self.write_points([hello_point])

    async def persist_data_change_event(
        self,
        monitor_id: str,
        device_id: str,
        user_version: Any,
        guid: Any,
        epoch_timestamp: int | None,
        received_us: int,
    ) -> None:
        """Persist data change event.

        Written at microsecond precision: two events in one second would otherwise share a
        timestamp and overwrite each other. The version goes in a line of its own, which
        InfluxDB merges into the same event: a shard that holds user_version as text
        refuses that line alone, and the event is kept.
        """

        def event_point() -> Point:
            return (
                Point(config.MEASUREMENT_DATA_CHANGE)
                .tag("monitor_id", monitor_id)
                .tag("device_id", device_id)
                .time(received_us, write_precision="us")
            )

        data_change_point = event_point().field(
            "guid", "" if guid is None else str(guid)
        )
        if epoch_timestamp:
            data_change_point.field("json_timestamp", epoch_timestamp)
        points = [data_change_point]

        version = _version_number(user_version)
        if version is not None:
            points.append(event_point().field("user_version", version))
        await self.write_points(points)

    async def persist_device_states(
        self,
        monitor_id: str,
        states: list[tuple[str, str | None, str | None]],
        timestamp: int,
    ) -> None:
        """Persist the device states of one message, each a device id, mode and state, as one
        write: the WebSocket reader waits for it."""
        await self.write_points(
            [
                Point(config.MEASUREMENT_DEVICE_STATE)
                .tag("monitor_id", monitor_id)
                .tag("device_id", device_id)
                .field("mode", mode)
                .field("state", device_state)
                .time(timestamp, write_precision="s")
                for device_id, mode, device_state in states
            ]
        )

    async def persist_monitor_status(
        self, monitor_id: str, monitor_status: dict[str, Any]
    ) -> None:
        """Persist monitor status data."""
        storage_logger.debug("Persisting monitor status for monitor_id: %s", monitor_id)

        try:
            timestamp = int(datetime.now(UTC).timestamp())
            signals = monitor_status.get("signals", {})
            monitor_info = monitor_status.get("monitor_info", {})
            wifi_strength = float(
                monitor_info.get("wifi_strength", config.DEFAULT_WIFI_STRENGTH)
            )

            # Monitor info point
            monitor_info_point = Point(config.MEASUREMENT_MONITOR_STATUS).tag(
                "monitor_id", monitor_id
            )

            # Add monitor info fields
            info_fields = [
                "ethernet",
                "online",
                "ip_address",
                "version",
                "ssid",
                "ndt_enabled",
                "mac",
            ]
            for field in info_fields:
                value = monitor_info.get(field)
                if value is not None:
                    monitor_info_point.field(field, value)

            # Add signal fields
            if signals.get("progress") is not None:
                monitor_info_point.field("progress", float(signals["progress"]))
            if signals.get("status") is not None:
                monitor_info_point.field("status", signals["status"])

            # Add WiFi strength if available
            if wifi_strength != 0:
                monitor_info_point.field("wifi_strength", wifi_strength)

            monitor_info_point.time(timestamp, write_precision="s")
            await self.write_points([monitor_info_point])

            # Device detection status
            device_detection = monitor_status.get("device_detection", {})
            points = []

            for status in ["in_progress", "found"]:
                for device in device_detection.get(status, []):
                    point = (
                        Point(config.MEASUREMENT_DEVICE_DETECTION)
                        .tag("monitor_id", monitor_id)
                        .tag("status", status)
                        .tag("name", _tag(device.get("name", "Unknown")))
                        .field("icon", device.get("icon", ""))
                        .field("progress", float(device.get("progress", 0)))
                        .time(timestamp, write_precision="s")
                    )
                    points.append(point)

            if points:
                await self.write_points(points)

        except WRITE_ERRORS as e:
            storage_logger.error("Error in persist_monitor_status: %s", e)

    async def close(self) -> None:
        """Gracefully shut down storage, ensuring all data is written."""
        storage_logger.info("Starting InfluxDB storage shutdown...")
        self.is_shutting_down = True

        # Let the queue processor finish the batch it is collecting (it sees
        # is_shutting_down within one queue timeout); cancel it only if it does not.
        if self.queue_processor_task and not self.queue_processor_task.done():
            try:
                await asyncio.wait_for(
                    asyncio.shield(self.queue_processor_task),
                    timeout=config.QUEUE_TIMEOUT + config.QUEUE_BATCH_TIMEOUT + 1,
                )
            except TimeoutError:
                self.queue_processor_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self.queue_processor_task

        # Process any remaining items in queue
        remaining_items = []
        while True:
            item = await self.device_queue.get_next_item()
            if not item:
                break
            remaining_items.append(item)

        try:
            if remaining_items:
                storage_logger.info(
                    "Processing %s remaining queue items...", len(remaining_items)
                )
                await self._process_device_batch(remaining_items)

            # Timeline events still waiting for a device name: write them now, in ONE batch,
            # under the cached name where there is one and the device id where not.
            points: list[Point] = []
            async with self.timeline_queue_lock:
                for device_id, events in list(self.timeline_event_queue.items()):
                    name = (
                        await self.device_queue.get_device_name(device_id) or device_id
                    )
                    icon = events[0].get("icon", "") if events else ""
                    points.extend(self._queued_event_points(device_id, name, icon))
                self.timeline_event_queue.clear()
            await self.write_points(points)
        finally:
            # Even when a queued reading or event could not be turned into a point.
            await self._finish_held()
            await self._close_client()
            storage_logger.info("InfluxDB client closed")

        # Log final statistics
        storage_logger.info(
            "InfluxDB shutdown complete. Write stats - Successful: %s, Failed: %s",
            self.write_stats["successful"],
            self.write_stats["failed"],
        )
