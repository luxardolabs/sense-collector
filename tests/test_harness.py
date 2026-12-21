"""The fake Sense the demo and e2e stacks run must behave like the real cloud where the
collector depends on it: a WebSocket close is answered, and payloads keep Sense's shape."""

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from harness import fake_sense


@pytest.fixture
def fake_sense_port():
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake_sense.Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


def test_a_websocket_close_is_answered(fake_sense_port):
    """RFC 6455: the server echoes the close frame. A silent one holds every collector
    shutdown in the demo and e2e stacks for the whole close timeout."""
    url = f"ws://127.0.0.1:{fake_sense_port}/monitors/12345/realtimefeed?access_token=t"

    async def open_then_close() -> float:
        async with connect(url, close_timeout=5) as ws:
            await asyncio.wait_for(ws.recv(), 5)
            started = time.monotonic()
            await ws.close()
            return time.monotonic() - started

    assert asyncio.run(open_then_close()) < 1.0


def test_device_detection_lists_devices_as_sense_does():
    """persist_monitor_status iterates found/in_progress as lists of device objects."""
    detection = fake_sense.monitor_status()["device_detection"]
    for status in ("found", "in_progress"):
        assert isinstance(detection[status], list)
        assert all(isinstance(d, dict) for d in detection[status])


def test_the_fake_starts_as_its_image_does_and_logs_json(tmp_path):
    """Laid out and started from harness/Dockerfile itself, on the standard library alone, so a
    module it does not copy, a dependency its image lacks or a start that does not match the
    layout fails here."""
    source = Path(__file__).resolve().parents[1] / "harness"
    dockerfile = (source / "Dockerfile").read_text()
    for copy in re.findall(r"^COPY (.+)$", dockerfile, re.M):
        *names, target = [w for w in copy.split() if not w.startswith("--")]
        assert target.startswith("/"), copy
        for name in names:
            placed = tmp_path / target[1:] / (name if target.endswith("/") else "")
            placed.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(source / name, placed)
    workdir = tmp_path / re.findall(r"^WORKDIR /(\S+)$", dockerfile, re.M)[-1]
    workdir.mkdir(parents=True, exist_ok=True)
    start = re.search(r"^CMD (\[.+\])$", dockerfile, re.M)
    assert start, dockerfile
    _, *arguments = json.loads(start[1])
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    with subprocess.Popen(
        [sys.executable, "-S", *arguments],
        cwd=workdir,
        env={**env, "SENSE_FAKE_PORT": "0", "LOG_FORMAT": "json"},
        stdout=subprocess.PIPE,
        text=True,
    ) as fake:
        try:
            line = json.loads(fake.stdout.readline())
        finally:
            fake.kill()
    assert line["service"] == "sense-collector-fake"
    assert line["message"].startswith("fake-sense: listening on :")
