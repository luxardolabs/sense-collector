import asyncio
import importlib
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from websockets.asyncio.server import serve
from websockets.exceptions import InvalidHandshake, WebSocketException

from app.collector.websocket import (
    RENEW_RETRY,
    RENEW_TIMEOUT,
    WebSocketAuthLimitExceeded,
    WebSocketHandler,
    handle_websocket_connection,
)
from app.core import config


class _IterableWS:
    """A socket that yields a fixed list of frames, optionally raising at the end."""

    def __init__(self, frames, raises=None):
        self._frames = list(frames)
        self._raises = raises
        self.closed = False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for f in self._frames:
            yield f
        if self._raises:
            raise self._raises

    async def close(self):
        self.closed = True


class MockWS:
    """Minimal stand-in for a `websockets` client connection (current API)."""

    def __init__(self, open_=True):
        self.open = open_
        self.sent = []
        self.closed = False

    async def send(self, data):
        self.sent.append(data)

    async def close(self):
        self.closed = True
        self.open = False


@pytest.fixture
def handler():
    """A fresh handler per test — shared by every class in this module."""
    return WebSocketHandler(
        "wss://test.example.com/ws",
        {"Authorization": "Bearer test_token"},
        AsyncMock(),
    )


class TestWebSocketHandler:
    """Exercises the websockets-based WebSocketHandler (post aiohttp migration)."""

    @pytest.mark.asyncio
    async def test_connect_success(self, handler):
        mock_ws = MockWS()
        with patch(
            "app.collector.websocket.websockets.connect",
            AsyncMock(return_value=mock_ws),
        ) as conn:
            result = await handler.connect()
        assert result is True
        assert handler.ws is mock_ws
        conn.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "failure",
        [
            OSError("connection refused"),  # DNS / refused / reset
            InvalidHandshake("bad upgrade"),  # a WebSocketException subclass
            TimeoutError("handshake timed out"),
        ],
        ids=["oserror", "handshake", "timeout"],
    )
    async def test_connect_failure(self, handler, failure):
        """A real transport failure is caught: connect() reports False, ws stays unset."""
        with patch(
            "app.collector.websocket.websockets.connect",
            AsyncMock(side_effect=failure),
        ):
            result = await handler.connect()
        assert result is False
        assert handler.ws is None

    @pytest.mark.asyncio
    async def test_connect_does_not_swallow_unexpected_errors(self, handler):
        """A non-transport error is a collector bug and must propagate, not read as False.

        connect() narrowed its catch to (OSError, WebSocketException, TimeoutError) so a
        genuine defect — e.g. an AttributeError from a renamed attribute — surfaces instead
        of being logged and reported as an ordinary connection failure.
        """
        with (
            patch(
                "app.collector.websocket.websockets.connect",
                AsyncMock(side_effect=AttributeError("renamed attribute")),
            ),
            pytest.raises(AttributeError),
        ):
            await handler.connect()

    @pytest.mark.asyncio
    async def test_send_ping_success(self, handler):
        handler.ws = MockWS(open_=True)
        result = await handler.send_ping()
        assert result is True
        assert json.loads(handler.ws.sent[0]) == {"type": "ping"}

    @pytest.mark.asyncio
    async def test_send_ping_no_connection(self, handler):
        handler.ws = None
        assert await handler.send_ping() is False

    @pytest.mark.asyncio
    async def test_handle_message_text_dispatches(self, handler):
        payload = {"type": "realtime_update", "payload": {"w": 123}}
        with patch("app.core.config.OUTPUT_RECEIVED_DATA", False):
            result = await handler.handle_message(json.dumps(payload))
        assert result is True
        handler.process_data_callback.assert_called_once_with(payload)

    @pytest.mark.asyncio
    async def test_handle_message_disconnect_closes(self, handler):
        data = {"type": "error", "message": "disconnect: closing connection"}
        with patch("app.core.config.OUTPUT_RECEIVED_DATA", False):
            result = await handler.handle_message(json.dumps(data))
        assert result is False  # signals the run loop to reconnect

    @pytest.mark.asyncio
    async def test_handle_message_invalid_json_survives(self, handler):
        with patch("app.core.config.OUTPUT_RECEIVED_DATA", False):
            result = await handler.handle_message("{not valid json")
        assert result is True  # bad frame is logged, connection kept
        handler.process_data_callback.assert_not_called()

    @pytest.mark.parametrize("frame", ["[]", "null", "1", '"x"'])
    @pytest.mark.asyncio
    async def test_a_valid_json_non_object_frame_keeps_the_connection(
        self, handler, frame
    ):
        """It used to raise AttributeError past the narrowed catch, so the reader died
        and the supervisor reconnected on every such frame."""
        with patch("app.core.config.OUTPUT_RECEIVED_DATA", False):
            assert await handler.handle_message(frame) is True
        handler.process_data_callback.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_close_handshake_is_bounded_well_inside_dockers_stop_grace(
        self, handler
    ):
        """websockets waits close_timeout (10s by default) for a peer that never answers
        the close frame, exactly Docker's stop grace: the stop then ends in SIGKILL."""
        captured = {}

        async def fake_connect(url, **kwargs):
            captured.update(kwargs)
            return MockWS()

        with patch("app.collector.websocket.websockets.connect", fake_connect):
            await handler.connect()
        assert captured.get("close_timeout", 10) <= 3

    @pytest.mark.asyncio
    async def test_write_received_data_async_handles_unsafe_path(self, handler):
        with (
            patch("app.core.config.EXPORT_FOLDER", "/tmp"),
            patch(
                "app.utils.file_validator.FilePathValidator.get_safe_export_path",
                return_value=None,
            ) as mock_validator,
        ):
            await handler._write_received_data_async({"type": "test"})
            mock_validator.assert_called_once()

    @pytest.mark.asyncio
    async def test_shutdown(self, handler):
        handler.ws = MockWS()
        await handler.shutdown()
        assert handler.is_shutting_down is True
        assert handler.ws.closed is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("message_type", "counts"),
        [
            ("realtime_update", True),
            ("new_timeline_event", False),
            ("device_states", False),
            ("hello", False),
            (["realtime_update"], False),
            (None, False),
        ],
    )
    async def test_only_a_power_update_resets_the_reconnect_timer(
        self, handler, message_type, counts
    ):
        """Sense stops the power updates 15 minutes into a connection and goes on sending
        the other frames: a busy device's events must not hide that."""
        handler.last_power_time = 0.0
        with patch("app.core.config.OUTPUT_RECEIVED_DATA", False):
            assert await handler.handle_message(json.dumps({"type": message_type}))
        assert (handler.last_power_time > 0) is counts


@pytest.mark.asyncio
async def test_a_connection_that_sends_only_events_is_replaced(monkeypatch):
    """Against a real server: one power update per connection, then endless events."""
    monkeypatch.setattr(config, "WS_HEARTBEAT_TIMEOUT", 1)
    monkeypatch.setattr(config, "WS_HEALTH_CHECK_INTERVAL", 0.1)
    monkeypatch.setattr(config, "WS_RECONNECT_DELAY_INITIAL", 0)
    second_connection = asyncio.Event()
    connections = 0

    async def sense(ws):
        nonlocal connections
        connections += 1
        if connections == 2:
            second_connection.set()
        await ws.send(json.dumps({"type": "realtime_update"}))
        while True:
            await ws.send(json.dumps({"type": "new_timeline_event"}))
            await asyncio.sleep(0.05)

    async with serve(sense, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        handler = WebSocketHandler(f"ws://127.0.0.1:{port}", {}, AsyncMock())
        run = asyncio.create_task(handler.run())
        try:
            await asyncio.wait_for(second_connection.wait(), timeout=10)
        finally:
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)


class _Sense:
    """A real server with Sense's rule: every open connection gets power updates until
    `LIMIT` seconds after the latest connection opened, and stays up without them.
    `answers` overrides what the nth connection does: "refuse" (401), "drop" or "silent"."""

    LIMIT = 1.0

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.opened = 0
        self.live = {}
        self.latest = 0.0
        self.tokens = []

    def process_request(self, connection, request):
        self.opened += 1
        self.tokens.append(request.path)
        if self.answers.get(self.opened) == "refuse":
            return connection.respond(401, "stale token")
        return None

    async def __call__(self, ws):
        n = self.opened
        if self.answers.get(n) == "drop":
            return
        self.live[n] = True
        try:
            await ws.send(json.dumps({"type": "hello"}))
            if self.answers.get(n) == "silent":
                await ws.wait_closed()
            self.latest = time.monotonic()
            while ws.close_code is None:
                if time.monotonic() - self.latest < self.LIMIT:
                    await ws.send(json.dumps({"type": "realtime_update", "via": n}))
                await asyncio.sleep(0.02)
        finally:
            self.live[n] = False


async def _read_from(sense, seconds, refresh_url=None):
    """Run the handler against `sense`: the connections it read power updates from, how
    often it reconnected, and the connections still open just before it stops."""
    read = []

    async def on_data(data):
        if data["type"] == "realtime_update":
            read.append(data["via"])

    async with serve(
        sense, "127.0.0.1", 0, process_request=sense.process_request
    ) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        refresh = None
        if refresh_url:
            refresh = AsyncMock(return_value=url + refresh_url)
        handler = WebSocketHandler(url + "/old", {}, on_data, refresh)
        with patch.object(handler, "_handle_reconnection_delay", AsyncMock()) as delay:
            run = asyncio.create_task(handler.run())
            await asyncio.sleep(seconds)
            still_open = [n for n, up in sense.live.items() if up]
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
    return set(read), delay.await_count, still_open


@pytest.fixture
def quick_renewal(monkeypatch):
    """Renew at half of the server's limit; the watchdog fires if the updates ever stop."""
    monkeypatch.setattr(config, "WS_RENEW_INTERVAL", 0.4, raising=False)
    monkeypatch.setattr("app.collector.websocket.RENEW_RETRY", 0.05, raising=False)
    monkeypatch.setattr("app.collector.websocket.RENEW_TIMEOUT", 0.3)
    monkeypatch.setattr(config, "WS_HEARTBEAT_TIMEOUT", 1.5)
    monkeypatch.setattr(config, "WS_HEALTH_CHECK_INTERVAL", 0.05)


@pytest.mark.asyncio
async def test_one_connection_reads_on_past_the_limit(quick_renewal):
    """Three times the limit, on the first connection alone and without a reconnect."""
    sense = _Sense()
    read, reconnects, still_open = await _read_from(sense, 3.0)
    assert read == {1}
    assert reconnects == 0
    assert 1 in still_open
    assert len(still_open) <= 2
    assert sense.opened >= 4


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["drop", "refuse", "silent"])
async def test_a_failed_renewal_is_tried_again_and_costs_nothing(
    quick_renewal, monkeypatch, answer
):
    monkeypatch.setattr(_Sense, "LIMIT", 1.5)
    sense = _Sense({2: answer})
    read, reconnects, _ = await _read_from(sense, 3.5)
    assert read == {1}
    assert reconnects == 0
    assert sense.opened >= 3


@pytest.mark.asyncio
async def test_a_renewal_refused_for_its_token_signs_in_again(quick_renewal):
    sense = _Sense({2: "refuse"})
    read, reconnects, _ = await _read_from(sense, 1.5, refresh_url="/new")
    assert sense.tokens[:3] == ["/old", "/old", "/new"]
    assert read == {1}
    assert reconnects == 0


@pytest.mark.asyncio
async def test_a_failed_renewal_never_logs_the_token(handler, caplog):
    error = OSError("connect failed: wss://sense/feed?access_token=secret-token")
    with patch.object(handler, "_open_socket", AsyncMock(side_effect=error)):
        assert await handler._renew_power_updates() is False
    assert "OSError" in caplog.text
    assert "secret-token" not in caplog.text


@pytest.mark.asyncio
async def test_a_cancelled_close_leaves_no_socket_open(handler):
    """The reader can end while a renewal waits for a peer that ignores the close."""

    class IgnoresTheClose(_IterableWS):
        transport = MagicMock()
        closing = asyncio.Event()

        async def close(self):
            self.closing.set()
            await asyncio.Event().wait()

    ws = IgnoresTheClose(['{"type":"realtime_update"}'])
    with patch.object(handler, "_open_socket", AsyncMock(return_value=ws)):
        renewal = asyncio.create_task(handler._renew_power_updates())
        await asyncio.wait_for(ws.closing.wait(), timeout=5)
        ws.transport.abort.assert_not_called()
        renewal.cancel()
        await asyncio.gather(renewal, return_exceptions=True)
    ws.transport.abort.assert_called_once()


@pytest.mark.asyncio
async def test_a_silent_renewal_ends_whatever_the_watchdog_is_set_to(
    handler, monkeypatch
):
    monkeypatch.setattr(config, "WS_HEARTBEAT_TIMEOUT", 600)
    monkeypatch.setattr("app.collector.websocket.RENEW_TIMEOUT", 0.05, raising=False)

    async def silent():
        yield '{"type":"hello"}'
        await asyncio.Event().wait()

    ws = MagicMock(close=AsyncMock())
    ws.__aiter__ = lambda _: silent()
    with patch.object(handler, "_open_socket", AsyncMock(return_value=ws)):
        async with asyncio.timeout(5):
            assert await handler._renew_power_updates() is False


@pytest.mark.asyncio
async def test_a_failed_sign_in_in_a_renewal_names_no_attempt(handler, caplog):
    """Only rejections of the connection itself count towards giving up."""
    handler.refresh_url = AsyncMock(side_effect=RuntimeError("login down"))
    await handler._refresh_credentials()
    assert "Re-authentication failed: login down" in caplog.text
    assert "attempt" not in caplog.text


def test_every_renewal_setting_leaves_time_for_another_try():
    """Sense's limit is 15 minutes, whatever WS_HEARTBEAT_TIMEOUT is set to."""
    assert config.WS_RENEW_INTERVAL == 600
    with patch.dict("os.environ", {"SENSE_COLLECTOR_WS_RENEW_INTERVAL": "3600"}):
        longest = importlib.reload(config).WS_RENEW_INTERVAL
    importlib.reload(config)
    assert longest + 2 * RENEW_TIMEOUT + RENEW_RETRY < 15 * 60


class TestMonitorConnectionHealth:
    """The health monitor is what notices a connection that is up but no longer delivering."""

    @pytest.mark.asyncio
    async def test_a_silent_connection_triggers_a_reconnect(self, handler):
        """Past WS_HEARTBEAT_TIMEOUT with no power update, the socket is dead to us."""
        handler.ws = MockWS(open_=True)
        handler.last_power_time = time.monotonic() - (config.WS_HEARTBEAT_TIMEOUT + 5)
        assert await handler.monitor_connection_health() is False

    @pytest.mark.asyncio
    async def test_a_failed_ping_triggers_a_reconnect(self, handler):
        """Quiet but not yet timed out: we ping, and a failed ping ends the connection."""
        handler.ws = MockWS(open_=True)
        handler.last_power_time = time.monotonic() - (config.WS_HEARTBEAT_INTERVAL + 1)
        with patch.object(handler, "send_ping", AsyncMock(return_value=False)):
            assert await handler.monitor_connection_health() is False

    @pytest.mark.asyncio
    async def test_a_healthy_connection_keeps_monitoring_until_shutdown(self, handler):
        """A fresh connection must NOT be torn down — it keeps looping until shutdown."""
        handler.ws = MockWS(open_=True)
        handler.last_power_time = time.monotonic()

        async def stop(_delay):
            handler.is_shutting_down = True

        with patch(
            "app.collector.websocket.asyncio.sleep", AsyncMock(side_effect=stop)
        ):
            assert await handler.monitor_connection_health() is True

    @pytest.mark.asyncio
    async def test_a_transport_error_ends_the_connection(self, handler):
        handler.ws = MockWS(open_=True)
        handler.last_power_time = time.monotonic()
        with patch(
            "app.collector.websocket.asyncio.sleep",
            AsyncMock(side_effect=OSError("reset")),
        ):
            assert await handler.monitor_connection_health() is False


class TestHandleMessages:
    @pytest.mark.asyncio
    async def test_no_socket_is_not_an_error(self, handler):
        handler.ws = None
        assert await handler._handle_messages() is False

    @pytest.mark.asyncio
    async def test_decodes_bytes_frames(self, handler):
        """The server may frame text as bytes; both must reach the callback identically."""
        handler.ws = _IterableWS([b'{"type":"hello"}'])
        with patch.object(handler, "handle_message", AsyncMock(return_value=True)) as h:
            await handler._handle_messages()
        h.assert_awaited_once_with('{"type":"hello"}')

    @pytest.mark.asyncio
    async def test_stops_when_a_message_reports_failure(self, handler):
        handler.ws = _IterableWS(['{"a":1}', '{"b":2}'])
        with patch.object(
            handler, "handle_message", AsyncMock(return_value=False)
        ) as h:
            assert await handler._handle_messages() is False
        assert h.await_count == 1

    @pytest.mark.asyncio
    async def test_stops_promptly_on_shutdown(self, handler):
        handler.ws = _IterableWS(['{"a":1}', '{"b":2}', '{"c":3}'])

        async def first_then_shutdown(_msg):
            handler.is_shutting_down = True
            return True

        with patch.object(
            handler, "handle_message", AsyncMock(side_effect=first_then_shutdown)
        ) as h:
            assert await handler._handle_messages() is False
        assert h.await_count == 1

    @pytest.mark.asyncio
    async def test_a_websocket_error_ends_the_loop(self, handler):
        handler.ws = _IterableWS([], raises=WebSocketException("gone"))
        assert await handler._handle_messages() is False


class TestReconnectionDelay:
    @pytest.mark.asyncio
    async def test_sleeps_for_the_requested_delay(self, handler):
        with patch("app.collector.websocket.asyncio.sleep", AsyncMock()) as sleep:
            await handler._handle_reconnection_delay(7)
        sleep.assert_awaited_once_with(7)


class TestShutdown:
    @pytest.mark.asyncio
    async def test_shutdown_closes_the_socket_and_sets_the_flag(self, handler):
        ws = MockWS(open_=True)
        handler.ws = ws
        await handler.shutdown()
        assert handler.is_shutting_down is True
        assert ws.closed is True

    @pytest.mark.asyncio
    async def test_shutdown_without_a_socket_is_safe(self, handler):
        handler.ws = None
        await handler.shutdown()
        assert handler.is_shutting_down is True


class TestRunLoop:
    @pytest.mark.asyncio
    async def test_a_failed_connect_backs_off_and_retries(self, handler):
        """Backoff must grow rather than hot-looping against a down endpoint."""
        delays = []

        async def record(delay):
            delays.append(delay)
            if len(delays) == 3:
                handler.is_shutting_down = True

        with (
            patch.object(handler, "connect", AsyncMock(return_value=False)),
            patch.object(
                handler, "_handle_reconnection_delay", AsyncMock(side_effect=record)
            ),
        ):
            await asyncio.wait_for(handler.run(), timeout=5)

        assert delays == sorted(delays), "backoff must be non-decreasing"
        assert delays[-1] > delays[0], "backoff must actually grow"
        assert handler.reconnect_count == 3

    @pytest.mark.asyncio
    async def test_backoff_is_capped(self, handler):
        delays = []

        async def record(delay):
            delays.append(delay)
            if len(delays) >= 12:
                handler.is_shutting_down = True

        with (
            patch.object(handler, "connect", AsyncMock(return_value=False)),
            patch.object(
                handler, "_handle_reconnection_delay", AsyncMock(side_effect=record)
            ),
        ):
            await asyncio.wait_for(handler.run(), timeout=10)

        assert max(delays) <= config.WS_RECONNECT_DELAY_CAP

    @pytest.mark.asyncio
    async def test_shutdown_skips_the_reconnection_delay(self, handler):
        """SIGTERM must not stall for up to WS_RECONNECT_DELAY_CAP."""
        handler.is_shutting_down = True
        with patch.object(handler, "_handle_reconnection_delay", AsyncMock()) as delay:
            await asyncio.wait_for(handler.run(), timeout=5)
        delay.assert_not_called()


class TestHandleWebSocketConnection:
    @pytest.mark.asyncio
    async def test_builds_a_handler_and_runs_it(self):
        with patch("app.collector.websocket.WebSocketHandler.run", AsyncMock()) as run:
            await handle_websocket_connection("ws://x", {"A": "b"}, AsyncMock())
        run.assert_awaited_once()


def _invalid_status(code):
    """The real exception `websockets` raises when the server rejects the handshake."""
    from websockets.datastructures import Headers
    from websockets.exceptions import InvalidStatus
    from websockets.http11 import Response

    return InvalidStatus(Response(code, "Rejected", Headers()))


class TestAuthRejectionRecovery:
    """The token rides IN the WS URL, so an expired token makes a captured URL permanently
    dead. Two deployments retried the same URL ~85k times over two months, logging a 401
    every 60s while REST kept working. These pin the recovery, not just the detection.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("code", [401, 403])
    async def test_an_auth_rejection_is_counted_not_treated_as_transport(
        self, handler, code
    ):
        with patch(
            "app.collector.websocket.websockets.connect",
            AsyncMock(side_effect=_invalid_status(code)),
        ):
            assert await handler.connect() is False
        assert handler.auth_failures == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "between",
        [_invalid_status(502), OSError("connection refused"), TimeoutError()],
        ids=["502", "network", "timeout"],
    )
    async def test_any_other_failure_breaks_the_run_of_rejections(
        self, handler, between
    ):
        """The limit counts consecutive rejections: a 401 now and then across an hour of a
        flaky Sense is not a rejected credential, so a non-auth failure starts the count over."""
        sequence = [_invalid_status(401), _invalid_status(401), between]
        sequence += [_invalid_status(401)]
        with patch(
            "app.collector.websocket.websockets.connect",
            AsyncMock(side_effect=sequence),
        ):
            for _ in sequence:
                assert await handler.connect() is False
        assert handler.auth_failures == 1

    @pytest.mark.asyncio
    async def test_an_answer_websockets_cannot_read_ends_the_run_of_rejections(
        self, handler
    ):
        """websockets raises InvalidMessage both for a connection dropped before any status
        line and for a response it cannot parse. The two cannot be told apart without
        matching its message text, so InvalidMessage is handled like any other failure."""
        from websockets.exceptions import InvalidMessage

        sequence = [
            _invalid_status(401),
            InvalidMessage("did not receive a valid HTTP response"),
            _invalid_status(401),
        ]
        with patch(
            "app.collector.websocket.websockets.connect",
            AsyncMock(side_effect=sequence),
        ):
            for _ in sequence:
                assert await handler.connect() is False
        assert handler.auth_failures == 1

    @pytest.mark.asyncio
    async def test_a_non_auth_rejection_is_not_counted_as_auth(self, handler):
        """A 502 is the proxy having a bad day — re-authenticating would not help."""
        with patch(
            "app.collector.websocket.websockets.connect",
            AsyncMock(side_effect=_invalid_status(502)),
        ):
            assert await handler.connect() is False
        assert handler.auth_failures == 0

    @pytest.mark.asyncio
    async def test_a_successful_connect_clears_the_failure_count(self, handler):
        handler.auth_failures = 3
        with patch(
            "app.collector.websocket.websockets.connect",
            AsyncMock(return_value=MockWS(open_=True)),
        ):
            assert await handler.connect() is True
        assert handler.auth_failures == 0

    @pytest.mark.asyncio
    async def test_the_url_is_rebuilt_after_a_rejection(self, handler):
        """THE regression: the reconnect must not re-present the dead token."""
        handler.refresh_url = AsyncMock(
            return_value="wss://sense/ws?access_token=FRESH"
        )
        handler.auth_failures = 1
        await handler._refresh_credentials()
        handler.refresh_url.assert_awaited_once()
        assert handler.ws_url.endswith("FRESH")

    @pytest.mark.asyncio
    async def test_run_refreshes_the_url_instead_of_retrying_the_dead_one(
        self, handler
    ):
        """End to end through run(): a 401 drives a re-auth, not an identical retry."""
        refreshed = AsyncMock(return_value="wss://sense/ws?access_token=FRESH")
        handler.refresh_url = refreshed
        attempts = []

        async def reject_then_stop():
            attempts.append(handler.ws_url)
            handler.auth_failures += 1
            if len(attempts) >= 2:
                handler.is_shutting_down = True
            return False

        with (
            patch.object(handler, "connect", AsyncMock(side_effect=reject_then_stop)),
            patch.object(handler, "_handle_reconnection_delay", AsyncMock()),
        ):
            await asyncio.wait_for(handler.run(), timeout=5)

        refreshed.assert_awaited()
        # the second attempt used the refreshed URL, not the original dead one
        assert attempts[1].endswith("FRESH")

    @pytest.mark.asyncio
    async def test_persistent_rejection_exits_instead_of_idling_forever(self, handler):
        """Past the limit the credential is wrong, not stale — exit so the restart policy
        shows it, rather than looping quietly with no data (the observed failure)."""
        handler.refresh_url = AsyncMock(
            return_value="wss://sense/ws?access_token=FRESH"
        )
        handler.auth_failures = config.WS_AUTH_FAILURE_LIMIT + 1
        with pytest.raises(RuntimeError, match="consecutively"):
            await handler._refresh_credentials()

    @pytest.mark.asyncio
    async def test_run_ends_once_rejections_pass_the_limit(self, handler):
        """Through run(), not the helper alone: the limit's error must leave the reconnect
        loop, whose last-resort net would otherwise log it and keep looping."""
        handler.refresh_url = AsyncMock(return_value=handler.ws_url)
        attempts = 0

        async def always_rejected():
            nonlocal attempts
            attempts += 1
            handler.auth_failures += 1
            if attempts > config.WS_AUTH_FAILURE_LIMIT + 5:
                handler.is_shutting_down = True  # a guard so a regression ends the test
            return False

        with (
            patch.object(handler, "connect", AsyncMock(side_effect=always_rejected)),
            patch.object(handler, "_handle_reconnection_delay", AsyncMock()),
            pytest.raises(WebSocketAuthLimitExceeded, match="consecutively"),
        ):
            await asyncio.wait_for(handler.run(), timeout=5)
        assert attempts == config.WS_AUTH_FAILURE_LIMIT + 1

    @pytest.mark.asyncio
    async def test_no_refresh_callback_is_survivable(self, handler):
        """A handler built without the callback (older callers) must not crash."""
        handler.refresh_url = None
        handler.auth_failures = 1
        await handler._refresh_credentials()

    @pytest.mark.asyncio
    async def test_a_failing_reauth_does_not_kill_the_collector(self, handler):
        """A transient auth outage must NOT exit on the first blip.

        authenticate() re-raises, so without a guard here the very first failed re-auth
        would propagate out of run() and kill the process — making the failure limit
        meaningless and regressing the old retry-forever behaviour for a Sense hiccup.
        """
        handler.refresh_url = AsyncMock(side_effect=httpx.ConnectError("auth down"))
        handler.auth_failures = 1
        await handler._refresh_credentials()  # must not raise
        assert handler.ws_url  # unchanged, ready to retry

    @pytest.mark.asyncio
    async def test_a_persistently_failing_reauth_still_exits_at_the_limit(
        self, handler
    ):
        """Transient is tolerated; persistent is not — the limit still bites."""
        handler.refresh_url = AsyncMock(side_effect=httpx.ConnectError("auth down"))
        handler.auth_failures = config.WS_AUTH_FAILURE_LIMIT + 1
        with pytest.raises(RuntimeError, match="consecutively"):
            await handler._refresh_credentials()
