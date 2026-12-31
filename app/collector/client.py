import asyncio
import contextlib
import json
import time
import warnings
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiofiles
import httpx
import pyotp
from pyotp.exceptions import InsecureSecretWarning

from app.collector.endpoints import SenseAPIEndpoints
from app.collector.websocket import handle_websocket_connection
from app.core import config
from app.storage.influxdb import InfluxDBStorage
from app.utils.file_validator import FilePathValidator, private_file
from app.utils.logging import api_logger
from app.utils.time import convert_to_epoch

# Expected failures when handling an untrusted Sense cloud payload: a missing or renamed
# key, a wrong-shaped value, a short list. Deliberately EXCLUDES AttributeError and friends
# — those mean the collector itself is broken and must surface loudly rather than vanish
# into one log line, which is the swallow `--sweep swallowed-exceptions` exists to catch.
MALFORMED_PAYLOAD = (KeyError, IndexError, TypeError, ValueError)

# Longer than any device id Sense sends; InfluxDB cannot store a tag over 64 KB.
MAX_DEVICE_ID = 1000

# Expected failures when writing an export file: the filesystem, or a payload that will not
# serialize to JSON.
EXPORT_WRITE_ERRORS = (OSError, TypeError, ValueError)


class SenseMFAError(ValueError):
    """The Sense account requires a multi-factor code and no TOTP secret is configured."""


def _mfa_token(response: httpx.Response) -> str | None:
    """The `mfa_token` Sense sends with a 401 when the account has MFA on, else None."""
    if response.status_code != 401:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    token = body.get("mfa_token") if isinstance(body, dict) else None
    return token if isinstance(token, str) and token else None


def _totp_code(secret: str) -> str:
    """The current code. Sense chooses the secret's length, so pyotp's advice to use a longer
    one is nothing an operator can act on, and it would reach stderr as a bare text line."""
    with warnings.catch_warnings(action="ignore", category=InsecureSecretWarning):
        code: str = pyotp.TOTP(secret).now()
    return code


async def authenticate_with_sense(
    client: httpx.AsyncClient,
    username: str,
    password: str,
    mfa_secret: str = "",
) -> dict[str, Any]:
    """Authenticate with Sense API and return authentication response.

    Uses the collector's long-lived httpx client with a per-request auth timeout. An account
    with MFA on answers the password with 401 + `mfa_token`; the login is then completed at
    `/authenticate/mfa` with the current TOTP code of `mfa_secret`, which returns the same
    payload as a password-only login.
    """
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    data = {"email": username, "password": password}

    try:
        response = await client.post(
            SenseAPIEndpoints.AUTHENTICATE,
            headers=headers,
            data=data,
            timeout=config.HTTP_AUTH_TIMEOUT,
        )
        mfa_token = _mfa_token(response)
        if mfa_token is not None:
            if not mfa_secret:
                raise SenseMFAError(
                    "The Sense account requires multi-factor authentication: set "
                    "SENSE_COLLECTOR_MFA_SECRET to its TOTP secret"
                )
            response = await client.post(
                SenseAPIEndpoints.AUTHENTICATE_MFA,
                headers=headers,
                data={
                    "totp": _totp_code(mfa_secret),
                    "mfa_token": mfa_token,
                    "client_time": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                timeout=config.HTTP_AUTH_TIMEOUT,
            )
        response.raise_for_status()
        payload: dict[str, Any] = response.json()
        return payload
    except httpx.HTTPError as e:
        api_logger.error("Authentication failed: %s", e)
        raise


class DeviceCache:
    """Thread-safe device cache with TTL and size limits."""

    def __init__(self, max_size: int = 1000, ttl_seconds: int = 120):
        self.max_size = max_size
        self.ttl_seconds = ttl_seconds
        self.cache: dict[str, tuple[Any, float]] = {}
        self.access_order: deque[str] = deque(maxlen=max_size)
        self._lock = asyncio.Lock()

    async def get(self, device_id: str) -> Any | None:
        """Get device data from cache if not expired."""
        async with self._lock:
            if device_id in self.cache:
                data, timestamp = self.cache[device_id]
                if time.time() - timestamp < self.ttl_seconds:
                    # Move to end for LRU
                    self.access_order.remove(device_id)
                    self.access_order.append(device_id)
                    return data
                else:
                    # Expired
                    del self.cache[device_id]
                    self.access_order.remove(device_id)
            return None

    async def put(self, device_id: str, data: Any) -> None:
        """Put device data in cache with timestamp."""
        async with self._lock:
            # Evict oldest if at capacity
            if len(self.cache) >= self.max_size and device_id not in self.cache:
                oldest = self.access_order.popleft()
                del self.cache[oldest]

            self.cache[device_id] = (data, time.time())
            if device_id in self.access_order:
                self.access_order.remove(device_id)
            self.access_order.append(device_id)

    async def clear(self) -> None:
        """Clear all cached data."""
        async with self._lock:
            self.cache.clear()
            self.access_order.clear()


class SenseCollector:
    """Main collector class that handles API interactions and data collection."""

    def __init__(
        self, username: str, password: str, influxdb_storage: InfluxDBStorage
    ) -> None:
        self.username = username
        self.password = password
        self.influxdb_storage = influxdb_storage

        # HTTP client with connection pooling
        self.client: httpx.AsyncClient | None = None
        self.headers: dict[str, str] = {}

        # Authentication state
        self.access_token: str | None = None
        self.user_id: str | None = None
        # Empty until authenticate() sets it; always populated before any persist/WS call
        # (the WS connection is opened post-auth), so downstream code takes it as a plain str.
        self.monitor_id: str = ""
        self.auth_time: datetime | None = None

        # Device cache
        self.device_cache = DeviceCache(
            max_size=config.DEVICE_CACHE_MAX_SIZE,
            ttl_seconds=config.DEVICE_CACHE_EXPIRY_SECONDS,
        )

        # API call queue for rate limiting
        self.api_call_queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(
            maxsize=config.QUEUE_SIZE_API
        )
        self.api_workers: list[asyncio.Task[None]] = []

        # Timing control
        self.last_api_call_time: float = 0
        self.last_monitor_status_time: float = 0
        self.last_device_list_time: float = 0

        # Activity tracking for summary logging
        self.activity_stats = {
            "realtime_updates": 0,
            "timeline_events": 0,
            "device_state_changes": 0,
            "data_changes": 0,
            "last_summary_time": time.time(),
        }

        # Shutdown signalling. is_shutting_down is the internal flag; shutdown_event (set by
        # main via a signal handler) lets the periodic loops wake immediately instead of
        # sleeping out their interval.
        self.is_shutting_down = False
        self.shutdown_event: asyncio.Event | None = None

        # Liveness heartbeat (throttled file touch consumed by app.health.check)
        self._last_heartbeat: float = 0.0

        # Rate limiting
        self.api_semaphore = asyncio.Semaphore(config.API_RATE_LIMIT_CONCURRENT)
        self.min_api_interval = config.API_MIN_INTERVAL

        # Password logins are single-flight and paced: one renewal for every concurrent
        # caller, an exponential backoff after a failed one, and no repeat login for a 401
        # that a fresh token already got.
        self._auth_lock = asyncio.Lock()
        self._auth_failures = 0
        self._auth_retry_at = 0.0
        # When the current token was issued, on the monotonic clock: a wall-clock step (NTP)
        # must not make an old token look fresh.
        self._auth_mono: float | None = None

    async def connect(self) -> None:
        """Open the ONE long-lived httpx client for the process lifetime (idempotent)."""
        if self.client is not None:
            # Already open — don't leak a second connection pool.
            return
        timeout = httpx.Timeout(
            timeout=config.HTTP_TIMEOUT_TOTAL,
            connect=config.HTTP_TIMEOUT_CONNECT,
            read=config.HTTP_TIMEOUT_READ,
        )
        limits = httpx.Limits(
            max_connections=config.CONN_POOL_LIMIT,
            max_keepalive_connections=config.CONN_POOL_LIMIT_PER_HOST,
        )
        self.client = httpx.AsyncClient(
            timeout=timeout,
            limits=limits,
            http2=True,  # Enable HTTP/2 for better performance
        )

    async def close(self) -> None:
        """Close the long-lived httpx client on shutdown."""
        if self.client:
            await self.client.aclose()
            self.client = None

    def _shutdown_requested(self) -> bool:
        """True once a shutdown has been signalled (internal flag or the main-loop event)."""
        return self.is_shutting_down or (
            self.shutdown_event is not None and self.shutdown_event.is_set()
        )

    async def _interruptible_sleep(self, timeout: float) -> None:
        """Sleep up to `timeout`s, waking immediately when shutdown is signalled."""
        if self.shutdown_event is None:
            await asyncio.sleep(timeout)
            return
        # TimeoutError is the normal case — slept the full interval, loop again.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.shutdown_event.wait(), timeout=timeout)

    async def authenticate(self) -> None:
        """Authenticate with Sense API and store credentials (via the shared client)."""
        try:
            if self.client is None:
                await self.connect()
            assert self.client is not None
            response = await authenticate_with_sense(
                self.client, self.username, self.password, config.MFA_SECRET
            )

            # Every field is read before any is assigned: a malformed login must leave the
            # current token, its headers and its auth_time together, not half replaced.
            access_token = response["access_token"]
            user_id = response["user_id"]
            monitor_id = response["monitors"][0]["id"]
            if (
                not isinstance(access_token, str)
                or not access_token
                or monitor_id is None
            ):
                # The message names no value: the token must never reach a log.
                raise ValueError("The login response has no usable token or monitor id")

            self.access_token = access_token
            self.user_id = user_id
            self.monitor_id = monitor_id
            self.auth_time = datetime.now(UTC)
            self._auth_mono = time.monotonic()
            # Any successful login (the WebSocket's refresh included) ends a backoff.
            self._auth_failures = 0
            self._auth_retry_at = 0.0

            self.headers = {
                "Authorization": f"Bearer {self.access_token}",
                "X-Sense-Monitor-Id": str(self.monitor_id),
                "User-Agent": config.API_USER_AGENT,
            }

            api_logger.info(
                "Authenticated successfully. Monitor ID: %s", self.monitor_id
            )

        except Exception as e:
            api_logger.error("Authentication failed: %s", e)
            raise

    def _token_age(self) -> float:
        """Seconds since the current token was issued (infinite before the first login)."""
        if self._auth_mono is not None:
            return time.monotonic() - self._auth_mono
        if self.auth_time is None:
            return float("inf")
        return (datetime.now(UTC) - self.auth_time).total_seconds()

    async def _renew(self, reason: str, min_age: float) -> None:
        """Log in again unless another caller just did, the token is younger than `min_age`,
        or a failed login is still backing off. A failed renewal keeps the current token."""
        async with self._auth_lock:
            if self._token_age() <= min_age or time.monotonic() < self._auth_retry_at:
                return
            api_logger.info("%s, re-authenticating...", reason)
            try:
                await self.authenticate()
            except (httpx.HTTPError, *MALFORMED_PAYLOAD) as e:
                self._auth_failures += 1
                delay = min(
                    config.API_RETRY_BACKOFF_BASE**self._auth_failures,
                    config.AUTH_RETRY_MAX_DELAY,
                )
                # A 429 says how long it wants: never retry sooner than that.
                if (
                    isinstance(e, httpx.HTTPStatusError)
                    and e.response.status_code == 429
                ):
                    delay = max(
                        delay,
                        self._retry_after(
                            e.response, self._auth_failures, config.AUTH_RETRY_MAX_DELAY
                        ),
                    )
                self._auth_retry_at = time.monotonic() + delay
                api_logger.warning(
                    "Re-authentication failed; keeping the current token, next attempt "
                    "in %ss",
                    delay,
                )
                return

    async def refresh_ws_url(self) -> str:
        """Re-authenticate after a WebSocket auth rejection and rebuild the WS URL (the token
        lives in it).

        The login goes through the same pacing as every other renewal: a failed login's
        wait (a 429's Retry-After included) is waited out first, since a reconnect cannot
        succeed without a new token anyway, and a token another caller just renewed is
        reused rather than replaced.
        """
        wait = self._auth_retry_at - time.monotonic()
        if wait > 0:
            api_logger.info(
                "A failed login is backing off; the WebSocket reconnects in %.0fs", wait
            )
            await self._interruptible_sleep(wait)
        await self._renew("WebSocket auth rejected", config.AUTH_MIN_REAUTH_AGE)
        return self._ws_url()

    def _ws_url(self) -> str:
        """The realtime feed URL for the current token. With no token (no login has ever
        succeeded) there is no URL to build: the WebSocket handler counts the refusal and
        backs off, the same as a failed re-authentication."""
        if self.access_token is None:
            raise RuntimeError(
                "No Sense access token yet; cannot build the WebSocket URL"
            )
        return SenseAPIEndpoints.realtime_feed_url(self.monitor_id, self.access_token)

    async def check_token_renewal(self) -> None:
        """Renew the access token once it is older than TOKEN_RENEW_INTERVAL."""
        if self.auth_time and self._token_age() > config.TOKEN_RENEW_INTERVAL:
            await self._renew(
                "Access token due for renewal", config.TOKEN_RENEW_INTERVAL
            )

    async def collect_sense_data(
        self, shutdown_event: asyncio.Event | None = None
    ) -> None:
        """Main method to start collecting data from Sense."""
        self.shutdown_event = shutdown_event
        try:
            # Session/auth are normally done once at startup (create_collector). Guard so we
            # don't open a second httpx client or double-hit the rate-limited auth endpoint.
            if self.client is None:
                await self.connect()
            if self.access_token is None:
                await self.authenticate()

            # Start API workers
            for i in range(config.API_WORKER_COUNT):
                worker = asyncio.create_task(self.api_worker(i))
                self.api_workers.append(worker)

            # Fetch initial device list
            await self.fetch_devices()

            # Connect to WebSocket for real-time data
            ws_url = self._ws_url()

            # Start periodic tasks
            monitor_task = asyncio.create_task(self.periodic_monitor_status())
            device_task = asyncio.create_task(self.periodic_device_fetch())

            try:
                # Run WebSocket connection
                # The access token is already carried in the WS URL (Sense's protocol), so
                # don't ALSO send it as an Authorization header — that just doubles where the
                # secret lives (and URLs leak through proxies far more than headers).
                #
                # DO NOT "fix" a WebSocket 401 by re-adding this header (SENSECOLLE-21/-44).
                # That header read from self.headers, which authenticate() rebuilds on every
                # renewal, so it had been silently carrying a LIVE token and masking the real
                # defect: ws_url is built ONCE below and never re-derived. When it was removed
                # as "redundant" — verified only against a fresh token, never across a renewal
                # — both deployments started 401ing at the next renewal and retried the dead
                # URL ~85,000 times over two months while REST kept working.
                #
                # The invariant is: the WS credential must be RE-DERIVED after re-auth, never
                # snapshotted. That is what self.refresh_ws_url exists for.
                ws_headers = {
                    k: v
                    for k, v in self.headers.items()
                    if k.lower() != "authorization"
                }

                await handle_websocket_connection(
                    ws_url, ws_headers, self.process_websocket_data, self.refresh_ws_url
                )
            finally:
                # Cancel periodic tasks
                monitor_task.cancel()
                device_task.cancel()
                # gather awaits BOTH to completion and absorbs their own CancelledError,
                # while a cancel aimed at this coroutine still propagates out of it.
                await asyncio.gather(monitor_task, device_task, return_exceptions=True)

        except Exception as e:
            api_logger.error("Error in collect_sense_data: %s", e)
            raise
        finally:
            await self.shutdown()

    async def api_worker(self, worker_id: int) -> None:
        """Worker to process API calls from the queue."""
        api_logger.info("API worker %s started", worker_id)

        while not self.is_shutting_down:
            try:
                # Get item from queue with timeout
                try:
                    item = await asyncio.wait_for(
                        self.api_call_queue.get(), timeout=config.QUEUE_TIMEOUT
                    )
                except TimeoutError:
                    continue

                if item is None:  # Shutdown signal
                    break

                device_id = item.get("device_id")
                # A cached detail was written (and its name cached) when it was fetched:
                # writing it again would stamp stale values as freshly observed. Only a
                # miss fetches, and the fetch persists.
                if device_id and not await self.device_cache.get(device_id):
                    await self.fetch_device_data(device_id)

            except Exception as e:
                api_logger.error("Error in API worker %s: %s", worker_id, e)
                await asyncio.sleep(config.API_WORKER_ERROR_SLEEP)

        api_logger.info("API worker %s stopped", worker_id)

    def _touch_heartbeat(self) -> None:
        """Update the liveness heartbeat file (throttled): a WebSocket frame was handled.

        The Docker healthcheck (app.health.check) asserts this file stays fresh, so a
        crashed/deadlocked collector or a dead WebSocket is actually detected.
        """
        now = time.time()
        if now - self._last_heartbeat < config.HEALTH_HEARTBEAT_INTERVAL:
            return
        self._last_heartbeat = now
        try:
            Path(config.HEALTH_HEARTBEAT_FILE).touch()
        except OSError as e:
            api_logger.debug("Failed to update heartbeat file: %s", e)

    async def process_websocket_data(self, data: Any) -> None:
        """Process data received from WebSocket.

        The heartbeat is touched only for a realtime frame whose mains reading the collector
        could use: if Sense renames a key, a message type or a value's shape, nothing
        useful is written and the collector has stopped doing its job, which the
        healthcheck must see. Other frame types never count: a monitor that has gone
        offline still sends hello and state frames, and it is meant to show unhealthy. A
        non-object frame is ignored.
        """
        if not isinstance(data, dict):
            api_logger.error(
                "Ignoring a non-object WebSocket frame (%s)", type(data).__name__
            )
            return
        try:
            message_type = data.get("type")
            handled = False

            if message_type == "realtime_update":
                payload = data.get("payload", {})
                handled = await self.handle_realtime_update(payload)

            elif message_type == "new_timeline_event":
                payload = data.get("payload", {})
                await self.handle_timeline_event(payload)

            elif message_type == "device_states_changed":
                payload = data.get("payload", {})
                await self.handle_device_state_change(payload)

            elif message_type == "data_change":
                payload = data.get("payload", {})
                await self.handle_data_change(payload)

            elif message_type == "device_states":
                payload = data.get("payload", {})
                await self.handle_device_states(payload)

            elif message_type == "hello":
                payload = data.get("payload", {})
                await self.handle_hello(payload)

            else:
                api_logger.debug("Unhandled message type: %s", message_type)

            if handled:
                self._touch_heartbeat()

        # swallowed-exceptions: outermost per-message net. Every handler it
        # dispatches to already logs-and-continues, so what reaches here is a
        # dispatch-level surprise; letting it escape would kill the WS reader and
        # spin the reconnect loop on a payload the server will keep resending.
        # Still true at b15ee4503c (added 2026-09-05, reviewed 2026-12-20)
        except Exception as e:
            api_logger.error("Error processing WebSocket data: %s", e)

    @staticmethod
    def _retry_after(
        response: httpx.Response, retry_count: int, cap: float | None = None
    ) -> float:
        """A 429's wait in seconds: its Retry-After when that is a number, else the backoff,
        clamped to 0..`cap` (API_RETRY_AFTER_MAX by default). Sense controls the header."""
        if cap is None:
            cap = config.API_RETRY_AFTER_MAX
        # Capped while still an int: base**count overflows a float after a long outage.
        backoff = float(min(config.API_RETRY_BACKOFF_BASE**retry_count, cap))
        try:
            wait = float(response.headers.get("Retry-After", backoff))
        except TypeError, ValueError:
            wait = backoff  # an HTTP-date or garbage
        if wait != wait:  # NaN
            wait = backoff
        return min(max(wait, 0.0), float(cap))

    async def make_api_request(
        self, url: str, max_retries: int | None = None
    ) -> dict[str, Any] | list[Any] | None:
        """Make an API request with rate limiting and retry logic."""
        if max_retries is None:
            max_retries = config.API_RETRY_MAX

        # Rate limiting
        async with self.api_semaphore:
            # Ensure minimum interval between API calls
            current_time = time.time()
            time_since_last = current_time - self.last_api_call_time
            if time_since_last < self.min_api_interval:
                await asyncio.sleep(self.min_api_interval - time_since_last)

            self.last_api_call_time = time.time()

            retry_count = 0

            while retry_count <= max_retries:
                try:
                    if not self.client:
                        api_logger.error("HTTP client not initialized")
                        return None
                    # The token this attempt is sent with: a 401 answers THIS token.
                    issued = self.auth_time
                    response = await self.client.get(url, headers=self.headers)

                    if response.status_code == 429:  # Rate limited
                        retry_after = self._retry_after(response, retry_count)
                        api_logger.warning("Rate limited, waiting %ss", retry_after)
                        await self._interruptible_sleep(retry_after)
                        if self._shutdown_requested():
                            return None
                        retry_count += 1
                        continue

                    response.raise_for_status()
                    payload: dict[str, Any] | list[Any] = response.json()
                    return payload

                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 401:
                        # A token older than a minute may have been revoked: log in once.
                        # A fresh one that still gets 401 is refused for another reason,
                        # and logging in again would only repeat the password login.
                        if self.auth_time is issued:
                            await self._renew(
                                "REST request got 401", config.AUTH_MIN_REAUTH_AGE
                            )
                        if self.auth_time is issued:
                            api_logger.error(
                                "%s refused with 401 and no newer token could be "
                                "obtained; giving up",
                                url,
                            )
                            return None
                        retry_count += 1
                        continue
                    else:
                        api_logger.error("HTTP error: %s", e)
                        retry_count += 1

                except Exception as e:
                    api_logger.error("API request error: %s", e)
                    retry_count += 1

                if retry_count <= max_retries:
                    wait_time = config.API_RETRY_BACKOFF_BASE**retry_count
                    await asyncio.sleep(wait_time)

            api_logger.error("Failed to fetch %s after %s retries", url, max_retries)
            return None

    async def periodic_monitor_status(self) -> None:
        """Periodically fetch monitor status."""
        while not self._shutdown_requested():
            try:
                current_time = time.time()
                if (
                    current_time - self.last_monitor_status_time
                    >= config.MONITOR_STATUS_INTERVAL
                ):
                    await self.fetch_monitor_status()
                    self.last_monitor_status_time = current_time

                await self._interruptible_sleep(config.MONITOR_STATUS_CHECK_INTERVAL)

            except asyncio.CancelledError:
                break
            except Exception as e:
                api_logger.error("Error in periodic monitor status: %s", e)
                await self._interruptible_sleep(config.API_WORKER_ERROR_SLEEP)

    async def periodic_device_fetch(self) -> None:
        """Periodically fetch device list."""
        while not self._shutdown_requested():
            try:
                current_time = time.time()
                if (
                    current_time - self.last_device_list_time
                    >= config.DEVICE_LIST_INTERVAL
                ):
                    await self.fetch_devices()
                    self.last_device_list_time = current_time

                await self._interruptible_sleep(config.DEVICE_LIST_CHECK_INTERVAL)

            except asyncio.CancelledError:
                break
            except Exception as e:
                api_logger.error("Error in periodic device fetch: %s", e)
                await self._interruptible_sleep(config.API_WORKER_ERROR_SLEEP)

    async def fetch_devices(self) -> None:
        """Fetch list of devices from Sense API."""
        try:
            await self.check_token_renewal()

            url = SenseAPIEndpoints.DEVICES.format(monitor_id=self.monitor_id)
            response = await self.make_api_request(url)

            if response:
                # Handle response as list directly (not dict with 'devices' key)
                devices: list[dict[str, Any]] = (
                    response
                    if isinstance(response, list)
                    else response.get("devices", [])
                )
                api_logger.info("Fetched %s devices", len(devices))

                # Store device names in cache
                for device in devices:
                    device_id = device.get("id")
                    device_name = device.get("name", "Unknown")
                    if device_id:
                        # Update device name cache in InfluxDB storage
                        await self.influxdb_storage.device_queue.set_device_name(
                            device_id, device_name
                        )

                # Export to file if enabled
                if config.OUTPUT_RECEIVED_DATA:
                    await self.export_device_list(devices)

        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error fetching devices: %s", e)

    async def export_device_list(self, devices: list[dict[str, Any]]) -> None:
        """Export device list to JSON file."""
        try:
            safe_path = FilePathValidator.get_safe_export_path(
                config.EXPORT_FOLDER, "devices", ".json", prefix=""
            )

            if not safe_path:
                api_logger.error("Cannot create safe path for device list export")
                return

            # blocking-io: aiofiles.open is the async file API (thread-pool backed),
            # not pathlib.Path.open — the write is already off the event loop.
            # Still true at b15ee4503c (added 2026-09-05, reviewed 2026-12-20)
            async with aiofiles.open(safe_path, "w", opener=private_file) as f:
                await f.write(json.dumps(devices, indent=2))

            api_logger.info("Exported %s devices to %s", len(devices), safe_path)

        except EXPORT_WRITE_ERRORS as e:
            api_logger.error("Error exporting device list: %s", e)

    async def fetch_device_data(self, device_id: str) -> None:
        """Fetch detailed data for a specific device."""
        try:
            await self.check_token_renewal()

            url = SenseAPIEndpoints.DEVICE_DETAILS.format(
                monitor_id=self.monitor_id, device_id=device_id
            )
            response = await self.make_api_request(url)

            if isinstance(response, dict):
                # Cached only once InfluxDB has it: a cache hit writes nothing, so a detail
                # whose write failed must be fetched (and written) again on the next event.
                if await self.influxdb_storage.persist_device_data(
                    self.monitor_id, response
                ):
                    await self.device_cache.put(device_id, response)

                # Export if enabled
                if config.OUTPUT_RECEIVED_DATA and isinstance(response, dict):
                    await self.export_device_data(device_id, response)

        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error fetching data for device %s: %s", device_id, e)

    async def export_device_data(self, device_id: str, data: dict[str, Any]) -> None:
        """Export device data to JSON file."""
        try:
            safe_path = FilePathValidator.get_safe_export_path(
                config.EXPORT_FOLDER, device_id, ".json"
            )

            if not safe_path:
                api_logger.error("Cannot create safe path for device %s", device_id)
                return

            # blocking-io: aiofiles.open is the async file API (thread-pool backed),
            # not pathlib.Path.open — the write is already off the event loop.
            # Still true at b15ee4503c (added 2026-09-05, reviewed 2026-12-20)
            async with aiofiles.open(safe_path, "w", opener=private_file) as f:
                await f.write(json.dumps(data, indent=2))

        except EXPORT_WRITE_ERRORS as e:
            api_logger.error("Error exporting device data: %s", e)

    async def fetch_monitor_status(self) -> None:
        """Fetch monitor status from Sense API."""
        try:
            await self.check_token_renewal()

            url = SenseAPIEndpoints.MONITOR_STATUS.format(monitor_id=self.monitor_id)
            response = await self.make_api_request(url)

            if isinstance(response, dict):
                await self.influxdb_storage.persist_monitor_status(
                    self.monitor_id, response
                )

        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error fetching monitor status: %s", e)

    async def handle_realtime_update(self, payload: dict[str, Any]) -> bool:
        """Handle real-time power usage updates; False when the frame could not be used."""
        # No hz: a monitor without voltage sensing sends none (json/missing_hz.json).
        required_keys = ["c", "w", "epoch"]
        if not isinstance(payload, dict) or not all(
            key in payload for key in required_keys
        ):
            api_logger.error("Missing required keys in realtime update")
            return False

        try:
            # Track activity and log less frequently for realtime updates
            total_watts = payload["w"]
            device_count = len(payload.get("devices", []))
            self.activity_stats["realtime_updates"] += 1

            # Only log every 50th realtime update to avoid spam
            if self.activity_stats["realtime_updates"] % 50 == 0:
                api_logger.info(
                    "Processing realtime update #%s: %.1fW total, %s devices",
                    self.activity_stats["realtime_updates"],
                    total_watts,
                    device_count,
                )

            await self._log_periodic_summary()

            usable = await self.influxdb_storage.persist_realtime_data(
                monitor_id=self.monitor_id,
                hertz=payload.get("hz"),
                total_current=payload["c"],
                total_watts=total_watts,
                epoch=payload["epoch"],
                voltage=payload.get("voltage", []),
                devices=payload.get("devices", []),
                channels=payload.get("channels", []),
            )
        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error persisting realtime data: %s", e)
            return False
        return bool(usable)

    async def handle_timeline_event(self, payload: dict[str, Any]) -> None:
        """Handle new timeline events."""
        items_added = payload.get("items_added", [])

        if items_added:
            api_logger.info("Processing %s timeline events", len(items_added))
            self.activity_stats["timeline_events"] += len(items_added)

        for item in items_added:
            device_id = item.get("device_id")
            device_name = item.get("device_name", "Unknown")
            event_type = item.get("type", "unknown")

            if device_id:
                api_logger.info(
                    "Timeline event: %s (%s) - %s", device_name, device_id, event_type
                )
                # Persist timeline event to InfluxDB
                await self.process_timeline_item(item)
                # Queue device data fetch
                try:
                    self.api_call_queue.put_nowait({"device_id": device_id})
                except asyncio.QueueFull:
                    api_logger.warning("Queue full, skipping device %s", device_id)
            else:
                api_logger.warning("Timeline item missing device_id")

    async def process_timeline_item(self, item: dict[str, Any]) -> None:
        """Process individual timeline item."""
        try:
            device_id = item.get("device_id", "unknown")

            # Get device name and icon from cache
            cached_data = await self.device_cache.get(device_id)
            if cached_data and "device" in cached_data:
                device_name = cached_data["device"].get("name", device_id)
                icon = cached_data["device"].get("icon", item.get("icon", ""))
            else:
                # The device list names every device (fetch_devices, hourly), and Sense puts
                # a name on the event itself; only with neither does the id stand in, which
                # queues the event until a detail fetch names the device.
                event_name = item.get("device_name")
                device_name = (
                    await self.influxdb_storage.device_queue.get_device_name(device_id)
                    or (event_name if isinstance(event_name, str) else None)
                    or device_id
                )
                icon = item.get("icon", "")

            await self.influxdb_storage.persist_timeline_data(
                monitor_id=self.monitor_id,
                device_id=device_id,
                device_name=device_name,
                time=item.get("time", 0),
                event_type=item.get("type", ""),
                icon=icon,
                body=item.get("body", ""),
                device_state=item.get("device_state", ""),
                user_device_type=item.get("user_device_type", ""),
                device_transition_from_state=item.get(
                    "device_transition_from_state", ""
                ),
            )
        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error processing timeline item: %s", e)

    async def _persist_device_states(self, states: list[Any]) -> None:
        """Queue a detail fetch + persist each device state. Shared by the two state handlers
        (Sense sends both a 'device_states' message with a `states` list and a
        'device_states_changed' message with a `device_states` list — same per-item shape)."""
        timestamp = int(datetime.now(UTC).timestamp())
        usable: list[tuple[str, str | None, str | None]] = []
        for state in states:
            if not isinstance(state, dict):
                api_logger.warning("Expected state to be a dict, got %s", type(state))
                continue
            device_id = state.get("device_id")
            if not device_id:
                api_logger.warning("Device state missing device_id")
                continue
            mode = state.get("mode", "")
            device_state = state.get("state", "")
            # All states of a message are one write, and InfluxDB refuses a whole write over
            # one line it cannot read.
            if (
                not isinstance(device_id, str)
                or len(device_id) > MAX_DEVICE_ID
                or not isinstance(mode, str | None)
                or not isinstance(device_state, str | None)
            ):
                api_logger.warning("Device state skipped: a value is not usable text")
                continue
            api_logger.debug(
                "Device state: %s - mode:%s, state:%s", device_id, mode, device_state
            )

            try:
                self.api_call_queue.put_nowait({"device_id": device_id})
            except asyncio.QueueFull:
                api_logger.warning(
                    "Queue full, skipping device fetch for %s", device_id
                )

            usable.append((device_id, mode, device_state))

        try:
            await self.influxdb_storage.persist_device_states(
                monitor_id=self.monitor_id, states=usable, timestamp=timestamp
            )
        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error persisting device states: %s", e)

    async def handle_device_state_change(self, payload: dict[str, Any]) -> None:
        """Handle 'device_states_changed' messages (payload key: device_states)."""
        states = payload.get("device_states", [])
        if states:
            api_logger.info("Processing %s device state changes", len(states))
            self.activity_stats["device_state_changes"] += len(states)
        await self._persist_device_states(states)

    async def handle_device_states(self, payload: dict[str, Any]) -> None:
        """Handle 'device_states' messages (payload key: states)."""
        try:
            states = payload.get("states", [])
            if not isinstance(states, list):
                api_logger.warning("Expected states to be a list, got %s", type(states))
                return
            if not states:
                api_logger.debug("Received device_states message with no states")
                return

            update_type = payload.get("update_type", "unknown")
            api_logger.debug(
                "Processing %s device states (update_type: %s)",
                len(states),
                update_type,
            )
            self.activity_stats["device_state_changes"] += len(states)
            await self._persist_device_states(states)
        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error handling device states: %s", e)

    async def handle_data_change(self, payload: dict[str, Any]) -> None:
        """Handle data change events."""
        try:
            user_version = payload.get("user_version", {})
            device_id = payload.get("device_id", "unknown")

            api_logger.info(
                "Data change event for device %s: version %s", device_id, user_version
            )
            self.activity_stats["data_changes"] += 1

            # Parse timestamp
            timestamp_str = payload.get("timestamp")
            epoch_timestamp = None
            if timestamp_str:
                try:
                    epoch_timestamp = convert_to_epoch(timestamp_str)
                except (ValueError, TypeError) as e:
                    api_logger.warning("Failed to parse timestamp: %s", e)

            # Handle user_version properly - preserve integer type when possible
            if isinstance(user_version, dict):
                # If it's a dict, extract the version field and preserve its type
                version_value = user_version.get("version", "")
            else:
                # user_version is a primitive type (int, str, etc.) - preserve original type
                version_value = user_version

            await self.influxdb_storage.persist_data_change_event(
                monitor_id=self.monitor_id,
                device_id=device_id,
                user_version=version_value,
                guid=payload.get("guid", ""),
                epoch_timestamp=epoch_timestamp,
                received_us=int(datetime.now(UTC).timestamp() * 1_000_000),
            )
        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error handling data change: %s", e)

    async def handle_hello(self, payload: dict[str, Any]) -> None:
        """Handle hello/connection events."""
        try:
            online = payload.get("online", False)
            timestamp = int(datetime.now(UTC).timestamp())

            await self.influxdb_storage.persist_hello_event(
                self.monitor_id, online, timestamp
            )

            api_logger.info("Hello event - Monitor online: %s", online)

        except MALFORMED_PAYLOAD as e:
            api_logger.error("Error handling hello event: %s", e)

    async def shutdown(self) -> None:
        """Gracefully shutdown the collector."""
        api_logger.info("Shutting down Sense collector...")
        self.is_shutting_down = True

        # Signal workers to stop
        for _ in self.api_workers:
            await self.api_call_queue.put(None)

        # Wait for workers to finish
        if self.api_workers:
            await asyncio.gather(*self.api_workers, return_exceptions=True)

        # Clear cache
        await self.device_cache.clear()

        # Close HTTP session
        await self.close()

        api_logger.info("Sense collector shutdown complete")

    async def _log_periodic_summary(self) -> None:
        """Log periodic summary of activity."""
        current_time = time.time()
        time_since_last = current_time - self.activity_stats["last_summary_time"]

        # Log summary every 5 minutes (300 seconds)
        if time_since_last >= 300:
            total_events = (
                self.activity_stats["realtime_updates"]
                + self.activity_stats["timeline_events"]
                + self.activity_stats["device_state_changes"]
                + self.activity_stats["data_changes"]
            )

            # Get InfluxDB stats
            influx_stats = self.influxdb_storage.write_stats

            api_logger.info(
                "Activity Summary (last %.1f min): Realtime: %s, Timeline: %s, "
                "State changes: %s, Data changes: %s, Total events: %s, "
                "InfluxDB writes: %s success / %s failed / %s held",
                time_since_last / 60,
                self.activity_stats["realtime_updates"],
                self.activity_stats["timeline_events"],
                self.activity_stats["device_state_changes"],
                self.activity_stats["data_changes"],
                total_events,
                influx_stats["successful"],
                influx_stats["failed"],
                influx_stats["pending"],
            )

            # Reset counters for next period
            self.activity_stats = {
                "realtime_updates": 0,
                "timeline_events": 0,
                "device_state_changes": 0,
                "data_changes": 0,
                "last_summary_time": current_time,
            }
