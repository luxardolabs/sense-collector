import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import aiofiles
import websockets
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import InvalidStatus, WebSocketException

from app.core import config
from app.utils.file_validator import FilePathValidator, private_file
from app.utils.logging import api_logger


def _text(msg: str | bytes) -> str:
    """A frame as text: the server may frame it as bytes."""
    return msg.decode("utf-8") if isinstance(msg, bytes) else msg


def _is_power_update(msg: str) -> bool:
    """Whether a frame is a realtime power update."""
    try:
        data = json.loads(msg)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and data.get("type") == "realtime_update"


class WebSocketAuthLimitExceeded(RuntimeError):
    """The server rejected the handshake past WS_AUTH_FAILURE_LIMIT times in a row: the
    credentials are wrong, not stale, and the collector stops so the restart policy shows it."""


class WebSocketHandler:
    """Handles WebSocket connection with automatic reconnection and health monitoring."""

    def __init__(
        self,
        ws_url: str,
        headers: dict[str, str],
        process_data_callback: Callable[[dict[str, Any]], Awaitable[None]],
        refresh_url: Callable[[], Awaitable[str]] | None = None,
    ) -> None:
        self.ws_url = ws_url
        self.headers = headers
        self.process_data_callback = process_data_callback
        # Called after the server rejects the handshake as unauthorized: re-authenticates
        # and returns a FRESH ws_url. Sense carries the access token IN the URL, so a URL
        # captured at startup goes stale the moment the token expires.
        self.refresh_url = refresh_url
        self.ws: ClientConnection | None = None
        # When the last realtime power update arrived. No other frame counts: Sense stops the
        # power updates 15 minutes into a connection and goes on sending timeline events.
        self.last_power_time = time.time()
        self.connection_start_time = time.time()
        self.reconnect_count = 0
        self.auth_failures = 0
        self.is_shutting_down = False

    async def _open_socket(self) -> ClientConnection:
        """One more connection to the realtime feed."""
        return await websockets.connect(
            self.ws_url,
            additional_headers=self.headers,
            ping_interval=config.WS_HEARTBEAT_INTERVAL,
            ping_timeout=config.WS_HEARTBEAT_TIMEOUT,
            # A peer that never answers the close frame (a dead link) would otherwise
            # hold shutdown for websockets' 10s default, Docker's whole stop grace.
            close_timeout=config.WS_CLOSE_TIMEOUT,
        )

    async def connect(self) -> bool:
        """Establish WebSocket connection with proper error handling."""
        try:
            self.ws = await self._open_socket()
            self.connection_start_time = time.time()
            self.last_power_time = time.time()
            api_logger.info(
                "WebSocket connected successfully (attempt #%s)",
                self.reconnect_count + 1,
            )
            self.auth_failures = 0
            return True
        except InvalidStatus as e:
            # InvalidStatus subclasses WebSocketException, so it MUST be caught first.
            status = e.response.status_code
            if status in (401, 403):
                self.auth_failures += 1
                api_logger.error(
                    "WebSocket auth rejected (HTTP %s), failure #%s — the token in the URL "
                    "is stale; re-authenticating before the next attempt",
                    status,
                    self.auth_failures,
                )
            else:
                # Not a rejection: the run of consecutive rejections the limit counts ends.
                self.auth_failures = 0
                api_logger.error("Failed to connect WebSocket: %s", e)
            return False
        except (OSError, WebSocketException, TimeoutError) as e:
            # Includes InvalidMessage: a connection dropped before any answer and a response
            # websockets cannot parse look alike, so neither counts as a rejection.
            self.auth_failures = 0
            api_logger.error("Failed to connect WebSocket: %s", e)
            return False

    async def send_ping(self) -> bool:
        """Send ping message to keep connection alive."""
        # websockets 16 dropped the `.open` attribute; just attempt the send and let a
        # closed connection raise (caught below) rather than pre-checking state.
        if self.ws is None:
            return False
        try:
            await self.ws.send(json.dumps({"type": "ping"}))
            api_logger.debug("Ping sent successfully")
            return True
        except (OSError, WebSocketException) as e:
            api_logger.error("Failed to send ping: %s", e)
            return False

    async def handle_message(self, msg: str) -> bool:
        """Process incoming WebSocket message. Returns False if connection should close."""
        try:
            data = json.loads(msg)
            if not isinstance(data, dict):
                # Valid JSON that is not an object: nothing in it to dispatch.
                api_logger.error(
                    "Ignoring a non-object WebSocket frame (%s)", type(data).__name__
                )
                return True

            # Write to file asynchronously if enabled
            if config.OUTPUT_RECEIVED_DATA:
                await self._write_received_data_async(data)

            # Process the data
            await self.process_data_callback(data)
            if data.get("type") == "realtime_update":
                self.last_power_time = time.time()

            # Check if this is a disconnection message from Sense
            if (
                data.get("type") == "error"
                and "disconnect" in str(data.get("message", "")).lower()
            ):
                api_logger.warning("Received disconnection notice from Sense")
                return False

            return True

        except json.JSONDecodeError as e:
            api_logger.error("Failed to decode WebSocket message: %s", e)
            return True
        except (KeyError, IndexError, TypeError, ValueError) as e:
            api_logger.error("Error processing WebSocket message: %s", e)
            return True

    async def _write_received_data_async(self, data: dict[str, Any]) -> None:
        """Write received data to file asynchronously (newline-delimited JSON: .jsonl)."""
        try:
            # Use a fixed, safe filename for received data. Raw dumps are newline-delimited
            # JSON (one object per line) — the fleet standard's .jsonl convention.
            safe_path = FilePathValidator.get_safe_export_path(
                config.EXPORT_FOLDER, "received_data", ".jsonl", prefix=""
            )

            if not safe_path:
                api_logger.error("Cannot create safe path for received data")
                return

            # blocking-io: aiofiles.open is the async file API (thread-pool backed),
            # not pathlib.Path.open — the write is already off the event loop.
            # Still true at b15ee4503c (added 2026-09-05, reviewed 2026-12-20)
            async with aiofiles.open(safe_path, "a", opener=private_file) as f:
                await f.write(json.dumps(data) + "\n")
        except (OSError, TypeError, ValueError) as e:
            api_logger.error("Failed to write received data to file: %s", e)

    async def _replace_connection(self) -> bool:
        """Move to a new connection while the current one still delivers.

        Sense stops the power updates 15 minutes into a connection. The current one is
        closed only once a power update has arrived on the new one, so no reading is lost.
        Both may deliver the same reading: it has the same timestamp and is stored once.
        Returns False when the new one fails, and run() then reconnects the ordinary way.
        """
        old, new = self.ws, None
        age = time.time() - self.connection_start_time
        try:
            async with asyncio.timeout(config.WS_HEARTBEAT_TIMEOUT):
                new = await self._open_socket()
                async for msg in new:
                    text = _text(msg)
                    if not await self.handle_message(text):
                        return False
                    if _is_power_update(text):
                        self.ws, new = new, None
                        break
                else:
                    return False
        except (OSError, WebSocketException, TimeoutError) as e:
            api_logger.warning(
                "The new connection failed (%s: %s), reconnecting...",
                type(e).__name__,
                e,
            )
            return False
        finally:
            if new is not None:
                await self._close_quietly(new)

        self.connection_start_time = time.time()
        self.reconnect_count += 1
        api_logger.info("Moved to a new connection after %.1fm", age / 60)
        if old is not None:
            await self._close_quietly(old)
        return True

    @staticmethod
    async def _close_quietly(ws: ClientConnection) -> None:
        # swallowed-exceptions: best-effort close of a connection already given up.
        with contextlib.suppress(OSError, WebSocketException):
            await ws.close()

    async def monitor_connection_health(self) -> bool:
        """Monitor connection health and trigger reconnection if needed."""
        while not self.is_shutting_down:
            try:
                current_time = time.time()
                since_power = current_time - self.last_power_time
                connection_duration = current_time - self.connection_start_time

                if (
                    connection_duration >= config.WS_RECONNECT_INTERVAL
                    and not await self._replace_connection()
                ):
                    return False

                # Check if we haven't received a power update in a while
                if since_power > config.WS_HEARTBEAT_TIMEOUT:
                    api_logger.warning(
                        "No power update for %.1fs, reconnecting...",
                        since_power,
                    )
                    return False

                # Send periodic pings
                if (
                    since_power > config.WS_HEARTBEAT_INTERVAL
                    and not await self.send_ping()
                ):
                    api_logger.warning("Ping failed, reconnecting...")
                    return False

                # Log connection health periodically
                if int(connection_duration) % config.WS_HEALTH_LOG_INTERVAL == 0:
                    api_logger.info(
                        "Connection healthy - Duration: %.1fm, Last power update: %.1fs ago",
                        connection_duration / 60,
                        since_power,
                    )

                await asyncio.sleep(config.WS_HEALTH_CHECK_INTERVAL)

            except (OSError, WebSocketException) as e:
                api_logger.error("Error in connection health monitor: %s", e)
                return False

        return True

    async def run(self) -> None:
        """Main loop to handle WebSocket connection with automatic reconnection."""
        backoff_delay = config.WS_RECONNECT_DELAY_INITIAL

        while not self.is_shutting_down:
            message_task: asyncio.Task[bool] | None = None
            health_task: asyncio.Task[bool] | None = None
            try:
                connected = await self.connect()
                if not connected and self.auth_failures:
                    # The handshake was rejected as unauthorized — retrying the same URL
                    # can only fail the same way, so refresh it before backing off.
                    await self._refresh_credentials()

                if connected:
                    # Reset backoff on successful connection
                    backoff_delay = config.WS_RECONNECT_DELAY_INITIAL

                    message_task = asyncio.create_task(self._handle_messages())
                    health_task = asyncio.create_task(self.monitor_connection_health())

                    # Wait for either task to complete
                    done, _ = await asyncio.wait(
                        {message_task, health_task}, return_when=asyncio.FIRST_COMPLETED
                    )

                    for task in done:
                        try:
                            should_continue = await task
                            if not should_continue:
                                api_logger.info(
                                    "Connection closed, preparing to reconnect..."
                                )
                        # swallowed-exceptions: awaits an arbitrary child task; the
                        # supervisor's job is to log the child's failure and let
                        # the reconnect loop decide, not to die with it.
                        # Still true at b15ee4503c (added 2026-09-05, reviewed 2026-12-20)
                        except Exception as e:
                            api_logger.error("Task error: %s", e)

            except asyncio.CancelledError:
                # Shutdown/cancel: stop cleanly and skip the reconnection delay below
                # (the re-raised CancelledError never reaches it).
                self.is_shutting_down = True
                raise

            except WebSocketAuthLimitExceeded:
                # The one failure the loop must not absorb: the limit exists to end the
                # process so the restart policy surfaces wrong credentials.
                self.is_shutting_down = True
                raise

            # swallowed-exceptions: reconnect supervisor's last-resort net.
            # This loop IS the collector's availability; escaping here ends the
            # process. CancelledError is re-raised above, so shutdown still works.
            # Still true at b15ee4503c (added 2026-09-05, reviewed 2026-12-20)
            except Exception as e:
                api_logger.error("Unexpected error in WebSocket handler: %s", e)

            finally:
                # Always cancel + await the child tasks so they never leak, including on the
                # cancel path.
                cleanup_tasks = [
                    t for t in (message_task, health_task) if t is not None
                ]
                for t in cleanup_tasks:
                    if not t.done():
                        t.cancel()
                if cleanup_tasks:
                    await asyncio.gather(*cleanup_tasks, return_exceptions=True)
                if self.ws is not None:
                    # swallowed-exceptions: best-effort close of a connection we are already
                    # abandoning — it is frequently half-dead, which is why we are here.
                    # Still true at b15ee4503c (added 2026-09-05, reviewed 2026-12-20)
                    with contextlib.suppress(OSError, WebSocketException):
                        await self.ws.close()
                    self.ws = None

            # Reconnection backoff lives outside try/finally and is skipped on shutdown/cancel,
            # so SIGTERM doesn't stall up to WS_RECONNECT_DELAY_CAP.
            if not self.is_shutting_down:
                await self._handle_reconnection_delay(backoff_delay)
                backoff_delay = min(backoff_delay * 2, config.WS_RECONNECT_DELAY_CAP)
                self.reconnect_count += 1

    async def _handle_messages(self) -> bool:
        """Handle incoming WebSocket messages."""
        ws = None
        try:
            # Ends when the connection it reads is still the current one: a connection that
            # was replaced hands over to its successor.
            while self.ws is not None and self.ws is not ws:
                ws = self.ws
                async for msg in ws:
                    if not await self.handle_message(_text(msg)):
                        return False

                    if self.is_shutting_down:
                        return False

        except WebSocketException as e:
            api_logger.error("WebSocket error: %s", e)
            return False
        except (KeyError, IndexError, TypeError, ValueError) as e:
            api_logger.error("Error in message handler: %s", e)
            return False

        return False

    async def _refresh_credentials(self) -> None:
        """Re-authenticate and rebuild the WebSocket URL after an auth rejection.

        Sense carries the access token IN the WebSocket URL, so the URL captured at startup
        dies with the token. Without this the reconnect loop re-presents the same dead token
        forever — the collector logs a 401 every backoff interval and never collects again,
        while REST keeps working because it reads the refreshed token. That ran for two
        months on two deployments (~85k rejections each) before anything noticed.

        After WS_AUTH_FAILURE_LIMIT consecutive rejections the credential itself is assumed
        bad and the error is raised: the process exits and the container restart policy makes
        it visible, rather than idling healthy-looking with no data.
        """
        if self.auth_failures > config.WS_AUTH_FAILURE_LIMIT:
            api_logger.error(
                "WebSocket auth rejected %s times in a row, re-authenticating before each "
                "retry: the account's credentials are refused, Sense's login is failing, or "
                "Sense's realtime service is rejecting valid tokens. Exiting so the restart "
                "policy surfaces it.",
                self.auth_failures,
            )
            raise WebSocketAuthLimitExceeded(
                f"WebSocket authentication failed {self.auth_failures} times consecutively"
            )
        if self.refresh_url is None:
            return
        api_logger.info("Re-authenticating to refresh the WebSocket token…")
        try:
            self.ws_url = await self.refresh_url()
        # swallowed-exceptions: a failed re-auth is far more often Sense's auth endpoint
        # having a moment than a bad credential, and the callback is opaque to this module
        # (it may raise anything). Letting it escape here would kill the collector on the
        # FIRST transient blip and make the failure limit above meaningless — the limit is
        # what turns a PERSISTENT failure into an exit. Count it, back off, try again.
        # Still true at b15ee4503c (added 2026-09-15, reviewed 2026-12-20)
        except Exception as e:
            api_logger.error(
                "Re-authentication failed (attempt %s of %s before giving up): %s",
                self.auth_failures,
                config.WS_AUTH_FAILURE_LIMIT,
                e,
            )

    async def _handle_reconnection_delay(self, delay: float) -> None:
        """Handle reconnection delay with logging."""
        # Aware in UTC, rendered in the container's zone — this value is only ever logged.
        next_reconnect_time = datetime.now(UTC).astimezone() + timedelta(seconds=delay)
        api_logger.info(
            "Reconnecting in %ss at %s",
            delay,
            next_reconnect_time.strftime("%Y-%m-%d %H:%M:%S"),
        )
        await asyncio.sleep(delay)

    async def shutdown(self) -> None:
        """Gracefully shutdown the WebSocket connection."""
        api_logger.info("Shutting down WebSocket handler...")
        self.is_shutting_down = True

        if self.ws:
            await self.ws.close()


async def handle_websocket_connection(
    ws_url: str,
    headers: dict[str, str],
    process_data_callback: Callable[[dict[str, Any]], Awaitable[None]],
    refresh_url: Callable[[], Awaitable[str]] | None = None,
) -> None:
    """Construct a WebSocketHandler and run its connect/reconnect loop."""
    handler = WebSocketHandler(ws_url, headers, process_data_callback, refresh_url)
    await handler.run()
